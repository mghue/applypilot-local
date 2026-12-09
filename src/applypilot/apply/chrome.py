"""Chrome lifecycle management for apply workers.

Handles launching an isolated Chrome instance with remote debugging,
worker profile setup/cloning, and cross-platform process cleanup.
"""

import json
import logging
import platform
import shutil
import subprocess
import threading
import time
from pathlib import Path

from applypilot import config

logger = logging.getLogger(__name__)

# CDP port base — each worker uses BASE_CDP_PORT + worker_id
BASE_CDP_PORT = 9222

# Track Chrome processes per worker for cleanup
_chrome_procs: dict[int, subprocess.Popen] = {}
_chrome_lock = threading.Lock()


# ---------------------------------------------------------------------------
# Cross-platform process helpers
# ---------------------------------------------------------------------------

def _kill_process_tree(pid: int) -> None:
    """Kill a process and all its children.

    On Windows, Chrome spawns 10+ child processes (GPU, renderer, etc.),
    so taskkill /T is needed to kill the entire tree. On Unix, kill the
    descendant groups first because child tools may break away into their
    own process groups.
    """
    import signal as _signal

    def _list_child_pids(parent_pid: int) -> list[int]:
        try:
            result = subprocess.run(
                ["pgrep", "-P", str(parent_pid)],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if result.returncode in (0, 1):
                return [int(line) for line in result.stdout.splitlines() if line.strip().isdigit()]
        except FileNotFoundError:
            pass
        except Exception:
            logger.debug("Failed to enumerate child PIDs via pgrep for %d", parent_pid, exc_info=True)

        try:
            result = subprocess.run(
                ["ps", "-axo", "pid=,ppid="],
                capture_output=True,
                text=True,
                timeout=5,
            )
            children: list[int] = []
            for line in result.stdout.splitlines():
                parts = line.split()
                if len(parts) != 2:
                    continue
                child_pid, child_ppid = parts
                if child_pid.isdigit() and child_ppid.isdigit() and int(child_ppid) == parent_pid:
                    children.append(int(child_pid))
            return children
        except Exception:
            logger.debug("Failed to enumerate child PIDs via ps for %d", parent_pid, exc_info=True)
            return []

    def _kill_unix_process_group_or_pid(target_pid: int) -> None:
        import os

        try:
            os.killpg(os.getpgid(target_pid), _signal.SIGKILL)
            return
        except (ProcessLookupError, PermissionError):
            pass

        try:
            os.kill(target_pid, _signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

    def _collect_descendants(root_pid: int) -> list[int]:
        descendants: list[int] = []
        seen: set[int] = set()

        def _walk(parent_pid: int) -> None:
            if parent_pid in seen:
                return
            seen.add(parent_pid)
            for child_pid in _list_child_pids(parent_pid):
                _walk(child_pid)
                descendants.append(child_pid)

        _walk(root_pid)
        return descendants

    try:
        if platform.system() == "Windows":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
            )
        else:
            # Unix: kill descendant groups first, then the root group.
            for child_pid in _collect_descendants(pid):
                _kill_unix_process_group_or_pid(child_pid)
            _kill_unix_process_group_or_pid(pid)
    except Exception:
        logger.debug("Failed to kill process tree for PID %d", pid, exc_info=True)


def _kill_on_port(port: int) -> None:
    """Kill any process listening on a specific port (zombie cleanup).

    Uses netstat on Windows, lsof on macOS/Linux.
    """
    try:
        if platform.system() == "Windows":
            result = subprocess.run(
                ["netstat", "-ano", "-p", "TCP"],
                capture_output=True, text=True, timeout=10,
            )
            for line in result.stdout.splitlines():
                if f":{port}" in line and "LISTENING" in line:
                    pid = line.strip().split()[-1]
                    if pid.isdigit():
                        _kill_process_tree(int(pid))
        else:
            # macOS / Linux
            result = subprocess.run(
                ["lsof", "-ti", f":{port}"],
                capture_output=True, text=True, timeout=10,
            )
            for pid_str in result.stdout.strip().splitlines():
                pid_str = pid_str.strip()
                if pid_str.isdigit():
                    _kill_process_tree(int(pid_str))
    except FileNotFoundError:
        logger.debug("Port-kill tool not found (netstat/lsof) for port %d", port)
    except Exception:
        logger.debug("Failed to kill process on port %d", port, exc_info=True)


# ---------------------------------------------------------------------------
# Worker profile management
# ---------------------------------------------------------------------------

def setup_worker_profile(worker_id: int) -> Path:
    """Create an isolated Chrome profile for a worker.

    On first run, clones from an existing worker profile (preferred, since
    it already has session cookies) or from the user's real Chrome profile.
    Subsequent runs reuse the existing worker profile.

    Args:
        worker_id: Numeric worker identifier.

    Returns:
        Path to the worker's Chrome user-data directory.
    """
    profile_dir = config.CHROME_WORKER_DIR / f"worker-{worker_id}"
    if (profile_dir / "Default").exists():
        return profile_dir  # Already initialized

    # Find a source: prefer existing worker (has session cookies), else user profile
    source: Path | None = None
    for wid in range(10):
        if wid == worker_id:
            continue
        candidate = config.CHROME_WORKER_DIR / f"worker-{wid}"
        if (candidate / "Default").exists():
            source = candidate
            break
    if source is None:
        source = config.get_chrome_user_data()

    logger.info("[worker-%d] Copying Chrome profile from %s (first time setup)...",
                worker_id, source.name)
    profile_dir.mkdir(parents=True, exist_ok=True)

    # Copy essential profile dirs -- skip caches and heavy transient data
    skip = {
        "ShaderCache", "GrShaderCache", "Service Worker", "Cache",
        "Code Cache", "GPUCache", "CacheStorage", "Crashpad",
        "BrowserMetrics", "SafeBrowsing", "Crowd Deny",
        "MEIPreload", "SSLErrorAssistant", "recovery", "Temp",
        "SingletonLock", "SingletonSocket", "SingletonCookie",
    }

    for item in source.iterdir():
        if item.name in skip:
            continue
        dst = profile_dir / item.name
        try:
            if item.is_dir():
                shutil.copytree(
                    str(item), str(dst), dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns(
                        "Cache", "Code Cache", "GPUCache", "Service Worker",
                    ),
                )
            else:
                shutil.copy2(str(item), str(dst))
        except (PermissionError, OSError):
            pass  # skip locked files

    return profile_dir


def _suppress_restore_nag(profile_dir: Path) -> None:
    """Clear Chrome's 'restore pages' nag by fixing Preferences.

    Chrome writes exit_type=Crashed when killed, which triggers a
    'Restore pages?' prompt on next launch. This patches it out.
    """
    prefs_file = profile_dir / "Default" / "Preferences"
    if not prefs_file.exists():
        return

    try:
        prefs = json.loads(prefs_file.read_text(encoding="utf-8"))
        prefs.setdefault("profile", {})["exit_type"] = "Normal"
        prefs.setdefault("session", {})["restore_on_startup"] = 4  # 4 = open blank
        prefs.setdefault("session", {}).pop("startup_urls", None)
        prefs["credentials_enable_service"] = False
        prefs.setdefault("password_manager", {})["saving_enabled"] = False
        prefs.setdefault("autofill", {})["profile_enabled"] = False
        prefs_file.write_text(json.dumps(prefs), encoding="utf-8")
    except Exception:
        logger.debug("Could not patch Chrome preferences", exc_info=True)


# ---------------------------------------------------------------------------
# Chrome launch / kill
# ---------------------------------------------------------------------------

def launch_chrome(worker_id: int, port: int | None = None,
                  headless: bool = False) -> subprocess.Popen:
    """Launch a Chrome instance with remote debugging for a worker.

    Args:
        worker_id: Numeric worker identifier.
        port: CDP port. Defaults to BASE_CDP_PORT + worker_id.
        headless: Run Chrome in headless mode (no visible window).

    Returns:
        subprocess.Popen handle for the Chrome process.
    """
    if port is None:
        port = BASE_CDP_PORT + worker_id

    profile_dir = setup_worker_profile(worker_id)

    # Kill any zombie Chrome from a previous run on this port
    _kill_on_port(port)

    # Patch preferences to suppress restore nag
    _suppress_restore_nag(profile_dir)

    chrome_exe = config.get_chrome_path()

    cmd = [
        chrome_exe,
        f"--remote-debugging-port={port}",
        f"--user-data-dir={profile_dir}",
        "--profile-directory=Default",
        "--no-first-run",
        "--no-default-browser-check",
        "--window-size=1024,768",
        # Position the window at the top-left so it's not spawned off-screen
        # or buried under other apps on macOS — makes the agent's work visible.
        "--window-position=0,0",
        "--disable-session-crashed-bubble",
        "--disable-features=InfiniteSessionRestore,PasswordManagerOnboarding",
        "--hide-crash-restore-bubble",
        "--noerrdialogs",
        "--password-store=basic",
        "--disable-save-password-bubble",
        "--disable-popup-blocking",
        # Block dangerous permissions at browser level
        "--use-fake-device-for-media-stream",
        "--use-fake-ui-for-media-stream",
        "--deny-permission-prompts",
        "--disable-notifications",
    ]
    if headless:
        cmd.append("--headless=new")
    else:
        # Start on about:blank instead of chrome://newtab/ so the default tab
        # is a real navigable page. Playwright MCP's browser_navigate then
        # reuses this tab (visible to the user) instead of spawning a second
        # tab behind the New Tab page that the agent drives invisibly.
        cmd.append("about:blank")

    # On Unix, start in a new process group so we can kill the whole tree
    kwargs: dict = dict(stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if platform.system() != "Windows":
        import os
        kwargs["preexec_fn"] = os.setsid

    proc = subprocess.Popen(cmd, **kwargs)
    with _chrome_lock:
        _chrome_procs[worker_id] = proc

    # Give Chrome time to start and open the debug port
    time.sleep(3)
    logger.info("[worker-%d] Chrome started on port %d (pid %d)",
                worker_id, port, proc.pid)
    return proc


# ---------------------------------------------------------------------------
# Tab activator — keep the agent's working tab in the foreground
# ---------------------------------------------------------------------------

# URL prefixes that indicate a tab isn't "the agent at work" (startup placeholder,
# Chrome internal pages, devtools). Anything else is treated as an agent tab.
_NON_AGENT_URL_PREFIXES: tuple[str, ...] = ("chrome://", "devtools://", "about:")


class TabActivator:
    """Bring the agent's working tab to Chrome's foreground — once.

    Polls Chrome's CDP HTTP endpoint (``/json/list``) until a real agent tab
    appears (a page whose URL isn't ``about:``, ``chrome://``, or
    ``devtools://``), then activates it and exits the thread. Chrome's
    ``Target.activateTarget`` side-effect of raising the app to the front
    would be disruptive if called on every poll, so we only do it once —
    after which the correct tab stays selected within Chrome for the rest
    of the run. Only *activates* tabs, never closes, so it cannot produce
    the 0-page-target race that prevents Playwright MCP from attaching.

    Lifecycle: pair 1:1 with a Chrome process. Call ``start()`` after
    ``launch_chrome()`` returns and ``stop()`` in the same ``finally`` block
    that calls ``cleanup_worker()``. In headless mode, don't bother creating
    one — there's no foreground to fight over.
    """

    def __init__(self, port: int, interval: float = 1.5,
                 max_wait: float = 120.0) -> None:
        self.port = port
        self.interval = interval
        self.max_wait = max_wait
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._run,
            name=f"tab-activator-{self.port}",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None

    # -- internals --

    def _run(self) -> None:
        deadline = time.monotonic() + self.max_wait
        while not self._stop.is_set() and time.monotonic() < deadline:
            try:
                if self._activate_agent_tab():
                    return  # Activated once; we're done.
            except Exception:
                logger.debug("TabActivator poll failed", exc_info=True)
            # Interruptible sleep so stop() returns quickly.
            if self._stop.wait(timeout=self.interval):
                return

    def _activate_agent_tab(self) -> bool:
        """Return True once we've successfully activated an agent tab."""
        import urllib.request
        import urllib.error

        base = f"http://localhost:{self.port}"
        try:
            with urllib.request.urlopen(f"{base}/json/list", timeout=2) as r:
                targets = json.loads(r.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, ValueError, ConnectionError):
            return False  # Chrome not ready / shutting down — try again next tick.

        if not isinstance(targets, list):
            return False

        for t in targets:
            if not isinstance(t, dict):
                continue
            if t.get("type") != "page":
                continue
            url = t.get("url") or ""
            if not url or url.startswith(_NON_AGENT_URL_PREFIXES):
                continue
            tid = t.get("id")
            if not tid:
                continue
            try:
                urllib.request.urlopen(
                    f"{base}/json/activate/{tid}", timeout=2
                ).read()
                return True
            except (urllib.error.URLError, TimeoutError, ConnectionError):
                return False

        return False


def cleanup_worker(worker_id: int, process: subprocess.Popen | None) -> None:
    """Kill a worker's Chrome instance and remove it from tracking.

    Args:
        worker_id: Numeric worker identifier.
        process: The Popen handle returned by launch_chrome.
    """
    if process and process.poll() is None:
        _kill_process_tree(process.pid)
    with _chrome_lock:
        _chrome_procs.pop(worker_id, None)
    _kill_on_port(BASE_CDP_PORT + worker_id)
    logger.info("[worker-%d] Chrome cleaned up", worker_id)


def kill_all_chrome() -> None:
    """Kill all Chrome instances and any port zombies.

    Called during graceful shutdown to ensure no orphan Chrome processes.
    """
    with _chrome_lock:
        procs = dict(_chrome_procs)
        _chrome_procs.clear()

    for wid, proc in procs.items():
        if proc.poll() is None:
            _kill_process_tree(proc.pid)
        _kill_on_port(BASE_CDP_PORT + wid)


def reset_worker_dir(worker_id: int) -> Path:
    """Wipe and recreate a worker's isolated working directory.

    Each job gets a fresh working directory so that file conflicts
    (resume PDFs, MCP configs) don't bleed between jobs.

    Args:
        worker_id: Numeric worker identifier.

    Returns:
        Path to the clean worker directory.
    """
    worker_dir = config.APPLY_WORKER_DIR / f"worker-{worker_id}"
    if worker_dir.exists():
        shutil.rmtree(str(worker_dir), ignore_errors=True)
    worker_dir.mkdir(parents=True, exist_ok=True)
    return worker_dir


def cleanup_on_exit() -> None:
    """Atexit handler: kill all Chrome processes and sweep CDP ports.

    Register this with atexit.register() at application startup.
    """
    with _chrome_lock:
        procs = dict(_chrome_procs)
        _chrome_procs.clear()

    for wid, proc in procs.items():
        if proc.poll() is None:
            _kill_process_tree(proc.pid)
        _kill_on_port(BASE_CDP_PORT + wid)
