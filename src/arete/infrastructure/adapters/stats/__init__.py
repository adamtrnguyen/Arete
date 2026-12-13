"""Stats infrastructure adapters."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .connect_stats import ConnectStatsRepository
    from .direct_stats import DirectStatsRepository

__all__ = ["ConnectStatsRepository", "DirectStatsRepository"]


def __getattr__(name: str) -> Any:
    if name == "ConnectStatsRepository":
        from .connect_stats import ConnectStatsRepository

        return ConnectStatsRepository
    if name == "DirectStatsRepository":
        from .direct_stats import DirectStatsRepository

        return DirectStatsRepository
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
