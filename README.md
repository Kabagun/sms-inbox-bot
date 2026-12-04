# SMS Inbox Bot

SMS Inbox Bot delivers incoming messages from SMS Router to private Telegram chats. The configured owner can approve new accounts when member registration is enabled. The **Подписки** button lists the streams granted to the current account. Tap a stream to turn delivery on or off.

The **Помощь** button shows the JSON format for submitting messages and offers a shareable setup link. When configured with a personal device URL, it displays and copies that URL only in the recipient's private chat.

## Send a message

Get a personal device URL and the registered stream name from the SMS Router stream owner. Use HTTPS and send a JSON request to the device URL. The hostname and token below are placeholders.

```http
POST https://sms.example.com/v1/sms/<device-token>
Content-Type: application/json
```

```json
{
  "service": "example",
  "sender": "EXAMPLE",
  "text": "Your verification code: 4837"
}
```

Use the exact registered `service` and put the full message in `text`. The `sender` field must match a registered sender. You can omit it when the stream has one sender, or omit `service` when the sender matches exactly one registered stream for this device. SMS Router also accepts optional `received_at` (timezone-qualified ISO 8601) and `device_id` (a deduplication input).

For a newly approved account, use the default `sms` service. It accepts a `sender` label for display in Telegram, which can be omitted. The default stream starts subscribed.

The stream must be shared with the bot's router app and enabled under **Подписки** to receive new messages in Telegram. Share the setup page or this guide. Send credential-bearing device URLs only to their designated users.

## Configure

Use Python 3.11 or newer. The bot uses the standard library and requires no package installation.

Create a Telegram bot, then open its private chat from the recipient account and tap **Start**. Register a dedicated app with SMS Router and grant it the streams this bot should offer. Supply the following settings through the process environment or an environment file outside the checkout.

| Variable | Value |
| --- | --- |
| `TELEGRAM_BOT_TOKEN` | Token for this Telegram bot |
| `TELEGRAM_RECIPIENT_ID` | Positive numeric Telegram user ID of the owner and sole administrator |
| `SMS_ROUTER_APP_TOKEN` | Scoped bearer token for the owner's existing router app |
| `SMS_INBOX_BOT_PROVISIONING_TOKEN` | Optional dedicated router provisioning bearer. Enables the approval flow and link management. |
| `SMS_ROUTER_BASE_URL` | Router base URL, defaults to `http://127.0.0.1:18090`. Use HTTPS when connecting over an untrusted network. |
| `SMS_ROUTER_PUBLIC_ORIGIN` | Optional public HTTPS origin of SMS Router, used for the endpoint example and the shareable setup link. Uses this document's guide when unset. |
| `SMS_ROUTER_DEVICE_URL` | Optional owner HTTPS ingestion URL in single-user mode, including its device token. Store it outside the checkout with the other credentials. |
| `SMS_ROUTER_HELP_SERVICE`, `SMS_ROUTER_HELP_SENDER` | Optional registered service and sender shown in the bot's JSON example |
| `SMS_INBOX_STATE_DIR` | Writable directory for delivery receipts, defaults to `state/` in the working directory |

### Registration

Provide the dedicated provisioning bearer through a protected environment file after SMS Router enables managed profiles and binds the owner's existing app to its device. The owner keeps the same app token and inbox. Users tap **Запросить доступ** in a private chat. The owner can approve each request from the prompt or **Заявки**. An approved account receives a dedicated app credential and opens its own device link through **Моя ссылка** in its private chat.

**Перевыпустить ссылку** asks for confirmation and replaces the old device URL. Update every automation that used the previous URL. Retries of the same confirmation use the same rotation ID. The owner and each member have separate delivery receipts. Preserve the state directory across updates because it also holds approved profiles and their scoped router credentials. Restrict access to this directory to the bot's Unix account.

The provisioning bearer is used for `PUT /internal/v1/inbox-bot/profiles/{profile_id}`. Device lookup and rotation use the selected user's app bearer on `GET /internal/v1/app/device` and `PUT /internal/v1/app/device/rotation/{operation_id}`.

## Run

From the checkout, with the settings loaded into the environment, run:

```sh
python -m sms_inbox_bot
```

Run a single instance per Telegram bot and router app. Use a dedicated state directory for that pair and keep it across restarts. Telegram updates use long polling, so the bot token must have no webhook configured.

On a Linux host managed by systemd, point `WorkingDirectory` at the checkout and `ExecStart` at the host's Python 3.11 or newer with `-m sms_inbox_bot`. Use `EnvironmentFile` to load the credentials from a file readable only by the service manager, and set `Restart=on-failure`. Give the service account write access to its state directory.

## Delivery behavior

The owner and approved users can access the bot in their own private chats. Pending users can request access and see their request status. Each account's scoped router token controls which streams and inbox items it can access.

When the bot recognizes a numeric code, it shows the code on a separate first line for the Telegram chat preview, highlights it in the SMS quote, and offers **Копировать код**. For a long SMS split across multiple messages, the separate code line and copy button appear on the last part. The service and sender appear below the quote in the first part. Telegram displays the delivery time. The bot acknowledges the inbox item after Telegram confirms every part. Local receipts store item IDs and progress without retaining SMS text. If delivery fails, the bot retries with backoff while the item is available under the router's retention policy. Telegram's rate-limit delay is honored.

If Telegram accepts a message and the response is lost or the process stops before saving the receipt, the next attempt may deliver that part again. Keep the router's inbox IDs stable for pending items.

## Verify locally

```sh
python -m unittest discover -s tests -v
```

The tests use loopback HTTP doubles and synthetic SMS content and credentials. They cover subscriptions, deliveries, owner approval, account isolation, and the scoped device endpoints.
