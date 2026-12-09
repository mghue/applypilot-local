"""ApplyPilot CLI — the main entry point."""

from __future__ import annotations

import logging
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

from applypilot import __version__
from applypilot.config import DEFAULTS

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    datefmt="%H:%M:%S",
)

app = typer.Typer(
    name="applypilot",
    help="AI-powered end-to-end job application pipeline.",
    no_args_is_help=True,
)
console = Console()
log = logging.getLogger(__name__)

# Valid pipeline stages (in execution order)
VALID_STAGES = ("discover", "enrich", "score", "tailor", "cover", "pdf")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _bootstrap() -> None:
    """Common setup: load env, create dirs, init DB."""
    from applypilot.config import load_env, ensure_dirs
    from applypilot.database import init_db

    load_env()
    ensure_dirs()
    init_db()


def _version_callback(value: bool) -> None:
    if value:
        console.print(f"[bold]applypilot[/bold] {__version__}")
        raise typer.Exit()


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

@app.callback()
def main(
    version: bool = typer.Option(
        False, "--version", "-V",
        help="Show version and exit.",
        callback=_version_callback,
        is_eager=True,
    ),
) -> None:
    """ApplyPilot — AI-powered end-to-end job application pipeline."""


@app.command()
def init() -> None:
    """Run the first-time setup wizard (profile, resume, search config)."""
    from applypilot.wizard.init import run_wizard

    run_wizard()


@app.command()
def run(
    stages: Optional[list[str]] = typer.Argument(
        None,
        help=(
            "Pipeline stages to run. "
            f"Valid: {', '.join(VALID_STAGES)}, all. "
            "Defaults to 'all' if omitted."
        ),
    ),
    min_score: int = typer.Option(DEFAULTS["min_score"], "--min-score", help="Minimum fit score for tailor/cover stages."),
    workers: int = typer.Option(1, "--workers", "-w", help="Parallel threads for discovery/enrichment stages."),
    stream: bool = typer.Option(False, "--stream", help="Run stages concurrently (streaming mode)."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview stages without executing."),
    validation: str = typer.Option(
        "normal",
        "--validation",
        help=(
            "Validation strictness for tailor/cover stages. "
            "strict: banned words = errors, judge must pass. "
            "normal: banned words = warnings only (default, recommended for Gemini free tier). "
            "lenient: banned words ignored, LLM judge skipped (fastest, fewest API calls)."
        ),
    ),
) -> None:
    """Run pipeline stages: discover, enrich, score, tailor, cover, pdf."""
    _bootstrap()

    from applypilot.pipeline import run_pipeline

    stage_list = stages if stages else ["all"]

    # Validate stage names
    for s in stage_list:
        if s != "all" and s not in VALID_STAGES:
            console.print(
                f"[red]Unknown stage:[/red] '{s}'. "
                f"Valid stages: {', '.join(VALID_STAGES)}, all"
            )
            raise typer.Exit(code=1)

    # Gate AI stages behind Tier 2
    llm_stages = {"score", "tailor", "cover"}
    if any(s in stage_list for s in llm_stages) or "all" in stage_list:
        from applypilot.config import check_tier
        check_tier(2, "AI scoring/tailoring")

    # Validate the --validation flag value
    valid_modes = ("strict", "normal", "lenient")
    if validation not in valid_modes:
        console.print(
            f"[red]Invalid --validation value:[/red] '{validation}'. "
            f"Choose from: {', '.join(valid_modes)}"
        )
        raise typer.Exit(code=1)

    result = run_pipeline(
        stages=stage_list,
        min_score=min_score,
        dry_run=dry_run,
        stream=stream,
        workers=workers,
        validation_mode=validation,
    )

    if result.get("errors"):
        raise typer.Exit(code=1)


@app.command()
def apply(
    limit: Optional[int] = typer.Option(None, "--limit", "-l", help="Max applications to submit."),
    workers: int = typer.Option(1, "--workers", "-w", help="Number of parallel browser workers."),
    worker_id: int = typer.Option(0, "--worker-id", help="Starting worker slot for this run (0 = default)."),
    min_score: int = typer.Option(DEFAULTS["min_score"], "--min-score", help="Minimum fit score for job selection."),
    model: Optional[str] = typer.Option(None, "--model", "-m", help="Agent model name (default depends on --agent)."),
    agent: str = typer.Option(
        None,
        "--agent",
        help="Agent backend: claude | codex | opencode. Defaults to $APPLYPILOT_AGENT or 'claude'.",
    ),
    continuous: bool = typer.Option(False, "--continuous", "-c", help="Run forever, polling for new jobs."),
    idle_timeout_minutes: int = typer.Option(
        0,
        "--idle-timeout-minutes",
        help="Stop continuous apply after the queue stays empty for this many minutes (0 = disabled).",
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview actions without submitting."),
    headless: bool = typer.Option(False, "--headless", help="Run browsers in headless mode."),
    url: Optional[str] = typer.Option(None, "--url", help="Apply to a specific job URL."),
    gen: bool = typer.Option(False, "--gen", help="Generate prompt file for manual debugging instead of running."),
    mark_applied: Optional[str] = typer.Option(None, "--mark-applied", help="Manually mark a job URL as applied."),
    mark_failed: Optional[str] = typer.Option(None, "--mark-failed", help="Manually mark a job URL as failed (provide URL)."),
    fail_reason: Optional[str] = typer.Option(None, "--fail-reason", help="Reason for --mark-failed."),
    reset_failed: bool = typer.Option(False, "--reset-failed", help="Reset all failed jobs for retry."),
    skip_review: bool = typer.Option(False, "--skip-review", help="Apply without requiring review_status='approved'."),
    require_review: bool = typer.Option(False, "--require-review", help="Deprecated: review is required by default."),
) -> None:
    """Launch auto-apply to submit job applications."""
    _bootstrap()

    import os
    from applypilot.apply.backends import available_backends, get_backend
    from applypilot.config import (
        check_tier,
        PROFILE_PATH as _profile_path,
        RESUME_PDF_PATH as _resume_pdf_path,
    )

    # Resolve --agent: CLI flag > env var > default 'claude'.
    agent = agent or os.environ.get("APPLYPILOT_AGENT") or "claude"
    if agent not in available_backends():
        console.print(
            f"[red]Unknown --agent value:[/red] '{agent}'. "
            f"Choose from: {', '.join(available_backends())}"
        )
        raise typer.Exit(code=1)

    # Pick per-backend default model if user didn't pass --model. An empty
    # string means "let the backend's CLI choose" (e.g. Codex on ChatGPT login
    # rejects explicit model names).
    if model is None:
        model = get_backend(agent).default_model

    if require_review and skip_review:
        console.print("[red]Use either --skip-review or --require-review, not both.[/red]")
        raise typer.Exit(code=1)

    review_required = not skip_review

    # With the review gate, approval or the auto-approve score threshold is the filter.
    if review_required:
        min_score = 0

    # --- Utility modes (no Chrome/Claude needed) ---

    if mark_applied:
        from applypilot.apply.launcher import mark_job
        mark_job(mark_applied, "applied")
        console.print(f"[green]Marked as applied:[/green] {mark_applied}")
        return

    if mark_failed:
        from applypilot.apply.launcher import mark_job
        mark_job(mark_failed, "failed", reason=fail_reason)
        console.print(f"[yellow]Marked as failed:[/yellow] {mark_failed} ({fail_reason or 'manual'})")
        return

    if reset_failed:
        from applypilot.apply.launcher import reset_failed as do_reset
        count = do_reset()
        console.print(f"[green]Reset {count} failed job(s) for retry.[/green]")
        return

    # --- Full apply mode ---

    if worker_id < 0:
        console.print("[red]--worker-id must be 0 or greater.[/red]")
        raise typer.Exit(code=1)

    # Check 1: Tier 3 required (agent CLI + Chrome)
    check_tier(3, "auto-apply", agent=agent)

    # Check 2: Profile exists
    if not _profile_path.exists():
        console.print(
            "[red]Profile not found.[/red]\n"
            "Run [bold]applypilot init[/bold] to create your profile first."
        )
        raise typer.Exit(code=1)

    # Check 3: Raw resume PDF exists
    if not _resume_pdf_path.exists():
        console.print(
            "[red]Raw resume PDF not found.[/red]\n"
            "Run [bold]applypilot init[/bold] or place your resume at "
            f"[bold]{_resume_pdf_path}[/bold]."
        )
        raise typer.Exit(code=1)

    if gen:
        from applypilot.apply.launcher import gen_prompt, BASE_CDP_PORT
        target = url or ""
        if not target:
            console.print("[red]--gen requires --url to specify which job.[/red]")
            raise typer.Exit(code=1)
        prompt_file = gen_prompt(target, min_score=min_score, model=model,
                                 worker_id=worker_id, agent=agent,
                                 require_review=review_required)
        if not prompt_file:
            console.print("[red]No matching job found for that URL.[/red]")
            raise typer.Exit(code=1)
        console.print(f"[green]Wrote prompt to:[/green] {prompt_file}")
        console.print("\n[bold]Run manually:[/bold]")
        if agent == "claude":
            mcp_path = _profile_path.parent / f".mcp-apply-{worker_id}.json"
            console.print(
                f"  claude --model {model} -p "
                f"--mcp-config {mcp_path} "
                f"--permission-mode bypassPermissions < {prompt_file}"
            )
        elif agent == "opencode":
            cfg_path = _profile_path.parent / f".opencode-apply-{worker_id}.json"
            model_flag = f"--model {model} " if model else ""
            console.print(
                f"  OPENCODE_CONFIG={cfg_path} opencode run --format json {model_flag}"
                f"--dangerously-skip-permissions "
                f"--agent build - < {prompt_file}"
            )
        else:  # codex
            codex_home = _profile_path.parent / f".codex-{worker_id}"
            model_flag = f"--model {model} " if model else ""
            console.print(
                f"  CODEX_HOME={codex_home} codex exec --json {model_flag}"
                f"--dangerously-bypass-approvals-and-sandbox "
                f"--skip-git-repo-check --sandbox danger-full-access "
                f"--ephemeral - < {prompt_file}"
            )
        return

    from applypilot.apply.launcher import main as apply_main

    effective_limit = limit if limit is not None else (0 if continuous else 1)

    console.print("\n[bold blue]Launching Auto-Apply[/bold blue]")
    console.print(f"  Agent:    {agent}")
    console.print(f"  Limit:    {'unlimited' if continuous else effective_limit}")
    console.print(f"  Workers:  {workers}")
    console.print(f"  Worker ID:{' ' if worker_id < 10 else ''} {worker_id}")
    console.print(f"  Model:    {model or '(backend default)'}")
    console.print(f"  Headless: {headless}")
    console.print(f"  Dry run:  {dry_run}")
    review_label = (
        f"approved or score >= {DEFAULTS['auto_approve_min_score']}"
        if review_required
        else "skipped"
    )
    console.print(f"  Review:   {review_label}")
    if idle_timeout_minutes > 0:
        console.print(f"  Idle timeout: {idle_timeout_minutes} minutes")
    if url:
        console.print(f"  Target:   {url}")

    # Preflight: verify Gmail MCP OAuth before launching workers. Email
    # verification during apply depends on it, and its refresh token expires
    # (~weekly while the OAuth app is in "Testing"), after which email-gated
    # applies silently fail. A dead token aborts the run with a macOS alert;
    # an inconclusive check (no network) only warns. Bypass with
    # APPLYPILOT_SKIP_GMAIL_CHECK=1.
    if os.environ.get("APPLYPILOT_SKIP_GMAIL_CHECK", "").strip().lower() not in ("1", "true", "yes"):
        from applypilot.gmail_auth import (
            GmailAuthStatus,
            REAUTH_CMD,
            check_gmail_auth,
            notify_macos,
        )

        gmail_status, gmail_msg = check_gmail_auth()
        if gmail_status == GmailAuthStatus.OK:
            console.print("  Gmail:    [green]auth OK[/green]")
        elif gmail_status == GmailAuthStatus.UNKNOWN:
            console.print(f"  Gmail:    [yellow]check inconclusive, continuing ({gmail_msg})[/yellow]")
        else:
            console.print(f"  Gmail:    [red]AUTH FAILED — {gmail_msg}[/red]")
            console.print(f"  [red]Re-auth required:[/red] {REAUTH_CMD}")
            notify_macos(
                "ApplyPilot: Gmail auth expired",
                f"Re-auth needed before applying. Run: {REAUTH_CMD}",
            )
            raise typer.Exit(code=1)

    console.print()

    apply_main(
        limit=effective_limit,
        target_url=url,
        min_score=min_score,
        headless=headless,
        model=model,
        dry_run=dry_run,
        continuous=continuous,
        workers=workers,
        worker_base_id=worker_id,
        agent=agent,
        idle_timeout_minutes=idle_timeout_minutes,
        require_review=review_required,
    )


@app.command()
def status() -> None:
    """Show pipeline statistics from the database."""
    _bootstrap()

    from applypilot.database import get_stats

    stats = get_stats()

    console.print("\n[bold]ApplyPilot Pipeline Status[/bold]\n")

    # Summary table
    summary = Table(title="Pipeline Overview", show_header=True, header_style="bold cyan")
    summary.add_column("Metric", style="bold")
    summary.add_column("Count", justify="right")

    summary.add_row("Total jobs discovered", str(stats["total"]))
    summary.add_row("With full description", str(stats["with_description"]))
    summary.add_row("Pending enrichment", str(stats["pending_detail"]))
    summary.add_row("Enrichment errors", str(stats["detail_errors"]))
    summary.add_row("Scored by LLM", str(stats["scored"]))
    summary.add_row("Pending scoring", str(stats["unscored"]))
    summary.add_row("Tailored resumes", str(stats["tailored"]))
    summary.add_row(f"Pending tailoring ({DEFAULTS['min_score']}+)", str(stats["untailored_eligible"]))
    summary.add_row("Cover letters", str(stats["with_cover_letter"]))
    summary.add_row("Ready to apply", str(stats["ready_to_apply"]))
    summary.add_row("Applied", str(stats["applied"]))
    summary.add_row("Apply errors", str(stats["apply_errors"]))

    console.print(summary)

    # Score distribution
    if stats["score_distribution"]:
        dist_table = Table(title="\nScore Distribution", show_header=True, header_style="bold yellow")
        dist_table.add_column("Score", justify="center")
        dist_table.add_column("Count", justify="right")
        dist_table.add_column("Bar")

        max_count = max(count for _, count in stats["score_distribution"]) or 1
        for score, count in stats["score_distribution"]:
            bar_len = int(count / max_count * 30)
            if score >= DEFAULTS["min_score"]:
                color = "green"
            elif score >= 5:
                color = "yellow"
            else:
                color = "red"
            bar = f"[{color}]{'=' * bar_len}[/{color}]"
            dist_table.add_row(str(score), str(count), bar)

        console.print(dist_table)

    # By site
    if stats["by_site"]:
        site_table = Table(title="\nJobs by Source", show_header=True, header_style="bold magenta")
        site_table.add_column("Site")
        site_table.add_column("Count", justify="right")

        for site, count in stats["by_site"]:
            site_table.add_row(site or "Unknown", str(count))

        console.print(site_table)

    console.print()


@app.command()
def dashboard() -> None:
    """Generate and open the HTML dashboard in your browser."""
    _bootstrap()

    from applypilot.view import open_dashboard

    open_dashboard()


@app.command()
def doctor() -> None:
    """Check your setup and diagnose missing requirements."""
    import shutil
    from applypilot.config import (
        load_env, PROFILE_PATH, RESUME_PATH, RESUME_PDF_PATH,
        SEARCH_CONFIG_PATH, ENV_PATH, get_chrome_path,
    )

    load_env()

    ok_mark = "[green]OK[/green]"
    fail_mark = "[red]MISSING[/red]"
    warn_mark = "[yellow]WARN[/yellow]"

    results: list[tuple[str, str, str]] = []  # (check, status, note)

    # --- Tier 1 checks ---
    # Profile
    if PROFILE_PATH.exists():
        results.append(("profile.json", ok_mark, str(PROFILE_PATH)))
    else:
        results.append(("profile.json", fail_mark, "Run 'applypilot init' to create"))

    # Resume
    if RESUME_PATH.exists():
        results.append(("resume.txt", ok_mark, str(RESUME_PATH)))
    elif RESUME_PDF_PATH.exists():
        results.append(("resume.txt", warn_mark, "Only PDF found — plain-text needed for AI stages"))
    else:
        results.append(("resume.txt", fail_mark, "Run 'applypilot init' to add your resume"))

    # Search config
    if SEARCH_CONFIG_PATH.exists():
        results.append(("searches.yaml", ok_mark, str(SEARCH_CONFIG_PATH)))
    else:
        results.append(("searches.yaml", warn_mark, "Will use example config — run 'applypilot init'"))

    # jobspy (discovery dep installed separately)
    try:
        import jobspy  # noqa: F401
        results.append(("python-jobspy", ok_mark, "Job board scraping available"))
    except ImportError:
        results.append(("python-jobspy", warn_mark,
                        "pip install --no-deps python-jobspy && pip install pydantic tls-client requests markdownify regex"))

    # --- Tier 2 checks ---
    import os
    has_gemini = bool(os.environ.get("GEMINI_API_KEY"))
    has_openai = bool(os.environ.get("OPENAI_API_KEY"))
    has_local = bool(os.environ.get("LLM_URL"))
    if has_gemini:
        model = os.environ.get("LLM_MODEL", "gemini-2.0-flash")
        results.append(("LLM API key", ok_mark, f"Gemini ({model})"))
    elif has_openai:
        model = os.environ.get("LLM_MODEL", "gpt-4o-mini")
        results.append(("LLM API key", ok_mark, f"OpenAI ({model})"))
    elif has_local:
        results.append(("LLM API key", ok_mark, f"Local: {os.environ.get('LLM_URL')}"))
    else:
        results.append(("LLM API key", fail_mark,
                        "Set GEMINI_API_KEY in ~/.applypilot/.env (run 'applypilot init')"))

    # --- Tier 3 checks ---
    # Agent CLIs — auto-apply works if at least one is installed.
    claude_bin = shutil.which("claude")
    if claude_bin:
        results.append(("Claude Code CLI", ok_mark, claude_bin))
    else:
        results.append(("Claude Code CLI", warn_mark,
                        "Install from https://claude.ai/code — or use --agent codex"))

    codex_bin = shutil.which("codex")
    if codex_bin:
        codex_note = codex_bin
        if not os.environ.get("OPENAI_API_KEY"):
            from pathlib import Path as _Path
            default_auth = _Path.home() / ".codex" / "auth.json"
            if not default_auth.exists():
                codex_note = f"{codex_bin} (set OPENAI_API_KEY or run `codex login`)"
        results.append(("Codex CLI", ok_mark, codex_note))
    else:
        results.append(("Codex CLI", warn_mark,
                        "Install from https://github.com/openai/codex — or use --agent claude"))

    if not claude_bin and not codex_bin:
        results.append(("Agent (claude OR codex)", fail_mark,
                        "Install at least one agent CLI for auto-apply"))

    # Chrome
    try:
        chrome_path = get_chrome_path()
        results.append(("Chrome/Chromium", ok_mark, chrome_path))
    except FileNotFoundError:
        results.append(("Chrome/Chromium", fail_mark,
                        "Install Chrome or set CHROME_PATH env var (needed for auto-apply)"))

    # Node.js / npx (for Playwright MCP)
    npx_bin = shutil.which("npx")
    if npx_bin:
        results.append(("Node.js (npx)", ok_mark, npx_bin))
    else:
        results.append(("Node.js (npx)", fail_mark,
                        "Install Node.js 18+ from nodejs.org (needed for auto-apply)"))

    # CapSolver (optional)
    capsolver = os.environ.get("CAPSOLVER_API_KEY")
    if capsolver:
        results.append(("CapSolver API key", ok_mark, "CAPTCHA solving enabled"))
    else:
        results.append(("CapSolver API key", "[dim]optional[/dim]",
                        "Set CAPSOLVER_API_KEY in .env for CAPTCHA solving"))

    # --- Render results ---
    console.print()
    console.print("[bold]ApplyPilot Doctor[/bold]\n")

    col_w = max(len(r[0]) for r in results) + 2
    for check, status, note in results:
        pad = " " * (col_w - len(check))
        console.print(f"  {check}{pad}{status}  [dim]{note}[/dim]")

    console.print()

    # Tier summary
    from applypilot.config import get_tier, TIER_LABELS
    tier = get_tier()
    console.print(f"[bold]Current tier: Tier {tier} — {TIER_LABELS[tier]}[/bold]")

    if tier == 1:
        console.print("[dim]  → Tier 2 unlocks: scoring, tailoring, cover letters (needs LLM API key)[/dim]")
        console.print("[dim]  → Tier 3 unlocks: auto-apply (needs Chrome + Node.js + Claude Code OR Codex CLI)[/dim]")
    elif tier == 2:
        console.print("[dim]  → Tier 3 unlocks: auto-apply (needs Chrome + Node.js + Claude Code OR Codex CLI)[/dim]")

    console.print()


@app.command()
def review(
    port: int = typer.Option(8111, "--port", "-p", help="HTTP server port."),
    approve_above: Optional[int] = typer.Option(None, "--approve-above", help="Bulk-approve all new/pending jobs with score >= N."),
    reject_below: Optional[int] = typer.Option(None, "--reject-below", help="Bulk-reject all new/pending jobs with score <= N."),
    list_only: bool = typer.Option(False, "--list", help="Print new/pending/approved/rejected counts and exit."),
    populate: bool = typer.Option(False, "--populate", help="Apply auto-rules to scored jobs with NULL review_status."),
) -> None:
    """Review queue: approve/reject jobs before applying.

    Starts a local HTTP dashboard for manual review, or use CLI flags
    for batch operations.
    """
    _bootstrap()

    from applypilot.review import bulk_review, get_review_stats, populate_review_queue

    # --populate: apply auto-rules to all scored jobs that haven't been categorized
    if populate:
        counts = populate_review_queue()
        console.print(
            f"[green]Populated:[/green] {counts['approved']} approved, "
            f"{counts['rejected']} rejected, {counts['pending_review']} pending review"
        )
        return

    # --approve-above: bulk approve by score
    if approve_above is not None:
        count = bulk_review("approve", min_score=approve_above)
        console.print(f"[green]Approved {count} jobs with score >= {approve_above}[/green]")
        return

    # --reject-below: bulk reject by score
    if reject_below is not None:
        count = bulk_review("reject", max_score=reject_below)
        console.print(f"[red]Rejected {count} jobs with score <= {reject_below}[/red]")
        return

    # --list: show counts
    stats = get_review_stats()

    if list_only:
        console.print(f"\n[bold]Review Queue Status[/bold]")
        console.print(f"  [blue]New:[/blue]      {stats['new']}")
        console.print(f"  [yellow]Pending:[/yellow]  {stats['pending_review']}")
        console.print(f"  [green]Approved:[/green] {stats['approved']}")
        console.print(f"  [red]Rejected:[/red] {stats['rejected']}")
        console.print()
        return

    # Default: start the review HTTP server
    console.print(f"\n[bold]Review Dashboard[/bold]")
    console.print(
        f"  New: {stats['new']} | Pending: {stats['pending_review']} | "
        f"Approved: {stats['approved']} | Rejected: {stats['rejected']}"
    )
    console.print(f"  Starting server on [bold]http://localhost:{port}[/bold]")
    console.print(f"  [dim]Ctrl+C to stop[/dim]\n")

    import webbrowser
    from applypilot.review_server import run_server

    webbrowser.open(f"http://localhost:{port}")
    run_server(port=port)


if __name__ == "__main__":
    app()
