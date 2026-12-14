"""Secrets live only in the OS keyring, never in SQLite or config files."""

from __future__ import annotations

SERVICE = "homebase"


def get_secret(name: str) -> str | None:
    try:
        import keyring

        return keyring.get_password(SERVICE, name)
    except Exception:  # no backend available: behave as "not set"
        return None


def set_secret(name: str, value: str) -> None:
    import keyring

    keyring.set_password(SERVICE, name, value)


def delete_secret(name: str) -> None:
    import contextlib

    import keyring
    from keyring.errors import PasswordDeleteError

    with contextlib.suppress(PasswordDeleteError):
        keyring.delete_password(SERVICE, name)


def backend_name() -> str:
    try:
        import keyring

        return type(keyring.get_keyring()).__name__
    except Exception as exc:
        return f"unavailable ({exc})"
