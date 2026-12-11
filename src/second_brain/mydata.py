"""Drop-in folder import: put files in mydata/ and run `second-brain start`.

Reads every file in the folder (and its subfolders):

- Instagram "Download your information" exports, as the unzipped folder or the .zip itself (HTML or JSON format)
- .csv, .json and .jsonl files with your saves and likes, in the app's own format or with everyday column names
  (url / link, title / name, tags / hashtags, date / timestamp, caption / description, action / type)

Re-running is safe: rows already imported are recognized and skipped, so you can keep adding files.
Zips are unpacked into data/<profile>/unpacked/, never into mydata/ or the repository.
"""

from __future__ import annotations

import csv
import io
import json
import re
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import ingest, meta_export
from .config import Settings
from .store import Store

FILE_TYPES = {".csv", ".json", ".jsonl"}
EXPORT_DIR = "your_instagram_activity"
EXPORT_JSON = {"liked_posts.json", "saved_posts.json"}
SKIP = {"readme.md", "readme.txt", ".gitkeep", ".gitignore"}

# everyday column names -> the app's event fields (first match wins)
ALIASES = {
    "permalink": ("permalink", "url", "link", "href", "post_url", "post_link", "uri", "source_url"),
    "content_ref": ("content_ref", "id", "post_id", "shortcode", "media_id"),
    "title": ("title", "name", "headline", "post_title", "subject"),
    "caption": ("caption", "description", "text", "notes", "note", "body", "content", "summary"),
    "occurred_at": ("occurred_at", "date", "time", "timestamp", "datetime", "saved_at", "liked_at", "created_at",
                    "created", "added", "added_at", "when"),
    "action": ("action", "type", "event", "activity", "interaction"),
    "topic_hints": ("topic_hints", "tags", "hashtags", "topics", "keywords", "categories", "category", "labels",
                    "topic"),
    "user_tags": ("user_tags", "collection", "collections", "folder", "board", "list", "saved_collection"),
    "content_kind": ("content_kind", "kind", "format", "media_type"),
}
ACTION_WORDS = {"saved": "save", "save": "save", "bookmark": "save", "bookmarked": "save", "liked": "like",
                "like": "like", "favourite": "like", "favorite": "like", "heart": "like", "shared": "share",
                "share": "share", "viewed": "revisit", "revisit": "revisit", "visited": "revisit"}
HASHTAG = re.compile(r"#([\w-]{2,40})", re.UNICODE)


def _lower_keys(row: dict[str, Any]) -> dict[str, Any]:
    return {re.sub(r"[\s-]+", "_", str(k).strip().lower()): v for k, v in row.items() if k is not None}


def _list(v: Any) -> list[str]:
    if v in (None, ""):
        return []
    if isinstance(v, list):
        items = v
    else:
        items = re.split(r"[|;,]", str(v))
    out = []
    for x in items:
        x = str(x).strip().lstrip("#").replace("_", " ").strip()
        if x and x.lower() not in {o.lower() for o in out}:
            out.append(x)
    return out[:12]


def _time(v: Any) -> str | None:
    if v in (None, ""):
        return None
    s = str(v).strip()
    if re.fullmatch(r"\d{9,13}(\.\d+)?", s):  # unix seconds or milliseconds
        n = float(s)
        n = n / 1000 if n > 1e11 else n
        return datetime.fromtimestamp(n, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for fmt in (None, "%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y", "%Y/%m/%d", "%d-%m-%Y", "%b %d, %Y", "%B %d, %Y",
                "%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%d/%m/%Y %H:%M"):
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00")) if fmt is None else datetime.strptime(s, fmt)
        except ValueError:
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return None  # unknown time: kept, but it cannot count toward recurrence


def loosen(raw: Any) -> Any:
    """Map one row with everyday column names onto the version-1 event contract. Rows already in the contract
    pass through unchanged."""
    if not isinstance(raw, dict) or "__invalid__" in raw:
        return raw
    if raw.get("schema_version") == ingest.SCHEMA_VERSION and raw.get("action") and \
            (raw.get("content_ref") or raw.get("permalink")):
        return raw
    row = _lower_keys(raw)
    pick = {f: next((row[a] for a in names if row.get(a) not in (None, "", [])), None) for f, names in ALIASES.items()}
    action = ACTION_WORDS.get(str(pick["action"] or "save").strip().lower(), "save")
    url = str(pick["permalink"]).strip() if pick["permalink"] else None
    ref = pick["content_ref"] or url or (pick["title"] and f"note-{pick['title']}")
    tags = _list(pick["topic_hints"])
    if not tags:
        tags = _list(HASHTAG.findall(f"{pick['caption'] or ''} {pick['title'] or ''}"))
    return {
        "schema_version": ingest.SCHEMA_VERSION, "platform": "instagram", "origin": "manual_export",
        "event_id": str(row["event_id"]) if row.get("event_id") else None,
        "content_ref": str(ref)[:200] if ref else None, "permalink": url if url and url.startswith("http") else None,
        "action": action, "occurred_at": _time(pick["occurred_at"]),
        "title": str(pick["title"])[:200] if pick["title"] else None,
        "caption": str(pick["caption"])[:280] if pick["caption"] else None,
        "topic_hints": tags, "user_tags": _list(pick["user_tags"]),
        "content_kind": str(pick["content_kind"])[:40] if pick["content_kind"] else None,
    }


def _rows(path: Path) -> list[dict[str, Any]]:
    text = path.read_text(encoding="utf-8-sig")
    if path.suffix.lower() == ".csv":
        sample = text[:4096]
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
        except csv.Error:
            dialect = csv.excel
        return [dict(r) for r in csv.DictReader(io.StringIO(text), dialect=dialect)]
    if path.suffix.lower() == ".json":
        data = json.loads(text) if text.strip() else []
        if isinstance(data, dict) and not ({"events", "data", "likes_media_likes", "saved_saved_media"} & set(data)):
            lists = [v for v in data.values() if isinstance(v, list)]
            if lists:  # {"saves": [...]} or similar: use the first list of rows
                return lists[0]
    return ingest.parse_payload(text, path.name)


def _unpack(zp: Path, settings: Settings) -> Path:
    dest = settings.data_dir / settings.profile / "unpacked" / zp.stem
    if not dest.exists():
        dest.mkdir(parents=True)
        with zipfile.ZipFile(zp) as z:
            for m in z.infolist():  # refuse paths that would escape the destination
                target = (dest / m.filename).resolve()
                if dest.resolve() not in target.parents and target != dest.resolve():
                    raise ValueError(f"{zp.name}: unsafe path inside the zip")
            z.extractall(dest)
    return dest


def find_sources(folder: Path, settings: Settings) -> list[tuple[str, Path]]:
    """('export', path) for Instagram exports, ('file', path) for tabular files, in a stable order."""
    folder = Path(folder)
    out: list[tuple[str, Path]] = []
    roots: set[Path] = set()
    zips = sorted(p for p in folder.rglob("*.zip") if p.is_file())
    for base in [folder] + [_unpack(z, settings) for z in zips]:
        for f in sorted(base.rglob("*")):
            if f.name in (meta_export.SAVED.name, meta_export.LIKED.name):
                root = meta_export.export_root(f)
                if root and root not in roots:
                    roots.add(root)
                    out.append(("export", root))
    for base in [folder] + [settings.data_dir / settings.profile / "unpacked" / z.stem for z in zips]:
        for f in sorted(base.rglob("*")):
            if not f.is_file() or f.name.lower() in SKIP or f.name.startswith("."):
                continue
            if f.suffix.lower() not in FILE_TYPES:
                continue
            # Inside an Instagram export, read only the likes and saves files: never messages or account data.
            if any((p / EXPORT_DIR).is_dir() or p.name == EXPORT_DIR for p in f.parents) and f.name not in EXPORT_JSON:
                continue
            out.append(("file", f))
    return out


def load(store: Store, settings: Settings, folder: Path) -> dict[str, Any]:
    """Import everything in the folder, then rebuild links, interests and goals once."""
    from . import goals, graph, interest_map

    files, touched, totals = [], set(), {"accepted": 0, "duplicate": 0, "rejected": 0, "review": 0}
    for kind, path in find_sources(folder, settings):
        if kind == "export":
            rep = ingest.import_file(store, settings.profile, path)
        else:
            try:
                raws = [loosen(r) for r in _rows(path)]
            except (ValueError, json.JSONDecodeError, UnicodeDecodeError) as exc:
                files.append({"file": str(path), "error": f"could not read: {exc}"[:200]})
                continue
            if not raws:
                continue
            rep = ingest.import_events(store, settings.profile, raws, str(path), None)
        d = rep.as_dict()
        for k in totals:
            totals[k] += d.get(k) or 0
        touched |= rep.touched_content
        files.append({"file": str(path), **{k: d.get(k) for k in totals}, "reasons": d.get("reasons", [])[:3]})
    upd = graph.update(store, settings, touched) if touched else {"links": 0, "changed_clusters": []}
    proposals = goals.propose_goals(store, settings.profile)
    if totals["accepted"]:
        interest_map.rebuild_map(store, settings.profile)
    interests = store.query("MATCH (c:InterestCluster {status:'active'}) RETURN c.label AS label, c.score AS score "
                            "ORDER BY c.score DESC LIMIT 10")
    return {"folder": str(folder), "files": files, **totals, "links": upd.get("links", 0),
            "interests": [i["label"] for i in interests], "goal_proposals": len(proposals)}
