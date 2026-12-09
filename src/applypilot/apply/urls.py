"""Application destination helpers shared by apply selection and prompting."""

from urllib.parse import urlparse


def _valid_http_url(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    parsed = urlparse(text)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return None
    return text


def effective_application_url(job: dict) -> str:
    """Return a valid external application URL, falling back to the source URL."""
    return (
        _valid_http_url(job.get("application_url"))
        or _valid_http_url(job.get("url"))
        or str(job.get("application_url") or job.get("url") or "").strip()
    )


def is_linkedin_url(url: object) -> bool:
    """Return whether a URL belongs to LinkedIn."""
    parsed = urlparse(str(url or "").strip())
    host = (parsed.hostname or "").lower()
    return host == "linkedin.com" or host.endswith(".linkedin.com")


def is_direct_linkedin_job(job: dict) -> bool:
    """Return whether the effective application destination is LinkedIn itself."""
    return is_linkedin_url(effective_application_url(job))
