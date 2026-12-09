"""Claude Code-backed scoring backend.

This module is intentionally isolated from the rest of the scoring pipeline so
the main apply/discovery flow is unaffected unless explicitly enabled.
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


class ClaudeCodeLimitError(RuntimeError):
    """Raised when Claude Code reports the local usage limit has been reached."""


CLAUDE_SCORE_PROMPT = """You are a job fit evaluator.

Score how well the candidate fits the role on a 1-10 scale.

Scoring guide:
- 9-10: direct strong fit across core responsibilities and skills
- 7-8: good fit with minor gaps
- 5-6: partial fit with some important gaps
- 3-4: weak fit
- 1-2: poor fit

Be realistic about seniority, domain match, and technical overlap.

For clearly quantitative roles (quant researcher, quant developer, quant trader, modeler, derivatives pricing, portfolio optimization, risk modeling), weight core quant fit heavily:
- mathematics, statistics, machine learning, optimization, pricing, risk, portfolio construction, and strong Python/C++/SQL foundations
- transferable quant experience across asset classes or adjacent quantitative domains

Do not over-penalize missing niche vendor tools or stack-specific items such as SAS, Bloomberg, Aladdin, Snowflake, Tableau, Gurobi, CPLEX, or similar tools if the core quant fit is otherwise strong.
Do not over-penalize being slightly under an experience threshold when the role is otherwise a strong quantitative match.
Still penalize genuine domain mismatches for non-quant roles, people-management roles, compliance/operations roles, or jobs whose main work is not quantitative despite containing words like quant, pricing, analyst, or strategy.

Return ONLY valid JSON with this exact schema:
{"score": 1-10, "keywords": ["keyword1", "keyword2"], "reasoning": "2-3 sentence explanation"}
"""


def _build_prompt(resume_text: str, job: dict) -> str:
    job_text = (
        f"TITLE: {job['title']}\n"
        f"COMPANY: {job.get('site', 'N/A')}\n"
        f"LOCATION: {job.get('location', 'N/A')}\n\n"
        f"DESCRIPTION:\n{(job.get('full_description') or '')[:6000]}"
    )
    return (
        f"{CLAUDE_SCORE_PROMPT}\n\n"
        f"RESUME:\n{resume_text}\n\n"
        f"---\n\n"
        f"JOB POSTING:\n{job_text}\n"
    )


def _extract_text(output_lines: list[str]) -> tuple[str, dict]:
    text_parts: list[str] = []
    stats: dict = {}

    for raw_line in output_lines:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            text_parts.append(line)
            continue

        msg_type = msg.get("type")
        if msg_type == "assistant":
            for block in msg.get("message", {}).get("content", []):
                if block.get("type") == "text":
                    text_parts.append(block.get("text", ""))
        elif msg_type == "result":
            stats = {
                "input_tokens": msg.get("usage", {}).get("input_tokens", 0),
                "output_tokens": msg.get("usage", {}).get("output_tokens", 0),
                "cost_usd": msg.get("total_cost_usd", 0),
                "turns": msg.get("num_turns", 0),
            }
            text_parts.append(msg.get("result", ""))

    return "\n".join(p for p in text_parts if p).strip(), stats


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
        raise ValueError("Could not parse Claude Code JSON response")

    score = int(payload.get("score", 0))
    score = max(1, min(10, score))
    keywords = payload.get("keywords", [])
    if isinstance(keywords, list):
        keywords_text = ", ".join(str(k).strip() for k in keywords if str(k).strip())
    else:
        keywords_text = str(keywords).strip()
    reasoning = str(payload.get("reasoning", "")).strip()
    return {"score": score, "keywords": keywords_text, "reasoning": reasoning}


def score_job_with_claude_code(
    resume_text: str,
    job: dict,
    model: str = "haiku",
    timeout_seconds: int = 180,
) -> dict:
    """Score a single job with the local Claude Code CLI."""
    prompt = _build_prompt(resume_text, job)
    cmd = [
        "claude",
        "--model",
        model,
        "-p",
        "--permission-mode",
        "bypassPermissions",
        "--no-session-persistence",
        "--output-format",
        "stream-json",
        "--verbose",
        "-",
    ]

    env = os.environ.copy()
    env.pop("CLAUDECODE", None)
    env.pop("CLAUDE_CODE_ENTRYPOINT", None)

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
    text, stats = _extract_text(output_lines)

    ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    safe_site = str(job.get("site", "unknown"))[:20]
    log_path = config.LOG_DIR / f"claude_score_{ts}_{safe_site}.txt"
    log_path.write_text(text or proc.stdout or proc.stderr, encoding="utf-8")

    if "You've hit your limit" in text or "You've hit your limit" in proc.stdout:
        raise ClaudeCodeLimitError(text or "Claude Code usage limit reached")

    if proc.returncode not in (0, None):
        raise RuntimeError(f"Claude Code exited with status {proc.returncode}")

    if not text:
        raise RuntimeError("Claude Code returned empty output")

    result = _parse_response(text)
    if stats:
        result["stats"] = stats
    return result
