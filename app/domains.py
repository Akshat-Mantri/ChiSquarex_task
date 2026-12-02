"""Domain helpers shared by extraction (grounding) and enrichment."""

import re

# Personal / free mailbox providers. A lead from one of these is never auto-qualified.
FREE_EMAIL_DOMAINS = frozenset({
    "gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.in", "yahoo.co.uk", "ymail.com",
    "rocketmail.com", "outlook.com", "outlook.in", "hotmail.com", "hotmail.co.uk", "live.com",
    "live.in", "msn.com", "aol.com", "icloud.com", "me.com", "mac.com", "proton.me",
    "protonmail.com", "pm.me", "zoho.com", "zohomail.com", "zohomail.in", "yandex.com",
    "yandex.ru", "mail.com", "gmx.com", "gmx.net", "gmx.de", "web.de", "rediffmail.com",
    "tutanota.com", "tuta.io", "qq.com", "163.com", "126.com", "mail.ru", "inbox.com",
    "hey.com", "duck.com",
})

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
_DOMAIN_RE = re.compile(r"^(?=.{4,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,62}$")


def normalize_domain(value: str) -> str | None:
    """'https://www.Acme.com/about' -> 'acme.com'. Returns None if it is not a valid hostname."""
    v = value.strip().lower()
    v = re.sub(r"^[a-z][a-z0-9+.-]*://", "", v)  # scheme
    v = re.split(r"[/?#]", v, maxsplit=1)[0]  # path, query, fragment
    v = v.rsplit("@", 1)[-1]  # userinfo, or the local part of an email
    v = v.split(":", 1)[0].strip(".")  # port, trailing dot
    if v.startswith("www."):
        v = v[4:]
    try:
        v = v.encode("idna").decode("ascii")  # unicode domains -> punycode
    except UnicodeError:
        return None
    return v if _DOMAIN_RE.match(v) else None


def is_free_email_domain(domain: str) -> bool:
    return domain.lower() in FREE_EMAIL_DOMAINS
