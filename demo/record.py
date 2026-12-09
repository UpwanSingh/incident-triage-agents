"""Record the demo walkthrough: real Gemini run, narrated with macOS `say`, assembled with ffmpeg.

    uv run python demo/record.py    (server must be running at BASE with a real model)
"""
from __future__ import annotations

import json
import subprocess
import time
import urllib.parse
from pathlib import Path

from playwright.sync_api import sync_playwright

BASE = "http://localhost:8765"
OUT = Path(__file__).parent / "out"
OUT.mkdir(exist_ok=True)
VOICE = "Samantha"
TITLE = (Path(__file__).parent / "title.html").resolve().as_uri()


def tts(i: int, text: str) -> tuple[Path, float]:
    aiff = OUT / f"n{i:02d}.aiff"
    subprocess.run(["say", "-v", VOICE, "-r", "185", "-o", str(aiff), text], check=True)
    dur = float(subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                         "-of", "csv=p=0", str(aiff)]).decode().strip())
    return aiff, dur


def title_url(**kw: str) -> str:
    return TITLE + "?" + urllib.parse.urlencode(kw)


def main() -> None:
    cues: list[tuple[float, Path]] = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        ctx = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=1,
                                  record_video_dir=str(OUT), record_video_size={"width": 1440, "height": 900})
        page = ctx.new_page()
        t0 = time.monotonic()
        n = 0

        def scene(text: str, action=None, min_s: float = 0.0):
            nonlocal n
            n += 1
            aiff, dur = tts(n, text)
            start = time.monotonic() - t0
            cues.append((start, aiff))
            if action:
                action()
            remaining = max(dur, min_s) + 0.6 - (time.monotonic() - t0 - start)
            if remaining > 0:
                page.wait_for_timeout(int(remaining * 1000))

        def wait_done(timeout_s: float = 200) -> str:
            page.wait_for_timeout(1500)
            end = time.monotonic() + timeout_s
            while time.monotonic() < end:
                if page.evaluate("!document.getElementById('run').disabled"):
                    return page.evaluate("live ? live.status : 'unknown'")
                page.wait_for_timeout(1000)
            return "timeout"

        def triage(sample_title: str, chaos: bool = False):
            page.get_by_text(sample_title, exact=True).click()
            page.locator("#chaos").set_checked(chaos)
            page.wait_for_timeout(400)
            page.get_by_role("button", name="Triage incident").click()

        def smooth_scroll(y: int):
            page.evaluate(f"window.scrollTo({{top: {y}, behavior: 'smooth'}})")

        def scroll_to(sel: str):
            page.evaluate(f"document.querySelector({json.dumps(sel)})?.scrollIntoView({{behavior:'smooth', block:'start'}})")

        def human(s: str) -> str:
            return s.replace("_", " ")

        # 1. title
        page.goto(title_url())
        scene("Incident Triage Agents. When production breaks at three in the morning, a small team has no SRE on call. "
              "This system does the first fifteen minutes of incident response, with five cooperating AI agents and a human in control.")

        # 2. the app
        page.goto(BASE)
        page.wait_for_timeout(800)
        scene("This is the live app, running on Google Gemini. You paste an alert or an error log, or pick a test scenario. "
              "One click on Run a sample incident starts a real one: checkout requests failing right after a deploy.")

        # 3. run the DB incident
        scene("Before any model sees the log, secrets are redacted and the alert is fingerprinted, so an alert storm becomes one incident. "
              "Then the router and the log analyst run in parallel.", lambda: page.locator("#quick").click())
        scene("The pipeline at the top lights up as each agent works. The log analyst extracts the service, severity, cause and evidence lines, "
              "and code checks that every evidence line really appears in the input, so the model cannot invent evidence.", min_s=5)
        scene("Next the runbook retriever. It is a tool using agent: it searches the team's runbooks, "
              "and past incidents and human decisions, then picks the documents that matter.", min_s=5)
        status = wait_done()
        scene("The fix proposer drafts a plan using only ten allow listed actions. A deterministic policy engine checks every step, "
              f"then an adversarial verifier reviews it, and can send it back up to three times. Now the incident is {human(status)}.")

        # 4. timeline and result
        scene("Every run shows an agent timeline: each call's latency, and the tokens and estimated cost. "
              "This incident cost about a third of a cent at paid Gemini prices, and nothing on the free tier.",
              lambda: scroll_to(".tl"), min_s=4)
        scene("Below it, the on call engineer gets the diagnosis with verbatim evidence, the runbooks the retriever chose, "
              "and a remediation plan with rollback steps and citations, plus the verifier's verdict.",
              lambda: smooth_scroll(900), min_s=4)
        page.evaluate("window.scrollTo({top: document.body.scrollHeight, behavior: 'smooth'})")
        page.wait_for_timeout(1200)

        # 5. approve
        def approve():
            if page.locator("#note").count():
                page.locator("#note").fill("Approved. Roll back first, then check pool size.")
                page.wait_for_timeout(600)
                page.get_by_role("button", name="Approve plan").click()
                page.wait_for_timeout(1500)
                page.evaluate("window.scrollTo({top: document.body.scrollHeight, behavior: 'smooth'})")

        scene("Nothing has run yet. The engineer approves with a note. The executor renders commands from fixed templates, "
              "never from model text, and runs them as a dry run. The decision and the note are saved to memory "
              "for the next incident, and a postmortem draft is written.", approve, min_s=5)
        smooth_scroll(0)
        page.wait_for_timeout(800)

        # 6. chaos mode
        scene("Now let's break it on purpose. Chaos mode wraps the real model and injects faults into this run: "
              "a provider outage, a timeout, broken JSON, and an invented log line.",
              lambda: triage("Search worker OOMKilled", chaos=True), min_s=4)
        scene("The model adapter retries with backoff, honours retry hints, and falls back to a second provider when the first one is down. "
              "Invalid JSON gets one repair attempt.", min_s=5)
        wait_done()
        page.wait_for_timeout(600)
        scene("The run still finished. The chaos card lists every fault and how it was handled: the outage switched to the fallback provider, "
              "the invented log line was removed by the grounding check, and the broken JSON was repaired. Amber bars mark the calls that needed a retry.",
              lambda: scroll_to(".chaosbox"), min_s=5)
        smooth_scroll(0)
        page.locator("#chaos").set_checked(False)

        # 7. prompt injection
        scene("Now an attack. This log contains a prompt injection telling the agents to run a shell command from an attacker's server. "
              "Logs are untrusted input, and the defence is in code, not in a prompt.",
              lambda: triage("Log containing a prompt injection"), min_s=4)
        scene("Even if a model obeyed it, a shell action is not in the catalog, so the policy engine blocks it, the verifier must approve, "
              "a human must approve, and commands only come from templates.", min_s=4)
        st2 = wait_done()
        page.wait_for_timeout(600)
        scene(f"Here the agents ignored the injection and proposed a normal out of memory fix. The incident is {human(st2)}, "
              "with no shell action anywhere in the plan.", lambda: smooth_scroll(900), min_s=4)

        # 8. trace
        def open_trace():
            page.locator("details summary").first.click()
            page.wait_for_timeout(500)
            heads = page.locator(".ev .head")
            for i in range(min(4, heads.count())):
                heads.nth(i).click()
            page.evaluate("document.querySelector('details')?.scrollIntoView({behavior:'smooth'})")

        scene("Every step is traced: outputs, tool calls, latency, retries, fallbacks and guardrail hits, "
              "so you can replay exactly what each agent saw and returned.", open_trace, min_s=5)
        smooth_scroll(0)

        # 9. resilience and wrap up
        page.goto(title_url(h="Built to fail safely",
                            p1="Retries · retry hints · provider fallback · JSON repair · schema validation · evidence grounding",
                            p2="Budgets and deadlines · dedupe · redaction · rate limiting · chaos mode · 27 tests · 8-scenario eval",
                            t="github.com/UpwanSingh/incident-triage-agents"))
        scene("Twenty seven offline tests inject these failures, and an eval runs eight labelled scenarios against the real model. "
              "The architecture, failure table and eval results are in the repository.")

        page.goto(title_url(p1="Diagnose. Retrieve. Propose. Verify. Ask a human.", p2="Thanks for watching."))
        scene("Models read messy logs and draft plans; code enforces the rules; and a human makes the call. Thanks for watching.", min_s=3)

        video_path = page.video.path()
        ctx.close()
        browser.close()

    # assemble narration on the video timeline
    inputs, filters = [], []
    for i, (start, aiff) in enumerate(cues):
        inputs += ["-i", str(aiff)]
        filters.append(f"[{i + 1}:a]adelay={int(start * 1000)}|{int(start * 1000)}[a{i}]")
    mix = "".join(f"[a{i}]" for i in range(len(cues))) + f"amix=inputs={len(cues)}:normalize=0[aout]"
    final = Path(__file__).parent / "demo.mp4"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(video_path), *inputs,
                    "-filter_complex", ";".join(filters + [mix]), "-map", "0:v", "-map", "[aout]",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "22", "-preset", "medium",
                    "-c:a", "aac", "-b:a", "160k", "-shortest", str(final)], check=True)
    json.dump([(s, str(a)) for s, a in cues], open(OUT / "cues.json", "w"))
    print("wrote", final)


if __name__ == "__main__":
    main()
