"""Generate fixtures/demo/demo-studio.jsonl: a fictional creator's Instagram saves and likes, for demos and videos.

Everything here is invented: titles, captions and hashtags are templated, links are example.org placeholders, and
no real account, person or post is referenced. The output is deterministic (fixed seed), so the demo looks the same
on every machine. Run:  uv run python fixtures/demo/make_demo_studio.py
"""

from __future__ import annotations

import json
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path

SEED = 20261210
START, END = datetime(2025, 9, 1, tzinfo=timezone.utc), datetime(2026, 12, 8, tzinfo=timezone.utc)

# Each interest: the hints that define it, subjects to post about, and its busiest months (to give it a history).
INTERESTS = {
    "film": {
        "hints": ["short film", "filmmaking"],
        "extra": ["cinematography", "storyboarding", "color grading", "lighting", "screenwriting"],
        "subjects": ["a one-room short film", "natural window light", "a two-minute horror short", "handheld long takes",
                     "storyboarding with thumbnails", "color grading in DaVinci Resolve", "a no-budget sci-fi short",
                     "practical lighting with lamps", "writing a twist ending", "framing dialogue scenes",
                     "sound design for silence", "shooting golden hour on a phone"],
        "kinds": ["tutorial", "breakdown", "behind the scenes"],
        "peak": (2025, 10),
    },
    "ikat": {
        "hints": ["ikat", "handloom"],
        "extra": ["textiles", "natural dyes", "weaving", "pochampally"],
        "subjects": ["tie-resist dyeing of warp threads", "double ikat from Pochampally", "indigo vats at home",
                     "reading an ikat pattern before weaving", "a handloom sari taking 40 days", "madder and turmeric dyes",
                     "why ikat edges blur", "tying motifs on a frame", "single vs double ikat", "a weaver's warping mill",
                     "rescuing a faded ikat dupatta", "geometric parrots in telia rumal"],
        "kinds": ["process", "explainer", "craft story"],
        "peak": (2026, 2),
    },
    "genart": {
        "hints": ["generative art", "creative coding"],
        "extra": ["p5.js", "flow fields", "plotter art", "shaders"],
        "subjects": ["flow fields with Perlin noise", "a pen plotter drawing in one line", "circle packing",
                     "recursive subdivision grids", "your first p5.js sketch", "palettes from photographs",
                     "truchet tile patterns", "a shader that breathes", "reaction-diffusion patterns", "glitch textures",
                     "long-form generative editions", "turning noise into terrain"],
        "kinds": ["tutorial", "code walkthrough", "artwork"],
        "peak": (2026, 5),
    },
    "temple": {
        "hints": ["temple architecture", "sacred geometry"],
        "extra": ["stone carving", "heritage", "dravidian architecture"],
        "subjects": ["the gopuram as a vertical story", "mandala floor plans", "Hampi at sunrise",
                     "how a stone pillar is carved", "Dravidian vs Nagara styles", "fractal shikharas",
                     "acoustics of musical pillars", "proportions in a temple grid", "restoring a step well",
                     "light through a jali screen", "the Ramappa temple's floating bricks", "carved yali brackets"],
        "kinds": ["explainer", "travel", "history"],
        "peak": (2026, 7),
    },
    "food": {
        "hints": ["street food", "regional cooking"],
        "extra": ["food photography", "hyderabadi food", "spices"],
        "subjects": ["Hyderabadi haleem at dawn", "a dosa cart's 30-year batter", "Irani chai and osmania biscuits",
                     "tempering spices in mustard oil", "a mirchi bajji stall", "shooting steam in food photos",
                     "grinding masala on stone", "pani puri water three ways", "a night market in Old City",
                     "slow-cooked dum biryani", "plating street food for a menu", "the perfect crispy vada"],
        "kinds": ["recipe", "food vlog", "photography tip"],
        "peak": (2026, 9),
    },
    "music": {
        "hints": ["music production", "lofi"],
        "extra": ["synths", "sampling", "ambient"],
        "subjects": ["a lofi beat from a vinyl sample", "tape saturation on drums", "a modular synth patch",
                     "field recordings as texture", "chopping a sitar loop", "sidechain for a gentle pump",
                     "an ambient pad in four steps", "mixing on headphones", "a melody from a temple bell",
                     "making rain sounds from noise", "humanizing MIDI drums", "a 90-second beat challenge"],
        "kinds": ["tutorial", "beat breakdown", "studio tour"],
        "peak": (2026, 11),
    },
}

# Posts that sit in two interests at once: the places where blends meet.
OVERLAPS = {
    ("ikat", "genart"): ["an ikat pattern generator in p5.js", "simulating dye bleed with noise",
                         "plotter drawings of ikat motifs", "generative textile repeats", "code that tie-dyes warp threads"],
    ("film", "temple"): ["shooting a short film inside a 900-year-old temple", "lighting stone corridors for night scenes",
                         "a heritage walk filmed as a one-shot", "location scouting at Hampi"],
    ("film", "food"): ["a two-minute street food documentary", "filming a chai stall like a thriller",
                       "food close-ups with a macro lens", "editing rhythm for cooking videos"],
    ("genart", "music"): ["audio-reactive visuals in p5.js", "a shader driven by a kick drum",
                          "generative music with Markov chains", "visualising a lofi beat"],
    ("ikat", "temple"): ["ikat motifs borrowed from temple carvings", "weaving a gopuram into a sari border",
                         "sacred geometry in textile grids"],
    ("food", "music"): ["a beat made only from kitchen sounds", "sampling a sizzling tawa"],
}

FORMATS = ["{s}", "How to: {s}", "Breakdown — {s}", "{s} (saving this)", "I tried {s}", "{s}, explained"]
CAPTION = ["Saving this for the weekend.", "This changed how I think about it.", "Need to try this next.",
           "The detail here is unreal.", "Coming back to this one.", "Notes for my next project."]


def _when(rng: random.Random, peak: tuple[int, int]) -> datetime:
    """Mostly around the interest's peak month, with a long tail across the whole period."""
    if rng.random() < 0.6:
        base = datetime(peak[0], peak[1], 1, tzinfo=timezone.utc)
        t = base + timedelta(days=rng.gauss(10, 35))
    else:
        t = START + (END - START) * rng.random()
    t = min(max(t, START), END)
    return t.replace(hour=rng.randint(7, 23), minute=rng.randint(0, 59), second=0, microsecond=0)


def _tags(rng: random.Random, keys: tuple[str, ...]) -> list[str]:
    hints = []
    for k in keys:
        hints += INTERESTS[k]["hints"] + rng.sample(INTERESTS[k]["extra"], 2)
    return list(dict.fromkeys(hints))


def build() -> list[dict]:
    rng = random.Random(SEED)
    posts: list[tuple[str, tuple[str, ...], str, str]] = []
    for key, it in INTERESTS.items():
        for s in it["subjects"]:
            for f in rng.sample(FORMATS, 3):
                posts.append((f.format(s=s), (key,), rng.choice(it["kinds"]), key))
    for pair, subjects in OVERLAPS.items():
        for s in subjects:
            posts.append((s[0].upper() + s[1:], pair, "explainer", pair[0]))
    events, n = [], 0
    for i, (title, keys, kind, home) in enumerate(posts):
        ref = f"studio-post-{i + 1:03d}"
        tags = _tags(rng, keys)
        caption = f"{rng.choice(CAPTION)} " + " ".join("#" + t.replace(" ", "").replace(".", "") for t in tags[:5])
        first = _when(rng, INTERESTS[home]["peak"])
        actions = ["save", "like"] if rng.random() < 0.45 else [rng.choice(["save", "like", "like"])]
        for j, action in enumerate(actions):
            n += 1
            events.append({"schema_version": 1, "platform": "instagram", "origin": "demo_fixture",
                           "event_id": f"studio-{n:04d}", "content_ref": ref, "action": action,
                           "occurred_at": (first + timedelta(minutes=2 * j)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                           "title": title[0].upper() + title[1:], "caption": caption, "topic_hints": tags,
                           "content_kind": kind, "permalink": f"https://example.org/demo-studio/p/{ref}"})
    events.sort(key=lambda e: e["occurred_at"])
    return events


if __name__ == "__main__":
    out = Path(__file__).with_name("demo-studio.jsonl")
    ev = build()
    out.write_text("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in ev), encoding="utf-8")
    print(f"wrote {len(ev)} events for {len({e['content_ref'] for e in ev})} posts to {out}")
