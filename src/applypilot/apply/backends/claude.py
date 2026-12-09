"""Claude Code CLI backend for the apply stage."""

from __future__ import annotations

import json
import os
from pathlib import Path

from applypilot import config

from .base import AgentBackend, AgentEvent, GMAIL_DISABLED_TOOLS


def _make_mcp_config(cdp_port: int) -> dict:
    """Build the Claude MCP server config dict for a specific CDP port."""
    return {
        "mcpServers": {
            "playwright": {
                "command": "npx",
                "args": [
                    "@playwright/mcp@latest",
                    f"--cdp-endpoint=http://localhost:{cdp_port}",
                    f"--viewport-size={config.DEFAULTS['viewport']}",
                ],
            },
            "gmail": {
                "command": "npx",
                "args": ["-y", "@gongrzhe/server-gmail-autoauth-mcp"],
            },
        }
    }


def _mcp_config_path(worker_id: int) -> Path:
    return config.APP_DIR / f".mcp-apply-{worker_id}.json"


# Blocklist for --disallowedTools. Claude names each tool as
# ``mcp__<server>__<tool>``; Bash is a built-in tool, not MCP.
_DISALLOWED_TOOLS = ",".join(
    [f"mcp__gmail__{t}" for t in GMAIL_DISABLED_TOOLS] + ["Bash"]
)


class ClaudeBackend(AgentBackend):
    name = "claude"
    binary = "claude"
    default_model = "sonnet"

    def build_command(
        self,
        *,
        worker_id: int,
        cdp_port: int,
        model: str,
        worker_dir: Path,
    ) -> tuple[list[str], dict[str, str]]:
        mcp_path = _mcp_config_path(worker_id)
        mcp_path.write_text(json.dumps(_make_mcp_config(cdp_port)), encoding="utf-8")

        cmd = [
            "claude",
            "--model", model,
            "-p",
            "--mcp-config", str(mcp_path),
            "--permission-mode", "bypassPermissions",
            "--no-session-persistence",
            "--disallowedTools", _DISALLOWED_TOOLS,
            "--output-format", "stream-json",
            "--verbose", "-",
        ]

        # Claude Code refuses to run if invoked from inside another Claude
        # Code session; strip the markers it sets on its own env.
        env = os.environ.copy()
        env.pop("CLAUDECODE", None)
        env.pop("CLAUDE_CODE_ENTRYPOINT", None)
        # Force unbuffered stdout so final RESULT lines aren't stuck in a
        # buffer when the process exits or is killed by timeout.
        env["PYTHONUNBUFFERED"] = "1"
        return cmd, env

    def parse_stream_line(self, line: str) -> AgentEvent:
        if not line:
            return AgentEvent(kind="unknown")
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            # Non-JSON line — surface as raw text so the launcher can log it.
            return AgentEvent(kind="text", text=line)

        msg_type = msg.get("type")
        if msg_type == "assistant":
            # Claude puts assistant content in a list of blocks.
            # One line can carry text and/or tool_use; we return the first
            # meaningful block and the launcher handles multi-block lines
            # by calling us again if needed. In practice stream-json emits
            # one block per event line, so this is fine.
            for block in msg.get("message", {}).get("content", []):
                bt = block.get("type")
                if bt == "text":
                    return AgentEvent(kind="text", text=block.get("text", ""))
                if bt == "tool_use":
                    name = (
                        block.get("name", "")
                        .replace("mcp__playwright__", "")
                        .replace("mcp__gmail__", "gmail:")
                    )
                    return AgentEvent(
                        kind="tool_use",
                        tool_name=name,
                        tool_input=block.get("input", {}) or {},
                    )
            return AgentEvent(kind="unknown")

        if msg_type == "result":
            usage = msg.get("usage", {}) or {}
            return AgentEvent(
                kind="result",
                text=msg.get("result", "") or "",
                stats={
                    "input_tokens": usage.get("input_tokens", 0),
                    "output_tokens": usage.get("output_tokens", 0),
                    "cache_read": usage.get("cache_read_input_tokens", 0),
                    "cache_create": usage.get("cache_creation_input_tokens", 0),
                    "cost_usd": msg.get("total_cost_usd", 0) or 0,
                    "turns": msg.get("num_turns", 0),
                },
            )

        return AgentEvent(kind="unknown")

    def cleanup(self, worker_id: int) -> None:
        # Don't delete the MCP config file — it's reused across jobs in the
        # same worker slot and build_command() overwrites it fresh each time.
        # Deleting it here caused a race: _kill_stale_agent() runs before
        # build_command(), and if the file is missing Claude exits instantly
        # with "MCP config file not found", burning through the entire queue.
        pass
