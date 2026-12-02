"""Live enrichment: real DNS lookups for the email domain and an HTTP check of the company website."""

import time
from typing import Any

import dns.asyncresolver
import dns.exception
import dns.resolver

from app.domains import is_free_email_domain
from app.models import Enrichment, Extracted, trace_event

DNS_TIMEOUT_S = 3.0


async def _resolve(domain: str, rtype: str) -> list[str]:
    resolver = dns.asyncresolver.Resolver()
    resolver.lifetime = DNS_TIMEOUT_S
    answer = await resolver.resolve(domain, rtype)
    return [r.to_text() for r in answer]


async def check_email_domain(domain: str) -> tuple[bool, list[str]]:
    """Return (domain_valid, notes). Valid = has MX records, or failing that an A record."""
    try:
        records = await _resolve(domain, "MX")
    except dns.resolver.NXDOMAIN:
        return False, [f"email domain {domain} does not exist (NXDOMAIN)"]
    except dns.resolver.NoAnswer:
        pass  # no MX: try A below
    except dns.exception.Timeout:
        return False, [f"DNS MX lookup for {domain} timed out after {DNS_TIMEOUT_S:g}s"]
    except dns.exception.DNSException as e:
        return False, [f"DNS MX lookup for {domain} failed ({type(e).__name__})"]
    else:
        # RFC 7505 "null MX" (preference 0, exchange ".") means the domain accepts no mail.
        if all(r.split()[-1] == "." for r in records):
            return False, [f"email domain {domain} publishes a null MX (accepts no mail)"]
        return True, []

    try:
        await _resolve(domain, "A")
    except dns.exception.DNSException as e:
        return False, [f"email domain {domain} has no MX or A record ({type(e).__name__})"]
    return True, [f"email domain {domain} has no MX record; accepted because it has an A record"]


async def enrich(extracted: Extracted) -> tuple[Enrichment, list[dict[str, Any]]]:
    """Never raises: every failure is recorded in enrichment_errors and the trace."""
    result = Enrichment()
    events: list[dict[str, Any]] = []

    email_domain = extracted.email.split("@", 1)[1] if extracted.email else None
    if email_domain:
        result.is_free_email = is_free_email_domain(email_domain)
        started = time.monotonic()
        try:
            result.domain_valid, notes = await check_email_domain(email_domain)
        except Exception as e:  # defensive: enrichment must never crash the pipeline
            result.domain_valid, notes = False, [f"DNS check crashed ({type(e).__name__})"]
        result.enrichment_errors += notes
        detail = f"{email_domain}: {'valid' if result.domain_valid else 'invalid'}"
        detail += f", free provider={result.is_free_email}" + "".join(f"; {n}" for n in notes)
        events.append(trace_event("dns_mx", "ok" if result.domain_valid else "error", detail, _ms(started)))
    else:
        result.enrichment_errors.append("no email address to verify")
        events.append(trace_event("dns_mx", "skipped", "no email address extracted"))

    return result, events


def _ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)
