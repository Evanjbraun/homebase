# Notes for coding agents

For Claude Code, Codex, Cursor, and other agents that open this repository.

## Setting Homebase up for your user?

Follow **[docs/agent-setup.md](docs/agent-setup.md)** step by step. It covers checking what's
installed, installing, scanning their Claude connectors, the login service, and handing them
the Setup page. You don't need this clone to install Homebase: the guide installs it from
GitHub with `uv tool install`. Keep the clone only if your user wants to work on the code.

## Working on the code?

- Python 3.11+. From the repository root: `python3.11 -m venv .venv`, activate it, then
  `pip install -e ".[dev]"`. Run it with `homebase --demo` (fake data, no accounts).
- Before every commit, all must pass: `ruff format`, `ruff check`, `mypy homebase`, `pytest`.
- Tests use fixtures only: no live accounts, network services, or real logins. Use the fakes
  that exist: `FakeProvider`, `DemoConnector`, and `FakeBackend` in `tests/test_terminals.py`.
- Database changes go in a new numbered file in `homebase/migrations/`, never an edit to an
  old one.
- The frontend is plain ES modules with no build step. Render item content as text nodes,
  never `innerHTML` (a test checks this).
- Keep these rules ([docs/reference.md](docs/reference.md): Principles and Security model):
  - The server binds to 127.0.0.1 only. Secrets live only in the OS keyring.
  - Homebase's own model only reads, sorts, and summarizes; it never does the work.
  - Only the user's own keystrokes reach a terminal (`TerminalManager.write`). A handoff
    starts a new session whose launch arguments never contain item text.
  - Nothing is sent, posted, pushed, or merged without the user's click.
