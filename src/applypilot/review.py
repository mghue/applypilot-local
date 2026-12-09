"""Review gate domain logic.

Human review state is stored in ``review_status``. Application execution state
is stored separately in ``apply_status``.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

from applypilot.config import DEFAULTS
from applypilot.database import get_connection

REVIEW_PENDING = "pending_review"
REVIEW_APPROVED = "approved"
REVIEW_REJECTED = "rejected"
REVIEW_STATUSES = (REVIEW_PENDING, REVIEW_APPROVED, REVIEW_REJECTED)

LEGACY_REVIEW_STATUSES = REVIEW_STATUSES
EXECUTION_STATUSES = ("in_progress", "applied", "failed", "manual")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _conn(conn: sqlite3.Connection | None = None) -> sqlite3.Connection:
    return conn if conn is not None else get_connection()


def migrate_legacy_review_status(conn: sqlite3.Connection | None = None) -> dict[str, int]:
    """Move legacy review values out of ``apply_status``.

    Older builds stored ``pending_review``, ``approved``, and ``rejected`` in
    ``apply_status``. Newer builds use ``review_status`` for human decisions,
    while ``apply_status`` is reserved for execution outcomes.
    """
    conn = _conn(conn)
    now = _utc_now()

    moved = conn.execute(
        """
        UPDATE jobs
        SET review_status = apply_status,
            reviewed_at = CASE
                WHEN apply_status IN ('approved', 'rejected')
                    THEN COALESCE(reviewed_at, approved_at, ?)
                ELSE reviewed_at
            END
        WHERE apply_status IN ('pending_review', 'approved', 'rejected')
          AND review_status IS NULL
        """,
        (now,),
    ).rowcount

    cleared = conn.execute(
        """
        UPDATE jobs
        SET apply_status = NULL
        WHERE apply_status IN ('pending_review', 'approved', 'rejected')
        """
    ).rowcount

    marked_approved = conn.execute(
        """
        UPDATE jobs
        SET review_status = 'approved',
            reviewed_at = COALESCE(reviewed_at, approved_at, applied_at, last_attempted_at, ?)
        WHERE apply_status IN ('in_progress', 'applied', 'failed', 'manual')
          AND review_status IS NULL
        """,
        (now,),
    ).rowcount

    conn.commit()
    return {"moved": moved, "cleared": cleared, "marked_approved": marked_approved}


def get_review_stats(conn: sqlite3.Connection | None = None) -> dict[str, int]:
    """Return review queue counts using the public API key names."""
    conn = _conn(conn)
    stats = {}
    for status in REVIEW_STATUSES:
        stats[status] = conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE review_status = ?", (status,)
        ).fetchone()[0]
    stats["new"] = conn.execute(
        """
        SELECT COUNT(*) FROM jobs
        WHERE fit_score IS NOT NULL
          AND review_status IS NULL
          AND fit_score < ?
        """,
        (DEFAULTS["auto_approve_min_score"],),
    ).fetchone()[0]
    return stats


def list_review_jobs(conn: sqlite3.Connection | None = None) -> list[dict]:
    """List scored jobs visible in the review dashboard."""
    conn = _conn(conn)
    rows = conn.execute(
        """
        SELECT url, title, salary, location, site, discovered_at, fit_score, score_reasoning,
               full_description, application_url, review_status, apply_status
        FROM jobs
        WHERE fit_score IS NOT NULL
          AND (
                review_status IN ('pending_review', 'approved', 'rejected')
                OR (review_status IS NULL AND fit_score < ?)
          )
        ORDER BY
            CASE
                WHEN review_status IS NULL THEN 0
                WHEN review_status = 'pending_review' THEN 1
                WHEN review_status = 'approved' THEN 2
                WHEN review_status = 'rejected' THEN 3
                ELSE 4
            END,
            COALESCE(discovered_at, '') DESC,
            fit_score DESC,
            title
        """,
        (DEFAULTS["auto_approve_min_score"],),
    ).fetchall()
    return [dict(row) for row in rows]


def approve_jobs(urls: list[str], conn: sqlite3.Connection | None = None) -> int:
    """Approve selected jobs for application."""
    conn = _conn(conn)
    now = _utc_now()
    updated = 0
    for url in urls:
        cur = conn.execute(
            """
            UPDATE jobs
            SET review_status = 'approved', reviewed_at = ?
            WHERE url = ?
              AND (review_status IN ('pending_review', 'rejected') OR review_status IS NULL)
            """,
            (now, url),
        )
        updated += cur.rowcount
    conn.commit()
    return updated


def reject_jobs(urls: list[str], conn: sqlite3.Connection | None = None) -> int:
    """Reject selected jobs from application."""
    conn = _conn(conn)
    now = _utc_now()
    updated = 0
    for url in urls:
        cur = conn.execute(
            """
            UPDATE jobs
            SET review_status = 'rejected', reviewed_at = ?
            WHERE url = ?
              AND (review_status IN ('pending_review', 'approved') OR review_status IS NULL)
            """,
            (now, url),
        )
        updated += cur.rowcount
    conn.commit()
    return updated


def bulk_review(
    action: str,
    *,
    min_score: int | None = None,
    max_score: int | None = None,
    conn: sqlite3.Connection | None = None,
) -> int:
    """Bulk approve or reject new/pending jobs, optionally by score."""
    if action not in ("approve", "reject"):
        raise ValueError("action must be approve or reject")

    conn = _conn(conn)
    now = _utc_now()
    predicates = [
        "fit_score IS NOT NULL",
        "(review_status = 'pending_review' OR review_status IS NULL)",
    ]
    params: list = []

    if min_score is not None:
        predicates.append("fit_score >= ?")
        params.append(min_score)
    if max_score is not None:
        predicates.append("fit_score <= ?")
        params.append(max_score)

    if action == "approve":
        sql = (
            "UPDATE jobs SET review_status = 'approved', reviewed_at = ? "
            f"WHERE {' AND '.join(predicates)}"
        )
        params = [now] + params
    else:
        sql = (
            "UPDATE jobs SET review_status = 'rejected', reviewed_at = ? "
            f"WHERE {' AND '.join(predicates)}"
        )
        params = [now] + params

    cur = conn.execute(sql, params)
    conn.commit()
    return cur.rowcount


def populate_review_queue(
    conn: sqlite3.Connection | None = None,
    *,
    auto_approve_min_score: int = DEFAULTS["auto_approve_min_score"],
    auto_reject_max_score: int = DEFAULTS["auto_reject_max_score"],
) -> dict[str, int]:
    """Apply score-based review rules to scored jobs with no review state."""
    conn = _conn(conn)
    now = _utc_now()

    approved = conn.execute(
        """
        UPDATE jobs
        SET review_status = 'approved', reviewed_at = ?
        WHERE fit_score >= ?
          AND fit_score IS NOT NULL
          AND review_status IS NULL
        """,
        (now, auto_approve_min_score),
    ).rowcount

    rejected = conn.execute(
        """
        UPDATE jobs
        SET review_status = 'rejected', reviewed_at = ?
        WHERE fit_score <= ?
          AND fit_score IS NOT NULL
          AND review_status IS NULL
        """,
        (now, auto_reject_max_score),
    ).rowcount

    pending = conn.execute(
        """
        UPDATE jobs
        SET review_status = 'pending_review'
        WHERE fit_score > ?
          AND fit_score < ?
          AND fit_score IS NOT NULL
          AND review_status IS NULL
        """,
        (auto_reject_max_score, auto_approve_min_score),
    ).rowcount

    conn.commit()
    return {"approved": approved, "rejected": rejected, "pending_review": pending}
