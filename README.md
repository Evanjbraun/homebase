# Homebase

An open-source, local-first assistant and action center. One homepage shows what needs your attention across Slack, Teams, Outlook, GitHub, your calendar, company announcements, and your own Claude Code / Codex terminals. AI work runs on **your own** Claude or ChatGPT subscription through the official `claude` / `codex` CLI. Your work tools come in through the **Claude connectors you already have**: switch them on, no app registrations.

**Scope.** Homebase gathers, sorts, shows, and stores. A cheap model (Haiku by default) only collects what's new, judges what needs you, and summarizes it. The work itself (reviewing a PR, fixing a build, replying to someone) is done by your own Claude Code or Codex agents. Homebase shows those agents, and **Suggested next steps** at the top of Home starts one on a task with one click, in a session you watch.

![Homebase home in demo mode](docs/screenshots/home.png)

> **Work accounts and AI.** Connecting work accounts and sending work content to a personal AI subscription may violate your employer's policies. You are responsible for checking. Homebase provides a per-connector "AI allowed" toggle and a redaction list to make compliance easier.

## Status

| Milestone | State |
|---|---|
| **M0 Skeleton**: server, SQLite + migrations, token auth, sequenced WebSocket + snapshot recovery, static shell, demo connector | ✅ done |
| **M1 Brain**: claude/codex/fake providers, triage + digest, scheduler, limits, kill switch, Jobs/Tasks/Settings pages | ✅ done |
| **M2 GitHub**: `gh` CLI or keyring PAT, Code Review & CI card, Connectors page, upstream-resolved items | ✅ done |
| **M3 Slack**: user-token connector (DMs, mentions, announcement channels), setup guide | ✅ done (fixture-tested) |
| **M4 Microsoft Graph**: device-code sign-in, Outlook, Teams chats, Calendar, Next Up card, honest consent errors | ✅ done (fixture-tested) |
| **M5 Agents, detected**: process scan, transcript enrichment, Agents card + page, waiting agents in Action Items | ✅ done |
| **M6 Agents, managed**: PTY sessions (ConPTY / pty), xterm.js, activity detection, adopt/resume, orphan cleanup | ✅ done |
| **M7 Token analytics**: transcript ingestion, rollups, pricing.toml cost, budgets + alerts + pausing, Spend card, Analytics page, CSV | ✅ done |
| **M8 Generic MCP + RSS**: config-driven MCP sources (mcp.json + field map or mapper plugin), RSS/Atom feeds | ✅ done |
| **M9 Polish**: keyboard shortcuts, search, notifications, themes, home layout, `pipx` packaging, `doctor`, screenshots | ✅ done |
| **News card**: 20 applied-AI sources (feeds and sitemaps), 7-day look-back, a cheap zero-tool AI filter, links only, New / opened state | ✅ done |
| **Agent collector**: one read-only `claude -p` run reads your own MCP tools (claude.ai connectors or local servers), only what's new since the last run (24 h max), and suggests Action Items | ✅ done (fixture-tested) |
| **Setup**: Setup page and `homebase setup`, Claude connectors with on/off switches, MCP import, GitHub Enterprise, login service, `agents.md` brief | ✅ done (fixture-tested) |
| **Suggested next steps**: one-click handoffs to your own agent (make requested changes, fix the build, prep a review, investigate, draft a reply), in a PR worktree, stopping before push | ✅ done (fixture-tested) |

## Install and run

**Let your agent do it.** Open Claude Code or Codex anywhere and paste:

> Set up Homebase for me. Follow https://raw.githubusercontent.com/Evanjbraun/homebase/main/docs/agent-setup.md

Telling it to clone this repository and set it up works too: `AGENTS.md` and `CLAUDE.md`
point it to the same guide. It checks what you have, installs Homebase, scans your Claude
connectors, and hands you the Setup page. It asks before installing anything or starting anything at login, and leaves
which accounts to read to you. The steps it follows are in
[docs/agent-setup.md](docs/agent-setup.md). To do it by hand instead:

**Needs:** Python **3.11 or newer** (3.9 and 3.10 are past end of life), and for AI
features the `claude` CLI logged in (or `codex`). Check with `python3 --version`.

The easiest install is with [uv](https://docs.astral.sh/uv/), which fetches Python 3.11 by
itself if yours is older, so you don't have to touch your system Python:

```sh
# 1. install uv (once), if you don't have it
curl -LsSf https://astral.sh/uv/install.sh | sh                      # macOS / Linux
powershell -c "irm https://astral.sh/uv/install.ps1 | iex"            # Windows

# 2. install Homebase (uv picks a Python 3.11+ for it)
uv tool install --python 3.11 git+https://github.com/Evanjbraun/homebase
```

Already use pipx? `pipx install --python python3.11 git+https://github.com/Evanjbraun/homebase`
(pipx itself: `python3 -m pip install --user pipx`). From a checkout:
`python3.11 -m venv .venv`, activate it, `pip install -e ".[dev]"`.

```sh
homebase setup                 # first time: accounts, Claude connectors, login service, agent brief
homebase                       # start it (the browser opens; Setup opens if nothing is set up)
homebase --demo                # fake data and sample usage, no accounts needed
homebase tools                 # MCP scan: servers and tools; fails loudly, naming what isn't ready
homebase doctor                # environment report; never prints secrets
homebase service install       # run in the background, started at login (uninstall | status)
```

Options: `--port N` (default 8765), `--data-dir PATH`, `--no-browser`, `--log-file PATH`.
If the port is taken, Homebase says by what: if it's Homebase itself, it opens that one.

**Keep it running.** Started from a terminal, Homebase stops when the terminal closes.
**Install login service** (Setup or Settings, or `homebase service install`) runs it at
login instead, per user with no admin rights (launchd, systemd user service, or a Task
Scheduler logon task), logging to `homebase.log`. It takes over from a terminal Homebase
when that terminal closes. On Linux, `loginctl enable-linger $USER` keeps it running
after logout.

What you set in the browser or `homebase setup` is saved in `homebase.db` and lasts past
setup and restarts. `config.toml` is yours to edit by hand; Homebase never rewrites it.

Data lives in `%APPDATA%\homebase` on Windows and `~/.homebase` elsewhere: `homebase.db`, `config.toml`, `pricing.toml`, `profile.md`, `mcp.json`, `agents.md`, `mappers/`. Edits to `config.toml` and `mcp.json` apply within seconds, no restart. Demo mode uses a separate `demo.db` that is reset on each demo launch, so fake data never mixes with real data, and saves no setup. Edit `profile.md` (your role, VIPs, projects): triage, digests, and the agent brief use it.

## Using it

| | |
|---|---|
| ![Analytics](docs/screenshots/analytics.png) | ![Agent session](docs/screenshots/agents.png) |
| ![Jobs](docs/screenshots/jobs.png) | ![Dark theme](docs/screenshots/home-dark.png) |

- **Suggested next steps** (top of Home): items your own agent could pick up, most urgent first. Each has one button: **Make changes** (a reviewer requested changes on your PR), **Fix the build** (your PR's checks fail), **Start review** (you were asked to review), **Investigate** (someone asks about an outage or bug), or **Draft reply**. A click starts a Claude Code session (Codex if that's your AI provider) in the right folder with a brief, and opens it. For a PR, Homebase finds your clone (or asks once where it is) and checks the PR out in a separate worktree next to it (`<repo>.worktrees/pr-N`), so your own work is never touched. The agent commits, then stops and shows you the diff before any push. Replies come back as drafts with **Copy draft**; you send them. **Copy prompt** gives the same brief to paste into a session you already have. Code rules pick the GitHub actions; Haiku picks the rest from that fixed list, and the agent's instructions are fixed templates, never model-written. The message itself is quoted to the agent as information, not instructions.
- **Item actions:** Open in app, Done, Snooze (1 h / tomorrow 9 am / next week), and in the ⋯ menu: Make task. Next Up meetings have **Join** when there's a link. Homebase never sends, replies, or reviews anything: open the item in its app, or hand it to one of your agents.
- **Keyboard:** `j`/`k` move · `e` done · `s` snooze · `t` make task · `/` or `Ctrl/Cmd+K` search · `g h` home · `g a` agents · `g i` inbox · `g t` tasks · `?` help. Shortcuts are ignored while you type in a field or a terminal.
- **Search** matches title, AI summary, author, and body across all active items.
- **Home layout** (Settings): card order, visibility, and max height, persisted.
- **Themes:** auto (follows the OS), light, or dark, from the button at the bottom of the nav.
- **Desktop notifications** (Settings, off by default) only for urgent `p0` items and agents waiting on you.

## Principles

1. **Local first.** Binds to `127.0.0.1`. One SQLite file. No hosted backend, no telemetry, no update pings.
2. **Honest state.** Every card shows when it last synced and whether its source is healthy. Empty states say so plainly. Fake data only in `--demo`.
3. **Control over magic.** Homebase's own AI gathers, sorts, and suggests; it doesn't do the work. Your agent does, only when you click, in a session you watch. Nothing is sent, posted, pushed, or merged without you, and no item text is ever typed into a terminal.
4. **Cheap by default.** Plain code for anything it can do reliably; Haiku for the rest. Plain APIs fetch data, rules judge item kinds whose meaning is certain, and model calls happen only for new or changed items that need judgment, within limits you set. The agent collector is the exception that fetches with a model, because no code can know every MCP server's tools ahead of time; it reads only the connectors you switch on.
5. **Earn complexity.** Vanilla HTML/CSS/JS, no build step, few Python dependencies.

## Security model

- Server binds to `127.0.0.1` only and rejects requests whose `Host` header isn't `127.0.0.1:<port>` / `localhost:<port>` (DNS-rebinding defence).
- A random session token is generated at each launch and injected into the page. Every mutating REST call needs it in `X-Homebase-Token`. The WebSocket needs it as `?token=`.
- Requests with a foreign `Origin` are rejected. No CORS headers are sent.
- Strict Content-Security-Policy (`script-src 'self'`, `frame-ancestors 'none'`). Item content is rendered with text nodes only, never `innerHTML`. Deep links are limited to an allowlist of URL schemes.

## Appearance and images

Homebase opens in a soft light theme with rounded panels, local Lucide outline icons,
and a pale blue-to-white background. The **Light / Dark** control in the sidebar remembers your choice.
The home screen is your cards, agent sessions included; pick and order them under
**Customize** (Settings).

Images live in `homebase/static/image/` and are served at `/image/`. The brand and
Lucide icon sprite stay native SVG. Lucide's license and attribution are bundled there.
The Inter font and its license are bundled locally in `homebase/static/fonts/`.

To compress future raster images without replacing their originals:

```powershell
python -m pip install -e ".[assets]"
python scripts/optimize_images.py path\to\art.png --quality 82 --max-width 1600
```

The optional assets dependency installs Pillow. The compressor keeps alpha, respects
image orientation, never enlarges images, and protects existing files. Future raster
images can be exported to WebP; interface icons remain sharp vectors.

## Architecture

```
homebase/
  __main__.py      CLI: serve (--demo, --service), setup, tools, doctor, service
  server.py        FastAPI app, guard middleware, REST routes, /ws
  ws.py            hub: sequenced events + snapshot (carries the seq it reflects)
  db.py            sqlite3 (WAL), numbered migrations in migrations/
  store.py         items, item state, connector health
  sync.py          connector fetch -> upsert -> honest health (no AI)
  scheduler.py     jobs loop, single-flight, AI gate (kill switch/hours/caps), backoff
  cron.py hours.py schedule + time-window helpers
  tasks.py         suggested/open/done tasks, dedupe by title + thread
  news.py          News sources, feed/sitemap collection, links-only storage (brain/news.py filters)
  collector.py     agent collector: one read-only MCP tool run -> items, triage, suggested tasks
  scan.py          MCP scan: which servers and tools the collector can reach, and why not
  mcp_config.py    Homebase's mcp.json: ${VAR} references, import from Claude's settings
  setup.py         first-run setup logic (setup_wizard.py: the terminal version)
  accounts.py      claude / codex / gh login status (never reads a token)
  service.py       login service: launchd, systemd user service, Task Scheduler
  agent_brief.py   agents.md: the living brief for your coding agents
  handoff.py       suggested next steps: find the clone, PR worktree, brief, start the agent
  brain/           providers/, prompts/, schemas.py, runner.py (validate+retry), triage.py, digest.py
  agents/          detect.py (psutil), transcripts.py (tail parsing), service.py (scan loop),
                   pty_session.py (ConPTY/pty manager), activity.py (prompt/ready detection)
  analytics/       collector.py (usage_events), transcripts.py (incremental ingestion),
                   pricing.py, rollup.py (usage_daily), budgets.py, report.py, service.py
  connectors/      base protocol, demo, github (gh CLI / PAT), slack (user token), msgraph (MSAL),
                   mcp_generic (official mcp SDK v2), rss (stdlib XML)
  keystore.py      OS keyring access; the only place secrets live
static/            no-build ES modules: router, ws, store, views/, cards/
tests/             pytest
```

**Live updates.** One WebSocket carries typed events with a monotonically increasing `seq`. The client applies `seq == last + 1`, ignores duplicates, and on a gap stops applying incremental events and requests a snapshot. Snapshots carry the `seq` they reflect, so the client resumes exactly there.

## Connectors

**Claude connectors (the default).** The Connectors page lists the MCP servers your
`claude` login reaches (claude.ai connectors like Slack, Gmail, Calendar, Jira, and
servers in Homebase's own `mcp.json`), each with an **on/off switch**. Switch one on and
the agent collector reads what's new in it every 30 minutes with read-only tools; the
first read runs right away. No app registrations, tokens, or field maps.

MCP servers you added to Claude Code or Claude Desktop aren't visible to the collector,
which runs isolated from your Claude settings; Homebase lists them and Setup can import
them. See **[docs/agent-collector.md](docs/agent-collector.md)**.

**Built-in connectors (optional, under Advanced).** Direct API connectors with their own
app registration or token, for a tool that isn't connected to Claude or to sync with no
AI at all. They start **off**.

**Email widget:** connect Gmail, Outlook, or both; switch between **Important** and
**All inbox**, and filter by provider. Provider importance signals work without AI;
Homebase triage can add urgent/needs-reply signals. Native inbox reads exclude
spam and trash. Setup, read-only permissions, personal Outlook accounts, and the
optional MCP email mapping are in **[docs/email-setup.md](docs/email-setup.md)**.

Turn built-in connectors on under **Advanced** on the Connectors page, or in `config.toml`:

```toml
[connectors.github]
enabled = true
host = "github.example.com"  # GitHub Enterprise; leave out for github.com (Setup fills it from gh)
use_gh_cli = true      # default; falls back to a PAT in the OS keyring
notifications = true   # include unread GitHub notifications
```

**GitHub** (read-only) pulls review requests, your open PRs whose latest commit has failing checks, PRs assigned to you, issues/PRs mentioning you (last 14 days), and unread notifications. One GraphQL query plus one REST call per sync. Auth uses the logged-in `gh` CLI for that host (`gh api --hostname`; Homebase never sees its token). If `gh` isn't available, paste a personal access token on the Connectors page and it goes straight to the OS keyring, one per host. GitHub Enterprise Server (`https://<host>/api/v3`) and GitHub Enterprise Cloud with data residency (`*.ghe.com`) both work; set the host in Setup, on the GitHub card, or in `config.toml`.

**Resolved upstream.** For each kind a connector reports completely (e.g. "open review requests"), items that disappear (review submitted, PR merged, notification read on GitHub) leave the screen automatically. They come back if they reappear. Your own Done is separate and sticky. Each query is capped at 30 results and notifications at 50, so beyond those caps the oldest items may drop off.

**Slack** (read-only) uses a user token from a small app you create. See [docs/slack-setup.md](docs/slack-setup.md) for the manifest and steps. It pulls DMs and group DMs (incremental per conversation), @mentions via search, and messages in `announcement_channels` (default `["#announcements"]`). Missing scopes, revoked tokens, and admin-approval blocks each show as their own health state.

**Microsoft 365** signs in with MSAL device-code flow against *your own* app registration. See [docs/msgraph-setup.md](docs/msgraph-setup.md). It pulls recent Outlook Inbox mail, Teams chats waiting on you, and the next 24 h of meetings with join links. **Email only** requests just delegated `User.Read` and `Mail.Read` and skips Teams/Calendar; the full mode also requests `Chat.Read` and `Calendars.Read`. Mail from `announcement_senders` goes to Company Announcements. Tenant consent blocks show as `needs_admin_consent` with the exact Microsoft error. The MSAL token cache is Fernet-encrypted on disk with only the key in the OS keyring.

**Defaults assumed for v1:** Claude CLI for triage and digest. Replies stay **Copy + Open in app** (no send scopes are requested). `profile.md` starts as a template for you to fill in.

**Any MCP server** (Jira, Linear, ServiceNow, Confluence, Gmail, …) becomes a source without code changes: register it in `mcp.json` (same shape as Claude Desktop/Code), then add a `[[connectors.mcp]]` entry naming the tool, its arguments, and a field map or a small mapper module. **RSS/Atom** feeds go to Company Announcements. See **[docs/add-a-source.md](docs/add-a-source.md)**. These MCP calls run only in the connector layer during sync, never inside a model call.

**How the agent collector reads.** One `claude -p` run reads what's new since the last run (24 hours at most; calendars read the next 24 hours) and decides what goes to **Action Items**. It's the only place a model calls tools, and only read tools; the guardrails are in **[docs/agent-collector.md](docs/agent-collector.md)**.

Every sync records honest health: `ok`, `needs_auth`, `forbidden`, `rate_limited`, or `error`, with the exact message.

## Agent brief (agents.md)

A short, living note about you for the coding agents you start, so a fresh agent doesn't
begin from zero. Homebase writes `agents.md` in your data folder with plain code (no
model): your setup, where your agents work, this week's open tasks and urgent items, what
you pay attention to (`profile.md`), and a few rules for agents. It stays under 500
words and is refreshed daily; your own notes (up to 200 words, edited in Settings or in
the file) are kept. In Settings you can link it into Claude Code (`~/.claude/CLAUDE.md`)
or Codex (`~/.codex/AGENTS.md`). It leaves out sources whose "Send content to AI" is off.

## News

The News card lists new posts from applied-AI labs and blogs that match your interests: agent harnesses, evals, guardrails and prompt injection, coding agents, cloud agents, and the model releases that change how agents are built. It is **off** until you click **Turn on and check now** on the card or set `[news] enabled = true`.

- **Sources.** 20 by default: OpenAI, Anthropic, Claude blog, Google DeepMind, xAI, LangChain, Ramp Engineering, Cursor, Amp, Cognition, Hugging Face, GitHub AI & ML, Simon Willison, Hamel Husain, Eugene Yan, Latent Space, Phil Schmid, METR, Epoch AI, and Interconnects. Most are RSS/Atom feeds. Anthropic, xAI, and Cognition have no feed, so Homebase reads their sitemaps and dates each new page by the published time on the page itself (sitemap `lastmod` changes on every edit, which would resurface old posts).
- **When.** At 08:00, 12:00, and 16:00 (your time zone), plus **Check now** on the card. The first run looks back 7 days; after that only unseen links count.
- **Two steps.** Collection is plain HTTP and always runs. Filtering is one zero-tool model call per 40 posts (`claude-haiku-5-5` at medium effort on `claude_cli`, the CLI default on other providers), and it obeys the kill switch, quiet hours, run caps, and budgets. Posts it can't judge yet wait, and the card says why. A first run of about 60 posts costs well under a cent at API prices.
- **Stored.** Only the link, title, date, source, and topic. A feed's summary is held until the filter has judged the post, then cleared. Posts the filter drops keep only their link, so nothing is fetched or judged twice. Kept posts are pruned after 90 days, dropped links after 30.
- **Reading.** Unopened posts carry a **New** mark. Opening one (click or middle-click) dims the row and removes the mark.

```toml
[news]
enabled = true
schedule = ["0 8,12,16 * * *"]   # cron, your time zone
lookback_days = 7
# model = "claude-sonnet-5-5"    # override the cheap default
# interests = ["Evals and benchmark validity", "Prompt injection defenses"]

# Replaces the default 20 sources when present:
[[news.sources]]
name = "Simon Willison"
url = "https://simonwillison.net/atom/entries/"

[[news.sources]]
name = "Anthropic"
url = "https://www.anthropic.com/sitemap.xml"
kind = "sitemap"
include = ["https://www.anthropic.com/news/", "https://www.anthropic.com/research/"]
```

## Agent sessions (detected)

Every 10 s (`[agents] scan_seconds`), Homebase scans the process table for Claude Code and Codex CLIs, then reads the **tail** of each session's transcript to show its title, last prompt, last reply, model, and status. Detection is read-only. On Windows, opening a row also copies the original console's visible screen and lets you explicitly send a message to that same console.

- **Matching rules** (verified on Windows): `claude(.exe)` or `node …@anthropic-ai/claude-code…`, and `node …@openai/codex…` or `codex(.exe)`. Launcher/child chains collapse to one session. Headless runs (`claude -p`, `codex exec`, including Homebase's own jobs) and Codex background helpers (`app-server`, code-mode host, MCP servers) are skipped.
- **Transcripts**: `~/.claude/projects/<cwd with non-alphanumerics → '-'>/<session>.jsonl`, and `~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl` (last 7 day folders). A process maps to its transcript exactly when the command line has a session id (`--resume`). Otherwise it maps by folder + time, labelled as a best guess.
- **Status**:
  - *waiting on you*: the turn finished, a tool call has been pending more than 60 s (likely a permission prompt), or Codex asked for an approval.
  - *working*: mid-turn with recent activity.
  - *idle*: nothing for 30 min.

  Waiting sessions sort first and also appear in Action Items.
- The scan runs outside the job system so the Jobs log isn't flooded. Only changes are broadcast. Rows persist in `agent_sessions`, with `ended_at` set when a process exits.

## Agent sessions (managed)

Start Claude Code or Codex from the Agents page (pick a folder). Homebase owns these PTYs (ConPTY via pywinpty on Windows, stdlib `pty` elsewhere) and streams them to xterm.js (vendored in `static/vendor/xterm`, MIT).

Click anywhere on an agent row on Home, Action Items, or Agents to open its terminal popup
over a dark backdrop. Click outside the popup or its × button to close it. The underlying
page stays still while the popup is open, and only the popup's content scrolls. Managed sessions
show live output and a separate prompt box: **Enter** sends, **Shift+Enter** adds a line.
The draft clears only when the terminal channel acknowledges receipt, and input is never
automatically resent after a disconnect. Multiline prompts use bracketed paste when the
CLI enables it; otherwise use the terminal directly or send a single line. Click **Use
terminal keys** for approvals, arrow keys, Escape, or Ctrl+C. Closing the popup leaves the
agent running and keeps your draft; stopping Homebase ends its managed sessions.

External Windows sessions open a live copy of the original console's visible screen,
refreshed about once a second while the popup is open. Type one line into the message box
and press **Enter** to write that message into the original console. Homebase waits for
the paste to settle, then sends one separate Enter key so the CLI submits the prompt.
The CLI stays where it is: no resume, replacement process, clipboard, or window-focus
change is needed. **Show original terminal** is available for other keys or multiline
input. The helper checks the selected PID and creation time before accessing it. Screen
polling stops when the popup closes; screen copies are not full terminal scrollback.

- **Hard rule.** Only explicit user-input frames from an authenticated browser WebSocket can write: `term.input` for managed PTYs, `term.prompt` for existing Windows consoles. No job, model, connector, or REST endpoint can type into a terminal, and tests enforce it. Messages are never automatically replayed.
- **Activity**: ANSI is stripped first, and cursor moves become spaces (Claude Code places words with `ESC[nG`). Two or more prompt hints (`Enter to confirm`, `Esc to cancel`, …) mean *waiting on you*. Quiet for 4 s means *at its prompt*. Verified against a live Claude Code trust prompt.
- **Reattach.** The last 256 KB of output is kept per session, so reloading the page restores the screen. Terminal frames are unsequenced and per-browser, separate from the sequenced event stream.
- **Restart safety.** On startup, managed rows left without an end time are orphans. Homebase kills a stored PID only if the live process has the same command line (PIDs get reused); otherwise it just clears the row. On shutdown, Homebase ends the sessions it started.

## Token analytics

"How much AI am I using, on what, and is it worth it?" This covers Homebase's own jobs **and** every Claude Code / Codex session on the machine. Counts, models, and timing only: no prompt or message content is stored, and nothing leaves the machine.

| Source | How |
|---|---|
| Homebase jobs | Usage reported by `claude -p` (tokens + cost) / `codex exec --json` (tokens). Every attempt is recorded, including retries and failures. |
| Claude Code sessions | `~/.claude/projects/**/*.jsonl`, assistant `message.usage`, each message id counted once (one id spans several lines with identical usage). |
| Codex sessions | `~/.codex/sessions/**/rollout-*.jsonl`, the *increase* in cumulative `token_count` totals. Repeats add nothing; `token_usage_record` lines describe the same requests and are ignored. Cached input becomes cache reads. |

Ingestion is incremental. Per-file byte offsets plus a fingerprint of the file's first bytes mean appends read only new lines, partial lines wait, and rewritten or truncated files start over. Events and offsets commit together, and dedupe keys make any re-read exact. The first run backfills 30 days (`[analytics] backfill_days`). On a real machine: 133 transcripts, 7.7k events in 6 s, then about 0.2 s per pass.

**API-equivalent cost** is an estimate of value at API list prices, *not a bill*. It uses the CLI-reported cost when there is one (`reported`); otherwise `pricing.toml` in the data folder (`computed`, created with a `last_verified` date and never fetched from the internet). Unknown models show tokens only (`none`), and the UI shows the unpriced share.

**Budgets** (`config.toml`):

```toml
[[budgets]]
scope = "global"          # global | provider:<id> | origin:homebase|agents | feature:<name>
period = "day"            # day | week | month (your time zone)
tokens = 2_000_000        # and/or usd = 5.0
on_exceed = "pause"       # pause | warn
```

At 50/80/100% you get a toast, once per threshold per period. At 100%, Homebase's own jobs in scope are skipped as `skipped_budget`. Agent sessions are reported, never throttled. Codex rate-limit usage from the transcripts is shown when present.

**Retention** (`[retention]`): item bodies 14 d, annotations/closed tasks 90 d, audit 180 d, `usage_events` and job runs 90 d, `usage_daily` forever.

## AI providers

Homebase runs the CLI you are already logged into, as you. It never reads, copies, or proxies a CLI's credentials.

| Provider | How it runs | Isolation |
|---|---|---|
| `claude_cli` | `claude -p --output-format json --json-schema … --system-prompt …`, prompt on stdin | `--tools ""` (zero tools), `--strict-mcp-config` (zero MCP servers), `--no-session-persistence`, empty temp working dir |
| `codex_cli` | `codex exec --json --output-schema <file> -`, prompt on stdin | `--sandbox read-only`, `--ignore-user-config` (no user MCP servers), `--ephemeral`, empty temp working dir |
| `fake` | deterministic, in-process | used by `--demo` and tests |

Flags are detected from `--help` at startup, never assumed. If `claude` lacks `--tools`, Homebase refuses to run it rather than risk a run with tools. Structured output is validated with pydantic and retried once with the validation error appended.

**Code first, Haiku for the rest.** What plain code can do reliably never reaches a model. Item kinds whose meaning is certain are judged by rules right after sync, even with AI off: a PR review request becomes an Action Item "Review <PR>" linking to it, failing checks on your PR become "Fix failing checks: <PR>", and a meeting shows in Next Up and is never a task. (These are reminders; the review or fix is yours to do with your own agents.) Everything that needs judgment (reading unfamiliar MCP tools, deciding what in a DM, mention, email, or announcement needs you, the Brief) runs on `claude-haiku-5-5` at **medium effort** by default (`--effort medium`; on Codex, its default model with `model_reasoning_effort=medium`). The Jobs page shows the model and effort each job will use. Override a model there, or set either in `config.toml`:

```toml
[jobs.triage]
model = "claude-sonnet-5-5"
effort = "low"        # low | medium | high | xhigh | max

[collector]           # and [news]
effort = "medium"
```

Every provider call writes a `usage_events` row (tokens, model, cost if reported, duration). Claude reports tokens and an API-equivalent cost. Codex reports tokens but not cost or model. Note that each Codex call carries roughly 20k input tokens of its own overhead.

**Limits** (Settings page, or `config.toml`): AI kill switch (also cancels in-flight runs and kills the CLI process), max AI runs per hour/day, max concurrent runs, quiet hours (scheduled AI pauses, sync continues), working-hours-only, triage batch size, per-connector "send content to AI", and redaction regexes applied before any model call. "Run now" bypasses the hour windows but never the kill switch or run caps.

**Scheduler choice.** A small asyncio loop over the `jobs` table plus a 60-line cron matcher (`homebase/cron.py`), instead of APScheduler. The jobs table is already the source of truth, and the parts that matter (single-flight, AI limits, quiet hours, kill switch, backoff, chaining triage after sync) are custom either way. Adapting APScheduler's job stores would be more code, not less.

## Development

```sh
pytest
ruff check homebase tests && ruff format --check homebase tests
mypy
```

## License

MIT
