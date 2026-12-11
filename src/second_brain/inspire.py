"""Curated for your taste: openly licensed pictures that match the style of a topic.

The search words are the topic's own cues, weighted by how the owner engaged with the posts that carry them
(a save counts 2, a like 1). The anchor cue (the strongest) is paired with each of the next distinctive cues, so a
topic made of "ikat, pochampally, double ikat" searches "ikat pochampally" and "ikat double ikat", not "ikat".

Only those cue words leave the computer, after the same checks research uses (no private markers, ids, handles or
URLs). Sources need no key and return licensed images with credits: Openverse (Flickr, museums, Wikimedia and
more) and Wikimedia Commons. Results are ranked by the owner's weighted cues they match (in the title, or half as much in the tags) and stored in
Relate: (InterestCluster)-[:INSPIRED_BY {score, matched}]->(Inspiration)-[:MATCHES]->(Cue).
"""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Callable
from urllib.parse import quote

import httpx

from . import egress
from .config import Settings
from .interests import resolve_cluster
from .store import Store

UA = "second-brain-relate/0.2 (local-first research app; https://github.com/AshwikManojTatineni/second-brain-relate)"
TIMEOUT = 20.0
PER_QUERY = 12
QUERIES = 3
KEEP = 12
WEIGHT = {"save": 2.0, "like": 1.0}
OPENVERSE = "https://api.openverse.org/v1/images/?q={q}&page_size={n}&mature=false"
COMMONS = ("https://commons.wikimedia.org/w/api.php?action=query&format=json&generator=search&gsrnamespace=6"
           "&gsrsearch={q}&gsrlimit={n}&prop=imageinfo&iiprop=url|extmetadata&iiurlwidth=500")
TAG = re.compile(r"<[^>]+>")

Fetch = Callable[[str], dict[str, Any]]


def _get_json(url: str) -> dict[str, Any]:
    with httpx.Client(timeout=TIMEOUT, follow_redirects=True, headers={"User-Agent": UA}) as client:
        r = client.get(url)
        r.raise_for_status()
        return r.json()


def taste_terms(store: Store, cid: str, limit: int = 6) -> list[dict[str, Any]]:
    """The topic's cues, strongest first, weighted by saves (2) and likes (1) on the posts that carry them."""
    rows = store.query(
        "MATCH (cl:InterestCluster {id:$cl})-[:HAS_MEMBER]->(a:Activity)-[:HAS_CUE]->(k:Cue) "
        "WHERE coalesce(k.generic,false) = false AND coalesce(k.kind,'') <> 'format' "
        "RETURN k.name AS name, a.action AS action, count(*) AS n",
        {"cl": cid},
    )
    weight: dict[str, float] = defaultdict(float)
    saves: dict[str, int] = defaultdict(int)
    for r in rows:
        weight[r["name"]] += WEIGHT.get(r["action"], 0.5) * r["n"]
        if r["action"] == "save":
            saves[r["name"]] += r["n"]
    rep = (store.one("MATCH (cl:InterestCluster {id:$cl}) RETURN cl.rep_cues AS r", {"cl": cid}) or {}).get("r") or []
    order = {k: i for i, k in enumerate(rep)}  # on a tie, the topic's own defining cue leads
    top = sorted(weight, key=lambda k: (-weight[k], order.get(k, len(order)), k))[:limit]
    return [{"name": k, "weight": round(weight[k], 1), "saves": saves[k]} for k in top]


def queries(terms: list[dict[str, Any]]) -> list[str]:
    """Pair the anchor cue with each next cue; skip a cue the anchor already contains (or the reverse)."""
    if not terms:
        return []
    anchor = terms[0]["name"]
    out = []
    for t in terms[1:]:
        k = t["name"]
        if k in anchor or anchor in k:
            continue
        out.append(f"{anchor} {k}")
        if len(out) == QUERIES:
            break
    return out or [anchor]


def _text(html: str | None) -> str:
    return TAG.sub("", html or "").strip()


def _openverse(fetch: Fetch, q: str) -> list[dict[str, Any]]:
    d = fetch(OPENVERSE.format(q=quote(q), n=PER_QUERY))
    out = []
    for r in d.get("results", []):
        title = re.sub(r"^File:|\.(jpe?g|png|webp|gif|tiff?)$", "", r.get("title") or "", flags=re.I).strip()
        out.append({"title": title, "image": r.get("url"), "thumb": r.get("thumbnail") or r.get("url"),
                    "page": r.get("foreign_landing_url") or r.get("url"), "creator": r.get("creator") or "",
                    "license": f"CC {r.get('license', '').upper()} {r.get('license_version') or ''}".strip()
                    if r.get("license") not in ("cc0", "pdm") else (r.get("license") or "").upper(),
                    "source": f"{r.get('source') or r.get('provider') or 'openverse'} via Openverse",
                    "tags": [t.get("name", "") for t in r.get("tags") or []]})
    return out


def _commons(fetch: Fetch, q: str) -> list[dict[str, Any]]:
    d = fetch(COMMONS.format(q=quote(q), n=PER_QUERY))
    out = []
    for p in (d.get("query") or {}).get("pages", {}).values():
        ii = (p.get("imageinfo") or [{}])[0]
        m = ii.get("extmetadata") or {}
        if not ii.get("thumburl") or not re.search(r"\.(jpe?g|png|webp|gif|tiff?)$", p.get("title", ""), re.I):
            continue
        title = re.sub(r"^File:|\.\w+$", "", p.get("title", "")).replace("_", " ")
        out.append({"title": title, "image": ii.get("url"), "thumb": ii.get("thumburl"),
                    "page": ii.get("descriptionurl"), "creator": _text((m.get("Artist") or {}).get("value"))[:80],
                    "license": (m.get("LicenseShortName") or {}).get("value") or "",
                    "source": "Wikimedia Commons",
                    "tags": [c.strip() for c in _text((m.get("Categories") or {}).get("value")).split("|") if c.strip()]})
    return out


SOURCES = {"openverse": _openverse, "commons": _commons}


def _http_ok(url: Any) -> bool:
    return isinstance(url, str) and url.startswith(("https://", "http://"))


def rank(found: list[dict[str, Any]], terms: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Score each picture by the owner's weighted cues it matches (title, tags); drop ones matching none."""
    total = sum(t["weight"] for t in terms) or 1.0
    seen, out = set(), []
    for f in found:
        if not (_http_ok(f.get("thumb")) and _http_ok(f.get("page"))):
            continue
        key = (f.get("image") or f["page"]).split("?")[0]
        if key in seen:
            continue
        seen.add(key)
        norm = lambda x: x.lower().replace("_", " ").replace("-", " ")  # noqa: E731
        title, tags = norm(f.get("title", "")), norm(" | ".join(f.get("tags", [])))
        in_title = [t for t in terms if norm(t["name"]) in title]
        in_tags = [t for t in terms if t not in in_title and norm(t["name"]) in tags]
        matched = [t["name"] for t in terms if t in in_title or t in in_tags]
        if not matched:
            continue
        # a cue in the title says what the picture shows; one only in the tags counts half
        score = (sum(t["weight"] for t in in_title) + 0.5 * sum(t["weight"] for t in in_tags)) / total
        out.append({**f, "matched": matched, "score": round(score, 3),
                    "id": "insp-" + hashlib.sha1(key.encode()).hexdigest()[:12]})
    out.sort(key=lambda f: (-f["score"], -len(f["matched"]), f["title"]))
    return out


MAX_THUMB = 3_000_000
IMAGE_TYPES = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif"}


def _get_bytes(url: str) -> tuple[bytes, str]:
    with httpx.Client(timeout=TIMEOUT, follow_redirects=True, headers={"User-Agent": UA}) as client:
        r = client.get(url)
        r.raise_for_status()
        return r.content, r.headers.get("content-type", "").split(";")[0].strip().lower()


def thumb_dir(settings: Settings):
    return settings.profile_dir / "inspiration"


def thumb_path(settings: Settings, iid: str):
    """The local copy of a picture's thumbnail, if one was saved (ids are our own hex ids, never paths)."""
    if not re.fullmatch(r"insp-[0-9a-f]{12}", iid):
        return None
    for ext in IMAGE_TYPES.values():
        p = thumb_dir(settings) / f"{iid}.{ext}"
        if p.exists():
            return p
    return None


def _save_thumb(settings: Settings, iid: str, url: str, get: Callable[[str], tuple[bytes, str]]) -> bool:
    """Download a thumbnail once, so the page shows it from this computer (no third-party requests on view)."""
    if thumb_path(settings, iid):
        return True
    try:
        data, ctype = get(url)
    except (httpx.HTTPError, ValueError):
        return False
    if ctype not in IMAGE_TYPES or not data or len(data) > MAX_THUMB:
        return False
    thumb_dir(settings).mkdir(parents=True, exist_ok=True)
    (thumb_dir(settings) / f"{iid}.{IMAGE_TYPES[ctype]}").write_bytes(data)
    return True


def curate(store: Store, settings: Settings, ref: str, fetch: Fetch | None = None,
           get_bytes: Callable[[str], tuple[bytes, str]] | None = None) -> dict[str, Any]:
    """Search the open sources for pictures in the style of this topic and store the best in the graph.
    Calling it is the owner's approval to send the listed cue words out (the button says so)."""
    fetch = fetch or _get_json
    cid = resolve_cluster(store, settings.profile, ref)["id"]
    terms = taste_terms(store, cid)
    qs = queries(terms)
    if not qs:
        return {"id": cid, "terms": terms, "queries": [], "items": [], "errors": ["this topic has no cues to search"]}
    # if the pairs are too narrow to find enough, the strongest cues alone are searched too
    wide = [t["name"] for t in terms[:QUERIES] if t["name"] not in qs]
    markers = egress.private_markers(store)
    for q in qs + wide:
        egress.check_question(q)
        egress.tripwire(q, markers)
    req = egress.OutboundRequest(question=" | ".join(qs + wide), provider="openverse+wikimedia-commons",
                                 purpose="find openly licensed pictures in the style of one of your topics",
                                 allowed_sources="Openverse and Wikimedia Commons image search (no key)")
    egress.audit(settings, req, "approved by the owner (Find designs like these)", True)
    found: list[dict[str, Any]] = []
    errors: list[str] = []

    def search(batch: list[str]) -> None:
        for q in batch:
            for name, src in SOURCES.items():
                try:
                    found.extend({**f, "query": q} for f in src(fetch, q))
                except (httpx.HTTPError, ValueError, KeyError) as e:
                    errors.append(f"{name}: {type(e).__name__}")

    search(qs)
    if len(rank(found, terms)) < KEEP // 2:
        search(wide)
        qs = qs + wide
    items = rank(found, terms)[:KEEP]
    get_bytes = get_bytes or _get_bytes
    for it in items:
        it["cached"] = _save_thumb(settings, it["id"], it["thumb"], get_bytes)
    now = datetime.now(timezone.utc).isoformat()
    store.query("MATCH (cl:InterestCluster {id:$cl})-[r:INSPIRED_BY]->(:Inspiration) DELETE r", {"cl": cid})
    for it in items:
        store.query(
            "MERGE (i:Inspiration {id:$id}) SET i.title=$title, i.image=$image, i.thumb=$thumb, i.page=$page, "
            "  i.creator=$creator, i.license=$license, i.source=$source, i.query=$query, i.found_at=$now, i.cached=$cached "
            "WITH i MATCH (cl:InterestCluster {id:$cl}) MERGE (cl)-[r:INSPIRED_BY]->(i) "
            "SET r.score=$score, r.matched=$matched "
            "WITH i UNWIND $matched AS m MATCH (k:Cue {name:m}) MERGE (i)-[:MATCHES]->(k)",
            {**{k: it.get(k) for k in ("id", "title", "image", "thumb", "page", "creator", "license", "source",
                                       "query", "score", "matched", "cached")}, "now": now, "cl": cid},
        )
    return {"id": cid, "terms": terms, "queries": qs, "items": read(store, settings.profile, cid)["items"],
            "errors": errors}


def read(store: Store, profile: str, ref: str) -> dict[str, Any]:
    cid = resolve_cluster(store, profile, ref)["id"]
    items = store.query(
        "MATCH (cl:InterestCluster {id:$cl})-[r:INSPIRED_BY]->(i:Inspiration) "
        "RETURN i.id AS id, i.title AS title, i.thumb AS thumb, i.image AS image, i.page AS page, "
        "  i.creator AS creator, i.license AS license, i.source AS source, i.query AS query, "
        "  i.found_at AS found_at, coalesce(i.cached,false) AS cached, r.score AS score, r.matched AS matched ORDER BY r.score DESC, i.title",
        {"cl": cid},
    )
    terms = taste_terms(store, cid)
    return {"id": cid, "terms": terms, "queries": queries(terms), "items": items}
