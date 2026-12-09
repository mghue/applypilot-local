"""Codex CLI-backed scoring backend.

Mirrors :mod:`applypilot.scoring.claude_code` but shells out to OpenAI's
``codex exec`` binary instead. Intentionally isolated from the rest of the
scoring pipeline so it only runs when explicitly selected via
``SCORING_BACKEND=codex`` or the apply stage's ``--agent codex``.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
from datetime import datetime

from applypilot import config

log = logging.getLogger(__name__)


class CodexLimitError(RuntimeError):
    """Raised when Codex reports a usage limit / quota has been reached."""


# Codex produces the same JSON answers as Claude given the same instructions,
# so we reuse the Claude scoring prompt verbatim to keep scoring behavior
# identical across backends. Import lazily to avoid a hard dependency.
from applypilot.scoring.claude_code import CLAUDE_SCORE_PROMPT as _SCORE_PROMPT


def _build_prompt(resume_text: str, job: dict) -> str:
    job_text = (
        f"TITLE: {job['title']}\n"
        f"COMPANY: {job.get('site', 'N/A')}\n"
        f"LOCATION: {job.get('location', 'N/A')}\n\n"
        f"DESCRIPTION:\n{(job.get('full_description') or '')[:6000]}"
    )
    return (
        f"{_SCORE_PROMPT}\n\n"
        f"RESUME:\n{resume_text}\n\n"
        f"---\n\n"
        f"JOB POSTING:\n{job_text}\n"
    )


def _extract_text(output_lines: list[str]) -> tuple[str, dict, str | None]:
    """Parse Codex's JSONL stream.

    Returns ``(text, stats, failure_message)``. ``failure_message`` is set
    when a ``turn.failed`` / ``error`` event is seen; callers raise
    :class:`CodexLimitError` or :class:`RuntimeError` based on its content.
    """
    text_parts: list[str] = []
    stats: dict = {}
    failure: str | None = None

    for raw_line in output_lines:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            text_parts.append(line)
            continue

        mtype = msg.get("type")
        if mtype == "item.completed":
            item = msg.get("item", {}) or {}
            if item.get("type") == "agent_message":
                text_parts.append(item.get("text", "") or "")
        elif mtype == "turn.completed":
            usage = msg.get("usage", {}) or {}
            stats = {
                "input_tokens": usage.get("input_tokens", 0),
                "output_tokens": usage.get("output_tokens", 0),
                "cache_read": usage.get("cached_input_tokens", 0),
                "cost_usd": 0,  # Codex doesn't report dollar cost.
                "turns": 1,
            }
        elif mtype in ("error", "turn.failed"):
            # Either a top-level ``error`` item or a ``turn.failed`` with a
            # nested ``error.message`` payload. Capture whichever is present.
            msg_text = msg.get("message") or ""
            if not msg_text:
                err = msg.get("error") or {}
                if isinstance(err, dict):
                    msg_text = err.get("message") or json.dumps(err)
                else:
                    msg_text = str(err)
            failure = str(msg_text).strip() or "Codex turn failed"

    return "\n".join(p for p in text_parts if p).strip(), stats, failure


def _parse_response(text: str) -> dict:
    decoder = json.JSONDecoder()
    candidates = [text.strip()]
    candidates.extend(
        block.strip()
        for block in re.findall(r"```(?:json)?\s*(.*?)```", text, flags=re.IGNORECASE | re.DOTALL)
        if block.strip()
    )

    payload = None
    for candidate in candidates:
        for idx, char in enumerate(candidate):
            if char != "{":
                continue
            try:
                parsed, _ = decoder.raw_decode(candidate[idx:])
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                payload = parsed
                break
        if payload is not None:
            break

    if payload is None:
        raise ValueError("Could not parse Codex JSON response")

    score = int(payload.get("score", 0))
    score = max(1, min(10, score))
    keywords = payload.get("keywords", [])
    if isinstance(keywords, list):
        keywords_text = ", ".join(str(k).strip() for k in keywords if str(k).strip())
    else:
        keywords_text = str(keywords).strip()
    reasoning = str(payload.get("reasoning", "")).strip()
    return {"score": score, "keywords": keywords_text, "reasoning": reasoning}


# Substrings that indicate a usage / rate limit in Codex's error stream.
# Matched case-insensitively.
_LIMIT_MARKERS: tuple[str, ...] = (
    "usage limit",
    "rate limit",
    "quota",
    "too many requests",
    "plan limit",
    "exceeded",
)


def _looks_like_limit(msg: str) -> bool:
    lowered = msg.lower()
    return any(marker in lowered for marker in _LIMIT_MARKERS)


def score_job_with_codex(
    resume_text: str,
    job: dict,
    model: str = "gpt-5.4",
    timeout_seconds: int = 180,
) -> dict:
    """Score a single job using the local Codex CLI."""
    prompt = _build_prompt(resume_text, job)

    cmd = [
        "codex",
        "exec",
        "--json",
        "--dangerously-bypass-approvals-and-sandbox",
        "--skip-git-repo-check",
        "--sandbox", "read-only",
        "--ignore-user-config",
        "--ephemeral",
    ]
    if model:
        cmd[3:3] = ["--model", model]
    cmd.append("-")

    env = os.environ.copy()

    proc = subprocess.run(
        cmd,
        input=prompt,
        text=True,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        cwd=str(config.APP_DIR),
        timeout=timeout_seconds,
        check=False,
    )

    output_lines = proc.stdout.splitlines()
    text, stats, failure = _extract_text(output_lines)

    ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    safe_site = str(job.get("site", "unknown"))[:20]
    log_path = config.LOG_DIR / f"codex_score_{ts}_{safe_site}.txt"
    log_path.write_text(text or proc.stdout or proc.stderr, encoding="utf-8")

    if failure is not None:
        if _looks_like_limit(failure):
            raise CodexLimitError(failure)
        raise RuntimeError(f"Codex turn failed: {failure}")

    if proc.returncode not in (0, None):
        # Last-ditch stderr scan for limit signals before treating it as generic.
        combined = (proc.stderr or "") + "\n" + text
        if _looks_like_limit(combined):
            raise CodexLimitError(combined.strip() or "Codex usage limit reached")
        raise RuntimeError(f"Codex exited with status {proc.returncode}")

    if not text:
        raise RuntimeError("Codex returned empty output")

    result = _parse_response(text)
    if stats:
        result["stats"] = stats
    return result
