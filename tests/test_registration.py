import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from threading import Event, Timer
from unittest.mock import Mock, patch

from sms_inbox_bot.__main__ import Settings, poll_delivery, serve
from sms_inbox_bot.accounts import Accounts
from sms_inbox_bot.clients import ApiError, ProvisionedAccount, Router, RouterProvisioner, Telegram
from sms_inbox_bot.delivery import DeliveryReceipts
from sms_inbox_bot.menu import APPLICATIONS, HELP, LINK, SUBSCRIPTIONS, Menu
from sms_inbox_bot.registration import REQUEST_ACCESS, RegistrationMenu
from test_bot import APP, RECEIVED_AT, fake_api


ADMIN = 123456
APPLICANT = 123457
SECOND_APPLICANT = 123458
CONTROL_TOKEN = "c" * 43
OWNER_TOKEN = "o" * 43
USER_TOKEN = "u" * 43
SECOND_TOKEN = "v" * 43
PERSONAL_URL = "https://sms.example.net/v1/sms/" + "x" * 43
NEW_URL = "https://sms.example.net/v1/sms/" + "y" * 43
SECOND_URL = "https://sms.example.net/v1/sms/" + "z" * 43


def message(chat_id, text, *, from_id=None, chat_type="private"):
    return {"message": {
        "text": text,
        "from": {"id": from_id or chat_id, "first_name": "Synthetic", "username": "synthetic"},
        "chat": {"id": chat_id, "type": chat_type},
    }}


def callback(chat_id, data, *, from_id=None):
    return {"callback_query": {
        "id": "synthetic-callback",
        "from": {"id": from_id or chat_id},
        "data": data,
        "message": {"message_id": 42, "chat": {"id": chat_id, "type": "private"}},
    }}


class RegistrationTests(unittest.TestCase):
    def setUp(self):
        work = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(work) / "accounts.sqlite3"
        self.accounts = self.enterContext(closing(Accounts(self.path)))
        self.telegram = Mock(spec=Telegram)
        self.admin_router = Mock(spec=Router)
        self.admin_router.token = OWNER_TOKEN
        self.user_router = Mock(spec=Router)
        self.second_router = Mock(spec=Router)
        self.user_router.device_url.return_value = PERSONAL_URL
        self.second_router.device_url.return_value = SECOND_URL
        self.provisioner = Mock(spec=RouterProvisioner)
        self.provisioner.provision.return_value = ProvisionedAccount(USER_TOKEN, "sms", "sms")
        admin = Menu(self.admin_router, self.telegram, ADMIN, manage_device=True, admin=True)
        self.menu = RegistrationMenu(self.accounts, self.provisioner, self.telegram, admin, self.for_user)

    def for_user(self, account):
        router = self.user_router if account.chat_id == APPLICANT else self.second_router
        return Menu(
            router, self.telegram, account.chat_id, manage_device=True, display_sender=True,
            help_service=account.service, help_sender=account.sender,
        )

    def request_access(self, chat_id=APPLICANT):
        self.menu.handle(message(chat_id, REQUEST_ACCESS))
        return self.accounts.for_chat(chat_id)

    def test_registration_requires_private_chat_and_requests_access_once(self):
        self.menu.handle(message(APPLICANT, REQUEST_ACCESS, chat_type="group"))
        self.assertIsNone(self.accounts.for_chat(APPLICANT))
        self.telegram.call.assert_not_called()

        self.menu.handle(message(APPLICANT, "/start"))
        welcome = self.telegram.call.call_args.kwargs
        self.assertEqual(welcome["reply_markup"]["keyboard"], [[{"text": REQUEST_ACCESS}]])
        self.assertIsNone(self.accounts.for_chat(APPLICANT))

        account = self.request_access()
        notice = self.telegram.call.call_args_list[-2].kwargs
        self.assertEqual(notice["chat_id"], ADMIN)
        approval = notice["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        self.assertEqual(approval, f"approve:{account.profile_id}")
        self.assertLessEqual(len(approval), 64)
        self.assertIsNone(account.app_token)
        self.telegram.reset_mock()

        self.assertEqual(self.request_access().profile_id, account.profile_id)
        self.assertEqual(self.telegram.call.call_count, 1)
        self.assertEqual(self.telegram.call.call_args.kwargs["chat_id"], APPLICANT)
        self.telegram.reset_mock()
        for text in (HELP, LINK, SUBSCRIPTIONS, APPLICATIONS):
            self.menu.handle(message(APPLICANT, text))
        self.menu.handle(callback(APPLICANT, approval))
        self.menu.handle(callback(ADMIN, approval, from_id=APPLICANT))
        self.menu.handle(callback(APPLICANT, "device:rotate:" + "a" * 32))
        self.telegram.call.assert_not_called()
        self.provisioner.provision.assert_not_called()
        self.user_router.device_url.assert_not_called()
        self.user_router.rotate_device.assert_not_called()

    def test_approval_recovers_from_ambiguous_provisioning_and_survives_restart(self):
        account = self.request_access()
        self.request_access(SECOND_APPLICANT)
        action = callback(ADMIN, f"approve:{account.profile_id}")
        self.provisioner.provision.side_effect = [
            ApiError("Router", "connection failed"), ProvisionedAccount(USER_TOKEN, "sms", "sms"),
        ]

        self.menu.handle(action)
        self.assertIsNone(self.accounts.for_chat(APPLICANT).app_token)
        self.menu.handle(action)
        self.assertEqual([call.args for call in self.provisioner.provision.call_args_list],
                         [(account.profile_id,), (account.profile_id,)])
        with closing(Accounts(self.path)) as reopened:
            approved = reopened.for_chat(APPLICANT)
            self.assertEqual(approved.app_token, USER_TOKEN)
            self.assertNotIn(USER_TOKEN, repr(approved))
            self.assertIsNone(reopened.for_chat(SECOND_APPLICANT).app_token)
            self.assertTrue(approved.approval_notified)
        self.telegram.reset_mock()

        self.menu.handle(action)
        self.assertEqual(self.provisioner.provision.call_count, 2)
        self.assertEqual([call.args[0] for call in self.telegram.call.call_args_list],
                         ["editMessageText", "answerCallbackQuery"])
        self.menu.handle(message(APPLICANT, LINK))
        reply = self.telegram.call.call_args.kwargs
        self.assertEqual(reply["chat_id"], APPLICANT)
        self.assertTrue(reply["protect_content"])
        self.assertEqual(reply["reply_markup"]["inline_keyboard"][0][0]["copy_text"],
                         {"text": PERSONAL_URL})

    def test_approved_user_rotates_only_their_link_after_confirmation(self):
        for chat_id, token in ((APPLICANT, USER_TOKEN), (SECOND_APPLICANT, SECOND_TOKEN)):
            account = self.request_access(chat_id)
            self.accounts.approve(account.profile_id, ProvisionedAccount(token, "sms", "sms"))
        self.telegram.reset_mock()

        self.menu.handle(message(SECOND_APPLICANT, "/start"))
        keyboard = self.telegram.call.call_args.kwargs["reply_markup"]["keyboard"]
        self.assertEqual(keyboard, [
            [{"text": SUBSCRIPTIONS}, {"text": HELP}],
            [{"text": LINK}],
        ])
        self.menu.handle(message(ADMIN, "/start"))
        keyboard = self.telegram.call.call_args.kwargs["reply_markup"]["keyboard"]
        self.assertEqual(keyboard, [
            [{"text": SUBSCRIPTIONS}, {"text": LINK}],
            [{"text": APPLICATIONS}, {"text": HELP}],
        ])

        self.menu.handle(callback(APPLICANT, "device:confirm"))
        confirm = self.telegram.call.call_args_list[-2].kwargs
        self.assertIn("Старый адрес перестанет", confirm["text"])
        operation = confirm["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        self.assertRegex(operation, r"^device:rotate:[a-f0-9]{32}$")
        self.user_router.rotate_device.assert_not_called()
        self.user_router.rotate_device.side_effect = [
            ApiError("Router", "connection failed"), NEW_URL, NEW_URL,
        ]

        for _ in range(3):
            self.menu.handle(callback(APPLICANT, operation))
        self.assertEqual([call.args for call in self.user_router.rotate_device.call_args_list],
                         [(operation.rsplit(":", 1)[-1],)] * 3)
        self.second_router.rotate_device.assert_not_called()
        self.admin_router.rotate_device.assert_not_called()
        result = self.telegram.call.call_args_list[-2].kwargs
        self.assertEqual(result["chat_id"], APPLICANT)
        self.assertEqual(result["reply_markup"]["inline_keyboard"][0][0]["copy_text"],
                         {"text": NEW_URL})

        self.user_router.device_url.return_value = NEW_URL
        self.menu.handle(message(APPLICANT, HELP))
        self.assertIn(NEW_URL, self.telegram.call.call_args.kwargs["text"])
        self.menu.handle(message(SECOND_APPLICANT, HELP))
        self.assertIn(SECOND_URL, self.telegram.call.call_args.kwargs["text"])
        self.assertNotIn(NEW_URL, self.telegram.call.call_args.kwargs["text"])

    def test_approval_rejects_credentials_that_belong_to_another_account(self):
        account = self.request_access()
        other = self.request_access(SECOND_APPLICANT)
        self.accounts.approve(other.profile_id, ProvisionedAccount(SECOND_TOKEN, "sms", "sms"))
        for token in (OWNER_TOKEN, SECOND_TOKEN):
            with self.subTest(token=token):
                self.provisioner.provision.return_value = ProvisionedAccount(token, "sms", "sms")
                with self.assertLogs("sms_inbox_bot", level="ERROR") as events:
                    self.menu.handle(callback(ADMIN, f"approve:{account.profile_id}"))
                self.assertIsNone(self.accounts.for_chat(APPLICANT).app_token)
                self.assertNotIn(token, events.output[0])


class ManagedRouterTests(unittest.TestCase):
    def test_provision_read_and_rotate_use_their_distinct_bearers(self):
        profile = "a" * 32
        operation = "b" * 32
        calls = []

        def respond(method, path, authorization, _payload):
            calls.append((method, path, authorization))
            responses = {
                ("PUT", f"/internal/v1/inbox-bot/profiles/{profile}"): {
                    "app_token": USER_TOKEN, "service": "sms", "sender": "sms",
                },
                ("GET", f"{APP}/device"): {"device_webhook_url": PERSONAL_URL},
                ("PUT", f"{APP}/device/rotation/{operation}"): {"device_webhook_url": NEW_URL},
            }
            body = responses.get((method, path))
            return (200, body) if body else (404, None)

        with fake_api(respond) as base:
            provisioned = RouterProvisioner(base, CONTROL_TOKEN).provision(profile)
            router = Router(base, provisioned.app_token)
            self.assertEqual(router.device_url(), PERSONAL_URL)
            self.assertEqual(router.rotate_device(operation), NEW_URL)
        self.assertEqual([call[2] for call in calls], [
            f"Bearer {CONTROL_TOKEN}", f"Bearer {USER_TOKEN}", f"Bearer {USER_TOKEN}",
        ])

    def test_delivery_receipts_are_isolated_even_when_two_inboxes_share_a_message_id(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        stop = Event()
        telegram = Mock(spec=Telegram)
        message = {
            "id": "shared-id", "stream_id": "example", "service": "sms",
            "sender": "DEMO", "text": "Synthetic SMS", "received_at": RECEIVED_AT,
        }
        acknowledgements = []

        with closing(Accounts(work / "accounts.sqlite3")) as accounts:
            a = accounts.request(APPLICANT, "Synthetic first")
            b = accounts.request(SECOND_APPLICANT, "Synthetic second")
            accounts.request(SECOND_APPLICANT + 1, "Synthetic pending")
            accounts.approve(a.profile_id, ProvisionedAccount(USER_TOKEN, "sms", "sms"))
            accounts.approve(b.profile_id, ProvisionedAccount(SECOND_TOKEN, "sms", "sms"))
        with closing(DeliveryReceipts(work / f"receipts-{a.profile_id}.sqlite3")) as receipts:
            receipts.record_part("shared-id", 1)

        def respond(method, path, authorization, _payload):
            if method == "GET" and path == f"{APP}/inbox?limit=25":
                messages = [] if authorization == f"Bearer {OWNER_TOKEN}" else [message]
                return 200, {"messages": messages}
            if method == "DELETE" and path == f"{APP}/inbox/shared-id":
                acknowledgements.append(authorization)
                if len(acknowledgements) == 2:
                    stop.set()
                return 204, None
            return 404, None

        with fake_api(respond) as base:
            settings = Settings("unused", OWNER_TOKEN, ADMIN, base, work, provisioning_token=CONTROL_TOKEN)
            timeout = Timer(4, stop.set)
            timeout.start()
            try:
                poll_delivery(settings, Router(base, OWNER_TOKEN), telegram, stop)
            finally:
                timeout.cancel()
                timeout.join()
        self.assertEqual(acknowledgements, [f"Bearer {USER_TOKEN}", f"Bearer {SECOND_TOKEN}"])
        telegram.send_sms.assert_called_once()
        self.assertEqual(telegram.send_sms.call_args.args[0], SECOND_APPLICANT)

    def test_running_bot_provisions_after_approval_and_delivers_to_the_new_account(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        stop = Event()
        bot_path = "/bot12345:synthetic"
        sent = []
        approval = None
        complete = set()

        def respond(method, path, authorization, payload):
            nonlocal approval
            if path == f"{bot_path}/getUpdates":
                offset = payload.get("offset", 1)
                updates = {
                    1: message(APPLICANT, REQUEST_ACCESS),
                    2: callback(ADMIN, approval),
                    3: message(APPLICANT, LINK),
                }
                batch = [{"update_id": offset, **updates[offset]}] if offset in updates else []
                return 200, {"ok": True, "result": batch}
            if path == f"{bot_path}/sendMessage":
                sent.append(payload)
                if payload["chat_id"] == ADMIN and "Запрос доступа" in payload["text"]:
                    approval = payload["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
                if PERSONAL_URL in payload["text"]:
                    complete.add("link")
                if complete == {"link", "ack"}:
                    stop.set()
                return 200, {"ok": True, "result": {"message_id": len(sent)}}
            if path.startswith(bot_path):
                return 200, {"ok": True, "result": True}
            if method == "PUT" and path.startswith("/internal/v1/inbox-bot/profiles/"):
                self.assertEqual(authorization, f"Bearer {CONTROL_TOKEN}")
                self.assertEqual(path.rsplit("/", 1)[-1], approval.partition(":")[2])
                return 200, {"app_token": USER_TOKEN, "service": "sms", "sender": "sms"}
            if path == f"{APP}/device" and authorization == f"Bearer {USER_TOKEN}":
                return 200, {"device_webhook_url": PERSONAL_URL}
            if path == f"{APP}/inbox?limit=25":
                messages = []
                if authorization == f"Bearer {USER_TOKEN}" and "ack" not in complete:
                    messages = [{
                        "id": "test-delivery", "stream_id": "example", "service": "sms",
                        "sender": "DEMO", "text": "Synthetic SMS for approved user",
                        "received_at": RECEIVED_AT,
                    }]
                return 200, {"messages": messages}
            if method == "DELETE" and path == f"{APP}/inbox/test-delivery":
                self.assertEqual(authorization, f"Bearer {USER_TOKEN}")
                complete.add("ack")
                if complete == {"link", "ack"}:
                    stop.set()
                return 204, None
            return 404, None

        with fake_api(respond) as base:
            settings = Settings(
                "12345:synthetic", OWNER_TOKEN, ADMIN, base, work,
                provisioning_token=CONTROL_TOKEN,
            )
            with patch("sms_inbox_bot.__main__.Telegram", return_value=Telegram(settings.telegram_token, base)):
                timeout = Timer(6, stop.set)
                timeout.start()
                try:
                    serve(settings, stop)
                finally:
                    timeout.cancel()
                    timeout.join()
        self.assertEqual(complete, {"link", "ack"})
        private_link = [payload for payload in sent if PERSONAL_URL in payload["text"]]
        sms = [payload for payload in sent if "Synthetic SMS for approved user" in payload["text"]]
        self.assertEqual([payload["chat_id"] for payload in private_link], [APPLICANT])
        self.assertEqual([payload["chat_id"] for payload in sms], [APPLICANT])


if __name__ == "__main__":
    unittest.main()
