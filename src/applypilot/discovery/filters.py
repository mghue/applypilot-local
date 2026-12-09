from __future__ import annotations

import re


# Broader title allowlist derived from the sibling job_finder repo. This keeps
# quant-adjacent naming variants without requiring the exact word "quant" to
# appear in every valid title.
_TITLE_KEYWORDS = (
    "quant",
    "strats",
    "investment engineer",
    "investment associate",
    "smad",
    "qis",
    "financial engineer",
    "derivatives",
    "pricing",
    "algo",
    "systematic",
    "risk model",
    "trader",
)

_RELAXED_FINANCE_TITLE_KEYWORDS = (
    "research",
    "analyst",
    "developer",
    "engineer",
    "portfolio",
    "trader",
    "scientist",
    "modeler",
    "associate",
)

_TITLE_EXCLUSION_RE = re.compile(
    r"\b(?:vice[- ]president|vp|director|manager|head|lead|test|intern(?:ship)?|co[- ]?op)\b",
    re.IGNORECASE,
)

_RECRUITER_BLOCKLIST = (
    "huxley",
    "selby jennings",
    "robert half",
    "robert walters",
    "randstad",
    "hays",
    "michael page",
    "page group",
    "adecco",
    "manpower",
    "kelly services",
    "kforce",
    "insight global",
    "teksystems",
    "aston carter",
    "beacon hill",
    "efc staffing",
    "staffing",
    "recruiting",
    "recruitment",
    "talent acquisition",
    "headhunt",
    "search group",
    "partners in recruitment",
    "recruiting agency",
    "hire",
    "consultants",
    "talent solutions",
    "placement",
    "apex group",
    "mondrian alpha",
    "quest global",
    "phaidon international",
    "gqr global",
    "torc",
    "skillbridge",
    "job juncture",
    "jobs via dice",
    "oliver james",
    "oxford knight",
    "algo capital",
    "recruitics",
    "ec1 partners",
    "dartmouth partners",
    "efinancial",
    "efinancialcareers",
    "barclay simpson",
    "marks sattin",
    "harrington starr",
    "hunter bond",
    "shore capital",
    "non-linear recruitment",
    "quantitative recruitment",
    "acquire me",
    "goliath partners",
    "fionics",
    "alexander chapman",
    "radley james",
    "venture search",
    "tricom technical",
    "evolve group",
    "qenexus",
    "phyton talent",
    "ai people global",
    "storm4",
    "xcede",
    "madison hunt",
    "stabile search",
    "at talent",
    "thurn partners",
    "whitecap search",
    "pelham berkeley",
    "clifyx",
    "fintal partners",
    "the rapid group",
    "knowledge builders",
    "the panther group",
    "atlantic group",
    "dtg finance",
    "jpmorgan",
    "jp morgan",
    "j.p. morgan",
)

_RECRUITER_DESCRIPTION_KEYWORDS = (
    "on behalf of our client",
    "our client is seeking",
    "our client, a",
    "we are recruiting for",
    "working with a leading",
    "partnered with a",
    "retained by",
    "engaged by a",
    "confidential client",
    "undisclosed client",
    "behalf of a client",
)


def title_ok(title: str | None) -> bool:
    """Match configured title cues, falling back to the shipped allowlist."""
    if not title:
        return False
    if _TITLE_EXCLUSION_RE.search(title):
        return False
    lowered = title.lower()
    from applypilot.config import load_search_config
    config = load_search_config()
    keywords = config.get("title_keywords", _TITLE_KEYWORDS)
    return any(keyword.lower() in lowered for keyword in keywords)


def title_ok_finance_relaxed(title: str | None) -> bool:
    """Return True for finance-firm searches using a relaxed title allowlist."""
    if not title:
        return False
    if _TITLE_EXCLUSION_RE.search(title):
        return False
    lowered = title.lower()
    return any(keyword in lowered for keyword in _RELAXED_FINANCE_TITLE_KEYWORDS)


def is_recruiter(company: str | None, description: str | None) -> bool:
    """Return True if the posting looks like a recruiter/intermediary listing."""
    company_lower = (company or "").lower()
    description_lower = (description or "").lower()

    if any(term in company_lower for term in _RECRUITER_BLOCKLIST):
        return True

    if any(phrase in description_lower for phrase in _RECRUITER_DESCRIPTION_KEYWORDS):
        return True

    return False
