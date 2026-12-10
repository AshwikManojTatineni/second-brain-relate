"""K-means interest map: groups of related interests you can traverse in Relate / Neo4j.

Each current interest (discovered or owner-made, not archived) becomes a TF-IDF
vector over the specific cues of its member activity. Spherical k-means (cosine)
with k-means++ seeding and a fixed seed groups the vectors; k is chosen by the
best mean silhouette unless given. The result is written as plain graph data, so it
traverses the same way in embedded Relate, a self-hosted Neo4j or AuraDB Free
(which has no GDS plugin):

    (:Profile)-[:HAS_GROUP]->(:InterestGroup {label, top_cues, size, k, silhouette})
    (:InterestGroup)-[:GROUPS {similarity}]->(:InterestCluster)
    (:InterestCluster)-[:SIMILAR_TO {score, shared}]->(:InterestCluster)   # top-3 neighbours
    (:InterestCluster {kmeans_group, embedding})                         # 64-d signed-hash projection

`embedding` lets a Neo4j with the GDS plugin recompute the same grouping with
`gds.kmeans` / `gds.knn` (see neo4j/interest_map.cypher).
"""

from __future__ import annotations

import hashlib
import math
import random
import re
from collections import Counter
from typing import Any

from .store import Store
from .tagging import is_generic

SEED = 42
EMBED_DIM = 64
SIMILAR_TOP = 3
SIMILAR_MIN = 0.15
K_RANGE = (2, 24)

Vec = dict[str, float]


def _dot(a: Vec, b: Vec) -> float:
    if len(a) > len(b):
        a, b = b, a
    return sum(v * b.get(k, 0.0) for k, v in a.items())


def _norm(v: Vec) -> Vec:
    n = math.sqrt(sum(x * x for x in v.values())) or 1.0
    return {k: x / n for k, x in v.items()}


SPAM = re.compile(r"^(f+y+p+\w*|for ?you\w*|explore\w*|viral\w*|trending\w*|reels?\w*|insta\w*|tiktok\w*|likeforfollow\w*)$")
SMOOTH = 0.6  # weight of co-occurring cues; sparse hashtags alone rarely overlap between interests


def _ok(t: str | None) -> bool:
    return bool(t) and len(t) <= 30 and not SPAM.match(t) and not is_generic(t)


def vectors(store: Store, profile: str) -> tuple[dict[str, Vec], dict[str, str]]:
    """Per interest: TF-IDF over its specific cues (representative cues count double),
    smoothed with the cues those cues co-occur with across all activity, so two
    interests about the same subject group together even with different hashtags."""
    rows = store.query(
        "MATCH (:Profile {id:$p})-[:HAS_INTEREST]->(cl:InterestCluster) "
        "WHERE coalesce(cl.archived,false) = false AND (cl.status = 'active' OR cl.origin = 'user') "
        "OPTIONAL MATCH (cl)-[:HAS_MEMBER]->(a:Activity)-[:HAS_CUE]->(k:Cue) "
        "RETURN cl.id AS id, cl.label AS label, cl.rep_cues AS rep, collect(k.name) AS cues",
        {"p": profile},
    )
    acts = store.query(
        "MATCH (:Profile {id:$p})-[:HAS_SIGNAL]->(a:Activity {active:true})-[:HAS_CUE]->(k:Cue) "
        "RETURN collect(k.name) AS cues", {"p": profile})
    co: dict[str, Counter] = {}
    adf: Counter = Counter()
    for r in acts:
        cs = sorted({c for c in r["cues"] if _ok(c)})
        adf.update(cs)
        for i in cs:
            row = co.setdefault(i, Counter())
            row.update(j for j in cs if j != i)
    n_acts = max(1, len(acts))

    def context(t: str) -> Vec:
        row = co.get(t)
        if not row:
            return {}
        return _norm({j: c * math.log((1 + n_acts) / (1 + adf[j])) for j, c in row.most_common(40)})

    tf: dict[str, Counter] = {}
    labels = {}
    for r in rows:
        c = Counter(t for t in r["cues"] if _ok(t))
        for t in r["rep"] or []:
            if _ok(t):
                c[t] += 2
        if c:
            tf[r["id"]] = c
            labels[r["id"]] = r["label"]
    n = len(tf)
    df = Counter(k for c in tf.values() for k in c)
    out = {}
    for cid, c in tf.items():
        base = _norm({k: (1 + math.log(v)) * math.log((1 + n) / (1 + df[k])) + 1e-9 for k, v in c.items()})
        acc: Counter = Counter({k: (1 - SMOOTH) * w for k, w in base.items()})
        for k, w in base.items():
            for j, x in context(k).items():
                acc[j] += SMOOTH * w * x
        out[cid] = _norm(dict(acc))
    return out, labels


def _kmeans(ids: list[str], X: dict[str, Vec], k: int, rng: random.Random, iters: int = 30) -> dict[str, int]:
    # k-means++ seeding on cosine distance
    centers = [X[rng.choice(ids)]]
    while len(centers) < k:
        d = [max(0.0, 1 - max(_dot(X[i], c) for c in centers)) ** 2 for i in ids]
        total = sum(d)
        if total <= 0:
            centers.append(X[rng.choice(ids)])
            continue
        r, acc = rng.random() * total, 0.0
        for i, w in zip(ids, d):
            acc += w
            if acc >= r:
                centers.append(X[i])
                break
    assign: dict[str, int] = {}
    for _ in range(iters):
        new = {i: max(range(k), key=lambda j: (_dot(X[i], centers[j]), -j)) for i in ids}
        if new == assign:
            break
        assign = new
        for j in range(k):
            members = [X[i] for i in ids if assign[i] == j]
            if not members:  # re-seed an empty cluster with the worst-fitting point
                worst = min(ids, key=lambda i: _dot(X[i], centers[assign[i]]))
                centers[j] = X[worst]
                continue
            acc: Counter = Counter()
            for m in members:
                acc.update(m)
            centers[j] = _norm(dict(acc))
    return assign


def _silhouette(ids: list[str], X: dict[str, Vec], assign: dict[str, int], sim: dict[tuple[str, str], float]) -> float:
    groups: dict[int, list[str]] = {}
    for i in ids:
        groups.setdefault(assign[i], []).append(i)
    if len(groups) < 2:
        return -1.0
    total = 0.0
    for i in ids:
        own = [j for j in groups[assign[i]] if j != i]
        if not own:
            continue
        a = sum(1 - sim[(i, j)] for j in own) / len(own)
        b = min(sum(1 - sim[(i, j)] for j in g) / len(g) for gi, g in groups.items() if gi != assign[i])
        total += (b - a) / max(a, b, 1e-9)
    return total / len(ids)


def compute(X: dict[str, Vec], k: int | None = None) -> dict[str, Any]:
    ids = sorted(X)
    if len(ids) < 3:
        return {"k": 1 if ids else 0, "assign": {i: 0 for i in ids}, "silhouette": None}
    sim = {(a, b): _dot(X[a], X[b]) for a in ids for b in ids}
    candidates = [k] if k else range(K_RANGE[0], min(K_RANGE[1], len(ids) - 1) + 1)
    best = None
    for kk in candidates:
        assign = _kmeans(ids, X, kk, random.Random(SEED + kk))
        s = _silhouette(ids, X, assign, sim)
        if best is None or s > best["silhouette"] + 1e-9:
            best = {"k": kk, "assign": assign, "silhouette": round(s, 4)}
    best["sim"] = sim
    return best


def embed(v: Vec) -> list[float]:
    """Deterministic 64-d signed-hash projection of the sparse vector (for GDS / vector indexes)."""
    out = [0.0] * EMBED_DIM
    for k, x in v.items():
        h = hashlib.sha1(k.encode()).digest()
        out[h[0] % EMBED_DIM] += x if h[1] & 1 else -x
    n = math.sqrt(sum(x * x for x in out)) or 1.0
    return [round(x / n, 6) for x in out]


def rebuild_map(store: Store, profile: str, k: int | None = None) -> dict[str, Any]:
    X, labels = vectors(store, profile)
    res = compute(X, k)
    ids = sorted(X)
    groups: dict[int, list[str]] = {}
    for i in ids:
        groups.setdefault(res["assign"][i], []).append(i)
    group_rows, member_rows = [], []
    for gi, members in sorted(groups.items()):
        centroid: Counter = Counter()
        for m in members:
            centroid.update(X[m])
        top = [t for t, _ in centroid.most_common(4)]
        cen = _norm(dict(centroid))
        gid = "grp-" + hashlib.sha1(f"{profile}|{'|'.join(sorted(members))}".encode()).hexdigest()[:10]
        group_rows.append({"id": gid, "label": " · ".join(top[:3]), "top": top, "size": len(members), "idx": gi})
        member_rows += [{"g": gid, "cl": m, "idx": gi, "sim": round(_dot(X[m], cen), 4), "emb": embed(X[m])}
                        for m in members]
    edges = []
    sim = res.get("sim") or {}
    for a in ids:
        nbrs = sorted((b for b in ids if b != a), key=lambda b: -sim.get((a, b), 0.0))[:SIMILAR_TOP]
        for b in nbrs:
            s = sim.get((a, b), 0.0)
            if s < SIMILAR_MIN:
                continue
            shared = sorted(set(X[a]) & set(X[b]), key=lambda t: -(X[a][t] * X[b][t]))[:3]
            src, dst = (a, b) if a < b else (b, a)
            edges.append({"a": src, "b": dst, "s": round(s, 4), "shared": shared})
    edges = list({(e["a"], e["b"]): e for e in edges}.values())

    def body(tx) -> None:
        tx.query("MATCH (:Profile {id:$p})-[:HAS_GROUP]->(g:InterestGroup) DETACH DELETE g", {"p": profile})
        tx.query("MATCH (:Profile {id:$p})-[:HAS_INTEREST]->(cl:InterestCluster)-[r:SIMILAR_TO]-() DELETE r", {"p": profile})
        tx.query("MATCH (:Profile {id:$p})-[:HAS_INTEREST]->(cl:InterestCluster) REMOVE cl.kmeans_group", {"p": profile})
        tx.query(
            "MATCH (p:Profile {id:$p}) UNWIND $rows AS g "
            "CREATE (n:InterestGroup {id:g.id, label:g.label, top_cues:g.top, size:g.size, idx:g.idx, k:$k, "
            "  silhouette:$sil, method:'spherical_kmeans_tfidf', updated_at:datetime()}) "
            "CREATE (p)-[:HAS_GROUP]->(n)",
            {"p": profile, "rows": group_rows, "k": res["k"], "sil": res["silhouette"]},
        )
        tx.query(
            "UNWIND $rows AS m MATCH (g:InterestGroup {id:m.g}), (cl:InterestCluster {id:m.cl}) "
            "CREATE (g)-[:GROUPS {similarity:m.sim}]->(cl) SET cl.kmeans_group=m.idx, cl.embedding=m.emb",
            {"rows": member_rows},
        )
        tx.query(
            "UNWIND $rows AS e MATCH (a:InterestCluster {id:e.a}), (b:InterestCluster {id:e.b}) "
            "CREATE (a)-[:SIMILAR_TO {score:e.s, shared:e.shared}]->(b)",
            {"rows": edges},
        )

    store.transaction(body)
    return {"k": res["k"], "silhouette": res["silhouette"], "interests": len(ids), "groups": len(group_rows),
            "similar_edges": len(edges)}


def read_map(store: Store, profile: str) -> dict[str, Any]:
    groups = store.query(
        "MATCH (:Profile {id:$p})-[:HAS_GROUP]->(g:InterestGroup) "
        "OPTIONAL MATCH (g)-[m:GROUPS]->(cl:InterestCluster) "
        "OPTIONAL MATCH (goal:GoalCard)-[:FOR_CLUSTER]->(cl) WHERE goal.status IN ['proposed','confirmed'] "
        "WITH g, m, cl, collect({id:goal.id, status:goal.status, priority:coalesce(goal.priority,50)}) AS goals "
        "ORDER BY m.similarity DESC "
        "WITH g, collect({id:cl.id, label:cl.label, size:cl.size, similarity:m.similarity, "
        "  origin:coalesce(cl.origin,'graph'), goals:[x IN goals WHERE x.id IS NOT NULL]}) AS interests "
        "RETURN g.id AS id, g.label AS label, g.top_cues AS top_cues, g.size AS size, g.k AS k, "
        "  g.silhouette AS silhouette, interests ORDER BY g.size DESC, g.id",
        {"p": profile},
    )
    edges = store.query(
        "MATCH (:Profile {id:$p})-[:HAS_INTEREST]->(a:InterestCluster)-[r:SIMILAR_TO]->(b:InterestCluster) "
        "RETURN a.id AS source, b.id AS target, r.score AS score, r.shared AS shared",
        {"p": profile},
    )
    return {"groups": groups, "similar": edges}
