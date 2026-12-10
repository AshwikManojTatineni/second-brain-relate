"""Orchestration: rank gaps, plan, approve egress, research, verify, commit, brief, feedback.

Network work runs outside any database transaction. Results are reconciled
against the current goal revision before one transaction commits the run,
sources, claims and the incremental brief revision.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import Any

from . import egress, goals
from . import queries as Q
from .config import Settings, redact
from .features import CueFeatureExtractor
from .research import ProviderError, build_provider
from .research.base import ResearchProvider
from .store import Store
from .taste import (Candidate, Comparison, TasteContext, TrainingSnapshot, load_head, most_informative_pair,
                    save_and_promote)
from .verify import NoSecondModel, verify_claim

MAX_CLAIMS_PER_RUN = 8


PRIORITY_SPAN = 4.0  # score points at priority 0 or 100


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


# ------------------------------------------------------------ freshness
def mark_stale(store: Store, profile: str, now: datetime | None = None) -> list[str]:
    """Answered questions whose newest verified claim is past the goal's freshness become gaps."""
    now = now or _now()
    rows = store.query(
        "MATCH (p:Profile {id:$p})-[:HAS_GOAL]->(g:GoalCard {status:'confirmed'})-[:FOR_CLUSTER]->(:InterestCluster)"
        "-[:MOTIVATES]->(q:Question {status:'answered'})-[:ANSWERED_BY]->(c:Claim {status:'verified'}) "
        "RETURN q.id AS id, g.freshness_days AS fresh, max(c.verified_at) AS latest",
        {"p": profile},
    )
    stale = [r["id"] for r in rows if r["latest"] and r["latest"] < _iso(now - timedelta(days=r["fresh"] or 30))]
    if stale:
        store.query("MATCH (q:Question) WHERE q.id IN $ids SET q.status='stale', q.stale_at=$at",
                    {"ids": stale, "at": _iso(now)})
    return stale


# ------------------------------------------------------------ candidates
def _signals(store: Store, gap: dict[str, Any]) -> dict[str, Any]:
    cl = store.one(
        "MATCH (cl:InterestCluster {id:$id}) OPTIONAL MATCH (cl)-[:HAS_MEMBER {role:'core'}]->(a:Activity) "
        "RETURN cl.size AS size, cl.days AS days, cl.coherence AS coherence, cl.recency AS recency, "
        "       collect(a.action) AS actions",
        {"id": gap["cluster_id"]},
    ) or {}
    votes = store.one(
        "OPTIONAL MATCH (f1:Feedback {winner_question:$q}) WITH count(f1) AS qw "
        "OPTIONAL MATCH (f2:Feedback {loser_question:$q}) WITH qw, count(f2) AS ql "
        "OPTIONAL MATCH (f3:Feedback {winner_cluster:$cl}) WITH qw, ql, count(f3) AS cw "
        "OPTIONAL MATCH (f4:Feedback {loser_cluster:$cl}) RETURN qw, ql, cw, count(f4) AS cll",
        {"q": gap["id"], "cl": gap["cluster_id"]},
    ) or {"qw": 0, "ql": 0, "cw": 0, "cll": 0}
    runs = store.one("MATCH (r:ResearchRun)-[:INVESTIGATES]->(:Question {id:$q}) RETURN count(r) AS n", {"q": gap["id"]})
    actions = cl.get("actions") or []
    return {
        "n_activities": len(actions), "n_save": actions.count("save"), "n_like": actions.count("like"),
        "n_share": actions.count("share"), "n_revisit": actions.count("revisit"),
        "cluster_size": cl.get("size", 0), "cluster_days": cl.get("days", 0),
        "coherence": cl.get("coherence", 0.0), "recency": cl.get("recency", 0.0), "cue_specificity": 1.0,
        "goal_confirmed": True, "priority": gap.get("priority") or 0.5,
        "researched_before": (runs or {}).get("n", 0) > 0,
        "votes_for": votes["qw"] + 0.5 * votes["cw"], "votes_against": votes["ql"] + 0.5 * votes["cll"],
    }


def candidates(store: Store, settings: Settings, limit: int = 20) -> tuple[list[dict[str, Any]], list[Candidate]]:
    gaps = store.query(Q.FIND_RESEARCH_GAPS, {"profile": settings.profile, "limit": limit})
    fx = CueFeatureExtractor()
    cands = [Candidate(g["id"], fx.extract(_signals(store, g)), g["cluster_id"]) for g in gaps]
    return gaps, cands


def rank_gaps(store: Store, settings: Settings, limit: int = 20) -> dict[str, Any]:
    loaded = load_head(settings.models_dir, settings.taste_head, settings.profile)
    gaps, cands = candidates(store, settings, limit)
    ctx = TasteContext(settings.profile)
    ranked = loaded.head.rank(ctx, cands)
    by_id = {g["id"]: g for g in gaps}
    out = []
    for r in ranked:
        g = by_id[r.id]
        # The owner's priority slider is applied outside the taste head, so no learned
        # model can overrule it: 50 is neutral, 0 and 100 move a goal by -/+PRIORITY_SPAN.
        adj = round(PRIORITY_SPAN * (float(g.get("goal_priority") or 50) - 50) / 50, 4)
        reasons = ([f"owner_priority:{adj:+.2f}"] if adj else []) + list(r.reason_codes)
        out.append({**g, "score": round(r.score + adj, 6), "head_score": r.score, "uncertainty": r.uncertainty,
                    "reasons": reasons, "head_version": r.head_version})
    out.sort(key=lambda x: (-x["score"], x["id"]))
    return {
        "head": loaded.active, "requested_head": loaded.requested, "artifact": loaded.artifact,
        "fallback": loaded.fallback_reason, "ranked": out,
    }


# --------------------------------------------------------------- research
def run_research(store: Store, settings: Settings, backend: str, approve: bool = False,
                 question_id: str | None = None, provider: ResearchProvider | None = None,
                 now: datetime | None = None, log=print) -> dict[str, Any]:
    now = now or _now()
    mark_stale(store, settings.profile, now)
    # A named question is looked up among every kept one, not only the top of the queue.
    ranking = rank_gaps(store, settings, 1000 if question_id else 20)
    if ranking["fallback"]:
        log(f"taste head: {ranking['fallback']} -> using {ranking['head']}")
    gaps = ranking["ranked"]
    if question_id:
        gaps = [g for g in gaps if g["id"] == question_id]
    if not gaps:
        return {"status": "no_gaps", "message": "Every question under a confirmed goal is answered and fresh."}
    gap = gaps[0]

    # 1. Plan locally: rubric, budget, reason, goal revision.
    plan = {
        "query": gap["text"], "budget": {"max_sources": 6, "max_claims": MAX_CLAIMS_PER_RUN},
        "reason": f"{gap['status']} question ranked first by {ranking['head']} ({', '.join(gap['reasons'][:2])})",
        "rubric": [f"answers: {gap['text']}", f"goal tier: {gap['tier']}", "public, citable sources only",
                   "claims must quote their source"],
        "goal_revision": gap["goal_revision"],
    }

    # The owner's direction for this topic steers the search and the reading; sources they
    # marked off-topic are never read again for it.
    steer = store.one(
        "MATCH (cl:InterestCluster {id:$cl}) OPTIONAL MATCH (d:TopicDirection {cluster:$cl, active:true}) "
        "WITH cl, d ORDER BY d.at RETURN coalesce(cl.excluded_sources, []) AS excluded, collect(d.text) AS directions",
        {"cl": gap["cluster_id"]}) or {"excluded": [], "directions": []}
    search_text = gap["text"] + (f"\nFocus, as the owner asked: {'; '.join(steer['directions'])}" if steer["directions"] else "")

    # 2. Approve egress: a fresh payload built from allowed public fields, then tripwired.
    from .research.base import SEARCH_PROMPT

    request = egress.OutboundRequest(question=search_text, provider=settings.research_provider if backend == "live" else "replay",
                                     purpose="public web research for an approved, generic question",
                                     prompts={"search": SEARCH_PROMPT.format(question=search_text)})
    markers = egress.private_markers(store)
    try:
        egress.check_question(gap["text"])
        egress.tripwire(json.dumps(request.preview()), markers)
    except egress.EgressBlocked as exc:
        egress.audit(settings, request, f"blocked: {exc}", False)
        return {"status": "blocked", "message": str(exc), "question": gap["id"]}
    ok, decision = egress.approve(settings, gap, approve)
    egress.audit(settings, request, decision, ok)
    if not ok:
        return {"status": "awaiting_approval", "message": decision, "preview": request.preview(), "question": gap["id"]}

    run_id = "run-" + hashlib.sha1(f"{gap['id']}|{_iso(now)}|{backend}".encode()).hexdigest()[:12]
    cluster_rev = store.one("MATCH (cl:InterestCluster {id:$id}) RETURN cl.revision AS r", {"id": gap["cluster_id"]})["r"]
    base_run = {"id": run_id, "q": gap["id"], "goal": gap["goal_id"], "cl": gap["cluster_id"], "backend": backend,
                "grev": gap["goal_revision"], "crev": cluster_rev, "query": gap["text"], "at": _iso(now),
                "plan": json.dumps(plan), "ranking": json.dumps([{"id": r["id"], "score": r["score"]} for r in ranking["ranked"][:5]]),
                "head": ranking["head"], "search_text": search_text, "directions": steer["directions"],
                "found": "[]", "rejected": "[]"}

    # 3. Network work outside any transaction.
    usage: dict[str, Any] = {}
    try:
        provider = provider or build_provider(settings, backend)
        base_run["provider"], base_run["model"] = provider.name, provider.model
        search = provider.search(search_text)
        usage["search"] = search.usage
        excluded = set(steer["excluded"])
        search.sources = [c for c in search.sources if c.url not in excluded]
        base_run["found"] = json.dumps([{"url": c.url, "title": c.title} for c in search.sources][:12])
        passages = provider.passages(search_text, search.sources, gap.get("cues") or [])
        passages = [p for p in passages if p.url not in excluded]
        if not passages:
            raise ProviderError("No eligible public passage could be retrieved from the grounded sources; "
                                "no claim was extracted.")
        synth_prompt_preview = f"question + {len(passages)} public passages with temporary ids {[p.source_id for p in passages]}"
        from .research.base import SYNTHESIS_PROMPT

        block = "\n\n".join(f"[{p.source_id}] {p.title} ({p.locator})\n{p.text}" for p in passages)
        egress.tripwire(SYNTHESIS_PROMPT.format(question=search_text, passages=block), markers, patterns=False)
        synthesis = provider.synthesize(search_text, passages)
        usage["synthesis"] = synthesis.usage
        used = getattr(provider, "used", None) or {}
        if used:  # record the models that actually answered (search may fall back to another model)
            base_run["model"] = " / ".join(f"{k}: {v}" for k, v in used.items())
    except (ProviderError, egress.EgressBlocked) as exc:
        _record_failed_run(store, settings, base_run, redact(exc))
        raise ProviderError(redact(exc)) from None

    # 4. Verify deterministically.
    by_sid = {p.source_id: p for p in passages}
    second = NoSecondModel()
    results = []
    for draft in synthesis.claims[:MAX_CLAIMS_PER_RUN]:
        v = verify_claim(draft, by_sid)
        if v.status == "verified" and v.passage is not None and second.review(draft, v.passage) == "reject":
            v.status = "pending_review"
        results.append((draft, v))
    # What the agent read but did not keep, so the owner can review its reading later.
    base_run["rejected"] = json.dumps([
        {"source_id": d.source_id, "url": by_sid[d.source_id].url if d.source_id in by_sid else None,
         "claim": d.claim[:400], "evidence": d.evidence[:400], "label": d.rea_label, "reasons": v.reasons[:4],
         "status": v.status}
        for d, v in results if v.status in ("rejected", "open_question")])

    # 5. Reconcile against the current goal revision, then commit in one transaction.
    current = store.one(
        "MATCH (g:GoalCard {id:$g}) OPTIONAL MATCH (g)-[:FOR_CLUSTER]->(cl) RETURN g.status AS status, cl.status AS cl_status",
        {"g": gap["goal_id"]},
    )
    goal_changed = not current or current["status"] != "confirmed" or current["cl_status"] != "active"
    out = _commit_run(store, settings, base_run, gap, results, passages, search, usage, goal_changed, now)
    out["preview"] = request.preview()
    out["plan"] = plan
    out["ranking"] = ranking
    out["synth_input"] = synth_prompt_preview
    if goal_changed:
        out["note"] = "goal changed while the run was in flight: results kept pending review under the original revision"
    return out


def _record_failed_run(store: Store, settings: Settings, run: dict[str, Any], error: str) -> None:
    store.query(
        "MATCH (p:Profile {id:$p}), (q:Question {id:$q}) "
        "MERGE (r:ResearchRun {id:$id}) SET r.status='failed', r.error=$err, r.backend=$backend, r.search_text=$st, "
        "  r.provider=$provider, r.model=$model, r.started_at=$at, r.query=$query, r.successful=false "
        "MERGE (p)-[:RAN]->(r) MERGE (r)-[:INVESTIGATES]->(q)",
        {"p": settings.profile, "q": run["q"], "id": run["id"], "err": error[:500], "backend": run["backend"],
         "provider": run.get("provider", settings.research_provider), "model": run.get("model", settings.gemini_model),
         "at": run["at"], "query": run["query"], "st": run.get("search_text")},
    )


def _commit_run(store, settings, run, gap, results, passages, search, usage, goal_changed, now) -> dict[str, Any]:
    verified_at = _iso(now)

    def body(tx) -> dict[str, Any]:
        tx.query(
            "MATCH (p:Profile {id:$p}), (q:Question {id:$q}), (g:GoalCard {id:$goal}), (cl:InterestCluster {id:$cl}) "
            "MERGE (r:ResearchRun {id:$id}) "
            "SET r.status=$status, r.backend=$backend, r.provider=$provider, r.model=$model, r.started_at=$at, "
            "    r.query=$query, r.goal_revision=$grev, r.cluster_revision=$crev, r.plan=$plan, r.ranking=$ranking, "
            "    r.head=$head, r.usage=$usage, r.search_queries=$sq, r.successful=true, r.label=$label, "
            "    r.search_text=$search_text, r.directions=$directions, r.found=$found, r.rejected=$rejected "
            "MERGE (p)-[:RAN]->(r) MERGE (r)-[:INVESTIGATES]->(q) MERGE (r)-[:UNDER_GOAL]->(g) "
            "WITH r, cl MATCH (cl)-[:HAS_MEMBER]->(a:Activity) MERGE (r)-[:CONSIDERED]->(a)",
            {**run, "p": settings.profile, "status": "pending_review" if goal_changed else "completed",
             "usage": json.dumps(usage), "sq": search.search_queries[:5],
             "label": "LIVE" if run["backend"] == "live" else "REPLAY (recorded fixture)"},
        )
        # Save every passage the agent read, linked to its source, so the reading can be reviewed.
        for p in passages:
            psid = "src-" + hashlib.sha1(p.url.encode()).hexdigest()[:12]
            tx.query(
                "MATCH (r:ResearchRun {id:$run}) MERGE (s:Source {id:$sid}) ON CREATE SET s.first_seen=$at, s.url=$url, "
                "  s.title=$title, s.origin=$origin, s.retrieved_at=$ret "
                "MERGE (rp:ReadPassage {id:$id}) SET rp.run=$run, rp.ref=$ref, rp.url=$url, rp.title=$title, "
                "  rp.locator=$loc, rp.text=$text, rp.origin=$origin, rp.retrieved_at=$ret "
                "MERGE (r)-[:READ]->(rp) MERGE (rp)-[:FROM]->(s)",
                {"run": run["id"], "sid": psid, "id": f"rp-{run['id'][4:]}-{p.source_id}", "ref": p.source_id, "url": p.url,
                 "title": p.title[:200], "loc": p.locator, "text": p.text[:2000], "origin": p.origin,
                 "ret": p.retrieved_at, "at": verified_at})
        summary = {"verified": 0, "pending_review": 0, "rejected": 0, "open_question": 0}
        claims_out = []
        for draft, v in results:
            summary[v.status] += 1
            if v.status in ("rejected", "open_question"):
                if v.status == "open_question":
                    claims_out.append({"status": v.status, "claim": draft.claim})
                else:
                    claims_out.append({"status": v.status, "claim": draft.claim, "reasons": v.reasons})
                continue
            p = v.passage
            status = "pending_review" if goal_changed else v.status
            sid = "src-" + hashlib.sha1(p.url.encode()).hexdigest()[:12]
            cid = "claim-" + hashlib.sha1(f"{gap['id']}|{p.url}|{draft.evidence.strip().lower()}".encode()).hexdigest()[:14]
            tx.query(
                "MERGE (s:Source {id:$sid}) ON CREATE SET s.first_seen=$at "
                "SET s.url=$url, s.title=$title, s.origin=$origin, s.retrieved_at=$ret",
                {"sid": sid, "url": p.url, "title": p.title[:200], "origin": p.origin, "ret": p.retrieved_at, "at": verified_at},
            )
            exists = tx.one("MATCH (c:Claim {id:$id}) RETURN c.id AS id", {"id": cid})
            tx.query(
                "MATCH (q:Question {id:$q}), (s:Source {id:$sid}), (r:ResearchRun {id:$run}) "
                "MERGE (c:Claim {id:$id}) ON CREATE SET c.created_at=$at, c.run_id=$run "
                "SET c.text=$text, c.status=$status, c.rea_label=$label, c.limitations=$lim, c.aspect=$aspect, "
                "    c.polarity=$pol, c.verified_at=$at, c.question_id=$q, c.checks=$checks, c.backend=$backend "
                "MERGE (q)-[:ANSWERED_BY]->(c) "
                "MERGE (c)-[e:SUPPORTED_BY]->(s) SET e.locator=$loc, e.excerpt=$ev "
                "MERGE (r)-[:PRODUCED]->(c)",
                {"q": gap["id"], "sid": sid, "run": run["id"], "id": cid, "at": verified_at, "text": draft.claim[:600],
                 "status": status, "label": draft.rea_label, "lim": draft.limitations[:300],
                 "aspect": draft.aspect.lower()[:60], "pol": draft.polarity, "checks": v.reasons,
                 "backend": run["backend"], "loc": p.locator, "ev": draft.evidence[:600]},
            )
            claims_out.append({"status": status, "claim": draft.claim, "source": p.url, "locator": p.locator,
                               "evidence": draft.evidence, "rea_label": draft.rea_label, "duplicate": bool(exists)})
        # Unknowns stay explicit as open questions.
        for draft, v in results:
            if v.status == "open_question" and draft.claim.strip():
                qid = "q-" + hashlib.sha1(f"{gap['cluster_id']}|unknown|{draft.claim}".encode()).hexdigest()[:12]
                tx.query(
                    "MATCH (cl:InterestCluster {id:$cl}) MERGE (q:Question {id:$id}) "
                    "ON CREATE SET q.text=$text, q.kind='unknown', q.priority=0.4, q.status='open', "
                    "  q.origin=$run, q.created_at=$at, q.cues=cl.rep_cues MERGE (cl)-[:MOTIVATES]->(q)",
                    {"cl": gap["cluster_id"], "id": qid, "text": draft.claim[:300], "run": run["id"], "at": verified_at},
                )
        # Question status: disputed if verified claims disagree on an aspect; answered if any verified.
        rows = tx.query(
            "MATCH (q:Question {id:$q})-[:ANSWERED_BY]->(c:Claim {status:'verified'}) "
            "RETURN c.aspect AS aspect, collect(DISTINCT c.polarity) AS pols, count(c) AS n",
            {"q": gap["id"]},
        )
        disputed = any({"supports", "contradicts"} <= set(r["pols"]) for r in rows if r["aspect"])
        n_verified = sum(r["n"] for r in rows)
        new_status = "disputed" if disputed else ("answered" if n_verified and not goal_changed else gap["status"])
        tx.query("MATCH (q:Question {id:$q}) SET q.status=$s, q.last_run=$run", {"q": gap["id"], "s": new_status, "run": run["id"]})
        return {"run": run["id"], "status": "pending_review" if goal_changed else "completed", "summary": summary,
                "claims": claims_out, "question": gap["id"], "question_text": gap["text"],
                "question_status": new_status, "cluster": gap["cluster_id"], "provider": run.get("provider"),
                "model": run.get("model"), "backend": run["backend"], "usage": usage}

    result = store.transaction(body)
    result["brief"] = update_brief(store, gap["cluster_id"], now)
    return result


# ------------------------------------------------------------------ brief
def update_brief(store: Store, cluster_id: str, now: datetime | None = None) -> dict[str, Any]:
    now = now or _now()
    cl = store.one(
        "MATCH (cl:InterestCluster {id:$id}) OPTIONAL MATCH (g:GoalCard {status:'confirmed'})-[:FOR_CLUSTER]->(cl) "
        "RETURN cl.label AS label, cl.rep_cues AS cues, g.title AS goal, g.tier AS tier", {"id": cluster_id})
    qs = store.query(
        "MATCH (cl:InterestCluster {id:$id})-[:MOTIVATES]->(q:Question) "
        "OPTIONAL MATCH (q)-[:ANSWERED_BY]->(c:Claim)-[e:SUPPORTED_BY]->(s:Source) "
        "RETURN q.id AS qid, q.text AS question, q.status AS status, "
        "  collect({id:c.id, text:c.text, status:c.status, label:c.rea_label, url:s.url, title:s.title, "
        "           at:c.verified_at, loc:e.locator, backend:c.backend, aspect:c.aspect, pol:c.polarity}) AS claims "
        "ORDER BY q.id", {"id": cluster_id})
    lines = [f"# Brief: {cl['label']}", "", f"Goal ({cl['tier']}): {cl['goal']}",
             f"Scope: public sources about {', '.join(cl['cues'] or [])}", ""]
    cited, open_gaps, n = [], [], 0
    for q in qs:
        claims = [c for c in q["claims"] if c["id"]]
        if not claims:
            open_gaps.append(q["question"])
            continue
        lines.append(f"## {q['question']}  _(status: {q['status']})_")
        for c in sorted(claims, key=lambda c: (c["status"] != "verified", c["id"])):
            n += 1
            tag = "" if c["status"] == "verified" else f" **[{c['status'].replace('_', ' ')}]**"
            src = " (replay fixture)" if c["backend"] == "replay" else ""
            lines.append(f"- {c['text']}{tag} [{n}]")
            cited.append(f"[{n}] {c['title']} - {c['url']} ({c['loc']}; verified {c['at'][:10]}){src}")
            if c["id"]:
                pass
        if q["status"] == "disputed":
            lines.append("- _Sources disagree on this question; both claims are kept._")
        lines.append("")
    if open_gaps:
        lines += ["## Open gaps", *[f"- {g}" for g in open_gaps], ""]
    lines += ["## Sources", *cited]
    text = "\n".join(lines)
    prev = store.one("MATCH (b:Brief {cluster:$cl, latest:true}) RETURN b.id AS id, b.revision AS rev, b.text AS text",
                     {"cl": cluster_id})
    if prev and prev["text"] == text:
        return {"id": prev["id"], "revision": prev["rev"], "text": text, "changed": False}
    rev = (prev["rev"] if prev else 0) + 1
    bid = f"brief-{cluster_id[3:]}-r{rev}"
    store.transaction(lambda tx: (
        tx.query("MATCH (b:Brief {cluster:$cl, latest:true}) SET b.latest=false", {"cl": cluster_id}),
        tx.query("MATCH (cl:InterestCluster {id:$cl}) CREATE (b:Brief {id:$id, cluster:$cl, revision:$rev, latest:true, "
                 "text:$text, at:$at}) CREATE (b)-[:FOR_CLUSTER]->(cl) "
                 "WITH b OPTIONAL MATCH (old:Brief {id:$prev}) FOREACH (_ IN CASE WHEN old IS NULL THEN [] ELSE [1] END | "
                 "  CREATE (b)-[:REVISES]->(old))",
                 {"cl": cluster_id, "id": bid, "rev": rev, "text": text, "at": _iso(now), "prev": prev["id"] if prev else ""}),
        tx.query("MATCH (b:Brief {id:$id}), (q:Question)-[:ANSWERED_BY]->(c:Claim) WHERE q.id IN $qs "
                 "MERGE (b)-[:CITES]->(c)", {"id": bid, "qs": [q["qid"] for q in qs]}),
    ))
    return {"id": bid, "revision": rev, "text": text, "changed": True}


def latest_brief(store: Store, cluster_id: str) -> dict[str, Any] | None:
    return store.one("MATCH (b:Brief {cluster:$cl, latest:true}) RETURN b.id AS id, b.revision AS revision, b.text AS text",
                     {"cl": cluster_id})


def explain_run(store: Store, run_id: str) -> dict[str, Any] | None:
    row = store.one(Q.EXPLAIN_RUN, {"run": run_id})
    if not row:
        return None
    row["signals"] = [s for s in row["signals"] if s.get("activity")]
    row["evidence"] = store.query(Q.GET_CLAIM_EVIDENCE, {"question": row["question_id"]})
    row["paths"] = store.query(Q.EVIDENCE_PATHS, {"cluster": row["cluster_id"], "limit": 5})
    return row


# --------------------------------------------------------------- feedback
def ab_pair(store: Store, settings: Settings) -> dict[str, Any] | None:
    loaded = load_head(settings.models_dir, settings.taste_head, settings.profile)
    gaps, cands = candidates(store, settings)
    pair = most_informative_pair(loaded.head, TasteContext(settings.profile), cands)
    if not pair:
        return None
    by_id = {g["id"]: g for g in gaps}
    return {"left": by_id[pair[0].id], "right": by_id[pair[1].id], "head": loaded.active}


def record_vote(store: Store, settings: Settings, left_id: str, right_id: str, winner: str) -> dict[str, Any]:
    if winner not in ("left", "right"):
        raise ValueError("winner must be left or right")
    gaps, cands = candidates(store, settings, limit=100)
    by = {c.id: c for c in cands}
    meta = {g["id"]: g for g in gaps}
    if left_id not in by or right_id not in by:
        raise KeyError("both sides must be current research candidates")
    w, l = (left_id, right_id) if winner == "left" else (right_id, left_id)
    fid = "fb-" + hashlib.sha1(f"{left_id}|{right_id}|{_iso(_now())}".encode()).hexdigest()[:12]
    store.query(
        "MATCH (p:Profile {id:$p}) CREATE (f:Feedback {id:$id, kind:'ab', left:$l, right:$r, winner:$winner, "
        "  winner_question:$wq, loser_question:$lq, winner_cluster:$wc, loser_cluster:$lc, at:$at, "
        "  left_features:$lf, right_features:$rf, left_topic:$lt, right_topic:$rt, feature_version:'taste_features_v1'}) "
        "CREATE (p)-[:GAVE]->(f) "
        "WITH f MATCH (q:Question) WHERE q.id IN [$l, $r] MERGE (f)-[:ABOUT]->(q) "
        "WITH f, q OPTIONAL MATCH (run:ResearchRun)-[:INVESTIGATES]->(q) "
        "FOREACH (_ IN CASE WHEN run IS NULL THEN [] ELSE [1] END | MERGE (f)-[:ABOUT]->(run))",
        {"p": settings.profile, "id": fid, "l": left_id, "r": right_id, "winner": winner, "wq": w, "lq": l,
         "wc": meta[w]["cluster_id"], "lc": meta[l]["cluster_id"], "at": _iso(_now()),
         "lf": json.dumps(by[left_id].features), "rf": json.dumps(by[right_id].features),
         "lt": by[left_id].topic, "rt": by[right_id].topic},
    )
    trained = None
    if settings.taste_head != "heuristic_v1":
        trained = train_head(store, settings)
    return {"feedback": fid, "winner": w, "trained": trained}


def training_snapshot(store: Store, profile: str) -> TrainingSnapshot:
    rows = store.query(
        "MATCH (:Profile {id:$p})-[:GAVE]->(f:Feedback {kind:'ab'}) "
        "RETURN f.left AS left, f.right AS right, f.left_features AS left_features, f.right_features AS right_features, "
        "f.left_topic AS left_topic, f.right_topic AS right_topic, f.winner AS winner, f.at AS at ORDER BY f.at",
        {"p": profile})
    comps = []
    for props in rows:
        comps.append(Comparison(Candidate(props["left"], json.loads(props["left_features"]), props["left_topic"]),
                                Candidate(props["right"], json.loads(props["right_features"]), props["right_topic"]),
                                props["winner"], props["at"]))
    cutoff = comps[-1].at if comps else _iso(_now())
    return TrainingSnapshot(profile, "taste_features_v1", cutoff, tuple(comps))


def train_head(store: Store, settings: Settings) -> dict[str, Any]:
    from .taste import REGISTRY

    factory, _ = REGISTRY[settings.taste_head]
    snap = training_snapshot(store, settings.profile)
    artifact = factory().fit(snap)
    path = save_and_promote(settings.models_dir, artifact)
    return {"head": artifact.head, "artifact": path.name, "n_samples": artifact.n_samples, "notes": artifact.notes}
