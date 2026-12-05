"""Find candidate spans in a reply, and do the calendar math in code.

The model never writes a date, an email or a name. Code finds every span that
*could* be the value (recall-tuned regexes), the model picks which span the
question asks for (or `none`), and code copies that exact span and resolves
it against the date the reply was received.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta

from dateutil import parser as dparser

_MONTH = r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
_WEEKDAY = r"(?:mon|tues|wednes|thurs|fri|satur|sun)day"
_ORD = r"(?:st|nd|rd|th)?"

DATE_PATTERNS = [
    rf"(?:{_WEEKDAY},?\s+)?{_MONTH}\.?\s+\d{{1,2}}{_ORD}(?:,?\s+\d{{4}})?",
    rf"(?:{_WEEKDAY},?\s+)?(?:the\s+)?\d{{1,2}}{_ORD}\s+(?:of\s+)?{_MONTH}\.?(?:,?\s+\d{{4}})?",
    r"\b\d{4}-\d{2}-\d{2}\b",
    r"\b\d{1,2}/\d{1,2}(?:/\d{2,4})?\b",
    rf"\b(?:next\s+|this\s+coming\s+)?{_WEEKDAY}\b",
    r"\b(?:tomorrow|next week|next month|next quarter|after the holidays|after the new year|new year|end of (?:the )?(?:week|month|quarter))\b",
    rf"\b(?:early|mid|end of|late)[-\s]{_MONTH}\b",
    r"\bQ[1-4](?:\s+\d{4})?\b",
    rf"\bin\s+(?:a\s+few|\d+|two|three|six)\s+(?:weeks?|months?)\b",
    rf"\b(?:in|after|until|from)\s+{_MONTH}\b(?!\.?\s+\d)",
]
_DATE_RE = re.compile("|".join(f"(?:{p})" for p in DATE_PATTERNS), re.IGNORECASE)
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_NAME_RE = re.compile(r"\b([A-Z][a-z]+(?:[-'][A-Z][a-z]+)?(?:\s+[A-Z][a-z]+(?:[-'][A-Z][a-z]+)?){0,2})\b")

NAME_STOP = {
    "Hi", "Hey", "Hello", "Thanks", "Thank", "Best", "Regards", "Cheers", "Sincerely", "Dear", "Please", "Sorry",
    "Out", "Office", "Auto", "Reply", "Re", "Fwd", "Fw", "Sent", "From", "To", "Subject", "Sales", "Team", "Hope",
    "January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November",
    "December", "Jan", "Feb", "Mar", "Apr", "Jun", "Jul", "Aug", "Sep", "Sept", "Oct", "Nov", "Dec",
    "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday", "Christmas", "Thanksgiving",
    "Unfortunately", "Happy", "Looking", "Let", "Not", "We", "Our", "You", "Your", "This", "That", "It", "If",
    "Can", "Could", "Would", "Will", "Sure", "Yes", "No", "Interested", "Remove", "Stop", "Unsubscribe", "Q", "Ok",
    "Okay", "Great", "Love", "Appreciate", "Feel", "Free", "For", "Any", "Anything", "Urgent", "Limited", "Access",
    "Meanwhile", "In", "The", "And", "But", "Also", "I", "I'm", "Im", "My", "Me", "He", "She", "They", "Head",
    "Director", "Manager", "Lead", "Rev", "Ops", "RevOps", "VP", "CEO", "CTO", "Holiday", "Holidays", "Vacation",
    "Parental", "Leave", "Conference", "Looping", "Wrong", "Support", "Salesforce", "HubSpot", "Cc", "Note", "Gmail", "Mobile", "Iphone", "Send", "Book", "Calendar", "Tuesday",
}


def _dedupe(spans: list[str]) -> list[str]:
    seen, out = set(), []
    for s in spans:
        s = s.strip(" .,;:()")
        if s and s.lower() not in seen:
            seen.add(s.lower())
            out.append(s)
    return out


def find_dates(text: str) -> list[str]:
    return _dedupe([m.group(0) for m in _DATE_RE.finditer(text)])


def find_emails(text: str, exclude: set[str] | None = None) -> list[str]:
    ex = {e.lower() for e in (exclude or set())}
    return _dedupe([e for e in _EMAIL_RE.findall(text) if e.lower() not in ex])


def name_from_email(email: str) -> str | None:
    """sarah.chen@acme.com -> 'Sarah Chen'; sarah@acme.com -> 'Sarah'; schen@ -> None."""
    local = email.split("@", 1)[0].split("+", 1)[0]
    parts = [p for p in re.split(r"[._-]+", local) if p.isalpha()]
    if not parts or (len(parts) == 1 and len(parts[0]) < 3):
        return None
    if len(parts) == 1 and len(parts[0]) > 12:
        return None
    return " ".join(p.capitalize() for p in parts[:3])


def find_names(text: str, emails: list[str] | None = None, exclude: set[str] | None = None) -> list[str]:
    ex = {e.lower() for e in (exclude or set())}
    out = []
    for m in _NAME_RE.finditer(text):
        words = [w for w in m.group(1).split() if w not in NAME_STOP]
        if not words:
            continue
        cand = " ".join(words)
        if cand.lower() not in ex and len(cand) > 2:
            out.append(cand)
    for e in emails or []:
        if (n := name_from_email(e)):
            out.append(n)
    return _dedupe(out)


# -- calendar math ------------------------------------------------------------
_WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


def next_business_day(d: date) -> date:
    d = d + timedelta(days=1)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d


def _next_weekday(after: date, weekday: int, force_next_week: bool = False) -> date:
    days = (weekday - after.weekday()) % 7 or 7
    d = after + timedelta(days=days)
    if force_next_week and days < 7 and (d - after).days < 7 and after.weekday() < weekday:
        d += timedelta(days=7)
    return d


def resolve_date(span: str, received: datetime | date) -> date | None:
    """Turn a picked span into a calendar date, relative to when the reply arrived."""
    base = received.date() if isinstance(received, datetime) else received
    s = span.strip().lower()
    s = re.sub(r"\s+", " ", s)

    if s == "tomorrow":
        return base + timedelta(days=1)
    if s == "next week":
        return _next_weekday(base, 0)
    if s in ("next month",):
        return date(base.year + (base.month == 12), base.month % 12 + 1, 1)
    if s in ("after the holidays", "after the new year", "new year"):
        d = date(base.year + (base.month >= 2), 1, 2)
        while d.weekday() >= 5:
            d += timedelta(days=1)
        return d
    if s.startswith("end of"):
        if "week" in s:
            return _next_weekday(base - timedelta(days=1), 4)
        if "month" in s:
            nm = date(base.year + (base.month == 12), base.month % 12 + 1, 1)
            return nm - timedelta(days=1)
        if "quarter" in s:
            q_end_month = ((base.month - 1) // 3 + 1) * 3
            nm = date(base.year + (q_end_month == 12), q_end_month % 12 + 1, 1)
            return nm - timedelta(days=1)
    if s == "next quarter":
        q = (base.month - 1) // 3 + 1
        return date(base.year + (q == 4), (q % 4) * 3 + 1, 1)
    if (m := re.fullmatch(r"q([1-4])(?:\s+(\d{4}))?", s)):
        q, year = int(m.group(1)), int(m.group(2)) if m.group(2) else base.year
        d = date(year, (q - 1) * 3 + 1, 1)
        if not m.group(2) and d < base:
            d = date(year + 1, d.month, 1)
        return d
    if (m := re.fullmatch(r"in (a few|\d+|two|three|six) (weeks?|months?)", s)):
        n = {"a few": 3, "two": 2, "three": 3, "six": 6}.get(m.group(1)) or int(m.group(1))
        return base + (timedelta(weeks=n) if m.group(2).startswith("week") else timedelta(days=30 * n))
    if (m := re.fullmatch(rf"(early|mid|end of|late)[- ]({_MONTH})", s)):
        month = dparser.parse(m.group(2)).month
        day = {"early": 5, "mid": 15, "late": 25, "end of": 28}[m.group(1)]
        year = base.year + (month < base.month)
        return date(year, month, day)
    if (m := re.fullmatch(rf"(in|after|until|from) ({_MONTH})", s)):
        month = dparser.parse(m.group(2)).month
        year = base.year + (month <= base.month)
        if m.group(1) == "after":  # "after January" -> February 1
            year, month = (year + 1, 1) if month == 12 else (year, month + 1)
        return date(year, month, 1)
    for i, wd in enumerate(_WEEKDAYS):
        if re.fullmatch(rf"(next |this coming )?{wd}", s):
            return _next_weekday(base, i)

    # Explicit calendar dates.
    try:
        has_year = bool(re.search(r"\b\d{4}\b", s)) or bool(re.fullmatch(r"\d{1,2}/\d{1,2}/\d{2,4}", s))
        cleaned = re.sub(r"^(?:%s),?\s+" % _WEEKDAY, "", s)
        cleaned = re.sub(r"\b(the|of)\b", " ", cleaned)
        dayfirst = bool(re.match(r"^\s*\d{1,2}(st|nd|rd|th)?\s+[a-z]", cleaned))
        parsed = dparser.parse(cleaned, default=datetime(base.year, base.month, 1), dayfirst=dayfirst).date()
    except (ValueError, OverflowError):
        return None
    if not has_year and parsed < base - timedelta(days=7):
        parsed = parsed.replace(year=parsed.year + 1)
    return parsed
