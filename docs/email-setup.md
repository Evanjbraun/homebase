# Email: Gmail, Outlook, or an existing MCP source

The **Email** home widget combines connected inboxes. Select **Gmail**, **Outlook**,
**Other email (MCP)**, or **All accounts**. Both native providers can be enabled at once.
The selected account filter and **Important / All inbox** view survive restarts.

**Important** includes Gmail stars, importance labels and Primary inbox, Outlook
Focused Inbox, flags and high importance, plus Homebase's urgent triage or
needs-reply signal. Ordinary mail stays available under **All inbox**. These are
priority signals, not a guarantee of perfect classification. Provider signals work
with AI turned off. Homebase's existing per-connector **Send content to AI** control
also applies to email.

Native connectors read recent Inbox mail, excluding Spam/Junk, Trash, Sent and
Archive folders. They fetch the past seven days, including read messages. Gmail
fetches up to 100 messages; Outlook fetches up to 50. Local Done and Snooze continue
to work. They do not mark messages read in your provider. Open takes you to the
original email. Homebase requests no email send or modification scope.

## Gmail

1. Create a Google Cloud project and enable the **Gmail API**.
2. Configure the OAuth consent screen. For a project in Testing, add your Google
   account as a test user.
3. Create an OAuth client of type **Desktop app**. Copy its client ID and client secret.
4. In Homebase, open **Connectors → Gmail**, enable the connector, save the Google
   app details, then click **Connect Gmail**.
5. Complete Google's consent screen and return to Homebase. The connector syncs
   automatically after sign-in if enabled.

Google sign-in uses an expiring, single-use state value, PKCE (S256), and a loopback
callback at `http://127.0.0.1:<homebase-port>/api/connectors/gmail/callback`. The
client secret and refresh token live in the OS keyring; access tokens live only
in memory. The non-secret client ID is stored in local settings. Disconnect clears
Homebase's local session; you can also revoke the grant in your Google account.

The only Gmail scope is `https://www.googleapis.com/auth/gmail.readonly`. Google
classifies it as restricted. A distributed Homebase OAuth app needs the applicable
Google verification process; supplying your own Desktop app credentials is the
initial open-source setup. Testing-mode refresh tokens can expire after seven days
with Gmail scopes, requiring sign-in again. See Google's
[desktop OAuth guide](https://developers.google.com/identity/protocols/oauth2/native-app)
and [Gmail scope requirements](https://developers.google.com/workspace/gmail/api/auth/scopes).

## Outlook

Use **Connectors → Outlook / Microsoft 365** and the existing device-code sign-in.
See [Microsoft setup](msgraph-setup.md) for the app registration.

- For mail alone, select **Email only (skip Teams and Calendar)** before saving the
  app. This requests `User.Read` and `Mail.Read`, and avoids Teams/Calendar calls.
- For a personal Outlook/Hotmail account, register an app that supports personal
  Microsoft accounts, enter `common` as the tenant, and select Email only.
- For a work account, use your organization's tenant (or leave blank). Its consent
  policy may require an administrator's approval.
- Leave Email only off to keep Teams and Calendar as well. Changing the app,
  tenant, or permission mode clears the old session and requires a new sign-in.

New installations fetch both Focused and Other inbox mail so **All inbox** is
complete within the configured window. The Important view filters locally. To
retain the previous unread/Focused-only fetch behavior, configure:

```toml
[connectors.msgraph]
focused_only = true
unread_only = true
```

Either restriction also limits what is available under All inbox. Native sign-in
has fixture coverage; live authentication requires your provider app registration.

## Existing email MCP server

MCP is an optional transport for an email source. Homebase must configure and
authorize its own MCP server; server tool names, response schemas, and authentication
vary. See [Add a source](add-a-source.md). Configure a **read-only inbox-list tool**
with a query that excludes spam and trash. Use `kind = "email"` so its results appear
in this widget. Important can use mapped provider signals or Homebase triage.

Example mapping (adapt the server, tool and argument names to your actual server):

```toml
[[connectors.mcp]]
name = "personal-mail"
server = "your-email-server"
tool = "your_read_only_inbox_tool"
kind = "email"
complete = false  # keep false for paginated/partial tool responses
items_path = "messages"

[connectors.mcp.map]
external_id = "id"
title = "subject"
body = "snippet"
author = "sender"
url = "web_url"
received_at = "received_at"
thread_id = "thread_id"
email_important = "important"
email_is_read = "is_read"
email_reason = "importance_reason"
```

Boolean mappings accept booleans or `true` / `false` strings. Native providers never
route collection through a model; MCP calls likewise run only during connector sync.

When a Gmail page is truncated, Homebase does not resolve old emails just because
they are missing from that partial response. For complete snapshots, messages
removed from Inbox or aged out of the window disappear on the next sync. Cached
email remains local and follows Homebase's existing retention controls.
