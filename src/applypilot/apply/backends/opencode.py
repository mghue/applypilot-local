"""OpenCode CLI backend for the apply stage.

OpenCode reads MCP server config from ``opencode.json`` in the project
directory or pointed to via ``OPENCODE_CONFIG`` env var. For parallel
workers we write a per-worker config file and set the env var.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from applypilot import config

from .base import AgentBackend, AgentEvent, GMAIL_DISABLED_TOOLS


def _config_path(worker_id: int) -> Path:
    return config.APP_DIR / f".opencode-apply-{worker_id}.json"


def _build_opencode_config(cdp_port: int) -> dict:
    """Build the per-worker opencode.json config dict."""
    return {
        "mcp": {
            "playwright": {
                "type": "local",
                "command": [
                    "npx",
                    "@playwright/mcp@latest",
                    f"--cdp-endpoint=http://localhost:{cdp_port}",
                    f"--viewport-size={config.DEFAULTS['viewport']}",
                ],
            },
            "gmail": {
                "type": "local",
                "command": [
                    "npx",
                    "-y",
                    "@gongrzhe/server-gmail-autoauth-mcp",
                ],
            },
        },
        "permission": "allow",
        "tools": {f"gmail_{t}": False for t in GMAIL_DISABLED_TOOLS},
    }


class OpenCodeBackend(AgentBackend):
    name = "opencode"
    binary = "opencode"
    default_model = ""

    def build_command(
        self,
        *,
        worker_id: int,
        cdp_port: int,
        model: str,
        worker_dir: Path,
    ) -> tuple[list[str], dict[str, str]]:
        cfg_path = _config_path(worker_id)
        cfg_path.write_text(
            json.dumps(_build_opencode_config(cdp_port)), encoding="utf-8"
        )

        cmd = [
            "opencode",
            "run",
            "--format", "json",
            "--dangerously-skip-permissions",
            "--agent", "build",
            "--dir", str(worker_dir),
            "-",
        ]
        insert_pos = 2
        if model:
            cmd.insert(insert_pos, "--model")
            cmd.insert(insert_pos + 1, model)
            insert_pos += 2

        variant = os.environ.get("APPLYPILOT_OPENCODE_VARIANT", "high").strip()
        if variant:
            cmd.insert(insert_pos, "--variant")
            cmd.insert(insert_pos + 1, variant)

        env = os.environ.copy()
        for key in list(env):
            if key.startswith("OPENCODE_") and key != "OPENCODE_CONFIG":
                del env[key]
        env["OPENCODE_CONFIG"] = str(cfg_path)
        env["PYTHONUNBUFFERED"] = "1"
        return cmd, env

    def parse_stream_line(self, line: str) -> AgentEvent:
        if not line:
            return AgentEvent(kind="unknown")
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            return AgentEvent(kind="text", text=line)

        evt_type = msg.get("type", "")
        part = msg.get("part", {}) or {}
        part_type = part.get("type", "")

        if evt_type == "text" and part_type == "text":
            text = part.get("text", "")
            return AgentEvent(kind="text", text=text) if text else AgentEvent(kind="unknown")

        if part_type == "reasoning":
            return AgentEvent(kind="unknown")

        if part_type == "tool":
            state = part.get("state", {}) or {}
            status = state.get("status", "")

            if status in ("pending", "running", "completed"):
                tool_name = part.get("tool", "")
                if tool_name.startswith("playwright_"):
                    display = tool_name[len("playwright_"):]
                elif tool_name.startswith("gmail_"):
                    display = "gmail:" + tool_name[len("gmail_"):]
                else:
                    display = tool_name
                return AgentEvent(
                    kind="tool_use",
                    tool_name=display,
                    tool_input=state.get("input", {}) or {},
                )

            if status == "error":
                return AgentEvent(
                    kind="text",
                    text=f"Tool error: {part.get('tool', '')} - {state.get('error', '')}",
                )
            return AgentEvent(kind="unknown")

        if evt_type == "step_finish" and part_type == "step-finish":
            tokens = part.get("tokens", {}) or {}
            cache = tokens.get("cache", {}) or {}
            return AgentEvent(
                kind="result",
                text="",
                stats={
                    "input_tokens": tokens.get("input", 0),
                    "output_tokens": tokens.get("output", 0),
                    "reasoning_tokens": tokens.get("reasoning", 0),
                    "cache_read": cache.get("read", 0),
                    "cache_create": cache.get("write", 0),
                    "cost_usd": part.get("cost", 0) or 0,
                    "turns": 0,
                },
            )

        if evt_type == "error":
            err_msg = msg.get("error", msg.get("message", str(msg)))
            return AgentEvent(kind="result", text=str(err_msg))

        return AgentEvent(kind="unknown")

    def cleanup(self, worker_id: int) -> None:
        pass
