from __future__ import annotations

from second_brain import graph, ingest
from second_brain.config import settings_for
from second_brain.store import Store

from .conftest import ROOT, ev


def test_store_persists_and_reopens(tmp_path):
    s = settings_for("demo-nav", tmp_path)
    with Store(s.store_path) as st:
        ingest.import_events(st, s.profile, [ev(1, "p1")], "t")
    with Store(s.store_path) as st:  # new process-equivalent open
        assert st.one("MATCH (a:Activity) RETURN count(a) AS n")["n"] == 1
        assert st.one("MATCH (m:Meta {id:'schema'}) RETURN m.version AS v")["v"] == 1


def test_one_activity_node_per_action_and_replay_changes_nothing(make_profile):
    s, st = make_profile("demo-nav", "fixtures/demo/demo-nav.jsonl")
    before = st.one("MATCH (a:Activity) RETURN count(a) AS n")["n"]
    r = ingest.import_file(st, s.profile, ROOT / "fixtures/demo/demo-nav.jsonl")
    assert r.accepted == 0 and r.duplicate == 13
    assert st.one("MATCH (a:Activity) RETURN count(a) AS n")["n"] == before
    # like + save on one post: two activity nodes on one Content node
    row = st.one("MATCH (a:Activity)-[:ON_CONTENT]->(c:Content {content_ref:'demo-post-018'}) RETURN count(a) AS n")
    assert row["n"] == 2


def test_invalid_rows_are_visible_with_redacted_reasons(make_profile):
    s, st = make_profile()
    r = ingest.import_events(st, s.profile, [
        {"schema_version": 2, "content_ref": "x", "action": "save"},
        {"schema_version": 1, "content_ref": "x", "action": "bookmark"},
        {"schema_version": 1, "content_ref": "x", "action": "save", "occurred_at": "yesterday-ish SECRETDATA"},
        "not an object",
    ], "t")
    assert r.rejected == 4 and r.accepted == 0
    assert all("SECRETDATA" not in reason for reason in r.reasons)
    batch = st.one("MATCH (b:ImportBatch) RETURN b.rejected AS n, b.reasons AS reasons")
    assert batch["n"] == 4 and len(batch["reasons"]) == 4


def test_allow_list_drops_private_fields(make_profile):
    s, st = make_profile()
    e = ev(1, "p1", action="share", caption="hey @friend.handle look https://x.example/?utm_source=a",
           recipients=["friend"], dm_text="secret dm", cookies="c=1", permalink="https://www.instagram.com/p/AbC/?igsh=track")
    ingest.import_events(st, s.profile, [e], "t")
    row = st.one("MATCH (a:Activity)-[:ON_CONTENT]->(c:Content) RETURN a, c.caption AS caption, c.permalink AS link")
    dumped = str(row)
    assert "secret dm" not in dumped and "friend" not in dumped and "c=1" not in dumped
    assert row["caption"] == "hey look"
    assert row["link"] == "https://www.instagram.com/p/AbC/"


def test_csv_json_and_jsonl_inputs(make_profile, tmp_path):
    s, st = make_profile("private-a")
    r1 = ingest.import_file(st, s.profile, ROOT / "fixtures/samples/muse-sample.csv")
    r2 = ingest.import_file(st, s.profile, ROOT / "fixtures/samples/muse-sample.json")
    assert r1.accepted == 4 and r2.accepted == 3
    undated = st.one("MATCH (a:Activity)-[:ON_CONTENT]->(c:Content {content_ref:'demo-post-304'}) RETURN a.occurred_at AS at, a.day AS day")
    assert undated["at"] is None and undated["day"] is None


def test_cross_source_duplicate_counts_once(make_profile):
    s, st = make_profile()
    a = ev(1, "p1")
    b = {**ev(2, "p1"), "origin": "accounts_center"}
    r = ingest.import_events(st, s.profile, [a, b], "t")
    assert r.accepted == 1 and r.duplicate == 1


def test_unsave_transition_is_ordered_and_auditable(make_profile):
    s, st = make_profile()
    ingest.import_events(st, s.profile, [
        ev(1, "p1", at="2026-11-01T10:00:00Z"),
        ev(2, "p1", action="unsave", at="2026-11-03T10:00:00Z"),
    ], "t")
    row = st.one("MATCH (t:Transition)-[:ENDS]->(a:Activity {action:'save'}) RETURN a.active AS active, t.action AS action")
    assert row == {"active": False, "action": "unsave"}


def test_undated_unsave_goes_to_review(make_profile):
    s, st = make_profile()
    r = ingest.import_events(st, s.profile, [ev(1, "p1"), ev(2, "p1", action="unsave", at=None)], "t")
    assert r.review == 1
    assert st.one("MATCH (a:Activity {action:'save'}) RETURN a.active AS a")["a"] is True


def test_missing_topic_goes_to_review_and_cannot_cluster(make_profile):
    s, st = make_profile()
    r = ingest.import_events(st, s.profile, [ev(1, "p1", hints=(), kind=None, action="capture")], "t")
    assert r.review == 1
    assert st.one("MATCH (a:Activity) RETURN a.status AS s")["s"] == "review"


def test_accounts_center_format_drops_handles(make_profile, tmp_path):
    s, st = make_profile("private-a")
    p = tmp_path / "liked_posts.json"
    p.write_text('{"likes_media_likes":[{"title":"some.handle","string_list_data":[{"href":"https://www.instagram.com/p/XYZ/","value":"x","timestamp":1764000000}]}]}')
    r = ingest.import_file(st, s.profile, p)
    assert r.accepted == 1 and r.review == 1
    assert "some.handle" not in str(st.query("MATCH (n) RETURN n"))


def test_delete_removes_activity_and_derived_features(make_profile):
    s, st = make_profile("demo-nav", "fixtures/demo/demo-nav.jsonl")
    ingest.delete_content(st, "demo-post-022")
    graph.rebuild(st, s)
    assert st.one("MATCH (c:Content {content_ref:'demo-post-022'}) RETURN count(c) AS n")["n"] == 0
    assert st.one("MATCH (:InterestCluster)-[m:HAS_MEMBER]->(a:Activity {event_id:'nav-003'}) RETURN count(m) AS n")["n"] == 0
