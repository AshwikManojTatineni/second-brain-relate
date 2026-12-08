"""Owner control over interests and goals.

Suggestions are optional. The owner can:
  * add a goal of their own (topics, tier, title) without any suggestion;
  * ask their own questions under any goal;
  * dismiss suggested goals, one or all, and turn suggestions off
    (GOAL_SUGGESTIONS=off);
  * archive an interest that is outdated, and restore it later.

Archiving is an owner decision, so rebuilds never undo it. Discovered clusters
are recomputed from activity and may change id, so an archive is also stored
as an ArchivedInterest with its cues. Any future cluster centred on the same
cues (Jaccard >= 0.5) is archived again automatically. Owner-created
interests (origin 'user') are never touched by reclustering.
"""

from __future__ import annotations

import hashlib
from typing import Any

from . import goals
from .store import Store
from .tagging import norm

REARCHIVE_OVERLAP = 0.5


def _jaccard(a: set[str], b: set[str]) -> float:
    return len(a & b) / max(1, len(a | b))


def resolve_cluster(store: Store, profile: str, ref: str) -> dict[str, Any]:
    """A cluster by id, goal id or exact label (case-insensitive)."""
    rows = store.query(
        "MATCH (:Profile {id:$p})-[:HAS_INTEREST]->(cl:InterestCluster) "
        "OPTIONAL MATCH (g:GoalCard)-[:FOR_CLUSTER]->(cl) "
        "WITH cl, collect(g.id) AS goals "
        "WHERE cl.id = $ref OR toLower(cl.label) = toLower($ref) OR $ref IN goals "
        "RETURN cl.id AS id, cl.label AS label, cl.rep_cues AS rep_cues, cl.origin AS origin, cl.archived AS archived, cl.archived_by AS archived_by",
        {"p": profile, "ref": ref},
    )
    if not rows:
        raise KeyError(f"no interest or goal matches {ref!r}")
    if len(rows) > 1:
        raise KeyError(f"{ref!r} matches {len(rows)} interests; use the cluster id")
    return rows[0]


# ------------------------------------------------------------------ goals
def add_user_goal(store: Store, profile: str, title: str, topics: list[str], tier: str = "Learn",
                  questions: list[str] | None = None) -> dict[str, Any]:
    """A confirmed goal the owner defined, with its own interest node and questions."""
    if tier not in goals.FRESHNESS_DAYS:
        raise ValueError("tier must be Watch, Learn or Do")
    cues = [norm(t) for t in topics if norm(t)]
    if not cues:
        raise ValueError("give at least one topic")
    title = (title or "").strip()[:200] or f"Learn about {' and '.join(cues[:2])}"
    key = hashlib.sha1(f"{profile}|user|{'|'.join(sorted(cues))}".encode()).hexdigest()[:10]
    cid, gid = f"cl-user-{key}", f"goal-user-{key}"

    def body(tx) -> None:
        tx.query(
            "MERGE (p:Profile {id:$p}) MERGE (cl:InterestCluster {id:$cl}) "
            "ON CREATE SET cl.created_at=datetime(), cl.revision=1 "
            "SET cl.origin='user', cl.label=$label, cl.rep_cues=$cues, cl.kind='topic', cl.status='active', "
            "    cl.research_ready=true, cl.archived=false, cl.score=coalesce(cl.score, 1.0), cl.updated_at=datetime() "
            "MERGE (p)-[:HAS_INTEREST]->(cl)",
            {"p": profile, "cl": cid, "label": " + ".join(cues[:3]), "cues": cues},
        )
        # Evidence: the owner's existing activity that carries any of these cues.
        tx.query(
            "MATCH (cl:InterestCluster {id:$cl}) OPTIONAL MATCH (cl)-[m:HAS_MEMBER]->() DELETE m",
            {"cl": cid},
        )
        tx.query(
            "MATCH (cl:InterestCluster {id:$cl}) "
            "MATCH (:Profile {id:$p})-[:HAS_SIGNAL]->(a:Activity {active:true, status:'active'})-[:HAS_CUE]->(k:Cue) "
            "WHERE k.name IN $cues "
            "WITH cl, a MATCH (a)-[:ON_CONTENT]->(c:Content) "
            "MERGE (cl)-[r:HAS_MEMBER]->(a) SET r.role='user_match', r.content_id=c.id",
            {"p": profile, "cl": cid, "cues": cues},
        )
        tx.query(
            "MATCH (cl:InterestCluster {id:$cl}) OPTIONAL MATCH (cl)-[:HAS_MEMBER]->(a:Activity) "
            "WITH cl, count(DISTINCT a) AS n, count(DISTINCT a.day) AS days, min(a.day) AS first, max(a.day) AS latest, "
            "     sum(CASE WHEN a.occurred_at IS NULL THEN 0 ELSE 1 END) AS dated "
            "SET cl.size=n, cl.days=days, cl.first_day=first, cl.latest_day=latest, cl.dated=dated, "
            "    cl.coherence=1.0, cl.recency=1.0, cl.strength=1.0",
            {"cl": cid},
        )
        tx.query(
            "MATCH (p:Profile {id:$p}), (cl:InterestCluster {id:$cl}) "
            "OPTIONAL MATCH (old:GoalCard {status:'confirmed'})-[:FOR_CLUSTER]->(cl) WHERE old.id <> $g "
            "SET old.status='superseded' "
            "WITH DISTINCT p, cl MERGE (g:GoalCard {id:$g}) "
            "SET g.revision=1, g.status='confirmed', g.origin='user', g.title=$title, g.tier=$tier, "
            "    g.rationale='Set by the owner.', g.public_scope=$cues, g.freshness_days=$fresh, "
            "    g.confirmed_at=datetime() "
            "MERGE (p)-[:HAS_GOAL]->(g) MERGE (g)-[:FOR_CLUSTER]->(cl)",
            {"p": profile, "cl": cid, "g": gid, "title": title, "tier": tier, "cues": cues,
             "fresh": goals.FRESHNESS_DAYS[tier]},
        )

    store.transaction(body)
    created = goals.derive_questions(store, cid)
    for q in questions or []:
        created.append(goals.add_open_question(store, cid, q, "owner"))
    n = store.one("MATCH (cl:InterestCluster {id:$cl}) RETURN cl.size AS n", {"cl": cid})["n"]
    return {"goal": gid, "cluster": cid, "topics": cues, "tier": tier, "evidence": n, "questions": created}


def ask(store: Store, profile: str, ref: str, text: str) -> str:
    cl = resolve_cluster(store, profile, ref)
    if not text.strip():
        raise ValueError("question is empty")
    return goals.add_open_question(store, cl["id"], text.strip(), "owner")


def dismiss(store: Store, profile: str, goal_id: str | None = None, all_proposed: bool = False) -> int:
    if not goal_id and not all_proposed:
        raise ValueError("name a goal or use all_proposed")
    row = store.one(
        "MATCH (:Profile {id:$p})-[:HAS_GOAL]->(g:GoalCard {status:'proposed'}) "
        "WHERE $all OR g.id = $g SET g.status='dismissed', g.dismissed_at=datetime() RETURN count(g) AS n",
        {"p": profile, "g": goal_id, "all": all_proposed},
    )
    if goal_id and not all_proposed and not row["n"]:
        raise KeyError(f"{goal_id} is not a proposed goal")
    return row["n"]


# ---------------------------------------------------------------- archive
def archive(store: Store, profile: str, ref: str, reason: str | None = None) -> dict[str, Any]:
    cl = resolve_cluster(store, profile, ref)
    aid = "arch-" + hashlib.sha1(f"{profile}|{cl['id']}".encode()).hexdigest()[:10]

    def body(tx) -> int:
        tx.query(
            "MATCH (p:Profile {id:$p}) MERGE (x:ArchivedInterest {id:$a}) "
            "SET x.cues=$cues, x.label=$label, x.cluster=$cl, x.reason=$reason, x.at=datetime() "
            "MERGE (p)-[:ARCHIVED]->(x)",
            {"p": profile, "a": aid, "cues": cl["rep_cues"] or [], "label": cl["label"], "cl": cl["id"],
             "reason": (reason or "")[:200] or None},
        )
        tx.query("MATCH (cl:InterestCluster {id:$cl}) SET cl.archived=true, cl.archived_by=$a, cl.archived_at=datetime()",
                 {"cl": cl["id"], "a": aid})
        return tx.one(
            "MATCH (g:GoalCard)-[:FOR_CLUSTER]->(:InterestCluster {id:$cl}) WHERE g.status IN ['proposed','confirmed'] "
            "SET g.prev_status=g.status, g.status='archived' RETURN count(g) AS n", {"cl": cl["id"]})["n"]

    n = store.transaction(body)
    return {"archived": cl["id"], "label": cl["label"], "goals_archived": n}


def restore(store: Store, profile: str, ref: str) -> dict[str, Any]:
    cl = resolve_cluster(store, profile, ref)

    def body(tx) -> int:
        tx.query(
            "MATCH (:Profile {id:$p})-[:ARCHIVED]->(x:ArchivedInterest) "
            "WHERE x.cluster = $cl OR x.id = $by DETACH DELETE x",
            {"p": profile, "cl": cl["id"], "by": cl.get("archived_by") or ""},
        )
        tx.query("MATCH (cl:InterestCluster {id:$cl}) SET cl.archived=false REMOVE cl.archived_by, cl.archived_at",
                 {"cl": cl["id"]})
        return tx.one(
            "MATCH (g:GoalCard {status:'archived'})-[:FOR_CLUSTER]->(:InterestCluster {id:$cl}) "
            "SET g.status=coalesce(g.prev_status,'proposed') REMOVE g.prev_status RETURN count(g) AS n",
            {"cl": cl["id"]})["n"]

    n = store.transaction(body)
    return {"restored": cl["id"], "label": cl["label"], "goals_restored": n}


def apply_archives(store: Store, profile: str) -> list[str]:
    """Re-archive rebuilt clusters that centre on the cues of an archived interest."""
    archived = store.query("MATCH (:Profile {id:$p})-[:ARCHIVED]->(x:ArchivedInterest) RETURN x.id AS id, x.cues AS cues",
                           {"p": profile})
    if not archived:
        return []
    hits = []
    for cl in store.query(
        "MATCH (:Profile {id:$p})-[:HAS_INTEREST]->(cl:InterestCluster) "
        "WHERE coalesce(cl.archived,false) = false AND coalesce(cl.origin,'graph') <> 'user' "
        "RETURN cl.id AS id, cl.rep_cues AS cues", {"p": profile}):
        cues = set(cl["cues"] or [])
        best = max(archived, key=lambda x: _jaccard(cues, set(x["cues"] or [])))
        if cues and _jaccard(cues, set(best["cues"] or [])) >= REARCHIVE_OVERLAP:
            store.query(
                "MATCH (cl:InterestCluster {id:$cl}) SET cl.archived=true, cl.archived_by=$a, cl.archived_at=datetime() "
                "WITH cl MATCH (g:GoalCard)-[:FOR_CLUSTER]->(cl) WHERE g.status IN ['proposed','confirmed'] "
                "SET g.prev_status=g.status, g.status='archived'",
                {"cl": cl["id"], "a": best["id"]})
            hits.append(cl["id"])
    return hits


def list_interests(store: Store, profile: str, archived: bool = False) -> list[dict[str, Any]]:
    return store.query(
        "MATCH (:Profile {id:$p})-[:HAS_INTEREST]->(cl:InterestCluster) "
        "WHERE coalesce(cl.archived,false) = $arch AND (cl.status = 'active' OR cl.origin = 'user') "
        "OPTIONAL MATCH (g:GoalCard)-[:FOR_CLUSTER]->(cl) WHERE g.status IN ['proposed','confirmed','archived'] "
        "RETURN cl.id AS id, cl.label AS label, coalesce(cl.origin,'graph') AS origin, cl.size AS size, "
        "       cl.score AS score, cl.latest_day AS latest_day, collect(g.id + ' [' + g.status + ']') AS goals "
        "ORDER BY origin DESC, cl.score DESC",
        {"p": profile, "arch": archived},
    )
