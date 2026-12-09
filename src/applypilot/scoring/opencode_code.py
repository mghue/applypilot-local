"""OpenCode CLI-backed scoring backend.

This mirrors the Codex/Claude scoring backends but shells out to
``opencode run``. It is only used when explicitly selected via
``SCORING_BACKEND=opencode``.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
from datetime import datetime

from applypilot import config
from applypilot.scoring.claude_code import CLAUDE_SCORE_PROMPT as _SCORE_PROMPT

log = logging.getLogger(__name__)


class OpenCodeLimitError(RuntimeError):
    """Raised when OpenCode reports a usage limit / quota has been reached."""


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
    """Parse OpenCode's JSONL stream into response text, stats, and failure."""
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

        evt_type = msg.get("type", "")
        part = msg.get("part", {}) or {}
        part_type = part.get("type", "")

        if evt_type == "text" and part_type == "text":
            text_parts.append(part.get("text", "") or "")
        elif evt_type in ("message", "assistant"):
            text = msg.get("text") or msg.get("content")
            if isinstance(text, str):
                text_parts.append(text)
        elif evt_type == "step_finish" and part_type == "step-finish":
            tokens = part.get("tokens", {}) or {}
            cache = tokens.get("cache", {}) or {}
            stats = {
                "input_tokens": tokens.get("input", 0),
                "output_tokens": tokens.get("output", 0),
                "reasoning_tokens": tokens.get("reasoning", 0),
                "cache_read": cache.get("read", 0),
                "cache_create": cache.get("write", 0),
                "cost_usd": part.get("cost", 0) or 0,
                "turns": 1,
            }
        elif evt_type == "error":
            err = msg.get("error") or msg.get("message") or msg
            failure = json.dumps(err) if isinstance(err, dict) else str(err)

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
        raise ValueError("Could not parse OpenCode JSON response")

    score = int(payload.get("score", 0))
    score = max(1, min(10, score))
    keywords = payload.get("keywords", [])
    if isinstance(keywords, list):
        keywords_text = ", ".join(str(k).strip() for k in keywords if str(k).strip())
    else:
        keywords_text = str(keywords).strip()
    reasoning = str(payload.get("reasoning", "")).strip()
    return {"score": score, "keywords": keywords_text, "reasoning": reasoning}


_LIMIT_MARKERS: tuple[str, ...] = (
    "usage limit",
    "rate limit",
    "quota",
    "too many requests",
    "plan limit",
    "exceeded",
    "insufficient credits",
)


def _looks_like_limit(msg: str) -> bool:
    lowered = msg.lower()
    return any(marker in lowered for marker in _LIMIT_MARKERS)


def score_job_with_opencode(
    resume_text: str,
    job: dict,
    model: str = "opencode-go/deepseek-v4-flash",
    timeout_seconds: int = 180,
) -> dict:
    """Score a single job using the local OpenCode CLI."""
    prompt = _build_prompt(resume_text, job)

    cmd = [
        "opencode",
        "run",
        "--format", "json",
        "--dangerously-skip-permissions",
        "--agent", "build",
        "--dir", str(config.APP_DIR),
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
    env["PYTHONUNBUFFERED"] = "1"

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
    log_path = config.LOG_DIR / f"opencode_score_{ts}_{safe_site}.txt"
    log_path.write_text(text or proc.stdout or proc.stderr, encoding="utf-8")

    if failure is not None:
        if _looks_like_limit(failure):
            raise OpenCodeLimitError(failure)
        raise RuntimeError(f"OpenCode turn failed: {failure}")

    if proc.returncode not in (0, None):
        combined = (proc.stderr or "") + "\n" + text
        if _looks_like_limit(combined):
            raise OpenCodeLimitError(combined.strip() or "OpenCode usage limit reached")
        raise RuntimeError(f"OpenCode exited with status {proc.returncode}")

    if not text:
        raise RuntimeError("OpenCode returned empty output")

    result = _parse_response(text)
    if stats:
        result["stats"] = stats
    return result
