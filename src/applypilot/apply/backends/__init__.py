"""Agent backend registry."""

from __future__ import annotations

from .base import AgentBackend, AgentEvent, GMAIL_DISABLED_TOOLS
from .claude import ClaudeBackend
from .codex import CodexBackend
from .opencode import OpenCodeBackend

_BACKENDS: dict[str, type[AgentBackend]] = {
    "claude": ClaudeBackend,
    "codex": CodexBackend,
    "opencode": OpenCodeBackend,
}


def available_backends() -> list[str]:
    return list(_BACKENDS)


def get_backend(name: str) -> AgentBackend:
    """Instantiate the named backend or raise ValueError."""
    if name not in _BACKENDS:
        raise ValueError(
            f"Unknown agent backend: {name!r}. Options: {', '.join(_BACKENDS)}"
        )
    return _BACKENDS[name]()


__all__ = [
    "AgentBackend",
    "AgentEvent",
    "ClaudeBackend",
    "CodexBackend",
    "OpenCodeBackend",
    "GMAIL_DISABLED_TOOLS",
    "available_backends",
    "get_backend",
]
