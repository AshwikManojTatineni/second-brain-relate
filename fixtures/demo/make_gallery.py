"""Make the six Devpost gallery images (1500x1000 PNG, 3:2) from the demo-studio profile (synthetic data).

    uv run python fixtures/demo/build_demo_studio.py
    AUTO_RESEARCH=off uv run second-brain --profile demo-studio serve --port 8770   # another terminal
    uv run --with playwright python fixtures/demo/make_gallery.py

Shot 5 shows a chat blend that already has an answer (record_demo_video.py makes one). The scheduler is off on the
server, so switching auto-research on for the shot sends nothing; it is paused again at the end.
Output: docs/gallery/01-cover.png ... 06-cypher.png
"""

from __future__ import annotations

import base64
import os
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).parent))
from record_demo_video import APP, CAPTION_JS, GENART, IKAT, TERMINAL_CYPHER, terminal  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "docs" / "gallery"
W, H = 1500, 1000
LENS = os.environ.get("DEMO_LENS", "lens-1c6c38b17b")
TASK = "keep finding artwork ideas for a textile exhibition that joins these interests"

COVER = """<html><body style="margin:0;width:{w}px;height:{h}px;display:flex;align-items:center;gap:56px;
padding:0 80px;box-sizing:border-box;background:radial-gradient(circle at 75% 50%,#1d2a22 0,#0e0e10 62%);
font-family:Segoe UI,system-ui,sans-serif;color:#fff">
<div style="flex:1">
  <div style="font-size:22px;letter-spacing:3px;color:#7fd3a0;font-weight:600">RELATE BY NEO4J HACKATHON</div>
  <div style="font-size:68px;font-weight:700;letter-spacing:-1.5px;line-height:1.05;margin-top:18px">Second Brain<br>with Relate</div>
  <div style="font-size:34px;font-weight:600;margin-top:28px;color:#f5f5f7">Limitless power,<br>limitless vision.</div>
  <div style="font-size:21px;margin-top:24px;color:#b8b8bd;line-height:1.5;max-width:560px">Your personal AI turns your saved
  posts into a private Relate graph, finds what you love, and researches it with cited sources while you're away.</div>
  <div style="font-size:16px;margin-top:30px;color:#8a8a8e">Synthetic demo data · local-first · open source</div>
</div>
<img src="data:image/png;base64,{img}" style="width:600px;height:600px;object-fit:cover;object-position:center;border-radius:24px;
background:#fff;box-shadow:0 30px 80px rgba(0,0,0,.55)">
</body></html>"""


BAND_JS = """(t) => { let b = document.getElementById('gallery-band');
  if (!b) { b = document.createElement('div'); b.id = 'gallery-band'; document.body.appendChild(b);
    Object.assign(b.style, {position:'fixed', left:0, right:0, top:0, zIndex:99999, background:'#111', color:'#fff',
      font:'600 20px Segoe UI,system-ui,sans-serif', padding:'16px 32px', boxShadow:'0 6px 24px rgba(0,0,0,.25)'}); }
  b.textContent = t; }"""


def caption(page, text: str) -> None:
    page.evaluate(BAND_JS, text)


def go(page, route: str) -> None:
    page.goto("about:blank")  # set_content keeps the URL, so the same route would not reload the app
    page.goto(f"{APP}/#/{route}")
    page.wait_for_load_state("networkidle")
    page.wait_for_timeout(1200)


def to(page, selector: str, offset: int = -90) -> None:
    # extra room below the page, so a section near the end can still scroll to the top
    page.evaluate("([s, o]) => { document.body.style.paddingBottom = '900px'; const e = document.querySelector(s);"
                  " if (e) window.scrollTo(0, e.getBoundingClientRect().top + window.scrollY + o); }", [selector, offset])
    page.wait_for_timeout(900)


def shot(page, name: str) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(OUT / name))
    print("wrote", OUT / name)


def api(page, method: str, path: str, body: dict | None = None):
    return page.evaluate("async ([m, p, b]) => (await fetch(p, {method: m, headers: {'content-type': "
                         "'application/json'}, body: b ? JSON.stringify(b) : undefined})).json()", [method, path, body])


def main() -> None:
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("CHROME") or None)
        cards = browser.new_page(viewport={"width": W, "height": H})
        # app shots: a 1200x800 view at 1.25x gives the same 1500x1000 image with larger, sharper text
        page = browser.new_page(viewport={"width": 1200, "height": 800}, device_scale_factor=1.25)

        # 2: the topic graph, with one cue selected
        go(page, f"topic/{IKAT}")
        to(page, f"#tg-{IKAT}")
        box = page.evaluate(f"""() => {{ const rs = [...document.querySelectorAll('#tg-{IKAT} svg circle')]
            .map(c => c.getBoundingClientRect()).filter(r => r.width);
          const x0 = Math.min(...rs.map(r => r.left)), y0 = Math.min(...rs.map(r => r.top));
          const x1 = Math.max(...rs.map(r => r.right)), y1 = Math.max(...rs.map(r => r.bottom)), m = 18;
          return {{x: x0 - m, y: y0 - m, width: x1 - x0 + 2 * m, height: y1 - y0 + 2 * m}}; }}""")
        graph_png = page.screenshot(clip=box)  # just the circle of posts and cues, for the cover
        cue = page.locator(f"#tg-{IKAT} text", has_text="pochampally").first
        if cue.count():
            cue.click()
            page.wait_for_timeout(800)
        to(page, f"#tg-{IKAT}", -100)
        caption(page, "Interests find themselves: 44 ikat posts, each green curve a repeat link in the Relate graph")
        shot(page, "02-topic-graph.png")

        # 1: cover, with the graph from shot 2
        cards.set_content(COVER.format(w=W, h=H, img=base64.b64encode(graph_png).decode()))
        cards.wait_for_timeout(500)
        shot(cards, "01-cover.png")

        # 3: curated for your taste
        go(page, f"topic/{IKAT}")
        page.wait_for_selector(f"#insp-{IKAT} .icard img", state="attached", timeout=20_000)
        to(page, f"#insp-{IKAT}", -100)
        page.wait_for_function(f"() => [...document.querySelectorAll('#insp-{IKAT} .icard img')]"
                               ".filter(i => i.complete && i.naturalWidth > 0).length >= 6", timeout=60_000)
        page.wait_for_timeout(800)
        to(page, f"#insp-{IKAT}", -100)
        caption(page, "Curated for your taste: openly licensed designs in the style you save, with license and credit")
        shot(page, "03-curated-for-your-taste.png")

        # 4: research with verified sources
        go(page, f"results/{IKAT}")
        page.evaluate("window.scrollBy(0, 250)")
        page.wait_for_timeout(700)
        caption(page, "Research done for you: a finding counts as verified only if it quotes its source word for word")
        shot(page, "04-verified-research.png")

        # 5: chat blend, auto-research on, and the answer
        go(page, "chat/all")
        api(page, "POST", f"/api/chat/{LENS}/auto", {"instruction": TASK, "every": 60, "cap": 12, "enabled": True,
                                                    "start_now": False})
        page.evaluate(f"MMAP=null; CVIEW='thread'; renderChat('{LENS}')")
        page.wait_for_selector(".thread .part.result", timeout=20_000)
        page.wait_for_timeout(1500)
        page.evaluate("() => { document.body.style.zoom = 0.94; document.querySelector('.composer').style.display = 'none';"
                      " const u = [...document.querySelectorAll('.thread *')].filter(e => e.children.length === 0 &&"
                      " e.textContent.startsWith('Auto-research run')).pop(); if (u) u.id = 'auto-turn'; }")
        page.wait_for_timeout(300)
        to(page, "#auto-turn", -80)
        caption(page, "Auto-research, back later: Gemini answered your standing task through each interest, "
                      "where they meet, and the result")
        shot(page, "05-chat-and-auto-research.png")
        api(page, "POST", f"/api/chat/{LENS}/auto/stop")

        # 6: the same answer straight from the .rl file
        cards.set_content(terminal(TERMINAL_CYPHER, "Where ikat and generative art meet: one Cypher query over cluster "
                                                   "membership, read straight from the embedded Relate file"))
        cards.evaluate("() => { document.body.style.zoom = 1.12; }")
        cards.wait_for_timeout(400)
        shot(cards, "06-cypher.png")
        browser.close()
    _ = GENART


if __name__ == "__main__":
    main()
