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
        title = f"Approach guide: {focus}"
        rationale = (f"You kept coming back to posts sharing {', '.join(cues[:3])}. The guide researches how this "
                     f"approach is done, who has done it, and what similar approaches exist.")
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
    suggest_all(store, profile)
    return proposals


def suggest_all(store: Store, profile: str) -> int:
    """Make sure every suggested or kept topic lists its tasks."""
    ids = store.query("MATCH (:Profile {id:$p})-[:HAS_GOAL]->(g:GoalCard)-[:FOR_CLUSTER]->(cl:InterestCluster) "
                      "WHERE g.status IN ['proposed','confirmed'] RETURN DISTINCT cl.id AS id", {"p": profile})
    return sum(len(derive_questions(store, r["id"])) for r in ids)


def confirm_goal(store: Store, goal_id: str, title: str | None = None, tier: str | None = None,
                 keep_all: bool = True) -> dict[str, Any]:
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
    if keep_all:
        keep_suggestions(store, out["cluster"])
    return out


def question_templates(cluster: dict[str, Any], tier: str | None = None) -> list[tuple[str, str, float]]:
    """Every task suggested for one topic, phrased around the cues that define it.

    The owner keeps or declines each one; only kept tasks are researched. The
    approach-guide angles (how it is done, who did it, what is similar) come
    first, then the angles that fit the kind of evidence behind the topic.
    """
    cues = list(cluster.get("rep_cues") or [])
    if not cues:
        return []
    a = cues[0]
    focus = f"{cues[0]} with {cues[1]}" if len(cues) > 1 else a
    pair = f"{cues[0]} and {cues[1]}" if len(cues) > 1 else a
    kind = cluster.get("kind")
    out: list[tuple[str, str, float]] = [
        ("approach", f"How is {focus} done in practice: what defines this approach, and which techniques, "
                     f"tools and steps does it use?", 0.9),
        ("similar", f"What similar approaches to {focus} exist, and how do they compare in results, effort "
                    f"and limitations?", 0.8),
        ("precedent", f"Who has already done {focus} or something close to it (creators, projects, works), "
                      f"and what did each do differently?", 0.7),
    ]
    social = set(cluster.get("member_kinds") or {}) <= {"reel", "post", "unknown"} and bool(cluster.get("member_kinds"))
    if kind in ("aesthetic", "combination"):
        out.append(("identify", f"What are the defining traits and common names for designs combining {pair}, "
                                f"and how are they made?", 0.65))
        out.append(("reproduce", f"What workflows and materials reproduce {pair} reliably, and what are their "
                                 f"limitations?", 0.6))
    elif social:
        out.append(("identify", f"What are the key ideas, best long-form resources and notable recent developments "
                                f"in {a}?", 0.65))
        out.append(("deepen", f"What are good next steps to go deeper into {a} beyond short-form social media?", 0.6))
    else:
        out.append(("implement", f"How do practitioners implement {a}: key steps, common open-source tools and "
                                 f"tradeoffs?", 0.65))
        out.append(("limits", f"What are the main failure modes and limitations of {a}, and how are they "
                              f"mitigated?", 0.6))
    if len(cues) > 1 and kind not in ("aesthetic", "combination"):
        out.append(("combine", f"Where do {cues[0]} and {cues[1]} overlap, and what connects them?", 0.55))
    return out


def derive_questions(store: Store, cluster_id: str) -> list[str]:
    """Create the topic's suggested tasks; existing ones keep their status (kept, declined, answered).

    New tasks start as 'suggested': nothing is researched until the owner keeps it.
    """
    cl = store.one(
        "MATCH (cl:InterestCluster {id:$id})<-[:FOR_CLUSTER]-(g:GoalCard) WHERE g.status IN ['proposed','confirmed'] "
        "RETURN cl.rep_cues AS rep_cues, cl.kind AS kind, cl.revision AS crev, g.tier AS tier, g.revision AS grev "
        "ORDER BY CASE g.status WHEN 'confirmed' THEN 0 ELSE 1 END LIMIT 1",
        {"id": cluster_id},
    )
    if not cl:
        return []
    cl["member_kinds"] = _member_kinds(store, cluster_id)
    templates = question_templates(cl, cl["tier"])
    ids = ["q-" + hashlib.sha1(f"{cluster_id}|{k}|{t}".encode()).hexdigest()[:12] for k, t, _ in templates]
    # Only the current wording of each task is offered; an outdated suggestion nobody acted on retires.
    store.query(
        "MATCH (:InterestCluster {id:$cl})-[:MOTIVATES]->(q:Question {status:'suggested'}) "
        "WHERE q.origin IS NULL AND NOT q.id IN $ids SET q.status='retired', q.retired_at=datetime()",
        {"cl": cluster_id, "ids": ids})
    created = []
    for (kind, text, priority), qid in zip(templates, ids):
        row = store.one(
            "MATCH (cl:InterestCluster {id:$cl}) MERGE (q:Question {id:$id}) "
            "ON CREATE SET q.text=$text, q.kind=$kind, q.priority=$priority, q.status='suggested', q.cues=$cues, "
            "  q.created_at=datetime(), q.cluster_revision=$crev, q.goal_revision=$grev, q.new=true "
            "ON MATCH SET q.new=false "
            "MERGE (cl)-[:MOTIVATES]->(q) RETURN q.new AS new",
            {"cl": cluster_id, "id": qid, "text": text, "kind": kind, "priority": priority,
             "cues": cl["rep_cues"], "crev": cl["crev"], "grev": cl["grev"]},
        )
        if row and row["new"]:
            created.append(qid)
    return created


def keep_suggestions(store: Store, cluster_id: str) -> list[str]:
    """Keep every task still waiting on the topic (declined ones stay declined); returns the kept ids."""
    return [r["id"] for r in store.query(
        "MATCH (:InterestCluster {id:$cl})-[:MOTIVATES]->(q:Question {status:'suggested'}) "
        "SET q.status='open', q.kept_at=datetime() RETURN q.id AS id", {"cl": cluster_id})]


def add_open_question(store: Store, cluster_id: str, text: str, origin: str) -> str:
    qid = "q-" + hashlib.sha1(f"{cluster_id}|unknown|{text}".encode()).hexdigest()[:12]
    store.query(
        "MATCH (cl:InterestCluster {id:$cl}) MERGE (q:Question {id:$id}) "
        "ON CREATE SET q.text=$text, q.kind='unknown', q.priority=0.5, q.status='open', q.origin=$origin, "
        "  q.created_at=datetime(), q.cues=cl.rep_cues MERGE (cl)-[:MOTIVATES]->(q)",
        {"cl": cluster_id, "id": qid, "text": text[:300], "origin": origin},
    )
    return qid
