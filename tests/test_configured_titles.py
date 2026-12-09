from applypilot.discovery.filters import title_ok


def test_configured_software_titles(monkeypatch):
    monkeypatch.setattr(
        "applypilot.config.load_search_config",
        lambda: {"title_keywords": ["software engineer", "backend", "AI engineer"]},
    )
    assert title_ok("Senior Software Engineer")
    assert title_ok("Backend Engineer")
    assert title_ok("AI Engineer")
    assert not title_ok("Software Engineer Intern")
    assert not title_ok("Quantitative Researcher")


def test_default_titles_still_work(monkeypatch):
    monkeypatch.setattr("applypilot.config.load_search_config", lambda: {})
    assert title_ok("Quantitative Researcher")
    assert not title_ok("Software Engineer")
