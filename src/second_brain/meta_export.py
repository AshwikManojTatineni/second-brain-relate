"""Meta "Download your information" (HTML) export -> version-1 events.

Only an allow-list of taste files is read:
  instagram/your_instagram_activity/saved/saved_posts.html        -> save
  instagram/your_instagram_activity/likes/liked_posts.html        -> like
  instagram/your_instagram_activity/saved/saved_collections.html  -> user_tags
Everything else in the export (messages, contacts, logins, devices, ads,
autofill, search history) is never opened. Owner handles, owner links and
names are dropped; hashtags become topic hints, collection names become user
tags (the owner named them, so they are the strongest local cue).

Export timestamps carry no zone; they are read as UTC and labeled so.
"""

from __future__ import annotations

import html
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

SAVED = Path("your_instagram_activity/saved/saved_posts.html")
LIKED = Path("your_instagram_activity/likes/liked_posts.html")
COLLECTIONS = Path("your_instagram_activity/saved/saved_collections.html")

# Engagement-bait tags that say nothing about the content.
SPAM_TAGS = {
    "reels", "reel", "viral", "explore", "explorepage", "fyp", "foryou", "foryoupage", "trending",
    "trend", "instagood", "instagram", "insta", "love", "follow", "followme", "followforfollowback",
    "like", "likes", "like4like", "follow4follow", "likeforlikes", "reelsinstagram", "reelitfeelit",
    "instadaily", "photooftheday", "viralreels", "trendingreels", "reelsviral", "viralvideo",
    "viralvideos", "reelkarofeelkaro", "reelsindia", "instareels", "explorer", "tiktok", "youtube",
    "shorts", "ytshorts", "feed", "post", "share", "comment", "fy", "fypage", "foryourpage",
    "instamood", "picoftheday", "trendingnow", "viralpost", "reelsvideo", "reelstrending",
    # filler words that co-occur on unrelated posts
    "nice", "amazing", "beautiful", "cute", "happy", "style", "kids", "usa", "yummy", "smile",
    "awesome", "wow", "lol", "funny", "best", "new", "daily", "instalike", "goodvibes", "mood",
    "photography", "photo", "picture", "beauty", "lifestyle", "motivation", "inspiration",
}
SKIP_COLLECTIONS = {"others", "other", "misc"}

_TS_DIV = re.compile(r'<div class="_3-94 _a6-o">([^<]+)</div>')
_POST_URL = re.compile(r'href="(https://www\.instagram\.com/(?:p|reel|tv)/[A-Za-z0-9_\-]+/?)"')
_CAPTION = re.compile(r'<td class="_a6_q">Caption</td><td class="_2piu _a6_r">(.*?)</td>', re.S)
_HASH_SECTION = re.compile(r'>Hashtags</h2>(.*?)</h2>|>Hashtags</h2>(.*)', re.S)
_HASH_ITEM = re.compile(r'<div class="_a6-p">([^<]{1,80})</div>')
_HASH_INLINE = re.compile(r"#([^\s#.,!?:;()\[\]\"']{2,60})")
_COLL_HEAD = re.compile(r'<td class="_a6_q">Name</td><td class="_2piu _a6_r">([^<]*)</td></tr><tr><td class="_a6_q">Type</td>')


def is_meta_export(path: Path) -> bool:
    root = export_root(path)
    return root is not None


def export_root(path: Path) -> Path | None:
    """Accept the export folder, its instagram/ folder, or one of the taste files."""
    path = Path(path)
    if path.is_file():
        for parent in path.parents:
            if (parent / SAVED).exists() or (parent / LIKED).exists():
                return parent
        return None
    for cand in (path, path / "instagram"):
        if (cand / SAVED).exists() or (cand / LIKED).exists():
            return cand
    return None


def _ts(text: str) -> str | None:
    try:
        dt = datetime.strptime(html.unescape(text).strip(), "%b %d, %Y %I:%M %p")
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _text(fragment: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", " ", fragment)).strip()


def _tags(chunk: str, caption: str) -> list[str]:
    tags: list[str] = []
    m = _HASH_SECTION.search(chunk)
    section = (m.group(1) or m.group(2)) if m else ""
    owner_at = section.find(">Owner<")
    if owner_at >= 0:
        section = section[:owner_at]
    tags += [html.unescape(t).strip() for t in _HASH_ITEM.findall(section)]
    tags += _HASH_INLINE.findall(caption)
    seen, out = set(), []
    for t in tags:
        k = t.lower().strip().lstrip("#")
        if not k or k in seen or k in SPAM_TAGS or k.isdigit() or k == "name":
            continue
        seen.add(k)
        out.append(k)
    return out


def _title(caption: str) -> str | None:
    line = re.sub(r"#\S+", " ", caption)
    line = re.sub(r"(?<![\w.])@[A-Za-z0-9_.]{2,30}", " ", line)
    line = next((l.strip() for l in line.splitlines() if re.search(r"[A-Za-z0-9ऀ-෿]", l)), "")
    line = re.sub(r"\s+", " ", line).strip(" -|:")
    return line[:140] or None


def _entries(text: str) -> Iterator[tuple[str, str]]:
    """Yield (chunk, timestamp) per entry; an entry ends at its timestamp div."""
    start = text.find("<main")
    pos = start if start >= 0 else 0
    for m in _TS_DIV.finditer(text, pos):
        yield text[pos:m.start()], m.group(1)
        pos = m.end()


def _collections(root: Path) -> dict[str, list[str]]:
    f = root / COLLECTIONS
    if not f.exists():
        return {}
    text = f.read_text(encoding="utf-8")
    heads = list(_COLL_HEAD.finditer(text))
    out: dict[str, list[str]] = {}
    for i, h in enumerate(heads):
        name = html.unescape(h.group(1)).strip()
        if not name or name.lower() in SKIP_COLLECTIONS:
            continue
        body = text[h.end(): heads[i + 1].start() if i + 1 < len(heads) else len(text)]
        for url in _POST_URL.findall(body):
            out.setdefault(_canon(url), []).append(name)
    return out


def _canon(url: str) -> str:
    return url.rstrip("/") + "/"


def parse_export(path: Path, limit: int | None = None) -> list[dict[str, Any]]:
    root = export_root(path)
    if root is None:
        raise ValueError("not a Meta Instagram export (no saved_posts.html / liked_posts.html)")
    colls = _collections(root)
    events: list[dict[str, Any]] = []
    for rel, action in ((SAVED, "save"), (LIKED, "like")):
        f = root / rel
        if not f.exists():
            continue
        for chunk, stamp in _entries(f.read_text(encoding="utf-8")):
            m = _POST_URL.search(chunk)
            if not m:
                continue
            url = _canon(m.group(1))
            cm = _CAPTION.search(chunk)
            caption = _text(cm.group(1)) if cm else ""
            tags = _tags(chunk, caption)
            events.append({
                "schema_version": 1, "platform": "instagram", "origin": "accounts_center",
                "action": action, "content_ref": url, "permalink": url,
                "occurred_at": _ts(stamp),
                "title": _title(caption),
                "caption": caption or None,
                "topic_hints": tags[:12],
                "user_tags": colls.get(url, []),
                "content_kind": "reel" if "/reel/" in url else "post",
            })
            if limit and len(events) >= limit:
                return events
    return events


def summary(events: list[dict[str, Any]]) -> dict[str, Any]:
    from collections import Counter
    acts = Counter(e["action"] for e in events)
    tags = Counter(t for e in events for t in e["topic_hints"])
    colls = Counter(t for e in events for t in e["user_tags"])
    return {
        "events": len(events), "by_action": dict(acts),
        "with_title": sum(1 for e in events if e["title"]),
        "with_topic": sum(1 for e in events if e["topic_hints"] or e["user_tags"]),
        "dated": sum(1 for e in events if e["occurred_at"]),
        "top_hashtags": tags.most_common(25), "collections": colls.most_common(),
    }
