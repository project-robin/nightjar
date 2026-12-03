"""Deterministic field normalizers. Pure functions, no I/O."""

from __future__ import annotations

import re

import phonenumbers

FREE_EMAIL_DOMAINS = {
    "gmail.com", "googlemail.com", "yahoo.com", "yahoo.co.uk", "hotmail.com", "outlook.com",
    "live.com", "msn.com", "icloud.com", "me.com", "aol.com", "proton.me", "protonmail.com",
    "gmx.com", "gmx.de", "zoho.com", "yandex.com", "mail.com", "fastmail.com", "hey.com",
    "rediffmail.com", "qq.com",
}
# Providers where dots in the local part are ignored for delivery.
DOTLESS_PROVIDERS = {"gmail.com", "googlemail.com"}

_EMAIL_RE = re.compile(r"^[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}$")

US_STATES = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR", "california": "CA",
    "colorado": "CO", "connecticut": "CT", "delaware": "DE", "florida": "FL", "georgia": "GA",
    "hawaii": "HI", "idaho": "ID", "illinois": "IL", "indiana": "IN", "iowa": "IA", "kansas": "KS",
    "kentucky": "KY", "louisiana": "LA", "maine": "ME", "maryland": "MD", "massachusetts": "MA",
    "michigan": "MI", "minnesota": "MN", "mississippi": "MS", "missouri": "MO", "montana": "MT",
    "nebraska": "NE", "nevada": "NV", "new hampshire": "NH", "new jersey": "NJ", "new mexico": "NM",
    "new york": "NY", "north carolina": "NC", "north dakota": "ND", "ohio": "OH", "oklahoma": "OK",
    "oregon": "OR", "pennsylvania": "PA", "rhode island": "RI", "south carolina": "SC",
    "south dakota": "SD", "tennessee": "TN", "texas": "TX", "utah": "UT", "vermont": "VT",
    "virginia": "VA", "washington": "WA", "west virginia": "WV", "wisconsin": "WI", "wyoming": "WY",
    "district of columbia": "DC",
}
STATE_ABBREV_ALIASES = {
    "calif": "CA", "cali": "CA", "mass": "MA", "penn": "PA", "wash": "WA", "tex": "TX",
    "fla": "FL", "ill": "IL", "mich": "MI", "minn": "MN", "colo": "CO", "conn": "CT", "ny": "NY",
}
_VALID_CODES = set(US_STATES.values())

COUNTRY_ALIASES = {
    "us": "US", "usa": "US", "u.s.": "US", "u.s.a.": "US", "united states": "US",
    "united states of america": "US", "america": "US",
    "uk": "GB", "u.k.": "GB", "united kingdom": "GB", "great britain": "GB", "england": "GB", "gb": "GB",
    "india": "IN", "in": "IN", "canada": "CA", "ca": "CA", "germany": "DE", "deutschland": "DE", "de": "DE",
    "australia": "AU", "au": "AU", "france": "FR", "fr": "FR",
}

_NAME_PARTICLES = {"van", "von", "de", "da", "del", "der", "di", "la", "le"}


def clean_ws(s: str | None) -> str | None:
    if s is None:
        return None
    s = re.sub(r"\s+", " ", s).strip()
    return s or None


def normalize_email(email: str | None) -> str | None:
    """Lower-case and trim. Keeps +tags (they are real, deliverable addresses)."""
    e = clean_ws(email)
    if not e:
        return None
    e = e.lower().replace(" ", "").strip(".;,<>\"'")
    e = e.removeprefix("mailto:")
    return e


def is_valid_email(email: str | None) -> bool:
    return bool(email and _EMAIL_RE.match(email))


def email_domain(email: str | None) -> str | None:
    e = normalize_email(email)
    if not e or "@" not in e:
        return None
    return e.rsplit("@", 1)[1]


def email_identity(email: str | None) -> str | None:
    """Identity key for duplicate detection: drops +tags and, for Gmail, dots."""
    e = normalize_email(email)
    if not e or "@" not in e:
        return None
    local, domain = e.rsplit("@", 1)
    local = local.split("+", 1)[0]
    if domain in DOTLESS_PROVIDERS:
        local = local.replace(".", "")
        domain = "gmail.com"
    return f"{local}@{domain}"


def is_free_email(email: str | None) -> bool:
    d = email_domain(email)
    return bool(d and d in FREE_EMAIL_DOMAINS)


def _e164(raw: str, region: str) -> str | None:
    try:
        num = phonenumbers.parse(raw, region)
    except phonenumbers.NumberParseException:
        return None
    if not phonenumbers.is_valid_number(num):
        return None
    return phonenumbers.format_number(num, phonenumbers.PhoneNumberFormat.E164)


def normalize_phone(phone: str | None, default_region: str = "US") -> str | None:
    """E.164 when the reading is unambiguous; otherwise keep the original (never invent digits).

    A number without a +country code is read both in the contact's region and
    as a US number. One valid reading -> use it. Two valid, different readings
    (a German contact with "(415) 478-6780") -> ambiguous, leave it alone.
    """
    p = clean_ws(phone)
    if not p:
        return None
    if p.startswith("+") or p.startswith("00"):
        return _e164(p.replace("00", "+", 1) if p.startswith("00") else p, "US") or p
    readings = {r for r in (_e164(p, default_region), _e164(p, "US")) if r}
    return readings.pop() if len(readings) == 1 else p


def normalize_name(name: str | None) -> str | None:
    """'  mcDONALD ' -> 'McDonald', "o'brien" -> "O'Brien", 'JEAN-LUC' -> 'Jean-Luc'."""
    n = clean_ws(name)
    if not n:
        return None
    if n != n.lower() and n != n.upper():
        # Mixed case already: trust it unless it is obviously wrong (lower first letter).
        if n[0].isupper():
            return n

    def fix(word: str) -> str:
        if word.lower() in _NAME_PARTICLES:
            return word.lower()
        parts = re.split(r"([-'])", word.lower())
        out = "".join(p.capitalize() if p not in "-'" else p for p in parts)
        if out.startswith("Mc") and len(out) > 2:
            out = "Mc" + out[2].upper() + out[3:]
        return out

    words = [fix(w) for w in n.split(" ")]
    if words:
        words[0] = words[0][0].upper() + words[0][1:]
    return " ".join(words)


def normalize_state(state: str | None) -> str | None:
    s = clean_ws(state)
    if not s:
        return None
    key = s.lower().rstrip(".")
    if key in US_STATES:
        return US_STATES[key]
    if key in STATE_ABBREV_ALIASES:
        return STATE_ABBREV_ALIASES[key]
    if s.upper() in _VALID_CODES:
        return s.upper()
    return s


def normalize_country(country: str | None) -> str | None:
    c = clean_ws(country)
    if not c:
        return None
    return COUNTRY_ALIASES.get(c.lower(), c.upper() if len(c) == 2 else c)


def normalize_domain(domain: str | None) -> str | None:
    d = clean_ws(domain)
    if not d:
        return None
    d = d.lower()
    d = re.sub(r"^(https?://)?(www\.)?", "", d)
    d = re.sub(r"[/?#].*$", "", d)
    return d or None


_ROOT_2LD = re.compile(r"\.(co|com|org|net|ac|gov|edu)\.[a-z]{2}$")


def root_domain(domain: str | None) -> str | None:
    """mail.eu.acme.com -> acme.com; sales.acme.co.uk -> acme.co.uk (mirrors the SQL macro)."""
    d = normalize_domain(domain)
    if not d:
        return None
    parts = d.split(".")
    keep = 3 if _ROOT_2LD.search(d) else 2
    return ".".join(parts[-keep:])


_COMPANY_SUFFIX = re.compile(
    r"[,.]?\s+(inc|inc\.|incorporated|llc|l\.l\.c\.|ltd|ltd\.|limited|corp|corp\.|corporation|co|co\.|gmbh|plc|pvt|private limited|s\.a\.|ag)\.?$",
    re.IGNORECASE,
)


def company_key(name: str | None) -> str | None:
    """'ACME, Inc.' -> 'acme' for account matching."""
    n = clean_ws(name)
    if not n:
        return None
    prev = None
    while prev != n:
        prev = n
        n = _COMPANY_SUFFIX.sub("", n).strip()
    return re.sub(r"[^a-z0-9]+", "", n.lower()) or None


def normalize_title(title: str | None) -> str | None:
    """Whitespace/case cleanup only; meaning is handled by persona mapping."""
    t = clean_ws(title)
    if not t:
        return None
    if t.isupper() and len(t) > 4:
        t = t.title()
        for acr in ("Ceo", "Cto", "Cfo", "Coo", "Cmo", "Cro", "Vp", "Svp", "Evp", "Sdr", "Bdr", "Ae", "It", "Hr", "Gtm", "Revops", "Ml", "Ai"):
            t = re.sub(rf"\b{acr}\b", acr.upper() if acr != "Revops" else "RevOps", t)
    return t
