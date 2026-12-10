# hermes-plugin-line-whitelist

> **English** · [繁體中文](README_zh-TW.md)

Admin-approved access control for the LINE gateway of [Hermes Agent](https://github.com/NousResearch/hermes-agent).
Instead of a static `LINE_ALLOWED_*` env list, strangers and new groups land in a pending queue, an admin
approves or ignores them from a card or a web console, and every change to who may talk to the bot has to
be confirmed on an approval channel.

What you get:

- **Whitelist with a pending queue.** Unknown DMs, groups and rooms are queued; an admin approves them
  from a card (LINE, Telegram or Discord) or from the web console tab.
- **Per-group modes.** A group is either open to everyone or limited to listed members, with an optional
  "@ the bot to get a reply" rule per group.
- **Confirmation for every change.** In-chat admin commands (`授權本群`, `授權 @member`, `開放全員`,
  `取消授權`, `名單`) and the `line_whitelist` agent tool only *queue* a change; it applies when an admin
  taps ✅ on an approval channel or confirms it in the web console. Requests expire after 24 hours.
- **Passive group context.** Unmentioned messages in authorized groups are kept as context for the next
  @-turn, including recent images and files.
- **Web console.** A "LINE whitelist" tab in the Hermes dashboard: pending items, groups and members,
  DM users, ignored sources, a 7-day audit log and settings. The design notes are in
  [`docs/line-console/`](docs/line-console/README.md).
- **Telegram `/line` panel.** Browse and edit LINE groups from Telegram.

The bot's user-facing text (cards, replies, console) is in Traditional Chinese.

## How it is packaged

The repository holds five Hermes user plugins:

| Directory | Kind | Role |
|---|---|---|
| `platforms/line` | platform override | subclass of the bundled LINE adapter: whitelist, pending queue, in-chat commands, mention gating, passive context, the `line_whitelist` tool |
| `platforms/telegram` | platform override | subclass of the bundled Telegram adapter: approval cards and the `/line` panel |
| `platforms/discord` | platform override | subclass of the bundled Discord adapter: approval cards (plus optional `? ` / `?? ` choice buttons, see its README) |
| `line-whitelist` | dashboard | the web console tab |

The three `platforms/*` entries **replace Hermes' built-in LINE, Telegram and Discord adapters** with
subclasses of them. Each one re-runs upstream's own `register()` with only the adapter class swapped, and
if it fails to import against your Hermes version it logs an ERROR and registers the stock adapter instead,
so the platform stays up without the extras. Because they override core adapters, this is not a plugin for
the official Hermes plugin catalog; install it from this repository.

You only need the Telegram or Discord override if you want approval cards there. Without them, use LINE
cards and the web console.

## Requirements

- A recent Hermes Agent with user platform plugins (`$HERMES_HOME/plugins/platforms/<name>/`). CI runs the
  tests daily against upstream `main`.
- A LINE Messaging API channel already working with Hermes (`LINE_CHANNEL_ACCESS_TOKEN`,
  `LINE_CHANNEL_SECRET`, webhook reachable from LINE).
- Bash for `install.sh` (Linux or macOS host).

## Install

```bash
git clone https://github.com/sam7894604/hermes-plugin-line-whitelist "${HERMES_HOME:-$HOME/.hermes}/line-whitelist-plugin"
bash "${HERMES_HOME:-$HOME/.hermes}/line-whitelist-plugin/install.sh"   # symlinks into $HERMES_HOME/plugins (idempotent)
hermes plugins enable line-whitelist platforms/line platforms/telegram platforms/discord
hermes plugins list        # every entry should show as loaded
hermes gateway restart     # and restart the dashboard if it runs as its own service
```

Update with `git -C "${HERMES_HOME:-$HOME/.hermes}/line-whitelist-plugin" pull` and a gateway restart.
Leave out `platforms/telegram` or `platforms/discord` from `plugins enable` if you don't use them.

## Setup

1. **Turn off allow-all.** Make sure `LINE_ALLOW_ALL_USERS` is unset or `false`; otherwise every source is
   authorized and the whitelist does nothing. Ids already in `LINE_ALLOWED_USERS` / `LINE_ALLOWED_GROUPS` /
   `LINE_ALLOWED_ROOMS` keep access. Edits to those keys in `$HERMES_HOME/.env` take effect without a restart; the
   web console shows such chats as managed in `.env` and cannot remove them.
2. **Name at least one LINE admin** (a LINE `U…` user id) in `config.yaml`:

   ```yaml
   platforms:
     line:
       admins: ["U0123456789abcdef0123456789abcdef"]
   ```

   Admins can always talk to the bot, can use the in-chat commands, and get LINE confirmation cards in
   their 1:1 chat with the bot. Everything else can be edited later in the web console under 設定.
3. **Choose who gets cards on other platforms** (optional):

   ```yaml
   platforms:
     line:
       card_admins:
         telegram: ["123456789"]          # Telegram user ids
         discord: ["112233445566778899"]  # Discord user ids
       unauthorized_notify: "telegram:123456789"   # optional: where plain-text notices go
       approval_channels: {line: true, telegram: true, discord: false}
   ```

   Cards go to each platform's card admins in their 1:1 chat with the bot, plus the `unauthorized_notify`
   target when it is on that platform. A platform where nobody is named gets **no card**.
4. **Keep the agent tool LINE-only.** `line_whitelist` is a plugin toolset, and Hermes turns plugin
   toolsets on by default for platforms that have not recorded them. Add `line_whitelist` to
   `known_plugin_toolsets.<platform>` for every other platform (or save that platform once in
   `hermes tools`), and keep it in `platform_toolsets.line`. Calls from non-admins and from delegated
   subagents are refused either way.

Runtime state (pending and ignored sources, queued changes, seen group members, the audit log) is kept in
`$HERMES_HOME/line_whitelist_state.json`; the whitelist itself stays in `config.yaml` under
`platforms.line`. The full permission flow is in [`platforms/line/PERMISSIONS.md`](platforms/line/PERMISSIONS.md)
(Chinese).

## Things to know before you turn it on

- **LINE cards cost push quota.** A card in an admin's LINE chat is a push message, and push messages count
  toward your LINE Official Account's monthly message allowance (see LINE's pricing for your region; the free
  plan's allowance is small). Every new stranger or group and every queued change sends one card per LINE
  admin. If that matters, set `approval_channels.line: false` and approve from Telegram, Discord or the web
  console. Normal bot replies use the free reply token where possible.
- **The home channel is not a card target.** Earlier versions fell back to Hermes' home channel
  (`LINE_HOME_CHANNEL`, `TELEGRAM_HOME_CHANNEL`, `DISCORD_HOME_CHANNEL`) when a platform had no named admin.
  That posted group names and ids into what is often a group chat where nobody could press the buttons.
  Now a platform without a named recipient gets no card. If nothing at all could be sent and only the LINE
  home channel is configured, it receives a one-line notice with no names or ids, asking an admin to open
  the web console.
- **People who are not card admins** get a message telling them only card admins can act, with their own
  Telegram or Discord id, so they can ask an admin to add them in the web console's settings.
- **Startup cost.** User platform plugins load eagerly, so the three overrides add roughly half a second to
  a `hermes` start that runs plugin discovery. The gateway imports them anyway.

## Tests

`tests/` are pytest files for Hermes' own test runner. `ci/run-against-hermes.sh` copies the plugins and
tests into a Hermes checkout and runs them in Hermes' canonical test environment:

```bash
ci/run-against-hermes.sh                       # clones upstream main into .hermes-upstream/
ci/run-against-hermes.sh /path/to/hermes-agent # against an existing checkout
HERMES_REF=v1.2.3 ci/run-against-hermes.sh     # against a release tag
```

GitHub Actions runs the same script on every push and daily against upstream `main`.

## License

[MIT](LICENSE)
