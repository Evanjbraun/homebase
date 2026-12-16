# Set up Homebase: instructions for your coding agent

**For people:** open Claude Code or Codex in any folder and paste:

> Set up Homebase for me. Follow https://raw.githubusercontent.com/Evanjbraun/homebase/main/docs/agent-setup.md

Your agent runs the checks and the installs. You make the choices: it asks before installing
anything or starting anything at login, and it leaves which accounts Homebase reads to you.

---

**For the agent:** you're installing Homebase for your user. Homebase is a local web app
(127.0.0.1 only) that gathers what needs their attention from the tools they already
connected to Claude, and can start their coding agents on it. Work through the steps in
order. Run the commands yourself. Where a step says **Ask**, ask and wait for the answer.
When something fails, say what failed and how to fix it; don't skip ahead.

If your user asked you to clone the repository first: you don't need the clone to install.
Install from GitHub as in step 2. The clone is only for working on the code (see
[AGENTS.md](../AGENTS.md)).

## Ground rules

- Never read, print, or copy tokens, passwords, keyring entries, or Claude/Codex credential
  files. Homebase never needs them: it uses the `claude`, `codex`, and `gh` logins as they are.
- Which connectors Homebase reads is your user's decision (work accounts can have rules about
  AI). Don't switch any on for them. Show them what was found and let them choose.
- Don't run `homebase setup`. It's an interactive wizard for a person at a terminal, and it
  waits for answers you can't give. Use the commands below and the Setup page instead.
- Don't edit Homebase's `config.toml` or database. Everything here goes through its commands
  and the Setup page.
- Don't use browser automation or a browser extension. To show your user a page, open it
  with the OS or give them the link.

## 1. See what's installed

Note the OS, then run each of these and keep the results:

| Check | Command | Needed? |
|---|---|---|
| uv (preferred installer) | `uv --version` | One of uv or pipx |
| pipx | `pipx --version` | One of uv or pipx |
| Python | `python3 --version` (Windows: `py -3 --version`) | uv brings its own 3.11 if this is older |
| Claude Code | `claude --version` | Yes, for AI and for Claude connectors |
| Codex | `codex --version` | Optional: triage and digest can run on a ChatGPT login |
| GitHub CLI | `gh --version`, then `gh auth status` | Optional: the GitHub connector |

If `claude` is missing, stop and tell your user to install Claude Code and log in
(https://docs.claude.com/en/docs/claude-code/setup). Claude connectors (Slack, Gmail,
Calendar, Jira...) reach Homebase only through a `claude` logged in with a claude.ai account.

Show your user a short table of what you found.

## 2. Install Homebase

**If you may only write inside certain folders** (a sandbox, or your user wants everything
in one place), skip uv and pipx: they install into their own folders. Use a virtual
environment in an allowed folder, and pass every `homebase` command a `--data-dir` inside
it. Homebase then writes only there, temporary files included (`claude` still keeps its own
files where it always does):

```sh
python3.12 -m venv <folder>/venv          # any Python 3.11+; Windows: py -3.12 -m venv <folder>\venv
<folder>/venv/bin/pip install git+https://github.com/Evanjbraun/homebase
<folder>/venv/bin/homebase doctor --data-dir <folder>/data
```

If the system Python is older than 3.11 (macOS's often is), use one that's already
installed, such as Homebrew's `python3.12`; **ask** before installing one. This route also
works when your user doesn't want uv or pipx. In this mode, skip the login service (use
`--background` in step 5), linking the agent brief, and importing MCP servers from Claude's
settings: those read or write outside the folder.

Otherwise, if uv isn't installed, **ask** before installing it:

- macOS / Linux: `curl -LsSf https://astral.sh/uv/install.sh | sh`
- Windows: `powershell -c "irm https://astral.sh/uv/install.ps1 | iex"`

Then install Homebase (uv fetches Python 3.11 for it if needed):

```sh
uv tool install --python 3.11 git+https://github.com/Evanjbraun/homebase
```

With pipx instead: `pipx install --python python3.11 git+https://github.com/Evanjbraun/homebase`.

Check it with `homebase --version`. If the command isn't found, run `uv tool update-shell`
(or `pipx ensurepath`) and tell your user to open a new terminal. In your own shell you can
call it by its full path until then (`uv tool dir --bin` shows the folder).

## 3. Check the environment

```sh
homebase doctor
```

It lists the data folder, the CLIs it found, and which optional pieces are set up, including
the GitHub host `gh` is logged in to. It never prints secrets. Lines starting with `!` are
problems (exit 1); `~` marks optional things that aren't set up, like Codex. Fix the
problems you can (ask first if a fix installs something), and report the rest.

## 4. Check the Claude login and connectors

```sh
homebase tools
```

This makes one small Haiku call on your user's own Claude subscription and waits up to
30 seconds for their connectors to connect. The exit code says how it went:

- **0:** every connector that should work is connected.
- **1:** no tools were found, or the scan couldn't run. Usually `claude` isn't logged in.
  Your user runs `claude`, then `/login` (it opens a browser, so they do it themselves).
  Then run `homebase tools` again.
- **2:** a server isn't ready. The output names it and says why (a missing secret, a server
  that didn't start). Report it; it doesn't block the rest of setup.

Connectors that aren't signed in or are turned off in Claude aren't failures; they're only
counted (`--all` lists them). If your user wants one, they connect it at
https://claude.ai/settings/connectors, and you scan again.

## 5. Keep it running

**Ask:** "Should Homebase start every time you log in? It's a per-user login service with
no admin rights, and `homebase service uninstall` removes it."

- **Yes:** run `homebase service install`, then `homebase service status`.
- **No, or you may only write inside certain folders:** run `homebase --background`. It
  keeps running after the terminal closes, until they log out or run `homebase stop`.

Homebase listens on http://127.0.0.1:8765/. If that port is taken, it says by what. Use
`--port N` on `homebase` and on `homebase service install`.

## 6. Hand over to the Setup page

Open http://127.0.0.1:8765/#/setup with the OS (`start <url>` on Windows, `open <url>` on
macOS, `xdg-open <url>` on Linux), or give them the link. Tell them what `homebase tools`
found, then walk them through the page. They:

1. **Switch on the connectors to read.** Each is read with read-only tools every 30 minutes.
   Suggested ones carry messages or work (chat, email, meetings, tickets, incidents). If
   they'd rather tell you which, `homebase connectors` lists them and
   `homebase connectors on slack gmail` switches on the ones they name. Switch on only the
   ones they pick.
2. **Import MCP servers** from their Claude Code or Claude Desktop settings, if they want
   those too. Secrets become `${VAR}` references or go to the OS keyring, never into a file.
3. **Set up GitHub** (optional) for pull requests on Home. The page shows the hosts `gh` is
   logged in to; one click saves the host and turns GitHub on.
4. **Write their agent brief** (agents.md), a short note about them for the coding agents
   they start. Linking it to Claude Code or Codex is a switch in Settings, if they want it.
5. **Click Done.**

A minute or two after a connector is switched on, run `homebase connectors` to see what its
first read found. If it found 0 or 1 items and your user expected more, say so: they can
test it or edit what it looks for on the Connectors page.

## 7. Optional: their profile

Triage and the agents.md brief read `profile.md` in Homebase's data folder
(`%APPDATA%\homebase` on Windows, `~/.homebase` elsewhere; `homebase doctor` prints it).
Its Me section fills itself in: the first read of each connector adds their name and their
id there, and Setup adds their gh login. Leave that section to Homebase. **Ask** whether
they'd like to fill in the rest now. If yes, ask them for each line (role, team,
manager, VIPs, current projects, working hours) and write their answers in. Don't guess these
from their files, email, or chat history.

## 8. Wrap up

Tell your user, briefly:

- what was installed and where (`homebase --version`, the data folder);
- whether the login service is running;
- what `homebase tools` found, and anything still not working, with the fix;
- what's left for them on the Setup page;
- the link: http://127.0.0.1:8765/

## If something goes wrong

- **`homebase` not found after install:** `uv tool update-shell` (or `pipx ensurepath`),
  then a new terminal.
- **Python too old:** install with uv as above; it brings Python 3.11 for Homebase only.
- **`homebase tools` exits 1 with a login error:** your user logs in to `claude` (`/login`).
- **Port in use:** `homebase --port 8770` (and the same `--port` for `service install`).
- **Start over:** unlink the agent brief in Settings if it's linked, then
  `homebase service uninstall`, `uv tool uninstall homebase`, and delete the data folder.
