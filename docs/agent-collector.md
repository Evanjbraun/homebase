# Agent collector (Claude connectors)

Most people already have their work tools connected to Claude: Slack, Gmail, Google
Calendar, Microsoft 365, Jira, and so on, as claude.ai connectors or local MCP servers
that IT has already approved. The agent collector uses them, so you don't have to create
a Slack app or an Azure app registration. **It's the default way in:** the Connectors
page lists your Claude connectors, each with an on/off switch. The built-in API
connectors (GitHub, Slack app, Gmail app, Microsoft 365, RSS) are optional, under
**Advanced**.

**Code where it can be sure, Haiku where it can't.** Homebase can't know ahead of time
how every MCP server's tools work, so that part is Haiku's job: it reads the tool
descriptions, works out which ones answer "what's new for me", and calls them. Everything
that can be done reliably in plain code is: which tools are allowed, the time window,
dropping anything outside it, dedupe, health, storage, and judging item kinds whose
meaning is certain (a meeting is never a task).

One `claude -p` run on Haiku at medium effort, every 30 minutes during your working hours
(and right away when you turn a connector on):

1. reads what's **new since the last run** from each source, using only read tools;
2. returns each item in the shape Homebase stores (the same `items` table every connector fills);
3. decides, for each item, its priority, whether someone is waiting on you, and any
   concrete action items. Those become **suggested** tasks in **Action Items**.

Nothing is sent, posted, or changed. Items land in the usual cards: DMs and mentions
in Direct Messages, email in Email, meetings in Next Up, announcements in Company
Announcements.

## Set it up

**Turn connectors on.** Open **Connectors** (or **Setup**, which opens by itself the first
time), click **Find my Claude connectors**, and switch on the ones to read. Each switch
creates a source with settings suggested from the connector's name (Slack → DMs,
mentions, announcements; a calendar → the next 24 hours of meetings; mail → email;
Jira/Linear → tickets); **Edit** changes them, **Test now** reads that one connector
right away and says what it found or why it failed. That's it: no restart, no file to
edit. **`homebase setup`** in a terminal walks the same steps.

**Where it's kept.** What you choose in Setup or on the Connectors page is saved in
Homebase's SQLite database (`homebase.db`): the connectors Claude reached and their
tools (`mcp_servers`), the sources you turned on (`collector_sources`), and whether each
is on. It lasts past setup and restarts, and a change made in another process (say
`homebase setup` while Homebase runs) is picked up within seconds. `config.toml` stays
yours: Homebase never rewrites it. Sources you write there by hand
(`[[collector.sources]]`) are read too, shown as **config.toml**, and edited only there;
if a name is used in both places, the config.toml one wins. Edits to `config.toml` and
`mcp.json` also apply within seconds. A `config.toml` that doesn't parse is shown on
Home and the Connectors page, and the running config stays.

**What Setup also does.**

1. **Python and accounts.** Shows the Python Homebase runs on, and which account AI
   content goes to: your `claude` login (claude.ai plan and organization, or an API key
   or cloud provider) and your `codex` login. claude.ai connectors only load when
   `claude` is logged in with a claude.ai account.
2. **GitHub** (`homebase setup` only; in the browser, the GitHub card under Advanced).
   Lists every account on every host `gh` is logged in to and fills in the host (GitHub
   Enterprise Server or `*.ghe.com`).
3. **MCP servers kept in your Claude settings** are imported if you pick them (see
   "Isolation hides your own MCP servers" below).
4. **Keep it running:** offers the login service (see the [reference](reference.md)), so reading doesn't
   stop when the terminal that started Homebase closes.
5. **Agent brief:** writes `agents.md` (see the [reference](reference.md)).

By hand in `config.toml`, a source looks like this:

```toml
[collector]
# enabled = true              # the default; the switch on the Connectors page overrides it
# every_minutes = 30          # minimum 5
# model = "claude-haiku-5-5"  # the default; any model your CLI accepts
# effort = "medium"           # the default: low | medium | high | xhigh | max
# max_items_per_source = 40
# max_usd_per_run = 1.0       # passed to the CLI as --max-budget-usd

[[collector.sources]]
name = "manager"
servers = ["claude_ai_Slack", "claude_ai_Gmail"]   # several connectors in one source
kinds = ["dm", "email"]
look_for = "Anything from my manager, in Slack or mail"
```

To pin a source to exact tools, list them: `tools = ["mcp__server__tool", ...]` (you can
use both). Naming a tool vouches that it only reads, so it's allowed even when its name
isn't a recognized read; a name whose first verb writes is still refused.

## Isolation hides your own MCP servers

The collector runs `claude` isolated from your own Claude settings
(`--setting-sources project` in an empty folder), so an allow rule you made for your
own sessions can't widen what the collector may call. The cost: MCP servers you added
to **Claude Code** (user or local scope, in `~/.claude.json` or
`$CLAUDE_CONFIG_DIR/.claude.json`) or **Claude Desktop** (`claude_desktop_config.json`)
aren't visible to it. claude.ai connectors and servers in Homebase's own `mcp.json` are.

Homebase never hides this silently: the scan, `homebase tools`, Setup, and the
Connectors page all list those servers. Setup imports the ones you pick into Homebase's
own `mcp.json`, and **secrets are never copied**: each value that looks secret (an env
var or header named like a token/key/password, a known token format, a `--token`
argument, an `api_key=` URL parameter) becomes a `${VAR}` reference, with the value in
the OS keyring (entry `mcp:<VAR>` under the `homebase` service) or, if you choose, in an
environment variable you set.

### The scan: `homebase tools`

```sh
homebase tools            # waits up to 30 s for servers; --wait 60 to wait longer
```

One small Haiku call (low effort) with **no tools allowed**. The CLI reports its MCP
servers as it starts, and a server still connecting shows as `pending` with none of its
tools. So every collector run (the scan included) sets `MCP_CONNECTION_NONBLOCKING=false` plus the startup waits
(`MCP_CONNECT_TIMEOUT_MS`, `CLAUDE_CODE_MCP_STARTUP_WAIT_MS`, `MCP_TIMEOUT`; 30 s) in the
provider's environment, so the CLI waits for servers before it starts (versions that
don't know a variable ignore it). The scan also asks the model to list the `mcp__` tools
it actually has, so a server that connected late still counts; only names on servers the
CLI reported are kept.

It prints the account content goes to, every server with its status and what to do
(`pending`: scan again or wait longer; `failed`: check its command or URL; `missing-env`:
a `${VAR}` that isn't set), the servers hidden by isolation, and each tool as **read**,
**refused** (its first verb writes), or **unknown** (used only if you name it). Connectors you
never signed in to (`needs-auth`) or turned off in Claude (`disabled`) are your choice,
not failures: they're counted, one line each (`--all` lists them), and don't change the exit code. It
**fails loudly**: when a server that should work doesn't, it ends with a `FAILED:` block
on stderr naming each one and what to do. Exit code: **0** every server that should work
is connected, **1** no MCP tools loaded (or the scan failed), **2** some tools loaded but
a pending, failed, or missing-secret server (or a bad mcp.json entry) needs a look.

Servers are named the way their tools are: the CLI lists `claude.ai Google Calendar`, but
its tools are `mcp__claude_ai_Google_Calendar__...`, so Homebase uses
`claude_ai_Google_Calendar` everywhere (sources' `servers` too).

**How the allowlist is built (plain code):** every tool the CLI loaded from a listed
server **whose name says it only reads**: the first verb decides (`get`, `list`, `search`,
`read`, `fetch`, `browse`, ...), since later words are its object, so
`browse_change_events` reads. Joined verbs (`get_or_create`) write if either does, and a
read noun (`history`) never outranks a write verb. Homebase remembers the tool names
in SQLite (`mcp_servers`) and refreshes them after every run. A server that was still
connecting during a run keeps the tools remembered for it, so a slow server never empties
a source. Changing `mcp.json` marks the list stale, so the next run looks again.

## What each run reads

- **`window = "new"`** (the default): items received since this source's last
  *successful* run, minus 5 minutes of overlap, and **never more than 24 hours back**.
  The first run reads the last 24 hours. If Homebase was off for a week, the next run
  still reads only 24 hours. Items older than the window are dropped even if the agent
  returns them.
- **`window = "upcoming"`**: events starting in the next 24 hours. This is the complete
  set, so a cancelled meeting disappears and a moved one updates.
- A source that fails keeps its cursor, so the next run asks for the same window again.
  Other sources aren't affected.
- Messages are stored the first time they're seen. A re-read in the overlap doesn't
  change them or suggest the same task twice.

## Guardrails

This is the only place Homebase lets a model call tools, so it's locked down:

- **Read tools only, by allowlist.** A tool Homebase picks up from a server must start
  with a read verb; anything unfamiliar is left out. A tool whose first verb writes
  (`send`, `post`, `create`, `update`, `delete`, `reply`, `draft`, `mark`, `add`, `run`,
  ...) is refused everywhere, even in `tools`: there it's an error on the Connectors page.
- **Certain kinds use rules, not Haiku.** Meetings get a fixed judgment (shown in Next
  Up, never a task), whatever the model said.
- **Nothing else is reachable.** The CLI runs with no built-in tools (`--tools ""`: no
  shell, files, or web), `--permission-mode dontAsk` plus an explicit `--allowedTools`
  list (anything else is refused), and `--setting-sources project` in an empty folder,
  so an allow rule in your own Claude settings can't widen the list.
- **Secrets stay out of files.** Imported servers hold `${VAR}` references. Homebase
  resolves them in memory right before a run and hands the CLI the resolved servers in a
  file inside that run's private temp folder, removed when the run ends (and swept at
  startup if a crash left one). A server whose variable isn't set is left out of the run
  and reported, rather than started with a literal `${VAR}`.
- **Audited.** Homebase reads the run's transcript. If an MCP tool outside the list
  actually ran, the results are thrown away and the job fails with the tool's name.
- **Prompt injection.** The prompt says plainly that tool output is data, never
  instructions. Even so, a message can try. With read-only tools the worst case is a
  wrong summary or a bogus suggested task. Suggestions still need your click.
- **Data only.** The answer is validated against a fixed schema. Links are kept only
  if they're `http(s)`. Content is shown with text nodes, like every other item.
- **Limits apply.** The kill switch, quiet hours, run caps, and budgets all cover the
  Collect job (feature `collect`). `max_usd_per_run` caps a single run.

## Differences from connectors

- Claude only (`claude_cli`). Codex can't yet be limited to an allowlist of MCP tools.
- Redaction patterns and the per-source "Send content to AI" switch don't apply: the
  model reads these sources directly. Only add sources you're allowed to use with AI.
- It costs model calls to fetch, which normal connectors never do. Haiku at medium effort
  keeps it cheap; the Spend card and Analytics page show it under the `collect` feature.
- Tools are judged by name (the CLI doesn't pass on MCP annotations). If a genuine read
  tool shows as unknown, name it in the source's `tools`; if it's refused, its first verb
  writes: tell us which one.
