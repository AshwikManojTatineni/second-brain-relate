"""Goal cards (Watch / Learn / Do) and research questions derived from clusters.

Research goals come from the graph and validated cues, never from a preset
interest. A new or materially changed goal is proposed for review; once the
user confirms it, eligible questions can queue.
"""

from __future__ import annotations

import hashlib
import os
from typing import Any

from . import queries as Q
from .store import Store

FRESHNESS_DAYS = {"Watch": 7, "Learn": 90, "Do": 30}
DO_KINDS = {"tutorial", "demo", "tool_demo", "workflow"}
LEARN_KINDS = {"example", "showcase", "explainer", "review", "paper", "timelapse"}


class CueGoalResolver:
    """Proposes a goal-card change from typed cluster evidence and the current card."""

    def propose(self, cluster: dict[str, Any], current: dict[str, Any] | None) -> dict[str, Any] | None:
        kinds = cluster.get("member_kinds") or {}
        do = sum(n for k, n in kinds.items() if k in DO_KINDS)
        learn = sum(n for k, n in kinds.items() if k in LEARN_KINDS)
        tier = "Do" if do > learn else "Learn"
        if (cluster.get("recency") or 0) > 0.9 and cluster.get("size", 0) < 3:
            tier = "Watch"
        cues = list(cluster.get("rep_cues") or [])
        focus = " with ".join(cues[:2])
        if tier == "Do":
            title = f"Build with {focus}: implementation steps and tradeoffs"
            rationale = "Repeated saves of tutorials and tool demos about the same specific cues."
        else:
            title = f"Understand {focus}: what defines it and how it is made"
            rationale = "Repeated examples sharing specific cues, with few how-to sources among them."
        proposal = {"title": title, "tier": tier, "rationale": rationale, "public_scope": cues,
                    "freshness_days": FRESHNESS_DAYS[tier]}
        if current is None:
            return proposal
        prev = set(current.get("public_scope") or [])
        overlap = len(prev & set(cues)) / max(1, len(prev | set(cues)))
        if overlap < 0.5 or current.get("tier") != tier:
            return proposal  # material shift: propose a revision for review
        return None


def _member_kinds(store: Store, cluster_id: str) -> dict[str, int]:
    rows = store.query(
        "MATCH (cl:InterestCluster {id:$id})-[:HAS_MEMBER {role:'core'}]->(:Activity)-[:ON_CONTENT]->(c:Content) "
        "WITH DISTINCT c RETURN c.kind AS kind, count(*) AS n",
        {"id": cluster_id},
    )
    return {(r["kind"] or "unknown").replace(" ", "_"): r["n"] for r in rows}


def propose_goals(store: Store, profile: str, resolver: Any | None = None) -> list[dict[str, Any]]:
    if os.environ.get("GOAL_SUGGESTIONS", "on").strip().lower() in ("off", "0", "false", "no"):
        return []  # the owner sets goals by hand
    resolver = resolver or CueGoalResolver()
    proposals = []
    clusters = store.query(
        "MATCH (p:Profile {id:$p})-[:HAS_INTEREST]->(cl:InterestCluster {status:'active', research_ready:true}) "
        "WHERE coalesce(cl.archived,false) = false AND coalesce(cl.origin,'graph') <> 'user' "
        "RETURN cl.id AS id, cl.rep_cues AS rep_cues, cl.size AS size, cl.recency AS recency, cl.revision AS revision",
        {"p": profile},
    )
    for cl in clusters:
        cards = store.query(Q.GET_GOAL_CONTEXT, {"profile": profile, "cluster": cl["id"]})
        if any(c["status"] in ("proposed", "dismissed") for c in cards):
            continue  # one open suggestion at a time; a dismissed one is not offered again
        current = next((c for c in cards if c["status"] == "confirmed"), None)
        proposal = resolver.propose({**cl, "member_kinds": _member_kinds(store, cl["id"])}, current)
        if proposal is None:
            continue
        rev = max([c["revision"] for c in cards] or [0]) + 1
        gid = f"goal-{cl['id'][3:]}-r{rev}"
        store.query(
            "MATCH (p:Profile {id:$p}), (cl:InterestCluster {id:$cl}) "
            "MERGE (g:GoalCard {id:$id}) SET g.revision=$rev, g.status='proposed', g.title=$title, g.tier=$tier, "
            "  g.rationale=$rationale, g.public_scope=$scope, g.freshness_days=$fresh, g.cluster_revision=$crev, "
            "  g.proposed_at=datetime() "
            "MERGE (p)-[:HAS_GOAL]->(g) MERGE (g)-[:FOR_CLUSTER]->(cl)",
            {"p": profile, "cl": cl["id"], "id": gid, "rev": rev, "title": proposal["title"], "tier": proposal["tier"],
             "rationale": proposal["rationale"], "scope": proposal["public_scope"],
             "fresh": proposal["freshness_days"], "crev": cl["revision"]},
        )
        proposals.append({"id": gid, "cluster": cl["id"], **proposal, "revision": rev})
    return proposals


def confirm_goal(store: Store, goal_id: str, title: str | None = None, tier: str | None = None) -> dict[str, Any]:
    if tier and tier not in FRESHNESS_DAYS:
        raise ValueError("tier must be Watch, Learn or Do")

    def body(tx) -> dict[str, Any]:
        g = tx.one("MATCH (g:GoalCard {id:$id})-[:FOR_CLUSTER]->(cl) RETURN g.status AS status, cl.id AS cl", {"id": goal_id})
        if not g:
            raise KeyError(f"no goal card {goal_id}")
        tx.query(
            "MATCH (g:GoalCard {status:'confirmed'})-[:FOR_CLUSTER]->(:InterestCluster {id:$cl}) WHERE g.id <> $id "
            "SET g.status='superseded', g.superseded_at=datetime()",
            {"cl": g["cl"], "id": goal_id},
        )
        tx.query(
            "MATCH (g:GoalCard {id:$id}) SET g.status='confirmed', g.confirmed_at=datetime(), "
            "g.title=coalesce($title, g.title), g.tier=coalesce($tier, g.tier), "
            "g.freshness_days=CASE WHEN $tier IS NULL THEN g.freshness_days ELSE $fresh END",
            {"id": goal_id, "title": title, "tier": tier, "fresh": FRESHNESS_DAYS.get(tier or "", 30)},
        )
        return {"goal": goal_id, "cluster": g["cl"]}

    out = store.transaction(body)
    derive_questions(store, out["cluster"])
    return out


def question_templates(cluster: dict[str, Any], tier: str) -> list[tuple[str, str, float]]:
    cues = list(cluster.get("rep_cues") or [])
    if not cues:
        return []
    a = cues[0]
    pair = f"{cues[0]} and {cues[1]}" if len(cues) > 1 else a
    kind = cluster.get("kind")
    out: list[tuple[str, str, float]] = []
    social = set(cluster.get("member_kinds") or {}) <= {"reel", "post", "unknown"} and bool(cluster.get("member_kinds"))
    if social and tier != "Do" and kind not in ("aesthetic",):
        # Interests discovered from feed activity (reels/posts), not maker projects.
        out.append(("identify", f"What are the key ideas, best long-form resources and notable recent developments in {a}?", 0.9))
        out.append(("deepen", f"What are good next steps to go deeper into {a} beyond short-form social media?", 0.7))
        if len(cues) > 1:
            out.append(("combine", f"Where do {cues[0]} and {cues[1]} overlap, and what connects them?", 0.6))
        return out
    if kind in ("aesthetic", "combination"):
        out.append(("identify", f"What are the defining traits and common names for designs combining {pair}, "
                                 f"and how are they made?", 0.9))
        out.append(("reproduce", f"What workflows and materials reproduce {pair} reliably, and what are their limitations?", 0.7))
    elif tier == "Do":
        out.append(("implement", f"How do practitioners implement {a}: key steps, common open-source tools and tradeoffs?", 0.9))
        out.append(("limits", f"What are the main failure modes and limitations of {a}, and how are they mitigated?", 0.7))
    else:
        out.append(("identify", f"What is {a}, what problem does it solve, and how is it typically achieved?", 0.9))
        out.append(("reproduce", f"What are the practical steps and materials to reproduce {a}?", 0.7))
    if len(cues) > 1 and kind not in ("aesthetic", "combination"):
        out.append(("combine", f"How is {cues[0]} combined with {cues[1]} in practice?", 0.6))
    return out


def derive_questions(store: Store, cluster_id: str) -> list[str]:
    """Create questions from representative cues; existing questions are kept, not duplicated."""
    cl = store.one(
        "MATCH (cl:InterestCluster {id:$id})<-[:FOR_CLUSTER]-(g:GoalCard {status:'confirmed'}) "
        "RETURN cl.rep_cues AS rep_cues, cl.kind AS kind, cl.revision AS crev, g.tier AS tier, g.revision AS grev",
        {"id": cluster_id},
    )
    if not cl:
        return []
    cl["member_kinds"] = _member_kinds(store, cluster_id)
    created = []
    for kind, text, priority in question_templates(cl, cl["tier"]):
        qid = "q-" + hashlib.sha1(f"{cluster_id}|{kind}|{text}".encode()).hexdigest()[:12]
        row = store.one(
            "MATCH (cl:InterestCluster {id:$cl}) MERGE (q:Question {id:$id}) "
            "ON CREATE SET q.text=$text, q.kind=$kind, q.priority=$priority, q.status='open', q.cues=$cues, "
            "  q.created_at=datetime(), q.cluster_revision=$crev, q.goal_revision=$grev, q.new=true "
            "ON MATCH SET q.new=false "
            "MERGE (cl)-[:MOTIVATES]->(q) RETURN q.new AS new",
            {"cl": cluster_id, "id": qid, "text": text, "kind": kind, "priority": priority,
             "cues": cl["rep_cues"], "crev": cl["crev"], "grev": cl["grev"]},
        )
        if row and row["new"]:
            created.append(qid)
    return created


def add_open_question(store: Store, cluster_id: str, text: str, origin: str) -> str:
    qid = "q-" + hashlib.sha1(f"{cluster_id}|unknown|{text}".encode()).hexdigest()[:12]
    store.query(
        "MATCH (cl:InterestCluster {id:$cl}) MERGE (q:Question {id:$id}) "
        "ON CREATE SET q.text=$text, q.kind='unknown', q.priority=0.5, q.status='open', q.origin=$origin, "
        "  q.created_at=datetime(), q.cues=cl.rep_cues MERGE (cl)-[:MOTIVATES]->(q)",
        {"cl": cluster_id, "id": qid, "text": text[:300], "origin": origin},
    )
    return qid
