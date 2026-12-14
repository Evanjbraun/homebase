"""Session token and request-origin checks for the localhost server."""

from __future__ import annotations

import hmac
import re
import secrets
from urllib.parse import urlsplit

TOKEN_HEADER = "X-Homebase-Token"


def new_token() -> str:
    return secrets.token_urlsafe(32)


def token_ok(expected: str, given: str | None) -> bool:
    return given is not None and hmac.compare_digest(expected, given)


def allowed_hosts(port: int) -> set[str]:
    return {f"127.0.0.1:{port}", f"localhost:{port}"}


def host_ok(host_header: str | None, port: int) -> bool:
    """Reject foreign Host headers (DNS-rebinding defence)."""
    return host_header is not None and host_header.lower() in allowed_hosts(port)


def origin_ok(origin: str | None, port: int) -> bool:
    """No Origin (non-browser client) is fine; a foreign Origin is not."""
    if origin is None:
        return True
    parts = urlsplit(origin)
    return parts.scheme == "http" and parts.netloc.lower() in allowed_hosts(port)


def redact(text: str, patterns: list[str]) -> str:
    """Apply user redaction patterns before any content reaches a model."""
    for p in patterns:
        text = re.sub(p, "[redacted]", text)
    return text


def wrap_untrusted(item_id: int, payload: str) -> str:
    # Neutralize anything that could close the delimiter early.
    safe = re.sub(r"(?i)</?\s*untrusted_item", "[tag]", payload)
    return f'<untrusted_item id="{item_id}">{safe}</untrusted_item>'
