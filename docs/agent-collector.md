# Agent collector

Most people already have their work tools connected to Claude: Slack, Gmail, Google
Calendar, Microsoft 365, Jira, and so on, as claude.ai connectors or local MCP servers
that IT has already approved. The agent collector uses them, so you don't have to create
a Slack app or an Azure app registration.

**Code where it can be sure, Haiku where it can't.** Homebase can't know ahead of time
how every MCP server's tools work, so that part is Haiku's job: it reads the tool
descriptions, works out which ones answer "what's new for me", and calls them. Everything
that can be done reliably in plain code is: which tools are allowed, the time window,
dropping anything outside it, dedupe, health, storage, and judging item kinds whose
meaning is certain (a meeting is never a task).

One `claude -p` run on Haiku at medium effort, every 15 minutes during your working hours:

1. reads what's **new since the last run** from each source, using only read tools;
2. returns each item in the shape Homebase stores (the same `items` table every connector fills);
3. decides, for each item, its priority, whether someone is waiting on you, and any
   concrete action items. Those become **suggested** tasks in **Action Items**.

Nothing is sent, posted, or changed. Items land in the usual cards: DMs and mentions
in Direct Messages, email in Email, meetings in Next Up, announcements in Company
Announcements.

## Set it up

1. **Connect the tools in Claude.** claude.ai connectors (Settings → Connectors) are
   available to the `claude` CLI when you're logged in with that account. Local servers
   work too: `claude mcp add ...`, or list them in Homebase's own `mcp.json`.
2. **See what's connected:**

   ```sh
   homebase tools
   ```

   This makes one small Haiku call (low effort) with no tools allowed and prints every MCP
   tool the CLI loads, grouped by server, marking the ones Homebase refuses because the name
   looks like a write (send, post, create, delete, ...).
3. **Add the collector to `config.toml`** in your data folder:

   ```toml
   [collector]
   enabled = true
   # every_minutes = 15          # minimum 5
   # model = "claude-haiku-5-5"  # the default; any model your CLI accepts
   # effort = "medium"           # the default: low | medium | high | xhigh | max
   # max_items_per_source = 40
   # max_usd_per_run = 1.0       # passed to the CLI as --max-budget-usd

   [[collector.sources]]
   name = "slack"
   servers = ["claude_ai_Slack"]     # every read tool on this server; Haiku picks which to call
   kinds = ["dm", "mention", "announcement"]
   look_for = "DMs and group DMs to me, @mentions of me, and posts in #announcements"

   [[collector.sources]]
   name = "gmail"
   servers = ["claude_ai_Gmail"]
   kinds = ["email"]
   look_for = "Inbox email to me. Skip newsletters and receipts."

   [[collector.sources]]
   name = "calendar"
   servers = ["claude_ai_Google_Calendar"]
   kinds = ["meeting"]
   window = "upcoming"
   look_for = "My meetings, with the join link if there is one"
   ```

   Use the server names `homebase tools` printed; the ones above are examples. To pin a
   source to exact tools instead, list them: `tools = ["mcp__server__tool", ...]` (you can
   use both).

   **How the allowlist is built (plain code):** every tool the CLI loads from a listed
   server, minus any whose name looks like a write. Homebase remembers the loaded tool
   names in `collector_tools.json` in the data folder and refreshes it after every run, so a
   tool the server adds later is allowed from the next run. The very first run with a
   server-level source makes one small extra call with no tools allowed, just to learn the
   names.
4. **Restart Homebase.** Each source appears on the Connectors page as `<name> (agent)`
   with its own health and last-collected time. **Collect now** runs it immediately; the
   **Collect** job is also on the Jobs page.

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

- **Read tools only.** A tool whose name contains a write verb (`send`, `post`,
  `create`, `update`, `delete`, `reply`, `draft`, `archive`, `move`, `mark`, `add`,
  `react`, ...) is never allowed. Named in `tools`, it's an error on the Connectors page;
  found on a server, it's left out of the allowlist.
- **Certain kinds use rules, not Haiku.** Meetings get a fixed judgment (shown in Next
  Up, never a task), whatever the model said.
- **Nothing else is reachable.** The CLI runs with no built-in tools (`--tools ""`: no
  shell, files, or web), `--permission-mode dontAsk` plus an explicit `--allowedTools`
  list (anything else is refused), and `--setting-sources project` in an empty folder,
  so an allow rule in your own Claude settings can't widen the list.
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
- A tool is refused by name alone. If a genuine read tool is refused, its name contains
  a write verb; tell us which one.
