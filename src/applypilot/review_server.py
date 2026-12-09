"""Minimal HTTP server for the job approval review dashboard.

Serves the review dashboard HTML and handles approve/reject API calls.
Uses only stdlib (http.server) — no Flask/FastAPI dependency.
"""

from __future__ import annotations

import json
import logging
from http import HTTPStatus
from http.server import HTTPServer, BaseHTTPRequestHandler

from applypilot.database import get_connection
from applypilot.review import approve_jobs, bulk_review, get_review_stats, reject_jobs

log = logging.getLogger(__name__)

# Re-generated on each GET / so the dashboard reflects current DB state.
_dashboard_html: str = ""


def _get_conn():
    """One connection per request (thread-safe)."""
    return get_connection()


class ReviewHandler(BaseHTTPRequestHandler):
    """Handle GET / (dashboard) and POST /api/* (approve/reject)."""

    def log_message(self, fmt, *args):
        log.info(fmt, *args)

    # ── GET ────────────────────────────────────────────────────────────────

    def do_GET(self):
        if self.path == "/" or self.path == "/index.html":
            self._serve_dashboard()
        elif self.path.startswith("/api/stats"):
            self._serve_stats()
        else:
            self._json_response({"error": "not found"}, HTTPStatus.NOT_FOUND)

    def _serve_dashboard(self):
        from applypilot.view import generate_review_dashboard_html

        html = generate_review_dashboard_html(api_base="")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(html.encode("utf-8"))

    def _serve_stats(self):
        self._json_response(get_review_stats(_get_conn()))

    # ── POST ───────────────────────────────────────────────────────────────

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length)) if length else {}
        except (json.JSONDecodeError, ValueError):
            self._json_response({"error": "bad json"}, HTTPStatus.BAD_REQUEST)
            return

        if self.path == "/api/approve":
            self._handle_approve(body)
        elif self.path == "/api/reject":
            self._handle_reject(body)
        elif self.path == "/api/bulk":
            self._handle_bulk(body)
        else:
            self._json_response({"error": "not found"}, HTTPStatus.NOT_FOUND)

    def _handle_approve(self, body: dict):
        urls = body.get("urls", [])
        if not urls:
            self._json_response({"error": "no urls"}, HTTPStatus.BAD_REQUEST)
            return
        updated = approve_jobs(urls, _get_conn())
        log.info("Approved %d/%d jobs", updated, len(urls))
        self._json_response({"updated": updated})

    def _handle_reject(self, body: dict):
        urls = body.get("urls", [])
        if not urls:
            self._json_response({"error": "no urls"}, HTTPStatus.BAD_REQUEST)
            return
        updated = reject_jobs(urls, _get_conn())
        log.info("Rejected %d/%d jobs", updated, len(urls))
        self._json_response({"updated": updated})

    def _handle_bulk(self, body: dict):
        action = body.get("action", "")
        min_score = body.get("min_score")
        max_score = body.get("max_score")

        if action not in ("approve", "reject"):
            self._json_response({"error": "action must be approve or reject"}, HTTPStatus.BAD_REQUEST)
            return

        updated = bulk_review(action, min_score=min_score, max_score=max_score, conn=_get_conn())
        log.info("Bulk %s: %d jobs", action, updated)
        self._json_response({"updated": updated})

    # ── Helpers ────────────────────────────────────────────────────────────

    def _json_response(self, data: dict, status: HTTPStatus = HTTPStatus.OK):
        body = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)


def run_server(port: int = 8111):
    """Start the review HTTP server on localhost."""
    server = HTTPServer(("127.0.0.1", port), ReviewHandler)
    log.info("Review server listening on http://localhost:%d", port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("Review server stopped.")
    finally:
        server.server_close()
