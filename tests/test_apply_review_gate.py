from datetime import datetime, timedelta, timezone

from applypilot import database
from applypilot.apply import launcher
from applypilot.apply.urls import effective_application_url, is_direct_linkedin_job


def _setup_apply_db(tmp_path, monkeypatch):
    db_path = tmp_path / "apply.db"
    resume_pdf = tmp_path / "resume.pdf"
    resume_pdf.write_bytes(b"%PDF-1.4\n")

    monkeypatch.setattr(database, "DB_PATH", db_path)
    monkeypatch.setattr(launcher.config, "RESUME_PDF_PATH", resume_pdf)
    monkeypatch.setattr(launcher, "_load_blocked", lambda: (set(), []))

    conn = database.init_db(db_path)
    return conn


def _insert_apply_job(
    conn,
    url,
    *,
    score=8,
    review_status=None,
    apply_status=None,
    apply_attempts=0,
    application_url=None,
):
    conn.execute(
        """
        INSERT INTO jobs (
            url, title, site, full_description, application_url,
            fit_score, review_status, apply_status, apply_attempts
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            url,
            url.rsplit("/", 1)[-1],
            "example",
            "Build quantitative research systems",
            application_url or url + "/apply",
            score,
            review_status,
            apply_status,
            apply_attempts,
        ),
    )
    conn.commit()


def test_acquire_job_allows_approved_review_by_default(tmp_path, monkeypatch):
    conn = _setup_apply_db(tmp_path, monkeypatch)
    _insert_apply_job(conn, "https://example.com/new", score=7)
    _insert_apply_job(conn, "https://example.com/rejected", score=9, review_status="rejected")
    _insert_apply_job(conn, "https://example.com/approved", score=6, review_status="approved")

    job = launcher.acquire_job(worker_id=2)

    assert job is not None
    assert job["url"] == "https://example.com/approved"
    row = conn.execute("SELECT apply_status, review_status FROM jobs WHERE url = ?", (job["url"],)).fetchone()
    assert row["apply_status"] == "in_progress"
    assert row["review_status"] == "approved"


def test_acquire_job_allows_unreviewed_auto_approve_score_by_default(tmp_path, monkeypatch):
    conn = _setup_apply_db(tmp_path, monkeypatch)
    _insert_apply_job(conn, "https://example.com/rejected", score=10, review_status="rejected")
    _insert_apply_job(conn, "https://example.com/pending", score=9, review_status="pending_review")
    _insert_apply_job(conn, "https://example.com/new", score=8)

    job = launcher.acquire_job(worker_id=2)

    assert job is not None
    assert job["url"] == "https://example.com/new"


def test_acquire_job_returns_none_when_only_unreviewed_below_threshold_or_rejected(tmp_path, monkeypatch):
    conn = _setup_apply_db(tmp_path, monkeypatch)
    _insert_apply_job(conn, "https://example.com/new", score=7)
    _insert_apply_job(conn, "https://example.com/rejected", score=10, review_status="rejected")
    _insert_apply_job(conn, "https://example.com/pending", score=10, review_status="pending_review")

    assert launcher.acquire_job(worker_id=2) is None


def test_acquire_job_skip_review_allows_unreviewed_but_not_rejected(tmp_path, monkeypatch):
    conn = _setup_apply_db(tmp_path, monkeypatch)
    _insert_apply_job(conn, "https://example.com/rejected", score=10, review_status="rejected")
    _insert_apply_job(conn, "https://example.com/new", score=9)

    job = launcher.acquire_job(min_score=0, worker_id=2, require_review=False)

    assert job is not None
    assert job["url"] == "https://example.com/new"


def test_acquire_job_allows_approved_below_min_score(tmp_path, monkeypatch):
    conn = _setup_apply_db(tmp_path, monkeypatch)
    _insert_apply_job(conn, "https://example.com/unreviewed", score=7)
    _insert_apply_job(conn, "https://example.com/approved", score=6, review_status="approved")

    job = launcher.acquire_job(min_score=8, worker_id=2, require_review=False)

    assert job is not None
    assert job["url"] == "https://example.com/approved"


def test_acquire_job_retries_failed_approved_jobs(tmp_path, monkeypatch):
    conn = _setup_apply_db(tmp_path, monkeypatch)
    _insert_apply_job(
        conn,
        "https://example.com/failed-approved",
        score=9,
        review_status="approved",
        apply_status="failed",
        apply_attempts=1,
    )

    job = launcher.acquire_job(worker_id=2)

    assert job is not None
    assert job["url"] == "https://example.com/failed-approved"
    row = conn.execute("SELECT apply_status, review_status FROM jobs WHERE url = ?", (job["url"],)).fetchone()
    assert row["apply_status"] == "in_progress"
    assert row["review_status"] == "approved"


def test_page_error_is_permanent_failure():
    assert launcher._is_permanent_failure("failed:page_error")


def test_waf_blocked_is_permanent_failure():
    assert launcher._is_permanent_failure("failed:waf_blocked")


def test_direct_indeed_apply_detects_effective_apply_url():
    assert launcher._is_direct_indeed_apply(
        {
            "url": "https://www.indeed.com/viewjob?jk=abc",
            "application_url": "https://company.example/jobs/123",
        }
    ) is False
    assert launcher._is_direct_indeed_apply(
        {
            "url": "https://www.indeed.com/viewjob?jk=abc",
            "application_url": "",
        }
    ) is True


def test_effective_application_url_prefers_valid_external_destination():
    external_job = {
        "url": "https://www.linkedin.com/jobs/view/123",
        "application_url": "https://jobs.example.com/apply/123",
    }
    invalid_external_job = {
        "url": "https://www.linkedin.com/jobs/view/456",
        "application_url": "not-a-url",
    }

    assert effective_application_url(external_job) == "https://jobs.example.com/apply/123"
    assert is_direct_linkedin_job(external_job) is False
    assert effective_application_url(invalid_external_job) == invalid_external_job["url"]
    assert is_direct_linkedin_job(invalid_external_job) is True


def test_external_destination_precedes_direct_linkedin_at_same_score(tmp_path, monkeypatch):
    conn = _setup_apply_db(tmp_path, monkeypatch)
    direct_url = "https://www.linkedin.com/jobs/view/100"
    external_source_url = "https://www.linkedin.com/jobs/view/999"
    _insert_apply_job(
        conn,
        direct_url,
        score=9,
        application_url=direct_url,
    )
    _insert_apply_job(
        conn,
        external_source_url,
        score=9,
        application_url="https://jobs.example.com/apply/999",
    )

    job = launcher.acquire_job(worker_id=0)

    assert job is not None
    assert job["url"] == external_source_url
    assert effective_application_url(job) == "https://jobs.example.com/apply/999"


def test_only_one_direct_linkedin_job_is_acquired_at_a_time(tmp_path, monkeypatch):
    conn = _setup_apply_db(tmp_path, monkeypatch)
    first_linkedin = "https://www.linkedin.com/jobs/view/100"
    second_linkedin = "https://www.linkedin.com/jobs/view/200"
    external_one = "https://www.linkedin.com/jobs/view/300"
    external_two = "https://www.linkedin.com/jobs/view/400"

    for url, application_url in (
        (first_linkedin, first_linkedin),
        (second_linkedin, second_linkedin),
        (external_one, "https://jobs.example.com/apply/300"),
        (external_two, "https://careers.example.net/apply/400"),
    ):
        _insert_apply_job(
            conn,
            url,
            score=9,
            application_url=application_url,
        )

    first = launcher.acquire_job(
        target_url=first_linkedin,
        worker_id=0,
        owner_id="run:worker-0",
    )
    assert first is not None

    external_job_one = launcher.acquire_job(worker_id=1, owner_id="run:worker-1")
    external_job_two = launcher.acquire_job(worker_id=2, owner_id="run:worker-2")
    assert {
        effective_application_url(external_job_one),
        effective_application_url(external_job_two),
    } == {
        "https://jobs.example.com/apply/300",
        "https://careers.example.net/apply/400",
    }

    assert launcher.acquire_job(
        target_url=second_linkedin,
        worker_id=3,
        owner_id="run:worker-3",
    ) is None

    launcher.mark_result(
        first_linkedin,
        "applied",
        owner_id="run:worker-0",
    )
    second = launcher.acquire_job(
        target_url=second_linkedin,
        worker_id=3,
        owner_id="run:worker-3",
    )
    assert second is not None
    assert second["url"] == second_linkedin


def test_captcha_result_is_stored_as_permanent_failure(tmp_path, monkeypatch):
    conn = _setup_apply_db(tmp_path, monkeypatch)
    url = "https://www.linkedin.com/jobs/view/500"
    _insert_apply_job(conn, url, score=9, application_url=url)
    job = launcher.acquire_job(
        worker_id=0,
        owner_id="run:worker-0",
    )
    assert job is not None

    launcher.mark_result(
        url,
        "failed",
        "captcha",
        permanent=launcher._is_permanent_failure("captcha"),
        owner_id="run:worker-0",
    )

    row = conn.execute(
        "SELECT apply_status, apply_error, apply_attempts FROM jobs WHERE url = ?",
        (url,),
    ).fetchone()
    assert row["apply_status"] == "failed"
    assert row["apply_error"] == "captcha"
    assert row["apply_attempts"] == 99


def test_blocked_url_patterns_check_actual_apply_url(tmp_path, monkeypatch):
    conn = _setup_apply_db(tmp_path, monkeypatch)
    monkeypatch.setattr(launcher, "_load_blocked", lambda: (set(), ["%blocked-board.example/job%"]))
    _insert_apply_job(
        conn,
        "https://blocked-board.example/job/direct",
        score=10,
        application_url="https://blocked-board.example/job/direct",
    )
    _insert_apply_job(
        conn,
        "https://blocked-board.example/job/external",
        score=10,
        application_url="https://company.example/jobs/123",
    )

    job = launcher.acquire_job(worker_id=2)

    assert job is not None
    assert job["url"] == "https://blocked-board.example/job/external"


def test_release_lock_requires_matching_owner(tmp_path, monkeypatch):
    conn = _setup_apply_db(tmp_path, monkeypatch)
    _insert_apply_job(conn, "https://example.com/owned", score=10)
    job = launcher.acquire_job(worker_id=0, owner_id="run-a:worker-0")
    assert job is not None

    launcher.release_lock(job["url"], owner_id="run-b:worker-0")
    row = conn.execute(
        "SELECT apply_status, agent_id FROM jobs WHERE url = ?", (job["url"],)
    ).fetchone()
    assert row["apply_status"] == "in_progress"
    assert row["agent_id"] == "run-a:worker-0"

    launcher.release_lock(job["url"], owner_id="run-a:worker-0")
    row = conn.execute(
        "SELECT apply_status, agent_id FROM jobs WHERE url = ?", (job["url"],)
    ).fetchone()
    assert row["apply_status"] is None
    assert row["agent_id"] is None


def test_mark_result_requires_matching_owner(tmp_path, monkeypatch):
    conn = _setup_apply_db(tmp_path, monkeypatch)
    _insert_apply_job(conn, "https://example.com/result-owned", score=10)
    job = launcher.acquire_job(worker_id=0, owner_id="run-a:worker-0")
    assert job is not None

    launcher.mark_result(job["url"], "applied", owner_id="run-b:worker-0")
    row = conn.execute(
        "SELECT apply_status, agent_id FROM jobs WHERE url = ?", (job["url"],)
    ).fetchone()
    assert row["apply_status"] == "in_progress"
    assert row["agent_id"] == "run-a:worker-0"

    launcher.mark_result(job["url"], "applied", owner_id="run-a:worker-0")
    row = conn.execute(
        "SELECT apply_status, agent_id FROM jobs WHERE url = ?", (job["url"],)
    ).fetchone()
    assert row["apply_status"] == "applied"
    assert row["agent_id"] is None


def test_recover_stale_in_progress_protects_fresh_and_current_rows(tmp_path, monkeypatch):
    conn = _setup_apply_db(tmp_path, monkeypatch)
    now = datetime.now(timezone.utc)
    stale = (now - timedelta(minutes=10)).isoformat()
    fresh = now.isoformat()

    for suffix, owner, attempted_at in (
        ("stale", "old-run:worker-0", stale),
        ("fresh", "old-run:worker-1", fresh),
        ("current", "current-run:worker-2", stale),
    ):
        url = f"https://example.com/{suffix}"
        _insert_apply_job(conn, url, score=10, apply_status="in_progress")
        conn.execute(
            "UPDATE jobs SET agent_id = ?, last_attempted_at = ? WHERE url = ?",
            (owner, attempted_at, url),
        )
    conn.commit()

    recovered = launcher.recover_stale_in_progress(
        "current-run", stale_after_seconds=60
    )

    assert recovered == 1
    rows = {
        row["url"]: row
        for row in conn.execute(
            "SELECT url, apply_status, agent_id FROM jobs ORDER BY url"
        ).fetchall()
    }
    assert rows["https://example.com/stale"]["apply_status"] is None
    assert rows["https://example.com/fresh"]["apply_status"] == "in_progress"
    assert rows["https://example.com/current"]["apply_status"] == "in_progress"


def test_sleep_gap_uses_wall_minus_active_time():
    assert launcher._sleep_gap_seconds(100.0, 50.0, 225.0, 55.0) == 120.0
    assert launcher._sleep_gap_seconds(100.0, 50.0, 105.0, 55.0) == 0.0
