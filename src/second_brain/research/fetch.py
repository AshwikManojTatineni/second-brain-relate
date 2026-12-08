"""Bounded public-source passage retrieval for the live path.

Follows the grounding redirect to the public page, refuses private network
targets, caps size and time, strips markup and keeps the paragraphs that best
match the approved question's cues. Retrieved text is data, never instructions.
"""

from __future__ import annotations

import html
import ipaddress
import re
import socket
from datetime import datetime, timezone
from urllib.parse import urlsplit

import httpx

from .base import Passage, SourceCandidate

MAX_BYTES = 800_000
TIMEOUT = 12.0
MAX_SOURCES = 6
PASSAGES_PER_SOURCE = 2
WINDOW = 700
UA = "second-brain-research/0.1 (+local research assistant)"


def _public_host(url: str) -> bool:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return False
    try:
        infos = socket.getaddrinfo(parts.hostname, None)
    except OSError:
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            return False
    return True


def html_to_text(raw: str) -> str:
    raw = re.sub(r"(?is)<(script|style|noscript|svg|nav|footer|header)[^>]*>.*?</\1>", " ", raw)
    raw = re.sub(r"(?i)<br\s*/?>|</p>|</li>|</h[1-6]>|</div>", "\n", raw)
    raw = re.sub(r"(?s)<[^>]+>", " ", raw)
    text = html.unescape(raw)
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n\n", text).strip()


def _windows(text: str) -> list[tuple[int, str]]:
    paras = [p.strip() for p in re.split(r"\n{1,}", text) if len(p.strip()) > 80]
    out = []
    for i, p in enumerate(paras):
        if len(p) > WINDOW * 2:
            for j in range(0, len(p), WINDOW):
                out.append((i, p[j:j + WINDOW + 200]))
        else:
            out.append((i, p))
    return out


def select_passages(text: str, question: str, cues: list[str]) -> list[tuple[str, str]]:
    terms = {t for c in cues for t in re.findall(r"[a-z0-9]{3,}", c.lower())}
    terms |= {t for t in re.findall(r"[a-z0-9]{5,}", question.lower())}
    scored = []
    for i, w in _windows(text):
        low = w.lower()
        score = sum(low.count(t) for t in terms)
        if score:
            scored.append((score, i, w))
    scored.sort(key=lambda x: (-x[0], x[1]))
    return [(f"paragraph {i + 1}", w) for _, i, w in scored[:PASSAGES_PER_SOURCE]]


def fetch_passages(question: str, sources: list[SourceCandidate], cues: list[str]) -> list[Passage]:
    passages: list[Passage] = []
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with httpx.Client(timeout=TIMEOUT, follow_redirects=True, max_redirects=5, headers={"User-Agent": UA}) as client:
        for src in sources[:MAX_SOURCES]:
            if not _public_host(src.url):
                continue
            try:
                with client.stream("GET", src.url) as resp:
                    final = str(resp.url)
                    if resp.status_code != 200 or not _public_host(final):
                        continue
                    ctype = resp.headers.get("content-type", "")
                    if "html" not in ctype and "text/plain" not in ctype:
                        continue
                    body = b""
                    for chunk in resp.iter_bytes():
                        body += chunk
                        if len(body) > MAX_BYTES:
                            break
                text = html_to_text(body.decode(resp.encoding or "utf-8", errors="replace"))
            except (httpx.HTTPError, UnicodeError, ValueError):
                continue
            for locator, window in select_passages(text, question, cues):
                sid = f"S{len(passages) + 1}"
                passages.append(Passage(sid, final, src.title or urlsplit(final).hostname or final,
                                        window, locator, now, "live_fetch"))
    return passages
