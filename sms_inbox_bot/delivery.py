import logging
import re
import sqlite3
from dataclasses import dataclass, replace
from pathlib import Path
from threading import Event
from time import monotonic

from .clients import ApiError, Router, Sms, Telegram


INBOX_LIMIT = 25
LOG = logging.getLogger("sms_inbox_bot")
TELEGRAM_TEXT_LIMIT = 4096
CONTINUATION = "SMS (продолжение)"
CODE_LABEL = r"\b(?:код|kod|code|otp|pin)\b"
CODE_QUALIFIER = (
    r"(?:подтверждени[яй]|podtver(?:zh|j)deni(?:ya|ia|ja|a|e)|"
    r"авторизации|входа|доступа|проверки|is)"
)
CODE_NUMBER = r"(?<![\w+])(?<![0-9][.\-–—])([0-9]{4,8})(?!\w|[.\-–—][0-9])"
CODE_TOKEN = re.compile(CODE_NUMBER)
CODE_AFTER_LABEL = re.compile(
    rf"{CODE_LABEL}(?:[ \t]+(?:для[ \t]+)?{CODE_QUALIFIER})?"
    rf"(?:[ \t]+для(?:[ \t]+[^\W\d_]+){{1,6}})?"
    rf"[ \t]*[:=–—-]?[ \t]*(?:\r?\n[ \t]*)?{CODE_NUMBER}",
    re.IGNORECASE,
)
CODE_BEFORE_LABEL = re.compile(
    rf"{CODE_NUMBER}[ \t]*[:=–—-]?[ \t]*(?:(?:это|ваш|your)[ \t]+){{0,2}}{CODE_LABEL}",
    re.IGNORECASE,
)


def extract_code(text: str) -> str | None:
    short_numbers = [number for number in CODE_TOKEN.findall(text) if len(number) <= 6]
    if len(short_numbers) == 1:
        return short_numbers[0]
    candidates = set(CODE_AFTER_LABEL.findall(text)) | set(CODE_BEFORE_LABEL.findall(text))
    return candidates.pop() if len(candidates) == 1 else None


def utf16_length(value: str) -> int:
    return len(value.encode("utf-16-le")) // 2


@dataclass(frozen=True)
class SmsPart:
    body: str
    title: str | None = None
    sender_line: str = ""
    code: str | None = None

    @property
    def prefix(self) -> str:
        return f"Код: {self.code}\n\n" if self.code else ""

    @property
    def text(self) -> str:
        text = self.prefix + self.body
        if self.title is None:
            # The code line uses the space reserved for the continuation label.
            return text if self.code else f"{text}\n{CONTINUATION}"
        footer = f"{self.title}\n{self.sender_line}" if self.sender_line else self.title
        return f"{text}\n\n{footer}"


def sms_entities(part: SmsPart, *, code: str | None) -> list[dict]:
    body_offset = utf16_length(part.prefix)
    body_length = utf16_length(part.body)
    entities = []
    if part.code:
        entities.append({"type": "bold", "offset": 0, "length": body_offset - 2})
    if part.body.strip():
        entities.append({"type": "blockquote", "offset": body_offset, "length": body_length})
        if code:
            for match in CODE_TOKEN.finditer(part.body):
                if match.group(1) == code:
                    entities.append({
                        "type": "bold", "offset": body_offset + utf16_length(part.body[:match.start(1)]),
                        "length": len(code),
                    })
    if part.title is not None:
        title_offset = body_offset + body_length + 2
        title_length = utf16_length(part.title)
        entities.append({"type": "bold", "offset": title_offset, "length": title_length})
        if part.sender_line:
            entities.append({
                "type": "italic", "offset": title_offset + title_length + 1,
                "length": utf16_length(part.sender_line),
            })
    return entities


def sms_parts(sms: Sms) -> list[SmsPart]:
    # Use the original split positions so existing delivery receipts can still resume.
    old_header = f"SMS · {sms.service}\nОтправитель: {sms.sender}\nПолучено: {sms.received_at}\n\n"
    chunks = []
    start = 0
    units = utf16_length(old_header)
    for position, character in enumerate(sms.text):
        width = 2 if ord(character) > 0xFFFF else 1
        if units + width > TELEGRAM_TEXT_LIMIT:
            chunks.append(sms.text[start:position])
            start = position
            units = 1 + utf16_length(CONTINUATION)
        units += width
    chunks.append(sms.text[start:])

    sender = " ".join(sms.sender.split())
    sender_line = f"Отправитель · {sender}" if sender else ""
    service = "МТС" if sms.service == "mts" else sms.service
    parts = [SmsPart(chunks[0], f"✉️ {service}", sender_line)]
    parts.extend(SmsPart(chunk) for chunk in chunks[1:])
    # Telegram previews the latest message, which is the final part of a long SMS.
    parts[-1] = replace(parts[-1], code=extract_code(sms.text))
    return parts


class DeliveryReceipts:
    def __init__(self, path: Path) -> None:
        self.db = sqlite3.connect(path)
        with self.db:
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS receipts "
                "(message_id TEXT PRIMARY KEY, sent_parts INTEGER NOT NULL)"
            )

    def sent_parts(self, message_id: str) -> int:
        row = self.db.execute(
            "SELECT sent_parts FROM receipts WHERE message_id = ?", (message_id,)
        ).fetchone()
        return row[0] if row else 0

    def record_part(self, message_id: str, count: int) -> None:
        with self.db:
            self.db.execute(
                "INSERT INTO receipts VALUES (?, ?) "
                "ON CONFLICT(message_id) DO UPDATE SET sent_parts = excluded.sent_parts",
                (message_id, count),
            )

    def remove(self, message_id: str) -> None:
        with self.db:
            self.db.execute("DELETE FROM receipts WHERE message_id = ?", (message_id,))

    def prune(self, pending: set[str]) -> None:
        rows = self.db.execute("SELECT message_id FROM receipts").fetchall()
        obsolete = [(message_id,) for (message_id,) in rows if message_id not in pending]
        with self.db:
            self.db.executemany("DELETE FROM receipts WHERE message_id = ?", obsolete)

    def close(self) -> None:
        self.db.close()


class Delivery:
    def __init__(
        self, router: Router, telegram: Telegram, recipient_id: int, receipts: DeliveryReceipts
    ) -> None:
        self.router = router
        self.telegram = telegram
        self.recipient_id = recipient_id
        self.receipts = receipts

    def poll(self, stop: Event) -> bool:
        messages = self.router.inbox(INBOX_LIMIT)
        if len(messages) < INBOX_LIMIT:
            # A short page includes all pending items, including after a lost DELETE response.
            self.receipts.prune({sms.id for sms in messages})
        for sms in messages:
            parts = sms_parts(sms)
            sent = self.receipts.sent_parts(sms.id)
            code = parts[-1].code
            for part_index in range(sent, len(parts)):
                if stop.is_set():
                    return False
                part = parts[part_index]
                self.telegram.send_sms(
                    self.recipient_id,
                    part.text,
                    entities=sms_entities(part, code=code),
                    copy_code=part.code,
                )
                self.receipts.record_part(sms.id, part_index + 1)
            self.router.acknowledge(sms.id)
            self.receipts.remove(sms.id)
        return len(messages) >= INBOX_LIMIT


class ScheduledDelivery:
    def __init__(self, delivery: Delivery) -> None:
        self.delivery = delivery
        self.retry_at = 0.0
        self.backoff = 1

    def poll(self, stop: Event) -> bool:
        if stop.is_set() or monotonic() < self.retry_at:
            return False
        try:
            more_work = self.delivery.poll(stop)
        except ApiError as error:
            delay = max(self.backoff, error.retry_after)
            self.retry_at = monotonic() + delay
            self.backoff = min(self.backoff * 2, 60)
            LOG.warning("%s. Retrying this inbox in %s seconds.", error, delay)
            return False
        self.backoff = 1
        return more_work
