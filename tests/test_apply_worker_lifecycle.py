import os
import platform
import sqlite3
import subprocess
import sys
import time

import pytest

from applypilot.apply import dashboard, launcher
from applypilot.apply.backends.base import AgentEvent
from applypilot.apply.chrome import _kill_process_tree


class _CommandBackend:
    def __init__(self, command):
        self.command = command

    def build_command(self, **_kwargs):
        return self.command, os.environ.copy()

    def parse_stream_line(self, line):
        return AgentEvent(kind="text", text=line)


def _prepare_run_job(monkeypatch, tmp_path, command):
    worker_dir = tmp_path / "worker"
    worker_dir.mkdir()
    resume_path = tmp_path / "missing-resume.txt"
    monkeypatch.setattr(launcher.config, "LOG_DIR", tmp_path)
    monkeypatch.setattr(launcher.config, "RESUME_PATH", resume_path)
    monkeypatch.setattr(launcher, "reset_worker_dir", lambda _worker_id: worker_dir)
    monkeypatch.setattr(launcher, "get_backend", lambda _agent: _CommandBackend(command))
    monkeypatch.setattr(launcher.prompt_mod, "build_prompt", lambda **_kwargs: "test prompt")
    monkeypatch.setattr(launcher, "_persist_apply_stats", lambda *_args, **_kwargs: None)
    dashboard.init_worker(0)
    return {
        "url": "https://example.com/job",
        "application_url": "https://example.com/job/apply",
        "title": "Test Job",
        "site": "example",
        "fit_score": 10,
    }


def test_silent_agent_times_out_and_returns(monkeypatch, tmp_path):
    command = [sys.executable, "-c", "import time; time.sleep(10)"]
    job = _prepare_run_job(monkeypatch, tmp_path, command)
    monkeypatch.setitem(launcher.config.DEFAULTS, "apply_timeout", 0.2)

    started = time.monotonic()
    result, _duration_ms = launcher.run_job(job, port=9222, agent="test")

    assert result == "failed:timeout"
    assert time.monotonic() - started < 3


def test_sleep_gap_restarts_agent_without_timeout(monkeypatch, tmp_path):
    command = [sys.executable, "-c", "import time; time.sleep(10)"]
    job = _prepare_run_job(monkeypatch, tmp_path, command)
    monkeypatch.setitem(launcher.config.DEFAULTS, "apply_timeout", 10)
    monkeypatch.setattr(launcher, "_sleep_gap_seconds", lambda *_args: 120.0)

    result, _duration_ms = launcher.run_job(job, port=9222, agent="test")

    assert result == "sleep_interrupted"


def test_direct_linkedin_agent_does_not_receive_capsolver_key(monkeypatch, tmp_path):
    command = [
        sys.executable,
        "-c",
        (
            "import os; "
            "print('RESULT:FAILED:key_leaked' if os.getenv('CAPSOLVER_API_KEY') "
            "else 'RESULT:CAPTCHA')"
        ),
    ]
    job = _prepare_run_job(monkeypatch, tmp_path, command)
    job["url"] = "https://www.linkedin.com/jobs/view/123"
    job["application_url"] = job["url"]
    monkeypatch.setenv("CAPSOLVER_API_KEY", "secret")
    monkeypatch.setitem(launcher.config.DEFAULTS, "apply_timeout", 10)

    result, _duration_ms = launcher.run_job(job, port=9222, agent="test")

    assert result == "captcha"


def test_external_agent_keeps_capsolver_key(monkeypatch, tmp_path):
    command = [
        sys.executable,
        "-c",
        (
            "import os; "
            "print('RESULT:APPLIED' if os.getenv('CAPSOLVER_API_KEY') "
            "else 'RESULT:FAILED:key_missing')"
        ),
    ]
    job = _prepare_run_job(monkeypatch, tmp_path, command)
    monkeypatch.setenv("CAPSOLVER_API_KEY", "secret")
    monkeypatch.setitem(launcher.config.DEFAULTS, "apply_timeout", 10)

    result, _duration_ms = launcher.run_job(job, port=9222, agent="test")

    assert result == "applied"


def test_worker_retries_transient_database_lock(monkeypatch, tmp_path):
    calls = 0

    def acquire_job(**_kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise sqlite3.OperationalError("database is locked")
        return None

    monkeypatch.setattr(launcher, "acquire_job", acquire_job)
    monkeypatch.setattr(launcher, "_kill_stale_agent", lambda *_args: None)
    monkeypatch.setattr(launcher, "reset_worker_dir", lambda _worker_id: tmp_path)
    monkeypatch.setattr(
        launcher,
        "get_backend",
        lambda _agent: _CommandBackend([sys.executable, "-c", "pass"]),
    )
    monkeypatch.setattr(launcher, "DB_LOCK_RETRY_SECONDS", 0)
    launcher._stop_event.clear()

    assert launcher.worker_loop(worker_id=0, limit=1, agent="test") == (0, 0)
    assert calls == 2


@pytest.mark.skipif(platform.system() == "Windows", reason="Unix fd inheritance test")
def test_root_exit_does_not_wait_for_child_holding_stdout(monkeypatch, tmp_path):
    child_code = "import time; time.sleep(3)"
    root_code = (
        "import subprocess, sys; "
        f"subprocess.Popen([sys.executable, '-c', {child_code!r}], "
        "stdout=sys.stdout, stderr=sys.stderr)"
    )
    command = [sys.executable, "-c", root_code]
    job = _prepare_run_job(monkeypatch, tmp_path, command)
    monkeypatch.setitem(launcher.config.DEFAULTS, "apply_timeout", 10)

    started = time.monotonic()
    result, _duration_ms = launcher.run_job(job, port=9222, agent="test")

    assert result == "failed:auth_error"
    assert time.monotonic() - started < 2.5


@pytest.mark.skipif(platform.system() == "Windows", reason="Unix process-group test")
def test_kill_process_tree_terminates_root_and_child(tmp_path):
    child_pid_file = tmp_path / "child.pid"
    heartbeat_file = tmp_path / "child.heartbeat"
    child_code = (
        "import pathlib, time\n"
        f"path = pathlib.Path({str(heartbeat_file)!r})\n"
        "while True:\n"
        "    path.write_text(str(time.time()))\n"
        "    time.sleep(0.05)\n"
    )
    root_code = (
        "import pathlib, subprocess, sys, time; "
        f"child = subprocess.Popen([sys.executable, '-c', {child_code!r}]); "
        f"pathlib.Path({str(child_pid_file)!r}).write_text(str(child.pid)); "
        "time.sleep(10)"
    )
    root = subprocess.Popen(
        [sys.executable, "-c", root_code],
        preexec_fn=os.setsid,
    )
    try:
        deadline = time.monotonic() + 2
        while (
            (not child_pid_file.exists() or not heartbeat_file.exists())
            and time.monotonic() < deadline
        ):
            time.sleep(0.01)
        assert child_pid_file.exists()
        assert heartbeat_file.exists()

        _kill_process_tree(root.pid)
        root.wait(timeout=2)

        time.sleep(0.1)
        heartbeat = heartbeat_file.read_text()
        time.sleep(0.2)
        assert heartbeat_file.read_text() == heartbeat
    finally:
        if root.poll() is None:
            _kill_process_tree(root.pid)
