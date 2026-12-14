from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

from homebase.brain.providers import claude_cli, codex_cli
from homebase.brain.providers.base import ProviderError

FIX = Path(__file__).parent / "fixtures"


def test_parse_real_claude_result() -> None:
    data = json.loads((FIX / "claude_out.json").read_text())
    parsed, text, usage, model = claude_cli.parse_result(data)
    assert parsed == {"answer": "ok"}
    assert model == "claude-haiku-5-5"
    assert (usage.input_tokens, usage.output_tokens) == (2, 93)
    assert (usage.cache_write_tokens, usage.cache_read_tokens) == (3362, 1079)
    assert usage.reasoning_tokens == 39
    assert usage.cost_source == "reported" and usage.cost_usd and usage.cost_usd > 0
    assert usage.total_tokens == 2 + 93 + 3362 + 1079 and not usage.estimated


def test_parse_claude_result_defensively() -> None:
    parsed, _, usage, model = claude_cli.parse_result({"result": '{"a": 1}'})
    assert parsed == {"a": 1} and model is None
    assert usage.total_tokens == 0 and usage.cost_source == "none"


def test_parse_real_codex_events() -> None:
    parsed, _, usage, error = codex_cli.parse_events((FIX / "codex_out.jsonl").read_text())
    assert parsed == {"answer": "ok"} and error is None
    assert usage.input_tokens == 18204 and usage.output_tokens == 15
    assert usage.reasoning_tokens == 0


def test_codex_cached_input_converted_to_cache_read() -> None:
    line = json.dumps(
        {
            "type": "turn.completed",
            "usage": {"input_tokens": 1000, "cached_input_tokens": 800, "output_tokens": 10},
        }
    )
    _, _, usage, _ = codex_cli.parse_events(line)
    assert (usage.input_tokens, usage.cache_read_tokens) == (200, 800)


def test_codex_error_event() -> None:
    _, _, _, error = codex_cli.parse_events(
        '{"type":"turn.failed","error":{"message":"429 Too Many Requests"}}'
    )
    assert error and "429" in error


def test_flag_detection() -> None:
    help_text = "  --tools <tools...>  x\n  --json-schema <schema>  y\n  --strict-mcp-config\n"
    flags = claude_cli.parse_flags(help_text)
    assert flags["--tools"] and flags["--json-schema"] and flags["--strict-mcp-config"]
    assert not flags["--system-prompt"]


# ---------- stub binary: exercises the real subprocess path ----------

STUB = r"""
import json, sys, pathlib
args = sys.argv[1:]
log = pathlib.Path(__file__).with_name("argv.json")
if args == ["--version"]:
    print("9.9.9 (stub)"); sys.exit(0)
if args == ["--help"]:
    print(HELP); sys.exit(0)
log.write_text(json.dumps({"argv": args, "stdin": sys.stdin.read()}))
print(OUT)
sys.exit(CODE)
"""


def _make_stub(tmp: Path, *, help_text: str, out: str, code: int = 0) -> str:
    script = tmp / "stub.py"
    script.write_text(
        STUB.replace("HELP", repr(help_text)).replace("OUT", repr(out)).replace("CODE", str(code))
    )
    if sys.platform == "win32":
        launcher = tmp / "stub.cmd"
        launcher.write_text(f'@"{sys.executable}" "{script}" %*\r\n')
    else:
        launcher = tmp / "stub"
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
        launcher.chmod(0o755)
    return str(launcher)


CLAUDE_HELP = (
    "  -p, --print\n  --tools <tools...>\n  --json-schema <schema>\n"
    "  --strict-mcp-config\n  --system-prompt <prompt>\n  --no-session-persistence\n"
)


def test_claude_stub_zero_tools_and_schema(tmp_path: Path) -> None:
    out = (FIX / "claude_out.json").read_text().replace("\n", "")
    p = claude_cli.ClaudeCLI(binary=_make_stub(tmp_path, help_text=CLAUDE_HELP, out=out))
    res = asyncio.run(
        p.run("ITEMS", system="SYS", schema={"type": "object"}, model="haiku", timeout_s=30)
    )
    assert res.parsed == {"answer": "ok"} and res.model == "claude-haiku-5-5"
    rec = json.loads((tmp_path / "argv.json").read_text())
    argv = rec["argv"]
    assert argv[argv.index("--tools") + 1] == ""  # zero built-in tools
    assert "--strict-mcp-config" in argv and "--json-schema" in argv
    assert argv[argv.index("--system-prompt") + 1] == "SYS"
    assert rec["stdin"] == "ITEMS"  # untrusted content goes via stdin, not argv


def test_claude_stub_error_is_rate_limited(tmp_path: Path) -> None:
    out = json.dumps({"is_error": True, "result": "Claude usage limit reached, resets 2pm"})
    p = claude_cli.ClaudeCLI(binary=_make_stub(tmp_path, help_text=CLAUDE_HELP, out=out))
    with pytest.raises(ProviderError) as ei:
        asyncio.run(p.run("x", system="s", schema=None, model=None, timeout_s=30))
    assert ei.value.kind == "rate_limited"


def test_claude_refuses_without_tools_flag(tmp_path: Path) -> None:
    p = claude_cli.ClaudeCLI(binary=_make_stub(tmp_path, help_text="  -p, --print\n", out="{}"))
    with pytest.raises(ProviderError) as ei:
        asyncio.run(p.run("x", system="s", schema=None, model=None, timeout_s=30))
    assert ei.value.kind == "unavailable"


def test_codex_stub(tmp_path: Path) -> None:
    help_text = (
        "  --output-schema <FILE>\n  --ephemeral\n  --ignore-user-config\n"
        "  --skip-git-repo-check\n  -s, --sandbox <SANDBOX_MODE>\n"
    )
    out = (FIX / "codex_out.jsonl").read_text()
    stub = _make_stub(tmp_path, help_text=help_text, out=out)
    # codex is probed with `exec --help`; make the stub answer that too.
    (tmp_path / "stub.py").write_text(
        (tmp_path / "stub.py")
        .read_text()
        .replace('if args == ["--help"]:', 'if args in (["--help"], ["exec", "--help"]):')
    )
    p = codex_cli.CodexCLI(binary=stub)
    res = asyncio.run(
        p.run("ITEMS", system="SYS", schema={"type": "object"}, model=None, timeout_s=30)
    )
    assert res.parsed == {"answer": "ok"} and res.usage.input_tokens == 18204
    argv = json.loads((tmp_path / "argv.json").read_text())["argv"]
    assert argv[:2] == ["exec", "--json"]
    assert argv[argv.index("--sandbox") + 1] == "read-only"
    assert "--ignore-user-config" in argv and "--output-schema" in argv and argv[-1] == "-"
