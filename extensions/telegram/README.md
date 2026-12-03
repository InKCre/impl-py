# Telegram Extension

Telegram is a private delivery inbox for saving useful content to InKCre. Send or forward a message directly to the configured bot; the bot does not join or collect the originating chat.

## Source configuration

Create one Source of type `extensions.telegram.source.Source` with:

- `bot_token`: token issued by [@BotFather](https://t.me/botfather)
- `bound_user_id`: the one numeric Telegram user ID admitted by this Source
- `download_attachments`: optional, defaults to `false`
- `mode`: `polling` by default, or `webhook` for a public HTTPS Core
- `webhook_secret`: required in webhook mode. Generate a random secret using
  Telegram's allowed characters (for example, `openssl rand -hex 32`).

Use one Telegram Source per bot. Telegram exposes one update queue and one webhook registration per bot.

### Polling

Run the ordinary `core.source.collect.v1` Job manually or from a user-configured Cron.
Telegram retains pending updates for up to 24 hours.

### Webhook

The selected Core must serve a public HTTPS URL that wakes it when a request arrives.
It must run the Telegram Extension and reach the shared database. Allow the exact
`POST /telegram/webhook` route through any proxy so Telegram can reach it without a
Peer JWT. The route validates Telegram's secret header itself.

1. Pause polling schedules for this Source and let any running collection finish.
   Run one last polling collection to commit and confirm pending updates.
2. Edit the existing Source to set `mode=webhook` and `webhook_secret`, keeping its
   other fields. The numeric Source ID stays the same.
3. Call the Bot API [`setWebhook`](https://core.telegram.org/bots/api#setwebhook)
   with `url` set to `https://<core>/telegram/webhook?source_id=<source-id>`,
   `secret_token` set to the Source's secret, `allowed_updates` set to
   `["message"]`, and `drop_pending_updates` set to `false`.
   Store both credentials privately.
4. Check the URL and delivery status with `getWebhookInfo`. Send the bot a
   private message from the bound user and confirm that its content appears in
   InKCre and that the bot reacts with 👍.

The Source skips polling Jobs in webhook mode. Core returns success after it records the
message or decides to ignore it, and returns an error on a transient processing failure.
Saved updates and their delivery receipts are committed together, so Telegram can
repeat a delivery after a timeout or a restart. Cold-start and proxy timeouts still
apply, and Telegram may stop retrying if the endpoint is unavailable for too long.

For a secret or URL change, update the Source as applicable and call `setWebhook`
again with the new values and `drop_pending_updates=false`. To switch back to polling,
call `deleteWebhook` with `drop_pending_updates=false`, then set `mode=polling`
and resume collection. Delete the bot's webhook registration before retiring the
Source or taking its Core off line permanently. Source edits and Core restarts do
not change registrations at Telegram.

## Saved content

- authored or forwarded text becomes ordinary `core.text.v1` or `core.html.v1` content;
- supported files become `extensions.telegram.attachment.v1` metadata, with captions as related ordinary text/HTML;
- with the default `download_attachments=false`, no bytes are downloaded;
- `POST /telegram/attachments/materialize` explicitly downloads one attachment into the Source's writable Storage; setting `download_attachments=true` invokes the same operation after metadata is committed.

Successfully committed messages receive a 👍 reaction. The bot replies only for `/start`, unsupported content, partial attachment materialization, or retryable failure. Existing `extensions.telegram.message.v1` Blocks from version `0.1.0` remain readable, but new collection does not create them.

Collect by sending private messages or forwarding from other chats. Webhook registration
is managed through the Bot API.
