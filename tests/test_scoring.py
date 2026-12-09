from applypilot import database
from applypilot.scoring import scorer
from applypilot.scoring import opencode_code


def _setup_scoring_db(tmp_path, monkeypatch):
    db_path = tmp_path / "scoring.db"
    resume_path = tmp_path / "resume.txt"
    resume_path.write_text("Quant developer with Python and C++ experience", encoding="utf-8")

    monkeypatch.setattr(database, "DB_PATH", db_path)
    monkeypatch.setattr(scorer, "RESUME_PATH", resume_path)
    monkeypatch.setenv("SCORING_DELAY_SECONDS", "0")

    return database.init_db(db_path)


def _insert_scoreable_job(conn, url, title):
    conn.execute(
        """
        INSERT INTO jobs (url, title, site, full_description, discovered_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (
            url,
            title,
            "linkedin",
            "Build quantitative research systems with Python",
            "2026-05-13T00:00:00+00:00",
        ),
    )
    conn.commit()


def test_run_scoring_rechecks_for_new_pending_jobs_after_batch(tmp_path, monkeypatch):
    conn = _setup_scoring_db(tmp_path, monkeypatch)
    _insert_scoreable_job(conn, "https://example.com/one", "First Quant Job")

    seen = []

    def fake_score_job(_resume_text, job):
        seen.append(job["url"])
        if job["url"] == "https://example.com/one":
            _insert_scoreable_job(conn, "https://example.com/two", "Second Quant Job")
        return {"score": 8, "keywords": "python", "reasoning": "Strong fit"}

    monkeypatch.setattr(scorer, "score_job", fake_score_job)

    result = scorer.run_scoring()

    assert result["scored"] == 2
    assert result["passes"] == 2
    assert seen == ["https://example.com/one", "https://example.com/two"]
    remaining = conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE full_description IS NOT NULL AND fit_score IS NULL"
    ).fetchone()[0]
    assert remaining == 0


def test_run_scoring_limit_applies_across_recheck_passes(tmp_path, monkeypatch):
    conn = _setup_scoring_db(tmp_path, monkeypatch)
    _insert_scoreable_job(conn, "https://example.com/one", "First Quant Job")

    def fake_score_job(_resume_text, job):
        if job["url"] == "https://example.com/one":
            _insert_scoreable_job(conn, "https://example.com/two", "Second Quant Job")
        return {"score": 8, "keywords": "python", "reasoning": "Strong fit"}

    monkeypatch.setattr(scorer, "score_job", fake_score_job)

    result = scorer.run_scoring(limit=1)

    assert result["scored"] == 1
    remaining = conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE full_description IS NOT NULL AND fit_score IS NULL"
    ).fetchone()[0]
    assert remaining == 1


def test_opencode_parser_accepts_json_stream_text():
    lines = [
        '{"type":"text","part":{"type":"text","text":"{\\"score\\": 8, \\"keywords\\": [\\"Python\\", \\"C++\\"], \\"reasoning\\": \\"Strong quant systems fit.\\"}"}}',
        '{"type":"step_finish","part":{"type":"step-finish","tokens":{"input":10,"output":5,"reasoning":1,"cache":{"read":2,"write":0}},"cost":0.001}}',
    ]

    text, stats, failure = opencode_code._extract_text(lines)
    result = opencode_code._parse_response(text)

    assert failure is None
    assert result == {
        "score": 8,
        "keywords": "Python, C++",
        "reasoning": "Strong quant systems fit.",
    }
    assert stats["input_tokens"] == 10
    assert stats["reasoning_tokens"] == 1


def test_score_job_dispatches_to_opencode(monkeypatch):
    seen = {}

    def fake_opencode(resume_text, job, model):
        seen["resume_text"] = resume_text
        seen["job"] = job
        seen["model"] = model
        return {"score": 9, "keywords": "python", "reasoning": "Great fit"}

    monkeypatch.setenv("SCORING_BACKEND", "opencode")
    monkeypatch.setenv("SCORING_MODEL", "custom/opencode-model")
    monkeypatch.setattr(scorer, "score_job_with_opencode", fake_opencode)

    result = scorer.score_job(
        "Quant resume",
        {
            "title": "Quant Developer",
            "site": "linkedin",
            "location": "New York",
            "full_description": "Build trading systems",
        },
    )

    assert result["score"] == 9
    assert seen["resume_text"] == "Quant resume"
    assert seen["model"] == "custom/opencode-model"


def test_opencode_scoring_defaults_to_one_second_delay(tmp_path, monkeypatch):
    conn = _setup_scoring_db(tmp_path, monkeypatch)
    _insert_scoreable_job(conn, "https://example.com/one", "First Quant Job")
    _insert_scoreable_job(conn, "https://example.com/two", "Second Quant Job")

    delays = []
    monkeypatch.setenv("SCORING_BACKEND", "opencode")
    monkeypatch.delenv("SCORING_DELAY_SECONDS", raising=False)
    monkeypatch.setattr(scorer.time, "sleep", delays.append)
    monkeypatch.setattr(
        scorer,
        "score_job",
        lambda _resume_text, _job: {"score": 8, "keywords": "python", "reasoning": "Strong fit"},
    )

    result = scorer.run_scoring(limit=2)

    assert result["scored"] == 2
    assert delays == [1.0]
