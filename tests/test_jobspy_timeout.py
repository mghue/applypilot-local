import time
import pandas as pd
import pytest

from applypilot.discovery import jobspy


def test_scrape_timeout_terminates_child():
    start = time.time()
    with pytest.raises(jobspy.JobSpyScrapeTimeout):
        jobspy._scrape_with_timeout_and_retry(
            {
                "site_name": ["linkedin"],
                "search_term": "quant",
                "__applypilot_test_sleep_seconds": 10,
            },
            max_retries=0,
            timeout_seconds=0.1,
            backoff=0,
            label="linkedin quant United States",
        )

    assert time.time() - start < 2


def test_run_one_search_preserves_partial_board_success(monkeypatch, tmp_path):
    calls = []

    def fake_scrape(kwargs, **_retry_kwargs):
        calls.append(kwargs)
        site = kwargs["site_name"][0]
        if site == "linkedin":
            raise jobspy.JobSpyScrapeTimeout("stuck")
        return pd.DataFrame(
            [
                {
                    "site": site,
                    "job_url": "https://example.com/job",
                    "title": "Quantitative Researcher",
                    "company": "Example",
                    "location": "United States",
                    "description": "Build quantitative research models",
                }
            ]
        )

    stored = {}

    def fake_store_jobspy_results(conn, df, query, **_kwargs):
        stored["rows"] = len(df)
        stored["sites"] = set(df["site"])
        stored["query"] = query
        return 1, 0

    monkeypatch.setattr(jobspy, "_scrape_with_timeout_and_retry", fake_scrape)
    monkeypatch.setattr(jobspy, "get_connection", lambda: object())
    monkeypatch.setattr(jobspy, "store_jobspy_results", fake_store_jobspy_results)

    result = jobspy._run_one_search(
        {"query": "quantitative researcher", "location": "United States"},
        sites=["linkedin", "indeed"],
        results_per_site=10,
        hours_old=24,
        proxy_config=None,
        defaults={"linkedin_fetch_description": True},
        max_retries=2,
        accept_locs=["United States"],
        reject_locs=[],
        glassdoor_map={},
    )

    assert result["errors"] == 0
    assert result["new"] == 1
    assert stored == {"rows": 1, "sites": {"indeed"}, "query": "quantitative researcher"}
    assert [call["site_name"] for call in calls] == [["linkedin"], ["indeed"]]
    assert calls[0]["linkedin_fetch_description"] is True


def test_retry_keeps_original_kwargs(monkeypatch):
    attempts = []

    def fake_once(kwargs, timeout_seconds):
        attempts.append(dict(kwargs))
        if len(attempts) < 3:
            raise jobspy.JobSpyScrapeTimeout("stuck")
        return pd.DataFrame([{"site": "linkedin"}])

    monkeypatch.setattr(jobspy, "_scrape_once_with_timeout", fake_once)

    kwargs = {
        "site_name": ["linkedin"],
        "search_term": "quant",
        "linkedin_fetch_description": True,
    }
    result = jobspy._scrape_with_timeout_and_retry(
        kwargs,
        max_retries=2,
        backoff=0,
        timeout_seconds=1,
        label="linkedin quant United States",
    )

    assert len(result) == 1
    assert len(attempts) == 3
    assert all(attempt["linkedin_fetch_description"] is True for attempt in attempts)
