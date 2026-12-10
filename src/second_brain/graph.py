"""Recurring-signal links and persistent interest clusters.

Relate retrieves a bounded neighbourhood around touched content; grouping and
the coherence check run locally; memberships, representative cues and scores
are written back to Relate. Only affected neighbourhoods are recomputed.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any

from relate.exceptions import DataError

from . import queries as Q
from .config import Settings
from .store import Store
from .tagging import FEATURE_VERSION, is_generic

ACTION_WEIGHT = {"save": 1.0, "capture": 0.8, "revisit": 0.6, "like": 0.5, "share": 0.35}
ANCHOR_COVERAGE = 0.75  # a representative cue must appear in >= 75% of members
NEIGHBOR_LIMIT = 200
FULL_SCOPE_AT = 300  # touched items beyond which recluster scopes the whole active graph


@dataclass
class Item:
    cid: str
    title: str | None
    kind: str | None
    acts: list[dict[str, Any]]
    cues: dict[str, dict[str, Any]]  # cue id -> cue

    @property
    def link_cues(self) -> set[str]:
        """Specific, non-format cues: the only ones that can establish a link."""
        return {k for k, c in self.cues.items() if not c["generic"] and c["kind"] != "format"}

    @property
    def score_cues(self) -> set[str]:
        return {k for k, c in self.cues.items() if not c["generic"]}

    @property
    def rep_activity(self) -> dict[str, Any]:
        dated = sorted((a for a in self.acts if a["at"]), key=lambda a: a["at"])
        if dated:
            return dated[0]
        return sorted(self.acts, key=lambda a: a["id"])[0]

    @property
    def first_at(self) -> str | None:
        return self.rep_activity["at"]

    @property
    def days(self) -> set[str]:
        return {a["day"] for a in self.acts if a["day"]}

    @property
    def strength(self) -> float:
        return max(ACTION_WEIGHT.get(a["action"], 0.0) for a in self.acts)


@dataclass
class Group:
    members: set[str]
    rep: list[str] = field(default_factory=list)
    support: list[str] = field(default_factory=list)
    secondary: set[str] = field(default_factory=set)


def _load_items(store: Store, ids: list[str]) -> dict[str, Item]:
    items = {}
    df = {r["id"]: r["df"] for r in store.query(
        "MATCH (k:Cue)<-[:HAS_CUE]-(:Activity {active:true, status:'active'})-[:ON_CONTENT]->(c:Content) "
        "RETURN k.id AS id, count(DISTINCT c) AS df")}
    for row in store.query(Q.CONTENT_SIGNALS, {"ids": ids}):
        cues = {}
        for c in row["cues"]:
            if not c.get("id"):
                continue
            c = dict(c)
            c["df"] = df.get(c["id"], 1)
            # The curated broad-tag list (plus EXTRA_GENERIC_TAGS) applies at every rebuild.
            c["generic"] = bool(c.get("generic")) or is_generic(c.get("name") or "")
            cues[c["id"]] = c
        acts = [a for a in row["acts"] if a.get("id")]
        if acts:
            items[row["cid"]] = Item(row["cid"], row["title"], row["kind"], acts, cues)
    return items


def match(a: Item, b: Item) -> tuple[float, set[str]]:
    shared_link = a.link_cues & b.link_cues
    if not shared_link:
        return 0.0, set()
    shared = a.score_cues & b.score_cues
    denom = math.sqrt(len(a.link_cues) * len(b.link_cues)) or 1.0
    format_bonus = 0.1 if (shared - shared_link) else 0.0
    return min(1.0, len(shared_link) / denom + format_bonus), shared


# ------------------------------------------------------------------ links
def relink(store: Store, settings: Settings, touched: set[str]) -> int:
    """Recompute REPEATED_CUE_IN edges for touched content against its neighbours."""
    if not touched:
        return 0
    neighbor_ids: set[str] = set(touched)
    for cid in touched:
        for row in store.query(Q.FIND_SIGNAL_NEIGHBORS, {"cid": cid, "limit": NEIGHBOR_LIMIT}):
            neighbor_ids.add(row["cid"])
    items = _load_items(store, sorted(neighbor_ids))
    edges = []
    for cid in sorted(touched):
        a = items.get(cid)
        if a is None:
            continue
        for other in sorted(neighbor_ids - {cid}):
            b = items.get(other)
            if b is None:
                continue
            score, shared = match(a, b)
            if score < settings.min_link_score:
                continue
            ra, rb = a.rep_activity, b.rep_activity
            if ra["at"] and rb["at"] and ra["at"] != rb["at"]:
                src, dst = (ra, rb) if ra["at"] < rb["at"] else (rb, ra)
                chron = "forward"
            else:
                src, dst = sorted([ra, rb], key=lambda x: x["id"])
                chron = "unknown"
            names = sorted(a.cues[k]["name"] for k in shared)
            edges.append({
                "src": src["id"], "dst": dst["id"], "score": round(score, 4), "chron": chron,
                "shared": sorted(shared), "names": names,
                "reason": f"shared specific cues: {', '.join(names)}",
            })

    def body(tx) -> int:
        tx.query(
            "MATCH (c:Content)<-[:ON_CONTENT]-(:Activity)-[r:REPEATED_CUE_IN]-() WHERE c.id IN $ids DELETE r",
            {"ids": sorted(touched)},
        )
        seen = set()
        for e in edges:
            key = tuple(sorted((e["src"], e["dst"])))
            if key in seen:
                continue
            seen.add(key)
            tx.query(
                "MATCH (a:Activity {id:$src}), (b:Activity {id:$dst}) "
                "MERGE (a)-[r:REPEATED_CUE_IN]->(b) "
                "SET r.score=$score, r.chronology=$chron, r.shared_cue_ids=$shared, "
                "    r.shared_cue_names=$names, r.reason=$reason, r.feature_version=$fv, r.at=datetime()",
                {**e, "fv": FEATURE_VERSION},
            )
        return len(seen)

    return store.transaction(body)


# --------------------------------------------------------------- clusters
def _coherent(members: set[str], items: dict[str, Item]) -> tuple[list[str], list[str]] | None:
    n = len(members)
    counts: dict[str, int] = {}
    for m in members:
        for k in items[m].link_cues:
            counts[k] = counts.get(k, 0) + 1
    def kind_rank(k: str) -> int:
        kind = next(items[m].cues[k]["kind"] for m in members if k in items[m].cues)
        return {"technique": 0, "topic": 1, "medium": 2, "aesthetic": 3}.get(kind, 4)

    def df(k: str) -> int:
        return next(items[m].cues[k]["df"] for m in members if k in items[m].cues)

    # Lead with cues whose profile-wide occurrences fall inside this cluster (precision), then the
    # more specific kind, then the rarer cue: a broad tag shared by stray members never leads.
    dated: dict[str, int] = {}
    for m in members:
        if items[m].days:
            for k in items[m].link_cues:
                dated[k] = dated.get(k, 0) + 1
    # Dated evidence establishes recurrence, undated evidence only supports discovery.
    rep = sorted((k for k, c in counts.items() if c / n >= ANCHOR_COVERAGE),
                 key=lambda k: (-round(counts[k] / max(1, df(k)), 3), kind_rank(k), -dated.get(k, 0), df(k), -counts[k], k))
    if not rep:
        return None
    if any(not (items[m].link_cues & set(rep)) for m in members):
        return None
    support = sorted((k for k, c in counts.items() if 0.5 <= c / n < ANCHOR_COVERAGE), key=lambda k: (-counts[k], k))
    return rep, support


def group(items: dict[str, Item], edges: list[tuple[str, str, float]]) -> list[Group]:
    """Edge-ordered agglomeration that refuses any merge failing the coherence check."""
    owner = {cid: cid for cid in items}
    groups: dict[str, set[str]] = {cid: {cid} for cid in items}
    for a, b, _ in sorted(edges, key=lambda e: (-e[2], e[0], e[1])):
        ga, gb = owner.get(a), owner.get(b)
        if ga is None or gb is None or ga == gb:
            continue
        merged = groups[ga] | groups[gb]
        if _coherent(merged, items) is None:
            continue  # weak chaining between otherwise unrelated content is refused
        groups[ga] = merged
        for m in groups.pop(gb):
            owner[m] = ga
    out = []
    for members in groups.values():
        if len(members) < 2:
            continue
        rep, support = _coherent(members, items) or ([], [])
        g = Group(members=set(members), rep=rep, support=support)
        # An activity may also contribute to another cluster when a different part supports it.
        for cid, it in items.items():
            if cid in members or not (it.link_cues & set(rep)):
                continue
            if all(k in it.link_cues for k in rep[:1]) and _coherent(members | {cid}, items):
                g.secondary.add(cid)
        out.append(g)
    return out


def _cluster_kind(rep: list[str], items: dict[str, Item], members: set[str]) -> str:
    kinds = set()
    for m in members:
        for k in rep:
            if k in items[m].cues:
                kinds.add(items[m].cues[k]["kind"])
    if len(kinds) == 1:
        return next(iter(kinds))
    return "combination"


def _score(members: set[str], rep: list[str], items: dict[str, Item], today: date) -> dict[str, Any]:
    days = set().union(*(items[m].days for m in members))
    dated = [m for m in members if items[m].days]
    sizes = len(members)
    coherence = sum(len(items[m].link_cues & set(rep)) / max(1, len(rep)) for m in members) / sizes
    latest = max(days) if days else None
    first = min(days) if days else None
    recency = 0.3
    if latest:
        age = (today - date.fromisoformat(latest)).days
        recency = math.exp(-max(age, 0) / 45)
    strength = sum(items[m].strength for m in members) / sizes
    specificity = 1.0  # representative cues are always specific
    score = (0.3 * min(sizes, 8) / 8 + 0.2 * min(len(days), 5) / 5 + 0.15 * specificity
             + 0.15 * coherence + 0.1 * recency + 0.1 * strength)
    return {"size": sizes, "dated": len(dated), "days": len(days), "first_day": first, "latest_day": latest,
            "coherence": round(coherence, 3), "recency": round(recency, 3), "strength": round(strength, 3),
            "score": round(score, 4)}


def recluster(store: Store, settings: Settings, touched: set[str], today: date | None = None) -> list[str]:
    """Recompute clusters in the neighbourhood of touched content. Returns changed cluster ids."""
    today = today or datetime.now(timezone.utc).date()
    profile = settings.profile
    if not touched:
        return []
    def whole_graph() -> tuple[set[str], list[str]]:
        # A bulk import touches most of the graph; walking 3-hop neighbourhoods from every
        # item costs more than taking the whole active graph as scope.
        everything = {r["id"] for r in store.query(
            "MATCH (:Activity {active:true})-[:ON_CONTENT]->(c:Content) RETURN DISTINCT c.id AS id")} | set(touched)
        return everything, [r["id"] for r in store.query(
            "MATCH (:Profile {id:$p})-[:HAS_INTEREST]->(cl:InterestCluster) "
            "WHERE coalesce(cl.origin,'graph') <> 'user' RETURN cl.id AS id", {"p": profile})]

    if len(touched) > FULL_SCOPE_AT:
        scope, old_clusters = whole_graph()
    else:
        try:
            scope, olds = set(touched), set()
            ids = sorted(touched)
            for i in range(0, len(ids), 50):
                part = {"ids": ids[i:i + 50]}
                scope |= {r["id"] for r in store.query(Q.GET_CLUSTER_NEIGHBORS, part) if r["id"]}
                for r in store.query(Q.GET_CLUSTER_MEMBERSHIP, part):
                    olds.add(r["id"])
                    scope.add(r["member"])
            old_clusters = sorted(olds)
        except DataError:  # densely linked items: the 3-hop walk outgrows the engine's value limit
            scope, old_clusters = whole_graph()
    items = _load_items(store, sorted(scope))
    edge_rows = store.query(
        "MATCH (a:Activity)-[r:REPEATED_CUE_IN]->(b:Activity), (a)-[:ON_CONTENT]->(ca:Content), (b)-[:ON_CONTENT]->(cb:Content) "
        "WHERE ca.id IN $ids AND cb.id IN $ids AND a.active AND b.active "
        "RETURN ca.id AS a, cb.id AS b, r.score AS s",
        {"ids": sorted(items)},
    )
    groups = group(items, [(r["a"], r["b"], r["s"]) for r in edge_rows])

    old = {}
    if old_clusters:
        for row in store.query(
            "MATCH (cl:InterestCluster)-[:HAS_MEMBER]->(:Activity)-[:ON_CONTENT]->(c:Content) "
            "WHERE cl.id IN $ids RETURN cl.id AS id, cl.revision AS rev, cl.members_sig AS sig, collect(DISTINCT c.id) AS members",
            {"ids": old_clusters},
        ):
            old[row["id"]] = row
    # Also consider every persisted cluster as a reuse candidate for stable ids.
    for row in store.query(
        "MATCH (p:Profile {id:$p})-[:HAS_INTEREST]->(cl:InterestCluster) "
        "WHERE NOT cl.id IN $ids AND coalesce(cl.origin,'graph') <> 'user' "
        "RETURN cl.id AS id, cl.revision AS rev, cl.members_sig AS sig, cl.member_content AS members",
        {"p": profile, "ids": old_clusters},
    ):
        old.setdefault(row["id"], row)

    assigned: dict[str, Group] = {}
    used = set()
    for g in sorted(groups, key=lambda g: (-len(g.members), sorted(g.members))):
        best, best_j = None, 0.0
        for oid, o in old.items():
            if oid in used:
                continue
            om = set(o["members"] or [])
            j = len(om & g.members) / max(1, len(om | g.members))
            if j > best_j:
                best, best_j = oid, j
        if best and best_j >= 0.4:
            cid = best
        else:
            basis = "|".join(g.rep[:2]) + "|" + min(g.members)
            cid = "cl-" + hashlib.sha1(f"{profile}|{basis}".encode()).hexdigest()[:10]
        used.add(cid)
        assigned[cid] = g

    stale = [oid for oid in old_clusters if oid not in assigned]

    def body(tx) -> list[str]:
        changed = []
        tx.query("MERGE (p:Profile {id:$p})", {"p": profile})
        for cid, g in assigned.items():
            all_members = g.members | g.secondary
            sig = hashlib.sha1("|".join(sorted(all_members)).encode()).hexdigest()[:12]
            prev = old.get(cid)
            rev = (prev["rev"] or 0) if prev else 0
            if not prev or prev.get("sig") != sig:
                rev += 1
                changed.append(cid)
            stats = _score(g.members, g.rep, items, today)
            ready = stats["dated"] >= settings.min_cluster_items and stats["days"] >= settings.min_cluster_days
            names = [items[next(m for m in g.members if k in items[m].cues)].cues[k]["name"] for k in g.rep]
            support_names = [items[next(m for m in g.members if k in items[m].cues)].cues[k]["name"] for k in g.support]
            tx.query(
                "MATCH (p:Profile {id:$p}) MERGE (cl:InterestCluster {id:$id}) "
                "ON CREATE SET cl.created_at=datetime() "
                "SET cl.label=$label, cl.rep_cues=$rep, cl.rep_cue_ids=$rep_ids, cl.support_cues=$support, "
                "    cl.kind=$kind, cl.size=$size, cl.dated=$dated, cl.days=$days, cl.first_day=$first, "
                "    cl.latest_day=$latest, cl.coherence=$coh, cl.recency=$rec, cl.strength=$str, "
                "    cl.score=$score, cl.research_ready=$ready, cl.status='active', cl.revision=$rev, "
                "    cl.members_sig=$sig, cl.member_content=$members, cl.feature_version=$fv, cl.updated_at=datetime() "
                "MERGE (p)-[:HAS_INTEREST]->(cl)",
                {"p": profile, "id": cid, "label": " + ".join(names[:3]), "rep": names, "rep_ids": g.rep,
                 "support": support_names, "kind": _cluster_kind(g.rep, items, g.members),
                 "size": stats["size"], "dated": stats["dated"], "days": stats["days"],
                 "first": stats["first_day"], "latest": stats["latest_day"], "coh": stats["coherence"],
                 "rec": stats["recency"], "str": stats["strength"], "score": stats["score"], "ready": ready,
                 "rev": rev, "sig": sig, "members": sorted(all_members), "fv": FEATURE_VERSION},
            )
            tx.query("MATCH (cl:InterestCluster {id:$id})-[m:HAS_MEMBER]->() DELETE m", {"id": cid})
            tx.query("MATCH (cl:InterestCluster {id:$id})-[m:CENTERED_ON|REPRESENTED_BY]->() DELETE m", {"id": cid})
            members = [{"aid": a["id"], "role": "core" if m in g.members else "secondary", "cid": m}
                       for m in sorted(all_members) for a in items[m].acts]
            tx.query(
                "MATCH (cl:InterestCluster {id:$id}) UNWIND $members AS m MATCH (a:Activity {id:m.aid}) "
                "MERGE (cl)-[r:HAS_MEMBER]->(a) SET r.role=m.role, r.content_id=m.cid",
                {"id": cid, "members": members},
            )
            tx.query(
                "MATCH (cl:InterestCluster {id:$id}) UNWIND $cues AS k MATCH (c:Cue {id:k}) "
                "MERGE (cl)-[:REPRESENTED_BY]->(c) "
                "WITH cl, c MATCH (t:Topic) WHERE t.name = c.name MERGE (cl)-[:CENTERED_ON]->(t)",
                {"id": cid, "cues": g.rep},
            )
        for oid in stale:
            tx.query(
                "MATCH (cl:InterestCluster {id:$id}) SET cl.status='stale', cl.research_ready=false, "
                "cl.revision=coalesce(cl.revision,0)+1, cl.updated_at=datetime() "
                "WITH cl OPTIONAL MATCH (cl)-[m:HAS_MEMBER]->() DELETE m",
                {"id": oid},
            )
            changed.append(oid)
        return changed

    return store.transaction(body)


def refresh_cue_support(store: Store) -> None:
    """Topics and cues seen on only one distinct content stay tentative."""
    store.query(
        "MATCH (k:Cue)<-[r:HAS_CUE]-(a:Activity {active:true})-[:ON_CONTENT]->(c:Content) "
        "WITH k, count(DISTINCT c) AS n SET k.support=n, k.tentative = n < 2"
    )
    store.query(
        "MATCH (t:Topic)<-[:HAS_TOPIC]-(a:Activity {active:true})-[:ON_CONTENT]->(c:Content) "
        "WITH t, count(DISTINCT c) AS n SET t.support=n, t.tentative = n < 2"
    )


def update(store: Store, settings: Settings, touched: set[str], today: date | None = None) -> dict[str, Any]:
    links = relink(store, settings, touched)
    changed = recluster(store, settings, touched, today)
    refresh_cue_support(store)
    from .interests import apply_archives
    apply_archives(store, settings.profile)
    from .topic_graph import apply_strips
    apply_strips(store, settings.profile)
    return {"links": links, "changed_clusters": changed}


def rebuild(store: Store, settings: Settings, today: date | None = None) -> dict[str, Any]:
    """Drop derived links and recompute every neighbourhood from stored activity."""
    ids = {r["id"] for r in store.query("MATCH (c:Content) RETURN c.id AS id")}
    store.query("MATCH ()-[r:REPEATED_CUE_IN]->() DELETE r")
    return update(store, settings, ids, today)


def clusters(store: Store, profile: str, cluster: str | None = None) -> list[dict[str, Any]]:
    return store.query(Q.CLUSTER_DETAIL, {"profile": profile, "cluster": cluster})


def evidence_paths(store: Store, cluster: str, limit: int = 5) -> list[dict[str, Any]]:
    return store.query(Q.EVIDENCE_PATHS, {"cluster": cluster, "limit": limit})
