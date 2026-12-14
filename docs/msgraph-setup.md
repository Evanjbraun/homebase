# Connect Microsoft 365 (Outlook, Teams, Calendar)

Homebase signs in to Microsoft Graph as **you**, with read-only delegated permissions, through an app registration that **you** own. It never sends mail, posts to Teams, or changes your calendar.

For the Email widget, account filters, Gmail, and personal Outlook accounts, see
[Email setup](email-setup.md). Select **Email only** on the Connectors page to request
just `User.Read` and `Mail.Read`; the other permissions below are for Teams and Calendar.

> **Check your employer's policy first.** Connecting work accounts and sending work content to a personal AI subscription may not be allowed. On the Connectors page you can untick **Send content to AI** to sync Microsoft 365 without any of it ever reaching a model.

## 1. Register an app (about 3 minutes)

1. Sign in to <https://entra.microsoft.com> → **Applications → App registrations → New registration**.
2. Name: `Homebase (personal)`. Supported account types: **Accounts in this organizational directory only**. Leave Redirect URI empty. **Register**.
3. Copy the **Application (client) ID**. If you want to pin the tenant, also copy the **Directory (tenant) ID**.
4. **Authentication** → *Advanced settings* → **Allow public client flows: Yes** → Save. Device-code sign-in needs this.
5. **API permissions** → **Add a permission** → **Microsoft Graph** → **Delegated permissions**, then add:
   - `User.Read`
   - `Mail.Read`
   - `Chat.Read`
   - `Calendars.Read`

   Many tenants let users consent to these themselves. If yours doesn't, ask an admin to **Grant admin consent**. Until they do, Homebase shows **Needs admin consent** with the exact Microsoft error (for example `AADSTS65001` or `AADSTS90094`).

Optional: `ChannelMessage.Read.All` (Teams channel posts as announcements) almost always needs admin consent, so v1 doesn't request it.

## 2. Sign in from Homebase

Connectors → **Microsoft 365**:

1. Tick **Enabled**.
2. Paste the client ID (and tenant, if you copied it) → **Save**.
3. **Sign in to Microsoft 365**. Homebase shows a short code. Open the link, enter the code, and approve.

The page updates by itself when you finish. Homebase then syncs right away.

**Where the sign-in lives.** MSAL's token cache is too large for Windows Credential Manager, so Homebase encrypts it (Fernet/AES) into `msgraph_cache.bin` in the data folder, and keeps only the encryption key in your OS keyring. Delete either one, or click **Sign out**, to forget the session.

## 3. Configure (optional)

`config.toml`:

```toml
[connectors.msgraph]
enabled = true
client_id = "00000000-0000-0000-0000-000000000000"   # or set it on the Connectors page
tenant = ""                                         # blank = organizations
announcement_senders = ["allcompany@example.com"]   # these emails go to Company Announcements
focused_only = false                                # fetch Focused + Other for All inbox
unread_only = false                                 # include read inbox messages
email_only = false                                  # true skips Teams/Calendar and their permissions
ai_allowed = true
```

## What gets pulled

| Card | Source | Window |
|---|---|---|
| Email (and Brief/Action Items via triage) | Recent Inbox mail; Important / All inbox toggle | last 7 days, up to 50 messages. Archived/deleted mail leaves on the next sync |
| Company Announcements | Unread mail from `announcement_senders` (ignores Focused) | last 7 days |
| Direct Messages | Teams 1:1 and group chats whose latest message is from someone else | last 3 days |
| Next Up | Calendar events (cancelled ones skipped), with the Teams join link | 30 min ago → next 24 h |

## API notes (checked against Microsoft Learn, not yet a live tenant)

- **Mail:** `$filter=receivedDateTime ge …` with `$orderby=receivedDateTime desc` follows the documented rule that `$orderby` properties must lead the `$filter`. `unread_only = true` adds `and isRead eq false`. Breaking the ordering rule returns `InefficientFilter`.
- **Chats:** `/me/chats` supports `$expand=lastMessagePreview`, `$orderby=lastMessagePreview/createdDateTime desc` (descending only), and `$top` up to 50, but the docs never show all three together. If Graph rejects the combination, Homebase retries without `$orderby` and sorts locally. System-event messages (`from: null`) and bot or app messages are skipped.
- **Calendar:** `calendarView` uses UTC `startDateTime`/`endDateTime` with `Prefer: outlook.timezone="UTC"`.
- **Consent:** delegated `User.Read`, `Mail.Read`, `Chat.Read` and `Calendars.Read` don't need admin consent by default. Your tenant's user-consent policy can still require it.
