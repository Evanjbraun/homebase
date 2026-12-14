"""Provider protocol and normalized result/usage shapes (spec section 7)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

CostSource = Literal["reported", "computed", "none"]
ErrorKind = Literal["unavailable", "rate_limited", "timeout", "bad_output", "failed"]


@dataclass
class Usage:
    """Token usage with Anthropic semantics: input_tokens excludes cache reads/writes."""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_write_tokens: int = 0
    cache_read_tokens: int = 0
    reasoning_tokens: int | None = None
    cost_usd: float | None = None
    cost_source: CostSource = "none"
    estimated: bool = False
    duration_ms: int | None = None

    @property
    def total_tokens(self) -> int:
        return (
            self.input_tokens
            + self.output_tokens
            + self.cache_write_tokens
            + self.cache_read_tokens
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_write_tokens": self.cache_write_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "total_tokens": self.total_tokens,
            "cost_usd": self.cost_usd,
            "cost_source": self.cost_source,
            "estimated": self.estimated,
            "duration_ms": self.duration_ms,
        }


def estimate_usage(prompt: str, output: str, chars_per_token: int = 4) -> Usage:
    return Usage(
        input_tokens=max(1, len(prompt) // chars_per_token),
        output_tokens=max(1, len(output) // chars_per_token),
        estimated=True,
    )


@dataclass
class ProviderStatus:
    id: str
    available: bool
    version: str | None = None
    path: str | None = None
    message: str | None = None
    flags: dict[str, bool] = field(default_factory=dict)


@dataclass
class ProviderResult:
    text: str
    parsed: Any
    usage: Usage
    model: str | None
    raw: Any = None


@dataclass
class ToolCall:
    name: str
    ok: bool | None = None  # None: no result seen; False: errored or refused by the CLI


@dataclass
class AgentRun:
    """A tool-using run: the structured result plus what the CLI saw and did."""

    result: ProviderResult
    calls: list[ToolCall] = field(default_factory=list)
    available_tools: list[str] | None = None  # tool names the CLI loaded, if it said
    mcp_servers: dict[str, str] = field(default_factory=dict)  # server -> status
    mcp_errors: list[str] = field(default_factory=list)  # config entries the CLI skipped


class ProviderError(Exception):
    def __init__(
        self,
        kind: ErrorKind,
        message: str,
        *,
        usage: Usage | None = None,
        retry_after_s: float | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.usage = usage  # a failed run may still have burned tokens
        self.retry_after_s = retry_after_s


class Provider(Protocol):
    id: str

    async def available(self) -> ProviderStatus: ...

    async def run(
        self,
        prompt: str,
        *,
        system: str,
        schema: dict[str, Any] | None,
        model: str | None,
        timeout_s: float,
        effort: str | None = None,
    ) -> ProviderResult: ...


class AgentProvider(Protocol):
    """A provider that can run with an explicit allowlist of read-only MCP tools."""

    id: str

    async def run_agent(
        self,
        prompt: str,
        *,
        system: str,
        schema: dict[str, Any] | None,
        model: str | None,
        timeout_s: float,
        allowed_tools: list[str],
        mcp_config: str | None = None,
        max_usd: float | None = None,
        effort: str | None = None,
        env: dict[str, str] | None = None,
        mcp_servers: dict[str, dict[str, Any]] | None = None,
    ) -> AgentRun: ...
