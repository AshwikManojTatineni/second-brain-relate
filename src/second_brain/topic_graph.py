"""The proof behind one topic: every post, cue and repeat link that makes it, and owner strips.

`topic_graph` returns the topic's evidence as a small graph:
  topic -REPRESENTED_BY-> cue          (the cues that define it)
  post  -HAS_CUE-> cue                 (which posts carry those cues)
  post  -REPEATED_CUE_IN-> post        (the repeat links that formed the cluster)
  topic -SIMILAR_TO-> topic            (nearby interests, from the k-means map)

The owner can strip a post or a cue that does not belong:
  * post: the content leaves the topic (all its likes/saves).
  * cue:  the cue leaves the topic's defining cues, and posts that were in the topic
          only because of that cue leave with it. Refused for the last defining cue.
A strip is stored as a TopicStrip node and re-applied after every recluster, matched
to the rebuilt cluster by id or by cue overlap (Jaccard >= 0.5), like archives.
"""

from __future__ import annotations

import hashlib
from collections import Counter
from typing import Any

from .interests import _jaccard, resolve_cluster
from .store import Store

MAX_POSTS = 300
MAX_CUES = 24
MAX_REPEATS = 400
MATCH_OVERLAP = 0.5


def topic_graph(store: Store, profile: str, ref: str) -> dict[str, Any]:
    cl = resolve_cluster(store, profile, ref)
    cid = cl["id"]
    meta = store.one(
        "MATCH (cl:InterestCluster {id:$cl}) "
        "OPTIONAL MATCH (g:InterestGroup)-[:GROUPS]->(cl) "
        "RETURN cl.label AS label, cl.rep_cues AS rep, cl.size AS size, cl.days AS days, cl.first_day AS first_day, "
        "  cl.latest_day AS latest_day, cl.coherence AS coherence, coalesce(cl.origin,'graph') AS origin, "
        "  cl.kind AS kind, g.label AS grp",
        {"cl": cid},
    )
    posts = store.query(
        "MATCH (cl:InterestCluster {id:$cl})-[m:HAS_MEMBER]->(a:Activity)-[:ON_CONTENT]->(c:Content) "
        "OPTIONAL MATCH (a)-[:HAS_CUE]->(k:Cue) "
        "WITH c, collect(DISTINCT a.action) AS actions, min(a.day) AS day, collect(DISTINCT m.role) AS roles, "
        "     collect(DISTINCT CASE WHEN coalesce(k.generic,false) OR k.kind = 'format' THEN NULL ELSE k.name END) AS cues "
        "RETURN c.id AS id, c.title AS title, c.kind AS kind, c.permalink AS link, actions, day, "
        "       CASE WHEN 'core' IN roles THEN 'core' ELSE head(roles) END AS role, cues "
        "ORDER BY day DESC LIMIT $n",
        {"cl": cid, "n": MAX_POSTS},
    )
    rep = list(meta["rep"] or [])
    counts = Counter(k for p in posts for k in p["cues"])
    shown = rep[:MAX_CUES]
    for k, n in counts.most_common():
        if len(shown) >= MAX_CUES:
            break
        if n >= 2 and k not in shown:
            shown.append(k)
    shown_set = set(shown)
    cues = [{"name": k, "posts": counts.get(k, 0), "defining": k in rep} for k in shown]
    for p in posts:
        p["cues_shown"] = [k for k in p["cues"] if k in shown_set]
    repeats = store.query(
        "MATCH (cl:InterestCluster {id:$cl})-[:HAS_MEMBER]->(a1:Activity)-[r:REPEATED_CUE_IN]->(a2:Activity)"
        "<-[:HAS_MEMBER]-(cl) "
        "MATCH (a1)-[:ON_CONTENT]->(c1:Content), (a2)-[:ON_CONTENT]->(c2:Content) WHERE c1.id <> c2.id "
        "RETURN c1.id AS source, c2.id AS target, r.shared_cue_names AS shared, r.chronology AS chronology, "
        "       r.score AS score ORDER BY r.score DESC LIMIT $n",
        {"cl": cid, "n": MAX_REPEATS},
    )
    total_repeats = store.one(
        "MATCH (cl:InterestCluster {id:$cl})-[:HAS_MEMBER]->(a1:Activity)-[r:REPEATED_CUE_IN]->(a2:Activity)"
        "<-[:HAS_MEMBER]-(cl) RETURN count(r) AS n", {"cl": cid})["n"]
    nearby = store.query(
        "MATCH (cl:InterestCluster {id:$cl})-[r:SIMILAR_TO]-(o:InterestCluster) "
        "WHERE coalesce(o.archived,false) = false "
        "RETURN o.id AS id, o.label AS label, r.score AS score, r.shared AS shared ORDER BY r.score DESC",
        {"cl": cid},
    )
    strips = store.query(
        "MATCH (:Profile {id:$p})-[:STRIPPED]->(s:TopicStrip {cluster:$cl}) "
        "RETURN s.id AS id, s.kind AS kind, s.value AS value, s.title AS title, s.dropped AS dropped "
        "ORDER BY s.at DESC", {"p": profile, "cl": cid},
    )
    n_posts = store.one("MATCH (cl:InterestCluster {id:$cl})-[:HAS_MEMBER]->(:Activity)-[:ON_CONTENT]->(c:Content) "
                        "RETURN count(DISTINCT c) AS n", {"cl": cid})["n"]
    return {"id": cid, **meta, "n_posts": n_posts, "posts": posts, "cues": cues, "repeats": repeats, "total_repeats": total_repeats,
            "nearby": nearby, "strips": strips, "truncated": n_posts > len(posts)}


# ------------------------------------------------------------------ strips
def _refresh_stats(store: Store, cid: str) -> None:
    store.query(
        "MATCH (cl:InterestCluster {id:$cl}) OPTIONAL MATCH (cl)-[m:HAS_MEMBER]->(a:Activity)-[:ON_CONTENT]->(c:Content) "
        "WHERE m.role <> 'secondary' "  # same meaning as clustering: secondary posts support, core posts count
        "WITH cl, count(DISTINCT c) AS n, count(DISTINCT a.day) AS days, min(a.day) AS first, max(a.day) AS latest, "
        "     count(DISTINCT CASE WHEN a.occurred_at IS NULL THEN NULL ELSE c END) AS dated "
        "SET cl.size=n, cl.days=days, cl.first_day=first, cl.latest_day=latest, cl.dated=dated",
        {"cl": cid},
    )


def _drop_posts(store: Store, cid: str, content_ids: list[str]) -> list[str]:
    """Remove posts from the topic; returns the ones that were core members (restored as core on undo)."""
    if not content_ids:
        return []
    rows = store.query(
        "MATCH (cl:InterestCluster {id:$cl})-[m:HAS_MEMBER]->(a:Activity)-[:ON_CONTENT]->(c:Content) "
        "WHERE c.id IN $ids WITH m, c, m.role AS role DELETE m RETURN DISTINCT c.id AS id, role",
        {"cl": cid, "ids": content_ids},
    )
    return sorted({r["id"] for r in rows if r["role"] != "secondary"})


def _apply_cue(store: Store, cid: str, cue: str) -> tuple[list[str], list[str]]:
    """Remove a defining cue; drop posts that carried no other remaining defining cue."""
    cl = store.one("MATCH (cl:InterestCluster {id:$cl}) RETURN cl.rep_cues AS rep", {"cl": cid})
    rep = [k for k in (cl["rep"] or []) if k != cue]
    if not rep:
        return [], []
    store.query(
        "MATCH (cl:InterestCluster {id:$cl}) SET cl.rep_cues=$rep, cl.label=$label "
        "WITH cl OPTIONAL MATCH (cl)-[r:REPRESENTED_BY]->(k:Cue {name:$cue}) DELETE r",
        {"cl": cid, "rep": rep, "label": " + ".join(rep[:3]), "cue": cue},
    )
    rows = store.query(
        "MATCH (cl:InterestCluster {id:$cl})-[:HAS_MEMBER]->(a:Activity)-[:ON_CONTENT]->(c:Content) "
        "MATCH (a)-[:HAS_CUE]->(:Cue {name:$cue}) WITH DISTINCT c "
        "OPTIONAL MATCH (c)<-[:ON_CONTENT]-(:Activity)-[:HAS_CUE]->(o:Cue) WHERE o.name IN $rep "
        "WITH c, count(o) AS other WHERE other = 0 RETURN c.id AS id",
        {"cl": cid, "cue": cue, "rep": rep},
    )
    ids = [r["id"] for r in rows]
    return ids, _drop_posts(store, cid, ids)


def strip(store: Store, profile: str, ref: str, kind: str, value: str) -> dict[str, Any]:
    if kind not in ("post", "cue"):
        raise ValueError("kind must be 'post' or 'cue'")
    cl = resolve_cluster(store, profile, ref)
    cid = cl["id"]
    title = None
    if kind == "post":
        row = store.one(
            "MATCH (cl:InterestCluster {id:$cl})-[:HAS_MEMBER]->(:Activity)-[:ON_CONTENT]->(c:Content {id:$v}) "
            "RETURN c.title AS title LIMIT 1", {"cl": cid, "v": value})
        if not row:
            raise KeyError(f"{value} is not a post in this topic")
        title = row["title"]
        dropped = [value]
        core = _drop_posts(store, cid, dropped)
    else:
        rep = cl["rep_cues"] or []
        if value in rep and len(rep) == 1:
            raise ValueError("this is the topic's only defining cue; archive the topic instead")
        dropped, core = _apply_cue(store, cid, value) if value in rep else ([], [])
    sid = "strip-" + hashlib.sha1(f"{profile}|{cid}|{kind}|{value}".encode()).hexdigest()[:10]
    store.query(
        "MATCH (p:Profile {id:$p}) MERGE (s:TopicStrip {id:$s}) "
        "SET s.cluster=$cl, s.topic_cues=$cues, s.kind=$kind, s.value=$v, s.title=$title, s.dropped=$dropped, "
        "    s.dropped_core=$core, s.at=datetime() MERGE (p)-[:STRIPPED]->(s)",
        {"p": profile, "s": sid, "cl": cid, "cues": cl["rep_cues"] or [], "kind": kind, "v": value,
         "title": title, "dropped": dropped, "core": core},
    )
    _refresh_stats(store, cid)
    return {"strip": sid, "topic": cid, "kind": kind, "value": value, "posts_removed": len(dropped)}


def unstrip(store: Store, profile: str, strip_id: str) -> dict[str, Any]:
    s = store.one("MATCH (:Profile {id:$p})-[:STRIPPED]->(s:TopicStrip {id:$s}) "
                  "RETURN s.cluster AS cl, s.kind AS kind, s.value AS value, s.dropped AS dropped, s.topic_cues AS cues, "
                  "s.dropped_core AS core",
                  {"p": profile, "s": strip_id})
    if not s:
        raise KeyError(f"no strip {strip_id}")
    cid = s["cl"]
    if s["kind"] == "cue":
        cur = store.one("MATCH (cl:InterestCluster {id:$cl}) RETURN cl.rep_cues AS rep", {"cl": cid})
        if cur and s["value"] in (s["cues"] or []) and s["value"] not in (cur["rep"] or []):
            rep = [k for k in (s["cues"] or []) if k in set(cur["rep"] or []) | {s["value"]}]
            store.query(
                "MATCH (cl:InterestCluster {id:$cl}) SET cl.rep_cues=$rep, cl.label=$label "
                "WITH cl MATCH (k:Cue {name:$cue}) MERGE (cl)-[:REPRESENTED_BY]->(k)",
                {"cl": cid, "rep": rep, "label": " + ".join(rep[:3]), "cue": s["value"]})
    store.query(
        "MATCH (cl:InterestCluster {id:$cl}) MATCH (a:Activity {active:true})-[:ON_CONTENT]->(c:Content) "
        "WHERE c.id IN $ids MERGE (cl)-[r:HAS_MEMBER]->(a) "
        "ON CREATE SET r.role = CASE WHEN c.id IN $core THEN 'core' ELSE 'secondary' END, r.content_id=c.id, "
        "  r.restored=true",
        {"cl": cid, "ids": s["dropped"] or [], "core": s["core"] or []},
    )
    store.query("MATCH (s:TopicStrip {id:$s}) DETACH DELETE s", {"s": strip_id})
    _refresh_stats(store, cid)
    return {"restored": strip_id, "topic": cid, "posts_restored": len(s["dropped"] or [])}


def apply_strips(store: Store, profile: str) -> int:
    """Re-apply the owner's strips to rebuilt clusters (same id, or the best cue match)."""
    strips = store.query(
        "MATCH (:Profile {id:$p})-[:STRIPPED]->(s:TopicStrip) "
        "RETURN s.id AS id, s.cluster AS cl, s.topic_cues AS cues, s.kind AS kind, s.value AS value ORDER BY s.at",
        {"p": profile})
    if not strips:
        return 0
    live = store.query(
        "MATCH (:Profile {id:$p})-[:HAS_INTEREST]->(cl:InterestCluster) "
        "WHERE cl.status = 'active' OR cl.origin = 'user' RETURN cl.id AS id, cl.rep_cues AS cues", {"p": profile})
    ids = {c["id"] for c in live}
    touched: set[str] = set()
    for s in strips:
        target = s["cl"] if s["cl"] in ids else None
        if not target and live:
            best = max(live, key=lambda c: _jaccard(set(c["cues"] or []), set(s["cues"] or [])))
            if _jaccard(set(best["cues"] or []), set(s["cues"] or [])) >= MATCH_OVERLAP:
                target = best["id"]
        if not target:
            continue
        if target != s["cl"]:
            store.query("MATCH (s:TopicStrip {id:$s}) SET s.cluster=$cl", {"s": s["id"], "cl": target})
        if s["kind"] == "post":
            _drop_posts(store, target, [s["value"]])
        else:
            rep = store.one("MATCH (cl:InterestCluster {id:$cl}) RETURN cl.rep_cues AS rep", {"cl": target})["rep"] or []
            if s["value"] in rep and len(rep) > 1:
                dropped, core = _apply_cue(store, target, s["value"])
                if dropped:
                    store.query("MATCH (s:TopicStrip {id:$s}) "
                                "SET s.dropped = [x IN coalesce(s.dropped, []) WHERE NOT x IN $d] + $d, "
                                "    s.dropped_core = [x IN coalesce(s.dropped_core, []) WHERE NOT x IN $c] + $c",
                                {"s": s["id"], "d": dropped, "c": core})
        touched.add(target)
    for cid in touched:
        _refresh_stats(store, cid)
    return len(touched)
