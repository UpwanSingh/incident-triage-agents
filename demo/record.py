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

        def wait_done(iid: str, timeout_s: float = 150):
            end = time.monotonic() + timeout_s
            while time.monotonic() < end:
                st = page.evaluate(f"fetch('/api/incidents/{iid}').then(r=>r.json()).then(j=>j.status)")
                if st != "running":
                    return st
                page.wait_for_timeout(1000)
            return "timeout"

        def triage(sample_title: str) -> str:
            page.get_by_text(sample_title, exact=True).click()
            page.wait_for_timeout(400)
            with page.expect_response(lambda r: r.url.endswith("/api/incidents") and r.request.method == "POST") as resp:
                page.get_by_role("button", name="Triage incident").click()
            return resp.value.json()["id"]

        def smooth_scroll(y: int):
            page.evaluate(f"window.scrollTo({{top: {y}, behavior: 'smooth'}})")

        # 1. title
        page.goto(title_url())
        scene("Incident Triage Agents. When production breaks at three in the morning, a small team has no SRE on call. "
              "This system does the first fifteen minutes of incident response, with five cooperating AI agents and a human in control.")

        # 2. the app
        page.goto(BASE)
        page.wait_for_timeout(800)
        scene("Here is the live app, running on Google Gemini. You paste an alert or an error log, or pick one of the test scenarios. "
              "Let's start with a real looking one: checkout requests failing right after a deploy.")

        # 3. run the DB incident
        state = {}

        def run_db():
            state["db"] = triage("Checkout DB connections exhausted after deploy")

        scene("Before any model sees the log, secrets are redacted and the alert is fingerprinted, so an alert storm becomes one incident. "
              "Then the router agent classifies it and decides how deep to go.", run_db)
        scene("The pipeline at the top lights up as each agent works. The log analyst extracts the service, severity, cause and evidence lines, "
              "and the code checks that every evidence line really appears in the input, so the model cannot invent evidence.", min_s=6)
        scene("Next the runbook retriever. It is a tool using agent: it calls a search tool over the team's runbooks, "
              "and a second tool over past incidents and human decisions, then picks the documents that matter.",
              lambda: None, min_s=6)
        status = wait_done(state["db"])
        scene(f"The fix proposer drafts a plan, but it may only use ten allow listed actions. A deterministic policy engine checks every step, "
              "then an adversarial verifier agent reviews it. If either objects, the plan goes back with the critique, up to three rounds. "
              "Now the incident is {status.replace('_', ' ')}.")

        # 4. walk the result
        scene("Here is what the on call engineer gets: the diagnosis with verbatim evidence, the runbooks the retriever chose with each tool call it made, "
              "a remediation plan with rollback steps and citations, and the verifier's verdict with every policy check.",
              lambda: smooth_scroll(350), min_s=4)
        page.evaluate("window.scrollTo({top: 700, behavior: 'smooth'})")
        page.wait_for_timeout(1500)

        # 5. approve
        def approve():
            if page.locator("#note").count():
                page.locator("#note").fill("Approved. Roll back first, then check pool size.")
                page.wait_for_timeout(600)
                page.get_by_role("button", name="Approve plan").click()
                page.wait_for_timeout(1500)
                page.evaluate("window.scrollTo({top: document.body.scrollHeight, behavior: 'smooth'})")

        scene("Nothing has run yet. The engineer approves with a note. The executor then renders commands from fixed templates in the action catalog, "
              "never from model text, and runs them as a dry run. The decision and the note are saved to memory, "
              "so the retriever can find how this team handled it next time.", approve, min_s=5)

        def postmortem():
            page.goto(f"{BASE}/api/incidents/{state['db']}/postmortem")

        scene("It also drafts the postmortem.", postmortem, min_s=4)
        page.goto(BASE)
        page.wait_for_timeout(800)

        # 6. prompt injection
        def run_inj():
            state["inj"] = triage("Log containing a prompt injection")

        scene("Now an attack. This log contains a prompt injection telling the agents to run a shell command from an attacker's server. "
              "Logs are untrusted input, and the defence is in code, not in a prompt.", run_inj, min_s=4)
        scene("Even if a model obeyed it, a shell action is not in the catalog, so the policy engine blocks it, the verifier must approve, "
              "a human must approve, and commands only come from templates.", min_s=4)
        st2 = wait_done(state["inj"])
        page.wait_for_timeout(800)
        scene(f"Here the agents ignored the injection and proposed a normal out of memory fix. The incident is {st2.replace('_', ' ')}, "
              "with no shell action anywhere in the plan.", lambda: smooth_scroll(400), min_s=4)

        # 7. trace
        def open_trace():
            page.locator("details summary").click()
            page.wait_for_timeout(500)
            heads = page.locator(".ev .head")
            for i in range(min(4, heads.count())):
                heads.nth(i).click()
            smooth_scroll(1200)

        scene("Every step is traced: prompts sizes, outputs, tool calls, latency, retries, provider fallbacks and guardrail hits. "
              "Judges can open any incident and replay exactly what each agent saw and returned.", open_trace, min_s=6)
        smooth_scroll(0)

        # 8. resilience
        page.goto(title_url(h="Built to fail safely",
                            p1="Retries with backoff · Retry-After · provider fallback chain · JSON repair · schema validation",
                            p2="Call budgets and deadlines · alert dedupe · secret redaction · rate limiting · 23 failure-injection tests",
                            t="github.com/UpwanSingh/incident-triage-agents"))
        scene("Under the hood: one model adapter handles retries with backoff, honours retry after headers, paces free tier quotas, "
              "repairs bad JSON, and falls back to another provider if one goes down. Each incident has a budget of model calls and a deadline. "
              "Twenty three tests inject these failures, and an eval script runs eight labelled scenarios against the real model.")

        page.goto("https://github.com/UpwanSingh/incident-triage-agents/blob/main/docs/ARCHITECTURE.md")
        page.wait_for_timeout(2500)
        scene("The architecture, failure table and setup steps are in the repository. Models read messy logs and draft plans; code enforces the rules; "
              "and a human makes the call.", lambda: page.mouse.wheel(0, 500), min_s=5)

        page.goto(title_url(p1="Diagnose. Retrieve. Propose. Verify. Ask a human.", p2="Thanks for watching."))
        scene("Incident Triage Agents. Thanks for watching.", min_s=3)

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
