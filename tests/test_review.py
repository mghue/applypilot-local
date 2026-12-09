from datetime import datetime, timedelta

from applypilot import review as review_module
from applypilot.database import init_db
from applypilot.review import (
    approve_jobs,
    bulk_review,
    get_review_stats,
    list_review_jobs,
    migrate_legacy_review_status,
    populate_review_queue,
    reject_jobs,
)
from applypilot.view import generate_review_dashboard_html


def _insert_job(conn, url, *, score=None, review_status=None, apply_status=None, discovered_at=None):
    conn.execute(
        """
        INSERT INTO jobs (
            url, title, site, full_description, application_url,
            fit_score, review_status, apply_status, discovered_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            url,
            url.rsplit("/", 1)[-1],
            "example",
            "Build quantitative research systems",
            url + "/apply",
            score,
            review_status,
            apply_status,
            discovered_at,
        ),
    )
    conn.commit()


def test_review_stats_and_selected_actions_use_review_status(tmp_path):
    conn = init_db(tmp_path / "jobs.db")
    _insert_job(conn, "https://example.com/new", score=7)
    _insert_job(conn, "https://example.com/pending", score=6, review_status="pending_review")
    _insert_job(conn, "https://example.com/approved", score=9, review_status="approved")
    _insert_job(conn, "https://example.com/rejected", score=5, review_status="rejected")
    _insert_job(conn, "https://example.com/unscored")

    assert get_review_stats(conn) == {
        "pending_review": 1,
        "approved": 1,
        "rejected": 1,
        "new": 1,
    }

    assert approve_jobs(["https://example.com/new", "https://example.com/rejected"], conn) == 2
    assert reject_jobs(["https://example.com/pending", "https://example.com/approved"], conn) == 2

    rows = {
        row["url"]: row
        for row in conn.execute("SELECT url, review_status, reviewed_at, apply_status FROM jobs").fetchall()
    }
    assert rows["https://example.com/new"]["review_status"] == "approved"
    assert rows["https://example.com/rejected"]["review_status"] == "approved"
    assert rows["https://example.com/pending"]["review_status"] == "rejected"
    assert rows["https://example.com/approved"]["review_status"] == "rejected"
    assert rows["https://example.com/new"]["reviewed_at"] is not None
    assert rows["https://example.com/new"]["apply_status"] is None


def test_populate_and_bulk_review_apply_score_rules_to_new_pending_jobs(tmp_path):
    conn = init_db(tmp_path / "jobs.db")
    _insert_job(conn, "https://example.com/score9", score=9)
    _insert_job(conn, "https://example.com/score8", score=8)
    _insert_job(conn, "https://example.com/score6", score=6)
    _insert_job(conn, "https://example.com/score4", score=4)
    _insert_job(conn, "https://example.com/existing-rejected", score=10, review_status="rejected")

    counts = populate_review_queue(conn, auto_approve_min_score=8, auto_reject_max_score=4)
    assert counts == {"approved": 2, "rejected": 1, "pending_review": 1}

    assert bulk_review("approve", min_score=6, conn=conn) == 1
    assert bulk_review("reject", max_score=10, conn=conn) == 0

    rows = {
        row["url"]: row["review_status"]
        for row in conn.execute("SELECT url, review_status FROM jobs").fetchall()
    }
    assert rows["https://example.com/score9"] == "approved"
    assert rows["https://example.com/score8"] == "approved"
    assert rows["https://example.com/score6"] == "approved"
    assert rows["https://example.com/score4"] == "rejected"
    assert rows["https://example.com/existing-rejected"] == "rejected"


def test_list_review_jobs_exposes_discovered_at_for_date_buckets(tmp_path):
    conn = init_db(tmp_path / "jobs.db")
    _insert_job(
        conn,
        "https://example.com/today",
        score=7,
        discovered_at="2026-05-20T12:00:00+00:00",
    )

    rows = list_review_jobs(conn)

    assert rows[0]["url"] == "https://example.com/today"
    assert rows[0]["discovered_at"] == "2026-05-20T12:00:00+00:00"


def test_review_jobs_hide_unreviewed_auto_apply_scores(tmp_path):
    conn = init_db(tmp_path / "jobs.db")
    _insert_job(conn, "https://example.com/score7", score=7)
    _insert_job(conn, "https://example.com/score8", score=8)
    _insert_job(conn, "https://example.com/approved8", score=8, review_status="approved")

    rows = list_review_jobs(conn)

    assert [row["url"] for row in rows] == [
        "https://example.com/score7",
        "https://example.com/approved8",
    ]
    assert get_review_stats(conn)["new"] == 1


def test_review_dashboard_groups_jobs_by_scraped_date(monkeypatch):
    now = datetime.now().astimezone()
    yesterday = now - timedelta(days=1)

    def job(url, title, discovered_at, review_status=None):
        return {
            "url": url,
            "title": title,
            "salary": "",
            "location": "New York, NY",
            "site": "linkedin",
            "discovered_at": discovered_at.isoformat(),
            "fit_score": 7,
            "score_reasoning": "Python\nGood quant fit",
            "full_description": "Build quantitative trading systems",
            "application_url": "",
            "review_status": review_status,
            "apply_status": None,
        }

    monkeypatch.setattr(
        review_module,
        "get_review_stats",
        lambda: {"pending_review": 1, "approved": 0, "rejected": 0, "new": 1},
    )
    monkeypatch.setattr(
        review_module,
        "list_review_jobs",
        lambda: [
            job("https://example.com/today", "Today Job", now),
            job("https://example.com/yesterday", "Yesterday Job", yesterday, "pending_review"),
        ],
    )

    html = generate_review_dashboard_html()

    assert "Needs Review" in html
    assert "Today" in html
    assert "Yesterday" in html
    assert 'class="date-bucket"' in html
    assert 'data-status="new"' in html
    assert 'data-status="pending_review"' in html


def test_migrate_legacy_review_values_out_of_apply_status(tmp_path):
    conn = init_db(tmp_path / "jobs.db")
    _insert_job(conn, "https://example.com/legacy-pending", score=6, apply_status="pending_review")
    _insert_job(conn, "https://example.com/legacy-approved", score=8, apply_status="approved")
    _insert_job(conn, "https://example.com/legacy-rejected", score=3, apply_status="rejected")
    _insert_job(conn, "https://example.com/applied", score=9, apply_status="applied")
    _insert_job(conn, "https://example.com/failed", score=9, apply_status="failed")
    _insert_job(conn, "https://example.com/manual", score=9, apply_status="manual")

    result = migrate_legacy_review_status(conn)
    assert result == {"moved": 3, "cleared": 3, "marked_approved": 3}

    rows = {
        row["url"]: row
        for row in conn.execute("SELECT url, review_status, apply_status, reviewed_at FROM jobs").fetchall()
    }
    assert rows["https://example.com/legacy-pending"]["review_status"] == "pending_review"
    assert rows["https://example.com/legacy-pending"]["apply_status"] is None
    assert rows["https://example.com/legacy-approved"]["review_status"] == "approved"
    assert rows["https://example.com/legacy-approved"]["apply_status"] is None
    assert rows["https://example.com/legacy-rejected"]["review_status"] == "rejected"
    assert rows["https://example.com/legacy-rejected"]["apply_status"] is None
    assert rows["https://example.com/applied"]["review_status"] == "approved"
    assert rows["https://example.com/applied"]["apply_status"] == "applied"
    assert rows["https://example.com/failed"]["review_status"] == "approved"
    assert rows["https://example.com/failed"]["apply_status"] == "failed"
    assert rows["https://example.com/manual"]["review_status"] == "approved"
    assert rows["https://example.com/manual"]["apply_status"] == "manual"
