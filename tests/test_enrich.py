import dns.exception
import dns.resolver
import httpx
import pytest

from app import enrich as en
from app.models import Extracted

pytestmark = pytest.mark.anyio


# --- SSRF guard -------------------------------------------------------------

@pytest.mark.parametrize("url", [
    "http://127.0.0.1/",
    "http://2130706433/",            # decimal form of 127.0.0.1
    "http://0x7f.1/",                # hex/short form
    "http://0/",
    "http://localhost/",
    "http://[::1]/",
    "http://[::ffff:127.0.0.1]/",    # IPv4-mapped IPv6
    "http://169.254.169.254/latest/meta-data/",
    "http://10.1.2.3/", "http://192.168.0.1/", "http://172.16.0.1/", "http://100.64.0.1/",
    "http://224.0.0.1/",
    "ftp://example.com/", "file:///etc/passwd", "gopher://example.com/",
    "http://example.com:8080/", "http://user:pass@example.com/",
])
async def test_unsafe_urls_blocked(url):
    with pytest.raises(en.UnsafeURLError):
        await en.assert_public_url(url)


async def test_hostname_resolving_to_private_ip_blocked(monkeypatch):
    async def fake_resolve(host, port):
        return ["93.184.215.14", "10.0.0.7"]  # one bad answer is enough to block

    monkeypatch.setattr(en, "_resolve_host", fake_resolve)
    with pytest.raises(en.UnsafeURLError, match="non-public"):
        await en.assert_public_url("https://rebind.example/")


async def test_public_ip_allowed():
    await en.assert_public_url("https://8.8.8.8/")


async def test_redirect_to_metadata_ip_blocked(monkeypatch):
    async def fake_resolve(host, port):
        return ["93.184.215.14"] if host == "acme.com" else ["169.254.169.254"]

    def handler(request):
        return httpx.Response(302, headers={"location": "http://169.254.169.254/latest/"})

    monkeypatch.setattr(en, "_resolve_host", fake_resolve)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(en.UnsafeURLError):
            await en._get_following_redirects(client, "https://acme.com/")


async def test_redirect_limit(monkeypatch):
    async def fake_resolve(host, port):
        return ["93.184.215.14"]

    monkeypatch.setattr(en, "_resolve_host", fake_resolve)
    loop = httpx.MockTransport(lambda r: httpx.Response(301, headers={"location": "/again"}))
    async with httpx.AsyncClient(transport=loop) as client:
        with pytest.raises(en.UnsafeURLError, match="redirects"):
            await en._get_following_redirects(client, "https://acme.com/")


async def test_title_captured_after_redirect(monkeypatch):
    async def fake_resolve(host, port):
        return ["93.184.215.14"]

    def handler(request):
        if request.url.path == "/":
            return httpx.Response(301, headers={"location": "/home"})
        return httpx.Response(200, html="<html><title>\n Acme &amp; Co </title></html>")

    monkeypatch.setattr(en, "_resolve_host", fake_resolve)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        status, title, final = await en._get_following_redirects(client, "https://acme.com/")
    assert (status, title, final) == (200, "Acme & Co", "https://acme.com/home")


# --- DNS / email domain -----------------------------------------------------

def fake_dns(monkeypatch, mx=None, a=None):
    async def _resolve(domain, rtype):
        value = mx if rtype == "MX" else a
        if isinstance(value, Exception):
            raise value
        return value

    monkeypatch.setattr(en, "_resolve", _resolve)


async def test_mx_found(monkeypatch):
    fake_dns(monkeypatch, mx=["10 mx.acme.com."])
    assert await en.check_email_domain("acme.com") == (True, [])


async def test_nxdomain(monkeypatch):
    fake_dns(monkeypatch, mx=dns.resolver.NXDOMAIN())
    valid, notes = await en.check_email_domain("nope.invalid")
    assert not valid and "NXDOMAIN" in notes[0]


async def test_no_mx_falls_back_to_a(monkeypatch):
    fake_dns(monkeypatch, mx=dns.resolver.NoAnswer(), a=["93.184.215.14"])
    valid, notes = await en.check_email_domain("acme.com")
    assert valid and "no MX" in notes[0]


async def test_null_mx_invalid(monkeypatch):
    fake_dns(monkeypatch, mx=["0 ."])
    assert (await en.check_email_domain("acme.com"))[0] is False


async def test_dns_timeout(monkeypatch):
    fake_dns(monkeypatch, mx=dns.exception.Timeout())
    valid, notes = await en.check_email_domain("slow.com")
    assert not valid and "timed out" in notes[0]


# --- enrich() orchestration: never raises, records everything --------------

async def test_enrich_records_failures_without_raising(monkeypatch):
    fake_dns(monkeypatch, mx=dns.resolver.NXDOMAIN())

    async def dead_site(domain):
        return None, None, [f"website {domain} timed out after 5s"]

    monkeypatch.setattr(en, "check_website", dead_site)
    result, events = await en.enrich(Extracted(email="a@dead-startup.io", company_domain="dead-startup.io"))
    assert not result.domain_valid and not result.website_live
    assert len(result.enrichment_errors) == 2
    assert [e["status"] for e in events] == ["error", "error"]


async def test_enrich_survives_unexpected_exception(monkeypatch):
    async def boom(domain):
        raise RuntimeError("bug")

    monkeypatch.setattr(en, "check_email_domain", boom)
    monkeypatch.setattr(en, "check_website", boom)
    result, _ = await en.enrich(Extracted(email="a@acme.com"))
    assert "crashed" in " ".join(result.enrichment_errors)


async def test_free_email_flag_and_no_website_for_free_domain(monkeypatch):
    fake_dns(monkeypatch, mx=["5 gmail-smtp-in.l.google.com."])
    result, events = await en.enrich(Extracted(email="doc.rahul99@gmail.com"))
    assert result.domain_valid and result.is_free_email
    assert events[1]["status"] == "skipped"  # we never "verify" gmail.com as a company site


@pytest.mark.parametrize(("status", "live"), [(200, True), (301, True), (403, False), (404, False), (503, False)])
async def test_website_live_definition(monkeypatch, status, live):
    fake_dns(monkeypatch, mx=["10 mx.acme.com."])

    async def site(domain):
        return status, None, []

    monkeypatch.setattr(en, "check_website", site)
    result, _ = await en.enrich(Extracted(email="a@acme.com", company_domain="acme.com"))
    assert result.website_live is live and result.website_status_code == status


async def test_repeated_domain_served_from_cache(monkeypatch):
    calls = []

    async def counting_dns(domain):
        calls.append(domain)
        return True, []

    async def site(domain):
        return 200, "Acme", []

    monkeypatch.setattr(en, "check_email_domain", counting_dns)
    monkeypatch.setattr(en, "check_website", site)
    await en.enrich(Extracted(email="a@acme.com"))
    _, events = await en.enrich(Extracted(email="b@acme.com"))
    assert calls == ["acme.com"]
    assert "(cached)" in events[0]["detail"] and "(cached)" in events[1]["detail"]
