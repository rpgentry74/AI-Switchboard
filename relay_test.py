#!/usr/bin/env python3
"""Relay engine: pass messages between AI conversations, one turn at a time.

Every run lives in its own folder:

    runs/<timestamp>_<name>/
        settings.json      what was chosen (the only input the relay reads)
        events.jsonl       one JSON line per event (the record of truth)
        transcript.md      readable version, written as the run goes
        status.json        current state, read by the page
        log.txt            everything printed (written by the server)
        code/              code blocks pulled out of replies
        inputs/            files included in the opening prompt (from the page)

Control files (created by the page or by hand):
        pause              pause at the next handoff
        stop               end cleanly at the next handoff
        control.json       a command while paused / after a failure

Rounds: a round = every position speaks once (like everyone at the table
getting a turn). Rounds are numbered from 1.
    round 1      First gets the opening prompt, Second gets First's reply
    round 2..N   First gets Second's reply, Second gets First's reply
Older settings stored "rounds" as EXTRA rounds after a round 0; they are
converted automatically (old 3 extra = 4 rounds).

Browser options: every new browser behavior is an option whose default is
the proven behavior. New behavior lives in browser_options.py. If a new
piece fails mid-run, the relay falls back to the proven way for that step
and records it. Sending is never retried automatically.

Terminal use:
    python3 relay_test.py --run runs/<folder>          # run a prepared folder
    python3 relay_test.py -r 2 "prompt"                # quick run: 2 rounds, default links
    python3 relay_test.py -r 1 -f prompt.txt --first URL --second URL
    python3 relay_test.py --test -r 1 "hello"          # fake AIs, nothing sent
    python3 relay_test.py --capture inpage --no-front --wait chunked "prompt"
"""

import argparse
import io
import json
import os
import re
import signal
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse


BASE_DIR = Path(__file__).resolve().parent
RUNS_DIR = BASE_DIR / "runs"

POSITION_NAMES = ["First", "Second", "Third", "Fourth"]

BROWSER_DEFAULTS = {            # proven behavior
    "browser": "launch",        # "launch" | "connect" (port 9222, else launch)
    "front": True,              # bring the tab to the front before working in it
    "capture": "clipboard",     # "clipboard" | "inpage"
    "entry": "fill",            # "fill" | "insert" | "type"
    "wait": "single",           # "single" | "chunked" (Show tab, activity, reloads)
    "inactivity": 0,            # seconds without change before asking (chunked only)
    "confirm_send": False,      # look for your message to appear after sending
    "readiness": False,         # check each conversation before the first send
    "virtual_display": False,   # run Launch Chrome on an isolated Xvfb/xpra display
}
BROWSER_CHOICES = {
    "browser": {"launch", "connect"},
    "capture": {"clipboard", "inpage"},
    "entry": {"fill", "insert", "type"},
    "wait": {"single", "chunked"},
}

STOP_MODES = {"off", "first", "any"}
DEFAULT_STOP_PHRASE = "[[RELAY_DONE]]"
DEFAULT_FINAL_HANDOFF_NOTE = (
    "[FINAL TURN — max rounds reached. No further messages will be relayed. "
    "Acknowledge or summarize only; do not assign new work.]"
)

DEFAULTS = {
    "name": "",
    "positions": [],            # [{"link", "setup", "note", "timeout"}, ...]
    "note_placement": "before", # "before" | "after" the passed-on reply
    "rounds_total": 1,          # a round = every position speaks once
    "prompt": "",
    "include_files": [],        # paths, relative to the run folder or PG folder
    "timeout": 600,             # used only by settings from older versions
    "stop_mode": "off",         # "off" | "first" | "any"
    "stop_phrase": "",          # empty => DEFAULT_STOP_PHRASE when stop_mode != "off"
    "stop_action": "pause",     # "pause" | "end"
    "stop_inject": True,        # auto-inject stop instruction into allowed position(s)
    "stop_line_only": True,     # match stop phrase only when alone on its own line
    "final_handoff": False,     # send final reply back to First when max rounds reached
    "final_handoff_note": "",   # empty => DEFAULT_FINAL_HANDOFF_NOTE
    "pause_every_turn": False,
    "save_code_blocks": True,
    "size_warning": 20000,      # characters
    "test_mode": False,
    "browser": {},
}

FILL_INS = {
    "{round}": "current round number (starts at 1)",
    "{rounds_total}": "total number of rounds",
    "{rounds_left}": "rounds remaining after this one (0 on the last round)",
    "{from}": "who wrote the reply, e.g. First (Grok)",
    "{to}": "who receives it, e.g. Second (ChatGPT)",
}

# Starting suggestions for how long to wait for a reply (seconds).
from sites import (
    FIXED_TIMEOUTS,
    SITE_LABELS,
    load_sites as _load_sites,
    site_for,
    supported_examples,
)


# ===================================================================
# Sites
# ===================================================================

def load_sites(test_mode):
    """Import site modules only when needed (test mode needs no browser)."""
    return _load_sites(test_mode, FakeSite)


# ----- Test mode: fake AI, nothing leaves the computer --------------

class FakePage:

    def __init__(self, link=""):
        self.link = link
        self.replies = 0
        self.turns = 0
        self.last_message = ""
        self.sent_at = None
        self.marker = None
        self.once = set()

    def bring_to_front(self):
        pass

    def close(self):
        pass

    def trigger(self, tag):
        """True the first time a [[tag]] marker is seen on this page."""
        if f"[[{tag}]]" in self.last_message and tag not in self.once:
            self.once.add(tag)
            return True
        return False


class FakeContext:

    def new_page(self):
        return FakePage()


@contextmanager
def fake_browser(link):
    print(f"[test] Opening: {link}", flush=True)
    yield FakeContext(), FakePage(link)
    print("[test] Browser closed.", flush=True)


class FakeSite:
    """Echoes what it receives. Markers in a message simulate problems once:
    [[fail-send]] [[fail-read]] [[fail-inpage]] [[fail-entry]] [[reload]]
    [[quiet]] (stops changing) [[slow]] (8 s reply) [[no-confirm]].
    A link containing 'not-ready' fails the readiness check once."""

    def use(self, link):
        pass

    def open(self, page, link, front=True):
        page.link = link
        print(f"[test] Opened: {link}", flush=True)

    def _delay(self, page):
        return 8.0 if "[[slow]]" in page.last_message else 1.5

    def _ready(self, page):
        return page.sent_at is not None and time.monotonic() - page.sent_at >= self._delay(page)

    def _reply_text(self, page):
        preview = re.sub(r"\[\[[\w-]+\]\]", "", page.last_message)
        preview = preview[:120].replace("\n", " ")
        return (
            f"Test reply #{page.replies}. I received {len(page.last_message)} "
            f"characters starting with: \"{preview}\"\n\n"
            "```python\nprint('example code block')\n```\n"
        )

    def _finish(self, page):
        page.replies += 1
        page.turns += 1
        page.sent_at = None

    # ----- proven -----
    def latest(self, page):
        return page.replies

    def send_message(self, page, message):
        page.last_message = message
        if page.trigger("fail-send"):
            raise RuntimeError("Simulated send failure.")
        page.sent_at = time.monotonic()
        if not page.trigger("no-confirm"):
            page.turns += 1
        print("[test] Message sent.", flush=True)

    def read_new(self, context, page, previous, timeout):
        deadline = time.monotonic() + timeout
        while not self._ready(page):
            if time.monotonic() > deadline:
                raise TimeoutError("Simulated timeout.")
            time.sleep(0.2)
        if page.trigger("fail-read"):
            raise TimeoutError("Simulated read failure.")
        self._finish(page)
        return self._reply_text(page)

    def capture_clipboard(self, context, page, button):
        return self._reply_text(page)

    # ----- relay wait loop -----
    def poll(self, page):
        time.sleep(0.3)
        if self._ready(page):
            if page.trigger("fail-read"):
                return None
            self._finish(page)
            return page.replies, "fake-button"
        return None

    def verify(self, page, key):
        if page.replies != key:
            raise RuntimeError("Latest turn changed while copying.")

    # ----- optional -----
    def enter_alt(self, page, message, method):
        from browser_options import EntryError
        page.last_message = message
        if page.trigger("fail-entry"):
            raise EntryError("Simulated entry failure.", enter_pressed=False)
        page.sent_at = time.monotonic()
        page.turns += 1
        print(f"[test] Message entered with {method} and sent.", flush=True)

    def capture_inpage(self, context, page, button):
        if page.trigger("fail-inpage"):
            raise RuntimeError("Simulated in-page capture failure.")
        return self._reply_text(page)

    def count(self, page):
        return page.turns

    def activity(self, page):
        if page.sent_at is None or "[[quiet]]" in page.last_message:
            return 0
        return int((time.monotonic() - page.sent_at) * 10)

    def set_marker(self, page, marker):
        page.marker = marker

    def check_marker(self, page, marker):
        if "[[reload]]" in page.last_message and "reload" not in page.once \
                and page.sent_at and time.monotonic() - page.sent_at > 0.5:
            page.once.add("reload")
            page.marker = None
        return page.marker == marker

    def readiness(self, page):
        if "not-ready" in page.link and "not-ready" not in page.once:
            page.once.add("not-ready")
            return "sign_in", "Simulated: page shows 'Sign in'."
        return "ready", "Message box ready."

    def reload_spec(self):
        return False

    def read_now(self, context, page, previous, timeout=8.0):
        return self.read_new(context, page, previous, timeout=min(timeout, 3.0))


# ===================================================================
# Settings, validation, message building (also used by the server)
# ===================================================================

def normalize(settings):
    settings = dict(settings or {})
    if "rounds_total" not in settings and "rounds" in settings:
        # Older settings: "rounds" meant extra rounds after round 0.
        settings["rounds_total"] = int(settings["rounds"] or 0) + 1
    settings.pop("rounds", None)
    had_stop_mode = "stop_mode" in settings
    s = dict(DEFAULTS)
    s.update(settings)
    s["positions"] = [
        {"link": p.get("link", "").strip(),
         "setup": p.get("setup", ""),
         "note": p.get("note", ""),
         "timeout": int(p["timeout"]) if p.get("timeout") else None}
        for p in s["positions"]
    ]
    s["rounds_total"] = int(s["rounds_total"])
    s["timeout"] = int(s["timeout"])
    s["stop_phrase"] = str(s.get("stop_phrase") or "")
    s["final_handoff_note"] = str(s.get("final_handoff_note") or "")
    if not had_stop_mode and s["stop_phrase"].strip():
        s["stop_mode"] = "any"
        if "stop_inject" not in settings:
            s["stop_inject"] = False
        if "stop_line_only" not in settings:
            s["stop_line_only"] = False
    s["stop_inject"] = bool(s["stop_inject"])
    s["stop_line_only"] = bool(s["stop_line_only"])
    s["final_handoff"] = bool(s["final_handoff"])
    b = dict(BROWSER_DEFAULTS)
    b.update(s.get("browser") or {})
    b["front"] = bool(b["front"])
    b["confirm_send"] = bool(b["confirm_send"])
    b["readiness"] = bool(b["readiness"])
    b["virtual_display"] = bool(b.get("virtual_display", False))
    b["inactivity"] = int(b["inactivity"] or 0)
    s["browser"] = b
    return s


def validate(settings):
    """Return a list of problems; empty means OK to start."""
    s = normalize(settings)
    problems = []

    if len(s["positions"]) < 2:
        problems.append("Need two positions (First and Second).")

    for i, p in enumerate(s["positions"]):
        name = POSITION_NAMES[i]
        if not s["test_mode"] and not site_for(p["link"]):
            problems.append(
                f"{name}: link must be an existing conversation "
                f"({supported_examples()})."
            )
        if p["timeout"] is not None and p["timeout"] < 30:
            problems.append(f"{name}: reply timeout must be at least 30 seconds.")

    if s["rounds_total"] < 1:
        problems.append("Rounds must be at least 1 (every position speaks once).")
    if s["timeout"] < 30:
        problems.append("Timeout must be at least 30 seconds.")
    if not s["prompt"].strip() and not s["include_files"]:
        problems.append("Opening prompt is empty.")
    if s["note_placement"] not in {"before", "after"}:
        problems.append("Note placement must be before or after.")
    if s["stop_mode"] not in STOP_MODES:
        problems.append("Early finish mode must be off, first, or any.")
    if s["stop_action"] not in {"pause", "end"}:
        problems.append("Stop action must be pause or end.")
    for key, choices in BROWSER_CHOICES.items():
        if s["browser"][key] not in choices:
            problems.append(f"Browser option {key} must be one of {sorted(choices)}.")
    if s["browser"]["inactivity"] < 0:
        problems.append("No-activity limit can't be negative.")

    return problems


def warnings(settings):
    """Combinations that work but probably not the way you'd expect."""
    b = normalize(settings)["browser"]
    out = []
    if not b["front"] and b["capture"] == "clipboard":
        out.append("Bring tab to front is off, but Capture is Clipboard: the clipboard "
                   "needs focus, so the window will still come forward for each capture. "
                   "Use In-page capture to stop that.")
    if b["inactivity"] and b["wait"] != "chunked":
        out.append("The no-activity limit only works with Wait: Chunked. It's ignored now.")
    if b["entry"] == "type":
        out.append("Typing is slow for long messages (about 5 ms per character).")
    if b["virtual_display"] and b["browser"] == "connect":
        out.append("Virtual display only applies to Launch Chrome mode; Connect mode attaches to your already-open Chrome.")
    return out


def browser_summary(settings):
    b = normalize(settings)["browser"]
    changed = [f"{k}={b[k]}" for k in BROWSER_DEFAULTS if b[k] != BROWSER_DEFAULTS[k]]
    return "all proven" if not changed else ", ".join(changed)


def label(settings, index):
    s = settings
    site = site_for(s["positions"][index]["link"], s["test_mode"])
    return f"{POSITION_NAMES[index]} ({SITE_LABELS.get(site, '?')})"


def suggest_timeout(site, stats_summary=None):
    """(seconds, source): fixed at first, learned once there are 3+ past
    replies for the site (twice the longest, between 5 min and 2 h)."""
    fixed = FIXED_TIMEOUTS.get(site, 600)
    st = (stats_summary or {}).get(site)
    if st and st["count"] >= 3:
        learned = min(7200, max(300, int(-(-2 * st["max"] // 60)) * 60))
        return learned, f"learned from {st['count']} past replies (twice the longest)"
    return fixed, "starting value"


def timeout_for(settings, index):
    """This position's reply wait: its own setting, else the suggestion."""
    p = settings["positions"][index]
    if p.get("timeout"):
        return p["timeout"]
    return FIXED_TIMEOUTS.get(site_for(p["link"], settings["test_mode"]), settings["timeout"])


def resolve_file(path, run_dir):
    p = Path(path)
    if p.is_absolute():
        return p
    if run_dir and (run_dir / p).exists():
        return run_dir / p
    return BASE_DIR / p


def effective_stop_phrase(settings):
    """Stop phrase active for this run, or '' when early finish is off."""
    if settings.get("stop_mode", "off") == "off":
        return ""
    return settings.get("stop_phrase", "").strip() or DEFAULT_STOP_PHRASE


def effective_final_handoff_note(settings):
    """Closing note used when final_handoff runs after max rounds."""
    return settings.get("final_handoff_note", "").strip() or DEFAULT_FINAL_HANDOFF_NOTE


def position_can_claim(settings, index):
    """Whether position `index` is allowed to trigger early finish."""
    mode = settings.get("stop_mode", "off")
    if mode == "first":
        return index == 0
    if mode == "any":
        return True
    return False


def stop_instruction(settings, index):
    """One-line control instruction injected into allowed positions when enabled."""
    if not settings.get("stop_inject", True) or not position_can_claim(settings, index):
        return ""
    phrase = effective_stop_phrase(settings)
    if not phrase:
        return ""
    if settings.get("stop_line_only", True):
        return (
            f"[Relay control: When the task is complete and no more turns are needed, "
            f"put {phrase} alone on its own line at the end of your reply.]"
        )
    return (
        f"[Relay control: When the task is complete and no more turns are needed, "
        f"include {phrase} in your reply.]"
    )


def matches_stop_phrase(reply, phrase, line_only=True):
    """Check whether `reply` contains the stop signal according to `line_only`."""
    if not phrase or not reply:
        return False
    if not line_only:
        return phrase in reply
    wrappers = ("**", "__", "`", "*")
    for raw in reply.splitlines():
        line = raw.strip()
        while line:
            changed = False
            for w in wrappers:
                if len(line) >= 2 * len(w) and line.startswith(w) and line.endswith(w):
                    line = line[len(w):-len(w)].strip()
                    changed = True
            if not changed:
                break
        if line == phrase:
            return True
    return False


def opening_message(settings, run_dir=None):
    s = settings
    parts = [s["prompt"].rstrip()] if s["prompt"].strip() else []
    for path in s["include_files"]:
        f = resolve_file(path, run_dir)
        text = f.read_text(encoding="utf-8", errors="replace")
        parts.append(f"--- file: {f.name} ---\n{text.rstrip()}")
    ctrl = stop_instruction(s, 0)
    if ctrl:
        parts.append(ctrl)
    return "\n\n".join(parts)


def apply_fill_ins(note, values):
    for key, value in values.items():
        note = note.replace(key, str(value))
    return note


def handoff_message(settings, note, reply, rnd, src, dst):
    note = apply_fill_ins(note, {
        "{round}": rnd,
        "{rounds_total}": settings["rounds_total"],
        "{rounds_left}": max(0, settings["rounds_total"] - rnd),
        "{from}": label(settings, src),
        "{to}": label(settings, dst),
    }).strip()
    if not note:
        msg = reply
    elif settings["note_placement"] == "after":
        msg = f"{reply.rstrip()}\n\n{note}"
    else:
        msg = f"{note}\n\n{reply}"
    ctrl = stop_instruction(settings, dst)
    if ctrl:
        return f"{msg.rstrip()}\n\n{ctrl}"
    return msg


def final_handoff_message(settings, reply, rnd, src):
    """Wrap the last reply in the closing note for First's final review turn."""
    note = apply_fill_ins(effective_final_handoff_note(settings), {
        "{round}": rnd,
        "{rounds_total}": settings["rounds_total"],
        "{rounds_left}": 0,
        "{from}": label(settings, src),
        "{to}": label(settings, 0),
    }).strip()
    if not note:
        return reply
    return f"{note}\n\n{reply}"


def turn_plan(settings):
    """List of (round, receiver index, sender index or None)."""
    n = len(settings["positions"])
    plan = []
    prev = None
    for rnd in range(1, settings["rounds_total"] + 1):
        for i in range(n):
            plan.append((rnd, i, prev))
            prev = i
    return plan


def history_stats(runs_dir=None):
    """Reply times from past runs, per site: {site: [seconds, ...]}.
    Measured from each send to its reply, using the event timestamps."""
    runs_dir = Path(runs_dir or RUNS_DIR)
    stats = {}
    if not runs_dir.exists():
        return stats
    for d in runs_dir.iterdir():
        events = d / "events.jsonl"
        if not events.is_file():
            continue
        keys, sent = [], {}
        for line in events.read_text(encoding="utf-8").splitlines():
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue
            if e.get("type") == "run_start":
                st = normalize(e.get("settings", {}))
                keys = [site_for(p["link"], st["test_mode"]) for p in st["positions"]]
            elif e.get("type") == "sent":
                sent[e.get("position")] = e["t"]
            elif e.get("type") in ("reply", "setup_reply"):
                i = e.get("position")
                if i in sent and i is not None and i < len(keys) and keys[i]:
                    try:
                        secs = (datetime.fromisoformat(e["t"])
                                - datetime.fromisoformat(sent.pop(i))).total_seconds()
                    except ValueError:
                        continue
                    stats.setdefault(keys[i], []).append(max(0, secs))
    return stats


def summarize_stats(stats):
    out = {}
    for site, times in stats.items():
        times = sorted(times)
        out[site] = {
            "label": SITE_LABELS.get(site, site),
            "count": len(times),
            "median": times[len(times) // 2],
            "max": times[-1],
        }
    return out


def estimate(settings, stats):
    """Rough run length from typical (median) reply times per site."""
    s = normalize(settings)
    summary = summarize_stats(stats)
    total, missing = 0.0, set()
    turns = [i for i, p in enumerate(s["positions"]) if p["setup"].strip()]
    turns += [i for _, i, _ in turn_plan(s)]
    if s["final_handoff"] and s["positions"]:
        turns.append(0)
    for i in turns:
        site = site_for(s["positions"][i]["link"], s["test_mode"])
        if site in summary:
            total += summary[site]["median"]
        else:
            missing.add(SITE_LABELS.get(site, "?"))
    return {"seconds": total, "missing": sorted(missing), "sites": summary}


def preview(settings, run_dir=None, stats=None):
    """What each AI will receive, using a placeholder for replies."""
    s = normalize(settings)
    out = []
    for i, p in enumerate(s["positions"]):
        if p["setup"].strip():
            out.append({"to": label(s, i), "when": "Setup (once, before round 1)",
                        "text": p["setup"]})
    try:
        opening = opening_message(s, run_dir)
    except Exception as e:
        opening = f"[could not read included file: {e}]"
    out.append({"to": label(s, 0), "when": "Round 1 opening prompt",
                "text": opening})

    for rnd, i, src in turn_plan(s)[1:4]:
        sample = f"[{label(s, src)}'s reply goes here]"
        out.append({
            "to": label(s, i),
            "when": f"Round {rnd} handoff",
            "text": handoff_message(s, s["positions"][i]["note"], sample,
                                    rnd, src, i),
        })

    if s["final_handoff"] and s["positions"]:
        last_idx = len(s["positions"]) - 1
        sample = f"[{label(s, last_idx)}'s final reply goes here]"
        out.append({
            "to": label(s, 0),
            "when": f"Final wrap-up (after round {s['rounds_total']}, if not finished early)",
            "text": final_handoff_message(s, sample, s["rounds_total"] + 1, last_idx),
        })

    turns = len(turn_plan(s))
    setups = sum(1 for p in s["positions"] if p["setup"].strip())
    notes = [label(s, i) for i, p in enumerate(s["positions"]) if p["note"].strip()]

    parts = []
    if s["test_mode"]:
        parts.append("TEST MODE: nothing is sent.")
    files = len(s["include_files"])
    parts.append(
        f"Will send: opening prompt{f' + {files} file(s)' if files else ''} "
        f"to {label(s, 0)}."
    )
    if setups:
        parts.append(f"Setup to {setups} AI(s).")
    if notes:
        parts.append(f"Handoff note to {', '.join(notes)} on every turn.")
    else:
        parts.append("Replies passed on exactly as copied.")
    r_ = s["rounds_total"]
    if s["final_handoff"]:
        parts.append(
            f"{r_} round{'s' if r_ != 1 else ''} + 1 final wrap-up by {label(s, 0)} "
            f"({turns + 1} replies max)."
        )
    else:
        parts.append(
            f"{r_} round{'s' if r_ != 1 else ''}: each AI replies {r_} time{'s' if r_ != 1 else ''} "
            f"({turns} replies in total), ending with {label(s, turn_plan(s)[-1][1])}."
        )
    if s["stop_mode"] != "off":
        who_stop = f"{label(s, 0)} only" if s["stop_mode"] == "first" else "any position"
        parts.append(f"Early finish: {who_stop} via {effective_stop_phrase(s)} ({s['stop_action']}).")
    waits = ", ".join(f"{label(s, i)} {round(timeout_for(s, i) / 60)} min"
                      for i in range(len(s["positions"])))
    parts.append(f"Waits up to: {waits}.")

    if stats is not None:
        est = estimate(s, stats)
        if est["seconds"] and not est["missing"]:
            parts.append(f"Estimated time: about {max(1, round(est['seconds'] / 60))} min "
                         "(from typical reply times in past runs).")
        elif est["seconds"]:
            parts.append(f"Estimated time: at least {max(1, round(est['seconds'] / 60))} min "
                         f"(no past replies yet for {', '.join(est['missing'])}).")
        else:
            parts.append(f"No time estimate yet (no past replies for {', '.join(est['missing'])}).")
    parts.append(f"Browser options: {browser_summary(s)}.")
    summary = " ".join(parts)
    return {"messages": out, "summary": summary, "warnings": warnings(s)}


# ===================================================================
# Run folder records
# ===================================================================

def now():
    return datetime.now().isoformat(timespec="seconds")


def slug(text):
    text = re.sub(r"[^A-Za-z0-9]+", "-", text or "").strip("-").lower()
    return text[:40]


def new_run_dir(name=""):
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    folder = stamp + (f"_{slug(name)}" if slug(name) else "")
    path = RUNS_DIR / folder
    path.mkdir(parents=True, exist_ok=False)
    return path


TERMINAL = {"finished", "stopped", "failed"}

CODE_BLOCK = re.compile(r"```([\w+#.-]*)[^\n]*\n(.*?)```", re.S)
EXTENSIONS = {
    "python": "py", "py": "py", "javascript": "js", "js": "js",
    "typescript": "ts", "ts": "ts", "html": "html", "css": "css",
    "json": "json", "bash": "sh", "sh": "sh", "shell": "sh",
    "c": "c", "cpp": "cpp", "c++": "cpp", "csharp": "cs", "cs": "cs",
    "java": "java", "go": "go", "rust": "rs", "sql": "sql",
    "yaml": "yml", "yml": "yml", "markdown": "md", "md": "md",
    "gdscript": "gd", "lua": "lua",
}


class Run:

    def __init__(self, run_dir):
        self.dir = Path(run_dir)
        self.settings = normalize(
            json.loads((self.dir / "settings.json").read_text(encoding="utf-8"))
        )
        self.notes = [p["note"] for p in self.settings["positions"]]
        self.timeouts = [timeout_for(self.settings, i)
                         for i in range(len(self.settings["positions"]))]
        self.rounds_total = self.settings["rounds_total"]
        self.status = {"state": "starting", "pid": None}
        self.code_count = 0
        self.flag_reason = None
        self.restore_timeout = None   # (position, seconds) after a this-turn-only change
        self.browser_closed = False
        self._browser_alive_check = None
        self.virtual_display = None
        self.virtual_backend = None
        self.peek_updated = None

    # ----- records -----------------------------------------------

    def event(self, type_, **fields):
        record = {"t": now(), "type": type_, **fields}
        with (self.dir / "events.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")

    def transcript(self, heading, text):
        with (self.dir / "transcript.md").open("a", encoding="utf-8") as f:
            f.write(f"## {heading}\n\n{text.rstrip()}\n\n")

    def set_status(self, state, **fields):
        self.status = {
            "state": state, "pid": os.getpid(), "updated": now(),
            "notes": self.notes, "timeouts": self.timeouts,
            "rounds_total": self.rounds_total,
            "virtual_display": self.virtual_display,
            "virtual_backend": self.virtual_backend,
            "peek_updated": self.peek_updated,
            **fields,
        }
        tmp = self.dir / "status.json.tmp"
        tmp.write_text(json.dumps(self.status, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.dir / "status.json")

    def sync_rounds(self, rnd=None):
        """Read a live rounds_total update from run_dir/rounds if present.
        Returns True if rounds_total changed."""
        p = self.dir / "rounds"
        if not p.exists():
            return False
        try:
            n = int(p.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return False
        if n < 1 or n == self.rounds_total:
            return False
        before = self.rounds_total
        self.rounds_total = n
        self.settings["rounds_total"] = n
        fields = {"before": before, "after": n}
        if rnd is not None:
            fields["round"] = rnd
        self.event("rounds_changed", **fields)
        print(f"Total rounds updated: {before} -> {n}.", flush=True)
        return True

    def fallback(self, what, error, **fields):
        err = f"{type(error).__name__}: {error}" if isinstance(error, BaseException) else str(error)
        self.event("fallback", what=what, error=err, **fields)
        print(f"FALLBACK ({what}): {err} -> using the proven way.", flush=True)

    def save_code(self, reply, rnd, index):
        if not self.settings["save_code_blocks"]:
            return
        blocks = CODE_BLOCK.findall(reply)
        if not blocks:
            return
        code_dir = self.dir / "code"
        code_dir.mkdir(exist_ok=True)
        for n, (lang, body) in enumerate(blocks, 1):
            ext = EXTENSIONS.get(lang.lower(), "txt")
            name = f"r{rnd:02d}_{POSITION_NAMES[index].lower()}_{n}.{ext}"
            (code_dir / name).write_text(body, encoding="utf-8")
            self.code_count += 1
        print(f"Saved {len(blocks)} code block(s) to code/", flush=True)

    # ----- control files -----------------------------------------

    def flag(self, name):
        return (self.dir / name).exists()

    def clear(self, name):
        try:
            (self.dir / name).unlink()
        except FileNotFoundError:
            pass

    def _read_control(self):
        control = self.dir / "control.json"
        if not control.exists():
            return None
        try:
            return json.loads(control.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return None

    def peek_command(self, allowed):
        """Take a waiting command only if it's one of `allowed` (used while
        the relay is busy, e.g. Show tab during a wait)."""
        cmd = self._read_control()
        if cmd and cmd.get("cmd") in allowed:
            self.clear("control.json")
            return cmd
        return None

    def wait_for_command(self, allowed, **status_fields):
        """Block until the page (or you) writes control.json with an allowed
        command. Returns the command dict."""
        self.set_status(status_fields.pop("state"), **status_fields)
        while True:
            if self._browser_alive_check is not None:
                try:
                    self._browser_alive_check()
                except Exception:
                    self.browser_closed = True
            if self.browser_closed:
                raise EndRun("Chrome was closed while waiting")
            cmd = self._read_control()
            if cmd is not None:
                self.clear("control.json")
                if cmd.get("cmd") in allowed:
                    return cmd
                print(f"Ignored command: {cmd.get('cmd')}", flush=True)
            time.sleep(0.5)


class EndRun(Exception):
    """Raised to end a run cleanly (Stop, End, stop phrase)."""


class SkipTurn(Exception):
    """Raised when you choose Skip after a failed read."""


# ===================================================================
# The relay
# ===================================================================

def take_peek(r, page):
    """Capture a screenshot of `page` to run_dir/peek.png for the UI Peek modal."""
    if page is None or not hasattr(page, "screenshot"):
        print("[test] Peek screenshot unavailable in test mode.", flush=True)
        return False
    try:
        tmp = r.dir / "peek.png.tmp"
        page.screenshot(path=str(tmp), type="png", timeout=10000)
        tmp.replace(r.dir / "peek.png")
        r.peek_updated = now()
        st = dict(r.status or {})
        st["peek_updated"] = r.peek_updated
        st["updated"] = r.peek_updated
        r.status = st
        st_tmp = r.dir / "status.json.tmp"
        st_tmp.write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
        st_tmp.replace(r.dir / "status.json")
        return True
    except Exception as e:
        print(f"Peek screenshot failed: {type(e).__name__}: {e}", flush=True)
        return False


@contextmanager
def open_browser_for(s, link, r, open_first=None):
    """Yield (context, first_page, connected) using the Browser option."""
    if s["test_mode"]:
        with fake_browser(link) as (context, page):
            yield context, page, False
        return

    from browser import open_browser  # proven
    b = s["browser"]
    launch_fn = lambda conv: open_browser(conv, front=b["front"])

    if b["browser"] == "connect":
        import browser_options as bo
        with bo.connect_or_launch(link, launch_fn,
                                  lambda what, e: r.fallback(what, e),
                                  open_first=open_first) as opened:
            yield opened
        return

    if b.get("virtual_display"):
        import browser_options as bo
        with bo.virtual_display(r.dir) as vd:
            r.virtual_display = vd["display"]
            r.virtual_backend = vd["backend"]
            vsize = tuple(map(int, vd["size"].split("x"))) if vd.get("size") else None
            print(f"Using virtual display {vd['display']} ({vd['backend']}, {vd.get('size', 'default')}).", flush=True)
            try:
                with open_browser(link, front=b["front"], window_size=vsize) as (context, page):
                    yield context, page, False
            finally:
                r.virtual_display = None
                r.virtual_backend = None
        return

    with launch_fn(link) as (context, page):
        yield context, page, False


def run(run_dir):

    r = Run(run_dir)
    s = r.settings

    problems = validate(s)
    if problems:
        r.set_status("failed", detail="; ".join(problems))
        print("Settings problems:\n  " + "\n  ".join(problems), flush=True)
        return 1

    sites = load_sites(s["test_mode"])
    keys = [site_for(p["link"], s["test_mode"]) for p in s["positions"]]
    links = [p["link"] or f"test://{POSITION_NAMES[i].lower()}"
             for i, p in enumerate(s["positions"])]

    for f in ("pause", "stop", "control.json"):
        r.clear(f)

    r.event("run_start", settings=s)
    (r.dir / "transcript.md").write_text(
        f"# Relay run {r.dir.name}\n\nBrowser options: {browser_summary(s)}\n\n",
        encoding="utf-8",
    )

    print("=" * 60, flush=True)
    for i in range(len(links)):
        print(f"{label(s, i)}: {links[i]}  (waits up to {round(r.timeouts[i] / 60)} min)", flush=True)
    print(f"Browser options: {browser_summary(s)}", flush=True)
    for w in warnings(s):
        print(f"NOTE: {w}", flush=True)
    print("=" * 60, flush=True)

    result = 0
    connected = False
    r.set_status("starting", detail="Opening browser")

    in_main_thread = threading.current_thread() is threading.main_thread()
    prev_sigterm = None
    if in_main_thread:
        def _on_sigterm(signum, frame):
            if r.status.get("state") in TERMINAL:
                raise SystemExit(0)
            sys.stdin = io.StringIO("\n")
            raise EndRun("Stopped by cleanup")
        prev_sigterm = signal.signal(signal.SIGTERM, _on_sigterm)

    try:
        with open_browser_for(
            s, links[0], r,
            open_first=lambda page: sites[keys[0]].open(page, links[0], s["browser"]["front"]),
        ) as (context, first_page, connected):

            if not s["test_mode"] and not connected:
                try:
                    if hasattr(context, "on"):
                        context.on("close", lambda *_: setattr(r, "browser_closed", True))
                except Exception:
                    pass
                def _check_alive():
                    if hasattr(first_page, "is_closed") and first_page.is_closed():
                        r.browser_closed = True
                        return
                    if hasattr(first_page, "wait_for_timeout"):
                        first_page.wait_for_timeout(50)
                r._browser_alive_check = _check_alive

            pages = [first_page]
            try:
                if connected:
                    r.event("browser", mode="connected")
                for i in range(1, len(links)):
                    page = context.new_page()
                    pages.append(page)
                    sites[keys[i]].open(page, links[i], s["browser"]["front"])

                if s["browser"]["readiness"]:
                    check_readiness(r, s, sites, keys, links, pages)

                outcome = relay(r, s, sites, keys, links, context, pages)

                r.transcript("Session closed", outcome["closing_note"])
                r.event(
                    "run_end", state="finished",
                    termination=outcome["termination"],
                    closing_note=outcome["closing_note"],
                    detail=outcome["detail"],
                )
                r.set_status(
                    "finished",
                    browser_open=not (s["test_mode"] or connected),
                    termination=outcome["termination"],
                    closing_note=outcome["closing_note"],
                    detail=outcome["detail"],
                )
                print(f"\nRELAY FINISHED ({outcome['detail']})", flush=True)

            except EndRun as e:
                r.sync_rounds()
                closing = f"[SESSION CLOSED: Stopped by user — {e}]"
                r.transcript("Session closed", closing)
                r.event("run_end", state="stopped", reason=str(e),
                        termination="user_stopped", closing_note=closing)
                r.set_status("stopped", browser_open=not (s["test_mode"] or connected),
                             termination="user_stopped", closing_note=closing,
                             detail=str(e))
                print(f"\nRELAY STOPPED: {e}", flush=True)

            except Exception as e:
                result = 1
                msg = f"{type(e).__name__}: {e}"
                r.sync_rounds()
                closing = f"[SESSION CLOSED: Failed — {msg}]"
                r.transcript("Session closed", closing)
                r.event("run_end", state="failed", error=msg,
                        termination="failed", closing_note=closing)
                r.set_status("failed", browser_open=not (s["test_mode"] or connected),
                             termination="failed", closing_note=closing,
                             detail=msg)
                print(f"\nRELAY FAILED: {msg}", flush=True)
                print("Check the conversations before retrying.", flush=True)

            finally:
                r._browser_alive_check = None
                if connected:
                    if result == 0:
                        # Your Chrome keeps running; close only the tabs this run opened.
                        for p in pages:
                            try:
                                p.close()
                            except Exception:
                                pass
                    else:
                        print("Leaving the relay's tabs open in Chrome so you can check them.", flush=True)

            print(f"Run folder: {r.dir}", flush=True)
            # Launched Chrome: browser.py now waits for Enter (or Close browser).
    except SystemExit:
        if r.status.get("state") in TERMINAL:
            print("\nBrowser closed (cleanup).", flush=True)
        else:
            raise
    except Exception as e:
        if r.status.get("state") in TERMINAL:
            print(f"\nBrowser closed ({type(e).__name__}).", flush=True)
        else:
            result = 1
            msg = f"{type(e).__name__}: {e}"
            closing = f"[SESSION CLOSED: Failed — {msg}]"
            r.transcript("Session closed", closing)
            r.event("run_end", state="failed", error=msg,
                    termination="failed", closing_note=closing)
            r.set_status("failed", browser_open=False,
                         termination="failed", closing_note=closing,
                         detail=msg)
            print(f"\nRELAY FAILED: {msg}", flush=True)
            return result
    finally:
        if in_main_thread and prev_sigterm is not None:
            signal.signal(signal.SIGTERM, prev_sigterm)

    if not s["test_mode"] and not connected:
        r.set_status(
            r.status["state"], browser_open=False,
            termination=r.status.get("termination"),
            closing_note=r.status.get("closing_note"),
            detail=r.status.get("detail", ""),
        )
    return result


def check_readiness(r, s, sites, keys, links, pages):
    """Before anything is sent: is every conversation ready to take a message?"""
    while True:
        results = []
        for i, page in enumerate(pages):
            try:
                sites[keys[i]].use(links[i])
                state, detail = sites[keys[i]].readiness(page)
            except Exception as e:
                state, detail = "unknown", f"Check failed: {type(e).__name__}: {e}"
            results.append({"position": i, "label": label(s, i),
                            "state": state, "detail": detail})
        r.event("readiness", results=results)
        if all(x["state"] == "ready" for x in results):
            print("Readiness check: all conversations ready.", flush=True)
            return
        for x in results:
            print(f"Readiness: {x['label']}: {x['state']} - {x['detail']}", flush=True)
        while True:
            cmd = r.wait_for_command(
                {"check_again", "start_anyway", "end", "peek", "show_tab"},
                state="not_ready", readiness=results,
                can_show_tab=bool(pages),
                detail="Not every conversation is ready. Nothing has been sent.",
            )
            if cmd["cmd"] == "peek":
                if pages:
                    take_peek(r, pages[0])
                continue
            if cmd["cmd"] == "show_tab":
                if pages:
                    idx = next((idx for idx, x in enumerate(results) if x["state"] != "ready"), 0)
                    try:
                        pages[idx].bring_to_front()
                    except Exception:
                        pass
                continue
            break
        r.event("user_choice", choice=cmd["cmd"])
        if cmd["cmd"] == "end":
            raise EndRun("Ended by you at the readiness check")
        if cmd["cmd"] == "start_anyway":
            print("Starting anyway (your choice).", flush=True)
            return


def check_stop(r):
    if r.flag("stop"):
        r.clear("stop")
        raise EndRun("Stopped by you")


def relay(r, s, sites, keys, links, context, pages):

    # ----- setup messages ---------------------------------------
    for i, p in enumerate(s["positions"]):
        if p["setup"].strip():
            check_stop(r)
            reply = turn(r, s, sites[keys[i]], links[i], context, pages[i],
                         p["setup"], rnd=None, index=i, kind="setup")
            r.transcript(f"Setup reply · {label(s, i)}", reply)

    # ----- turns ------------------------------------------------
    n_pos = len(s["positions"])
    reply = None
    src = None
    rnd = 1
    while True:
        r.sync_rounds(rnd)
        if rnd > r.rounds_total:
            break
        for i in range(n_pos):
            r.sync_rounds(rnd)
            check_stop(r)

            if src is None:
                message = opening_message(s, r.dir)
                r.transcript("Opening prompt", message)
            else:
                message = handoff_message(s, r.notes[i], reply, rnd, src, i)
                message = maybe_pause(r, s, message, reply, rnd, src, i, page=pages[i])

            reply = turn(r, s, sites[keys[i]], links[i], context, pages[i],
                         message, rnd=rnd, index=i, kind="turn")

            r.transcript(f"Round {rnd} · {label(s, i)}", reply)

            r.sync_rounds(rnd)
            phrase = effective_stop_phrase(s)
            if phrase and matches_stop_phrase(reply, phrase, s["stop_line_only"]):
                if position_can_claim(s, i):
                    r.event("stop_phrase", round=rnd, position=i, turn=i + 1, phrase=phrase)
                    print(f"Stop phrase found in {label(s, i)}'s reply: {phrase!r}", flush=True)
                    if s["stop_action"] == "end":
                        who = label(s, i)
                        closing = f"[SESSION CLOSED: Claimed by {who} at Round {rnd}, Turn {i + 1}]"
                        return {
                            "termination": "claimed",
                            "detail": f"Claimed finish by {who} at round {rnd}, turn {i + 1}",
                            "closing_note": closing,
                            "round": rnd,
                            "position": i,
                            "turn": i + 1,
                        }
                    more = (rnd < r.rounds_total) or (i < n_pos - 1) or s["final_handoff"]
                    if more:
                        r.flag_reason = "stop phrase"
                        (r.dir / "pause").touch()
                else:
                    r.event("stop_phrase_ignored", round=rnd, position=i, turn=i + 1, phrase=phrase)
                    print(
                        f"Stop phrase in {label(s, i)}'s reply ignored "
                        f"(only {label(s, 0)} can finish); passing on.",
                        flush=True,
                    )

            src = i
        rnd += 1

    r.sync_rounds()
    if s["final_handoff"] and reply is not None and src is not None:
        check_stop(r)
        final_rnd = r.rounds_total + 1
        message = final_handoff_message(s, reply, final_rnd, src)
        message = maybe_pause(r, s, message, reply, final_rnd, src, 0, is_final=True, page=pages[0])
        final_reply = turn(
            r, s, sites[keys[0]], links[0], context, pages[0],
            message, rnd=final_rnd, index=0, kind="final_review",
        )
        r.transcript(f"Final wrap-up · {label(s, 0)}", final_reply)
        first_who = label(s, 0)
        closing = f"[SESSION CLOSED: Max rounds ({r.rounds_total}) reached; final review by {first_who}]"
        return {
            "termination": "max_rounds_reviewed",
            "detail": f"Max rounds ({r.rounds_total}) reached; final wrap-up by {first_who}",
            "closing_note": closing,
        }

    suffix = " without claim" if s["stop_mode"] != "off" else ""
    closing = f"[SESSION CLOSED: Max rounds ({r.rounds_total}) reached{suffix}]"
    return {
        "termination": "max_rounds_timeout",
        "detail": f"Max rounds ({r.rounds_total}) reached{suffix}",
        "closing_note": closing,
    }


def maybe_pause(r, s, message, reply, rnd, src, dst, is_final=False, page=None):
    """Pause before a handoff if asked. Returns the message to send."""

    if not (r.flag("pause") or s["pause_every_turn"]):
        return message

    reason = "pause before every turn" if s["pause_every_turn"] else "paused by you"
    if r.flag_reason:
        reason, r.flag_reason = r.flag_reason, None

    (r.dir / "pending_handoff.md").write_text(message, encoding="utf-8")
    r.event("paused", round=rnd, position=dst, reason=reason)
    print(f"\nPaused before sending to {label(s, dst)} ({reason}).", flush=True)

    while True:
        cmd = r.wait_for_command(
            {"resume", "end", "peek", "show_tab"},
            state="paused", reason=reason, round=rnd, position=dst,
            label=label(s, dst), pending_message=message,
            can_show_tab=(page is not None),
            detail=f"Paused before sending to {label(s, dst)}",
        )
        if cmd["cmd"] == "peek":
            take_peek(r, page)
            continue
        if cmd["cmd"] == "show_tab":
            if page is not None:
                try:
                    page.bring_to_front()
                except Exception:
                    pass
            continue
        break
    r.clear("pause")
    r.clear("pending_handoff.md")

    if cmd["cmd"] == "end":
        raise EndRun("Ended by you while paused")

    rounds_changed = r.sync_rounds(rnd)

    new_timeouts = cmd.get("timeouts")
    if isinstance(new_timeouts, list) and len(new_timeouts) == len(r.timeouts):
        cleaned = [max(30, int(t)) for t in new_timeouts]
        if cleaned != r.timeouts:
            r.event("timeout_changed", round=rnd, before=r.timeouts, after=cleaned)
            r.timeouts = cleaned
            print(f"Reply timeouts updated: {[round(t / 60) for t in cleaned]} min.", flush=True)

    new_notes = cmd.get("notes")
    notes_changed = isinstance(new_notes, list) and new_notes != r.notes
    if notes_changed:
        r.event("note_changed", round=rnd, before=r.notes, after=new_notes)
        r.notes = list(new_notes)
        print("Handoff notes updated (carry forward).", flush=True)

    edited = cmd.get("message")
    if edited is not None and edited != message:
        r.event("edited", round=rnd, position=dst, original=message, sent=edited)
        r.transcript(f"Handoff to {label(s, dst)}  edited by you", edited)
        print("Sending your edited handoff.", flush=True)
        message = edited
    elif notes_changed or rounds_changed:
        if is_final:
            message = final_handoff_message(s, reply, rnd, src)
        else:
            message = handoff_message(s, r.notes[dst], reply, rnd, src, dst)

    r.event("resumed", round=rnd, position=dst)
    print("Resumed.", flush=True)
    return message


def turn(r, s, site, link, context, page, message, rnd, index, kind):
    """Send one message and return the new reply, or a placeholder if you
    chose Skip after a failed read."""
    try:
        return _turn(r, s, site, link, context, page, message, rnd, index, kind)
    except SkipTurn:
        if r.restore_timeout:
            i, secs = r.restore_timeout
            r.timeouts[i] = secs
            r.restore_timeout = None
        who = label(s, index)
        placeholder = f"[No reply from {who} this turn. It was skipped.]"
        r.event("skipped", round=rnd, position=index, label=who, kind=kind,
                text=placeholder)
        print(f"Skipped {who}'s turn; passing on a placeholder.", flush=True)
        return placeholder


def _front(s, page):
    if s["browser"]["front"] or s["browser"].get("virtual_display"):
        page.bring_to_front()


def _turn(r, s, site, link, context, page, message, rnd, index, kind):
    """Send one message and return the new reply. Failures pause with
    choices; nothing is ever resent without you."""

    b = s["browser"]
    who = label(s, index)
    where = "setup" if kind == "setup" else ("final wrap-up" if kind == "final_review" else f"round {rnd}")
    base = {"round": rnd, "position": index, "label": who}

    if len(message) > s["size_warning"]:
        r.event("warning", **base, text=f"Message is {len(message)} characters")
        print(f"WARNING: message to {who} is {len(message)} characters.", flush=True)

    print(f"\n--- {who} ({where}) ---", flush=True)
    site.use(link)
    _front(s, page)

    # Starting point: the latest reply BEFORE sending (safe to retry).
    instant_check = False
    while True:
        try:
            r.set_status("running", **base, phase="checking",
                         detail=f"Checking {who} before sending")
            if instant_check and hasattr(site, "reload_spec"):
                site.reload_spec()
            instant_check = False
            previous = site.latest(page)
            break
        except Exception as e:
            choice = read_failure(r, site, page, e, base, who,
                                  "before sending (nothing sent yet)",
                                  r.timeouts[index])
            if choice["action"] == "read_now":
                instant_check = True
            elif hasattr(site, "reload_spec"):
                site.reload_spec()

    # Optional: capture conversation snapshot now, to confirm the send afterwards.
    before = None
    if b["confirm_send"]:
        try:
            before = site.send_snapshot(page) if hasattr(site, "send_snapshot") else site.count(page)
        except Exception as e:
            r.fallback("confirm_send", e, **base)

    # Optional: leave a marker so a reload can be noticed.
    marker = None
    if b["wait"] == "chunked":
        try:
            marker = f"relay-{time.time_ns()}"
            site.set_marker(page, marker)
        except Exception as e:
            r.fallback("reload_marker", e, **base)
            marker = None

    send_with_choices(r, s, site, link, page, message, base, who, kind, before)

    # Read the new reply (safe to retry).
    uses_clip = getattr(site, "uses_clipboard", True)
    instant_read = False
    pasted_by_you = False
    while True:
        try:
            if instant_read:
                instant_read = False
                if hasattr(site, "reload_spec"):
                    site.reload_spec()
                r.set_status("running", **base, phase="reading", capturing=False,
                             detail=f"Checking {who} now (instant capture)")
                if hasattr(site, "read_now"):
                    reply = site.read_now(context, page, previous, timeout=8.0)
                elif b["wait"] == "single" and b["capture"] == "clipboard":
                    reply = site.read_new(context, page, previous, 8)
                else:
                    reply = wait_loop(r, s, site, context, page, previous,
                                      8, base, who, marker)
            elif b["wait"] == "single" and b["capture"] == "clipboard" and not b.get("virtual_display"):
                # Proven path, unchanged.
                r.set_status("running", **base, phase="reading", capturing=uses_clip,
                             timeout=r.timeouts[index], wait_started=now(),
                             detail=f"Waiting for {who}'s reply"
                                    + (" (don't copy/paste right now)" if uses_clip else ""))
                reply = site.read_new(context, page, previous, r.timeouts[index])
            else:
                reply = wait_loop(r, s, site, context, page, previous,
                                  r.timeouts[index], base, who, marker)
            if not reply.strip():
                raise RuntimeError("Captured an empty reply.")
            break
        except Exception as e:
            choice = read_failure(r, site, page, e, base, who, "after sending", r.timeouts[index])
            if choice["action"] == "paste_reply":
                reply = choice["text"]
                pasted_by_you = True
                break
            if choice["action"] == "read_now":
                instant_read = True
            elif hasattr(site, "reload_spec"):
                site.reload_spec()
            if marker:
                # The page may have been reloaded; watch the current page from here.
                try:
                    marker = f"relay-{time.time_ns()}"
                    site.set_marker(page, marker)
                except Exception as e2:
                    r.fallback("reload_marker", e2, **base)
                    marker = None

    if r.restore_timeout:
        i, secs = r.restore_timeout
        r.timeouts[i] = secs
        r.restore_timeout = None

    ev_fields = {"kind": kind, "text": reply}
    if pasted_by_you:
        ev_fields["pasted_by_you"] = True
    r.event("setup_reply" if kind == "setup" else "reply", **base, **ev_fields)
    r.save_code(reply, rnd if rnd is not None else 0, index)
    note_pasted = " (pasted by you)" if pasted_by_you else ""
    print(f"{who} replied{note_pasted}: {len(reply)} characters.", flush=True)
    return reply


def send_with_choices(r, s, site, link, page, message, base, who, kind, before):
    """Send once. Any doubt pauses for you; sending is never retried on its own."""

    b = s["browser"]
    while True:
        try:
            r.set_status("running", **base, phase="sending",
                         detail=f"Sending to {who}")
            site.use(link)
            _front(s, page)
            if b["entry"] == "fill":
                site.send_message(page, message)
            else:
                try:
                    site.enter_alt(page, message, b["entry"])
                except Exception as e:
                    if getattr(e, "enter_pressed", True):
                        raise
                    # Enter was not pressed, so the proven fill is safe.
                    r.fallback(f"entry_{b['entry']}", e, **base)
                    site.send_message(page, message)

            if before is not None and not appeared(site, page, before, 15):
                raise RuntimeError("Your message didn't appear in the conversation "
                                   "(send confirmation).")
            r.event("sent", **base, kind=kind, text=message,
                    confirmed=before is not None or None)
            return

        except EndRun:
            raise
        except Exception as e:
            err = f"{type(e).__name__}: {e}"
            r.event("send_failed", **base, error=err)
            print(f"SEND FAILED to {who}: {err}", flush=True)

            if before is not None and appeared(site, page, before, 5):
                r.event("sent", **base, kind=kind, text=message,
                        confirmed=True, auto_confirmed=True)
                print("Your message is in the conversation, so it was sent. "
                      "Continuing to reading.", flush=True)
                return

            cmd = None
            while cmd is None or cmd["cmd"] in {"show_tab", "peek"}:
                if cmd and cmd["cmd"] == "show_tab":
                    page.bring_to_front()
                elif cmd and cmd["cmd"] == "peek":
                    take_peek(r, page)
                cmd = r.wait_for_command(
                    {"resend", "was_sent", "end", "show_tab", "peek"},
                    state="send_failed", **base, error=err,
                    detail=f"Send to {who} failed: outcome unknown. "
                           "Check the tab, then choose.",
                )
            r.event("user_choice", **base, choice=cmd["cmd"])
            if cmd["cmd"] == "end":
                raise EndRun(f"Ended by you after a failed send to {who}")
            if cmd["cmd"] == "was_sent":
                r.event("sent", **base, kind=kind, text=message,
                        confirmed_by_you=True)
                return
            print("Resending (your choice).", flush=True)
            if b["confirm_send"]:
                try:
                    before = site.send_snapshot(page) if hasattr(site, "send_snapshot") else site.count(page)
                except Exception:
                    before = None


def appeared(site, page, before, seconds):
    """Did the submitted message appear (even if DOM virtualization caps turn count)?"""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            if hasattr(site, "confirm_sent"):
                if site.confirm_sent(page, before):
                    return True
            elif site.count(page) > before:
                return True
        except Exception:
            return False
        time.sleep(0.5)
    return False


def wait_loop(r, s, site, context, page, previous, cap, base, who, marker):
    """The relay's own wait: looks in short pieces using the probes'
    latest_response, so it can answer Show tab, watch for activity and
    reloads, and capture without the clipboard."""

    b = s["browser"]
    if hasattr(site, "reset_poll_tracking"):
        site.reset_poll_tracking(page)
    uses_clip = getattr(site, "uses_clipboard", True)
    clip_capture = uses_clip and b["capture"] == "clipboard"
    chunked = b["wait"] == "chunked"
    inactivity = b["inactivity"] if chunked else 0
    start = time.monotonic()
    started_iso = now()
    last_size, last_change = None, start
    last_status = 0.0

    def status(quiet=0):
        r.set_status("running", **base, phase="reading",
                     capturing=clip_capture,
                     timeout=cap, wait_started=started_iso,
                     inactivity=inactivity, quiet=int(quiet),
                     can_show_tab=True,
                     detail=f"Waiting for {who}'s reply"
                            + (" (don't copy/paste right now)" if clip_capture else ""))

    status()
    while True:
        t = time.monotonic()
        if t - start > cap:
            detail = site.last_poll_status(page) if hasattr(site, "last_poll_status") else ""
            raise TimeoutError(
                f"No finished reply within {round(cap / 60)} min."
                + (f" ({detail})" if detail else "")
            )

        live_cmd = r.peek_command({"show_tab", "peek"})
        if live_cmd:
            if live_cmd["cmd"] == "show_tab":
                page.bring_to_front()
                print(f"Showing {who}'s tab.", flush=True)
            elif live_cmd["cmd"] == "peek":
                take_peek(r, page)

        if chunked:
            if marker:
                try:
                    if not site.check_marker(page, marker):
                        raise RuntimeError("The page was reloaded or replaced during "
                                           "this turn. Nothing was resent.")
                except RuntimeError:
                    raise
                except Exception as e:
                    r.fallback("reload_check", e, **base)
                    marker = None
            try:
                size = site.activity(page)
                if size != last_size:
                    last_size, last_change = size, t
            except Exception as e:
                r.fallback("activity_check", e, **base)
                inactivity = 0
            if inactivity and t - last_change > inactivity:
                raise TimeoutError(f"No activity from {who} for "
                                   f"{round(inactivity / 60)} min.")
            if t - last_status > 5:
                status(t - last_change)
                last_status = t

        found = site.poll(page)
        if found and found[0] != previous:
            key, button = found
            # Capture the finished reply.
            if b["capture"] == "inpage":
                try:
                    text = site.capture_inpage(context, page, button)
                except Exception as e:
                    r.fallback("capture_inpage", e, **base)
                    r.set_status("running", **base, phase="reading", capturing=True,
                                 detail=f"Capturing {who}'s reply with the clipboard "
                                        "(don't copy/paste right now)")
                    text = site.capture_clipboard(context, page, button)
            else:
                r.set_status("running", **base, phase="reading", capturing=uses_clip,
                             detail=f"Capturing {who}'s reply"
                                    + (" (don't copy/paste right now)" if uses_clip else ""))
                text = site.capture_clipboard(context, page, button)

            try:
                site.verify(page, key)
                return text
            except RuntimeError as e:
                low = str(e).lower()
                if ("started generating again" in low or "changed" in low) and (time.monotonic() - start < cap):
                    print(f"{who} resumed generating; continuing to wait...", flush=True)
                    last_change = time.monotonic()
                    status()
                    time.sleep(0.5)
                    continue
                raise
        time.sleep(0.5)


def diagnose_read_failure(site, page, error, who):
    """Return {reason, summary, poll_status} explaining why reading failed."""
    if hasattr(site, "diagnose_read"):
        return site.diagnose_read(page, error)
    reason = getattr(error, "reason", None)
    msg = str(error or "")
    if reason in {"still_working", "cant_read", "capture_failed", "needs_attention"}:
        return {"reason": reason, "summary": msg, "poll_status": ""}
    if isinstance(error, TimeoutError):
        if any(tok in msg for tok in ("count=0", "empty", "no turn element", "same as previous")):
            return {
                "reason": "cant_read",
                "summary": f"{who} is not showing a readable new reply ({msg}). Check the tab or adapter selectors.",
                "poll_status": "",
            }
        return {
            "reason": "still_working",
            "summary": f"{who} did not finish within the wait limit.",
            "poll_status": "",
        }
    return {
        "reason": "capture_failed",
        "summary": f"Reading {who} errored ({type(error).__name__}). Check the tab or paste the reply manually.",
        "poll_status": "",
    }


def read_failure(r, site, page, error, base, who, when, wait):
    """Pause after a failed read: Show tab, Read now, Keep waiting, Paste reply,
    Skip, or End. Reading again is always safe."""
    err = f"{type(error).__name__}: {error}"
    diag = diagnose_read_failure(site, page, error, who)
    r.event(
        "read_failed", **base, error=err, when=when,
        read_reason=diag["reason"], read_hint=diag["summary"],
        poll_status=diag["poll_status"],
    )
    print(f"READ FAILED for {who} ({when}, {diag['reason']}): {err}", flush=True)

    allowed = {"read_now", "retry_read", "show_tab", "peek", "skip", "end"}
    if when == "after sending":
        allowed.add("paste_reply")

    cmd = None
    while True:
        cmd = r.wait_for_command(
            allowed,
            state="read_failed", **base, error=err, when=when, timeout=wait,
            read_reason=diag["reason"], read_hint=diag["summary"],
            poll_status=diag["poll_status"],
            detail=diag["summary"] or f"Reading {who} failed {when}.",
        )
        if cmd["cmd"] == "show_tab":
            if page is not None:
                try:
                    page.bring_to_front()
                    print(f"Showing {who}'s tab.", flush=True)
                except Exception:
                    pass
            continue
        if cmd["cmd"] == "peek":
            take_peek(r, page)
            continue
        if cmd["cmd"] == "paste_reply" and not str(cmd.get("message") or "").strip():
            print("Ignored empty pasted reply.", flush=True)
            continue
        break

    r.event("user_choice", **base, choice=cmd["cmd"],
            timeout=cmd.get("timeout"), persist=cmd.get("persist"))
    if cmd["cmd"] == "end":
        raise EndRun(f"Ended by you after a failed read from {who}")
    if cmd["cmd"] == "skip":
        raise SkipTurn()
    if cmd["cmd"] == "paste_reply":
        print(f"Using manually pasted reply for {who}.", flush=True)
        return {"action": "paste_reply", "text": str(cmd["message"])}
    if cmd["cmd"] == "read_now":
        print("Checking tab now (no long timer).", flush=True)
        return {"action": "read_now"}

    new_wait = cmd.get("timeout")
    if isinstance(new_wait, int) and new_wait >= 30:
        i = base["position"]
        before = list(r.timeouts)
        r.timeouts[i] = new_wait
        r.event("timeout_changed", round=base["round"], before=before,
                after=list(r.timeouts), persist=bool(cmd.get("persist")))
        if not cmd.get("persist"):
            r.restore_timeout = (i, before[i])
        print(f"Keep waiting, up to {round(new_wait / 60)} min"
              f"{' (rest of run)' if cmd.get('persist') else ' (this turn)'}.", flush=True)
    else:
        print("Keep waiting.", flush=True)
    return {"action": "retry_read"}


# ===================================================================
# Terminal entry point
# ===================================================================

def main():

    parser = argparse.ArgumentParser(
        description="Relay messages between AI conversations."
    )
    parser.add_argument("prompt", nargs="?", help="opening prompt text")
    parser.add_argument("--run", help="run an existing run folder")
    parser.add_argument("-f", "--file", help="read the opening prompt from a file")
    parser.add_argument("-r", "--rounds", type=int, help="rounds; each round every position speaks once (1 = First -> Second)")
    parser.add_argument("--first", help="First position's conversation link")
    parser.add_argument("--second", help="Second position's conversation link")
    parser.add_argument("--name", default="", help="short name for the run folder")
    parser.add_argument("--test", action="store_true", help="fake AIs; nothing is sent")
    g = parser.add_argument_group("browser options (defaults are the proven behavior)")
    g.add_argument("--browser", choices=["launch", "connect"], default="launch")
    g.add_argument("--no-front", action="store_true", help="don't bring tabs to the front")
    g.add_argument("--capture", choices=["clipboard", "inpage"], default="clipboard")
    g.add_argument("--entry", choices=["fill", "insert", "type"], default="fill")
    g.add_argument("--wait", choices=["single", "chunked"], default="single")
    g.add_argument("--inactivity", type=int, default=0, help="minutes without change (chunked)")
    g.add_argument("--confirm-send", action="store_true")
    g.add_argument("--readiness", action="store_true")
    g.add_argument("--virtual-display", action="store_true", help="run Launch Chrome on an isolated Xvfb/xpra display")
    args = parser.parse_args()

    if args.run:
        return run(Path(args.run).resolve())

    # Quick run: build a settings.json, then run it like any other.
    first, second = args.first, args.second
    if not args.test and not (first and second):
        import grok_read_probe
        import chatgpt_read_probe
        first = first or grok_read_probe.CONVERSATION
        second = second or chatgpt_read_probe.CONVERSATION

    rounds = args.rounds
    if rounds is None:
        answer = input("How many rounds? (each round, everyone speaks once) [1]: ")
        rounds = int(answer) if answer.strip() else 1

    if args.file:
        prompt = Path(args.file).read_text(encoding="utf-8")
    elif args.prompt:
        prompt = args.prompt
    else:
        prompt = input("Opening prompt: ")

    settings = normalize({
        "name": args.name,
        "positions": [{"link": first or ""}, {"link": second or ""}],
        "rounds_total": rounds,
        "prompt": prompt,
        "test_mode": args.test,
        "browser": {
            "browser": args.browser, "front": not args.no_front,
            "capture": args.capture, "entry": args.entry, "wait": args.wait,
            "inactivity": args.inactivity * 60, "confirm_send": args.confirm_send,
            "readiness": args.readiness, "virtual_display": args.virtual_display,
        },
    })

    problems = validate(settings)
    if problems:
        print("Settings problems:\n  " + "\n  ".join(problems))
        return 1

    run_dir = new_run_dir(args.name)
    (run_dir / "settings.json").write_text(
        json.dumps(settings, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    return run(run_dir)


if __name__ == "__main__":
    sys.exit(main())
