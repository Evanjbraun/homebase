from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
@pytest.mark.parametrize("script", ["sequence.test.mjs", "terminal-input.test.mjs", "fyi.test.mjs"])
def test_client_rules(script: str) -> None:
    r = subprocess.run(
        ["node", str(ROOT / "tests" / "js" / script)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r.returncode == 0, r.stdout + r.stderr


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_all_frontend_modules_parse() -> None:
    files = [p for p in (ROOT / "homebase" / "static").rglob("*.js") if "vendor" not in p.parts]
    for f in files:
        r = subprocess.run(
            ["node", "--check", "--input-type=module"],
            input=f.read_text(encoding="utf-8"),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )
        assert r.returncode == 0, f"{f}: {r.stderr}"


def test_no_inner_html_with_data() -> None:
    """Rendering safety: item content goes through text nodes, never innerHTML."""
    for f in (ROOT / "homebase" / "static").rglob("*.js"):
        if "vendor" in f.parts:
            continue
        assert "innerHTML" not in f.read_text(encoding="utf-8"), f


def test_views_use_null_safe_mount() -> None:
    """Native el.append(null) renders the text "null"; views must use dom.mount()."""
    for f in (ROOT / "homebase" / "static" / "views").glob("*.js"):
        assert "root.append(" not in f.read_text(encoding="utf-8"), f
