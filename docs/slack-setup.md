# Connect Slack

Homebase reads Slack with a **user token** from a Slack app that you create. Reading is all it does: no posting, no reactions, no marking as read.

> Your workspace may require an admin to approve new apps. If so, Homebase shows **Needs admin consent** on the Connectors page until it's approved.

## 1. Create the app (about 2 minutes)

1. Go to <https://api.slack.com/apps> → **Create New App** → **From an app manifest**.
2. Pick your workspace and paste this manifest:

```yaml
display_information:
  name: Homebase (personal)
  description: Read-only local dashboard of my DMs, mentions, and announcements.
oauth_config:
  scopes:
    user:
      - im:history
      - mpim:history
      - channels:history
      - groups:history
      - im:read
      - mpim:read
      - channels:read
      - groups:read
      - search:read
      - users:read
settings:
  org_deploy_enabled: false
  socket_mode_enabled: false
  token_rotation_enabled: false
```

3. **Install to Workspace** (or **Request to Install** if your workspace needs approval).
4. Under **OAuth & Permissions**, copy the **User OAuth Token** (starts with `xoxp-`).

The `*:read` scopes let Homebase list your conversations and resolve channel names. The `*:history` scopes read messages, `search:read` finds @mentions, and `users:read` shows names instead of IDs.

## 2. Give Homebase the token

Open Homebase → **Connectors** → **Slack** → tick **Enabled** → paste the token → **Save token**. It is stored only in your OS keyring (Windows Credential Manager, macOS Keychain, or Secret Service on Linux). It's never written to Homebase's database or config files.

## 3. Choose announcement channels (optional)

In `config.toml` (in `%APPDATA%\homebase` or `~/.homebase`):

```toml
[connectors.slack]
enabled = true
announcement_channels = ["#announcements", "#eng-all"]   # names or channel IDs
ai_allowed = true                                       # false = sync, but never send Slack content to AI
```

You must be a member of private announcement channels for Homebase to read them.

## What gets pulled

| Card | Source | Window |
|---|---|---|
| Direct Messages | DMs and group DMs (newest 40 conversations), excluding your own messages | last 3 days, then incremental |
| Direct Messages | @mentions of you anywhere (search) | last 7 days |
| Company Announcements | the channels above | last 7 days, then incremental |

Links open the message in Slack (desktop app if installed, otherwise the browser).

## How it reads Slack (and what's a best guess)

Checked against the Slack Web API reference (docs.slack.dev), but not yet against a live workspace:

- **Calls:** every call is a form-encoded `POST` with `Authorization: Bearer xoxp-…`. `auth.test` is documented as POST-only.
- **Which DMs get checked:** `conversations.list` doesn't sort by activity, and 1:1 DM objects carry no `updated` field (group DMs do). So each sync checks up to 40 conversations: ones with recent messages first, then group DMs updated recently, then the rest in rotation. A quiet DM is picked up within a few syncs, and `conversations.history` (Tier 3) stays well under its rate limit.
- **Mention search:** mentions come from `search.messages` (user token, Tier 2) with the query `<@YOUR_USER_ID> after:DATE`. The docs show `from:<@ID>` and `in:<@ID>` filters but not a bare mention. This is common practice but a best guess. If it returns nothing in your workspace, DMs and announcements still work.
- **Errors:** a `429` uses the `Retry-After` header (seconds). Token problems (`invalid_auth`, `token_revoked`, `token_expired`, `not_authed`) show as **Needs sign-in**; `missing_scope` shows as **Forbidden**.
