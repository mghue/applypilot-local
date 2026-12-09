"""Agent backend abstraction.

The apply stage drives a headless coding agent (Claude Code or Codex CLI) that
connects to a Chrome instance via a Playwright MCP server and submits job
applications. Each backend implementation knows how to:

  - Build the argv and any per-worker config files needed to spawn the agent.
  - Translate the agent's native JSONL event stream into normalized
    ``AgentEvent`` objects the launcher can consume without caring which CLI
    produced them.
  - Optionally clean up per-worker artifacts after the run.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal


# Gmail MCP tools that the agent must NOT invoke (write / destructive ops).
# Bare tool names — each backend prefixes or formats as its CLI expects.
GMAIL_DISABLED_TOOLS: tuple[str, ...] = (
    "send_email",
    "draft_email",
    "modify_email",
    "delete_email",
    "download_attachment",
    "batch_modify_emails",
    "batch_delete_emails",
    "create_label",
    "update_label",
    "delete_label",
    "get_or_create_label",
    "list_email_labels",
    "create_filter",
    "list_filters",
    "get_filter",
    "delete_filter",
    "create_filter_from_template",
)


@dataclass
class AgentEvent:
    """Normalized event emitted by an agent's JSONL stream.

    ``kind`` selects which other fields are populated:
      - ``text``: ``text`` holds a chunk of assistant-visible output.
      - ``tool_use``: ``tool_name`` and ``tool_input`` describe an MCP call.
      - ``result``: ``stats`` holds token / cost / turn totals; ``text`` may
        hold a final assistant message the backend chose to surface here.
      - ``unknown``: parser didn't recognize the line; caller should ignore.
    """

    kind: Literal["text", "tool_use", "result", "unknown"]
    text: str = ""
    tool_name: str = ""
    tool_input: dict = field(default_factory=dict)
    stats: dict = field(default_factory=dict)


class AgentBackend(ABC):
    """Pluggable agent backend for the apply stage."""

    name: str
    binary: str
    default_model: str

    @abstractmethod
    def build_command(
        self,
        *,
        worker_id: int,
        cdp_port: int,
        model: str,
        worker_dir: Path,
    ) -> tuple[list[str], dict[str, str]]:
        """Return ``(argv, env)`` for spawning the agent.

        May write per-worker config files on disk as a side effect. ``env`` is
        the complete environment dict to pass to ``subprocess.Popen`` — the
        backend is responsible for copying ``os.environ`` and adding / removing
        whatever its CLI needs.
        """

    @abstractmethod
    def parse_stream_line(self, line: str) -> AgentEvent:
        """Parse one line of the agent's JSONL stdout into an ``AgentEvent``."""

    def cleanup(self, worker_id: int) -> None:
        """Remove per-worker config files. Default: no-op."""
        return None
