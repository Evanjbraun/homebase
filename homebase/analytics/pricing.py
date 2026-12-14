"""API-equivalent cost from a user-editable pricing.toml (never fetched from the internet).

Subscriptions are flat-rate; this is an estimate of value at API list prices, not a bill.
Missing per-model fields: cache reads fall back to the input rate, cache writes to
1.25x input. Unknown models get no cost (tokens only), never a guess.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_PRICING = """\
# Homebase pricing: $ per million tokens, used for "API-equivalent cost" (an estimate of
# value at API list prices, not a bill). Edit freely; Homebase never fetches prices.
# Verify against the providers' official pricing pages before relying on it.
last_verified = "2026-12-07"

[models."claude-opus-5-5"]
input_per_mtok = 4.00
output_per_mtok = 20.00
cache_read_per_mtok = 0.20

[models."claude-sonnet-5-5"]
input_per_mtok = 2.00
output_per_mtok = 10.00
cache_read_per_mtok = 0.10

[models."claude-haiku-5-5"]
input_per_mtok = 0.10
output_per_mtok = 0.50

# Add OpenAI / Codex models from OpenAI's official pricing page, e.g.:
# [models."gpt-6.1"]
# input_per_mtok = 0.00
# output_per_mtok = 0.00
# cache_read_per_mtok = 0.00
"""


@dataclass(frozen=True)
class Rate:
    input: float
    output: float
    cache_read: float
    cache_write: float


class Pricing:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.last_verified: str | None = None
        self.rates: dict[str, Rate] = {}
        self.error: str | None = None
        self.reload()

    @classmethod
    def in_data_dir(cls, data_dir: Path) -> Pricing:
        path = data_dir / "pricing.toml"
        if not path.exists():
            path.write_text(DEFAULT_PRICING, encoding="utf-8")
        return cls(path)

    def reload(self) -> None:
        try:
            raw: dict[str, Any] = tomllib.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as exc:
            self.error, self.rates = f"{type(exc).__name__}: {exc}", {}
            return
        self.error = None
        self.last_verified = str(raw.get("last_verified")) if raw.get("last_verified") else None
        rates = {}
        for name, r in (raw.get("models") or {}).items():
            try:
                inp, out = float(r["input_per_mtok"]), float(r["output_per_mtok"])
            except (KeyError, TypeError, ValueError):
                continue
            rates[name] = Rate(
                inp,
                out,
                float(r.get("cache_read_per_mtok", inp)),
                float(r.get("cache_write_per_mtok", inp * 1.25)),
            )
        self.rates = rates

    def rate_for(self, model: str | None) -> Rate | None:
        if not model:
            return None
        if model in self.rates:
            return self.rates[model]
        # "claude-opus-5-5[1m]", "claude-opus-5-5-20261101" -> longest known prefix
        base = model.split("[", 1)[0]
        matches = [k for k in self.rates if base.startswith(k)]
        return self.rates[max(matches, key=len)] if matches else None

    def cost(
        self,
        model: str | None,
        *,
        input_tokens: int,
        output_tokens: int,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
    ) -> float | None:
        r = self.rate_for(model)
        if r is None:
            return None
        return (
            input_tokens * r.input
            + output_tokens * r.output
            + cache_read_tokens * r.cache_read
            + cache_write_tokens * r.cache_write
        ) / 1e6

    def public(self) -> dict[str, Any]:
        return {
            "path": str(self.path),
            "last_verified": self.last_verified,
            "models": sorted(self.rates),
            "error": self.error,
        }
