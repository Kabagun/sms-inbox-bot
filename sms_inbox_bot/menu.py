import json
import re
from collections import Counter
from hashlib import sha256
from html import escape
from uuid import uuid4

from .clients import ApiError, Router, Stream, Telegram, copy_button


SUBSCRIPTIONS = "Подписки"
HELP = "Помощь"
LINK = "Моя ссылка"
APPLICATIONS = "Заявки"
PUBLIC_HELP_URL = "https://github.com/Kabagun/sms-inbox-bot#send-a-message"
MAIN_KEYBOARD = {
    "keyboard": [[{"text": SUBSCRIPTIONS}, {"text": HELP}]],
    "resize_keyboard": True,
}


def help_view(
    router_public_origin: str | None, *,
    device_url: str | None = None, service: str = "example", sender: str = "EXAMPLE",
    display_sender: bool = False,
) -> dict:
    origin = router_public_origin or "https://sms.example.com"
    endpoint = escape(device_url or f"{origin}/v1/sms/<device-token>")
    guide = f"{router_public_origin}/" if router_public_origin else PUBLIC_HELP_URL
    example = json.dumps(
        {"service": service, "sender": sender, "text": "Ваш код: 4837"},
        ensure_ascii=False, indent=2,
    )
    copy_link = (
        copy_button("Копировать адрес POST", device_url) if device_url
        else copy_button("Копировать ссылку", guide)
    )
    device_hint = (
        "Это персональный адрес приёма. " if device_url
        else "Получите персональный адрес у владельца потока. "
    )
    sender_hint = (
        "<code>sender</code> — подпись, которая будет видна в Telegram.\n\n"
        if display_sender else
        "<code>sender</code> — зарегистрированный отправитель. "
        "Если у потока один отправитель, это поле можно опустить.\n\n"
    )
    return {
        "text": (
            "<b>Как отправить сообщение</b>\n\n"
            f"<code>POST {endpoint}</code>\n"
            "<code>Content-Type: application/json</code>\n\n"
            f"<pre>{escape(example, quote=False)}</pre>\n\n"
            "<code>service</code> — имя зарегистрированного потока. "
            "<code>text</code> — полный текст сообщения. "
            f"{sender_hint}"
            "Дополнительно можно передать <code>received_at</code> "
            "(ISO 8601 с часовым поясом) и <code>device_id</code> "
            "(идентификатор источника для защиты от повторов).\n\n"
            f"{device_hint}"
            "Чтобы сообщения приходили сюда, включите поток в «Подписках»."
        ),
        "parse_mode": "HTML",
        "protect_content": bool(device_url),
        "link_preview_options": {"is_disabled": True},
        "reply_markup": {
            "inline_keyboard": [[
                {"text": "Инструкция", "url": guide},
                copy_link,
            ]],
        },
    }


def private_chat_id(sender: dict, chat: dict) -> int | None:
    user_id = sender.get("id")
    if (
        type(user_id) is int and 0 < user_id < 2**52
        and chat.get("type") == "private" and chat.get("id") == user_id
    ):
        return user_id
    return None


def device_view(url: str, *, rotated: bool = False) -> dict:
    heading = "Ссылка обновлена" if rotated else "Твой адрес для отправки SMS"
    note = "\n\nОбнови адрес в своих автоматизациях." if rotated else ""
    return {
        "text": f"<b>{heading}</b>\n\n<code>{escape(url)}</code>{note}",
        "parse_mode": "HTML",
        "link_preview_options": {"is_disabled": True},
        "reply_markup": {"inline_keyboard": [
            [copy_button("Копировать адрес POST", url)],
            [{"text": "Перевыпустить ссылку", "callback_data": "device:confirm"}],
        ]},
    }


def stream_key(stream_id: str) -> str:
    return sha256(stream_id.encode()).hexdigest()[:32]


def subscription_view(streams: list[Stream]) -> dict:
    if not streams:
        return {"text": "Нет доступных подписок.", "reply_markup": {"inline_keyboard": []}}

    service_counts = Counter(stream.service for stream in streams)
    buttons = []
    for stream in streams:
        name = stream.service
        if service_counts[name] > 1:
            name = f"{name} ({stream.id})"
        status = "Включено" if stream.enabled else "Выключено"
        target = "0" if stream.enabled else "1"
        buttons.append([{
            "text": f"{name} · {status}",
            "callback_data": f"sub:{target}:{stream_key(stream.id)}",
        }])
    return {"text": SUBSCRIPTIONS, "reply_markup": {"inline_keyboard": buttons}}


class Menu:
    def __init__(
        self, router: Router, telegram: Telegram, recipient_id: int, *,
        router_public_origin: str | None = None,
        device_url: str | None = None, help_service: str = "example", help_sender: str = "EXAMPLE",
        manage_device: bool = False, admin: bool = False, display_sender: bool = False,
    ) -> None:
        self.router = router
        self.telegram = telegram
        self.recipient_id = recipient_id
        self.router_public_origin = router_public_origin
        self.device_url = device_url
        self.help_service = help_service
        self.help_sender = help_sender
        self.manage_device = manage_device
        self.display_sender = display_sender
        self.keyboard = MAIN_KEYBOARD
        if manage_device:
            rows = (
                [[{"text": SUBSCRIPTIONS}, {"text": LINK}], [{"text": APPLICATIONS}, {"text": HELP}]]
                if admin else [*MAIN_KEYBOARD["keyboard"], [{"text": LINK}]]
            )
            self.keyboard = {**MAIN_KEYBOARD, "keyboard": rows}

    def _is_recipient(self, sender: dict, chat: dict) -> bool:
        return private_chat_id(sender, chat) == self.recipient_id

    def welcome(self, text: str = "В «Подписках» можно выбрать, какие SMS получать здесь.") -> None:
        self.telegram.call(
            "sendMessage", chat_id=self.recipient_id, text=text, reply_markup=self.keyboard,
        )

    def handle(self, update: dict) -> None:
        if "message" in update:
            self._handle_message(update["message"])
        elif "callback_query" in update:
            self._handle_callback(update["callback_query"])

    def _handle_message(self, message: dict) -> None:
        if not self._is_recipient(message.get("from", {}), message["chat"]):
            return
        text = message.get("text", "")
        if text.partition(" ")[0] == "/start":
            self.welcome()
        elif text == SUBSCRIPTIONS:
            try:
                view = subscription_view(self.router.streams())
            except ApiError:
                view = {"text": "Подписки сейчас недоступны. Попробуйте позже."}
            self.telegram.call("sendMessage", chat_id=self.recipient_id, **view)
        elif text == HELP:
            self._show_help()
        elif text == LINK and self.manage_device:
            try:
                view = device_view(self.router.device_url())
            except ApiError:
                view = {"text": "Ссылка пока недоступна. Попробуй позже."}
            self.telegram.call("sendMessage", chat_id=self.recipient_id, protect_content=True, **view)

    def _show_help(self) -> None:
        try:
            url = self.router.device_url() if self.manage_device else self.device_url
        except ApiError:
            url = None
        view = help_view(
            self.router_public_origin, device_url=url, service=self.help_service,
            sender=self.help_sender, display_sender=self.display_sender,
        )
        self.telegram.call("sendMessage", chat_id=self.recipient_id, **view)

    def _handle_callback(self, query: dict) -> None:
        message = query.get("message", {})
        if not self._is_recipient(query.get("from", {}), message.get("chat", {})):
            return
        query_id = query["id"]
        if message.get("date") == 0:
            self._answer(query_id, "Открой раздел снова.")
            return

        action, _, data = query.get("data", "").partition(":")
        if action == "device" and self.manage_device:
            self._handle_device(query_id, message["message_id"], data)
            return
        target, _, key = data.partition(":")
        if action != "sub" or target not in {"0", "1"} or len(key) != 32:
            self._answer(query_id, "Откройте «Подписки» снова.")
            return
        try:
            streams = self.router.streams()
            for index, stream in enumerate(streams):
                if stream_key(stream.id) == key:
                    enabled = target == "1"
                    if stream.enabled != enabled:
                        streams[index] = self.router.subscribe(stream.id, enabled)
                    break
        except ApiError:
            self._answer(query_id, "Не удалось обновить подписку. Откройте список снова.")
            return

        self.telegram.call(
            "editMessageText", chat_id=self.recipient_id, message_id=message["message_id"],
            **subscription_view(streams),
        )
        self._answer(query_id)

    def _handle_device(self, query_id: str, message_id: int, action: str) -> None:
        if action == "confirm":
            operation_id = uuid4().hex
            view = {
                "text": "Старый адрес перестанет принимать SMS. Перевыпустить ссылку?",
                "reply_markup": {"inline_keyboard": [
                    [{"text": "Перевыпустить", "callback_data": f"device:rotate:{operation_id}"}],
                    [{"text": "Назад", "callback_data": "device:show"}],
                ]},
            }
        elif action == "show" or re.fullmatch(r"rotate:[a-f0-9]{32}", action):
            rotating = action.startswith("rotate:")
            try:
                url = self.router.rotate_device(action.split(":")[1]) if rotating else self.router.device_url()
            except ApiError:
                self._answer(query_id, "Шлюз не ответил. Нажми ту же кнопку ещё раз.")
                return
            view = device_view(url, rotated=rotating)
        else:
            self._answer(query_id, "Открой «Моя ссылка» снова.")
            return
        self.telegram.call(
            "editMessageText", chat_id=self.recipient_id, message_id=message_id, **view,
        )
        self._answer(query_id)

    def _answer(self, query_id: str, text: str = "") -> None:
        self.telegram.call("answerCallbackQuery", callback_query_id=query_id, text=text)
