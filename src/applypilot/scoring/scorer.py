"""Job fit scoring: LLM-backed evaluation of candidate-job match quality.

Scores jobs on a 1-10 scale by comparing the user's resume against each
job description. All personal data is loaded at runtime from the user's
profile and resume file.
"""

import logging
import os
import re
import time
from datetime import datetime, timezone

from applypilot.config import RESUME_PATH
from applypilot.database import get_connection, get_jobs_by_stage
from applypilot.llm import get_client
from applypilot.scoring.claude_code import ClaudeCodeLimitError, score_job_with_claude_code
from applypilot.scoring.codex_code import CodexLimitError, score_job_with_codex
from applypilot.scoring.opencode_code import OpenCodeLimitError, score_job_with_opencode

log = logging.getLogger(__name__)


# ── Scoring Prompt ────────────────────────────────────────────────────────

SCORE_PROMPT = """You are a job fit evaluator. Given a candidate's resume and a job description, score how well the candidate fits the role.

SCORING CRITERIA:
- 9-10: Perfect match. Candidate has direct experience in nearly all required skills and qualifications.
- 7-8: Strong match. Candidate has most required skills, minor gaps easily bridged.
- 5-6: Moderate match. Candidate has some relevant skills but missing key requirements.
- 3-4: Weak match. Significant skill gaps, would need substantial ramp-up.
- 1-2: Poor match. Completely different field or experience level.

IMPORTANT FACTORS:
- Weight technical skills heavily (programming languages, frameworks, tools)
- Consider transferable experience (automation, scripting, API work)
- Factor in the candidate's project experience
- Be realistic about experience level vs. job requirements (years of experience, seniority)
- For clearly quantitative roles (quant researcher, quant developer, quant trader, modeler, derivatives pricing, portfolio optimization, risk modeling), weight core quant fit heavily:
  - mathematics, statistics, machine learning, optimization, pricing, risk, portfolio construction, and strong Python/C++/SQL foundations
  - transferable quant experience across asset classes or adjacent quantitative domains
- Do not over-penalize missing niche vendor tools or stack-specific items such as SAS, Bloomberg, Aladdin, Snowflake, Tableau, Gurobi, CPLEX, or similar tools if the core quant fit is otherwise strong
- Do not over-penalize being slightly under an experience threshold when the role is otherwise a strong quantitative match
- Still penalize genuine domain mismatches for non-quant roles, people-management roles, compliance/operations roles, or jobs whose main work is not quantitative despite containing words like quant, pricing, analyst, or strategy

RESPOND IN EXACTLY THIS FORMAT (no other text):
SCORE: [1-10]
KEYWORDS: [comma-separated ATS keywords from the job description that match or could match the candidate]
REASONING: [2-3 sentences explaining the score]"""


def _parse_score_response(response: str) -> dict:
    """Parse the LLM's score response into structured data.

    Args:
        response: Raw LLM response text.

    Returns:
        {"score": int, "keywords": str, "reasoning": str}
    """
    score = 0
    keywords = ""
    reasoning = response

    for line in response.split("\n"):
        line = line.strip()
        if line.startswith("SCORE:"):
            try:
                score = int(re.search(r"\d+", line).group())
                score = max(1, min(10, score))
            except (AttributeError, ValueError):
                score = 0
        elif line.startswith("KEYWORDS:"):
            keywords = line.replace("KEYWORDS:", "").strip()
        elif line.startswith("REASONING:"):
            reasoning = line.replace("REASONING:", "").strip()

    return {"score": score, "keywords": keywords, "reasoning": reasoning}


def score_job(resume_text: str, job: dict) -> dict:
    """Score a single job against the resume.

    Args:
        resume_text: The candidate's full resume text.
        job: Job dict with keys: title, site, location, full_description.

    Returns:
        {"score": int, "keywords": str, "reasoning": str}
    """
    from applypilot.config import load_search_config

    preferences = load_search_config().get("scoring_preferences", "")
    if preferences:
        resume_text = f"{resume_text}\n\nCANDIDATE SEARCH PREFERENCES (not resume facts):\n{preferences}"

    job_text = (
        f"TITLE: {job['title']}\n"
        f"COMPANY: {job['site']}\n"
        f"LOCATION: {job.get('location', 'N/A')}\n\n"
        f"DESCRIPTION:\n{(job.get('full_description') or '')[:6000]}"
    )

    messages = [
        {"role": "system", "content": SCORE_PROMPT},
        {"role": "user", "content": f"RESUME:\n{resume_text}\n\n---\n\nJOB POSTING:\n{job_text}"},
    ]

    backend = os.environ.get("SCORING_BACKEND", "").strip().lower() or "llm"

    try:
        if backend == "claude_code":
            model = os.environ.get("SCORING_MODEL", "haiku").strip() or "haiku"
            return score_job_with_claude_code(resume_text, job, model=model)

        if backend == "codex":
            model = os.environ.get("SCORING_MODEL", "gpt-5.4").strip() or "gpt-5.4"
            return score_job_with_codex(resume_text, job, model=model)

        if backend == "opencode":
            model = os.environ.get("SCORING_MODEL", "opencode-go/deepseek-v4-flash").strip() or "opencode-go/deepseek-v4-flash"
            return score_job_with_opencode(resume_text, job, model=model)

        client = get_client()
        response = client.chat(messages, max_tokens=512, temperature=0.2)
        return _parse_score_response(response)
    except (ClaudeCodeLimitError, CodexLimitError, OpenCodeLimitError):
        raise
    except Exception as e:
        log.error("LLM error scoring job '%s': %s", job.get("title", "?"), e)
        return {"score": 0, "keywords": "", "reasoning": f"LLM error: {e}"}


def run_scoring(limit: int = 0, rescore: bool = False) -> dict:
    """Score unscored jobs that have full descriptions.

    Args:
        limit: Maximum number of jobs to score in this run. 0 drains all pending jobs.
        rescore: If True, re-score all jobs (not just unscored ones).

    Returns:
        {"scored": int, "errors": int, "elapsed": float, "distribution": list}
    """
    resume_text = RESUME_PATH.read_text(encoding="utf-8")
    conn = get_connection()

    backend = os.environ.get("SCORING_BACKEND", "").strip().lower() or "llm"
    default_delay = "1" if backend == "opencode" else "0"
    score_delay = max(0.0, float(os.environ.get("SCORING_DELAY_SECONDS", default_delay) or 0))
    if score_delay:
        log.info("Scoring delay: %.1fs between jobs", score_delay)
    t0 = time.time()
    completed = 0
    errors = 0
    results: list[dict] = []
    passes = 0

    stopped_reason = ""

    while True:
        remaining = max(limit - completed, 0) if limit > 0 else 0
        if limit > 0 and remaining == 0:
            log.info("Scoring limit reached: %d job(s)", limit)
            break

        if rescore:
            if passes > 0:
                break
            query = "SELECT * FROM jobs WHERE full_description IS NOT NULL"
            if remaining > 0:
                query += f" LIMIT {remaining}"
            jobs = conn.execute(query).fetchall()
        else:
            jobs = get_jobs_by_stage(conn=conn, stage="pending_score", limit=remaining)

        if not jobs:
            if completed == 0:
                log.info("No unscored jobs with descriptions found.")
            else:
                log.info("No newly eligible unscored jobs found after %d pass(es).", passes)
            break

        # Convert sqlite3.Row to dicts if needed
        if jobs and not isinstance(jobs[0], dict):
            columns = jobs[0].keys()
            jobs = [dict(zip(columns, row)) for row in jobs]

        passes += 1
        log.info("Scoring pass %d: %d jobs sequentially...", passes, len(jobs))

        for index, job in enumerate(jobs, start=1):
            try:
                result = score_job(resume_text, job)
            except ClaudeCodeLimitError as e:
                stopped_reason = str(e)
                log.error("Claude Code scoring stopped: %s", stopped_reason)
                break
            except CodexLimitError as e:
                stopped_reason = str(e)
                log.error("Codex scoring stopped: %s", stopped_reason)
                break
            except OpenCodeLimitError as e:
                stopped_reason = str(e)
                log.error("OpenCode scoring stopped: %s", stopped_reason)
                break
            result["url"] = job["url"]
            completed += 1

            if result["score"] == 0:
                errors += 1

            results.append(result)

            # Persist each score immediately so progress survives auth expiry,
            # kills, or crashes. Previously this was a single batch write at the
            # end — a 100-min run would lose everything on interruption.
            now = datetime.now(timezone.utc).isoformat()
            conn.execute(
                "UPDATE jobs SET fit_score = ?, score_reasoning = ?, scored_at = ? WHERE url = ?",
                (result["score"], f"{result['keywords']}\n{result['reasoning']}", now, result["url"]),
            )

            conn.commit()

            total_label = str(limit) if limit > 0 else f"pass {passes}"
            log.info(
                "[%d/%s] score=%d  %s",
                completed, total_label, result["score"], job.get("title", "?")[:60],
            )

            if score_delay and index < len(jobs) and (limit <= 0 or completed < limit):
                time.sleep(score_delay)

        if stopped_reason:
            break

    elapsed = time.time() - t0
    log.info("Done: %d scored in %.1fs (%.1f jobs/sec)", len(results), elapsed, len(results) / elapsed if elapsed > 0 else 0)

    # Score distribution
    dist = conn.execute("""
        SELECT fit_score, COUNT(*) FROM jobs
        WHERE fit_score IS NOT NULL
        GROUP BY fit_score ORDER BY fit_score DESC
    """).fetchall()
    distribution = [(row[0], row[1]) for row in dist]

    return {
        "scored": len(results),
        "errors": errors,
        "elapsed": elapsed,
        "distribution": distribution,
        "stopped_reason": stopped_reason,
        "passes": passes,
    }
