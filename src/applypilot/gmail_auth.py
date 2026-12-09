"""Gmail MCP OAuth preflight.

The apply agents rely on the ``@gongrzhe/server-gmail-autoauth-mcp`` server to
read email verification codes during application flows. Its OAuth refresh token
expires periodically — notably every ~7 days while the Google OAuth consent
screen is in "Testing" status — after which every email-gated apply silently
fails with ``invalid_grant``.

This module verifies the token at apply startup. When the token is confirmed
dead it fires a macOS notification so the failure is noticed even on the
unattended daily run, and signals the caller to abort before wasting effort.
A check that simply cannot reach Google (no network) is treated as inconclusive
and does NOT block the run.

Set ``APPLYPILOT_SKIP_GMAIL_CHECK=1`` to bypass the preflight entirely.
"""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

log = logging.getLogger(__name__)

GMAIL_MCP_DIR = Path.home() / ".gmail-mcp"
OAUTH_KEYS = GMAIL_MCP_DIR / "gcp-oauth.keys.json"
CREDENTIALS = GMAIL_MCP_DIR / "credentials.json"
REAUTH_CMD = "npx @gongrzhe/server-gmail-autoauth-mcp auth"

_TOKEN_URL = "https://oauth2.googleapis.com/token"


class GmailAuthStatus:
    OK = "ok"            # refresh token works
    INVALID = "invalid"  # creds missing/incomplete, or refresh rejected (revoked/expired)
    UNKNOWN = "unknown"  # could not verify (e.g. no network) — caller should not block


def check_gmail_auth(timeout: int = 15) -> tuple[str, str]:
    """Verify the stored Gmail refresh token still mints an access token.

    Returns ``(status, message)`` where ``status`` is a :class:`GmailAuthStatus`
    value. This makes a single, read-only OAuth refresh request to Google.
    """
    if not OAUTH_KEYS.exists() or not CREDENTIALS.exists():
        return GmailAuthStatus.INVALID, f"Gmail MCP credentials missing under {GMAIL_MCP_DIR}"

    try:
        keys = json.loads(OAUTH_KEYS.read_text())
        client = keys.get("installed", keys.get("web", {})) or {}
        creds = json.loads(CREDENTIALS.read_text())
    except (OSError, ValueError) as e:
        return GmailAuthStatus.INVALID, f"Could not read Gmail MCP credentials: {e}"

    client_id = client.get("client_id")
    client_secret = client.get("client_secret")
    refresh_token = creds.get("refresh_token")
    if not (client_id and client_secret and refresh_token):
        return GmailAuthStatus.INVALID, "Gmail MCP credentials are incomplete"

    data = urllib.parse.urlencode({
        "client_id": client_id,
        "client_secret": client_secret,
        "refresh_token": refresh_token,
        "grant_type": "refresh_token",
    }).encode()

    try:
        with urllib.request.urlopen(urllib.request.Request(_TOKEN_URL, data=data), timeout=timeout) as resp:
            tok = json.load(resp)
        if tok.get("access_token"):
            return GmailAuthStatus.OK, "Gmail auth OK"
        return GmailAuthStatus.INVALID, "Token refresh returned no access_token"
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        detail = body
        try:
            detail = json.loads(body).get("error", body)
        except ValueError:
            pass
        # 400 invalid_grant / 401 => the refresh token is expired or revoked.
        if e.code in (400, 401):
            return GmailAuthStatus.INVALID, f"Token refresh rejected ({detail})"
        return GmailAuthStatus.UNKNOWN, f"Token endpoint HTTP {e.code}: {detail}"
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        # Network problem: we genuinely can't tell, so don't block the run.
        return GmailAuthStatus.UNKNOWN, f"Could not reach Google to verify ({e})"


def notify_macos(title: str, message: str, sound: str = "Basso") -> None:
    """Best-effort macOS banner notification. No-op when ``osascript`` is absent."""
    osa = shutil.which("osascript")
    if not osa:
        return

    def esc(s: str) -> str:
        return s.replace("\\", "\\\\").replace('"', '\\"')

    script = (
        f'display notification "{esc(message)}" '
        f'with title "{esc(title)}" sound name "{esc(sound)}"'
    )
    try:
        subprocess.run([osa, "-e", script], timeout=10, check=False, capture_output=True)
    except Exception:  # pragma: no cover - notification is best-effort
        pass
