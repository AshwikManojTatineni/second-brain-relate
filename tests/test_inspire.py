from __future__ import annotations

import json
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient

from second_brain import egress, inspire
from second_brain.web import create_app

from .conftest import ev


def _events():
    # Ikat posts; the owner saves the pochampally ones and only likes the others.
    out = [ev(i, f"k{i}", action="save", at=f"2026-11-0{i}T10:00:00Z", hints=("ikat", "pochampally", "weaving"),
              title=f"Pochampally sample {i}") for i in range(1, 6)]
    out += [ev(10 + i, f"d{i}", action="like", at=f"2026-11-1{i}T10:00:00Z", hints=("ikat", "natural dyes"),
               title=f"Dye study {i}") for i in range(1, 4)]
    return out


def _fake(calls):
    def fetch(url):
        calls.append(url)
        q = unquote(url.split("q=" if "openverse" in url else "gsrsearch=")[1].split("&")[0])
        if "openverse" in url:
            return {"results": [
                {"title": f"Pochampally ikat saree ({q})", "url": "https://example.org/a.jpg",
                 "thumbnail": "https://example.org/a-thumb.jpg", "foreign_landing_url": "https://example.org/a",
                 "creator": "A. Weaver", "license": "by-sa", "license_version": "4.0", "source": "flickr",
                 "tags": [{"name": "handloom"}]},
                {"title": "Unrelated sunset", "url": "https://example.org/s.jpg", "thumbnail": "https://example.org/s-t.jpg",
                 "foreign_landing_url": "https://example.org/s", "license": "cc0", "tags": []},
                {"title": "Ikat with a bad link", "url": "javascript:alert(1)", "thumbnail": "javascript:alert(1)",
                 "foreign_landing_url": "javascript:alert(1)", "license": "by", "tags": []}]}
        return {"query": {"pages": {"1": {"title": "File:Natural dyes on ikat yarn.jpg", "imageinfo": [{
            "url": "https://upload.example.org/n.jpg", "thumburl": "https://upload.example.org/n-480.jpg",
            "descriptionurl": "https://commons.example.org/n",
            "extmetadata": {"Artist": {"value": "<a href='x'>B. Dyer</a>"}, "LicenseShortName": {"value": "CC0"},
                            "Categories": {"value": "Ikat|Natural dyes"}}}]}}}}
    return fetch


PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32


def _bytes(url):
    if "bad" in url:
        return b"<html>", "text/html"
    return PNG, "image/png"


def _cid(st):
    return st.one("MATCH (cl:InterestCluster {status:'active'}) RETURN cl.id AS id")["id"]


def test_taste_terms_weight_saves_over_likes_and_pair_with_the_anchor(make_profile):
    s, st = make_profile("private-taste", events=_events(), confirm=False)
    terms = inspire.taste_terms(st, _cid(st))
    names = [t["name"] for t in terms]
    assert names[0] == "ikat"
    assert names.index("pochampally") < names.index("natural dyes")  # 5 saves beat 3 likes
    assert next(t for t in terms if t["name"] == "pochampally")["saves"] == 5
    assert inspire.queries(terms)[0] == "ikat pochampally"
    assert all(q.startswith("ikat ") for q in inspire.queries(terms))


def test_curate_sends_only_cue_words_ranks_by_taste_and_stores_in_the_graph(make_profile):
    s, st = make_profile("private-taste", events=_events(), confirm=False)
    cid, calls = _cid(st), []
    out = inspire.curate(st, s, cid, fetch=_fake(calls), get_bytes=_bytes)
    titles = [i["title"] for i in out["items"]]
    assert "Unrelated sunset" not in titles            # matches none of the owner's cues
    assert not any("bad link" in t for t in titles)     # only http(s) pictures
    assert titles[0].startswith("Pochampally ikat saree")  # ikat + pochampally outranks ikat + natural dyes
    assert out["items"][0]["matched"][:2] == ["ikat", "pochampally"]
    assert out["items"][0]["license"] == "CC BY-SA 4.0"
    dyes = next(i for i in out["items"] if i["source"] == "Wikimedia Commons")
    assert dyes["creator"] == "B. Dyer"
    # nothing private leaves: no post titles, handles or ids in any outbound URL
    for url in calls:
        low = unquote(url).lower()
        assert "sample" not in low and "dye study" not in low and "cl-" not in low
    # stored in Relate, linked to the topic and to the cues they match
    linked = st.query("MATCH (:InterestCluster {id:$c})-[r:INSPIRED_BY]->(i:Inspiration)-[:MATCHES]->(k:Cue) "
                      "RETURN DISTINCT k.name AS k", {"c": cid})
    assert {"ikat", "pochampally"} <= {r["k"] for r in linked}
    assert inspire.read(st, s.profile, cid)["items"][0]["title"] == titles[0]
    audit = egress.read_audit(s, 5)[-1]
    assert audit["approved"] and "ikat pochampally" in audit["preview"]["query"]


def test_curate_refuses_a_query_holding_a_private_marker(make_profile, monkeypatch):
    s, st = make_profile("private-taste", events=_events(), confirm=False)
    monkeypatch.setattr(inspire, "queries", lambda terms: ["pochampally sample 1"])
    with pytest.raises(egress.EgressBlocked):
        inspire.curate(st, s, _cid(st), fetch=_fake([]), get_bytes=_bytes)


def test_inspiration_api(make_profile, monkeypatch):
    s, st = make_profile("private-taste", events=_events(), confirm=False)
    monkeypatch.setattr(inspire, "_get_json", _fake([]))
    monkeypatch.setattr(inspire, "_get_bytes", _bytes)
    c = TestClient(create_app(s, st))
    cid = _cid(st)
    assert c.get(f"/api/interests/{cid}/inspiration").json()["items"] == []
    r = c.post(f"/api/interests/{cid}/inspiration")
    assert r.status_code == 200 and r.json()["items"]
    first = c.get(f"/api/interests/{cid}/inspiration").json()["items"][0]
    assert first["matched"] and first["cached"]
    img = c.get(f"/api/inspiration/{first['id']}/thumb")
    assert img.status_code == 200 and img.content == PNG and img.headers["content-type"] == "image/png"
    assert c.get("/api/inspiration/insp-000000000000/thumb").status_code == 404
    assert c.get("/api/inspiration/..%2F..%2Fsecrets/thumb").status_code == 404


def test_title_matches_outrank_tag_only_matches():
    terms = [{"name": "ikat", "weight": 10.0, "saves": 5}, {"name": "pochampally", "weight": 6.0, "saves": 3}]
    pic = {"page": "https://example.org/p", "thumb": "https://example.org/t.jpg"}
    ranked = inspire.rank([
        {**pic, "image": "https://example.org/1.jpg", "title": "Postage stamp", "tags": ["ikat", "pochampally"]},
        {**pic, "image": "https://example.org/2.jpg", "title": "Pochampally ikat sari", "tags": []},
    ], terms)
    assert [r["title"] for r in ranked] == ["Pochampally ikat sari", "Postage stamp"]


def test_narrow_pairs_widen_to_single_cues(make_profile):
    s, st = make_profile("private-taste", events=_events(), confirm=False)
    calls = []

    def sparse(url):
        calls.append(unquote(url))
        return {"results": []} if "openverse" in url else {"query": {"pages": {}}}
    out = inspire.curate(st, s, _cid(st), fetch=sparse, get_bytes=_bytes)
    assert "ikat" in out["queries"] and any("q=ikat&" in c for c in calls)
