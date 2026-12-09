"""OpenAI Codex CLI backend for the apply stage.

Codex reads MCP server config from ``$CODEX_HOME/config.toml`` (TOML), not
from a ``--mcp-config`` flag. For parallel workers we point ``CODEX_HOME`` at
a per-worker directory and write a generated ``config.toml`` into it. If the
user has a default ``~/.codex/auth.json`` (from ``codex login``), we copy it
into the per-worker home so saved credentials continue to work alongside
``OPENAI_API_KEY``.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

from applypilot import config

from .base import AgentBackend, AgentEvent, GMAIL_DISABLED_TOOLS


def _codex_home(worker_id: int) -> Path:
    return config.APP_DIR / f".codex-{worker_id}"


def _toml_string_list(values) -> str:
    """Encode a list of strings as a TOML inline array (with escaping)."""
    def _escape(s: str) -> str:
        # TOML basic strings: escape backslash and double quotes.
        return s.replace("\\", "\\\\").replace('"', '\\"')

    return "[" + ", ".join(f'"{_escape(v)}"' for v in values) + "]"


def _build_config_toml(cdp_port: int) -> str:
    playwright_args = [
        "@playwright/mcp@latest",
        f"--cdp-endpoint=http://localhost:{cdp_port}",
        f"--viewport-size={config.DEFAULTS['viewport']}",
    ]
    reasoning = os.environ.get("CODEX_REASONING_EFFORT", "low")
    header = ""
    if reasoning:
        header = f'reasoning_effort = "{reasoning}"\n\n'
    return (
        header
        + "[mcp_servers.playwright]\n"
        'command = "npx"\n'
        f"args = {_toml_string_list(playwright_args)}\n"
        "\n"
        "[mcp_servers.gmail]\n"
        'command = "npx"\n'
        f'args = {_toml_string_list(["-y", "@gongrzhe/server-gmail-autoauth-mcp"])}\n'
        f"disabled_tools = {_toml_string_list(GMAIL_DISABLED_TOOLS)}\n"
    )


def _seed_auth(codex_home: Path) -> None:
    """Copy any existing ``~/.codex/auth.json`` into the per-worker home.

    Codex looks only at ``$CODEX_HOME/auth.json`` for saved credentials, so
    without this a ``codex login`` done against the default home wouldn't be
    visible to our isolated worker config. Best-effort — if the file isn't
    there or can't be read, we rely on ``OPENAI_API_KEY`` instead.
    """
    default = Path.home() / ".codex" / "auth.json"
    if not default.exists():
        return
    target = codex_home / "auth.json"
    if target.exists():
        return
    try:
        shutil.copy2(default, target)
    except OSError:
        pass


class CodexBackend(AgentBackend):
    name = "codex"
    binary = "codex"
    # Empty default means "let codex pick" — avoids breaking ChatGPT-account
    # logins that reject ``--model gpt-5.1`` and similar. Users who want a
    # specific model pass ``--model <name>`` explicitly.
    default_model = ""

    def build_command(
        self,
        *,
        worker_id: int,
        cdp_port: int,
        model: str,
        worker_dir: Path,
    ) -> tuple[list[str], dict[str, str]]:
        codex_home = _codex_home(worker_id)
        # Wipe and recreate each run so stale config / session state can't bleed.
        if codex_home.exists():
            shutil.rmtree(codex_home, ignore_errors=True)
        codex_home.mkdir(parents=True, exist_ok=True)

        (codex_home / "config.toml").write_text(
            _build_config_toml(cdp_port), encoding="utf-8"
        )
        _seed_auth(codex_home)

        cmd = [
            "codex",
            "exec",
            "--json",
            "--dangerously-bypass-approvals-and-sandbox",
            "--skip-git-repo-check",
            "--sandbox", "danger-full-access",
            "--cd", str(worker_dir),
            "--ephemeral",
        ]
        if model:
            cmd[3:3] = ["--model", model]  # insert after --json for readability
        reasoning_effort = os.environ.get("APPLYPILOT_CODEX_REASONING_EFFORT", "").strip()
        if reasoning_effort:
            cmd[3:3] = ["--config", f"model_reasoning_effort={reasoning_effort!r}"]
        cmd.append("-")

        env = os.environ.copy()
        env["CODEX_HOME"] = str(codex_home)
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
            return AgentEvent(kind="text", text=line)

        msg_type = msg.get("type")

        if msg_type == "item.completed":
            item = msg.get("item", {}) or {}
            itype = item.get("type")
            if itype == "agent_message":
                return AgentEvent(kind="text", text=item.get("text", "") or "")
            if itype == "mcp_tool_call":
                # Codex item shape: {"server": "playwright", "tool": "browser_click",
                #                    "arguments": {...}, ...}
                # Dashboard expects bare tool names for playwright and a "gmail:"
                # prefix for gmail — match the Claude backend's naming so the UI
                # looks identical across backends.
                server = item.get("server", "") or ""
                tool = item.get("tool", "") or ""
                display = tool if server == "playwright" else (
                    f"gmail:{tool}" if server == "gmail" else f"{server}:{tool}"
                )
                args = item.get("arguments", {}) or {}
                if not isinstance(args, dict):
                    args = {}
                return AgentEvent(
                    kind="tool_use",
                    tool_name=display,
                    tool_input=args,
                )
            return AgentEvent(kind="unknown")

        if msg_type == "turn.completed":
            usage = msg.get("usage", {}) or {}
            return AgentEvent(
                kind="result",
                text="",
                stats={
                    "input_tokens": usage.get("input_tokens", 0),
                    "output_tokens": usage.get("output_tokens", 0),
                    "cache_read": usage.get("cached_input_tokens", 0),
                    "cache_create": 0,
                    # Codex doesn't report dollar cost in the event stream.
                    "cost_usd": 0,
                    "turns": 1,
                },
            )

        # thread.started, turn.started, item.started, turn.failed, etc. —
        # ignore. turn.failed surfaces as an empty result; the launcher will
        # hit the "no RESULT line" branch which is the right behavior.
        return AgentEvent(kind="unknown")

    def cleanup(self, worker_id: int) -> None:
        path = _codex_home(worker_id)
        try:
            if path.exists():
                shutil.rmtree(path, ignore_errors=True)
        except OSError:
            pass
