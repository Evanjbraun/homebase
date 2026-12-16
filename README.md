# Homebase

One page for everything at work that needs you: messages, email, your calendar, pull requests
and builds, tickets, company announcements, and the Claude Code and Codex sessions you have
running. Homebase runs on your own computer, reads the Claude connectors you already have
(Slack, Gmail, Calendar, Jira, and more), and runs its AI on your own Claude or ChatGPT
subscription.

When something comes in that your coding agent could handle, such as a reviewer asking for
changes, a broken build, or your manager asking about last night's outage, Homebase suggests
it at the top of the page. One click starts your agent on it, in a session you watch.

![Homebase home in demo mode](docs/screenshots/home.png)

## What you get

- **Suggested next steps.** Make changes, Fix the build, Start review, Investigate, or Draft
  reply. Your agent does the work in a session you can watch. It stops before pushing
  anything, and replies come back as drafts for you to send.
- **Your work in one place.** Cards for direct messages, email, meetings (with Join links),
  code reviews and CI, action items, announcements, and AI news, plus a short Brief of what
  matters today. Choose and order the cards under Customize.
- **All your agents.** Every Claude Code and Codex session on your computer, whether it's
  working or waiting on you. Open its terminal, or start a new one in any folder.
- **AI spend.** Tokens and estimated cost for Homebase and your own agent sessions, with
  budgets.
- **Search, keyboard shortcuts, light and dark themes,** and desktop alerts for urgent items.

| | |
|---|---|
| ![Analytics](docs/screenshots/analytics.png) | ![Agent session](docs/screenshots/agents.png) |
| ![Jobs](docs/screenshots/jobs.png) | ![Dark theme](docs/screenshots/home-dark.png) |

## What you need

- Windows, macOS, or Linux.
- [Claude Code](https://docs.claude.com/en/docs/claude-code/setup), logged in with your
  claude.ai account. Codex works too for sorting and summaries.
- Python 3.11 or newer, or [uv](https://docs.astral.sh/uv/), which brings its own.
- Optional: the [GitHub CLI](https://cli.github.com/) (`gh`), logged in, for pull requests.

## Install

**Let your agent do it.** Open Claude Code or Codex and paste:

> Set up Homebase for me. Follow https://raw.githubusercontent.com/Evanjbraun/homebase/main/docs/agent-setup.md

It checks what you have, installs Homebase, finds your Claude connectors, and opens the
Setup page. It asks before installing anything or starting anything at login, and leaves
the choice of which accounts to read to you.

**Or do it yourself:**

```sh
# 1. Install uv once, if you don't have it
curl -LsSf https://astral.sh/uv/install.sh | sh                 # macOS / Linux
powershell -c "irm https://astral.sh/uv/install.ps1 | iex"       # Windows

# 2. Install Homebase
uv tool install --python 3.11 git+https://github.com/Evanjbraun/homebase

# 3. Set it up, then start it
homebase setup
homebase
```

Homebase opens at http://127.0.0.1:8765/. If you use pipx instead:
`pipx install --python python3.11 git+https://github.com/Evanjbraun/homebase`.

**No uv or pipx, or want everything in one folder?** A plain virtual environment works with
any Python 3.11 or newer (on a Mac whose `python3` is older, Homebrew's `python3.12`):

```sh
python3.12 -m venv ~/homebase/venv
~/homebase/venv/bin/pip install git+https://github.com/Evanjbraun/homebase
~/homebase/venv/bin/homebase setup --data-dir ~/homebase/data
```

On Windows, use `py -3.12 -m venv %USERPROFILE%\homebase\venv` and `venv\Scripts\` for
`venv/bin/`. With `--data-dir`, Homebase keeps all its files in that folder, temporary ones
too (`claude` keeps its own where it always does). To keep it that way, skip the login
service and agent brief linking in Setup, and start it with
`homebase --background --data-dir ~/homebase/data`.

To look around first, run `homebase --demo`: sample data, no accounts.

## Set it up

The Setup page (or `homebase setup` in a terminal) walks you through it:

1. **Your AI account.** See which Claude or ChatGPT login Homebase's AI work goes to.
2. **Your Claude connectors.** Homebase lists the connectors your Claude login can reach.
   Switch on the ones to read. Each is checked every 30 minutes, read-only. You don't need
   app registrations or tokens.
3. **More tools.** Optionally import MCP servers from your Claude Code or Claude Desktop
   settings.
4. **GitHub.** Optionally show your pull requests, through your `gh` login. GitHub
   Enterprise works too.
5. **Keep it running.** Install the login service so Homebase starts when you log in and
   runs in the background. It's per user and needs no admin rights.
6. **Your agent brief.** Optionally write a short note about you for the coding agents you
   start.

Then fill in `profile.md` in Homebase's data folder: your role, manager, VIPs, and current
projects. Homebase uses it to judge what's important. It adds your name and your id in each
connector itself, the first time it reads one.

## Everyday commands

```sh
homebase                   # start it and open the browser
homebase --background      # start it so it keeps running after you close the terminal
homebase stop              # stop the one started with --background
homebase connectors        # list your Claude connectors; `on NAME` / `off NAME` switches them
homebase tools             # check your Claude connectors: what works, and what doesn't and why
homebase doctor            # check your setup (never prints secrets)
homebase service install   # start it at every login (also: uninstall, status)
```

Options: `--port N` (default 8765), `--data-dir PATH`, `--no-browser`, `--all` (`tools`
and `connectors` list everything).

## Your data, your control

- **It stays on your computer.** Homebase listens only on 127.0.0.1 and keeps its data in
  one folder (`%APPDATA%\homebase` on Windows, `~/.homebase` elsewhere). There's no hosted
  service and no telemetry. Tokens are protected by your system's keychain.
- **It reads; you act.** Connectors only read. Nothing is sent, posted, pushed, or merged
  without your click. Your agent starts only when you click, and stops before pushing.
- **You set the limits.** Settings has an AI off switch, run limits, quiet hours, budgets,
  and, for each connector, whether its content may go to AI, plus redaction rules.
- **It's cheap.** Plain code does what it can. The rest runs on Claude Haiku, and only for
  new items.

> **Work accounts and AI.** Sending work content to a personal AI subscription may be
> against your employer's policies. Check before you connect work accounts. The "AI allowed"
> switch for each connector and the redaction list can help.

## Uninstall

```sh
homebase service uninstall
uv tool uninstall homebase
```

Then delete the data folder. If you linked your agent brief, unlink it in Settings first.
Pull request checkouts that Homebase made sit next to your repositories, in
`<repo>.worktrees` folders.

## More

- [Reference](docs/reference.md): connectors and configuration, agent sessions, analytics,
  AI providers, security, and architecture
- [How Homebase reads your Claude connectors](docs/agent-collector.md)
- Setup guides: [Slack](docs/slack-setup.md) · [Microsoft 365](docs/msgraph-setup.md) ·
  [Email](docs/email-setup.md) · [Any other source](docs/add-a-source.md)
- Contributing: [AGENTS.md](AGENTS.md)

## License

MIT
