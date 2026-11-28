import logging
import re
import sqlite3
from pathlib import Path
from threading import Event
from time import monotonic

from .clients import ApiError, Router, Sms, Telegram


INBOX_LIMIT = 25
LOG = logging.getLogger("sms_inbox_bot")
TELEGRAM_TEXT_LIMIT = 4096
CONTINUATION = "SMS (продолжение)\n"
CODE_LABEL = r"\b(?:код|kod|code|otp|pin)\b"
CODE_NUMBER = r"(?<![\w+])(?<![0-9][.\-–—])([0-9]{4,8})(?!\w|[.\-–—][0-9])"
CODE_TOKEN = re.compile(CODE_NUMBER)
CODE_AFTER_LABEL = re.compile(
    rf"{CODE_LABEL}(?:[ \t]+(?:для[ \t]+)?(?:подтверждени[яй]|авторизации|входа|доступа|проверки|is))?"
    rf"(?:[ \t]+для(?:[ \t]+[^\W\d_]+){{1,6}})?"
    rf"[ \t]*[:=–—-]?[ \t]*(?:\r?\n[ \t]*)?{CODE_NUMBER}",
    re.IGNORECASE,
)
CODE_BEFORE_LABEL = re.compile(
    rf"{CODE_NUMBER}[ \t]*[:=–—-]?[ \t]*(?:(?:это|ваш|your)[ \t]+){{0,2}}{CODE_LABEL}",
    re.IGNORECASE,
)
SECURE_PAYMENT_LABEL = re.compile(rf"\b3[ -]?d[ -]?secure[ \t]+{CODE_LABEL}", re.IGNORECASE)
TRAILING_CODE = re.compile(rf"[.!?]\s*{CODE_NUMBER}[.!?]?\s*\Z")


def extract_code(text: str) -> str | None:
    if re.fullmatch("[0-9]{4,8}", text.strip()):
        return text.strip()
    candidates = set(CODE_AFTER_LABEL.findall(text)) | set(CODE_BEFORE_LABEL.findall(text))
    if len(candidates) == 1:
        return candidates.pop()
    if candidates or not SECURE_PAYMENT_LABEL.search(text):
        return None
    # Some payment SMS place the only code after a separate security warning.
    trailing = TRAILING_CODE.search(text)
    if trailing and CODE_TOKEN.findall(text) == [trailing.group(1)]:
        return trailing.group(1)
    return None


def utf16_length(value: str) -> int:
    return len(value.encode("utf-16-le")) // 2


def sms_entities(part: str, *, first: bool, code: str | None) -> list[dict]:
    entities = []
    if first:
        header, _, body = part.partition("\n\n")
        title, _, sender = header.partition("\n")
        title_length = utf16_length(title)
        entities.append({"type": "bold", "offset": 0, "length": title_length})
        if sender.startswith("Отправитель · "):
            entities.append({
                "type": "italic", "offset": title_length + 1, "length": utf16_length(sender),
            })
    else:
        body = part.removeprefix(CONTINUATION)
    if not body.strip():
        return entities

    offset = utf16_length(part.removesuffix(body))
    entities.append({"type": "blockquote", "offset": offset, "length": utf16_length(body)})
    if code:
        for match in CODE_TOKEN.finditer(body):
            if match.group(1) == code:
                entities.append({
                    "type": "bold",
                    "offset": offset + utf16_length(body[:match.start(1)]),
                    "length": len(code),
                })
    return entities


def sms_parts(sms: Sms) -> list[str]:
    # Use the original split positions so existing delivery receipts can still resume.
    old_header = f"SMS · {sms.service}\nОтправитель: {sms.sender}\nПолучено: {sms.received_at}\n\n"
    text = old_header + sms.text
    parts = []
    start = 0
    units = 0
    prefix = ""
    for position, character in enumerate(text):
        width = 2 if ord(character) > 0xFFFF else 1
        if units + width > TELEGRAM_TEXT_LIMIT:
            parts.append(prefix + text[start:position])
            start = position
            prefix = CONTINUATION
            units = len(prefix)
        units += width
    parts.append(prefix + text[start:])
    if parts[0].startswith(old_header):
        sender = " ".join(sms.sender.split())
        service = "МТС" if sms.service == "mts" else sms.service
        header = f"✉️ {service}"
        if sender:
            header += f"\nОтправитель · {sender}"
        parts[0] = f"{header}\n\n{parts[0][len(old_header):]}"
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
            code = extract_code(sms.text)
            for part_index in range(sent, len(parts)):
                if stop.is_set():
                    return False
                part = parts[part_index]
                self.telegram.send_sms(
                    self.recipient_id,
                    part,
                    entities=sms_entities(part, first=part_index == 0, code=code),
                    copy_code=code if part_index == len(parts) - 1 else None,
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
