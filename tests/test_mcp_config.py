"""mcp.json references and the opt-in import of Claude Code / Claude Desktop servers:
secrets become ${VAR} references and never land in Homebase's files."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from homebase import mcp_config as mc

GITHUB_TOKEN = "ghp_" + "a" * 36
SLACK_TOKEN = "xoxb-" + "1" * 20


def _home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    (home / ".claude.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "github": {
                        "command": "npx",
                        "args": ["-y", "@modelcontextprotocol/server-github"],
                        "env": {"GITHUB_PERSONAL_ACCESS_TOKEN": GITHUB_TOKEN, "LOG_LEVEL": "info"},
                    },
                    "linear": {
                        "type": "http",
                        "url": "https://mcp.example.com/mcp?api_key=k123&team=eng",
                        "headers": {"Authorization": "Bearer tok-abc", "X-Team": "eng"},
                    },
                    "cli": {"command": "srv", "args": ["--token", "plain-secret", "--api-key=xyz"]},
                    "ref": {"command": "srv", "env": {"TOKEN": "${ALREADY_SET}"}},
                },
                "projects": {
                    "C:/code/app": {
                        "mcpServers": {"db": {"command": "pg", "env": {"PGPASSWORD": "pw"}}}
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    return home


def _found(tmp_path: Path) -> dict[str, mc.FoundServer]:
    home = _home(tmp_path)
    env = {"APPDATA": str(tmp_path / "appdata")}
    return {f.id: f for f in mc.find_servers(env=env, home=home)}


def test_find_servers_reads_user_and_local_scope(tmp_path: Path) -> None:
    found = _found(tmp_path)
    assert set(found) == {"user:github", "user:linear", "user:cli", "user:ref", "local-0:db"}
    assert found["local-0:db"].scope == "Claude Code (local: C:/code/app)"
    public = found["user:github"].public()
    assert public["secrets"] == ["env.GITHUB_PERSONAL_ACCESS_TOKEN"]
    assert GITHUB_TOKEN not in json.dumps(public)  # names, never values
    assert found["user:cli"].secret_fields() == ["args[1]", "args[2]"]
    assert found["user:linear"].secret_fields() == ["headers.Authorization", "url ?api_key="]
    assert found["user:ref"].secret_fields() == []  # already a reference


def test_claude_config_dir_moves_the_file(tmp_path: Path) -> None:
    assert mc.claude_code_config({"CLAUDE_CONFIG_DIR": str(tmp_path)}) == tmp_path / ".claude.json"


def test_keyring_import_keeps_secrets_out_of_mcp_json(tmp_path: Path) -> None:
    found = _found(tmp_path)
    stored: dict[str, str] = {}
    plans = [
        mc.plan_import(found[i], "keyring") for i in ("user:github", "user:linear", "user:cli")
    ]
    path = tmp_path / "mcp.json"
    notes = mc.apply_import(path, plans, store=lambda k, v: stored.__setitem__(k, v))
    text = path.read_text(encoding="utf-8")
    for secret in (GITHUB_TOKEN, "tok-abc", "k123", "plain-secret", "xyz"):
        assert secret not in text
    servers = mc.load(path)
    assert servers["github"]["env"] == {
        "GITHUB_PERSONAL_ACCESS_TOKEN": "${HB_GITHUB_GITHUB_PERSONAL_ACCESS_TOKEN}",
        "LOG_LEVEL": "info",  # not a secret: copied
    }
    assert servers["linear"]["headers"]["Authorization"] == "Bearer ${HB_LINEAR_AUTHORIZATION}"
    assert "api_key=${HB_LINEAR_API_KEY}" in servers["linear"]["url"]
    assert servers["cli"]["args"] == ["--token", "${HB_CLI_ARG1}", "--api-key=${HB_CLI_ARG2}"]
    assert stored == {
        "mcp:HB_GITHUB_GITHUB_PERSONAL_ACCESS_TOKEN": GITHUB_TOKEN,
        "mcp:HB_LINEAR_AUTHORIZATION": "tok-abc",
        "mcp:HB_LINEAR_API_KEY": "k123",
        "mcp:HB_CLI_ARG1": "plain-secret",
        "mcp:HB_CLI_ARG2": "xyz",
    }
    assert notes[0].startswith("github: imported (1 secret(s) in the OS keyring")
    # Resolving brings the values back, in memory only.
    resolved, missing = mc.resolve(servers, lambda v: stored.get("mcp:" + v))
    assert missing == {} and resolved["linear"]["headers"]["Authorization"] == "Bearer tok-abc"


def test_env_import_stores_nothing_and_names_the_variables(tmp_path: Path) -> None:
    found = _found(tmp_path)
    plan = mc.plan_import(found["user:github"], "env")
    assert plan.secrets == {}
    assert plan.config["env"]["GITHUB_PERSONAL_ACCESS_TOKEN"] == "${GITHUB_PERSONAL_ACCESS_TOKEN}"
    assert plan.needs_env == ["GITHUB_PERSONAL_ACCESS_TOKEN"]
    ref = mc.plan_import(found["user:ref"], "keyring")
    assert ref.secrets == {} and ref.needs_env == ["ALREADY_SET"]


def test_import_skips_existing_names(tmp_path: Path) -> None:
    path = tmp_path / "mcp.json"
    path.write_text(json.dumps({"mcpServers": {"github": {"command": "mine"}}, "x": 1}))
    plan = mc.plan_import(_found(tmp_path)["user:github"], "env")
    assert mc.apply_import(path, [plan], store=lambda *_: None) == [
        "github: already in mcp.json; skipped"
    ]
    assert mc.load(path)["github"] == {"command": "mine"}
    assert json.loads(path.read_text())["x"] == 1  # other keys kept


def test_resolve_defaults_missing_and_prepare(tmp_path: Path) -> None:
    servers = {
        "a": {"command": "x", "env": {"T": "${SET}", "U": "${UNSET:-fallback}"}},
        "b": {"url": "https://h/${UNSET}"},
        "c": {"command": "plain", "note": "${NOT_EXPANDED}"},  # only Claude's fields expand
    }
    resolved, missing = mc.resolve(servers, {"SET": "v"}.get)
    assert resolved["a"]["env"] == {"T": "v", "U": "fallback"}
    assert missing == {"b": ["UNSET"]} and "b" not in resolved
    assert resolved["c"]["note"] == "${NOT_EXPANDED}"
    plain = tmp_path / "plain.json"
    plain.write_text(json.dumps({"mcpServers": {"c": {"command": "x"}}}))
    assert mc.prepare(plain).path == str(plain)  # nothing to resolve: passed as is
    refs = tmp_path / "refs.json"
    refs.write_text(json.dumps({"mcpServers": servers}))
    prepared = mc.prepare(refs, {"SET": "v"}.get)
    assert prepared.path is None and set(prepared.servers or {}) == {"a", "c"}
    assert prepared.missing == {"b": ["UNSET"]}
    assert mc.prepare(tmp_path / "absent.json").path is None


def test_lookup_prefers_environment_then_keyring(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mc, "get_secret", lambda k: "from-keyring" if k == "mcp:V" else None)
    assert mc.lookup("V", {"V": "from-env"}) == "from-env"
    assert mc.lookup("V", {}) == "from-keyring"
    assert mc.lookup("W", {}) is None
