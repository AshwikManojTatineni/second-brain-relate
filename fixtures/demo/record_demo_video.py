"""Record the 2-minute demo video of the demo-studio profile (synthetic data), following docs/demo-video-script.md.

    uv run python fixtures/demo/build_demo_studio.py
    uv run second-brain --profile demo-studio serve --port 8770      # in another terminal
    uv run --with playwright python fixtures/demo/record_demo_video.py [--no-chat]

Drives a real browser through the app at 1280x800, with a caption bar standing in for narration. The two terminal
shots show the real output of the build and of the Cypher query (see TERMINAL_* below; rerun those commands to
refresh them). The wait for Gemini is cut out of the final video and marked in its caption. If Gemini fails, the
chat send is cut out and the script says so. Needs ffmpeg on PATH. Output: docs/demo/second-brain-demo.mp4
"""

from __future__ import annotations

import html
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from playwright.sync_api import TimeoutError as PlaywrightTimeout, sync_playwright

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "docs" / "demo" / "second-brain-demo.mp4"
APP = os.environ.get("DEMO_URL", "http://127.0.0.1:8770")
IKAT, GENART = "cl-2b12b25ee8", "cl-92147f1355"
QUESTION = "keep finding artwork ideas for a textile exhibition that joins these interests"
W, H = 1280, 800

TERMINAL_BUILD = """> uv run python fixtures/demo/build_demo_studio.py
demo-studio: imported 350 accepted / 0 duplicate / 0 rejected / 0 to review; 5475 repeat links; goals auto-confirmed (synthetic demo)
  creative coding + generative art: 2 of 2 recorded tasks researched
  ikat + handloom: 2 of 2 recorded tasks researched
  lofi + music production: no recorded research, left for live research
  sacred geometry + temple architecture: 2 of 2 recorded tasks researched
  short film + filmmaking: no recorded research, left for live research
  spices + regional cooking + street food: no recorded research, left for live research
done: data/demo-studio/demo-studio.rl"""

TERMINAL_CYPHER = """> uv run second-brain --profile demo-studio query "
    MATCH (a:InterestCluster)-[:HAS_MEMBER]->(:Activity)-[:ON_CONTENT]->(c:Content)
    WHERE a.label CONTAINS 'ikat'
    MATCH (b:InterestCluster)-[:HAS_MEMBER]->(:Activity)-[:ON_CONTENT]->(c)
    WHERE b.label CONTAINS 'generative'
    RETURN DISTINCT c.title AS post_where_they_meet"
[
  {"post_where_they_meet": "Code that tie-dyes warp threads"},
  {"post_where_they_meet": "Plotter drawings of ikat motifs"},
  {"post_where_they_meet": "Simulating dye bleed with noise"},
  {"post_where_they_meet": "Generative textile repeats"},
  {"post_where_they_meet": "An ikat pattern generator in p5.js"}
]
(0.7 s, read-only, straight from the embedded Relate file)"""

CARD = """<html><body style="margin:0;height:100vh;display:flex;align-items:center;justify-content:center;
background:{bg};font-family:Segoe UI,system-ui,sans-serif;color:{fg}">{body}</body></html>"""


def card(title: str, sub: str) -> str:
    return CARD.format(bg="#111", fg="#fff", body=f"""<div style="text-align:center;max-width:960px">
        <div style="font-size:54px;font-weight:700;letter-spacing:-1px">{title}</div>
        <div style="font-size:24px;margin-top:18px;color:#bbb;line-height:1.5">{sub}</div></div>""")


def terminal(text: str, note: str) -> str:
    return CARD.format(bg="#0c0c0c", fg="#e6e6e6", body=f"""<div style="width:1160px">
        <div style="font:15px Segoe UI;color:#8a8a8e;margin-bottom:10px">{note}</div>
        <pre style="font:17px Cascadia Mono,Consolas,monospace;line-height:1.55;white-space:pre-wrap;margin:0;
        background:#161616;border:1px solid #333;border-radius:10px;padding:22px 26px">{html.escape(text)}</pre></div>""")


CAPTION_JS = """(t) => { let b = document.getElementById('demo-caption');
  if (!b) { b = document.createElement('div'); b.id = 'demo-caption'; document.body.appendChild(b);
    Object.assign(b.style, {position:'fixed', left:'50%', bottom:'22px', transform:'translateX(-50%)', zIndex:99999,
      maxWidth:'1080px', background:'rgba(17,17,17,.88)', color:'#fff', font:'600 19px Segoe UI,system-ui,sans-serif',
      lineHeight:'1.45', padding:'12px 20px', borderRadius:'12px', textAlign:'center', pointerEvents:'none'}); }
  b.textContent = t; b.style.display = t ? 'block' : 'none'; }"""


class Recorder:
    def __init__(self, page):
        self.page, self.t0, self.cuts = page, time.monotonic(), []

    def now(self) -> float:
        return time.monotonic() - self.t0

    def say(self, text: str) -> None:
        self.page.evaluate(CAPTION_JS, text)

    def hold(self, seconds: float) -> None:
        self.page.wait_for_timeout(int(seconds * 1000))

    def go(self, route: str) -> None:
        self.say("")
        self.page.goto(f"{APP}/#/{route}")
        self.page.wait_for_load_state("networkidle")
        self.hold(1.2)

    def scroll_to(self, selector: str, block: str = "start") -> None:
        self.page.evaluate("([s, b]) => document.querySelector(s)?.scrollIntoView({behavior:'smooth', block:b})",
                           [selector, block])
        self.hold(1.2)

    def glide(self, pixels: int, steps: int = 20) -> None:
        for _ in range(steps):
            self.page.mouse.wheel(0, pixels / steps)
            self.page.wait_for_timeout(60)


def record(chat: bool) -> tuple[Path, list[tuple[float, float]], str]:
    tmp = ROOT / "data" / "demo-video-raw"
    shutil.rmtree(tmp, ignore_errors=True)
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("CHROME") or None)
        ctx = browser.new_context(viewport={"width": W, "height": H}, record_video_dir=str(tmp),
                                  record_video_size={"width": W, "height": H})
        page = ctx.new_page()
        r = Recorder(page)
        chat_note = "chat not attempted"

        # 0:00 title
        page.set_content(card("Second Brain with Relate",
                              "Your personal AI researches the topics you love but never find time for, "
                              "on your own terms.<br>It learns your taste and does the secondary work while you're away."
                              "<br><br><b style='color:#fff'>Limitless power, limitless vision.</b><br><br>"
                              "<span style='color:#f5a623;font-size:19px'>Synthetic demo data: a fictional creator, "
                              "no real account or post.</span>"))
        r.hold(6)

        # build output
        page.set_content(terminal(TERMINAL_BUILD, "Import into one embedded Relate file (.rl), no server, no keys"))
        r.say("You save hundreds of posts and never go back. Your AI reads them as a Relate graph: "
              "5,475 links between posts, six interests found, and nobody typed a topic.")
        r.hold(7)

        # topics & goals
        r.go("goals")
        r.say("Every interest becomes work your AI can take on. You decide what is worth its time.")
        r.glide(520)
        r.hold(2.5)

        # topic graph
        r.go(f"topic/{IKAT}")
        r.scroll_to(f"#tg-{IKAT}")
        r.say("It knows why you care: 44 ikat posts over a year, each green curve a link in the graph.")
        r.hold(4.5)
        cue = page.locator(f"#tg-{IKAT} text", has_text="pochampally").first
        if cue.count():
            cue.click()
            r.say("Your taste, traced post by post. Nothing is guessed.")
            r.hold(3.5)

        # curated for your taste: a live, keyless image search built from the topic's weighted cues
        r.scroll_to(f"#insp-{IKAT}", "start")
        page.evaluate("window.scrollBy(0, -70)")
        r.say("It curates your taste: only your strongest tags leave the computer, "
              "here ikat with pochampally, handloom and weaving.")
        r.hold(3.5)
        page.locator(f"#insp-{IKAT} .ibtn").click()
        page.wait_for_function(f"() => !document.querySelector('#insp-{IKAT} .ibtn')?.disabled", timeout=120_000)
        page.wait_for_function(f"() => [...document.querySelectorAll('#insp-{IKAT} .icard img')]"
                               ".filter(i => i.complete && i.naturalWidth > 0).length >= 6", timeout=60_000)
        r.say("Designs in the exact style you save, openly licensed and credited, kept in your graph.")
        r.hold(4.5)
        r.glide(330, 20)
        r.hold(2.5)

        # research
        r.go(f"results/{IKAT}")
        r.say("The secondary work, done for you: every finding is checked word for word "
              "against the source it quotes.")
        r.hold(3)
        r.glide(700, 30)
        r.hold(2)

        # chat blend + mind map
        r.go("chat/all")
        r.say("Blend two interests you'd love to combine but never get to.")
        for cid in (IKAT, GENART):
            browse = page.locator("details", has=page.locator("summary", has_text="Browse your topics")).first
            if not browse.evaluate("d => d.open"):
                browse.locator("summary").click()
                r.hold(1)
            page.locator(f"button[onclick=\"toggleSel('clusters','{cid}')\"]").first.click()
            r.hold(1.2)
        page.wait_for_selector("svg.mmap g.mn[data-k^='m']", timeout=15000)
        r.scroll_to("svg.mmap", "center")
        r.say("Your AI maps them from your own activity. Purple posts are where ikat and generative art "
              "already meet.")
        r.hold(4.5)

        if chat:
            # auto-research: a standing task, answered while you are away
            seg_from = r.now()
            r.scroll_to("#autocard", "center")
            r.say("Turn on auto-research: give your AI a standing task, and it keeps working "
                  "while you think about something else.")
            page.locator("#autoin").click()
            page.locator("#autoin").type(QUESTION, delay=30)
            page.select_option("#autoevery", "60")
            r.hold(1)
            page.locator("#autocard button", has_text="Start auto-research").click()
            r.hold(2.5)
            r.say("Every hour it researches these topics, refreshes pictures in your style and answers "
                  "your task from a new angle.")
            r.hold(4)
            wait_from = r.now()
            answered, tries = False, 0
            status_js = "async () => (await fetch('/api/chat/' + encodeURIComponent(LENS) + '/auto')).json()"
            deadline = time.monotonic() + 900
            while time.monotonic() < deadline and not answered:
                st = page.evaluate(status_js)
                if (st.get("runs") or 0) > tries:
                    tries = st["runs"]
                    answered = "answered in the chat" in (st.get("last_note") or "")
                    if not answered and tries < 4:
                        page.evaluate("async () => { await fetch(`/api/chat/${encodeURIComponent(LENS)}/auto/run`, "
                                      "{method: 'POST'}); }")
                        continue
                    if not answered:
                        break
                page.wait_for_timeout(3000)
            wait_to = r.now()
            if answered:
                r.cuts.append((wait_from, wait_to))
                chat_note = f"auto-research answered after {wait_to - wait_from:.0f} s and {tries} run(s) (cut)"
                page.evaluate("MMAP=null; CVIEW='thread'; renderChat()")
                r.hold(2)
                page.evaluate("[...document.querySelectorAll('.thread .part')].slice(-4)[0]?.scrollIntoView("
                              "{behavior:'smooth', block:'start'}); window.scrollBy(0, -90)")
                r.say("Back later: the run is done. Each interest's part, where they meet and the result, "
                      "citing your posts.")
                r.hold(6)
                res = page.locator(".thread .part.result").last
                if res.count():
                    res.scroll_into_view_if_needed()
                    page.evaluate("window.scrollBy(0, 120)")
                r.say("Your personal AI, working on your terms. Limitless power, limitless vision.")
                r.hold(6)
            else:
                r.cuts.append((seg_from, wait_to + 0.3))
                chat_note = "Gemini failed on every auto-research run; that part was cut out"

            # the demo should not keep spending quota after the recording
            page.evaluate("async () => { await fetch('/api/chat/' + encodeURIComponent(LENS) + '/auto/stop', "
                          "{method: 'POST'}); }")

        # cypher
        page.set_content(terminal(TERMINAL_CYPHER, "Same answer straight from the .rl file: one Cypher query "
                                                   "over cluster membership"))
        r.say("")
        r.hold(7)

        # end
        page.set_content(card("Second Brain with Relate",
                              "Your AI researches what you love while you live your life.<br>"
                              "Local first: your posts stay on your computer.<br>"
                              "Open source: github.com/AshwikManojTatineni/second-brain-relate"))
        r.hold(4)
        total = r.now()
        video = page.video.path()
        ctx.close()
        browser.close()
    print(f"recorded {total:.0f} s; {chat_note}")
    return Path(video), r.cuts, chat_note


def stitch(raw: Path, cuts: list[tuple[float, float]]) -> None:
    OUT.parent.mkdir(parents=True, exist_ok=True)
    keep = " + ".join(f"between(t,{a:.2f},{b:.2f})" for a, b in cuts)
    vf = f"select='not({keep})',setpts=N/FRAME_RATE/TB" if cuts else "null"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(raw), "-vf", f"{vf},fps=30,format=yuv420p",
                    "-an", "-c:v", "libx264", "-crf", "20", "-preset", "medium", "-movflags", "+faststart",
                    str(OUT)], check=True)
    dur = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(OUT)],
                         capture_output=True, text=True).stdout.strip()
    print(f"wrote {OUT.relative_to(ROOT)} ({float(dur):.0f} s)")


if __name__ == "__main__":
    raw, cuts, _ = record(chat="--no-chat" not in sys.argv)
    stitch(raw, cuts)
