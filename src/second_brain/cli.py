"""second-brain command line. The CLI covers the complete demo."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from . import egress, goals, graph, ingest, pipeline
from . import queries as Q
from .config import DEMO_PROFILES, Settings, redact, repo_root, settings_for
from .research import ProviderError
from .store import Store
from .taste import load_head, rollback

WRITE_WORDS = re.compile(r"\b(CREATE|MERGE|SET|DELETE|REMOVE|DROP|LOAD|CALL\s+\{|FOREACH|DETACH)\b", re.I)
EXIT_PROVIDER = 3
EXIT_USAGE = 2


def _print(obj: Any, as_json: bool) -> None:
    if as_json:
        print(json.dumps(obj, indent=2, default=str))
    elif isinstance(obj, str):
        print(obj)
    else:
        print(json.dumps(obj, indent=2, default=str))


def _hr(title: str) -> None:
    print(f"\n=== {title} " + "=" * max(0, 66 - len(title)))


def _open(settings: Settings) -> Store:
    return Store(settings.store_path)


def _after_import(store: Store, settings: Settings, report: ingest.ImportReport) -> dict[str, Any]:
    upd = graph.update(store, settings, report.touched_content)
    proposals = goals.propose_goals(store, settings.profile)
    groups = None
    if report.as_dict().get("accepted"):
        from . import interest_map
        groups = interest_map.rebuild_map(store, settings.profile)["groups"]
    return {**report.as_dict(), "interest_groups": groups, "links": upd["links"], "changed_clusters": upd["changed_clusters"],
            "goal_proposals": [p["id"] for p in proposals]}


def _guard_demo_import(settings: Settings, path: Path) -> None:
    if settings.mode == "demo":
        fixtures = (repo_root() / "fixtures").resolve()
        if fixtures not in path.resolve().parents:
            raise SystemExit("refusing private import into a demo profile: demo stores accept only repo fixtures. "
                             "Use --profile <name> (without the demo- prefix) for private data.")


# ------------------------------------------------------------------ commands
def cmd_init(s: Settings, a) -> int:
    with _open(s) as st:
        st.query("MERGE (p:Profile {id:$p}) ON CREATE SET p.created_at=datetime(), p.mode=$m", {"p": s.profile, "m": s.mode})
        n = st.one("MATCH (n) RETURN count(n) AS n")["n"]
    for d in (s.models_dir, s.inbox_dir):
        d.mkdir(parents=True, exist_ok=True)
    _print({"profile": s.profile, "mode": s.mode, "store": str(s.store_path), "nodes": n}, a.json)
    return 0


def cmd_import(s: Settings, a) -> int:
    path = Path(a.file)
    _guard_demo_import(s, path)
    with _open(s) as st:
        report = ingest.import_file(st, s.profile, path, a.origin)
        out = _after_import(st, s, report)
    _print(out, a.json)
    return 0 if report.accepted or report.duplicate else 1


def cmd_watch(s: Settings, a) -> int:
    inbox = Path(a.dir) if a.dir else s.inbox_dir
    (inbox / "processed").mkdir(parents=True, exist_ok=True)
    (inbox / "rejected").mkdir(parents=True, exist_ok=True)
    print(f"watching {inbox} (complete *.jsonl, *.json, *.csv only; write *.tmp then rename to drop atomically)")
    with _open(s) as st:
        while True:
            for f in sorted(inbox.iterdir()):
                if not f.is_file() or f.name.startswith(".") or f.suffix.lower() not in (".jsonl", ".json", ".csv"):
                    continue
                if s.mode == "demo":
                    _guard_demo_import(s, f)
                report = ingest.import_file(st, s.profile, f, a.origin)
                out = _after_import(st, s, report)
                dest = "processed" if (report.accepted or report.duplicate) else "rejected"
                shutil.move(str(f), str(inbox / dest / f.name))
                print(f"{f.name}: accepted={out['accepted']} duplicate={out['duplicate']} rejected={out['rejected']} "
                      f"review={out['review']} -> {dest}" + (f" reasons={out['reasons'][:3]}" if out["reasons"] else ""))
            if a.once:
                return 0
            time.sleep(a.interval)


def cmd_rebuild(s: Settings, a) -> int:
    with _open(s) as st:
        out = graph.rebuild(st, s)
        out["goal_proposals"] = [p["id"] for p in goals.propose_goals(st, s.profile)]
    _print(out, a.json)
    return 0


def cmd_saves(s: Settings, a) -> int:
    with _open(s) as st:
        rows = st.query(Q.SORT_SAVES, {"profile": s.profile, "limit": a.limit})
    if a.json:
        _print(rows, True)
    else:
        for r in rows:
            print(f"{r['topic']:<28}{'(generic) ' if r['generic'] else ''}{r['action']:<8}"
                  f"{'active ' if r['active'] else 'ended  '}{r['occurred_at'] or 'undated':<22}{r['title']}")
    return 0


def show_clusters(st: Store, s: Settings, as_json: bool = False) -> list[dict[str, Any]]:
    cls = graph.clusters(st, s.profile)
    if as_json:
        return cls
    for c in cls:
        flag = "RESEARCH-READY" if c["research_ready"] else "discovering"
        print(f"\n[{c['id']}] {c['label']}  ({c['kind']}, {c['status']}, {flag})")
        print(f"   score={c['score']} distinct content={c['size']} known days={c['days']} "
              f"first={c['first_day']} latest={c['latest_day']} coherence={c['coherence']} rev={c['revision']}")
        print(f"   repeated {c['kind']}: {', '.join(c['rep_cues'] or [])}")
        for p in graph.evidence_paths(st, c["id"], 4):
            arrow = "->" if p["chronology"] == "forward" else "<->"
            print(f"   path: \"{p['from_title']}\" ({p['from_day'] or 'undated'}) -[REPEATED_CUE_IN {p['shared']} "
                  f"score {p['score']}]{arrow} \"{p['to_title']}\" ({p['to_day'] or 'undated'})")
    return cls


def cmd_clusters(s: Settings, a) -> int:
    with _open(s) as st:
        cls = show_clusters(st, s, a.json)
    if a.json:
        _print(cls, True)
    return 0


def cmd_review(s: Settings, a) -> int:
    with _open(s) as st:
        rows = st.query("MATCH (r:ReviewItem {open:true}) OPTIONAL MATCH (r)-[:ABOUT]->(a:Activity)-[:ON_CONTENT]->(c) "
                        "RETURN r.id AS id, r.reason AS reason, r.kind AS kind, a.action AS action, c.title AS title "
                        "ORDER BY r.id")
        batches = st.query("MATCH (:Profile {id:$p})-[:IMPORTED]->(b:ImportBatch) RETURN b.source AS source, "
                           "b.accepted AS accepted, b.duplicate AS duplicate, b.rejected AS rejected, b.reasons AS reasons "
                           "ORDER BY b.at DESC LIMIT 10", {"p": s.profile})
    _print({"review_queue": rows, "recent_batches": batches}, a.json)
    return 0


def cmd_goals(s: Settings, a) -> int:
    with _open(s) as st:
        if a.propose:
            goals.propose_goals(st, s.profile)
        rows = st.query(Q.GET_GOAL_CONTEXT, {"profile": s.profile, "cluster": None})
    _print(rows, a.json) if a.json else [print(f"[{g['status']:<10}] {g['id']}  {g['tier']:<5} {g['title']}\n"
                                               f"             cluster {g['cluster_id']} ({g['cluster_label']}): {g['rationale']}")
                                         for g in rows]
    return 0


def cmd_confirm(s: Settings, a) -> int:
    with _open(s) as st:
        out = goals.confirm_goal(st, a.goal, a.title, a.tier)
        qs = st.query("MATCH (cl:InterestCluster {id:$cl})-[:MOTIVATES]->(q:Question) RETURN q.id AS id, q.text AS text, "
                      "q.status AS status ORDER BY q.priority DESC", {"cl": out["cluster"]})
    _print({**out, "questions": qs}, a.json)
    return 0


def cmd_goal(s: Settings, a) -> int:
    """Owner-made goals: add, ask, dismiss. No suggestion needed."""
    from . import interests
    with _open(s) as st:
        try:
            if a.goal_cmd == "add":
                out = interests.add_user_goal(st, s.profile, a.title or "", _split(a.topics), a.tier, a.question)
            elif a.goal_cmd == "set":
                out = interests.set_goal(st, s.profile, a.ref, a.tier, a.title)
            elif a.goal_cmd == "ask":
                out = {"question": interests.ask(st, s.profile, a.ref, a.text)}
            elif a.goal_cmd == "keep":
                out = interests.keep(st, s.profile, a.ref, a.priority, a.title)
            elif a.goal_cmd == "priority":
                out = interests.set_priority(st, s.profile, a.goal, a.value)
            else:
                out = {"dismissed": interests.dismiss(st, s.profile, a.goal, a.all)}
        except (KeyError, ValueError) as exc:
            print(f"error: {exc.args[0] if exc.args else exc}")
            return EXIT_USAGE
    _print(out, a.json)
    return 0


def cmd_interests(s: Settings, a) -> int:
    from . import interests
    with _open(s) as st:
        rows = interests.list_interests(st, s.profile, a.archived)
    if a.json:
        _print(rows, True)
        return 0
    print(f"{'archived' if a.archived else 'current'} interests: {len(rows)}")
    for r in rows:
        mark = "you" if r["origin"] == "user" else "found"
        print(f"  [{mark:<5}] {r['id']}  {r['label']}  size={r['size']} last={r['latest_day']}  {', '.join(r['goals'])}")
    return 0


def cmd_map(s: Settings, a) -> int:
    from . import interest_map
    with _open(s) as st:
        stats = interest_map.rebuild_map(st, s.profile, a.k) if (a.rebuild or a.k) else None
        m = interest_map.read_map(st, s.profile)
    if not m["groups"] and not stats:
        with _open(s) as st:
            stats = interest_map.rebuild_map(st, s.profile)
            m = interest_map.read_map(st, s.profile)
    if a.json:
        _print({"rebuilt": stats, **m}, True)
        return 0
    g0 = m["groups"][0] if m["groups"] else {}
    print(f"interest map: {len(m['groups'])} groups (k={g0.get('k')}, silhouette={g0.get('silhouette')}), "
          f"{len(m['similar'])} SIMILAR_TO links" + (" [rebuilt]" if stats else ""))
    for g in m["groups"]:
        print(f"\n[{g['size']}] {g['label']}  ({g['id']})")
        for i in g["interests"]:
            kept = [x for x in i["goals"] if x["status"] == "confirmed"]
            flag = f"  kept p={kept[0]['priority']}" if kept else ""
            print(f"    {i['similarity']:.2f}  {i['label']}{flag}")
    return 0


def cmd_topic(s: Settings, a) -> int:
    """The proof behind a topic, and stripping posts or cues that do not belong."""
    from . import topic_graph
    with _open(s) as st:
        try:
            if a.post or a.cue:
                out = topic_graph.strip(st, s.profile, a.ref, "post" if a.post else "cue", a.post or a.cue)
                _print(out, a.json)
                return 0
            if a.undo:
                _print(topic_graph.unstrip(st, s.profile, a.undo), a.json)
                return 0
            g = topic_graph.topic_graph(st, s.profile, a.ref)
        except (KeyError, ValueError) as exc:
            print(f"error: {exc.args[0] if exc.args else exc}")
            return EXIT_USAGE
    if a.json:
        _print(g, True)
        return 0
    print(f"{g['label']}  ({g['id']}, group: {g.get('grp') or '-'})")
    print(f"  {g['size']} posts over {g['days']} days, {g['first_day']} -> {g['latest_day']}; "
          f"{g['total_repeats']} repeat links between them")
    print("  cues: " + ", ".join(f"{c['name']}{'*' if c['defining'] else ''} ({c['posts']})" for c in g["cues"]))
    for p in g["posts"]:
        print(f"  {p['day'] or 'undated':<10} {'/'.join(p['actions']):<9} {p['id']}  {(p['title'] or '(untitled)')[:70]}")
    for r in g["repeats"][:10]:
        print(f"  repeat {r['source']} -> {r['target']}  shared {', '.join(r['shared'] or [])}")
    for n in g["nearby"]:
        print(f"  near {n['label']} ({n['score']})")
    for x in g["strips"]:
        print(f"  stripped {x['kind']} {x['value']}  (undo: topic {g['id']} --undo {x['id']})")
    return 0


def cmd_archive(s: Settings, a) -> int:
    from . import interests
    with _open(s) as st:
        try:
            out = interests.archive(st, s.profile, a.ref, a.reason) if a.cmd == "archive"                 else interests.restore(st, s.profile, a.ref)
        except KeyError as exc:
            print(f"error: {exc.args[0]}")
            return EXIT_USAGE
    _print(out, a.json)
    return 0


def _split(text: str | None) -> list[str]:
    return [t.strip() for t in (text or "").replace(";", ",").split(",") if t.strip()]


def cmd_gaps(s: Settings, a) -> int:
    with _open(s) as st:
        r = pipeline.rank_gaps(st, s)
    if a.json:
        _print(r, True)
        return 0
    print(f"taste head: {r['head']}" + (f"  (fallback: {r['fallback']})" if r["fallback"] else ""))
    for i, g in enumerate(r["ranked"], 1):
        print(f"{i}. [{g['status']}] {g['text']}\n     score={g['score']} {g['id']} cluster={g['cluster_label']} "
              f"reasons={g['reasons']}")
    return 0


def print_run(out: dict[str, Any]) -> None:
    label = "LIVE" if out.get("backend") == "live" else "REPLAY (recorded fixture, not live research)"
    print(f"run {out['run']} [{label}] provider={out.get('provider')} model={out.get('model')} status={out['status']}")
    print(f"question: {out['question_text']}")
    print(f"result: {out['summary']}  -> question status: {out['question_status']}")
    if out.get("usage"):
        print(f"usage: {redact(json.dumps(out['usage']))}")
    for c in out["claims"]:
        if c["status"] in ("verified", "pending_review"):
            print(f"  [{c['status']}] {c['claim']}\n      cite: {c['source']} ({c['locator']}) {c['rea_label']}"
                  f"\n      excerpt: \"{c['evidence'][:160]}\"")
        else:
            print(f"  [{c['status']}] {c['claim'][:140]} {c.get('reasons', '')}")
    if out.get("note"):
        print(f"note: {out['note']}")


def cmd_research(s: Settings, a) -> int:
    backend = "live" if a.live else "replay"
    with _open(s) as st:
        try:
            out = pipeline.run_research(st, s, backend, approve=a.approve, question_id=a.question)
        except ProviderError as exc:
            print(f"ERROR (live research failed, nothing was marked successful): {redact(exc)}", file=sys.stderr)
            return EXIT_PROVIDER
    if out["status"] in ("no_gaps", "blocked", "awaiting_approval"):
        _print(out, a.json)
        return 0 if out["status"] == "no_gaps" else 4
    if a.json:
        _print(out, True)
    else:
        print_run(out)
    return 0


def cmd_brief(s: Settings, a) -> int:
    with _open(s) as st:
        ids = [a.cluster] if a.cluster else [c["id"] for c in graph.clusters(st, s.profile) if c["status"] == "active"]
        for cid in ids:
            b = pipeline.latest_brief(st, cid)
            print(b["text"] if b else f"(no brief yet for {cid})")
    return 0


def cmd_trace(s: Settings, a) -> int:
    with _open(s) as st:
        run_id = a.run
        if run_id == "latest":
            row = st.one("MATCH (r:ResearchRun) RETURN r.id AS id ORDER BY r.started_at DESC LIMIT 1")
            run_id = row["id"] if row else None
        t = pipeline.explain_run(st, run_id) if run_id else None
    if not t:
        print("no such run")
        return 1
    if a.json:
        _print(t, True)
        return 0
    print(f"run {t['run']} ({t['backend']}, {t['provider']}/{t['model']}, {t['status']}) at {t['started_at']}")
    print("decision trace:")
    for sig in t["signals"]:
        print(f"  activity {sig['activity']} [{sig['action']} {sig['day'] or 'undated'}] \"{sig['title']}\" cue={sig['cue']}")
    for p in t["paths"][:3]:
        print(f"  -> shared cues {p['shared']}: \"{p['from_title']}\" -> \"{p['to_title']}\" ({p['chronology']})")
    print(f"  -> cluster {t['cluster_id']} \"{t['cluster']}\" (revision {t['cluster_revision']})")
    print(f"  -> goal \"{t['goal']}\" [{t['tier']}] (revision {t['goal_revision']})")
    print(f"  -> question {t['question_id']}: {t['question']}")
    for e in t["evidence"]:
        print(f"  -> claim [{e['status']}/{e['rea_label']}] {e['text']}\n       source {e['url']} ({e['locator']})")
    return 0


def cmd_ab(s: Settings, a) -> int:
    with _open(s) as st:
        pair = pipeline.ab_pair(st, s)
    if not pair:
        print("need at least two open research candidates for an A/B choice")
        return 1
    if a.json:
        _print(pair, True)
    else:
        print(f"Which should be researched first? (head: {pair['head']}, closest-to-even pair)")
        print(f"  left : {pair['left']['id']}  {pair['left']['text']}")
        print(f"  right: {pair['right']['id']}  {pair['right']['text']}")
        print(f"record: second-brain --profile {s.profile} vote {pair['left']['id']} {pair['right']['id']} --winner left|right")
    return 0


def cmd_vote(s: Settings, a) -> int:
    with _open(s) as st:
        out = pipeline.record_vote(st, s, a.left, a.right, a.winner)
    _print(out, a.json)
    return 0


def cmd_head(s: Settings, a) -> int:
    if a.action == "status":
        lh = load_head(s.models_dir, s.taste_head, s.profile)
        _print({"requested": lh.requested, "active": lh.active, "artifact": lh.artifact, "fallback": lh.fallback_reason}, a.json)
    elif a.action == "train":
        with _open(s) as st:
            _print(pipeline.train_head(st, s), a.json)
    elif a.action == "rollback":
        _print({"restored": rollback(s.models_dir, s.taste_head)}, a.json)
    return 0


def cmd_delete(s: Settings, a) -> int:
    with _open(s) as st:
        n = ingest.delete_content(st, a.content_ref)
        out = graph.rebuild(st, s)
        trained = pipeline.train_head(st, s) if s.taste_head != "heuristic_v1" else None
    _print({"deleted_activities": n, **out, "retrained": trained}, a.json)
    return 0


def cmd_query(s: Settings, a) -> int:
    if WRITE_WORDS.search(a.cypher):
        print("query is read-only here; use the app commands to change the store")
        return EXIT_USAGE
    params = dict(p.split("=", 1) for p in a.param or [])
    with _open(s) as st:
        rows = st.query(a.cypher if re.search(r"\bLIMIT\b", a.cypher, re.I) else a.cypher + " LIMIT 50", params)
    _print(rows, True)
    return 0


def cmd_audit(s: Settings, a) -> int:
    _print(egress.read_audit(s, a.limit), True)
    return 0


def cmd_start(s: Settings, a) -> int:
    """Import everything in mydata/ (or --folder), then open the app. Safe to re-run: only new rows are added."""
    from . import mydata

    folder = Path(a.folder) if a.folder else repo_root() / "mydata"
    if s.mode == "demo":
        print("start is for your own data: use a profile name without the demo- prefix (default: me)")
        return EXIT_USAGE
    if not folder.is_dir():
        folder.mkdir(parents=True)
    with _open(s) as st:
        out = mydata.load(st, s, folder)
    for f in out["files"]:
        name = Path(f["file"]).name
        print(f"  {name}: " + (f["error"] if "error" in f else
              f"{f['accepted']} new, {f['duplicate']} already in, {f['rejected']} rejected, {f['review']} to review"
              + (f" ({'; '.join(f['reasons'])})" if f["rejected"] and f["reasons"] else "")))
    if not out["files"]:
        print(f"No data found in {folder}. Put your Instagram export (zip or folder) or CSV/JSON/JSONL files there "
              "and run this again. See mydata/PUT_YOUR_DATA_HERE.md.")
    else:
        print(f"{s.profile}: {out['accepted']} new rows, {out['links']} links, {len(out['interests'])} interests"
              + (": " + ", ".join(out["interests"][:6]) if out["interests"] else "")
              + f". Graph: {s.store_path}")
    if a.no_serve:
        return 0
    url = f"http://127.0.0.1:{a.port}"
    print(f"Opening {url}  (Ctrl+C to stop)")
    if not a.no_browser:
        import threading
        import webbrowser
        threading.Timer(1.5, lambda: webbrowser.open(url)).start()
    a.host, a.allow_remote = "127.0.0.1", False
    return cmd_serve(s, a)


def cmd_serve(s: Settings, a) -> int:
    import uvicorn

    from .web import create_app

    if a.host not in ("127.0.0.1", "localhost", "::1") and not a.allow_remote:
        print("refusing to bind beyond loopback without --allow-remote")
        return EXIT_USAGE
    uvicorn.run(create_app(s), host=a.host, port=a.port, log_level="warning")
    return 0


def cmd_push(s: Settings, a) -> int:
    """Mirror the store into Neo4j / Aura with `relate push` (merge keys = the id constraints)."""
    if s.mode == "private" and not a.allow_private:
        print("refusing to push a private taste graph off-device without --allow-private")
        return EXIT_USAGE
    exe = shutil.which("relate") or str(Path.home() / "AppData/Local/Programs/relate/relate.exe")
    cmd = [exe, "push", "--to", a.to, "--database", str(s.store_path)]
    if a.dry_run:
        cmd.append("--dry-run")
    print("running: relate push --to <creds> --database", s.store_path, "--dry-run" if a.dry_run else "")
    return subprocess.call(cmd)


# --------------------------------------------------------------------- demo
def reset_profile(s: Settings) -> None:
    if s.mode != "demo":
        raise SystemExit("reset is only allowed for demo profiles")
    if s.profile_dir.exists():
        shutil.rmtree(s.profile_dir)


def seed_demo(profile: str, data_dir: Path | None = None, quiet: bool = False) -> Settings:
    s = settings_for(profile, data_dir)
    reset_profile(s)
    with Store(s.store_path) as st:
        report = ingest.import_file(st, s.profile, repo_root() / "fixtures" / "demo" / f"{profile}.jsonl")
        out = _after_import(st, s, report)
        for gid in out["goal_proposals"]:
            goals.confirm_goal(st, gid)  # synthetic profile: the demo confirms its own proposals
    if not quiet:
        print(f"{profile}: imported {out['accepted']} accepted / {out['duplicate']} duplicate / {out['rejected']} rejected "
              f"/ {out['review']} to review; {out['links']} repeat links; goals auto-confirmed (synthetic demo)")
    return s


def cmd_demo(s: Settings, a) -> int:
    backend = "live" if a.live else "replay"
    if backend == "replay":
        print("REPLAY MODE: recorded synthetic fixtures, no network, no keys. This is NOT live research.")
    else:
        if not s.gemini_key():
            print("ERROR: GEMINI_API_KEY is missing. Copy .env.example to .env and set your own key "
                  "(https://aistudio.google.com/apikey). The live demo never falls back to replay.", file=sys.stderr)
            return EXIT_PROVIDER
        print(f"LIVE MODE: provider={s.research_provider} model={s.gemini_model} (key loaded from environment, redacted)")

    _hr("1. Muse-format import (fictional activity, two profiles)")
    profiles = [seed_demo(p, a.data) for p in DEMO_PROFILES]

    _hr("2. Interests discovered from repeated signals (no topic typed)")
    for ps in profiles:
        print(f"\n--- profile {ps.profile} ---")
        with Store(ps.store_path) as st:
            show_clusters(st, ps)

    _hr("3. Confirmed goals and first research questions")
    for ps in profiles:
        with Store(ps.store_path) as st:
            r = pipeline.rank_gaps(st, ps)
            g = st.query(Q.GET_GOAL_CONTEXT, {"profile": ps.profile, "cluster": None})
        print(f"\n--- {ps.profile} --- goal: [{g[0]['tier']}] {g[0]['title']}" if g else f"\n--- {ps.profile} --- (no goal)")
        if r["ranked"]:
            print(f"first question ({r['head']}): {r['ranked'][0]['text']}")

    research_profiles = profiles if (backend == "replay" or a.both) else [p for p in profiles if p.profile == a.profile] or profiles[:1]
    for ps in research_profiles:
        _hr(f"4. Research run for {ps.profile} [{backend.upper()}]")
        with Store(ps.store_path) as st:
            r = pipeline.rank_gaps(st, ps)
            preview = egress.OutboundRequest(r["ranked"][0]["text"], ps.research_provider if backend == "live" else "replay",
                                             "public web research").preview()
            print("outbound preview (the only data that leaves the device):")
            print(json.dumps({k: preview[k] for k in ("provider", "query", "allowed_sources")}, indent=2))
            try:
                out = pipeline.run_research(st, ps, backend)
            except ProviderError as exc:
                print(f"ERROR: {redact(exc)}", file=sys.stderr)
                print("The live run failed and was recorded as failed. Nothing was replayed in its place.", file=sys.stderr)
                return EXIT_PROVIDER
            print_run(out)
            n_cited = sum(1 for c in out["claims"] if c["status"] in ("verified", "pending_review"))
            row = st.one("MATCH (r:ResearchRun {id:$id})-[:PRODUCED]->(c:Claim)-[:SUPPORTED_BY]->(s:Source) "
                         "RETURN count(c) AS n", {"id": out["run"]})
            print(f"persisted in Relate: {row['n']} cited claim(s) for {out['run']} in {ps.store_path.name}")
            if backend == "live" and row["n"] < 1:
                print("ERROR: the live run produced no cited claim that passed verification.", file=sys.stderr)
                return EXIT_PROVIDER
            _ = n_cited
            _hr(f"5. Memory on rerun ({ps.profile})")
            nxt = pipeline.rank_gaps(st, ps)["ranked"]
            print(f"answered question is skipped: {out['question']} status={out['question_status']}")
            print(f"next run would investigate: {nxt[0]['text'] if nxt else '(nothing left)'}")
            if backend == "replay":
                out2 = pipeline.run_research(st, ps, backend)
                if out2.get("run"):
                    print(f"second replay run investigated a different question -> {out2['question_status']}")
                    print_run(out2)
            print(f"\ntrace: uv run second-brain --profile {ps.profile} trace latest")
    print("\nInspect the stores: uv run second-brain --profile demo-nav query \"MATCH (q:Question)-[:ANSWERED_BY]->(c:Claim) "
          "RETURN q.text, c.text, c.status\"")
    return 0


# ---------------------------------------------------------------------- main
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="second-brain", description=__doc__)
    p.add_argument("--profile", help="profile name (demo-nav, demo-grip, or a private name)")
    p.add_argument("--data", help="data directory (default ./data)")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="create or open the profile's Relate store")
    sp = sub.add_parser("import", help="import a Muse JSONL / JSON / CSV file")
    sp.add_argument("file")
    sp.add_argument("--origin", default=None, help="trusted origin override, e.g. muse_export")
    sp = sub.add_parser("watch", help="consume complete files dropped into the inbox")
    sp.add_argument("dir", nargs="?")
    sp.add_argument("--once", action="store_true")
    sp.add_argument("--interval", type=float, default=2.0)
    sp.add_argument("--origin", default="muse_export")
    sub.add_parser("rebuild", help="recompute links and clusters from stored activity")
    sp = sub.add_parser("saves", help="saves grouped by topic (sort_saves)")
    sp.add_argument("--limit", type=int, default=50)
    sub.add_parser("clusters", help="interest clusters with evidence paths")
    sub.add_parser("review", help="review queue and recent import batches")
    sp = sub.add_parser("goals", help="goal cards")
    sp.add_argument("--propose", action="store_true")
    sp = sub.add_parser("confirm", help="confirm (or correct) a proposed goal card")
    sp.add_argument("goal")
    sp.add_argument("--title")
    sp.add_argument("--tier", choices=["Watch", "Learn", "Do"])
    sp = sub.add_parser("goal", help="set your own goals: add / ask / dismiss suggestions")
    gs = sp.add_subparsers(dest="goal_cmd", required=True)
    gp = gs.add_parser("add", help="add a goal of your own (no suggestion needed)")
    gp.add_argument("--topics", required=True, help="comma-separated topics, e.g. 'astrophotography, telescopes'")
    gp.add_argument("--title")
    gp.add_argument("--tier", choices=["Watch", "Learn", "Do"], default="Learn")
    gp.add_argument("--question", action="append", help="your own research question (repeatable)")
    gp = gs.add_parser("set", help="give any current topic a goal at the tier you pick")
    gp.add_argument("ref", help="interest id, label or goal id")
    gp.add_argument("--tier", choices=["Watch", "Learn", "Do"], default="Learn")
    gp.add_argument("--title")
    gp = gs.add_parser("ask", help="add your own question under a goal or interest")
    gp.add_argument("ref", help="goal id, interest id or interest label")
    gp.add_argument("text")
    gp = gs.add_parser("keep", help="keep a suggested goal, or any topic, as an approach guide")
    gp.add_argument("ref", help="goal id, interest id or interest label")
    gp.add_argument("--priority", type=float, help="0-100, 50 is neutral")
    gp.add_argument("--title")
    for name in ("decline", "dismiss"):
        gp = gs.add_parser(name, help="decline a goal (or --all suggestions); it is not offered again")
        gp.add_argument("goal", nargs="?")
        gp.add_argument("--all", action="store_true")
    gp = gs.add_parser("priority", help="set a goal's priority 0-100 (50 neutral); moves its research up or down")
    gp.add_argument("goal")
    gp.add_argument("value", type=float)
    sp = sub.add_parser("map", help="k-means interest map: groups of related interests (--rebuild to recompute)")
    sp.add_argument("--rebuild", action="store_true")
    sp.add_argument("--k", type=int, help="number of groups (default: chosen by silhouette)")
    sp = sub.add_parser("topic", help="the proof behind a topic; strip posts or cues that do not belong")
    sp.add_argument("ref", help="interest id, label or goal id")
    sp.add_argument("--post", help="content id to remove from the topic")
    sp.add_argument("--cue", help="cue to remove from the topic")
    sp.add_argument("--undo", help="strip id to undo")
    sp = sub.add_parser("interests", help="current interests (or --archived)")
    sp.add_argument("--archived", action="store_true")
    sp = sub.add_parser("archive", help="archive an outdated interest; rebuilds keep it archived")
    sp.add_argument("ref", help="interest id, label or goal id")
    sp.add_argument("--reason")
    sp = sub.add_parser("restore", help="restore an archived interest")
    sp.add_argument("ref")
    sub.add_parser("gaps", help="ranked open/stale/disputed questions")
    sp = sub.add_parser("research", help="research the top gap")
    g = sp.add_mutually_exclusive_group(required=True)
    g.add_argument("--live", action="store_true")
    g.add_argument("--replay", action="store_true")
    sp.add_argument("--approve", action="store_true", help="approve this outbound request (private profiles)")
    sp.add_argument("--question")
    sp = sub.add_parser("brief", help="latest cited brief")
    sp.add_argument("--cluster")
    sp = sub.add_parser("trace", help="explain a research run")
    sp.add_argument("run", nargs="?", default="latest")
    sub.add_parser("ab", help="show the most informative A/B pair")
    sp = sub.add_parser("vote", help="record an A/B choice")
    sp.add_argument("left")
    sp.add_argument("right")
    sp.add_argument("--winner", required=True, choices=["left", "right"])
    sp = sub.add_parser("head", help="taste head status / train / rollback")
    sp.add_argument("action", choices=["status", "train", "rollback"])
    sp = sub.add_parser("delete", help="delete private activity for one content ref and retrain")
    sp.add_argument("content_ref")
    sp = sub.add_parser("query", help="read-only Cypher against the store")
    sp.add_argument("cypher")
    sp.add_argument("--param", action="append")
    sp = sub.add_parser("audit", help="local egress audit log")
    sp.add_argument("--limit", type=int, default=20)
    sp = sub.add_parser("serve", help="minimal browser view on loopback")
    sp.add_argument("--host", default="127.0.0.1")
    sp.add_argument("--port", type=int, default=8765)
    sp.add_argument("--allow-remote", action="store_true")
    sp = sub.add_parser("start", help="import everything in mydata/ and open the app (profile 'me' by default)")
    sp.add_argument("--folder", help="folder to import (default: mydata/ in the repository)")
    sp.add_argument("--port", type=int, default=8765)
    sp.add_argument("--no-serve", action="store_true", help="import only, do not start the app")
    sp.add_argument("--no-browser", action="store_true", help="do not open a browser tab")
    sp = sub.add_parser("push-neo4j", help="mirror the store into Neo4j/Aura via relate push")
    sp.add_argument("--to", required=True, help="env file with NEO4J_URI / NEO4J_USERNAME / NEO4J_PASSWORD")
    sp.add_argument("--dry-run", action="store_true")
    sp.add_argument("--allow-private", action="store_true")
    sp = sub.add_parser("demo", help="end-to-end judge demo")
    g = sp.add_mutually_exclusive_group(required=True)
    g.add_argument("--live", action="store_true", help="live Gemini research (needs GEMINI_API_KEY)")
    g.add_argument("--replay", action="store_true", help="keyless recorded fixtures, labeled as replay")
    sp.add_argument("--both", action="store_true", help="live-research both demo profiles")
    return p


COMMANDS = {
    "init": cmd_init, "import": cmd_import, "watch": cmd_watch, "rebuild": cmd_rebuild, "saves": cmd_saves,
    "clusters": cmd_clusters, "review": cmd_review, "goals": cmd_goals, "confirm": cmd_confirm, "gaps": cmd_gaps,
    "research": cmd_research, "brief": cmd_brief, "trace": cmd_trace, "ab": cmd_ab, "vote": cmd_vote,
    "head": cmd_head, "delete": cmd_delete, "query": cmd_query, "audit": cmd_audit, "serve": cmd_serve,
    "push-neo4j": cmd_push, "demo": cmd_demo, "start": cmd_start,
    "goal": cmd_goal, "interests": cmd_interests, "map": cmd_map, "topic": cmd_topic, "archive": cmd_archive, "restore": cmd_archive,
}


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except AttributeError:
            pass
    a = build_parser().parse_args(argv)
    if a.cmd == "start" and not a.profile:
        a.profile = "me"  # predictable for everyone; --profile picks another graph
    try:
        s = settings_for(a.profile, a.data)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return EXIT_USAGE
    if a.cmd == "demo":
        a.profile = a.profile or "demo-nav"
    try:
        return COMMANDS[a.cmd](s, a)
    except ProviderError as exc:
        print(f"ERROR: {redact(exc)}", file=sys.stderr)
        return EXIT_PROVIDER
    except (KeyError, ValueError) as exc:
        print(f"ERROR: {redact(exc)}", file=sys.stderr)
        return EXIT_USAGE
