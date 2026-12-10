"""Build the demo-studio profile: a fictional creator's activity, its discovered topics, and offline research.

    uv run python fixtures/demo/build_demo_studio.py          # rebuild data/demo-studio from scratch
    uv run second-brain --profile demo-studio serve --port 8770

Everything is synthetic: the activity comes from make_demo_studio.py and the research from the recorded
replay fixtures in fixtures/replay/sources.json (CC0, example.org links). No network, no keys.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import make_demo_studio  # noqa: E402

from second_brain import guide  # noqa: E402
from second_brain.config import repo_root  # noqa: E402
from second_brain.research import REPLAY_FIXTURE  # noqa: E402
from second_brain.research.base import ProviderError  # noqa: E402
from second_brain.research.replay import ReplayProvider  # noqa: E402
from second_brain.cli import seed_demo  # noqa: E402
from second_brain.store import Store  # noqa: E402

PROFILE = "demo-studio"


def _recorded(replay: ReplayProvider, question: str) -> bool:
    try:
        replay._entry(question)
        return True
    except ProviderError:
        return False


def main() -> None:
    events = make_demo_studio.build()
    out = Path(make_demo_studio.__file__).with_name(f"{PROFILE}.jsonl")
    out.write_text("".join(__import__("json").dumps(e, ensure_ascii=False) + "\n" for e in events), encoding="utf-8")
    s = seed_demo(PROFILE)
    with Store(s.store_path) as st:
        topics = st.query("MATCH (g:GoalCard {status:'confirmed'})-[:FOR_CLUSTER]->(cl:InterestCluster) "
                          "RETURN cl.id AS id, cl.label AS label ORDER BY cl.label")
        replay = ReplayProvider(repo_root() / REPLAY_FIXTURE)
        for t in topics:
            res = guide.topic_results(st, s.profile, t["id"])
            only = [q["id"] for q in res["tasks"] if _recorded(replay, q["text"])]
            if not only:  # leave it for live research rather than recording a failed run
                print(f"  {t['label']}: no recorded research, left for live research")
                continue
            job = guide.research_topic(st, s, t["id"], "replay", only=only, background=False)
            print(f"  {t['label']}: {len(job.get('results', []))} of {len(only)} recorded tasks researched")
            for err in job.get("errors", []):
                print(f"    error: {err['error']}")
    print(f"done: {s.store_path}")


if __name__ == "__main__":
    main()
