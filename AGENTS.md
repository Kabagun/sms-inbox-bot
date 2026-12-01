# Repository instructions

## Release audience

- Telegram bot audience: `owner-only`.

<!-- codex-config:bots:begin -->
<!-- codex-config:source bots/AGENTS.md -->

## Navigation
- Use buttons for all user navigation and actions. Keep slash commands out of menus, help and notifications; retain `/start` only for Telegram's Start button.
- Reply keyboard: stable, collapsible main navigation; change it only with interaction mode and restore it on exit. No `is_persistent=True` in ordinary menus.
- Inline buttons: current-message actions and contextual Back within the section. Keep main navigation in the reply keyboard; edit the current message when possible.
## Forms and editors
- Keep cancellation only in the reply keyboard. Use one bound form message: edit it when possible; otherwise remove it before replacement. If removal fails, do not create a duplicate.
## Releases
- Use release announcements only for changes visible to other users of a component marked `shared` in the repository's `AGENTS.md`. Record the audience for each component outside this block. For `owner-only` or unspecified audiences, use normal deployment and verification.
- For an eligible release, get approval for the exact final message in Russian before deployment unless waived. Renew approval for substantial edits. Deploy, verify the release, then send through that component's authorized broadcaster. Honor suppression, postponement and customization. Skip rollbacks.
- Explain user benefits with readable spacing, grouped bullets and restrained emoji; technical details only when useful. Send silently when supported or required, idempotently once per version; retry only failed recipients. Report only sent/failed counts to the owner.
<!-- codex-config:bots:end -->
