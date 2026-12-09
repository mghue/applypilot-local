import pytest

from applypilot.scoring import scorer


@pytest.mark.parametrize("backend", ["llm", "codex", "claude_code", "opencode"])
def test_search_preferences_reach_every_scoring_backend(monkeypatch, backend):
    monkeypatch.setenv("SCORING_BACKEND", backend)
    monkeypatch.setattr(
        "applypilot.config.load_search_config",
        lambda: {"scoring_preferences": "Consider graduate and experienced roles; check graduation window."},
    )
    seen = []

    def fake_agent(resume, job, **kwargs):
        seen.append(resume)
        return {"score": 8, "keywords": "Python", "reasoning": "fit"}

    class FakeClient:
        def chat(self, messages, **kwargs):
            seen.append(messages[1]["content"])
            return "SCORE: 8\nKEYWORDS: Python\nREASONING: fit"

    monkeypatch.setattr(scorer, "get_client", lambda: FakeClient())
    monkeypatch.setattr(scorer, "score_job_with_codex", fake_agent)
    monkeypatch.setattr(scorer, "score_job_with_claude_code", fake_agent)
    monkeypatch.setattr(scorer, "score_job_with_opencode", fake_agent)
    result = scorer.score_job("Original resume", {"title": "Graduate Software Engineer", "site": "Example"})
    assert result["score"] == 8
    assert "Original resume" in seen[0]
    assert "not resume facts" in seen[0]
    assert "check graduation window" in seen[0]
