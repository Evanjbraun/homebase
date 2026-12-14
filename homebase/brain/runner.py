"""Structured provider call: validate with pydantic, retry once with the error appended."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

from .providers.base import Provider, ProviderError, Usage

T = TypeVar("T", bound=BaseModel)
UsageSink = Callable[[Usage, str | None], None]


async def run_structured(
    provider: Provider,
    *,
    system: str,
    prompt: str,
    schema: dict[str, Any],
    model_cls: type[T],
    model: str | None,
    timeout_s: float,
    on_usage: UsageSink,
    effort: str | None = None,
) -> T:
    """Every attempt's usage goes to on_usage, including failed attempts that burned tokens."""
    attempt_prompt = prompt
    last_error = ""
    for attempt in range(2):
        try:
            result = await provider.run(
                attempt_prompt,
                system=system,
                schema=schema,
                model=model,
                timeout_s=timeout_s,
                effort=effort,
            )
        except ProviderError as exc:
            if exc.usage is not None:
                on_usage(exc.usage, model)
            raise
        on_usage(result.usage, result.model)
        try:
            if result.parsed is None:
                raise ValueError("response was not JSON")
            return model_cls.model_validate(result.parsed)
        except (ValidationError, ValueError) as exc:
            last_error = str(exc)[:2000]
            if attempt == 0:
                attempt_prompt = (
                    f"{prompt}\n\nYour previous response failed validation:\n{last_error}\n"
                    "Return only JSON that matches the schema exactly."
                )
    raise ProviderError("bad_output", f"invalid structured output after retry: {last_error}")
