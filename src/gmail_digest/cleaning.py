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
