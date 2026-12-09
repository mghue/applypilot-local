"""Apply orchestration: acquire jobs, spawn Claude Code sessions, track results.

This is the main entry point for the apply pipeline. It pulls jobs from
the database, launches Chrome + Claude Code for each one, parses the
result, and updates the database. Supports parallel workers via --workers.
"""

import atexit
import logging
import os
import platform
import queue
import re
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path

from rich.console import Console
from rich.live import Live

from applypilot import config
from applypilot.database import get_connection, normalize_job_url
from applypilot.apply import prompt as prompt_mod
from applypilot.apply.backends import get_backend
from applypilot.apply.urls import effective_application_url, is_direct_linkedin_job
from applypilot.scoring.claude_code import score_job_with_claude_code
from applypilot.apply.chrome import (
    launch_chrome, cleanup_worker, kill_all_chrome,
    reset_worker_dir, cleanup_on_exit, _kill_process_tree,
    BASE_CDP_PORT, TabActivator,
)
from applypilot.apply.dashboard import (
    init_worker, update_state, add_event, get_state,
    render_full, get_totals,
)

logger = logging.getLogger(__name__)

# Blocked sites loaded from config/sites.yaml
def _load_blocked():
    from applypilot.config import load_blocked_sites
    return load_blocked_sites()

# How often to poll the DB when the queue is empty (seconds)
POLL_INTERVAL = config.DEFAULTS["poll_interval"]

# Thread-safe shutdown coordination
_stop_event = threading.Event()

# Track active agent (Claude Code / Codex CLI) processes for Ctrl+C skip handling.
_agent_procs: dict[int, subprocess.Popen] = {}
_agent_lock = threading.Lock()

# Each process run gets unique DB ownership. This prevents a delayed worker
# from finalizing a job that was released and reacquired after sleep/restart.
_run_id = ""
_active_jobs: dict[int, str] = {}
_active_jobs_lock = threading.Lock()

SLEEP_GAP_THRESHOLD_SECONDS = 30.0
PROCESS_EXIT_DRAIN_SECONDS = 1.0
DB_LOCK_RETRY_SECONDS = 1.0

# Register cleanup on exit
atexit.register(cleanup_on_exit)
if platform.system() != "Windows":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))


def _worker_owner_id(worker_id: int) -> str:
    return f"{_run_id}:worker-{worker_id}" if _run_id else f"worker-{worker_id}"


def _sleep_gap_seconds(
    previous_wall: float,
    previous_monotonic: float,
    current_wall: float,
    current_monotonic: float,
) -> float:
    """Return wall time that elapsed while the monotonic clock was paused."""
    wall_elapsed = max(0.0, current_wall - previous_wall)
    active_elapsed = max(0.0, current_monotonic - previous_monotonic)
    return max(0.0, wall_elapsed - active_elapsed)


def _track_active_job(worker_id: int, url: str | None) -> None:
    with _active_jobs_lock:
        if url is None:
            _active_jobs.pop(worker_id, None)
        else:
            _active_jobs[worker_id] = url


# ---------------------------------------------------------------------------
# Stale agent cleanup
# ---------------------------------------------------------------------------

def _kill_stale_agent(worker_id: int, agent: str) -> None:
    """Kill any zombie agent process left over from a previous timed-out run.

    When a job times out, ``_kill_process_tree`` usually cleans up, but
    occasionally a child process survives. If the next job spawns a new
    agent while the zombie is still holding the MCP config, the new
    process can get a 0ms empty response. This function searches for any
    process whose command line matches the worker's MCP config file and
    kills it before the new spawn.
    """
    # Identify the marker that ties a process to this specific worker.
    if agent == "codex":
        marker = f".codex-{worker_id}"
    elif agent == "opencode":
        marker = f".opencode-apply-{worker_id}.json"
    else:
        marker = f".mcp-apply-{worker_id}.json"

    try:
        result = subprocess.run(
            ["pgrep", "-f", marker],
            capture_output=True, text=True, timeout=5,
        )
        my_pid = os.getpid()
        parent_pid = os.getppid()
        pids = [
            int(line) for line in result.stdout.splitlines()
            if line.strip().isdigit()
            and int(line) != my_pid
            and int(line) != parent_pid
        ]
        if pids:
            logger.info(
                "Worker %d: killing %d stale %s process(es): %s",
                worker_id, len(pids), agent, pids,
            )
            for pid in pids:
                _kill_process_tree(pid)
    except Exception:
        logger.debug("Stale agent cleanup failed for worker %d", worker_id, exc_info=True)


# ---------------------------------------------------------------------------
# Database operations
# ---------------------------------------------------------------------------

def _review_eligible_clause(require_review: bool, alias: str = "") -> str:
    """Return SQL requiring explicit approval or an auto-approve score."""
    prefix = f"{alias}." if alias else ""
    if not require_review:
        return f"AND ({prefix}review_status IS NULL OR {prefix}review_status = 'approved')"

    auto_score = int(config.DEFAULTS["auto_approve_min_score"])
    return (
        f"AND ({prefix}review_status = 'approved' "
        f"OR ({prefix}review_status IS NULL AND COALESCE({prefix}fit_score, 0) >= {auto_score}))"
    )


def _effective_apply_url_sql(alias: str = "") -> str:
    """Return the SQL expression matching effective_application_url()."""
    prefix = f"{alias}." if alias else ""
    application_url = f"{prefix}application_url"
    source_url = f"{prefix}url"
    return (
        "CASE "
        f"WHEN LOWER(TRIM(COALESCE({application_url}, ''))) LIKE 'http://%' "
        f"OR LOWER(TRIM(COALESCE({application_url}, ''))) LIKE 'https://%' "
        f"THEN TRIM({application_url}) ELSE {source_url} END"
    )


def _direct_linkedin_sql(url_expression: str) -> str:
    normalized = f"LOWER({url_expression})"
    return (
        f"({normalized} LIKE 'http://linkedin.com/%' "
        f"OR {normalized} LIKE 'https://linkedin.com/%' "
        f"OR {normalized} LIKE 'http://%.linkedin.com/%' "
        f"OR {normalized} LIKE 'https://%.linkedin.com/%')"
    )


def _linkedin_slot_available_clause(alias: str = "") -> str:
    """Allow external jobs, but only one direct LinkedIn job at a time."""
    candidate = _direct_linkedin_sql(_effective_apply_url_sql(alias))
    active = _direct_linkedin_sql(_effective_apply_url_sql("linkedin_active"))
    return (
        f"AND (NOT {candidate} OR NOT EXISTS ("
        "SELECT 1 FROM jobs linkedin_active "
        "WHERE linkedin_active.apply_status = 'in_progress' "
        f"AND {active}"
        "))"
    )


def acquire_job(target_url: str | None = None, min_score: int = config.DEFAULTS["min_score"],
                worker_id: int = 0, require_review: bool = True,
                owner_id: str | None = None) -> dict | None:
    """Atomically acquire the next job to apply to.

    Args:
        target_url: Apply to a specific URL instead of picking from queue.
        min_score: Minimum fit_score threshold for already-scored jobs.
        worker_id: Worker claiming this job (for tracking).
        require_review: When True, pick approved jobs plus unreviewed jobs at the auto-approve score.
        owner_id: Unique process/worker owner for safe lock release.

    Returns:
        Job dict or None if the queue is empty.
    """
    conn = get_connection()
    try:
        if require_review:
            min_score = 0

        conn.execute("BEGIN IMMEDIATE")

        if target_url:
            review_clause = _review_eligible_clause(require_review)
            linkedin_slot_clause = _linkedin_slot_available_clause()
            # Try exact match first, fall back to LIKE only if needed.
            # The old LIKE pattern stripped query params (e.g. Indeed's ?jk=)
            # which caused it to match ANY job from the same site.
            row = conn.execute(f"""
                SELECT url, title, site, application_url, tailored_resume_path,
                       fit_score, location, full_description, cover_letter_path
                FROM jobs
                WHERE (url = ? OR application_url = ?)
                  AND (apply_status IS NULL OR apply_status != 'in_progress')
                  {review_clause}
                  {linkedin_slot_clause}
                LIMIT 1
            """, (target_url, target_url)).fetchone()
            if not row:
                # Fuzzy fallback — include query params in the LIKE to
                # stay specific (e.g. %jk=3324a367% not just %viewjob%).
                like = f"%{target_url.split('?')[0].rstrip('/')}%"
                # Also include the full URL as a tighter LIKE
                like_full = f"%{target_url.rstrip('/')}%"
                row = conn.execute(f"""
                    SELECT url, title, site, application_url, tailored_resume_path,
                           fit_score, location, full_description, cover_letter_path
                    FROM jobs
                    WHERE (application_url LIKE ? OR url LIKE ?
                           OR application_url LIKE ? OR url LIKE ?)
                      AND (apply_status IS NULL OR apply_status != 'in_progress')
                      {review_clause}
                      {linkedin_slot_clause}
                    ORDER BY CASE WHEN url LIKE ? THEN 0 ELSE 1 END
                    LIMIT 1
                """, (like_full, like_full, like, like, like_full)).fetchone()
        else:
            blocked_sites, blocked_patterns = _load_blocked()
            # Build parameterized filters to avoid SQL injection
            params: list = [min_score]
            site_clause = ""
            if blocked_sites:
                placeholders = ",".join("?" * len(blocked_sites))
                site_clause = f"AND site NOT IN ({placeholders})"
                params.extend(blocked_sites)
            url_clauses = ""
            if blocked_patterns:
                url_clauses = " ".join(
                    "AND COALESCE(NULLIF(application_url, ''), url) NOT LIKE ?"
                    for _ in blocked_patterns
                )
                params.extend(blocked_patterns)

            # Review state is separate from execution status. By default, jobs
            # are eligible when approved or unreviewed at the auto-approve score.
            review_clause = _review_eligible_clause(require_review)
            dedupe_review_clause = _review_eligible_clause(require_review, alias="j3")
            status_clause = "(apply_status IS NULL OR apply_status = 'failed')"
            linkedin_slot_clause = _linkedin_slot_available_clause()
            direct_linkedin_order = _direct_linkedin_sql(_effective_apply_url_sql())

            row = conn.execute(f"""
                SELECT url, title, site, application_url, tailored_resume_path,
                       fit_score, location, full_description, cover_letter_path
                FROM jobs
                WHERE {status_clause}
                  {review_clause}
                  AND (apply_attempts IS NULL OR apply_attempts < ?)
                  AND (
                        review_status = 'approved'
                        OR fit_score >= ?
                        OR (fit_score IS NULL AND full_description IS NOT NULL)
                  )
                  {linkedin_slot_clause}
                  AND full_description NOT LIKE '%DataAnnotation%'
                  AND full_description NOT LIKE '%train AI models%'
                  AND full_description NOT LIKE '%data labeling%'
                  AND full_description NOT LIKE '%set your rate%'
                  AND full_description NOT LIKE '%contractor marketplace%'
                  /* Skip if same application_url was already applied */
                  AND NOT EXISTS (
                      SELECT 1 FROM jobs j2
                      WHERE j2.application_url = jobs.application_url
                        AND j2.application_url IS NOT NULL
                        AND j2.application_url != ''
                        AND j2.apply_status = 'applied'
                  )
                  /* Deduplicate: pick only one row per application_url */
                  AND (
                      application_url IS NULL OR application_url = ''
                      OR url = (
                          SELECT j3.url FROM jobs j3
                          WHERE j3.application_url = jobs.application_url
                            AND (j3.apply_status IS NULL OR j3.apply_status = 'failed')
                            {dedupe_review_clause}
                          ORDER BY j3.fit_score DESC, j3.url
                          LIMIT 1
                      )
                  )
                  {site_clause}
                  {url_clauses}
                ORDER BY CASE WHEN fit_score IS NULL THEN 1 ELSE 0 END,
                         fit_score DESC,
                         CASE WHEN {direct_linkedin_order} THEN 1 ELSE 0 END,
                         COALESCE(date_posted, discovered_at) DESC,
                         url
                LIMIT 1
            """, [config.DEFAULTS["max_apply_attempts"]] + params).fetchone()

        if not row:
            conn.rollback()
            return None

        job = dict(row)
        job["url"] = normalize_job_url(job.get("url"))
        job["application_url"] = normalize_job_url(job.get("application_url"))

        # Apply flow always uses the canonical raw resume.
        if not config.RESUME_PDF_PATH.exists():
            conn.rollback()
            logger.error("Raw resume missing at %s", config.RESUME_PDF_PATH)
            return None
        job["tailored_resume_path"] = str(config.RESUME_PDF_PATH)

        # Skip manual ATS sites (unsolvable CAPTCHAs)
        from applypilot.config import is_manual_ats
        apply_url = effective_application_url(job)
        if not str(apply_url).startswith(("http://", "https://")):
            conn.execute(
                "UPDATE jobs SET apply_status = 'failed', apply_error = 'invalid_apply_url', "
                "apply_attempts = 99, agent_id = NULL, "
                "review_status = COALESCE(review_status, 'approved') "
                "WHERE url = ?",
                (job["url"],),
            )
            conn.commit()
            logger.info("Skipping invalid apply URL: %s", str(apply_url)[:120])
            return None
        if is_manual_ats(apply_url):
            conn.execute(
                "UPDATE jobs SET apply_status = 'manual', apply_error = 'manual ATS', "
                "review_status = COALESCE(review_status, 'approved') WHERE url = ?",
                (job["url"],),
            )
            conn.commit()
            logger.info("Skipping manual ATS: %s", job["url"][:80])
            return None

        now = datetime.now(timezone.utc).isoformat()
        owner_id = owner_id or _worker_owner_id(worker_id)
        conn.execute("""
            UPDATE jobs SET apply_status = 'in_progress',
                           apply_error = NULL,
                           agent_id = ?,
                           last_attempted_at = ?
            WHERE url = ?
        """, (owner_id, now, job["url"]))
        conn.commit()

        return job
    except Exception:
        conn.rollback()
        raise


def mark_result(url: str, status: str, error: str | None = None,
                permanent: bool = False, duration_ms: int | None = None,
                task_id: str | None = None,
                owner_id: str | None = None) -> None:
    """Update a job's apply status in the database."""
    conn = get_connection()
    now = datetime.now(timezone.utc).isoformat()
    owner_clause = " AND agent_id = ?" if owner_id else ""
    if status == "applied":
        params: list = [now, duration_ms, task_id, url]
        if owner_id:
            params.append(owner_id)
        conn.execute(f"""
            UPDATE jobs SET apply_status = 'applied', applied_at = ?,
                           apply_error = NULL, agent_id = NULL,
                           apply_duration_ms = ?, apply_task_id = ?,
                           review_status = COALESCE(review_status, 'approved')
            WHERE url = ?{owner_clause}
        """, params)
    else:
        attempts = 99 if permanent else "COALESCE(apply_attempts, 0) + 1"
        params = [status, error or "unknown", duration_ms, task_id, url]
        if owner_id:
            params.append(owner_id)
        conn.execute(f"""
            UPDATE jobs SET apply_status = ?, apply_error = ?,
                           apply_attempts = {attempts}, agent_id = NULL,
                           apply_duration_ms = ?, apply_task_id = ?,
                           review_status = COALESCE(review_status, 'approved')
            WHERE url = ?{owner_clause}
        """, params)
    conn.commit()


def _persist_apply_stats(url: str, model: str | None, stats: dict) -> None:
    """Persist per-application model + token/cost telemetry.

    Captures which model ran the application and its accumulated token/cost
    usage, so v4-flash vs mimo (and any other model) can be compared over time.
    Written separately from mark_result so it covers every outcome path.
    """
    stats = stats or {}
    conn = get_connection()
    conn.execute(
        """
        UPDATE jobs SET apply_model = ?,
                        apply_input_tokens = ?,
                        apply_output_tokens = ?,
                        apply_reasoning_tokens = ?,
                        apply_cache_read = ?,
                        apply_cache_write = ?,
                        apply_cost_usd = ?
        WHERE url = ?
        """,
        (
            model,
            stats.get("input_tokens"),
            stats.get("output_tokens"),
            stats.get("reasoning_tokens"),
            stats.get("cache_read"),
            stats.get("cache_create"),
            stats.get("cost_usd"),
            url,
        ),
    )
    conn.commit()


def release_lock(url: str, owner_id: str | None = None) -> None:
    """Release the in_progress lock without changing status."""
    conn = get_connection()
    owner_clause = " AND agent_id = ?" if owner_id else ""
    params: list = [url]
    if owner_id:
        params.append(owner_id)
    conn.execute(
        "UPDATE jobs SET apply_status = NULL, apply_error = NULL, agent_id = NULL "
        f"WHERE url = ? AND apply_status = 'in_progress'{owner_clause}",
        params,
    )
    conn.commit()


def release_owner_jobs(owner_id: str) -> int:
    """Release every in-progress job held by one worker owner."""
    conn = get_connection()
    cursor = conn.execute(
        """
        UPDATE jobs SET apply_status = NULL, apply_error = NULL,
                        agent_id = NULL, last_attempted_at = NULL,
                        apply_duration_ms = NULL, apply_task_id = NULL,
                        verification_confidence = NULL
        WHERE apply_status = 'in_progress' AND agent_id = ?
        """,
        (owner_id,),
    )
    conn.commit()
    return cursor.rowcount


def release_run_jobs(run_id: str) -> int:
    """Release in-progress jobs owned by this process run without a penalty."""
    if not run_id:
        return 0
    conn = get_connection()
    cursor = conn.execute(
        """
        UPDATE jobs SET apply_status = NULL, apply_error = NULL,
                        agent_id = NULL, last_attempted_at = NULL,
                        apply_duration_ms = NULL, apply_task_id = NULL,
                        verification_confidence = NULL
        WHERE apply_status = 'in_progress' AND agent_id LIKE ?
        """,
        (f"{run_id}:worker-%",),
    )
    conn.commit()
    return cursor.rowcount


def recover_stale_in_progress(
    active_run_id: str,
    stale_after_seconds: float | None = None,
) -> int:
    """Release old locks not owned by the current process run."""
    if stale_after_seconds is None:
        stale_after_seconds = float(config.DEFAULTS["apply_timeout"]) + 300.0
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=stale_after_seconds)
    conn = get_connection()
    cursor = conn.execute(
        """
        UPDATE jobs SET apply_status = NULL, apply_error = NULL,
                        agent_id = NULL, last_attempted_at = NULL,
                        apply_duration_ms = NULL, apply_task_id = NULL,
                        verification_confidence = NULL
        WHERE apply_status = 'in_progress'
          AND (agent_id IS NULL OR agent_id NOT LIKE ?)
          AND (
                last_attempted_at IS NULL
                OR julianday(last_attempted_at) <= julianday(?)
          )
        """,
        (f"{active_run_id}:worker-%", cutoff.isoformat()),
    )
    conn.commit()
    return cursor.rowcount


def save_score(url: str, result: dict, keep_in_progress: bool = True) -> None:
    """Persist a scoring result for a claimed job.

    Args:
        url: Job URL.
        result: {"score": int, "keywords": str, "reasoning": str}
        keep_in_progress: If False, also release the apply lock.
    """
    conn = get_connection()
    now = datetime.now(timezone.utc).isoformat()
    status_sql = "" if keep_in_progress else ", apply_status = NULL, apply_error = NULL, agent_id = NULL"
    conn.execute(
        f"UPDATE jobs SET fit_score = ?, score_reasoning = ?, scored_at = ?{status_sql} WHERE url = ?",
        (
            result["score"],
            f"{result['keywords']}\n{result['reasoning']}",
            now,
            url,
        ),
    )
    conn.commit()


def score_if_needed(job: dict, min_score: int, worker_id: int,
                    agent: str = "claude") -> tuple[dict, bool]:
    """Score an unscored claimed job and decide whether to continue to apply.

    Apply-time scoring always uses Claude Code + Haiku (fast, cheap, good
    enough). ``SCORING_MODEL`` env var overrides the model. The ``agent``
    parameter is accepted for signature compatibility but does not change
    the scorer; for Codex-driven scoring on the batch stage use
    ``SCORING_BACKEND=codex applypilot run score`` instead.

    Returns:
        Tuple of (job, should_continue_to_apply)
    """
    if job.get("fit_score") is not None:
        return job, True

    resume_text = ""
    if config.RESUME_PATH.exists():
        resume_text = config.RESUME_PATH.read_text(encoding="utf-8")

    if not resume_text:
        result = {"score": 0, "keywords": "", "reasoning": "Missing resume text for scoring"}
    else:
        try:
            model = os.environ.get("SCORING_MODEL", "haiku").strip() or "haiku"
            result = score_job_with_claude_code(resume_text, job, model=model)
        except Exception as e:
            logger.exception("Worker %d scoring error for %s", worker_id, job.get("title", "?"))
            result = {"score": 0, "keywords": "", "reasoning": f"Scoring error: {e}"}

    job["fit_score"] = result["score"]
    job["score_reasoning"] = f"{result['keywords']}\n{result['reasoning']}"

    if result["score"] >= min_score:
        save_score(job["url"], result, keep_in_progress=True)
        return job, True

    save_score(job["url"], result, keep_in_progress=False)
    return job, False


# ---------------------------------------------------------------------------
# Utility modes (--gen, --mark-applied, --mark-failed, --reset-failed)
# ---------------------------------------------------------------------------

def gen_prompt(target_url: str, min_score: int = config.DEFAULTS["min_score"],
               model: str = "sonnet", worker_id: int = 0,
               agent: str = "claude", require_review: bool = True) -> Path | None:
    """Generate a prompt file for manual debugging.

    Also writes whatever per-worker config files the selected backend needs,
    so the printed reproducer command will work as-is.

    Returns:
        Path to the generated prompt file, or None if no job found.
    """
    job = acquire_job(
        target_url=target_url,
        min_score=min_score,
        worker_id=worker_id,
        require_review=require_review,
    )
    if not job:
        return None

    resume_text = ""
    if config.RESUME_PATH.exists():
        resume_text = config.RESUME_PATH.read_text(encoding="utf-8")

    prompt = prompt_mod.build_prompt(job=job, tailored_resume=resume_text)

    # Release the lock so the job stays available
    release_lock(job["url"])

    # Write prompt file
    config.ensure_dirs()
    site_slug = (job.get("site") or "unknown")[:20].replace(" ", "_")
    prompt_file = config.LOG_DIR / f"prompt_{site_slug}_{job['title'][:30].replace(' ', '_')}.txt"
    prompt_file.write_text(prompt, encoding="utf-8")

    # Materialize the backend's per-worker config as a side effect so the
    # printed reproducer command works immediately.
    port = BASE_CDP_PORT + worker_id
    worker_dir = reset_worker_dir(worker_id)
    backend = get_backend(agent)
    backend.build_command(
        worker_id=worker_id, cdp_port=port, model=model, worker_dir=worker_dir,
    )

    return prompt_file


def mark_job(url: str, status: str, reason: str | None = None) -> None:
    """Manually mark a job's apply status in the database.

    Args:
        url: Job URL to mark.
        status: Either 'applied' or 'failed'.
        reason: Failure reason (only for status='failed').
    """
    conn = get_connection()
    now = datetime.now(timezone.utc).isoformat()
    if status == "applied":
        conn.execute("""
            UPDATE jobs SET apply_status = 'applied', applied_at = ?,
                           apply_error = NULL, agent_id = NULL,
                           review_status = COALESCE(review_status, 'approved')
            WHERE url = ?
        """, (now, url))
    else:
        conn.execute("""
            UPDATE jobs SET apply_status = 'failed', apply_error = ?,
                           apply_attempts = 99, agent_id = NULL,
                           review_status = COALESCE(review_status, 'approved')
            WHERE url = ?
        """, (reason or "manual", url))
    conn.commit()


def reset_failed() -> int:
    """Reset all failed jobs so they can be retried.

    Returns:
        Number of jobs reset.
    """
    conn = get_connection()
    cursor = conn.execute("""
        UPDATE jobs SET apply_status = NULL, apply_error = NULL,
                       apply_attempts = 0, agent_id = NULL
        WHERE apply_status = 'failed'
          OR (apply_status IS NOT NULL AND apply_status != 'applied'
              AND apply_status != 'in_progress')
    """)
    conn.commit()
    return cursor.rowcount


# ---------------------------------------------------------------------------
# Per-job execution
# ---------------------------------------------------------------------------

def run_job(job: dict, port: int, worker_id: int = 0,
            model: str = "sonnet", dry_run: bool = False,
            agent: str = "claude") -> tuple[str, int]:
    """Spawn an agent session (Claude Code or Codex CLI) for one job.

    Returns:
        Tuple of (status_string, duration_ms). Status is one of:
        'applied', 'expired', 'captcha', 'login_issue',
        'failed:reason', or 'skipped'.
    """
    resume_text = ""
    if config.RESUME_PATH.exists():
        resume_text = config.RESUME_PATH.read_text(encoding="utf-8")

    # Build the prompt
    agent_prompt = prompt_mod.build_prompt(
        job=job,
        tailored_resume=resume_text,
        dry_run=dry_run,
    )

    worker_dir = reset_worker_dir(worker_id)

    # Ask the backend to produce argv + env, writing per-worker config files
    # as a side effect.
    backend = get_backend(agent)
    cmd, env = backend.build_command(
        worker_id=worker_id, cdp_port=port, model=model, worker_dir=worker_dir,
    )
    if is_direct_linkedin_job(job):
        env.pop("CAPSOLVER_API_KEY", None)

    # Kill any zombie agent from a previous job on this worker slot.
    # Uses the tracked process handle (_agent_procs) instead of pgrep,
    # which is both safer (no false positives on our own Claude Code
    # session) and more reliable (exact PID, not pattern matching).
    with _agent_lock:
        old_proc = _agent_procs.get(worker_id)
        if old_proc is not None and old_proc.poll() is None:
            logger.info("Worker %d: killing stale agent pid %d", worker_id, old_proc.pid)
            _kill_process_tree(old_proc.pid)
            _agent_procs.pop(worker_id, None)

    update_state(worker_id, status="applying", job_title=job["title"],
                 company=job.get("site", ""), score=job.get("fit_score", 0),
                 start_time=time.time(), actions=0, last_action="starting")
    add_event(f"[W{worker_id}] Starting: {job['title'][:40]} @ {job.get('site', '')}")

    worker_log = config.LOG_DIR / f"worker-{worker_id}.log"
    ts_header = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    log_header = (
        f"\n{'=' * 60}\n"
        f"[{ts_header}] {job['title']} @ {job.get('site', '')}\n"
        f"URL: {effective_application_url(job)}\n"
        f"Score: {job.get('fit_score', 'N/A')}/10\n"
        f"{'=' * 60}\n"
    )

    start_wall = time.time()
    start_active = time.monotonic()
    previous_wall = start_wall
    previous_active = start_active
    stats: dict = {}
    proc = None
    prompt_stdin = None
    timeout_s = float(config.DEFAULTS["apply_timeout"])
    interruption: str | None = None

    try:
        prompt_file = worker_dir / "apply_prompt.txt"
        prompt_file.write_text(agent_prompt, encoding="utf-8")
        prompt_stdin = prompt_file.open("r", encoding="utf-8")

        popen_kwargs = {
            "args": cmd,
            "stdin": prompt_stdin,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "env": env,
            "cwd": str(worker_dir),
            "bufsize": 1,
        }
        if platform.system() == "Windows":
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            popen_kwargs["preexec_fn"] = os.setsid

        proc = subprocess.Popen(**popen_kwargs)
        with _agent_lock:
            _agent_procs[worker_id] = proc

        text_parts: list[str] = []
        stdout_queue: queue.Queue[str | None] = queue.Queue()

        def _read_stdout() -> None:
            try:
                for stdout_line in proc.stdout or ():
                    stdout_queue.put(stdout_line)
            finally:
                stdout_queue.put(None)

        stdout_thread = threading.Thread(
            target=_read_stdout,
            name=f"apply-worker-{worker_id}-stdout",
            daemon=True,
        )
        stdout_thread.start()

        with open(worker_log, "a", encoding="utf-8") as lf:
            lf.write(log_header)
            lf.flush()

            stdout_done = False
            process_exited_at: float | None = None
            while True:
                now_wall = time.time()
                now_active = time.monotonic()
                sleep_gap = _sleep_gap_seconds(
                    previous_wall,
                    previous_active,
                    now_wall,
                    now_active,
                )
                previous_wall = now_wall
                previous_active = now_active

                if (
                    interruption is None
                    and sleep_gap >= SLEEP_GAP_THRESHOLD_SECONDS
                    and proc.poll() is None
                ):
                    interruption = "sleep"
                    logger.warning(
                        "Worker %d resumed after %.0fs system sleep; restarting %s job",
                        worker_id,
                        sleep_gap,
                        agent,
                    )
                    _kill_process_tree(proc.pid)
                elif (
                    interruption is None
                    and now_active - start_active >= timeout_s
                    and proc.poll() is None
                ):
                    interruption = "timeout"
                    logger.warning(
                        "Worker %d timed out after %.0fs active time; killing %s tree",
                        worker_id,
                        timeout_s,
                        agent,
                    )
                    _kill_process_tree(proc.pid)

                if proc.poll() is not None:
                    if process_exited_at is None:
                        process_exited_at = now_active
                    if (
                        stdout_done
                        or now_active - process_exited_at >= PROCESS_EXIT_DRAIN_SECONDS
                    ):
                        break

                try:
                    raw_line = stdout_queue.get(timeout=0.5)
                except queue.Empty:
                    continue

                if raw_line is None:
                    stdout_done = True
                    if proc.poll() is not None:
                        break
                    continue

                line = raw_line.strip()
                if not line:
                    continue
                try:
                    event = backend.parse_stream_line(line)
                except Exception:
                    logger.debug("W%d parse error on line: %.100s", worker_id, line,
                                 exc_info=True)
                    continue
                if event.kind == "text":
                    if event.text:
                        text_parts.append(event.text)
                        lf.write(event.text + "\n")
                        lf.flush()
                elif event.kind == "tool_use":
                    name = event.tool_name
                    inp = event.tool_input or {}
                    if "url" in inp:
                        desc = f"{name} {str(inp['url'])[:60]}"
                    elif "ref" in inp:
                        desc = f"{name} {inp.get('element', inp.get('text', ''))}"[:50]
                    elif "fields" in inp:
                        fields = inp.get("fields")
                        try:
                            nfields = len(fields)
                        except TypeError:
                            nfields = 0
                        desc = f"{name} ({nfields} fields)"
                    elif "paths" in inp:
                        desc = f"{name} upload"
                    else:
                        desc = name

                    lf.write(f"  >> {desc}\n")
                    lf.flush()
                    ws = get_state(worker_id)
                    cur_actions = ws.actions if ws else 0
                    update_state(worker_id,
                                 actions=cur_actions + 1,
                                 last_action=desc[:35])
                elif event.kind == "result":
                    # An apply session emits many step_finish events; accumulate
                    # numeric token/cost fields across all of them rather than
                    # keeping only the last step (which under-counts cost).
                    for _k, _v in event.stats.items():
                        if isinstance(_v, (int, float)):
                            stats[_k] = stats.get(_k, 0) + _v
                    if event.text:
                        text_parts.append(event.text)

        try:
            proc.wait(timeout=5 if interruption else 30)
        except subprocess.TimeoutExpired:
            interruption = interruption or "timeout"
            logger.warning("Worker %d did not exit after stdout closed; killing %s tree",
                           worker_id, agent)
            _kill_process_tree(proc.pid)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        returncode = proc.returncode
        if returncode is not None:
            proc = None

        active_elapsed = max(0.0, time.monotonic() - start_active)
        duration_ms = int(active_elapsed * 1000)

        if interruption == "sleep":
            add_event(f"[W{worker_id}] SLEEP RESUME - restarting job")
            update_state(worker_id, status="restarting", last_action="resumed from sleep")
            return "sleep_interrupted", duration_ms

        if interruption == "timeout":
            elapsed = int(active_elapsed)
            add_event(f"[W{worker_id}] TIMEOUT ({elapsed}s active)")
            update_state(worker_id, status="failed", last_action=f"TIMEOUT ({elapsed}s active)")
            return "failed:timeout", duration_ms

        # Persist per-application model + token/cost stats for long-term model
        # cost comparison (e.g. v4-flash vs mimo). Done here so it captures
        # every outcome path (applied / failed / timeout / skipped).
        if stats or model:
            _persist_apply_stats(job["url"], model, stats)

        if returncode and returncode < 0:
            return "skipped", duration_ms

        output = "\n".join(text_parts)
        elapsed = int(active_elapsed)

        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        job_log = config.LOG_DIR / f"{agent}_{ts}_w{worker_id}_{job.get('site', 'unknown')[:20]}.txt"
        job_log.write_text(output, encoding="utf-8")

        if stats:
            cost = stats.get("cost_usd", 0)
            ws = get_state(worker_id)
            prev_cost = ws.total_cost if ws else 0.0
            update_state(worker_id, total_cost=prev_cost + cost)

        def _clean_reason(s: str) -> str:
            return re.sub(r'[*`"]+$', '', s).strip()

        for result_status in ["APPLIED", "EXPIRED", "CAPTCHA", "LOGIN_ISSUE"]:
            if f"RESULT:{result_status}" in output:
                add_event(f"[W{worker_id}] {result_status} ({elapsed}s): {job['title'][:30]}")
                update_state(worker_id, status=result_status.lower(),
                             last_action=f"{result_status} ({elapsed}s)")
                return result_status.lower(), duration_ms

        if "RESULT:FAILED" in output:
            for out_line in output.split("\n"):
                if "RESULT:FAILED" in out_line:
                    reason = (
                        out_line.split("RESULT:FAILED:")[-1].strip()
                        if ":" in out_line[out_line.index("FAILED") + 6:]
                        else "unknown"
                    )
                    reason = _clean_reason(reason)
                    PROMOTE_TO_STATUS = {"captcha", "expired", "login_issue"}
                    if reason in PROMOTE_TO_STATUS:
                        add_event(f"[W{worker_id}] {reason.upper()} ({elapsed}s): {job['title'][:30]}")
                        update_state(worker_id, status=reason,
                                     last_action=f"{reason.upper()} ({elapsed}s)")
                        return reason, duration_ms
                    add_event(f"[W{worker_id}] FAILED ({elapsed}s): {reason[:30]}")
                    update_state(worker_id, status="failed",
                                 last_action=f"FAILED: {reason[:25]}")
                    return f"failed:{reason}", duration_ms
            return "failed:unknown", duration_ms

        # Detect auth expiry or usage-limit hits. Two patterns:
        # 1. Empty output in <10s (process exits immediately)
        # 2. Non-empty output with limit-hit error text (Claude/Codex
        #    print an error message before exiting)
        _LIMIT_MARKERS = (
            "hit your limit", "usage limit", "rate limit",
            "rate_limit", "try again at", "upgrade to pro",
            "authentication_error", "invalid authentication",
            "invalid mcp configuration", "mcp config file not found",
            "401", "quota", "exceeded",
        )
        output_lower = output.lower()
        is_limit_hit = (
            (elapsed < 10 and not output.strip())
            or (elapsed < 15 and any(m in output_lower for m in _LIMIT_MARKERS))
        )
        if is_limit_hit:
            add_event(f"[W{worker_id}] AUTH/LIMIT hit in {elapsed}s")
            update_state(worker_id, status="failed",
                         last_action=f"auth_error ({elapsed}s)")
            return "failed:auth_error", duration_ms

        add_event(f"[W{worker_id}] NO RESULT ({elapsed}s)")
        update_state(worker_id, status="failed", last_action=f"no result ({elapsed}s)")
        return "failed:no_result_line", duration_ms

    except Exception as e:
        duration_ms = int(max(0.0, time.monotonic() - start_active) * 1000)
        add_event(f"[W{worker_id}] ERROR: {str(e)[:40]}")
        update_state(worker_id, status="failed", last_action=f"ERROR: {str(e)[:25]}")
        return f"failed:{str(e)[:100]}", duration_ms
    finally:
        if prompt_stdin is not None:
            prompt_stdin.close()
        with _agent_lock:
            _agent_procs.pop(worker_id, None)
        if proc is not None and proc.poll() is None:
            _kill_process_tree(proc.pid)
        # No per-job cleanup — MCP config persists for worker lifetime.


# ---------------------------------------------------------------------------
# Permanent failure classification
# ---------------------------------------------------------------------------

PERMANENT_FAILURES: set[str] = {
    # NOTE: "login_issue" is intentionally NOT permanent. When multiple workers
    # try to sign in to the same site (e.g. LinkedIn) concurrently, transient
    # login failures are expected; they should be retried up to
    # max_apply_attempts rather than blocking the job forever.
    "expired", "captcha",
    "not_eligible_location", "not_eligible_salary",
    "already_applied", "account_required",
    "not_a_job_application", "unsafe_permissions",
    "unsafe_verification", "sso_required",
    "no_url", "no_url_provided", "no_valid_url_provided",
    "invalid_apply_url",
    "site_blocked", "cloudflare_blocked", "blocked_by_cloudflare",
    "page_error", "waf_blocked",
}

PERMANENT_PREFIXES: tuple[str, ...] = ("site_blocked", "cloudflare", "blocked_by", "waf")


def _is_permanent_failure(result: str) -> bool:
    """Determine if a failure should never be retried."""
    reason = result.split(":", 1)[-1] if ":" in result else result
    return (
        result in PERMANENT_FAILURES
        or reason in PERMANENT_FAILURES
        or any(reason.startswith(p) for p in PERMANENT_PREFIXES)
    )


def _is_direct_indeed_apply(job: dict) -> bool:
    """Return True when the effective apply URL is the Indeed page itself."""
    apply_url = effective_application_url(job).lower()
    return "indeed.com/viewjob" in apply_url or "indeed.com/job/" in apply_url


# ---------------------------------------------------------------------------
# Worker loop
# ---------------------------------------------------------------------------

def worker_loop(worker_id: int = 0, limit: int = 1,
                target_url: str | None = None,
                min_score: int = config.DEFAULTS["min_score"], headless: bool = False,
                model: str = "sonnet", dry_run: bool = False,
                agent: str = "claude",
                idle_timeout_minutes: int = 0,
                require_review: bool = True) -> tuple[int, int]:
    """Run jobs sequentially until limit is reached or queue is empty.

    Args:
        worker_id: Numeric worker identifier.
        limit: Max jobs to process (0 = continuous).
        target_url: Apply to a specific URL.
        min_score: Minimum fit_score threshold.
        headless: Run Chrome headless.
        model: Agent model name (e.g. ``sonnet`` for Claude, ``gpt-5.1`` for Codex).
        dry_run: Don't click Submit.
        agent: Backend to use (``claude`` or ``codex``).
        idle_timeout_minutes: Stop after the queue stays empty for this many minutes (0 = disabled).
        require_review: When True, process approved jobs plus unreviewed jobs at the auto-approve score.

    Returns:
        Tuple of (applied_count, failed_count).
    """
    applied = 0
    failed = 0
    continuous = limit == 0
    jobs_done = 0
    empty_polls = 0
    consecutive_auth_errors = 0
    port = BASE_CDP_PORT + worker_id
    owner_id = _worker_owner_id(worker_id)
    idle_started_at: float | None = None
    idle_timeout_seconds = (
        idle_timeout_minutes * 60
        if idle_timeout_minutes and idle_timeout_minutes > 0
        else None
    )

    # Pre-create the MCP config file ONCE for this worker's lifetime.
    # Previously build_command() recreated it per-job, but a race condition
    # between _kill_stale_agent() and build_command() caused the file to
    # disappear before Claude read it. Writing it here and never deleting
    # eliminates the race entirely.
    _kill_stale_agent(worker_id, agent)
    _backend = get_backend(agent)
    _worker_dir = reset_worker_dir(worker_id)
    _pre_cmd, _pre_env = _backend.build_command(
        worker_id=worker_id, cdp_port=port, model=model, worker_dir=_worker_dir,
    )
    logger.info("Worker %d: MCP config pre-created for port %d", worker_id, port)

    while not _stop_event.is_set():
        if not continuous and jobs_done >= limit:
            break

        update_state(worker_id, status="idle", job_title="", company="",
                     last_action="waiting for job", actions=0)

        try:
            job = acquire_job(target_url=target_url, min_score=min_score,
                              worker_id=worker_id, require_review=require_review,
                              owner_id=owner_id)
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc).lower():
                raise
            retry_delay = DB_LOCK_RETRY_SECONDS * (worker_id + 1)
            logger.warning(
                "Worker %d: database busy while acquiring job; retrying in %.1fs",
                worker_id,
                retry_delay,
            )
            add_event(f"[W{worker_id}] Database busy - retrying")
            update_state(worker_id, status="idle", last_action="database busy")
            if _stop_event.wait(timeout=retry_delay):
                break
            continue
        if not job:
            if not continuous:
                add_event(f"[W{worker_id}] Queue empty")
                update_state(worker_id, status="done", last_action="queue empty")
                break
            if idle_started_at is None:
                idle_started_at = time.monotonic()
            empty_polls += 1
            update_state(worker_id, status="idle",
                         last_action=f"polling ({empty_polls})")
            if empty_polls == 1:
                add_event(f"[W{worker_id}] Queue empty, polling every {POLL_INTERVAL}s...")
            if idle_timeout_seconds is not None:
                idle_elapsed = time.monotonic() - idle_started_at
                idle_remaining = idle_timeout_seconds - idle_elapsed
                if idle_remaining <= 0:
                    add_event(f"[W{worker_id}] Idle timeout reached; stopping")
                    update_state(worker_id, status="done", last_action="idle timeout reached")
                    break
            else:
                idle_remaining = None
            # Use Event.wait for interruptible sleep
            wait_for = POLL_INTERVAL
            if idle_remaining is not None:
                wait_for = min(wait_for, max(0.0, idle_remaining))
            if _stop_event.wait(timeout=wait_for):
                break  # Stop was requested during wait
            continue

        empty_polls = 0
        idle_started_at = None
        _track_active_job(worker_id, job["url"])

        chrome_proc = None
        activator: TabActivator | None = None
        try:
            if target_url is None and job.get("fit_score") is None:
                update_state(worker_id, status="scoring", job_title=job.get("title", ""),
                             company=job.get("site", ""), last_action="scoring job")
                add_event(f"[W{worker_id}] Scoring: {job['title'][:40]}")
                job, should_apply = score_if_needed(job, min_score=min_score,
                                                    worker_id=worker_id, agent=agent)
                if not should_apply:
                    add_event(f"[W{worker_id}] Skip low score {job['fit_score']}: {job['title'][:34]}")
                    update_state(worker_id, status="idle",
                                 last_action=f"scored {job['fit_score']} < {min_score}")
                    continue

            add_event(f"[W{worker_id}] Launching Chrome...")
            chrome_proc = launch_chrome(worker_id, port=port, headless=headless)

            # Keep the agent's working tab in the foreground so the user can
            # watch the run. Skip in headless mode — nothing to display.
            if not headless:
                activator = TabActivator(port)
                activator.start()

            result, duration_ms = run_job(job, port=port, worker_id=worker_id,
                                            model=model, dry_run=dry_run,
                                            agent=agent)

            if result == "sleep_interrupted":
                release_lock(job["url"], owner_id=owner_id)
                add_event(f"[W{worker_id}] Restarting after system sleep")
                consecutive_auth_errors = 0
                continue
            elif result == "skipped":
                release_lock(job["url"], owner_id=owner_id)
                add_event(f"[W{worker_id}] Skipped: {job['title'][:30]}")
                consecutive_auth_errors = 0
                continue
            elif result == "applied":
                mark_result(
                    job["url"],
                    "applied",
                    duration_ms=duration_ms,
                    owner_id=owner_id,
                )
                applied += 1
                consecutive_auth_errors = 0
                update_state(worker_id, jobs_applied=applied,
                             jobs_done=applied + failed)
            elif "auth_error" in result:
                # Auth failure — release the job (don't mark failed) and
                # stop the worker immediately. No point retrying.
                release_lock(job["url"], owner_id=owner_id)
                consecutive_auth_errors += 1
                add_event(
                    f"[W{worker_id}] AUTH FAILED — stopping worker "
                    f"(job released, not marked failed)"
                )
                update_state(worker_id, status="stopped",
                             last_action="auth failed — stopped")
                logger.warning(
                    "Worker %d: auth error, stopping. Job '%s' released.",
                    worker_id, job.get("title", "?")[:40],
                )
                break
            else:
                reason = result.split(":", 1)[-1] if ":" in result else result
                permanent = _is_permanent_failure(result) or _is_direct_indeed_apply(job)
                mark_result(job["url"], "failed", reason,
                            permanent=permanent,
                            duration_ms=duration_ms,
                            owner_id=owner_id)
                failed += 1
                update_state(worker_id, jobs_failed=failed,
                             jobs_done=applied + failed)
                consecutive_auth_errors = 0

        except KeyboardInterrupt:
            release_lock(job["url"], owner_id=owner_id)
            if _stop_event.is_set():
                break
            add_event(f"[W{worker_id}] Job skipped (Ctrl+C)")
            continue
        except Exception as e:
            logger.exception("Worker %d launcher error", worker_id)
            add_event(f"[W{worker_id}] Launcher error: {str(e)[:40]}")
            release_lock(job["url"], owner_id=owner_id)
            failed += 1
            update_state(worker_id, jobs_failed=failed)
        finally:
            _track_active_job(worker_id, None)
            if activator is not None:
                activator.stop()
            if chrome_proc:
                cleanup_worker(worker_id, chrome_proc)

        jobs_done += 1
        if target_url:
            break

    update_state(worker_id, status="done", last_action="finished")
    return applied, failed


# ---------------------------------------------------------------------------
# Singleton lock — prevent two apply processes from running simultaneously
# ---------------------------------------------------------------------------

_LOCK_FILE = config.APP_DIR / ".apply.lock"
_lock_fd = None  # kept at module level to prevent GC releasing the lock


def _acquire_lock() -> tuple[bool, str]:
    """Acquire a singleton file lock for the apply pipeline.

    Uses ``fcntl.flock`` on Unix — the lock is automatically released when the
    process exits (even via SIGKILL), so there's no stale-lock problem.

    Returns:
        ``(True, "")`` if the lock was acquired, ``(False, existing_pid)`` if
        another instance is already running.
    """
    global _lock_fd
    try:
        _LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
        # Use "a+" so we don't truncate before acquiring the lock —
        # otherwise a second process would erase the PID written by the first.
        fd = open(_LOCK_FILE, "a+")
        if platform.system() == "Windows":
            import msvcrt
            msvcrt.locking(fd.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # Lock acquired — write our PID (truncate first)
        fd.seek(0)
        fd.truncate()
        fd.write(str(os.getpid()))
        fd.flush()
        _lock_fd = fd  # prevent GC
        return True, ""
    except (OSError, IOError):
        try:
            existing_pid = _LOCK_FILE.read_text().strip()
        except Exception:
            existing_pid = "unknown"
        return False, existing_pid


def _kill_active_agents() -> None:
    """Kill the current agent processes without holding the registry lock."""
    with _agent_lock:
        procs = list(_agent_procs.values())
    for proc in procs:
        if proc.poll() is None:
            _kill_process_tree(proc.pid)


# ---------------------------------------------------------------------------
# Main entry point (called from cli.py)
# ---------------------------------------------------------------------------

def main(limit: int = 1, target_url: str | None = None,
         min_score: int = config.DEFAULTS["min_score"], headless: bool = False, model: str = "sonnet",
         dry_run: bool = False, continuous: bool = False,
         poll_interval: int = 60, workers: int = 1,
         worker_base_id: int = 0, agent: str = "claude",
         idle_timeout_minutes: int = 0,
         require_review: bool = True) -> None:
    """Launch the apply pipeline.

    Args:
        limit: Max jobs to apply to (0 or with continuous=True means run forever).
        target_url: Apply to a specific URL.
        min_score: Minimum fit_score threshold.
        headless: Run Chrome in headless mode.
        model: Agent model name.
        dry_run: Don't click Submit.
        continuous: Run forever, polling for new jobs.
        poll_interval: Seconds between DB polls when queue is empty.
        workers: Number of parallel workers (default 1).
        worker_base_id: Starting worker slot for this process.
        agent: Backend to drive the apply step (``claude`` or ``codex``).
        idle_timeout_minutes: Stop after the queue stays empty for this many minutes (0 = disabled).
        require_review: When True, apply to approved jobs plus unreviewed jobs at the auto-approve score.
    """
    global POLL_INTERVAL, _run_id
    POLL_INTERVAL = poll_interval
    _stop_event.clear()

    # Singleton guard — prevent two apply pipelines from colliding on the
    # same CDP ports and Chrome instances.
    acquired, existing_pid = _acquire_lock()
    if not acquired:
        _console = Console(stderr=True)
        _console.print(
            f"\n[red bold]Another applypilot apply process is already running "
            f"(PID {existing_pid}).[/red bold]"
        )
        _console.print(
            "Stop it first with: [bold]kill " + existing_pid + "[/bold]"
        )
        raise SystemExit(1)

    _run_id = (
        f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
        f"-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    )

    config.ensure_dirs()
    recovered = recover_stale_in_progress(_run_id)
    if recovered:
        logger.warning("Recovered %d stale in-progress job(s) at startup", recovered)
    console = Console()

    if continuous:
        effective_limit = 0
        mode_label = "continuous"
    else:
        effective_limit = limit
        mode_label = f"{limit} jobs"

    # Initialize dashboard for all workers
    for i in range(workers):
        init_worker(worker_base_id + i)

    worker_label = f"{workers} worker{'s' if workers > 1 else ''}"
    console.print(f"Launching apply pipeline ({mode_label}, {worker_label}, poll every {POLL_INTERVAL}s)...")
    if idle_timeout_minutes > 0:
        console.print(f"[dim]Idle timeout: {idle_timeout_minutes} minutes[/dim]")
    console.print("[dim]Ctrl+C = skip current job(s) | Ctrl+C x2 = stop[/dim]")

    # Double Ctrl+C handler
    _ctrl_c_count = 0

    def _sigint_handler(sig, frame):
        nonlocal _ctrl_c_count
        _ctrl_c_count += 1
        if _ctrl_c_count == 1:
            console.print("\n[yellow]Skipping current job(s)... (Ctrl+C again to STOP)[/yellow]")
            # Kill all active agent processes to skip current jobs.
            _kill_active_agents()
        else:
            console.print("\n[red bold]STOPPING[/red bold]")
            _stop_event.set()
            _kill_active_agents()
            kill_all_chrome()
            raise KeyboardInterrupt

    signal.signal(signal.SIGINT, _sigint_handler)

    try:
        with Live(render_full(), console=console, refresh_per_second=2) as live:
            # Daemon thread for display refresh only (no business logic)
            _dashboard_running = True

            def _refresh():
                while _dashboard_running:
                    live.update(render_full())
                    time.sleep(0.5)

            refresh_thread = threading.Thread(target=_refresh, daemon=True)
            refresh_thread.start()

            if workers == 1:
                # Single worker — run directly in main thread
                total_applied, total_failed = worker_loop(
                    worker_id=worker_base_id,
                    limit=effective_limit,
                    target_url=target_url,
                    min_score=min_score,
                    headless=headless,
                    model=model,
                    dry_run=dry_run,
                    agent=agent,
                    idle_timeout_minutes=idle_timeout_minutes,
                    require_review=require_review,
                )
            else:
                # Multi-worker — distribute limit across workers
                if effective_limit:
                    base = effective_limit // workers
                    extra = effective_limit % workers
                    limits = [base + (1 if i < extra else 0)
                              for i in range(workers)]
                else:
                    limits = [0] * workers  # continuous mode

                with ThreadPoolExecutor(max_workers=workers,
                                        thread_name_prefix="apply-worker") as executor:
                    futures = {
                        executor.submit(
                            worker_loop,
                            worker_id=worker_base_id + i,
                            limit=limits[i],
                            target_url=target_url,
                            min_score=min_score,
                            headless=headless,
                            model=model,
                            dry_run=dry_run,
                            agent=agent,
                            idle_timeout_minutes=idle_timeout_minutes,
                            require_review=require_review,
                        ): i
                        for i in range(workers)
                    }

                    results: list[tuple[int, int]] = []
                    for future in as_completed(futures):
                        wid = futures[future]
                        try:
                            results.append(future.result())
                        except Exception:
                            logger.exception("Worker %d crashed", wid)
                            release_owner_jobs(_worker_owner_id(worker_base_id + wid))
                            results.append((0, 0))

                total_applied = sum(r[0] for r in results)
                total_failed = sum(r[1] for r in results)

            _dashboard_running = False
            refresh_thread.join(timeout=2)
            live.update(render_full())

        totals = get_totals()
        console.print(
            f"\n[bold]Done: {total_applied} applied, {total_failed} failed "
            f"(${totals['cost']:.3f})[/bold]"
        )
        console.print(f"Logs: {config.LOG_DIR}")

    except KeyboardInterrupt:
        pass
    finally:
        _stop_event.set()
        _kill_active_agents()
        kill_all_chrome()
        released = release_run_jobs(_run_id)
        if released:
            logger.warning("Released %d in-progress job(s) during shutdown", released)
