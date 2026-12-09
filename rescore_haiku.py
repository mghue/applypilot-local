#!/usr/bin/env python3
"""Rescore eligible jobs using real Claude Haiku (parallel CLI workers).

Eligible = unapplied + retriable failures (timeout / no_result_line / login_issue).
Jobs are ordered by current Gemini score DESC so best candidates are done first.

Usage (from repo root, with venv active):
    python3 rescore_haiku.py

Env vars:
    RESCORE_WORKERS  - parallel workers (default: 4)
    RESCORE_LIMIT    - max jobs to score this run (default: all)
    RESCORE_MIN      - only rescore jobs with fit_score >= N (default: 0 = all)
    RESCORE_DELAY    - seconds to sleep between each worker's jobs (default: 1)
"""

import logging
import os
import sys
import time
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

# ── Make sure we use real Anthropic, not any DeepSeek redirect ──────────────
for _var in ("ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN"):
    os.environ.pop(_var, None)

os.environ["SCORING_BACKEND"] = "claude_code"
os.environ["SCORING_MODEL"] = "haiku"

# ── Bootstrap ────────────────────────────────────────────────────────────────
_repo = Path(__file__).parent
sys.path.insert(0, str(_repo / "src"))

from applypilot.config import load_env, ensure_dirs, RESUME_PATH  # noqa: E402
from applypilot.database import init_db, get_connection  # noqa: E402
from applypilot.scoring.claude_code import (  # noqa: E402
    ClaudeCodeLimitError,
    score_job_with_claude_code,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger(__name__)

load_env()
ensure_dirs()
init_db()

# ── Config ───────────────────────────────────────────────────────────────────
workers   = int(os.environ.get("RESCORE_WORKERS", "4") or 4)
limit     = int(os.environ.get("RESCORE_LIMIT", "0") or 0)
min_score = int(os.environ.get("RESCORE_MIN", "0") or 0)
delay     = float(os.environ.get("RESCORE_DELAY", "1") or 1)

# ── Load jobs ─────────────────────────────────────────────────────────────────
resume_text = RESUME_PATH.read_text(encoding="utf-8")
conn = get_connection()
db_lock = threading.Lock()

# Each worker opens its own connection to avoid SQLite thread restriction.
_thread_local = threading.local()

def _get_thread_conn():
    if not hasattr(_thread_local, "conn"):
        _thread_local.conn = get_connection()
    return _thread_local.conn

_RETRIABLE = "('timeout', 'no_result_line', 'login_issue')"
where = (
    "full_description IS NOT NULL "
    "AND ("
    "  apply_status IS NULL OR apply_status = '' "
    f"  OR (apply_status = 'failed' AND apply_error IN {_RETRIABLE})"
    ")"
)
if min_score > 0:
    where += f" AND COALESCE(fit_score, 0) >= {min_score}"

query = f"SELECT * FROM jobs WHERE {where} ORDER BY COALESCE(fit_score, 0) DESC"
if limit > 0:
    query += f" LIMIT {limit}"

rows = conn.execute(query).fetchall()
if not rows:
    log.info("No eligible jobs found.")
    sys.exit(0)

columns = list(rows[0].keys())
jobs = [dict(zip(columns, row)) for row in rows]
total = len(jobs)

log.info(
    "Rescoring %d jobs | workers=%d delay=%.1fs min_score=%d",
    total, workers, delay, min_score,
)

# ── Worker function ───────────────────────────────────────────────────────────
scored_count = 0
error_count  = 0
counter_lock = threading.Lock()
limit_hit    = threading.Event()

def score_one(idx_job: tuple[int, dict]) -> None:
    global scored_count, error_count

    if limit_hit.is_set():
        return

    i, job = idx_job
    title     = (job.get("title") or "?")[:60]
    old_score = job.get("fit_score", "?")

    try:
        result = score_job_with_claude_code(resume_text, job, model="haiku")
    except ClaudeCodeLimitError as e:
        log.error("Claude Code limit reached: %s — signalling stop.", e)
        limit_hit.set()
        return
    except Exception as e:
        log.error("[%d/%d] ERROR '%s': %s", i, total, title, e)
        with counter_lock:
            error_count += 1
        return

    new_score = result["score"]
    now = datetime.now(timezone.utc).isoformat()

    with db_lock:
        tc = _get_thread_conn()
        tc.execute(
            "UPDATE jobs SET fit_score = ?, score_reasoning = ?, scored_at = ? WHERE url = ?",
            (
                new_score,
                f"{result.get('keywords', '')}\n{result.get('reasoning', '')}",
                now,
                job["url"],
            ),
        )
        tc.commit()

    with counter_lock:
        scored_count += 1

    delta = f"{old_score}→{new_score}" if old_score != "?" else f"new={new_score}"
    log.info("[%d/%d] score=%s  %s", i, total, delta, title)

    if delay > 0:
        time.sleep(delay)


# ── Run ───────────────────────────────────────────────────────────────────────
t0 = time.time()
with ThreadPoolExecutor(max_workers=workers) as pool:
    futures = {pool.submit(score_one, (i + 1, job)): job for i, job in enumerate(jobs)}
    for fut in as_completed(futures):
        if limit_hit.is_set():
            # Cancel pending futures
            for f in futures:
                f.cancel()
            break
        exc = fut.exception()
        if exc:
            log.error("Unhandled future exception: %s", exc)

elapsed = time.time() - t0
log.info(
    "Done: %d rescored, %d errors in %.0fs (%.1f jobs/min).",
    scored_count, error_count, elapsed, scored_count / elapsed * 60 if elapsed else 0,
)
