"""Token counters of an agent/LLM call with cache breakdown.

``input`` is the **total** prompt consumption including the cache share (OpenAI semantics of
``prompt_tokens``). ``cache_read``/``cache_write`` are subsets of it: read from / written to the prompt
cache. An agent re-reads its context every turn — in long sessions most of ``input`` is cheap cache
reads; ``fresh_input`` is the rest.

Two shapes at the boundaries: the backends' poll protocol (``{"input", "output", "cache_read",
"cache_write"}``) and the step usage (``prompt_tokens``, ``completion_tokens``, ``total_tokens``,
``cache_read_tokens``, ``cache_write_tokens``). ``0`` also means "backend does not report it".
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

_THOUSAND = 1_000
#: One million: the price unit (USD per 1M tokens) and the ``M`` of :func:`compact`.
MILLION = 1_000_000


def as_count(value: Any) -> int:
    """Non-negative int from a JSON value; anything else → 0."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def compact(n: int) -> str:
    """Short form for logs: ``950``, ``12.3k``, ``1.30M``."""
    if n >= MILLION:
        return f"{n / MILLION:.2f}M"
    if n >= _THOUSAND:
        return f"{n / _THOUSAND:.1f}k"
    return str(n)


@dataclass(frozen=True, slots=True)
class TokenCounts:
    """Token usage; ``cache_read``/``cache_write`` are included in ``input``."""

    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0

    def __add__(self, other: TokenCounts) -> TokenCounts:
        return TokenCounts(
            self.input + other.input,
            self.output + other.output,
            self.cache_read + other.cache_read,
            self.cache_write + other.cache_write,
        )

    @property
    def fresh_input(self) -> int:
        """Prompt tokens that did not come from the cache (incl. cache writes) — the display notion.

        Not the pricing base: cache writes have their own price, see :attr:`billable_fresh`."""
        return max(self.input - self.cache_read, 0)

    @property
    def billable_fresh(self) -> int:
        """Prompt tokens billed at the plain input price: ``input`` minus cache reads and cache writes
        (both priced separately); never negative on inconsistent backend counts."""
        return max(self.input - self.cache_read - self.cache_write, 0)

    @classmethod
    def from_poll(cls, d: Any) -> TokenCounts:
        """Poll form (``tokens`` of a backend result) → TokenCounts; malformed → zeros."""
        if not isinstance(d, Mapping):
            return cls()
        return cls(
            as_count(d.get("input")),
            as_count(d.get("output")),
            as_count(d.get("cache_read")),
            as_count(d.get("cache_write")),
        )

    @classmethod
    def from_usage(cls, u: Any) -> TokenCounts:
        """Step-Usage-Form → TokenCounts; fehlende/malformierte Felder → 0."""
        if not isinstance(u, Mapping):
            return cls()
        return cls(
            as_count(u.get("prompt_tokens")),
            as_count(u.get("completion_tokens")),
            as_count(u.get("cache_read_tokens")),
            as_count(u.get("cache_write_tokens")),
        )

    def as_poll(self) -> dict[str, int]:
        """Poll shape for ``AgentBackend.poll``."""
        return {
            "input": self.input,
            "output": self.output,
            "cache_read": self.cache_read,
            "cache_write": self.cache_write,
        }

    def usage_fields(self) -> dict[str, int]:
        """Token fields of the step usage (``total_tokens`` = input + output)."""
        return {
            "prompt_tokens": self.input,
            "completion_tokens": self.output,
            "total_tokens": self.input + self.output,
            "cache_read_tokens": self.cache_read,
            "cache_write_tokens": self.cache_write,
        }

    def summary(self) -> str:
        """Log-Zeile, z. B. ``1.30M in (1.28M cached) / 10.1k out tokens``."""
        cached = f" ({compact(self.cache_read)} cached)" if self.cache_read else ""
        return f"{compact(self.input)} in{cached} / {compact(self.output)} out tokens"
