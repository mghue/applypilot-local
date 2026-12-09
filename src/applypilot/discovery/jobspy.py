"""JobSpy-based job discovery: searches Indeed, LinkedIn, Glassdoor, ZipRecruiter.

Uses python-jobspy to scrape multiple job boards, deduplicates results,
parses salary ranges, and stores everything in the ApplyPilot database.

Search queries, locations, and filtering rules are loaded from the user's
search configuration YAML (searches.yaml) rather than being hardcoded.
"""

import hashlib
import logging
import os
import pickle
import re
import sqlite3
import subprocess
import tempfile
import time
import sys
from datetime import datetime, timezone

from applypilot import config
from applypilot.database import get_connection, init_db, normalize_job_url, store_jobs
from applypilot.discovery.filters import is_recruiter, title_ok, title_ok_finance_relaxed

log = logging.getLogger(__name__)


RELAXED_FINANCE_FIRMS = (
    "Citadel", "Millennium", "Point72", "Balyasny", "Schonfeld",
    "Verition", "ExodusPoint", "Eisler Capital", "Magnetar Capital",
    "Paloma Partners", "Boothbay", "Cubist Systematic",
    "Two Sigma", "D.E. Shaw", "Renaissance Technologies", "AQR",
    "Bridgewater", "Man Group", "Man AHL", "Man Numeric",
    "Winton", "WorldQuant", "Graham Capital", "PDT Partners",
    "Trexquant", "Squarepoint", "Marshall Wace", "Capula",
    "Brevan Howard", "Capital Fund Management", "Aspect Capital",
    "Quadrature Capital", "Acadian Asset Management", "PanAgora",
    "Arrowstreet Capital", "Intech", "GMO", "Convexity Capital",
    "Tudor Investment", "Symmetry Peak", "Delmar Nord",
    "Numerai", "AlphaSimplex", "Light Arc Capital",
    "Jane Street", "Jump Trading", "Tower Research", "DRW",
    "Optiver", "IMC Trading", "Hudson River Trading", "Virtu",
    "Susquehanna", "SIG ", "Wolverine Trading", "Belvedere Trading",
    "GTS", "Akuna Capital", "Five Rings", "Old Mission Capital",
    "XTX Markets", "Flow Traders", "Citadel Securities",
    "QuantLab", "Headlands Technologies",
    "BlackRock", "Vanguard", "Fidelity", "PIMCO", "PGIM",
    "State Street", "Invesco", "Neuberger Berman",
    "Lord Abbett", "Janus Henderson", "Wealthfront",
    "Dimensional Fund", "Kayne Anderson",
    "Amber Group", "Kronos Research", "Wintermute",
    "Cumberland DRW",
)

RELAXED_FINANCE_RESULTS_PER_SITE = 50

RELAXED_FINANCE_FIRM_ALIASES = {
    "SIG ": ("susquehanna",),
    "Cumberland DRW": ("drw", "cumberland"),
    "D.E. Shaw": ("de shaw", "deshaw"),
    "Bridgewater": ("bridgewater associates",),
    "Man AHL": ("man group",),
    "Man Numeric": ("man group",),
    "Citadel Securities": ("citadel securities",),
}

_US_ACCEPT_PATTERNS = {"united states", "us", "u.s.", "usa", "u.s.a."}
_US_STATE_ABBREVIATIONS = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA",
    "HI", "ID", "IL", "IN", "IA", "KS", "KY", "LA", "ME", "MD",
    "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ",
    "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI", "SC",
    "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY",
    "DC",
}
_US_STATE_TOKEN_RE = re.compile(
    r"(?:^|[,\s])(" + "|".join(sorted(_US_STATE_ABBREVIATIONS)) + r")(?:$|[,\s])",
    re.IGNORECASE,
)


# -- Proxy parsing -----------------------------------------------------------

def parse_proxy(proxy_str: str) -> dict:
    """Parse host:port:user:pass into components."""
    parts = proxy_str.split(":")
    if len(parts) == 4:
        host, port, user, passwd = parts
        return {
            "host": host,
            "port": port,
            "user": user,
            "pass": passwd,
            "jobspy": f"{user}:{passwd}@{host}:{port}",
            "playwright": {
                "server": f"http://{host}:{port}",
                "username": user,
                "password": passwd,
            },
        }
    elif len(parts) == 2:
        host, port = parts
        return {
            "host": host,
            "port": port,
            "user": None,
            "pass": None,
            "jobspy": f"{host}:{port}",
            "playwright": {"server": f"http://{host}:{port}"},
        }
    else:
        raise ValueError(
            f"Proxy format not recognized: {proxy_str}. "
            f"Expected: host:port:user:pass or host:port"
        )


# -- Retry wrapper -----------------------------------------------------------

class JobSpyScrapeTimeout(TimeoutError):
    """Raised when a JobSpy scrape does not return before the hard timeout."""


def _scrape_once_with_timeout(kwargs: dict, timeout_seconds: int | float):
    """Call scrape_jobs once, terminating the child process if it wedges."""
    in_fd, input_path = tempfile.mkstemp(prefix="applypilot-jobspy-in-", suffix=".pkl")
    out_fd, result_path = tempfile.mkstemp(prefix="applypilot-jobspy-out-", suffix=".pkl")
    os.close(in_fd)
    os.close(out_fd)
    try:
        with open(input_path, "wb") as f:
            pickle.dump(kwargs, f, protocol=pickle.HIGHEST_PROTOCOL)

        proc = subprocess.Popen(
            [sys.executable, "-m", "applypilot.discovery.jobspy_worker", input_path, result_path],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            stdout, stderr = proc.communicate(timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                stdout, stderr = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                stdout, stderr = proc.communicate(timeout=5)
            raise JobSpyScrapeTimeout(f"JobSpy scrape timed out after {timeout_seconds}s")

        if proc.returncode != 0:
            details = (stderr or stdout or "").strip()
            raise RuntimeError(f"JobSpy scrape process exited with code {proc.returncode}: {details}")

        with open(result_path, "rb") as f:
            message = pickle.load(f)

        status = message[0]
        if status == "ok":
            return message[1]

        _, exc_repr, tb = message
        raise RuntimeError(f"{exc_repr}\n{tb}")
    finally:
        for path in (input_path, result_path):
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass


def _scrape_with_timeout_and_retry(
    kwargs: dict,
    *,
    max_retries: int = config.DEFAULTS["jobspy_max_retries"],
    backoff: float = config.DEFAULTS["jobspy_retry_backoff_seconds"],
    timeout_seconds: int | float = config.DEFAULTS["jobspy_timeout_seconds"],
    label: str = "JobSpy scrape",
):
    """Call scrape_jobs with hard timeout and retry on transient failures."""
    for attempt in range(max_retries + 1):
        attempt_num = attempt + 1
        total_attempts = max_retries + 1
        try:
            return _scrape_once_with_timeout(kwargs, timeout_seconds)
        except JobSpyScrapeTimeout as e:
            if attempt < max_retries:
                wait = backoff * attempt_num
                log.warning(
                    "Timeout: %s attempt %d/%d after %ss; retrying in %.0fs",
                    label, attempt_num, total_attempts, timeout_seconds, wait,
                )
                time.sleep(wait)
            else:
                log.error(
                    "Timeout: %s attempt %d/%d after %ss; giving up",
                    label, attempt_num, total_attempts, timeout_seconds,
                )
                raise e
        except Exception as e:
            err = str(e).lower()
            transient = any(k in err for k in ("timeout", "429", "proxy", "connection", "reset", "refused"))
            if transient and attempt < max_retries:
                wait = backoff * attempt_num
                log.warning(
                    "Retry: %s attempt %d/%d failed in transient way; retrying in %.0fs: %s",
                    label, attempt_num, total_attempts, wait, e,
                )
                time.sleep(wait)
            else:
                raise


def _normalize_company_text(value: str | None) -> str:
    if not value:
        return ""
    return re.sub(r"[^a-z0-9]+", " ", str(value).lower()).strip()


def _finance_firm_company_match(
    target_firm: str,
    company: str | None,
    company_url: str | None,
    company_url_direct: str | None,
) -> bool:
    """Require relaxed finance rows to belong to the searched firm or a known alias."""
    haystacks = tuple(
        text for text in (
            _normalize_company_text(company),
            _normalize_company_text(company_url),
            _normalize_company_text(company_url_direct),
        )
        if text
    )
    if not haystacks:
        return False

    aliases = {_normalize_company_text(target_firm)}
    aliases.update(_normalize_company_text(alias) for alias in RELAXED_FINANCE_FIRM_ALIASES.get(target_firm, ()))

    return any(alias and alias in haystack for alias in aliases for haystack in haystacks)


# -- Location filtering ------------------------------------------------------

def _load_location_config(search_cfg: dict) -> tuple[list[str], list[str]]:
    """Extract accept/reject location lists from search config.

    Falls back to sensible defaults if not defined in the YAML.
    """
    accept = search_cfg.get("location_accept", [])
    reject = search_cfg.get("location_reject_non_remote", [])
    return accept, reject


def _accepts_us_locations(accept: list[str]) -> bool:
    return any(a.strip().lower() in _US_ACCEPT_PATTERNS for a in accept)


def _is_us_location(location: str) -> bool:
    loc = location.lower()
    if "united states" in loc:
        return True
    if re.search(r"\bu\.?s\.?a\.?\b", loc) or re.search(r"\bu\.?s\.?\b", loc):
        return True
    return bool(_US_STATE_TOKEN_RE.search(location))


def _location_ok(location: str | None, accept: list[str], reject: list[str]) -> bool:
    """Check if a job location passes the user's location filter.

    Remote jobs are always accepted. Non-remote jobs must match an accept
    pattern and not match a reject pattern.
    """
    if not location:
        return True  # unknown location -- keep it, let scorer decide

    loc = location.lower()

    # Remote jobs always OK
    if any(r in loc for r in ("remote", "anywhere", "work from home", "wfh", "distributed")):
        return True

    # Reject non-remote matches
    for r in reject:
        if r.lower() in loc:
            return False

    if _accepts_us_locations(accept) and _is_us_location(location):
        return True

    # Accept matches
    for a in accept:
        needle = a.strip().lower()
        if needle in _US_ACCEPT_PATTERNS:
            continue
        if needle in loc:
            return True

    # No match -- reject unknown
    return False


# -- DB storage (JobSpy DataFrame -> SQLite) ---------------------------------

# Gig/contractor platform signals in descriptions — skip these at discovery
# time so they never enter the scoring or apply pipeline.
_GIG_SIGNALS: tuple[str, ...] = (
    "dataannotation",
    "join the dataannotation team",
    "train ai models",
    "data labeling",
    "set your rate",
    "set your own schedule",
    "contractor marketplace",
    "paid hourly starting at $40",
    "paid hourly starting at $50",
)


def _is_gig_posting(description: str | None) -> bool:
    """Return True if the description matches known gig/contractor platforms."""
    if not description:
        return False
    lower = description.lower()
    return any(signal in lower for signal in _GIG_SIGNALS)


def store_jobspy_results(
    conn: sqlite3.Connection,
    df,
    source_label: str,
    title_matcher=title_ok,
    title_filter_label: str = "title allowlist",
    company_matcher=None,
    company_filter_label: str = "company mismatch",
) -> tuple[int, int]:
    """Store JobSpy DataFrame results into the DB. Returns (new, existing)."""
    now = datetime.now(timezone.utc).isoformat()
    new = 0
    existing = 0
    filtered_title = 0
    filtered_recruiter = 0
    filtered_company = 0
    filtered_gig = 0
    filtered_dupe_desc = 0

    # Track description hashes within this batch AND check existing DB
    # to avoid inserting duplicate-description jobs under different URLs.
    seen_desc_hashes: set[str] = set()
    existing_hashes_rows = conn.execute(
        "SELECT DISTINCT substr(full_description, 1, 500) FROM jobs "
        "WHERE full_description IS NOT NULL LIMIT 50000"
    ).fetchall()
    existing_desc_prefixes: set[str] = {r[0] for r in existing_hashes_rows if r[0]}

    for _, row in df.iterrows():
        url = normalize_job_url(str(row.get("job_url", "")))
        if not url or url == "nan":
            continue

        title = str(row.get("title", "")) if str(row.get("title", "")) != "nan" else None
        if not title_matcher(title):
            filtered_title += 1
            continue
        company = str(row.get("company", "")) if str(row.get("company", "")) != "nan" else None
        company_url = str(row.get("company_url", "")) if str(row.get("company_url", "")) != "nan" else None
        company_url_direct = str(row.get("company_url_direct", "")) if str(row.get("company_url_direct", "")) != "nan" else None
        if company_matcher and not company_matcher(company, company_url, company_url_direct):
            filtered_company += 1
            continue
        description = str(row.get("description", "")) if str(row.get("description", "")) != "nan" else None
        if is_recruiter(company, description):
            filtered_recruiter += 1
            continue
        location_str = str(row.get("location", "")) if str(row.get("location", "")) != "nan" else None

        # Build salary string from min/max
        salary = None
        min_amt = row.get("min_amount")
        max_amt = row.get("max_amount")
        interval = str(row.get("interval", "")) if str(row.get("interval", "")) != "nan" else ""
        currency = str(row.get("currency", "")) if str(row.get("currency", "")) != "nan" else ""
        if min_amt and str(min_amt) != "nan":
            if max_amt and str(max_amt) != "nan":
                salary = f"{currency}{int(float(min_amt)):,}-{currency}{int(float(max_amt)):,}"
            else:
                salary = f"{currency}{int(float(min_amt)):,}"
            if interval:
                salary += f"/{interval}"

        site_name = str(row.get("site", source_label))
        is_remote = row.get("is_remote", False)

        site_label = f"{site_name}"
        if is_remote:
            location_str = f"{location_str} (Remote)" if location_str else "Remote"

        strategy = "jobspy"

        # If JobSpy gave us a full description, promote it directly
        full_description = None
        detail_scraped_at = None
        if description and len(description) > 200:
            full_description = description
            detail_scraped_at = now

        # Extract apply URL if JobSpy provided it
        apply_url = str(row.get("job_url_direct", "")) if str(row.get("job_url_direct", "")) != "nan" else None
        apply_url = normalize_job_url(apply_url)

        # Date the job was posted (from the job board, not when we discovered it)
        date_posted_raw = row.get("date_posted")
        date_posted = str(date_posted_raw) if date_posted_raw is not None and str(date_posted_raw) != "nan" else None

        # Skip known gig/contractor platform postings
        if _is_gig_posting(description):
            filtered_gig += 1
            continue

        # Deduplicate by description prefix — if the same description was
        # already stored (under a different URL), skip this duplicate.
        if full_description:
            desc_prefix = full_description[:500]
            if desc_prefix in seen_desc_hashes or desc_prefix in existing_desc_prefixes:
                filtered_dupe_desc += 1
                continue
            seen_desc_hashes.add(desc_prefix)

        try:
            conn.execute(
                "INSERT INTO jobs (url, title, salary, description, location, site, strategy, discovered_at, "
                "full_description, application_url, detail_scraped_at, date_posted) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (url, title, salary, description, location_str, site_label, strategy, now,
                 full_description, apply_url, detail_scraped_at, date_posted),
            )
            new += 1
        except sqlite3.IntegrityError:
            existing += 1

    if filtered_title:
        log.info("Filtered %d jobs (%s)", filtered_title, title_filter_label)
    if filtered_company:
        log.info("Filtered %d jobs (%s)", filtered_company, company_filter_label)
    if filtered_recruiter:
        log.info("Filtered %d jobs (recruiter/intermediary)", filtered_recruiter)
    if filtered_gig:
        log.info("Filtered %d jobs (gig/contractor platform)", filtered_gig)
    if filtered_dupe_desc:
        log.info("Filtered %d jobs (duplicate description)", filtered_dupe_desc)
    conn.commit()
    return new, existing


# -- Single search execution -------------------------------------------------

def _run_one_search(
    search: dict,
    sites: list[str],
    results_per_site: int,
    hours_old: int,
    proxy_config: dict | None,
    defaults: dict,
    max_retries: int,
    accept_locs: list[str],
    reject_locs: list[str],
    glassdoor_map: dict,
    title_matcher=title_ok,
    title_filter_label: str = "title allowlist",
    company_matcher=None,
    company_filter_label: str = "company mismatch",
) -> dict:
    """Run a single search query and store results in DB."""
    s = search
    label = f"\"{s['query']}\" in {s['location']} {'(remote)' if s.get('remote') else ''}"
    if "tier" in s:
        label += f" [tier {s['tier']}]"

    # Split sites: Glassdoor needs simplified location, others use original
    gd_location = glassdoor_map.get(s["location"], s["location"].split(",")[0])
    has_glassdoor = "glassdoor" in sites
    other_sites = [si for si in sites if si != "glassdoor"]

    all_dfs = []
    last_error = None

    # Run each non-Glassdoor board independently so one stuck board cannot
    # prevent successful boards for the same query from being stored.
    for site in other_sites:
        country_indeed = s.get("country_indeed") or defaults.get("country_indeed", "usa")
        kwargs = {
            "site_name": [site],
            "search_term": s["query"],
            "location": s["location"],
            "results_wanted": results_per_site,
            "hours_old": hours_old,
            "job_type": "fulltime",
            "description_format": "markdown",
            "country_indeed": country_indeed,
            "verbose": 0,
        }
        if s.get("remote"):
            kwargs["is_remote"] = True
        if proxy_config:
            kwargs["proxies"] = [proxy_config["jobspy"]]
        if site == "linkedin":
            kwargs["linkedin_fetch_description"] = defaults.get(
                "linkedin_fetch_description",
                config.DEFAULTS["linkedin_fetch_description"],
            )
        scrape_label = f"{site} {s['query']} {s['location']}"
        try:
            df = _scrape_with_timeout_and_retry(
                kwargs,
                max_retries=max_retries,
                backoff=defaults.get(
                    "jobspy_retry_backoff_seconds",
                    config.DEFAULTS["jobspy_retry_backoff_seconds"],
                ),
                timeout_seconds=defaults.get(
                    "jobspy_timeout_seconds",
                    config.DEFAULTS["jobspy_timeout_seconds"],
                ),
                label=scrape_label,
            )
            all_dfs.append(df)
        except Exception as e:
            last_error = e
            log.error("[%s] (%s): %s", label, site, e)

    # Run Glassdoor separately with simplified location
    if has_glassdoor:
        gd_kwargs = {
            "site_name": ["glassdoor"],
            "search_term": s["query"],
            "location": gd_location,
            "results_wanted": results_per_site,
            "hours_old": hours_old,
            "job_type": "fulltime",
            "description_format": "markdown",
            "country_indeed": s.get("country_indeed") or defaults.get("country_indeed", "usa"),
            "verbose": 0,
        }
        if s.get("remote"):
            gd_kwargs["is_remote"] = True
        if proxy_config:
            gd_kwargs["proxies"] = [proxy_config["jobspy"]]
        try:
            gd_df = _scrape_with_timeout_and_retry(
                gd_kwargs,
                max_retries=max_retries,
                backoff=defaults.get(
                    "jobspy_retry_backoff_seconds",
                    config.DEFAULTS["jobspy_retry_backoff_seconds"],
                ),
                timeout_seconds=defaults.get(
                    "jobspy_timeout_seconds",
                    config.DEFAULTS["jobspy_timeout_seconds"],
                ),
                label=f"glassdoor {s['query']} {gd_location}",
            )
            all_dfs.append(gd_df)
        except Exception as e:
            last_error = e
            log.error("[%s] (glassdoor): %s", label, e)

    if not all_dfs:
        log.error("[%s]: all sites failed", label)
        return {
            "new": 0,
            "existing": 0,
            "errors": 1,
            "filtered": 0,
            "total": 0,
            "label": label,
            "error": str(last_error),
        }

    import pandas as pd
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", FutureWarning)
        df = pd.concat(all_dfs, ignore_index=True) if len(all_dfs) > 1 else all_dfs[0]

    if len(df) == 0:
        log.info("[%s] 0 results", label)
        return {"new": 0, "existing": 0, "errors": 0, "filtered": 0, "total": 0, "label": label}

    # Filter by location before storing
    before = len(df)
    df = df[df.apply(lambda row: _location_ok(
        str(row.get("location", "")) if str(row.get("location", "")) != "nan" else None,
        accept_locs, reject_locs,
    ), axis=1)]
    filtered = before - len(df)

    conn = get_connection()
    new, existing = store_jobspy_results(
        conn,
        df,
        s["query"],
        title_matcher=title_matcher,
        title_filter_label=title_filter_label,
        company_matcher=company_matcher,
        company_filter_label=company_filter_label,
    )

    msg = f"[{label}] {before} results -> {new} new, {existing} dupes"
    if filtered:
        msg += f", {filtered} filtered (location)"
    log.info(msg)

    return {"new": new, "existing": existing, "errors": 0, "filtered": filtered, "total": before, "label": label}


# -- Single query search -----------------------------------------------------

def search_jobs(
    query: str,
    location: str,
    sites: list[str] | None = None,
    remote_only: bool = False,
    results_per_site: int = 50,
    hours_old: int = 72,
    proxy: str | None = None,
    country_indeed: str = "usa",
) -> dict:
    """Run a single job search via JobSpy and store results in DB."""
    if sites is None:
        sites = ["indeed", "linkedin", "zip_recruiter"]

    proxy_config = parse_proxy(proxy) if proxy else None

    log.info("Search: \"%s\" in %s | sites=%s | remote=%s", query, location, sites, remote_only)

    all_dfs = []
    for site in sites:
        kwargs = {
            "site_name": [site],
            "search_term": query,
            "location": location,
            "results_wanted": results_per_site,
            "hours_old": hours_old,
            "job_type": "fulltime",
            "description_format": "markdown",
            "country_indeed": country_indeed,
            "verbose": 2,
        }

        if remote_only:
            kwargs["is_remote"] = True

        if proxy_config:
            kwargs["proxies"] = [proxy_config["jobspy"]]

        if site == "linkedin":
            kwargs["linkedin_fetch_description"] = config.DEFAULTS["linkedin_fetch_description"]

        try:
            all_dfs.append(
                _scrape_with_timeout_and_retry(
                    kwargs,
                    max_retries=config.DEFAULTS["jobspy_max_retries"],
                    backoff=config.DEFAULTS["jobspy_retry_backoff_seconds"],
                    timeout_seconds=config.DEFAULTS["jobspy_timeout_seconds"],
                    label=f"{site} {query} {location}",
                )
            )
        except Exception as e:
            last_error = e
            log.error("JobSpy search failed for %s: %s", site, e)

    if not all_dfs:
        return {"error": str(last_error), "total": 0, "new": 0, "existing": 0}

    import pandas as pd
    df = pd.concat(all_dfs, ignore_index=True) if len(all_dfs) > 1 else all_dfs[0]

    total = len(df)
    log.info("JobSpy returned %d results", total)

    if total == 0:
        return {"total": 0, "new": 0, "existing": 0}

    if "site" in df.columns:
        site_counts = df["site"].value_counts()
        for site, count in site_counts.items():
            log.info("  %s: %d", site, count)

    conn = init_db()
    new, existing = store_jobspy_results(conn, df, query)
    log.info("Stored: %d new, %d already in DB", new, existing)

    db_total = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
    pending = conn.execute("SELECT COUNT(*) FROM jobs WHERE detail_scraped_at IS NULL").fetchone()[0]
    log.info("DB total: %d jobs, %d pending detail scrape", db_total, pending)

    return {"total": total, "new": new, "existing": existing}


# -- Full crawl (all queries x all locations) --------------------------------

def _full_crawl(
    search_cfg: dict,
    tiers: list[int] | None = None,
    locations: list[str] | None = None,
    sites: list[str] | None = None,
    results_per_site: int = 100,
    hours_old: int = 72,
    proxy: str | None = None,
    max_retries: int = 2,
) -> dict:
    """Run all search queries from search config across all locations."""
    if sites is None:
        sites = ["indeed", "linkedin", "zip_recruiter"]

    # Build search combinations from config
    queries = search_cfg.get("queries", [])
    locs = search_cfg.get("locations", [])
    defaults = search_cfg.get("defaults", {})
    glassdoor_map = search_cfg.get("glassdoor_location_map", {})
    accept_locs, reject_locs = _load_location_config(search_cfg)

    if tiers:
        queries = [q for q in queries if q.get("tier") in tiers]
    if locations:
        locs = [loc for loc in locs if loc.get("label") in locations]

    searches = []
    for q in queries:
        for loc in locs:
            searches.append({
                "query": q["query"],
                "location": loc["location"],
                "remote": loc.get("remote", False),
                "tier": q.get("tier", 0),
                "country_indeed": loc.get("country_indeed"),
            })

    proxy_config = parse_proxy(proxy) if proxy else None

    log.info("Full crawl: %d search combinations", len(searches))
    log.info("Sites: %s | Results/site: %d | Hours old: %d",
             ", ".join(sites), results_per_site, hours_old)

    # Ensure DB schema is ready
    init_db()

    total_new = 0
    total_existing = 0
    total_errors = 0
    completed = 0

    for s in searches:
        result = _run_one_search(
            s, sites, results_per_site, hours_old,
            proxy_config, defaults, max_retries,
            accept_locs, reject_locs, glassdoor_map,
        )
        completed += 1
        total_new += result["new"]
        total_existing += result["existing"]
        total_errors += result["errors"]

        if completed % 5 == 0 or completed == len(searches):
            log.info("Progress: %d/%d queries done (%d new, %d dupes, %d errors)",
                     completed, len(searches), total_new, total_existing, total_errors)

    finance_searches = []
    for firm in (RELAXED_FINANCE_FIRMS if search_cfg.get("include_finance_firms", True) else []):
        for loc in locs:
            finance_searches.append({
                "query": firm,
                "location": loc["location"],
                "remote": loc.get("remote", False),
                "country_indeed": loc.get("country_indeed"),
            })

    if finance_searches:
        log.info("Relaxed finance firm crawl: %d firm/location combinations", len(finance_searches))
        finance_completed = 0
        finance_results_per_site = min(results_per_site, RELAXED_FINANCE_RESULTS_PER_SITE)

        for s in finance_searches:
            result = _run_one_search(
                s, sites, finance_results_per_site, hours_old,
                proxy_config, defaults, max_retries,
                accept_locs, reject_locs, glassdoor_map,
                title_matcher=title_ok_finance_relaxed,
                title_filter_label="relaxed finance title allowlist",
                company_matcher=lambda company, company_url, company_url_direct, firm=s["query"]: (
                    _finance_firm_company_match(firm, company, company_url, company_url_direct)
                ),
                company_filter_label="relaxed finance firm mismatch",
            )
            finance_completed += 1
            total_new += result["new"]
            total_existing += result["existing"]
            total_errors += result["errors"]

            if finance_completed % 10 == 0 or finance_completed == len(finance_searches):
                log.info(
                    "Finance progress: %d/%d firm searches done (%d new, %d dupes, %d errors)",
                    finance_completed, len(finance_searches), total_new, total_existing, total_errors
                )

    # Final stats
    conn = get_connection()
    db_total = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]

    log.info("Full crawl complete: %d new | %d dupes | %d errors | %d total in DB",
             total_new, total_existing, total_errors, db_total)

    return {
        "new": total_new,
        "existing": total_existing,
        "errors": total_errors,
        "db_total": db_total,
        "queries": len(searches) + len(finance_searches),
    }


# -- Public entry point ------------------------------------------------------

def run_discovery(cfg: dict | None = None) -> dict:
    """Main entry point for JobSpy-based job discovery.

    Loads search queries and locations from the user's search config YAML,
    then runs a full crawl across all configured job boards.

    Args:
        cfg: Override the search configuration dict. If None, loads from
             the user's searches.yaml file.

    Returns:
        Dict with stats: new, existing, errors, db_total, queries.
    """
    if cfg is None:
        cfg = config.load_search_config()

    if not cfg:
        log.warning("No search configuration found. Run `applypilot init` to create one.")
        return {"new": 0, "existing": 0, "errors": 0, "db_total": 0, "queries": 0}

    proxy = cfg.get("proxy")
    sites = cfg.get("sites")
    results_per_site = cfg.get("defaults", {}).get("results_per_site", 100)
    hours_old = cfg.get("defaults", {}).get("hours_old", 72)
    max_retries = cfg.get("defaults", {}).get("jobspy_max_retries", config.DEFAULTS["jobspy_max_retries"])
    tiers = cfg.get("tiers")
    locations = cfg.get("location_labels")

    return _full_crawl(
        search_cfg=cfg,
        tiers=tiers,
        locations=locations,
        sites=sites,
        results_per_site=results_per_site,
        hours_old=hours_old,
        proxy=proxy,
        max_retries=max_retries,
    )
