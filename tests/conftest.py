from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from homebase.server import create_app
from homebase.settings import load_config

PORT = 8765
BASE = f"http://127.0.0.1:{PORT}"
TOKEN = "test-token"
WS = f"ws://127.0.0.1:{PORT}/ws"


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
