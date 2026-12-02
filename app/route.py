"""Deterministic triage. Pure functions: no I/O, no LLM. The LLM only supplies inputs."""

from app.models import Enrichment, Extracted, Intent, LeadStatus

CONFIDENCE_THRESHOLD = 0.75
QUALIFYING_INTENTS = (Intent.SALES, Intent.PARTNERSHIP)


def gibberish_reason(text: str) -> str | None:
    """Cheap pre-LLM filter. Deliberately conservative: only obvious junk is caught here."""
    letters = sum(ch.isalpha() for ch in text)
    visible = sum(not ch.isspace() for ch in text)
    if letters < 3:
        return f"input contains only {letters} letter(s)"
    if letters / visible < 0.15:
        return f"input is mostly symbols or digits ({letters} letters in {visible} characters)"
    return None


def route(
    extracted: Extracted, enrichment: Enrichment, *, llm_ok: bool, gibberish: str | None = None
) -> tuple[LeadStatus, str]:
    e, en = extracted, enrichment

    if gibberish:
        return LeadStatus.REJECTED, f"Rejected: looks like gibberish ({gibberish}); no LLM call was made."
    if not llm_ok:
        return LeadStatus.NEEDS_REVIEW, "Needs review: automatic extraction failed, a human must read the raw text."
    if e.intent == Intent.SPAM:
        return LeadStatus.REJECTED, f"Rejected: classified as SPAM (confidence {e.confidence_score:.2f})."
    if e.intent == Intent.UNKNOWN and not (e.email or e.company_name or e.company_domain):
        return LeadStatus.REJECTED, "Rejected: no actionable business request and no contact or company details."

    passed: list[str] = []
    failed: list[str] = []

    if e.intent in QUALIFYING_INTENTS:
        passed.append(f"{e.intent} intent")
    elif e.intent == Intent.SUPPORT:
        failed.append("SUPPORT request (route to the support team)")
    else:
        failed.append(f"intent is {e.intent}")

    if e.confidence_score >= CONFIDENCE_THRESHOLD:
        passed.append(f"confidence {e.confidence_score:.2f} >= {CONFIDENCE_THRESHOLD}")
    else:
        failed.append(f"low confidence {e.confidence_score:.2f} < {CONFIDENCE_THRESHOLD}")

    if not e.email:
        failed.append("no contact email")
    else:
        domain = e.email.split("@", 1)[1]
        if en.is_free_email:
            failed.append(f"email is from a free provider ({domain})")
        else:
            verified = []
            if en.domain_valid:
                verified.append(f"mail domain {domain} has valid DNS")
            if en.website_live:
                verified.append(f"website is live (HTTP {en.website_status_code})")
            if verified:
                passed.append("business email; " + " and ".join(verified))
            else:
                failed.append(f"business email domain {domain} could not be verified and no live website")

    if not failed:
        return LeadStatus.AUTO_QUALIFIED, "Auto-qualified: " + "; ".join(passed) + "."
    reason = "Needs review: " + "; ".join(failed)
    if passed:
        reason += " (passed: " + "; ".join(passed) + ")"
    return LeadStatus.NEEDS_REVIEW, reason + "."
