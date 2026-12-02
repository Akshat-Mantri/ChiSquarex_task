"""Routing table. Each case mirrors a sample from the assignment or an edge case."""

import pytest

from app.models import Enrichment, Extracted, LeadStatus
from app.route import gibberish_reason, route

AQ, NR, RJ = LeadStatus.AUTO_QUALIFIED, LeadStatus.NEEDS_REVIEW, LeadStatus.REJECTED

BUSINESS_OK = Enrichment(domain_valid=True, website_live=True, website_status_code=200)


def lead(**kw) -> Extracted:
    base = dict(contact_name="Neha", email="neha@freightpulse.com", company_name="FreightPulse",
                company_domain="freightpulse.com", intent="SALES", urgency="HIGH",
                summary="s", confidence_score=0.9)
    return Extracted(**{**base, **kw})


CASES = [
    # (name, extracted, enrichment, llm_ok, expected status, phrase expected in reason)
    ("PS sample 1: FreightPulse", lead(), BUSINESS_OK, True, AQ, "Auto-qualified"),
    ("PS CSV: Northstar Robotics",
     lead(email="aarav@northstar.ai", company_domain="northstar.ai", budget="$12k"), BUSINESS_OK, True, AQ, "SALES"),
    ("PS sample 2: gmail clinic",
     lead(email="doc.rahul99@gmail.com", company_name=None, company_domain=None, confidence_score=0.8),
     Enrichment(domain_valid=True, is_free_email=True), True, NR, "free provider (gmail.com)"),
    ("PS CSV: spam", lead(intent="SPAM", email=None, company_name=None, company_domain=None),
     Enrichment(), True, RJ, "SPAM"),
    ("PS CSV: billing bug", lead(intent="SUPPORT", email=None, company_name=None, company_domain=None),
     Enrichment(), True, NR, "SUPPORT"),
    ("partnership qualifies", lead(intent="PARTNERSHIP"), BUSINESS_OK, True, AQ, "PARTNERSHIP"),
    ("confidence exactly at threshold", lead(confidence_score=0.75), BUSINESS_OK, True, AQ, ">= 0.75"),
    ("low confidence", lead(confidence_score=0.74), BUSINESS_OK, True, NR, "low confidence"),
    ("no email", lead(email=None), BUSINESS_OK, True, NR, "no contact email"),
    ("MX ok, website dead", lead(), Enrichment(domain_valid=True, website_status_code=503), True, AQ, "valid DNS"),
    ("MX failed, website live", lead(), Enrichment(website_live=True, website_status_code=200), True, AQ, "live"),
    ("all enrichment failed", lead(), Enrichment(enrichment_errors=["timeout"]), True, NR, "could not be verified"),
    ("free email + live website still reviewed", lead(email="ceo@gmail.com"),
     Enrichment(domain_valid=True, is_free_email=True, website_live=True), True, NR, "free provider"),
    ("LLM failed", lead(intent="UNKNOWN", confidence_score=0), BUSINESS_OK, False, NR, "extraction failed"),
    ("unknown intent with contact details", lead(intent="UNKNOWN"), BUSINESS_OK, True, NR, "intent is UNKNOWN"),
    ("unknown intent, nothing actionable",
     lead(intent="UNKNOWN", email=None, company_name=None, company_domain=None, contact_name=None),
     Enrichment(), True, RJ, "no actionable"),
]


@pytest.mark.parametrize(("name", "extracted", "enrichment", "llm_ok", "status", "phrase"), CASES,
                         ids=[c[0] for c in CASES])
def test_routing_table(name, extracted, enrichment, llm_ok, status, phrase):
    got_status, reason = route(extracted, enrichment, llm_ok=llm_ok)
    assert got_status == status
    assert phrase in reason


def test_gibberish_rejected_before_anything_else():
    status, reason = route(lead(), BUSINESS_OK, llm_ok=True, gibberish="input contains only 0 letter(s)")
    assert status == RJ and "gibberish" in reason


def test_needs_review_reason_lists_passed_and_failed_checks():
    _, reason = route(lead(email="doc@gmail.com"), Enrichment(domain_valid=True, is_free_email=True), llm_ok=True)
    assert reason.startswith("Needs review: email is from a free provider (gmail.com)")
    assert "passed: SALES intent; confidence 0.90" in reason


@pytest.mark.parametrize("text", ["!!!!!!", "12345 67890", "🙂🙂🙂🙂", "  .. -- ", "$$$ 1 2 3 4 5 6 7 8 9 0 a"])
def test_gibberish_detected(text):
    assert gibberish_reason(text) is not None


@pytest.mark.parametrize("text", [
    "BUY CHEAP FOLLOWERS NOW CLICK HERE!!!",   # spam, but the LLM decides that
    "looking for help with a billing bug on our account, no email attached",
    "हमें अपने क्लिनिक के लिए एक AI एजेंट चाहिए, कीमत बताइए",  # Hindi
    "call me +91 98765 43210 re: pricing",
    "asdfgh",                                     # junk with letters: left to the LLM + rule 4
])
def test_real_or_borderline_text_not_filtered(text):
    assert gibberish_reason(text) is None
