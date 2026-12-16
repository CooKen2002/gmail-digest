"""Deterministic HTML/signature/quote cleaning. No LLM involved."""
from __future__ import annotations

import re

from bs4 import BeautifulSoup

_REPLY_MARKERS = [
    re.compile(r"^On .{5,120} wrote:\s*$", re.I | re.M),
    re.compile(r"^-{2,}\s*Original Message\s*-{2,}", re.I | re.M),
    re.compile(r"^From:\s.+\nSent:\s", re.I | re.M),
]
_SIG_MARKER = re.compile(r"^-- ?$", re.M)


def html_to_text(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for t in soup(["script", "style", "head"]):
        t.decompose()
    # keep link targets: they matter for jobs/invoices
    for a in soup.find_all("a", href=True):
        txt = a.get_text(" ", strip=True)
        a.replace_with(f"{txt} <{a['href']}>" if txt else f"<{a['href']}>")
    return soup.get_text("\n")


def clean_body(text: str, *, is_html: bool, max_chars: int = 8000) -> str:
    if is_html:
        text = html_to_text(text)
    text = text.replace("\r\n", "\n")
    for pat in _REPLY_MARKERS:
        m = pat.search(text)
        if m:
            text = text[: m.start()]
    m = _SIG_MARKER.search(text)
    if m:
        text = text[: m.start()]
    lines = [ln.rstrip() for ln in text.split("\n") if not ln.lstrip().startswith(">")]
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    text = re.sub(r"[ \t]{2,}", " ", text)
    return text[:max_chars]


# ---- redaction / link hygiene (deterministic) -------------------------------
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

_CODE = re.compile(r"(?i)\b(code|otp|pin|passcode|password|mã)\b([^\n\d]{0,30})(\d{4,8})\b")
_CODE_REV = re.compile(r"(?i)\b(\d{4,8})\b(\s*(?:is|=|:)?\s*(?:your|the)?\s*(?:verification|login|security|one-time)\s*code)")
_TRACKING = {"trackingid", "refid", "lipi", "midtoken", "midsig", "trk", "trkemail", "eid", "otptoken",
             "gclid", "fbclid", "mc_cid", "mc_eid", "highlightedupdateurn", "showcommentbox", "origin"}


def redact_secrets(text: str) -> str:
    text = _CODE.sub(lambda m: f"{m.group(1)}{m.group(2)}[REDACTED]", text)
    return _CODE_REV.sub(lambda m: f"[REDACTED]{m.group(2)}", text)


def clean_url(url: str | None) -> str | None:
    """Strip tracking params; canonicalize LinkedIn job links to /jobs/view/<id>."""
    if not url:
        return url
    try:
        u = urlsplit(url)
    except ValueError:
        return url
    host = u.netloc.lower()
    if host.endswith("linkedin.com"):
        m = re.search(r"/jobs/view/(\d+)", u.path)
        if m:
            return f"https://www.linkedin.com/jobs/view/{m.group(1)}/"
    q = [(k, v) for k, v in parse_qsl(u.query) if k.lower() not in _TRACKING and not k.lower().startswith("utm_")]
    return urlunsplit((u.scheme, u.netloc, u.path, urlencode(q), ""))
