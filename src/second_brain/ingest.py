"""Muse / Instagram activity ingestion.

Accepted inputs, all mapped onto the version-1 event contract:
  * JSONL  - one event per line (the primary Muse file-inbox format)
  * JSON   - a list of events, or {"events": [...]} / {"data": [...]}
  * CSV    - one event per row; list fields separated by "|" or ";"
  * Accounts Center JSON (experimental) - `likes_media_likes` /
    `saved_saved_media` exports. Handles are dropped, so these rows usually
    land in the review queue until topics are supplied.

Normalization allow-lists fields. Recipients, DMs, handles, tracking
parameters, cookies and other account metadata never reach the store.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlsplit, urlunsplit

from .store import Store
from .tagging import FEATURE_VERSION, extract_cues, topics_for

SCHEMA_VERSION = 1
ACTIONS = {"save", "unsave", "like", "unlike", "share", "revisit", "capture"}
POSITIVE = {"save", "like", "share", "revisit", "capture"}
UNDO = {"unsave": "save", "unlike": "like"}
ORIGINS = {"muse_export", "muse_connector", "manual_export", "accounts_center", "demo_fixture", "local_sender"}
ALLOWED_FIELDS = {
    "schema_version", "platform", "origin", "event_id", "content_ref", "action", "occurred_at",
    "title", "topic_hints", "content_kind", "caption", "permalink", "user_tags", "cues",
    "creator_description", "visual_descriptors", "media_available",
}
LIST_FIELDS = {"topic_hints", "user_tags", "visual_descriptors", "cues"}
HANDLE_RE = re.compile(r"(?<![\w.])@[A-Za-z0-9_.]{2,30}")
MAX_ROWS = 50_000


@dataclass
class ImportReport:
    batch_id: str
    source: str
    accepted: int = 0
    duplicate: int = 0
    rejected: int = 0
    review: int = 0
    transitions: int = 0
    reasons: list[str] = field(default_factory=list)
    touched_content: set[str] = field(default_factory=set)

    def as_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id, "source": self.source, "accepted": self.accepted,
            "duplicate": self.duplicate, "rejected": self.rejected, "review": self.review,
            "transitions": self.transitions, "reasons": self.reasons[:50],
        }


class RejectedRow(Exception):
    pass


# ---------------------------------------------------------------- parsing
def parse_payload(text: str, filename: str = "") -> list[dict[str, Any]]:
    """Turn a file's text into raw event dicts (no normalization yet)."""
    name = filename.lower()
    stripped = text.lstrip("﻿").strip()
    if name.endswith(".csv"):
        return _parse_csv(stripped)
    if name.endswith(".jsonl") or (stripped and stripped[0] == "{" and "\n{" in stripped):
        rows = []
        for i, line in enumerate(stripped.splitlines(), 1):
            if not line.strip():
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                rows.append({"__invalid__": f"line {i}: not valid JSON"})
        return rows
    data = json.loads(stripped) if stripped else []
    if isinstance(data, dict):
        if "likes_media_likes" in data or "saved_saved_media" in data:
            return _parse_accounts_center(data)
        data = data.get("events") or data.get("data") or [data]
    if not isinstance(data, list):
        raise ValueError("JSON input must be a list of events")
    return data


def _parse_csv(text: str) -> list[dict[str, Any]]:
    rows = []
    for row in csv.DictReader(io.StringIO(text)):
        event: dict[str, Any] = {}
        for k, v in row.items():
            if k is None:
                continue
            k = k.strip()
            v = (v or "").strip()
            if k in LIST_FIELDS:
                event[k] = [p.strip() for p in re.split(r"[|;]", v) if p.strip()]
            elif k == "schema_version":
                event[k] = int(v) if v.isdigit() else v or None
            else:
                event[k] = v or None
        event.setdefault("schema_version", SCHEMA_VERSION)
        rows.append(event)
    return rows


def _parse_accounts_center(data: dict) -> list[dict[str, Any]]:
    out = []
    for item in data.get("likes_media_likes", []):
        for s in item.get("string_list_data", []):
            out.append({"schema_version": 1, "platform": "instagram", "origin": "accounts_center",
                        "action": "like", "permalink": s.get("href"), "content_ref": s.get("href"),
                        "occurred_at": _epoch(s.get("timestamp"))})
    for item in data.get("saved_saved_media", []):
        smd = item.get("string_map_data", {})
        s = smd.get("Saved on") or next(iter(smd.values()), {})
        out.append({"schema_version": 1, "platform": "instagram", "origin": "accounts_center",
                    "action": "save", "permalink": s.get("href"), "content_ref": s.get("href"),
                    "occurred_at": _epoch(s.get("timestamp"))})
    return out


def _epoch(ts: Any) -> str | None:
    try:
        return datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------- normalization
def _clean_url(url: str | None) -> str | None:
    if not url:
        return None
    parts = urlsplit(url.strip())
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None
    return urlunsplit(("https", parts.netloc.lower(), parts.path, "", ""))


def _clean_text(text: Any, limit: int) -> str | None:
    if not text:
        return None
    s = HANDLE_RE.sub("", str(text))
    s = re.sub(r"https?://\S+", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:limit] or None


def _parse_time(value: Any) -> str | None:
    if value in (None, "", "null"):
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError as exc:
        raise RejectedRow("occurred_at is not ISO-8601") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize(raw: dict[str, Any], trusted_origin: str | None = None) -> dict[str, Any]:
    """Allow-list and validate one raw row. Raises RejectedRow with a safe reason."""
    if "__invalid__" in raw:
        raise RejectedRow(raw["__invalid__"])
    if not isinstance(raw, dict):
        raise RejectedRow("row is not an object")
    if raw.get("schema_version") != SCHEMA_VERSION:
        raise RejectedRow("unsupported or missing schema_version")
    if (raw.get("platform") or "instagram") != "instagram":
        raise RejectedRow("platform must be instagram")
    action = str(raw.get("action") or "").lower()
    if action not in ACTIONS:
        raise RejectedRow("action not in allowed set")
    origin = trusted_origin or str(raw.get("origin") or "manual_export")
    if origin not in ORIGINS:
        raise RejectedRow("unknown origin")
    permalink = _clean_url(raw.get("permalink"))
    content_ref = raw.get("content_ref") or permalink
    if not content_ref:
        raise RejectedRow("missing content_ref and permalink")
    content_ref = _clean_url(content_ref) or str(content_ref).strip()[:200]
    event = {k: raw.get(k) for k in ALLOWED_FIELDS}
    event.update(
        schema_version=SCHEMA_VERSION, platform="instagram", origin=origin, action=action,
        content_ref=content_ref, permalink=permalink,
        occurred_at=_parse_time(raw.get("occurred_at")),
        title=_clean_text(raw.get("title"), 200),
        caption=_clean_text(raw.get("caption"), 280),
        creator_description=_clean_text(raw.get("creator_description"), 400),
        content_kind=(_clean_text(raw.get("content_kind"), 40) or None),
        event_id=(str(raw["event_id"])[:120] if raw.get("event_id") else None),
    )
    for k in LIST_FIELDS:
        v = event.get(k) or []
        if isinstance(v, str):
            v = [p for p in re.split(r"[|;,]", v) if p.strip()]
        event[k] = [(_clean_text(x, 80) if not isinstance(x, dict) else x) for x in v][:20]
        event[k] = [x for x in event[k] if x]
    return event


def dedupe_key(profile: str, event: dict[str, Any]) -> str:
    if event.get("event_id"):
        basis = f"{profile}|{event['origin']}|id|{event['event_id']}"
    else:
        basis = f"{profile}|{event['origin']}|{event['content_ref']}|{event['action']}|{event.get('occurred_at') or 'unknown'}"
    return "act-" + hashlib.sha1(basis.encode()).hexdigest()[:16]


def cross_source_key(event: dict[str, Any]) -> str:
    """Same current action on the same content at the same time, whatever the source."""
    basis = f"{event['content_ref']}|{event['action']}|{event.get('occurred_at') or 'unknown'}"
    return hashlib.sha1(basis.encode()).hexdigest()[:16]


def content_id(content_ref: str) -> str:
    return "content-" + hashlib.sha1(content_ref.encode()).hexdigest()[:12]


# ------------------------------------------------------------- persistence
def import_events(store: Store, profile: str, raws: Iterable[dict[str, Any]], source: str,
                  trusted_origin: str | None = None) -> ImportReport:
    raws = list(raws)
    batch_id = "batch-" + hashlib.sha1(f"{source}|{datetime.now(timezone.utc).isoformat()}".encode()).hexdigest()[:12]
    report = ImportReport(batch_id=batch_id, source=Path(source).name)
    if len(raws) > MAX_ROWS:
        report.rejected = len(raws)
        report.reasons.append(f"batch exceeds {MAX_ROWS} rows")
        return report

    events: list[dict[str, Any]] = []
    for i, raw in enumerate(raws, 1):
        try:
            events.append(normalize(raw, trusted_origin))
        except RejectedRow as exc:
            report.rejected += 1
            report.reasons.append(f"row {i}: {exc}")
        except Exception:  # noqa: BLE001 - never echo raw private input
            report.rejected += 1
            report.reasons.append(f"row {i}: malformed row")

    # Known times in order; unknown times last so transitions use known chronology.
    events.sort(key=lambda e: (e["occurred_at"] is None, e["occurred_at"] or ""))

    def body(tx) -> None:
        tx.query("MERGE (p:Profile {id:$p}) ON CREATE SET p.created_at=datetime()", {"p": profile})
        for ev in events:
            _persist_event(tx, profile, ev, report, batch_id)
        tx.query(
            "MATCH (p:Profile {id:$p}) CREATE (b:ImportBatch {id:$id, source:$src, at:datetime(), "
            "accepted:$a, duplicate:$d, rejected:$r, review:$rv, reasons:$reasons}) "
            "CREATE (p)-[:IMPORTED]->(b)",
            {"p": profile, "id": batch_id, "src": report.source, "a": report.accepted,
             "d": report.duplicate, "r": report.rejected, "rv": report.review, "reasons": report.reasons[:50]},
        )

    store.transaction(body)
    return report


def _persist_event(tx, profile: str, ev: dict[str, Any], report: ImportReport, batch_id: str) -> None:
    act_id = dedupe_key(profile, ev)
    xkey = cross_source_key(ev)
    exists = tx.one(
        "MATCH (a:Activity) WHERE a.id=$id OR (a.xkey=$x AND a.action IN ['save','like'] AND a.action=$action) "
        "RETURN a.id AS id LIMIT 1",
        {"id": act_id, "x": xkey, "action": ev["action"]},
    ) or tx.one("MATCH (t:Transition {id:$id}) RETURN t.id AS id", {"id": act_id})
    if exists:
        report.duplicate += 1
        return
    cid = content_id(ev["content_ref"])
    day = ev["occurred_at"][:10] if ev["occurred_at"] else None

    if ev["action"] in UNDO:
        _apply_undo(tx, profile, ev, cid, act_id, report, batch_id)
        return

    cues = extract_cues(ev)
    usable = [c for c in cues if c.kind != "format"]
    status = "active"
    review_reason = None
    if not usable:
        status, review_reason = "review", "no usable topic or cue"
    elif not ev.get("title"):
        review_reason = "missing title"

    tx.query(
        "MATCH (p:Profile {id:$p}) "
        "MERGE (c:Content {id:$cid}) ON CREATE SET c.content_ref=$ref, c.first_seen=datetime() "
        "SET c.title=coalesce($title, c.title), c.kind=coalesce($kind, c.kind), "
        "    c.permalink=coalesce($permalink, c.permalink), c.caption=coalesce($caption, c.caption), "
        "    c.media_available=coalesce($media, c.media_available, false) "
        "CREATE (a:Activity {id:$id, profile:$p, action:$action, origin:$origin, "
        "  occurred_at:$at, day:$day, active:true, status:$status, xkey:$x, batch_id:$batch, "
        "  event_id:$eid, schema_version:1, imported_at:datetime(), feature_version:$fv}) "
        "CREATE (p)-[:HAS_SIGNAL]->(a)-[:ON_CONTENT]->(c)",
        {"p": profile, "cid": cid, "ref": ev["content_ref"], "title": ev.get("title"),
         "kind": ev.get("content_kind"), "permalink": ev.get("permalink"), "caption": ev.get("caption"),
         "media": bool(ev.get("media_available")), "id": act_id, "action": ev["action"],
         "origin": ev["origin"], "at": ev["occurred_at"], "day": day, "status": status,
         "x": xkey, "batch": batch_id, "eid": ev.get("event_id"), "fv": FEATURE_VERSION},
    )
    tx.query(
        "MATCH (a:Activity {id:$id}) UNWIND $cues AS c "
        "MERGE (k:Cue {id:c.id}) ON CREATE SET k.name=c.name, k.kind=c.kind, k.generic=c.generic "
        "MERGE (a)-[r:HAS_CUE]->(k) SET r.method=c.method, r.evidence_type=c.evidence, "
        "  r.confidence=c.conf, r.feature_version=$fv",
        {"id": act_id, "fv": FEATURE_VERSION, "cues": [
            {"id": c.cue_id, "name": c.name, "kind": c.kind, "generic": c.generic,
             "method": c.method, "evidence": c.evidence_type, "conf": c.confidence} for c in cues]},
    )
    tx.query(
        "MATCH (a:Activity {id:$id}) UNWIND $topics AS t "
        "MERGE (k:Topic {id:t.id}) ON CREATE SET k.name=t.name, k.generic=t.generic "
        "MERGE (a)-[r:HAS_TOPIC]->(k) SET r.method='local_mapping', r.confidence=0.8, r.evidence_type='cue'",
        {"id": act_id, "topics": [{"id": i, "name": n, "generic": g} for i, n, g in topics_for(cues)]},
    )
    if review_reason:
        report.review += 1
        tx.query(
            "MATCH (a:Activity {id:$id}) MERGE (r:ReviewItem {id:$rid}) "
            "SET r.reason=$reason, r.kind='activity', r.open=true, r.at=datetime() MERGE (r)-[:ABOUT]->(a)",
            {"id": act_id, "rid": "review-" + act_id, "reason": review_reason},
        )
    report.accepted += 1
    report.touched_content.add(cid)


def _apply_undo(tx, profile, ev, cid, act_id, report, batch_id) -> None:
    target = UNDO[ev["action"]]
    tx.query(
        "CREATE (t:Transition {id:$id, action:$action, occurred_at:$at, origin:$origin, batch_id:$batch, content_id:$cid})",
        {"id": act_id, "action": ev["action"], "at": ev["occurred_at"], "origin": ev["origin"], "batch": batch_id, "cid": cid},
    )
    if ev["occurred_at"] is None:
        report.review += 1
        report.accepted += 1
        tx.query(
            "MERGE (r:ReviewItem {id:$rid}) SET r.reason=$reason, r.kind='transition', r.open=true, "
            "r.content_id=$cid, r.at=datetime()",
            {"rid": "review-" + act_id, "reason": f"{ev['action']} without timestamp: chronology ambiguous", "cid": cid},
        )
        return
    rows = tx.query(
        "MATCH (a:Activity {action:$target, active:true})-[:ON_CONTENT]->(c:Content {id:$cid}) "
        "RETURN a.id AS id, a.occurred_at AS at",
        {"target": target, "cid": cid},
    )
    earlier = [r for r in rows if r["at"] and r["at"] <= ev["occurred_at"]]
    ambiguous = [r for r in rows if not r["at"]]
    report.accepted += 1
    if ambiguous and not earlier:
        report.review += 1
        tx.query(
            "MERGE (r:ReviewItem {id:$rid}) SET r.reason=$reason, r.kind='transition', r.open=true, "
            "r.content_id=$cid, r.at=datetime()",
            {"rid": "review-" + act_id, "reason": f"{ev['action']} against an undated {target}", "cid": cid},
        )
        return
    for r in earlier:
        tx.query(
            "MATCH (a:Activity {id:$aid}), (t:Transition {id:$tid}) SET a.active=false, a.deactivated_at=$at "
            "CREATE (t)-[:ENDS]->(a)",
            {"aid": r["id"], "at": ev["occurred_at"], "tid": act_id},
        )
        report.transitions += 1
    report.touched_content.add(cid)


def import_file(store: Store, profile: str, path: Path, trusted_origin: str | None = None) -> ImportReport:
    from . import meta_export
    if Path(path).is_dir() or Path(path).suffix.lower() == ".html":
        try:
            raws = meta_export.parse_export(Path(path))
        except ValueError as exc:
            report = ImportReport(batch_id="batch-invalid", source=Path(path).name, rejected=1)
            report.reasons.append(str(exc))
            return report
        return import_events(store, profile, raws, str(path), trusted_origin or "accounts_center")
    text = Path(path).read_text(encoding="utf-8")
    try:
        raws = parse_payload(text, Path(path).name)
    except (ValueError, json.JSONDecodeError):
        report = ImportReport(batch_id="batch-invalid", source=Path(path).name, rejected=1)
        report.reasons.append("file is not valid JSON, JSONL or CSV")
        return report
    return import_events(store, profile, raws, str(path), trusted_origin)


def delete_content(store: Store, content_ref: str) -> int:
    """Remove private activity for one piece of content and its derived features."""
    cid = content_id(_clean_url(content_ref) or content_ref)

    def body(tx) -> int:
        n = tx.one("MATCH (a:Activity)-[:ON_CONTENT]->(c:Content {id:$cid}) RETURN count(a) AS n", {"cid": cid})["n"]
        tx.query("MATCH (a:Activity)-[:ON_CONTENT]->(c:Content {id:$cid}) "
                 "OPTIONAL MATCH (r:ReviewItem)-[:ABOUT]->(a) DETACH DELETE r, a", {"cid": cid})
        tx.query("MATCH (c:Content {id:$cid}) DETACH DELETE c", {"cid": cid})
        return n

    return store.transaction(body)
