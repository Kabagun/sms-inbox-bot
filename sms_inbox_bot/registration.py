import logging
import re
import sqlite3
from collections.abc import Callable

from .accounts import Account, Accounts
from .clients import ApiError, RouterProvisioner, Telegram
from .menu import APPLICATIONS, Menu, private_chat_id


LOG = logging.getLogger("sms_inbox_bot")
REQUEST_ACCESS = "Запросить доступ"
REQUEST_KEYBOARD = {"keyboard": [[{"text": REQUEST_ACCESS}]], "resize_keyboard": True}


def applicant_name(user: dict) -> str:
    names = [user.get(field) for field in ("first_name", "last_name")]
    name = " ".join(" ".join(n for n in names if isinstance(n, str)).split())[:64]
    username = user.get("username", "")
    if isinstance(username, str) and re.fullmatch(r"[A-Za-z0-9_]{1,32}", username):
        return f"{name} (@{username})" if name else f"@{username}"
    return name or "Пользователь Telegram"


def approve_button(account: Account) -> dict:
    return {
        "text": f"Одобрить · {account.display_name}",
        "callback_data": f"approve:{account.profile_id}",
    }


class RegistrationMenu:
    def __init__(
        self, accounts: Accounts, provisioner: RouterProvisioner, telegram: Telegram,
        admin: Menu, menu_for: Callable[[Account], Menu],
    ) -> None:
        self.accounts = accounts
        self.provisioner = provisioner
        self.telegram = telegram
        self.admin = admin
        self.menu_for = menu_for

    def handle(self, update: dict) -> None:
        query = update.get("callback_query")
        message = query.get("message", {}) if query else update.get("message", {})
        user = query.get("from", {}) if query else message.get("from", {})
        chat_id = private_chat_id(user, message.get("chat", {}))
        if chat_id is None:
            return

        if chat_id == self.admin.recipient_id:
            if query and query.get("data", "").startswith("approve:"):
                self._approve(query, message)
            elif not query and message.get("text") == APPLICATIONS:
                self.telegram.call("sendMessage", chat_id=chat_id, **self._applications())
            else:
                self.admin.handle(update)
            return

        account = self.accounts.for_chat(chat_id)
        if account and account.app_token:
            self.menu_for(account).handle(update)
        elif not query:
            self._handle_applicant(chat_id, user, message.get("text", ""), account)

    def _handle_applicant(
        self, chat_id: int, user: dict, text: str, account: Account | None,
    ) -> None:
        if text == REQUEST_ACCESS:
            account = self.accounts.request(chat_id, applicant_name(user))
            if not account.request_notified:
                self.telegram.call(
                    "sendMessage", chat_id=self.admin.recipient_id,
                    text=f"Запрос доступа от {account.display_name}\nTelegram ID {chat_id}",
                    reply_markup={"inline_keyboard": [[approve_button(account)]]},
                )
                self.accounts.record_request_notice(chat_id)
        elif text.partition(" ")[0] != "/start":
            return

        if account:
            message = "Заявка ждёт одобрения администратора."
        else:
            message = "Запроси доступ, чтобы получить свой адрес для отправки SMS."
        self.telegram.call("sendMessage", chat_id=chat_id, text=message, reply_markup=REQUEST_KEYBOARD)

    def _applications(self, *, heading: str | None = None) -> dict:
        pending = self.accounts.pending(15)
        if heading is None:
            heading = "Заявки на доступ" if pending else "Заявок на доступ пока нет."
        return {
            "text": heading,
            "reply_markup": {
                "inline_keyboard": [[approve_button(account)] for account in pending],
            },
        }

    def _approve(self, query: dict, message: dict) -> None:
        query_id = query["id"]
        profile_id = query["data"].partition(":")[2]
        account = (
            self.accounts.for_profile(profile_id)
            if message.get("date") != 0 and re.fullmatch(r"[a-f0-9]{32}", profile_id)
            else None
        )
        if account is None:
            self.telegram.call("answerCallbackQuery", callback_query_id=query_id, text="Открой «Заявки» снова.")
            return

        if not account.app_token:
            try:
                provisioned = self.provisioner.provision(profile_id)
            except ApiError:
                self.telegram.call(
                    "answerCallbackQuery", callback_query_id=query_id,
                    text="Шлюз не ответил. Нажми ту же кнопку ещё раз.",
                )
                return
            account = None
            if provisioned.app_token != self.admin.router.token:
                try:
                    account = self.accounts.approve(profile_id, provisioned)
                except sqlite3.IntegrityError:
                    pass
            if account is None:
                LOG.error("Router returned an already assigned account credential.")
                self.telegram.call(
                    "answerCallbackQuery", callback_query_id=query_id,
                    text="Шлюз не выдал отдельный доступ. Заявка осталась в списке.",
                )
                return

        if not account.approval_notified:
            try:
                self.menu_for(account).welcome("Доступ открыт. Нажми «Моя ссылка», чтобы получить адрес.")
            except ApiError as error:
                if error.retryable:
                    raise
                LOG.warning("%s. Approval was saved.", error)
            else:
                self.accounts.record_approval_notice(account.chat_id)
        self.telegram.call(
            "editMessageText", chat_id=self.admin.recipient_id, message_id=message["message_id"],
            **self._applications(heading=f"Доступ открыт для {account.display_name}."),
        )
        self.telegram.call("answerCallbackQuery", callback_query_id=query_id, text="Доступ открыт.")
