from applypilot.apply import prompt
from applypilot.apply.prompt import _build_captcha_section


def _configure_prompt(monkeypatch, tmp_path):
    resume_pdf = tmp_path / "resume.pdf"
    resume_pdf.write_bytes(b"%PDF-test")
    profile = {
        "personal": {
            "full_name": "Test Candidate",
            "email": "candidate@example.com",
            "phone": "5551234567",
            "city": "New York",
            "password": "test-password",
        },
        "work_authorization": {},
        "compensation": {"salary_expectation": "100000"},
    }
    monkeypatch.setattr(prompt.config, "RESUME_PDF_PATH", resume_pdf)
    monkeypatch.setattr(prompt.config, "APPLY_WORKER_DIR", tmp_path / "apply-workers")
    monkeypatch.setattr(prompt.config, "load_profile", lambda: profile)
    monkeypatch.setattr(prompt.config, "load_search_config", lambda: {})


def test_linkedin_captcha_section_fails_without_solver_instructions():
    section = _build_captcha_section(direct_linkedin=True)

    assert "RESULT:CAPTCHA" in section
    assert "do not interact with the challenge" in section.lower()
    assert "CapSolver" not in section
    assert "createTask" not in section
    assert "getTaskResult" not in section
    assert "THE_TOKEN" not in section
    assert "audio challenge" not in section.lower()


def test_external_captcha_section_keeps_existing_solver_behavior(monkeypatch):
    monkeypatch.setenv("CAPSOLVER_API_KEY", "test-key")

    section = _build_captcha_section(direct_linkedin=False)

    assert "CapSolver" in section
    assert "createTask" in section
    assert "test-key" in section


def test_direct_linkedin_prompt_excludes_solver_and_retry_instructions(
    monkeypatch,
    tmp_path,
):
    _configure_prompt(monkeypatch, tmp_path)
    linkedin_url = "https://www.linkedin.com/jobs/view/123"

    result = prompt.build_prompt(
        {
            "url": linkedin_url,
            "application_url": linkedin_url,
            "title": "Quantitative Developer",
            "site": "linkedin",
            "fit_score": 9,
        },
        tailored_resume="Test resume",
    )

    assert f"URL: {linkedin_url}" in result
    assert "RESULT:CAPTCHA" in result
    assert "CapSolver" not in result
    assert "createTask" not in result
    assert "audio challenge" not in result.lower()
    assert "solve it before continuing" not in result
    assert "solve it then retry login" not in result


def test_linkedin_source_with_external_url_keeps_external_captcha_behavior(
    monkeypatch,
    tmp_path,
):
    _configure_prompt(monkeypatch, tmp_path)
    monkeypatch.setenv("CAPSOLVER_API_KEY", "test-key")
    external_url = "https://jobs.example.com/apply/123"

    result = prompt.build_prompt(
        {
            "url": "https://www.linkedin.com/jobs/view/123",
            "application_url": external_url,
            "title": "Quantitative Developer",
            "site": "linkedin",
            "fit_score": 9,
        },
        tailored_resume="Test resume",
    )

    assert f"URL: {external_url}" in result
    assert "CapSolver" in result
    assert "createTask" in result
