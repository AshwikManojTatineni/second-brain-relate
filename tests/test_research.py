from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from second_brain import egress, pipeline
from second_brain.config import settings_for
from second_brain.research import ProviderError, ReplayProvider, build_provider
from second_brain.research.base import ClaimDraft, Passage, SearchResult, SourceCandidate, SynthesisResult
from second_brain.store import Store
from second_brain.verify import verify_claim

from .conftest import ROOT, ev

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)


def test_replay_run_persists_cited_claims_and_skips_answered(make_profile):
    s, st = make_profile("demo-nav", "fixtures/demo/demo-nav.jsonl")
    out = pipeline.run_research(st, s, "replay", now=NOW)
    assert out["backend"] == "replay" and out["summary"]["verified"] >= 1
    first_q = out["question"]
    rows = st.query("MATCH (q:Question {id:$q})-[:ANSWERED_BY]->(c:Claim {status:'verified'})-[e:SUPPORTED_BY]->(s:Source) "
                    "RETURN c.text AS t, e.excerpt AS ex, s.url AS u", {"q": first_q})
    assert rows and all(r["u"].startswith("https://") and r["ex"] for r in rows)
    out2 = pipeline.run_research(st, s, "replay", now=NOW)
    assert out2["question"] != first_q  # memory: answered question is skipped


def test_retry_does_not_duplicate_claims(make_profile):
    s, st = make_profile("demo-nav", "fixtures/demo/demo-nav.jsonl")
    q = pipeline.rank_gaps(st, s)["ranked"][0]["id"]
    pipeline.run_research(st, s, "replay", question_id=q, now=NOW)
    n = st.one("MATCH (c:Claim) RETURN count(c) AS n")["n"]
    st.query("MATCH (q:Question {id:$q}) SET q.status='open'", {"q": q})
    pipeline.run_research(st, s, "replay", question_id=q, now=NOW + timedelta(minutes=1))
    assert st.one("MATCH (c:Claim) RETURN count(c) AS n")["n"] == n


def test_conflicting_claims_are_kept_and_become_a_gap(make_profile):
    s, st = make_profile("demo-nav", "fixtures/demo/demo-nav.jsonl")
    pipeline.run_research(st, s, "replay", now=NOW)
    out = pipeline.run_research(st, s, "replay", now=NOW)
    assert out["question_status"] == "disputed"
    gaps = {g["id"]: g["status"] for g in pipeline.rank_gaps(st, s)["ranked"]}
    assert gaps.get(out["question"]) == "disputed"
    assert st.one("MATCH (:Question {id:$q})-[:ANSWERED_BY]->(c:Claim) RETURN count(c) AS n", {"q": out["question"]})["n"] == 2


def test_stale_claim_becomes_a_gap(make_profile):
    s, st = make_profile("demo-nav", "fixtures/demo/demo-nav.jsonl")
    out = pipeline.run_research(st, s, "replay", now=NOW)
    later = NOW + timedelta(days=40)  # Do-tier freshness is 30 days
    assert out["question"] in pipeline.mark_stale(st, s.profile, later)
    assert out["question"] in {g["id"] for g in pipeline.rank_gaps(st, s)["ranked"]}


def test_unknown_becomes_open_question_and_inferred_stays_pending(make_profile):
    s, st = make_profile("demo-nav", "fixtures/demo/demo-nav.jsonl")
    out = pipeline.run_research(st, s, "replay", now=NOW)
    assert out["summary"]["open_question"] == 1 and out["summary"]["pending_review"] == 1
    assert st.one("MATCH (q:Question {kind:'unknown'}) RETURN count(q) AS n")["n"] == 1


def _p(text="The finger bends toward the object and wraps around it when pushed."):
    return {"S1": Passage("S1", "https://example.org/a", "A", text, "paragraph 1", "t", "replay_fixture")}


@pytest.mark.parametrize("draft,status", [
    (ClaimDraft("S9", "p1", "The finger bends toward the object", "The finger bends toward the object.", "", "Observed"), "rejected"),
    (ClaimDraft("S1", "p1", "The finger melts instantly under load", "The finger melts instantly under load.", "", "Observed"), "rejected"),
    (ClaimDraft("S1", "p1", "The finger bends toward the object", "The finger bends 45 degrees toward the object.", "", "Observed"), "rejected"),
    (ClaimDraft("S1", "p1", "The finger bends toward the object", "This design is the best gripper ever made.", "", "Observed"), "pending_review"),
    (ClaimDraft("S1", "p1", "The finger bends toward the object", "The finger bends toward the object when pushed.", "", "Inferred"), "pending_review"),
    (ClaimDraft("S1", "p1", "The finger bends toward the object", "The finger bends toward the object when pushed.", "", "Observed"), "verified"),
    (ClaimDraft("S1", "p1", "", "Nothing covers cost.", "", "Unknown"), "open_question"),
])
def test_deterministic_verifier(draft, status):
    assert verify_claim(draft, _p()).status == status


class SpyProvider:
    """Records every outbound text so tests can prove nothing private leaves the device."""

    name, model, backend = "spy", "spy-1", "live"

    def __init__(self, on_search=None, fail=None):
        self.sent: list[str] = []
        self.on_search = on_search
        self.fail = fail

    def search(self, question):
        self.sent.append(question)
        if self.fail:
            raise ProviderError(self.fail)
        if self.on_search:
            self.on_search()
        return SearchResult([SourceCandidate("https://example.org/pub", "Public")], {"total_token_count": 10})

    def passages(self, question, sources, cues):
        return [Passage("S1", "https://example.org/pub", "Public",
                        "Visual place recognition retrieves the most similar previously seen place from a database.",
                        "paragraph 1", "t", "live_fetch")]

    def synthesize(self, question, passages):
        self.sent.append(question + "".join(p.text for p in passages))
        return SynthesisResult([ClaimDraft("S1", "paragraph 1", "retrieves the most similar previously seen place from a database",
                                           "Visual place recognition retrieves the most similar previously seen place from a database.",
                                           "", "Observed")], {"total_token_count": 20})


def test_outbound_requests_exclude_private_fields_and_canary(make_profile):
    canary = egress.CANARY
    events = [ev(i, f"secret-ref-{i}", at=f"2026-11-0{i}T10:00:00Z", title=f"Private title {canary} {i}",
                 caption=f"caption {canary}") for i in range(1, 4)]
    s, st = make_profile("private-x", events=events)
    spy = SpyProvider()
    out = pipeline.run_research(st, s, "live", approve=True, provider=spy, now=NOW)
    assert out["summary"]["verified"] == 1
    blob = "\n".join(spy.sent)
    assert canary not in blob and "secret-ref" not in blob and "Private title" not in blob
    audit = (s.profile_dir / "egress_audit.jsonl").read_text()
    assert canary not in audit and "secret-ref" not in audit


def test_private_profile_requires_approval_or_allowlist(make_profile, monkeypatch):
    s, st = make_profile("private-x", events=[ev(i, f"r{i}", at=f"2026-11-0{i}T10:00:00Z") for i in range(1, 4)])
    spy = SpyProvider()
    out = pipeline.run_research(st, s, "live", provider=spy, now=NOW)
    assert out["status"] == "awaiting_approval" and spy.sent == []
    monkeypatch.setenv("AUTO_RESEARCH_TOPICS", "visual place recognition")
    s2 = settings_for("private-x", s.data_dir)
    assert pipeline.run_research(st, s2, "live", provider=spy, now=NOW)["status"] == "completed"


def test_private_intent_question_stays_local():
    with pytest.raises(egress.EgressBlocked):
        egress.check_question("What did I save about grippers?")
    with pytest.raises(egress.EgressBlocked):
        egress.tripwire("ask about demo-post-018", [])


def test_provider_failure_never_registers_success(make_profile):
    s, st = make_profile("demo-nav", "fixtures/demo/demo-nav.jsonl")
    with pytest.raises(ProviderError):
        pipeline.run_research(st, s, "live", provider=SpyProvider(fail="HTTP 429 quota"), now=NOW)
    row = st.one("MATCH (r:ResearchRun) RETURN r.status AS s, r.successful AS ok")
    assert row == {"s": "failed", "ok": False}
    assert st.one("MATCH (c:Claim) RETURN count(c) AS n")["n"] == 0


def test_missing_key_is_actionable_and_never_replays(tmp_path):
    s = settings_for("demo-nav", tmp_path)
    with pytest.raises(ProviderError, match="GEMINI_API_KEY is missing"):
        build_provider(s, "live")


def test_invalid_key_error_is_redacted(tmp_path, monkeypatch):
    from second_brain.research import gemini

    monkeypatch.setenv("GEMINI_API_KEY", "AIzaFAKEFAKEFAKEFAKEFAKEFAKE123")
    s = settings_for("demo-nav", tmp_path)
    p = gemini.GeminiProvider(s.gemini_key(), "gemini-3.8-flash")

    class Boom(Exception):
        code = 400
        message = "API key not valid: AIzaFAKEFAKEFAKEFAKEFAKEFAKE123"

    def raise_boom(**kw):
        raise Boom()

    monkeypatch.setattr(p._client.models, "generate_content", raise_boom)
    with pytest.raises(ProviderError) as e:
        p.search("What is visual place recognition?")
    assert "AIzaFAKE" not in str(e.value) and "GEMINI_API_KEY was rejected" in str(e.value)


def test_goal_change_in_flight_keeps_result_pending_under_original_revision(make_profile):
    s, st = make_profile("demo-nav", "fixtures/demo/demo-nav.jsonl")

    def change_goal():
        st.query("MATCH (g:GoalCard {status:'confirmed'}) SET g.status='superseded'")

    out = pipeline.run_research(st, s, "live", provider=SpyProvider(on_search=change_goal), now=NOW)
    assert out["status"] == "pending_review" and "goal changed" in out["note"]
    assert st.one("MATCH (c:Claim) RETURN collect(DISTINCT c.status) AS s")["s"] == ["pending_review"]
    assert st.one("MATCH (r:ResearchRun) RETURN r.goal_revision AS g")["g"] == 1


def test_trace_reopens_after_restart(make_profile, tmp_path):
    s, st = make_profile("demo-grip", "fixtures/demo/demo-grip.jsonl")
    out = pipeline.run_research(st, s, "replay", now=NOW)
    st.close()
    with Store(s.store_path) as st2:
        t = pipeline.explain_run(st2, out["run"])
    assert t["question_id"] == out["question"] and t["signals"] and t["evidence"]
    assert t["backend"] == "replay"


def test_replay_fixture_is_labeled():
    rp = ReplayProvider(ROOT / "fixtures/replay/sources.json")
    assert "SYNTHETIC REPLAY FIXTURE" in rp.provenance and rp.backend == "replay"
