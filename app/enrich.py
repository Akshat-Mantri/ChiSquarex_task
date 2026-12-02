"""Live enrichment: real DNS lookups for the email domain and an HTTP check of the company website."""

import asyncio
import html
import ipaddress
import re
import socket
import time
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urljoin, urlsplit

import dns.asyncresolver
import dns.exception
import dns.resolver
import httpx

from app.domains import is_free_email_domain
from app.models import Enrichment, Extracted, trace_event

DNS_TIMEOUT_S = 3.0
WEBSITE_TIMEOUT_S = 5.0
MAX_REDIRECTS = 3
MAX_BODY_BYTES = 512 * 1024
USER_AGENT = "Mozilla/5.0 (compatible; LeadTriageBot/1.0)"
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
CACHE_TTL_S = 300
CACHE_MAX_ENTRIES = 1000

# (check, domain) -> (expires_at, result). Process-local; failures are cached too so a batch
# with 20 rows from one dead domain doesn't hit it 20 times.
_cache: dict[tuple[str, str], tuple[float, Any]] = {}


async def _cached(check: str, domain: str, fn: Callable[[str], Awaitable[Any]]) -> tuple[Any, bool]:
    """Return (result, was_cached)."""
    key = (check, domain)
    hit = _cache.get(key)
    if hit and hit[0] > time.monotonic():
        return hit[1], True
    result = await fn(domain)
    if len(_cache) >= CACHE_MAX_ENTRIES:
        _cache.pop(next(iter(_cache)))  # drop the oldest insertion
    _cache[key] = (time.monotonic() + CACHE_TTL_S, result)
    return result, False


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


class UnsafeURLError(ValueError):
    """The URL points somewhere we must not fetch (SSRF guard)."""


async def _resolve_host(host: str, port: int) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [info[4][0] for info in infos]


async def assert_public_url(url: str) -> None:
    """Raise UnsafeURLError unless url is http(s) on 80/443 and every resolved IP is public."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise UnsafeURLError(f"scheme {parts.scheme or '(none)'!r} not allowed")
    if parts.username or parts.password:
        raise UnsafeURLError("credentials in URL not allowed")
    try:
        port = parts.port
    except ValueError:
        raise UnsafeURLError("invalid port") from None
    if port not in (None, 80, 443):
        raise UnsafeURLError(f"port {port} not allowed")
    host = parts.hostname
    if not host:
        raise UnsafeURLError("missing hostname")

    try:
        addresses = await _resolve_host(host, port or (443 if parts.scheme == "https" else 80))
    except OSError:
        raise UnsafeURLError(f"{host} does not resolve") from None
    for addr in addresses:
        ip = ipaddress.ip_address(addr.split("%", 1)[0])  # drop IPv6 zone id
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if not ip.is_global or ip.is_multicast:
            raise UnsafeURLError(f"{host} resolves to non-public address {ip}")


async def _get_following_redirects(client: httpx.AsyncClient, url: str) -> tuple[int, str | None, str]:
    """GET url, following up to MAX_REDIRECTS redirects and re-checking each hop."""
    for _ in range(MAX_REDIRECTS + 1):
        await assert_public_url(url)
        async with client.stream("GET", url) as resp:
            if resp.is_redirect:
                url = urljoin(url, resp.headers["location"])
                continue
            body = b""
            async for chunk in resp.aiter_bytes():
                body += chunk
                if len(body) >= MAX_BODY_BYTES:
                    break
            return resp.status_code, extract_title(body.decode(resp.encoding or "utf-8", "replace")), url
    raise UnsafeURLError(f"more than {MAX_REDIRECTS} redirects")


def extract_title(page: str) -> str | None:
    match = _TITLE_RE.search(page)
    if not match:
        return None
    title = " ".join(html.unescape(match.group(1)).split())
    return title[:200] or None


async def check_website(domain: str) -> tuple[int | None, str | None, list[str]]:
    """Return (final status code, page title, notes). Strict overall timeout, never raises."""
    notes: list[str] = []
    try:
        async with asyncio.timeout(WEBSITE_TIMEOUT_S), httpx.AsyncClient(
            follow_redirects=False, timeout=WEBSITE_TIMEOUT_S, trust_env=False,
            headers={"User-Agent": USER_AGENT},
        ) as client:
            try:
                status, title, _ = await _get_following_redirects(client, f"https://{domain}/")
            except httpx.ConnectError as e:  # includes TLS failures; try plain http once
                notes.append(f"https://{domain} failed ({type(e).__name__}); tried http")
                status, title, _ = await _get_following_redirects(client, f"http://{domain}/")
    except TimeoutError:
        return None, None, [*notes, f"website {domain} timed out after {WEBSITE_TIMEOUT_S:g}s"]
    except UnsafeURLError as e:
        return None, None, [*notes, f"website {domain} not fetched: {e}"]
    except httpx.HTTPError as e:
        return None, None, [*notes, f"website {domain} unreachable ({type(e).__name__})"]

    if status in (401, 403):
        notes.append(f"website {domain} reachable but blocked our check (HTTP {status})")
    elif not 200 <= status < 400:
        notes.append(f"website {domain} returned HTTP {status}")
    return status, title, notes


async def enrich(extracted: Extracted) -> tuple[Enrichment, list[dict[str, Any]]]:
    """Never raises: every failure is recorded in enrichment_errors and the trace."""
    result = Enrichment()
    events: list[dict[str, Any]] = []

    email_domain = extracted.email.split("@", 1)[1] if extracted.email else None
    if email_domain:
        result.is_free_email = is_free_email_domain(email_domain)
        started = time.monotonic()
        cached = False
        try:
            (result.domain_valid, notes), cached = await _cached("mx", email_domain, check_email_domain)
        except Exception as e:  # defensive: enrichment must never crash the pipeline
            result.domain_valid, notes = False, [f"DNS check crashed ({type(e).__name__})"]
        result.enrichment_errors += notes
        detail = f"{email_domain}: {'valid' if result.domain_valid else 'invalid'}" + (" (cached)" if cached else "")
        detail += f", free provider={result.is_free_email}" + "".join(f"; {n}" for n in notes)
        events.append(trace_event("dns_mx", "ok" if result.domain_valid else "error", detail, _ms(started)))
    else:
        result.enrichment_errors.append("no email address to verify")
        events.append(trace_event("dns_mx", "skipped", "no email address extracted"))

    # Website: the company domain, or failing that a business (non-free) email domain.
    site = extracted.company_domain or (email_domain if email_domain and not result.is_free_email else None)
    if site:
        started = time.monotonic()
        cached = False
        try:
            (status, title, notes), cached = await _cached("website", site, check_website)
        except Exception as e:  # defensive, as above
            status, title, notes = None, None, [f"website check crashed ({type(e).__name__})"]
        result.website_status_code, result.website_title = status, title
        result.website_live = status is not None and 200 <= status < 400
        result.enrichment_errors += notes
        detail = (f"{site}: HTTP {status}" + (" (cached)" if cached else "")
                  + (f", title {title!r}" if title else "") + "".join(f"; {n}" for n in notes))
        events.append(trace_event("website", "ok" if result.website_live else "error", detail, _ms(started)))
    else:
        result.enrichment_errors.append("no company domain to check")
        events.append(trace_event("website", "skipped", "no company domain or business email domain"))

    return result, events


def _ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)
