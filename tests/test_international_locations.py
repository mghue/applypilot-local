import pandas as pd

from applypilot.apply import prompt
from applypilot.discovery import jobspy


def test_run_one_search_uses_location_country_override(monkeypatch):
    seen_country_values = []

    def fake_scrape(kwargs, **_retry_kwargs):
        seen_country_values.append((kwargs["site_name"][0], kwargs["country_indeed"]))
        return pd.DataFrame(
            [
                {
                    "site": kwargs["site_name"][0],
                    "job_url": f"https://example.com/{kwargs['site_name'][0]}",
                    "title": "Quantitative Researcher",
                    "company": "Example",
                    "location": "London, UK",
                    "description": "Build quantitative research models",
                }
            ]
        )

    monkeypatch.setattr(jobspy, "_scrape_with_timeout_and_retry", fake_scrape)
    monkeypatch.setattr(jobspy, "get_connection", lambda: object())
    monkeypatch.setattr(
        jobspy,
        "store_jobspy_results",
        lambda *_args, **_kwargs: (1, 0),
    )

    result = jobspy._run_one_search(
        {
            "query": "quantitative researcher",
            "location": "London, UK",
            "country_indeed": "uk",
        },
        sites=["linkedin", "indeed", "glassdoor"],
        results_per_site=10,
        hours_old=24,
        proxy_config=None,
        defaults={"country_indeed": "usa", "linkedin_fetch_description": True},
        max_retries=0,
        accept_locs=["London"],
        reject_locs=[],
        glassdoor_map={"London, UK": "London"},
    )

    assert result["errors"] == 0
    assert seen_country_values == [
        ("linkedin", "uk"),
        ("indeed", "uk"),
        ("glassdoor", "uk"),
    ]


def test_location_prompt_uses_exact_metros_not_country_rules():
    profile = {
        "personal": {"city": "West Lafayette"},
        "work_authorization": {
            "country_rules": {
                "United Kingdom": {
                    "legally_authorized_to_work": "No",
                    "require_sponsorship_now": "Yes",
                    "require_sponsorship_future": "Yes",
                }
            }
        },
    }
    search_config = {
        "location": {
            "accept_patterns": ["London", "Dublin", "Remote", "Anywhere"],
        }
    }

    text = prompt._build_location_check(profile, search_config)

    assert "Hybrid\" or \"onsite\" in London, Dublin" in text
    assert "Country-specific work authorization rules only tell you how to answer form questions" in text
    assert "onsite\" in United Kingdom -> ELIGIBLE" not in text
    assert "outside London, Dublin" in text


def test_international_locations_are_city_scoped_not_country_wide():
    accept = [
        "London",
        "Dublin",
        "Singapore",
        "Remote",
        "Anywhere",
    ]

    assert jobspy._location_ok("London, UK", accept, [])
    assert jobspy._location_ok("Dublin, Ireland", accept, [])
    assert jobspy._location_ok("Singapore", accept, [])
    assert jobspy._location_ok("Remote - United Kingdom", accept, [])
    assert not jobspy._location_ok("Manchester, UK", accept, [])
    assert not jobspy._location_ok("United Kingdom", accept, [])


def test_us_location_accepts_city_state_when_us_is_allowed():
    accept = ["United States", "US", "USA", "Remote", "Anywhere"]

    assert jobspy._location_ok("New York, NY", accept, [])
    assert jobspy._location_ok("Chicago, IL", accept, [])
    assert jobspy._location_ok("Washington, DC", accept, [])
    assert jobspy._location_ok("New York, United States", accept, [])
    assert not jobspy._location_ok("Sydney, Australia", accept, [])


def test_location_prompt_keeps_allowed_cities_separate_from_work_auth():
    profile = {
        "personal": {"city": "West Lafayette"},
        "work_authorization": {
            "country_rules": {
                "United Kingdom": {
                    "legally_authorized_to_work": "No",
                    "require_sponsorship_now": "Yes",
                    "require_sponsorship_future": "Yes",
                }
            }
        },
    }
    search_config = {
        "location": {
            "accept_patterns": [
                "London",
                "Dublin",
                "Singapore",
                "Remote",
                "Anywhere",
            ],
        }
    }

    text = prompt._build_location_check(profile, search_config)

    assert "London, Dublin, Singapore" in text
    assert "Country-specific work authorization rules only tell you how to answer form questions" in text
    assert "onsite\" in United Kingdom -> ELIGIBLE" not in text


def test_country_work_auth_lines_include_sponsorship_now_future():
    profile = {
        "work_authorization": {
            "country_rules": {
                "Ireland": {
                    "legally_authorized_to_work": "No",
                    "require_sponsorship_now": "Yes",
                    "require_sponsorship_future": "Yes",
                    "require_sponsorship": "Yes",
                }
            }
        }
    }

    lines = prompt._build_country_work_auth_lines(profile)

    assert lines == [
        "Country-Specific Work Authorization Rules:",
        "- Ireland: authorized: No, sponsorship now: Yes, sponsorship future: Yes",
    ]


def test_country_work_auth_lines_include_country_without_sponsorship():
    profile = {
        "work_authorization": {
            "country_rules": {
                "Singapore": {
                    "legally_authorized_to_work": "Yes",
                    "require_sponsorship_now": "No",
                    "require_sponsorship_future": "No",
                    "require_sponsorship": "No",
                }
            }
        }
    }

    lines = prompt._build_country_work_auth_lines(profile)

    assert lines == [
        "Country-Specific Work Authorization Rules:",
        "- Singapore: authorized: Yes, sponsorship now: No, sponsorship future: No",
    ]
