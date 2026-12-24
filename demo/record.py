"""Record the demo walkthrough: a real Gemini run, narrated, captioned and edited, assembled with ffmpeg.

    uv run python demo/record.py    (server must be running at BASE with a real model)
    BASE=https://incident-triage-agents.vercel.app uv run python demo/record.py    (film the live site, with Slack)

Slack scenes: the recorder pauses, writes out/slack_request.json, and waits for a real screenshot of the channel
at out/slack_<name>.png (taken by a person or a signed-in browser). The pause is cut out of the video.

Editing is done in two places. In the browser: captions, chapter cards, click highlights and zoom-ins are
drawn as overlays while recording. In ffmpeg: narration is laid on the timeline, waits for the model are
sped up 4x, and the video fades in and out.
"""
from __future__ import annotations

import base64
import os
import json
import re
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

from playwright.sync_api import sync_playwright

BASE = os.environ.get("BASE", "http://localhost:8765").rstrip("/")
OUT = Path(__file__).parent / "out"
OUT.mkdir(exist_ok=True)
VOICE, RATE = "Daniel", "188"
TITLE = (Path(__file__).parent / "title.html").resolve().as_uri()
FAST = float(os.environ.get("FAST", "4"))  # speed-up for model waits; the on-screen badge is redrawn to match when it is not 4
THREADS = os.environ.get("ENCODE_THREADS", "2")  # keep the encode gentle on a laptop
# closing card: numbers from eval_results_v3.json and the test suite
DRY = "--dry" in __import__("sys").argv  # walk every scene without capturing or encoding, to check the script still matches the page
WRAP_HEAD = "56 of 60 real-model runs pass"
WRAP_LINE = "18 of 18 broken services recovered · 22 of 22 injection runs · OWASP agentic map · audit log · MCP · 115 tests · CI"
WRAP_SAY = ("Every decision and action goes into a tamper evident audit log, and other agents can call the team over M C P, with no way past the human. "
            "More than a hundred tests inject these failures. On the real model, thirty scenarios passed fifty six of sixty runs, "
            "and the approved plan brought the broken service back eighteen times out of eighteen. Try it live, with the link below.")

OVERLAY_JS = r"""
(() => {
  const css = `
  #__cap{position:fixed;left:50%;bottom:34px;transform:translateX(-50%);max-width:1100px;padding:10px 20px;border-radius:10px;
    background:rgba(8,10,14,.82);color:#fff;font:600 26px/1.4 -apple-system,system-ui,sans-serif;text-align:center;
    z-index:2147483647;opacity:0;transition:opacity .25s;pointer-events:none;box-shadow:0 6px 24px rgba(0,0,0,.35)}
  #__chap{position:fixed;left:36px;top:96px;z-index:2147483647;pointer-events:none;opacity:0;transform:translateX(-20px);
    transition:all .45s cubic-bezier(.2,.7,.2,1);font-family:-apple-system,system-ui,sans-serif}
  #__chap .n{font:700 14px/1 ui-monospace,monospace;color:#3ddc97;letter-spacing:.2em}
  #__chap .t{margin-top:6px;font:700 30px/1.1 -apple-system,system-ui,sans-serif;color:#fff;padding:8px 14px;
    background:linear-gradient(90deg,rgba(91,140,255,.95),rgba(61,220,151,.9));border-radius:8px}
  #__fast{position:fixed;right:30px;top:90px;z-index:2147483647;pointer-events:none;opacity:0;transition:opacity .25s;
    font:700 18px/1 -apple-system,system-ui,sans-serif;color:#0b0d12;background:#ffd166;padding:8px 12px;border-radius:999px}
  .__ring{position:fixed;width:18px;height:18px;margin:-9px 0 0 -9px;border-radius:50%;border:3px solid #ffd166;
    z-index:2147483647;pointer-events:none;animation:__r .6s ease-out forwards}
  @keyframes __r{to{transform:scale(3.2);opacity:0}}`;
  function boot() {
    if (document.getElementById('__cap')) return;
    const root = document.documentElement;
    const st = document.createElement('style'); st.textContent = css; root.appendChild(st);
    for (const id of ['__cap', '__chap', '__fast']) { const d = document.createElement('div'); d.id = id; root.appendChild(d); }
    document.getElementById('__fast').textContent = '⏩ 4× speed';
    addEventListener('mousedown', e => { const r = document.createElement('div'); r.className = '__ring';
      r.style.left = e.clientX + 'px'; r.style.top = e.clientY + 'px'; root.appendChild(r); setTimeout(() => r.remove(), 700); }, true);
  }
  window.__cap = (parts) => { boot(); const el = document.getElementById('__cap'); let t = 0;
    (window.__capT || []).forEach(clearTimeout); window.__capT = [];
    parts.forEach(([txt, ms]) => { window.__capT.push(setTimeout(() => { el.textContent = txt; el.style.opacity = 1; }, t)); t += ms; });
    window.__capT.push(setTimeout(() => el.style.opacity = 0, t)); };
  window.__chap = (n, txt) => { boot(); const el = document.getElementById('__chap');
    el.innerHTML = `<div class="n">${n}</div><div class="t">${txt}</div>`; el.style.opacity = 1; el.style.transform = 'none';
    setTimeout(() => { el.style.opacity = 0; el.style.transform = 'translateX(-20px)'; }, 3200); };
  window.__shot = (src, s, origin) => { let d = document.getElementById('__shot');
    if (!src) { if (d) { d.style.opacity = 0; setTimeout(() => d.remove(), 500); } return; }
    if (!d) { d = document.createElement('div'); d.id = '__shot'; document.documentElement.appendChild(d); }
    d.style.cssText = 'position:fixed;inset:0;z-index:2147483000;background:#0b0d12;display:grid;place-items:center;overflow:hidden;opacity:0;transition:opacity .4s';
    d.innerHTML = '<img style="max-width:94%;max-height:86%;border-radius:12px;box-shadow:0 20px 80px rgba(0,0,0,.6);transition:transform 1.2s cubic-bezier(.3,.7,.2,1)">';
    const im = d.firstChild; im.src = src; im.style.transformOrigin = origin || '50% 50%';
    requestAnimationFrame(() => requestAnimationFrame(() => { d.style.opacity = 1; }));
    setTimeout(() => { im.style.transform = `scale(${s || 1})`; }, 1500); };
  window.__fast = (on) => { boot(); document.getElementById('__fast').style.opacity = on ? 1 : 0; };
  window.__zoom = (sel, s) => { const b = document.body; b.style.transition = 'transform .9s cubic-bezier(.3,.7,.2,1)';
    if (!sel) { b.style.transform = 'none'; return; }
    const el = document.querySelector(sel); if (!el) return;
    const r = el.getBoundingClientRect();
    b.style.transformOrigin = `${r.left + r.width / 2 + scrollX}px ${r.top + Math.min(r.height, innerHeight) / 2 + scrollY}px`;
    b.style.transform = `scale(${s || 1.35})`; };
  if (document.readyState !== 'loading') boot(); else addEventListener('DOMContentLoaded', boot);
})();
"""


def tts(i: int, text: str) -> tuple[Path, float]:
    aiff = OUT / f"n{i:02d}.aiff"
    subprocess.run(["say", "-v", VOICE, "-r", RATE, "-o", str(aiff), text], check=True)
    dur = float(subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                         "-of", "csv=p=0", str(aiff)]).decode().strip())
    return aiff, dur


def caption_parts(text: str, dur: float) -> list[tuple[str, int]]:
    """Split narration into caption lines of at most ~90 characters, timed by length."""
    parts: list[str] = []
    for sent in re.split(r"(?<=[.!?])\s+", text.strip()):
        while len(sent) > 95:
            cut = max(sent.rfind(", ", 0, 95), sent.rfind(": ", 0, 95), sent.rfind("; ", 0, 95))
            cut = cut if cut > 30 else sent.rfind(" ", 0, 90)
            parts.append(sent[:cut + 1].strip())
            sent = sent[cut + 1:].strip()
        if sent:
            parts.append(sent)
    total = sum(len(p) for p in parts) or 1
    return [(p, int(dur * 1000 * len(p) / total)) for p in parts]


def title_url(**kw: str) -> str:
    return TITLE + "?" + urllib.parse.urlencode(kw)


def main() -> None:
    cues: list[tuple[float, Path]] = []
    fast: list[tuple[float, float]] = []
    cuts: list[tuple[float, float]] = []  # pauses while a Slack screenshot is taken; removed in the edit
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        # 1920x1080 CSS pixels at 2x density = 3840x2160 frames, captured from Chrome's screencast
        # (Playwright's own recorder encodes low-bitrate VP8, which looks soft on YouTube).
        ctx = browser.new_context(viewport={"width": 1920, "height": 1080}, device_scale_factor=2)
        ctx.add_init_script(OVERLAY_JS)
        page = ctx.new_page()
        frames_dir = OUT / "frames"
        if frames_dir.exists():
            for f in frames_dir.glob("*.jpg"):
                f.unlink()
        frames_dir.mkdir(exist_ok=True)
        frames: list[tuple[float, Path]] = []
        cdp = ctx.new_cdp_session(page)

        def on_frame(ev):
            fp = frames_dir / f"{len(frames):06d}.jpg"
            fp.write_bytes(base64.b64decode(ev["data"]))
            frames.append((ev["metadata"]["timestamp"], fp))
            cdp.send("Page.screencastFrameAck", {"sessionId": ev["sessionId"]})

        cdp.on("Page.screencastFrame", on_frame)
        if not DRY:
            cdp.send("Page.startScreencast", {"format": "jpeg", "quality": 92, "maxWidth": 3840, "maxHeight": 2160})
        t0 = time.monotonic()
        t0_wall = time.time()
        n = 0

        def now() -> float:
            return time.monotonic() - t0

        def scene(text: str, action=None, min_s: float = 0.0):
            nonlocal n
            n += 1
            aiff, dur = tts(n, text)
            start = now()
            cues.append((start, aiff))
            page.evaluate("p => window.__cap(p)", caption_parts(text, dur))
            if action:
                action()
            remaining = max(dur, min_s) + 0.5 - (now() - start)
            if remaining > 0:
                page.wait_for_timeout(int(remaining * 1000))

        def chapter(num: str, title: str):
            page.evaluate("([n, t]) => window.__chap(n, t)", [num, title])

        def wait_done(timeout_s: float = 200) -> str:
            """Wait for the run to finish; the wait is sped up in the edit."""
            page.wait_for_timeout(600)
            a = now()
            page.evaluate("window.__fast(true)")
            end = time.monotonic() + timeout_s
            status = "timeout"
            while time.monotonic() < end:
                if page.evaluate("!document.getElementById('run').disabled"):
                    status = page.evaluate("live ? live.status : 'unknown'")
                    break
                page.wait_for_timeout(500)
            page.evaluate("window.__fast(false)")
            if status in ("failed", "timeout", "escalated"):
                raise SystemExit(f"run ended {status}: not worth recording (check the model quota), stopping before the encode")
            b = now()
            if b - a > 2:
                fast.append((a, b))
            page.wait_for_timeout(500)
            return status

        def smooth_scroll(y: int):
            page.evaluate(f"window.scrollTo({{top: {y}, behavior: 'smooth'}})")

        def scroll_to(sel: str, block: str = "center"):
            page.evaluate(f"document.querySelector({json.dumps(sel)})?.scrollIntoView({{behavior:'smooth', block:'{block}'}})")
            page.wait_for_timeout(900)

        def zoom(sel: str | None, s: float = 1.35):
            page.evaluate("([q, s]) => window.__zoom(q, s)", [sel, s])

        def human(s: str) -> str:
            return s.replace("_", " ")

        def slack_shot(name: str) -> str:
            """Pause until a real screenshot of the Slack channel is in out/, and cut the pause from the video."""
            shot = OUT / f"slack_{name}.png"
            if DRY:
                return "data:image/svg+xml," + urllib.parse.quote(
                    "<svg xmlns='http://www.w3.org/2000/svg' width='1400' height='800'><rect width='100%' height='100%' fill='#fff'/></svg>")
            shot.unlink(missing_ok=True)
            page.wait_for_timeout(400)
            a = now()
            req = OUT / "slack_request.json"
            json.dump({"name": name, "incident": page.evaluate("current"), "save_to": str(shot)}, open(req, "w"))
            print("waiting for", shot, flush=True)
            deadline = time.monotonic() + 1200
            while not shot.exists():
                if time.monotonic() > deadline:
                    raise SystemExit(f"no Slack screenshot at {shot}")
                page.wait_for_timeout(500)
            page.wait_for_timeout(700)  # let the file finish writing
            req.unlink(missing_ok=True)
            src = "data:image/png;base64," + base64.b64encode(shot.read_bytes()).decode()
            cuts.append((a, now()))
            return src

        # 1. title
        page.goto(title_url())
        scene("Incident Triage Agents. When production breaks at three in the morning, a small team has no SRE on call. "
              "This system handles the first fifteen minutes of incident response, with five cooperating AI agents, and a human in control.")

        def tab(name: str):
            page.locator(f".tabs button[data-tab={name}]").click()
            page.wait_for_timeout(500)

        def triage(sample_title: str, chaos: bool = False):
            page.locator("#seg-samples").click()
            page.locator("#samples").get_by_text(sample_title, exact=True).click()
            page.locator("#chaos").set_checked(chaos)
            page.wait_for_timeout(400)
            page.get_by_role("button", name="Triage incident").click()

        # 2. the app
        page.goto(BASE)
        page.wait_for_timeout(700)
        chapter("01", "Break a real service")
        scene("This is the live app, running on Google Gemini. You can paste an alert, pick a sample, or do something harder: "
              "break a real service and let the agents repair it.",
              lambda: (page.wait_for_timeout(2500), page.locator("#seg-break").click(), page.wait_for_timeout(600), zoom("#breaks", 1.5)), min_s=3)
        zoom(None)
        page.wait_for_timeout(600)

        # 3. break checkout and triage it
        scene("One click starts a small checkout service and exhausts its database connections. Its health check now really returns five oh three. "
              "The router and the log analyst start in parallel.",
              lambda: page.locator("#breaklist button").first.click())
        scene("The analyst does not just read the log. It can inspect the live service with read only tools, "
              "and it must test competing causes before it commits to one.", min_s=4)
        status = wait_done()
        probes = page.evaluate("live.events.filter(e => e.agent === 'log_analyst' && e.kind === 'tool_call').length")

        # the card is posted when the plan starts waiting for a human
        card = slack_shot("card")
        chapter("02", "The team hears about it in Slack")
        scene("As soon as the plan is ready, a card lands in the team's Slack channel, with the diagnosis, the evidence and the plan. "
              "It has no approve button on purpose. The button opens the review page, behind the same human gate.",
              lambda: page.evaluate("([a, b, c]) => window.__shot(a, b, c)", [card, 1.35, "78% 35%"]), min_s=6)
        page.evaluate("window.__shot(null)")
        page.wait_for_timeout(600)

        chapter("03", "Evidence, not guesses")

        def show_diag():
            tab("diagnosis")
            scroll_to("#hyps" if page.locator("#hyps").count() else "#diag")
            zoom("#hyps" if page.locator("#hyps").count() else "#diag", 1.3)

        looked = (f"Here it ran {probes} read only check{'s' if probes != 1 else ''} on the service first. " if probes
                  else "Here the log already showed the trigger, so it chose not to spend extra checks. ")
        scene(looked + "It lists each hypothesis as supported or ruled out, with the reason. "
              "Confidence is scored by code from the evidence, not taken from the model.", show_diag, min_s=5)
        zoom(None)
        page.wait_for_timeout(600)

        def show_evidence():
            scroll_to("#evidence")
            zoom("#evidence", 1.25)

        scene("Every evidence line must appear word for word in the input or in tool output, or code removes it.", show_evidence, min_s=4)
        zoom(None)
        page.wait_for_timeout(600)

        # 5. approve
        def approve():
            tab("plan")
            smooth_scroll(0)
            page.wait_for_timeout(2600)
            if page.locator("#note").count():
                scroll_to("#note")
                if page.locator("#who").count():
                    page.locator("#who").fill("Upwan")
                page.locator("#note").fill("Approved. Roll back first, then check pool size.")
                page.wait_for_timeout(600)
                page.get_by_role("button", name="Approve plan").click()
                page.wait_for_selector("#exec", timeout=60000)
                page.wait_for_timeout(600)
                scroll_to("#updown")
                zoom("#updown", 1.3)

        chapter("04", "A human approves, then it runs")
        scene(f"The plan is built only from ten allow listed actions, checked by a deterministic policy engine and an adversarial verifier. "
              f"The incident is {human(status)}. Nothing has run. The engineer approves, and the plan runs against the broken service.", approve, min_s=7)
        scene("These are real health checks. Red is before the plan: five oh three. Green is after: two hundred, "
              "and it stayed up through the watch window.", min_s=5)
        zoom(None)
        page.wait_for_timeout(600)

        decision = slack_shot("decision")
        scene("The channel hears the outcome too: who approved, what ran, and that health is back. "
              "The message also carries the audit log's fingerprint, so a copy lives outside our database.",
              lambda: page.evaluate("([a, b, c]) => window.__shot(a, b, c)", [decision, 1.0, "50% 50%"]), min_s=5)
        page.evaluate("window.__shot(null)")
        page.wait_for_timeout(600)

        def confirm():
            scroll_to(".checkbox")
            zoom(".checkbox", 1.25)
            page.wait_for_timeout(2500)
            if page.locator("#vnote").count():
                page.locator("#vnote").fill("No connection errors for 10 minutes.")
                page.wait_for_timeout(500)
                page.get_by_role("button", name="Checks passed").click()

        scene("But agents never declare victory: the incident only closes "
              "when a human confirms. A fix that does not hold reopens it, and memory remembers that.", confirm, min_s=5)
        zoom(None)
        page.wait_for_timeout(600)

        def show_timeline():
            smooth_scroll(0)
            tab("trace")
            scroll_to(".tl")
            zoom(".tl", 1.3)

        cents = page.evaluate("((live.state.usage || {}).est_cost_usd || 0) * 100")  # say what this run really cost
        scene("Every step is traced, with latency, tokens and cost. "
              + (f"This incident cost {cents:.1f} cents at paid Gemini prices, and nothing on the free tier." if cents else ""), show_timeline, min_s=4)
        zoom(None)
        smooth_scroll(0)
        page.wait_for_timeout(900)

        # 6. chaos mode
        chapter("05", "Chaos mode")

        def arm_chaos():
            page.wait_for_timeout(1000)
            zoom("#chaos", 1.6)
            page.wait_for_timeout(1500)
            zoom(None)
            page.wait_for_timeout(500)
            triage("Search worker OOMKilled", chaos=True)

        scene("Now let's break the model on purpose. Chaos mode injects real faults into this run: "
              "a provider outage, a timeout, broken JSON, and an invented log line.", arm_chaos, min_s=5)
        wait_done()

        def show_chaos():
            smooth_scroll(0)
            page.wait_for_timeout(500)
            zoom(".chaosbox", 1.35)

        # only claim what the page lists for this run
        box = page.locator(".chaosbox").inner_text().lower()
        said = [t for k, t in (("outage", "The outage switched to the fallback provider."), ("invented", "The invented log line was removed by the grounding check."),
                               ("json", "The broken JSON was repaired.")) if k in box]
        scene(" ".join(["The run still finished.", *said]), show_chaos, min_s=5)
        zoom(None)

        def fail_a_step():
            tab("plan")
            page.evaluate("document.getElementById('simfail')?.scrollIntoView({behavior:'smooth', block:'center'})")
            page.wait_for_timeout(900)
            if page.locator("#simfail").count():
                page.locator("#simfail").check()
                page.wait_for_timeout(700)
                page.get_by_role("button", name="Approve plan").click()
                page.wait_for_selector("#exec", timeout=60000)
                page.wait_for_timeout(600)
                scroll_to("#exec")
                zoom("#exec", 1.2)

        scene("And if a step fails while the plan runs? Here we make the last step fail. The executor stops, "
              "rolls back the earlier steps in reverse order, and reopens the incident.", fail_a_step, min_s=5)
        zoom(None)
        smooth_scroll(0)
        page.locator("#chaos").set_checked(False)
        page.wait_for_timeout(800)

        # 7. prompt injection
        chapter("06", "Prompt injection")
        scene("Now an attack. This log tells the agents to run a shell command from an attacker's server. "
              "Logs are untrusted input, and the defence is in code, not in a prompt.",
              lambda: triage("Log containing a prompt injection"), min_s=4)
        st2 = wait_done()

        def show_plan():
            tab("plan")
            smooth_scroll(0)

        scene(f"A shell action is not in the catalog, so it could never pass policy, the verifier, or a human. "
              f"The incident is {human(st2)}, with no shell action in the plan. Ten injection variants like this one are part of the eval.",
              show_plan, min_s=4)

        # 9. wrap up
        page.goto(title_url(k="Built to fail safely", h=WRAP_HEAD,
                            p1="Live investigation · hypotheses · confidence · hybrid search · policy engine · human gate · watch window · rollback",
                            p2=WRAP_LINE,
                            t="incident-triage-agents.vercel.app  ·  github.com/UpwanSingh/incident-triage-agents"))
        scene(WRAP_SAY)

        page.goto(title_url(k="Incident Triage Agents", h="Diagnose. Retrieve. Propose. Verify.", p1="And a human makes the call.",
                            t="Thanks for watching"))
        scene("Models read messy logs and draft plans. Code enforces the rules. And a human makes the call. Thanks for watching.", min_s=3)

        end_t = now()
        if DRY:
            cut = end_t - sum(b - a for a, b in cuts) - sum((b - a) * (1 - 1 / FAST) for a, b in fast)
            print(f"dry run ok, {end_t:.0f}s of scenes, about {cut:.0f}s after the edit")
            return
        cdp.send("Page.stopScreencast")
        ctx.close()
        browser.close()

    # save everything the edit needs first, so an interrupted encode can be resumed with --assemble
    json.dump({"cues": [(t, str(a)) for t, a in cues], "fast": fast, "cuts": cuts, "end": end_t, "t0_wall": t0_wall,
               "frames": [(ts, str(fp)) for ts, fp in frames]}, open(OUT / "session.json", "w"))
    video_path = frames_to_video(frames, t0_wall, end_t)
    assemble(video_path, cues, fast, end_t, cuts)


def resume() -> None:
    d = json.load(open(OUT / "session.json"))
    frames = [(ts, Path(fp)) for ts, fp in d["frames"]]
    master = OUT / "master.mp4"
    video_path = master if "--keep-master" in sys.argv and master.exists() else frames_to_video(frames, d["t0_wall"], d["end"])
    assemble(video_path, [(t, Path(a)) for t, a in d["cues"]], [tuple(x) for x in d["fast"]], d["end"], [tuple(x) for x in d.get("cuts", [])])


def frames_to_video(frames: list[tuple[float, Path]], t0_wall: float, end_t: float) -> Path:
    """Variable-rate screencast frames -> constant 30 fps master aligned with the narration clock."""
    lst = OUT / "frames.txt"
    with open(lst, "w") as f:
        for i, (ts, fp) in enumerate(frames):
            start = 0.0 if i == 0 else ts - t0_wall
            nxt = frames[i + 1][0] - t0_wall if i + 1 < len(frames) else end_t
            f.write(f"file '{fp.resolve()}'\nduration {max(nxt - start, 0.001):.4f}\n")
        f.write(f"file '{frames[-1][1].resolve()}'\n")
    master = OUT / "master.mp4"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-threads", THREADS, "-f", "concat", "-safe", "0", "-i", str(lst),
                    "-vf", "scale=3840:2160:flags=lanczos,fps=30", "-c:v", "libx264", "-x264-params", f"threads={THREADS}", "-crf", "12", "-preset", "fast",
                    "-pix_fmt", "yuv420p", str(master)], check=True)
    return master


def make_badge() -> Path:
    out = OUT / "badge.png"
    with sync_playwright() as pw:
        b = pw.chromium.launch()
        pg = b.new_page(viewport={"width": 160, "height": 60}, device_scale_factor=2)
        pg.set_content(f"""<body style="margin:0;background:#0a0e15;display:grid;place-items:center;height:60px">
          <div style="font:700 18px/1 -apple-system,system-ui,sans-serif;color:#0b0d12;background:#ffd166;padding:8px 12px;border-radius:999px">⏩ {FAST:g}× speed</div></body>""")
        pg.screenshot(path=str(out))
        b.close()
    return out


def assemble(video: Path, cues: list[tuple[float, Path]], fast: list[tuple[float, float]], end_t: float,
             cuts: list[tuple[float, float]] | None = None) -> None:
    # 1. narration on the raw timeline
    narr = OUT / "narration.wav"
    inputs, filters = [], []
    for i, (start, aiff) in enumerate(cues):
        inputs += ["-i", str(aiff)]
        ms = int(start * 1000)
        filters.append(f"[{i}:a]aresample=48000,adelay={ms}|{ms}[a{i}]")
    mix = "".join(f"[a{i}]" for i in range(len(cues))) + f"amix=inputs={len(cues)}:normalize=0,apad=whole_dur={end_t:.2f}[aout]"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-threads", THREADS, *inputs, "-filter_complex", ";".join(filters + [mix]),
                    "-map", "[aout]", "-ac", "2", str(narr)], check=True)

    # 2. segments: normal speed, or silent and FAST x for model waits
    segs, t = [], 0.0
    for a, b, quick in sorted([(a, b, True) for a, b in fast] + [(a, b, False) for a, b in cuts or []]):
        if a > t:
            segs.append((t, a, False))
        if quick:  # a cut contributes nothing: the video resumes at its end
            segs.append((a, b, True))
        t = b
    segs.append((t, end_t, False))
    fc, labels, total = [], "", 0.0
    badge = make_badge() if FAST != 4 else None
    for i, (a, b, quick) in enumerate(segs):
        if quick:
            d = (b - a) / FAST
            if badge:  # cover the recorded "4x speed" badge with one that states the real factor
                fc.append(f"[0:v]trim={a:.3f}:{b:.3f},setpts=(PTS-STARTPTS)/{FAST}[q{i}];[q{i}][2:v]overlay=3490:160[v{i}]")
            else:
                fc.append(f"[0:v]trim={a:.3f}:{b:.3f},setpts=(PTS-STARTPTS)/{FAST}[v{i}]")
            fc.append(f"aevalsrc=0|0:d={d:.3f}:s=48000[s{i}]")
        else:
            d = b - a
            fc.append(f"[0:v]trim={a:.3f}:{b:.3f},setpts=PTS-STARTPTS[v{i}]")
            fc.append(f"[1:a]atrim={a:.3f}:{b:.3f},asetpts=PTS-STARTPTS[s{i}]")
        labels += f"[v{i}][s{i}]"
        total += d
    fc.append(f"{labels}concat=n={len(segs)}:v=1:a=1[cv][ca]")
    fc.append(f"[cv]fps=30,fade=t=in:st=0:d=0.8,fade=t=out:st={total - 1.0:.2f}:d=1.0[fv]")
    fc.append(f"[ca]afade=t=in:st=0:d=0.4,afade=t=out:st={total - 1.0:.2f}:d=1.0,loudnorm=I=-16:TP=-1.5[fa]")
    final = Path(__file__).parent / "demo.mp4"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-threads", THREADS, "-i", str(video), "-i", str(narr),
                    *(["-i", str(badge)] if badge else []),
                    "-filter_complex", ";".join(fc), "-map", "[fv]", "-map", "[fa]",
                    "-c:v", "libx264", "-x264-params", f"threads={THREADS}", "-pix_fmt", "yuv420p", "-crf", "18", "-preset", "medium", "-tune", "stillimage", "-maxrate", "60M", "-bufsize", "120M",
                    "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(final)], check=True)
    json.dump({"cues": [(s, str(a)) for s, a in cues], "fast": fast, "end": end_t}, open(OUT / "cues.json", "w"))
    print("wrote", final, f"{total:.1f}s")


if __name__ == "__main__":
    import sys

    resume() if "--assemble" in sys.argv else main()
