from __future__ import annotations

import json
import zipfile

import pytest

from second_brain import mydata
from second_brain.cli import main
from second_brain.config import settings_for
from second_brain.store import Store

from .test_muse_connector import SAMPLE

ROOT_SAMPLE = "fixtures/samples/simple-saves.csv"


def test_loosen_maps_everyday_columns():
    r = mydata.loosen({"URL": "https://www.instagram.com/p/x1/", "Name": "Ikat sari", "Tags": "#ikat; handloom",
                       "Saved At": "1767225600", "Type": "liked"})
    assert r["permalink"] == "https://www.instagram.com/p/x1/" and r["content_ref"] == r["permalink"]
    assert r["title"] == "Ikat sari" and r["topic_hints"] == ["ikat", "handloom"]
    assert r["action"] == "like" and r["occurred_at"] == "2026-01-01T00:00:00Z" and r["schema_version"] == 1
    assert mydata.loosen({"link": "https://e.org/1", "caption": "loom day #ikat #hand_loom"})["topic_hints"] == \
        ["ikat", "hand loom"]  # hashtags from the caption when there is no tag column
    assert mydata.loosen({"url": "https://e.org/1", "date": "01/03/2026"})["occurred_at"] == "2026-03-01T00:00:00Z"
    contract = {"schema_version": 1, "action": "save", "content_ref": "p1", "origin": "muse_export"}
    assert mydata.loosen(contract) is contract  # rows already in the app's format pass through untouched


def _run(tmp_path, folder, *extra):
    return main(["--data", str(tmp_path / "data"), "start", "--folder", str(folder), "--no-serve", *extra])


def test_start_imports_every_format_and_is_safe_to_rerun(tmp_path, capsys):
    drop = tmp_path / "drop"
    (drop / "more").mkdir(parents=True)
    (drop / "a.csv").write_text("link;title;hashtags;date\nhttps://e.org/1;Loom;#ikat #weave;2026-01-02\n"
                                "https://e.org/2;Dye;ikat|weave;2026-01-09\n", encoding="utf-8")
    (drop / "more" / "b.json").write_text(json.dumps({"saves": [{"url": "https://e.org/3", "tags": ["ikat", "weave"],
                                                                 "date": "2026-01-20"}]}), encoding="utf-8")
    (drop / "c.jsonl").write_text('{"url": "https://e.org/4", "tags": "ikat,weave", "date": "2026-02-01"}\n',
                                  encoding="utf-8")
    (drop / "notes.md").write_text("ignored", encoding="utf-8")
    assert _run(tmp_path, drop) == 0
    out = capsys.readouterr().out
    assert "a.csv: 2 new" in out and "b.json: 1 new" in out and "c.jsonl: 1 new" in out and "notes.md" not in out
    assert _run(tmp_path, drop) == 0
    assert "0 new rows" in capsys.readouterr().out
    s = settings_for("me", tmp_path / "data")
    with Store(s.store_path) as st:
        assert st.one("MATCH (a:Activity) RETURN count(a) AS n")["n"] == 4


def test_start_reads_only_likes_and_saves_from_a_zipped_export(tmp_path, capsys):
    drop = tmp_path / "drop"
    drop.mkdir()
    with zipfile.ZipFile(drop / "instagram-export.zip", "w") as z:
        z.writestr("your_instagram_activity/saved/saved_posts.html", SAMPLE)
        z.writestr("your_instagram_activity/messages/inbox/friend/message_1.json",
                   json.dumps({"participants": [{"name": "Friend"}],
                               "messages": [{"sender_name": "Friend", "content": "secret plan", "timestamp_ms": 1}]}))
        z.writestr("personal_information/personal_information.json", json.dumps({"profile": [{"name": "Me"}]}))
    assert _run(tmp_path, drop) == 0
    out = capsys.readouterr().out
    assert "message_1.json" not in out and "personal_information" not in out
    s = settings_for("me", tmp_path / "data")
    with Store(s.store_path) as st:
        dump = json.dumps(st.query("MATCH (n) RETURN properties(n) AS p"), default=str)
        assert st.one("MATCH (a:Activity) RETURN count(a) AS n")["n"] == 2
        assert "secret plan" not in dump and "Friend" not in dump
    assert (tmp_path / "data" / "me" / "unpacked" / "instagram-export").is_dir()
    assert not any(p.suffix == ".html" for p in drop.rglob("*"))  # nothing unpacked into the drop folder


def test_zip_that_escapes_its_folder_is_refused(tmp_path):
    drop = tmp_path / "drop"
    drop.mkdir()
    with zipfile.ZipFile(drop / "bad.zip", "w") as z:
        z.writestr("../../escape.csv", "url\nhttps://e.org/x\n")
    with pytest.raises(ValueError):
        mydata.find_sources(drop, settings_for("me", tmp_path / "data"))
    assert not (tmp_path / "escape.csv").exists()


def test_start_refuses_demo_profiles_and_the_sample_forms_interests(tmp_path, capsys):
    assert main(["--data", str(tmp_path / "data"), "--profile", "demo-x", "start", "--no-serve",
                 "--folder", str(tmp_path)]) != 0
    from second_brain.config import repo_root

    drop = tmp_path / "drop"
    drop.mkdir()
    (drop / "simple-saves.csv").write_bytes((repo_root() / ROOT_SAMPLE).read_bytes())
    assert _run(tmp_path, drop) == 0
    out = capsys.readouterr().out
    assert "24 new" in out and "ikat" in out and "generative art" in out
