from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from homebase.server import create_app
from homebase.settings import load_config

PORT = 8765
BASE = f"http://127.0.0.1:{PORT}"
TOKEN = "test-token"
WS = f"ws://127.0.0.1:{PORT}/ws"


@pytest.fixture(autouse=True)
def isolated_agent_config(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Never read or write the real ~/.claude.json, ~/.claude/CLAUDE.md, ~/.codex, or the
    login service, and never ask the real gh: point them at an empty folder and stubs."""
    home = tmp_path_factory.mktemp("agent-home")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(home / "codex"))
    monkeypatch.setenv("APPDATA", str(home / "appdata"))  # Claude Desktop's config on Windows
    monkeypatch.setattr("homebase.service.run", lambda argv: (1, "not installed (test)"))

    async def no_gh(binary: str | None = None) -> tuple[list[Any], str | None]:
        return [], "gh isn't checked in tests"

    monkeypatch.setattr("homebase.accounts.gh_accounts", no_gh)  # a test may set its own


def make_client(tmp_path: Path, *, demo: bool) -> TestClient:
    config = load_config(tmp_path, demo=demo)
    app = create_app(config, token=TOKEN, port=PORT, scheduler_loop=False)
    return TestClient(app, base_url=BASE)


@pytest.fixture
def demo_client(tmp_path: Path) -> Iterator[TestClient]:
    with make_client(tmp_path, demo=True) as c:
        yield c


@pytest.fixture
def empty_client(tmp_path: Path) -> Iterator[TestClient]:
    with make_client(tmp_path, demo=False) as c:
        yield c
