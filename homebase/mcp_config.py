"""Homebase's own mcp.json: `${VAR}` references, and opt-in import of MCP servers you
already set up for Claude Code or Claude Desktop.

Homebase runs the collector isolated from your Claude settings (so an allow rule there
can't widen its tool list), which also hides the MCP servers stored with those settings.
Importing copies a server's definition into Homebase's mcp.json, but never a secret:
each secret becomes a `${VAR}` reference, resolved at run time from the environment
Homebase runs in, or from the OS keyring (`homebase` service, entry `mcp:<VAR>`).

References are resolved by Homebase itself, in memory, right before a run: the claude
CLI gets the resolved servers in a file inside that run's private temp folder, removed
when the run ends. A server whose variables can't be resolved is left out of the run and
reported, rather than started with a literal `${VAR}`.
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .keystore import get_secret, set_secret

FILE = "mcp.json"
KEYRING_PREFIX = "mcp:"
REF_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")
EXPANDED_FIELDS = ("command", "args", "env", "url", "headers")  # same fields Claude expands
SECRET_KEY_RE = re.compile(
    r"(?i)(token|secret|passw|pwd|api[_-]?key|apikey|access[_-]?key|private[_-]?key"
    r"|credential|cookie|session|bearer|auth)"
)
SECRET_VALUE_RE = re.compile(
    r"^(xox[abposr]-|ghp_|gho_|ghs_|ghu_|github_pat_|glpat-|sk-|sk_live_|rk_live_|AKIA|ASIA"
    r"|AIza|ya29\.|lin_api_|ntn_|secret_|eyJ[A-Za-z0-9_-]{10,}\.)"
)
SECRET_FLAG_RE = re.compile(
    r"^--?(token|api[-_]?key|key|secret|password|pass|auth|access[-_]?token|bearer)$", re.I
)
AUTH_SCHEMES = ("Bearer ", "Basic ", "Token ", "token ")
Mode = Literal["keyring", "env"]


# ---------------------------------------------------------------- read / write


def load(path: Path) -> dict[str, dict[str, Any]]:
    """The `mcpServers` table of an mcp.json file ({} if there is none). Raises
    ValueError if the file isn't valid JSON."""
    if not path.exists():
        return {}
    return _servers_in(json.loads(path.read_text(encoding="utf-8")))


def server_names(path: Path | None) -> set[str]:
    """Server names in an mcp.json, or an empty set if there's no (valid) file."""
    try:
        return set(load(path)) if path is not None else set()
    except ValueError:
        return set()


def refs(names: list[str] | set[str]) -> str:
    """['A', 'B'] -> '${A}, ${B}'"""
    return ", ".join("${" + v + "}" for v in sorted(names))


def save(path: Path, servers: dict[str, dict[str, Any]]) -> None:
    """Write `mcpServers`, keeping any other top-level keys. Atomic: a crash leaves the
    old file, never half a file."""
    data: dict[str, Any] = {}
    if path.exists():
        loaded = json.loads(path.read_text(encoding="utf-8"))
        data = loaded if isinstance(loaded, dict) else {}
    data["mcpServers"] = servers
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


# ---------------------------------------------------------------- references


def lookup(var: str, env: Mapping[str, str] | None = None) -> str | None:
    """A variable from Homebase's environment, else from the OS keyring."""
    env = os.environ if env is None else env
    if var in env:
        return env[var]
    return get_secret(KEYRING_PREFIX + var)


def _expand(value: Any, look: Callable[[str], str | None], missing: set[str]) -> Any:
    if isinstance(value, str):

        def sub(m: re.Match[str]) -> str:
            got = look(m.group(1))
            if got is not None:
                return got
            if m.group(2) is not None:
                return m.group(2)
            missing.add(m.group(1))
            return m.group(0)

        return REF_RE.sub(sub, value)
    if isinstance(value, list):
        return [_expand(v, look, missing) for v in value]
    if isinstance(value, dict):
        return {k: _expand(v, look, missing) for k, v in value.items()}
    return value


def references(servers: dict[str, dict[str, Any]]) -> set[str]:
    text = json.dumps({n: {f: s.get(f) for f in EXPANDED_FIELDS} for n, s in servers.items()})
    return {m.group(1) for m in REF_RE.finditer(text)}


def resolve(
    servers: dict[str, dict[str, Any]], look: Callable[[str], str | None] = lookup
) -> tuple[dict[str, dict[str, Any]], dict[str, list[str]]]:
    """(servers with every reference resolved, {server: [unresolved variables]}).
    A server with an unresolved variable is left out of the first dict."""
    ok: dict[str, dict[str, Any]] = {}
    missing: dict[str, list[str]] = {}
    for name, cfg in servers.items():
        miss: set[str] = set()
        out = dict(cfg)
        for f in EXPANDED_FIELDS:
            if f in cfg:
                out[f] = _expand(cfg[f], look, miss)
        if miss:
            missing[name] = sorted(miss)
        else:
            ok[name] = out
    return ok, missing


@dataclass
class Prepared:
    """What a collector run passes to the CLI."""

    path: str | None = None  # an mcp.json with no references: pass it as is
    servers: dict[str, dict[str, Any]] | None = None  # resolved: written per run, then removed
    missing: dict[str, list[str]] = field(default_factory=dict)


def prepare(path: Path | None, look: Callable[[str], str | None] = lookup) -> Prepared:
    if path is None or not path.exists():
        return Prepared()
    servers = load(path)
    if not references(servers):
        return Prepared(path=str(path))
    resolved, missing = resolve(servers, look)
    return Prepared(servers=resolved or None, missing=missing)


# ---------------------------------------------------------------- import


@dataclass(frozen=True)
class FoundServer:
    id: str  # user:<name>, desktop:<name>, local-<n>:<name>
    name: str
    scope: str  # shown to the user
    path: str
    config: dict[str, Any] = field(hash=False, compare=False)  # may hold secrets: never shown

    def secret_fields(self) -> list[str]:
        """Labels of the fields that look secret (names only, never values)."""
        return [label for label, _, _ in _secrets(self.config)]

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "scope": self.scope,
            "path": self.path,
            "transport": "http" if self.config.get("url") else "stdio",
            "command": self.config.get("command"),
            "secrets": self.secret_fields(),
            "references": sorted(references({self.name: self.config})),
        }


def claude_code_config(env: Mapping[str, str] | None = None, home: Path | None = None) -> Path:
    env = os.environ if env is None else env
    if env.get("CLAUDE_CONFIG_DIR"):
        return Path(env["CLAUDE_CONFIG_DIR"]) / ".claude.json"
    return (home or Path.home()) / ".claude.json"


def claude_desktop_config(env: Mapping[str, str] | None = None, home: Path | None = None) -> Path:
    env = os.environ if env is None else env
    home = home or Path.home()
    if sys.platform == "win32" and env.get("APPDATA"):
        return Path(env["APPDATA"]) / "Claude" / "claude_desktop_config.json"
    if sys.platform == "darwin":
        return home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    return home / ".config" / "Claude" / "claude_desktop_config.json"


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _servers_in(d: Any) -> dict[str, dict[str, Any]]:
    servers = d.get("mcpServers") if isinstance(d, dict) else None
    if not isinstance(servers, dict):
        return {}
    return {str(k): dict(v) for k, v in servers.items() if isinstance(v, dict)}


def find_servers(
    env: Mapping[str, str] | None = None, home: Path | None = None
) -> list[FoundServer]:
    """MCP servers configured for Claude Code (user and local scope) and Claude Desktop.
    Read only: nothing is imported until you choose to."""
    out: list[FoundServer] = []
    code = claude_code_config(env, home)
    data = _read_json(code)
    for name, cfg in _servers_in(data).items():
        out.append(FoundServer(f"user:{name}", name, "Claude Code (user)", str(code), cfg))
    raw_projects = data.get("projects")
    projects: dict[str, Any] = raw_projects if isinstance(raw_projects, dict) else {}
    for i, (project, pdata) in enumerate(sorted(projects.items())):
        for name, cfg in _servers_in(pdata).items():
            scope = f"Claude Code (local: {project})"
            out.append(FoundServer(f"local-{i}:{name}", name, scope, str(code), cfg))
    desktop = claude_desktop_config(env, home)
    for name, cfg in _servers_in(_read_json(desktop)).items():
        out.append(FoundServer(f"desktop:{name}", name, "Claude Desktop", str(desktop), cfg))
    return out


def _looks_secret(key: str, value: Any) -> bool:
    if not isinstance(value, str) or not value or REF_RE.fullmatch(value.strip()):
        return False
    return bool(SECRET_KEY_RE.search(key) or SECRET_VALUE_RE.match(value.strip()))


def _secrets(cfg: dict[str, Any]) -> list[tuple[str, tuple[str, ...], str]]:
    """(label, path into the config, suggested variable suffix) for each secret-looking value."""
    found: list[tuple[str, tuple[str, ...], str]] = []
    for k, v in (cfg.get("env") or {}).items():
        if _looks_secret(str(k), v):
            found.append((f"env.{k}", ("env", str(k)), str(k)))
    for k, v in (cfg.get("headers") or {}).items():
        raw = v[len(s) :] if isinstance(v, str) and (s := _scheme(v)) else v
        if _looks_secret(str(k), raw):
            found.append((f"headers.{k}", ("headers", str(k)), str(k)))
    args = cfg.get("args") or []
    for i, a in enumerate(args):
        if not isinstance(a, str):
            continue
        flag, eq, val = a.partition("=")
        after_flag = i > 0 and isinstance(args[i - 1], str) and SECRET_FLAG_RE.match(args[i - 1])
        if (eq and SECRET_FLAG_RE.match(flag) and val and not REF_RE.fullmatch(val)) or (
            (after_flag or SECRET_VALUE_RE.match(a)) and not REF_RE.fullmatch(a)
        ):
            found.append((f"args[{i}]", ("args", str(i)), f"ARG{i}"))
    url = cfg.get("url")
    if isinstance(url, str):
        for k, v in parse_qsl(urlsplit(url).query, keep_blank_values=True):
            if _looks_secret(k, v):
                found.append((f"url ?{k}=", ("url", k), k))
    return found


def _scheme(v: str) -> str:
    return next((s for s in AUTH_SCHEMES if v.startswith(s)), "")


def var_name(server: str, suffix: str) -> str:
    return "HB_" + re.sub(r"[^A-Z0-9]+", "_", f"{server}_{suffix}".upper()).strip("_")


@dataclass
class ImportPlan:
    name: str
    config: dict[str, Any]  # what goes into Homebase's mcp.json: references, never secrets
    secrets: dict[str, str] = field(default_factory=dict)  # var -> value (keyring mode)
    needs_env: list[str] = field(default_factory=list)  # vars you set in Homebase's environment

    def public(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "keyring": sorted(self.secrets),
            "needs_env": self.needs_env,
        }


def plan_import(found: FoundServer, mode: Mode = "keyring") -> ImportPlan:
    """Turn every secret-looking value into a `${VAR}` reference.

    keyring: the value goes to the OS keyring as mcp:HB_<SERVER>_<KEY>.
    env: nothing is stored; you set the variable (an env key keeps its own name).
    """
    name = found.name
    cfg = json.loads(json.dumps(found.config))  # deep copy
    plan = ImportPlan(name, cfg)
    for _label, path, suffix in _secrets(found.config):
        where, key = path
        var = key if mode == "env" and where == "env" else var_name(name, suffix)
        ref = "${" + var + "}"
        if where == "env":
            value = str(cfg["env"][key])
            cfg["env"][key] = ref
        elif where == "headers":
            full = str(cfg["headers"][key])
            scheme = _scheme(full)
            value = full[len(scheme) :]
            cfg["headers"][key] = scheme + ref
        elif where == "args":
            i = int(key)
            flag, eq, val = str(cfg["args"][i]).partition("=")
            if eq and SECRET_FLAG_RE.match(flag):
                value, cfg["args"][i] = val, f"{flag}={ref}"
            else:
                value, cfg["args"][i] = str(cfg["args"][i]), ref
        else:  # url query parameter
            parts = urlsplit(str(cfg["url"]))
            query = parse_qsl(parts.query, keep_blank_values=True)
            value = next(v for k, v in query if k == key)
            query = [(k, ref if k == key else v) for k, v in query]
            cfg["url"] = urlunsplit(parts._replace(query=urlencode(query, safe="${}")))
        if mode == "keyring":
            plan.secrets[var] = value
        else:
            plan.needs_env.append(var)
    existing = references({name: found.config})  # references it already used stay as is
    plan.needs_env = sorted(set(plan.needs_env) | existing)
    return plan


def apply_import(
    path: Path,
    plans: list[ImportPlan],
    *,
    store: Callable[[str, str], None] = set_secret,
) -> list[str]:
    """Add the planned servers to Homebase's mcp.json and their secrets to the keyring.
    Returns one line per server. A name already in mcp.json is skipped."""
    servers = load(path)
    notes: list[str] = []
    for plan in plans:
        if plan.name in servers:
            notes.append(f"{plan.name}: already in {path.name}; skipped")
            continue
        for var, value in plan.secrets.items():
            store(KEYRING_PREFIX + var, value)
        servers[plan.name] = plan.config
        bits = []
        if plan.secrets:
            bits.append(f"{len(plan.secrets)} secret(s) in the OS keyring")
        if plan.needs_env:
            bits.append("set " + ", ".join(plan.needs_env) + " in Homebase's environment")
        notes.append(f"{plan.name}: imported" + (f" ({'; '.join(bits)})" if bits else ""))
    save(path, servers)
    return notes
