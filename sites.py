"""Site adapters for the relay: URL matching, sending, waiting, and reading.

Per-site selector definitions live in adapters/*.json so each chat (including
variants like ChatGPT Work in adapters/chatgpt-work.json) is isolated in its
own file. Browser-side DOM helpers live in adapters/dom_helpers.js, adapted from:
    TED-H-com/multi-ai-chat-desktop (MIT License)
    https://github.com/TED-H-com/multi-ai-chat-desktop
"""

import json
import logging
import re
import time
from pathlib import Path
from urllib.parse import urlparse


log = logging.getLogger(__name__)


# ----------------------------------------------------------------------
# Site specifications (loaded from adapters/*.json)
# ----------------------------------------------------------------------

ADAPTERS_DIR = Path(__file__).resolve().parent / "adapters"
_PREFERRED_ORDER = ["chatgpt", "grok", "claude", "gemini", "meta"]


def _compile_url_check(patterns):
    compiled = [re.compile(p) for p in patterns]
    return lambda path: any(rx.search(path) for rx in compiled)


def _load_single_spec(path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    spec = dict(data)
    spec["hosts"] = {h.lower() for h in data.get("hosts", [])}
    spec["url_check"] = _compile_url_check(data.get("url_patterns", []))
    spec["_file"] = Path(path).name
    return spec


def load_adapter_specs(adapters_dir=ADAPTERS_DIR):
    """Load site and variant specs from adapters/*.json."""
    raw = [_load_single_spec(path) for path in sorted(Path(adapters_dir).glob("*.json"))]

    by_key = {}
    variants = {}
    for spec in raw:
        parent = spec.get("variant_of")
        if parent:
            variants.setdefault(parent, []).append(spec)
        else:
            by_key[spec["key"]] = spec

    ordered = {}
    for k in _PREFERRED_ORDER:
        if k in by_key:
            ordered[k] = by_key.pop(k)
    for k in sorted(by_key):
        ordered[k] = by_key[k]
    return ordered, variants


SITE_SPECS, VARIANT_SPECS = load_adapter_specs()

FIXED_TIMEOUTS = {k: v["default_timeout"] for k, v in SITE_SPECS.items()} | {"test": 60}
SITE_LABELS = {k: v["label"] for k, v in SITE_SPECS.items()} | {"test": "Test"}

_SIGNED_OUT_RE = re.compile(r"^\s*(sign in|sign up|log in|log ?in|sign up for free)\s*$", re.I)


class ReadIssue(RuntimeError):
    """Structured read failure carrying a machine-readable reason."""

    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason  # "still_working" | "cant_read" | "capture_failed" | "needs_attention"


def site_for(link, test_mode=False):
    """Return the site key for a conversation link, or None."""
    if test_mode:
        return "test"
    try:
        url = urlparse((link or "").strip())
    except Exception:
        return None
    if url.scheme != "https":
        return None
    host = (url.hostname or "").lower()
    for key, spec in SITE_SPECS.items():
        if host in spec["hosts"] and spec["url_check"](url.path or ""):
            return key
    return None


def supported_examples():
    """Human-readable list of supported conversation link examples."""
    return ", ".join(spec["example"] for spec in SITE_SPECS.values())


def adapter_url_rules():
    """Return host + URL regex rules for all primary adapters (for UI link validation)."""
    return [
        {
            "key": key,
            "label": spec["label"],
            "hosts": sorted(spec["hosts"]),
            "url_patterns": list(spec.get("url_patterns", [])),
            "example": spec.get("example", ""),
        }
        for key, spec in SITE_SPECS.items()
    ]


# ----------------------------------------------------------------------
# Browser-side DOM serialization & challenge detection (from Multi-AI Chat Desktop)
# ----------------------------------------------------------------------

DOM_HELPERS_JS = (ADAPTERS_DIR / "dom_helpers.js").read_text(encoding="utf-8")
SERIALIZE_RESPONSE_JS = f"(arg) => {{\n{DOM_HELPERS_JS}\nreturn serializeResponse(arg);\n}}"
CHALLENGE_CHECK_JS = f"(siteKey) => {{\n{DOM_HELPERS_JS}\nreturn checkChallenge(siteKey);\n}}"
LAST_TURN_SIG_JS = f"(selectors) => {{\n{DOM_HELPERS_JS}\nreturn lastTurnSignature(selectors);\n}}"


# ----------------------------------------------------------------------
# Shared DOM helpers
# ----------------------------------------------------------------------

def detect_challenge(page, site_key):
    """Return a human-readable challenge message if an anti-bot/sorry page is active."""
    try:
        return page.evaluate(CHALLENGE_CHECK_JS, site_key)
    except Exception as err:
        log.debug("detect_challenge failed for %s: %s", site_key, err)
        return None


def find_matching_detector(page, detectors):
    """Return the selector string of the first detector matching a visible element, or None."""
    for d in detectors or []:
        if isinstance(d, str):
            sel = d
            loc = page.locator(d)
            inc = exc = None
        else:
            sel = d["selector"]
            loc = page.locator(sel)
            inc = d.get("text_includes")
            exc = d.get("text_excludes")
        try:
            count = min(loc.count(), 10)
            for i in range(count):
                el = loc.nth(i)
                if not el.is_visible():
                    continue
                if inc or exc:
                    txt = el.inner_text(timeout=1000)
                    if inc and inc.lower() not in txt.lower():
                        continue
                    if exc and exc.lower() in txt.lower():
                        continue
                return sel
        except Exception:
            continue
    return None


def has_any_detector(page, detectors):
    """True if any detector (CSS selector string or {selector, text_includes, text_excludes})
    matches a visible element on the page."""
    return bool(find_matching_detector(page, detectors))


def find_visible_locator(page, selectors, timeout=0):
    """Return (locator, selector) for the first selector with a visible element,
    or (None, None)."""
    deadline = time.monotonic() + max(0, timeout)
    while True:
        for sel in selectors:
            try:
                loc = page.locator(sel + ":visible")
                if loc.count() > 0:
                    return loc, sel
            except Exception:
                continue
        if time.monotonic() >= deadline:
            return None, None
        time.sleep(0.25)


def check_site_readiness(page, spec, primary_composer=None):
    """Return (state, detail): ready / challenge / sign_in / no_composer."""
    challenge = detect_challenge(page, spec["key"])
    if challenge:
        return "challenge", f"{challenge} Complete it in the tab, then check again."

    if has_any_detector(page, spec.get("logged_out_detectors")):
        return "sign_in", f"{spec['label']} appears signed out. Sign in, then check again."

    for role in ("link", "button"):
        try:
            signs = page.get_by_role(role, name=_SIGNED_OUT_RE)
            for i in range(min(signs.count(), 5)):
                if signs.nth(i).is_visible():
                    txt = signs.nth(i).inner_text().strip()
                    return "sign_in", f"Page shows '{txt}'. Sign in, then check again."
        except Exception:
            pass

    selectors = ([primary_composer] if primary_composer else []) + list(spec["input_selectors"])
    # Preserve order while deduplicating.
    seen = set()
    ordered = [s for s in selectors if s and not (s in seen or seen.add(s))]

    composer, _ = find_visible_locator(page, ordered, timeout=0)
    if composer is None:
        return "no_composer", "No message box found yet."
    if composer.count() > 1:
        return "no_composer", "More than one message box found."
    try:
        if not composer.first.is_editable():
            return "no_composer", "The message box isn't accepting text yet."
    except Exception:
        return "no_composer", "The message box isn't accepting text yet."
    return "ready", "Message box ready."


# ----------------------------------------------------------------------
# Adapter-based sites (driven by adapters/*.json)
# ----------------------------------------------------------------------

class AdapterSite:
    """Site adapter driven by SITE_SPECS selectors and DOM-to-Markdown capture."""

    BLIND_FAIL_FAST_S = 20.0
    ATTENTION_FAIL_FAST_S = 5.0

    def __init__(self, spec):
        self.spec = spec
        self.link = ""
        self._page_state = {}

    def _state(self, page):
        pid = id(page)
        st = self._page_state.get(pid)
        if st is None:
            st = {
                "last_sent_text": "",
                "previous_key": None,
                "stable_key": None,
                "stable_since": None,
                "last_poll_status": "",
                "saw_thinking": False,
                "blind_since": None,
            }
            self._page_state[pid] = st
        return st

    def reset_poll_tracking(self, page):
        st = self._state(page)
        st["stable_key"] = None
        st["stable_since"] = None
        st["last_poll_status"] = ""
        st["saw_thinking"] = False
        st["blind_since"] = None

    def reload_spec(self):
        fname = self.spec.get("_file")
        if not fname:
            return False
        path = ADAPTERS_DIR / fname
        if not path.is_file():
            return False
        try:
            new_spec = _load_single_spec(path)
            if not new_spec.get("response_selectors") or not new_spec.get("input_selectors"):
                return False
            cur_cmp = {k: v for k, v in self.spec.items() if k != "url_check"}
            new_cmp = {k: v for k, v in new_spec.items() if k != "url_check"}
            if new_cmp != cur_cmp:
                self.spec = new_spec
                print(f"Reloaded adapter spec: {fname}", flush=True)
                return True
        except Exception as err:
            log.warning("Failed reloading adapter %s: %s", fname, err)
        return False

    def _record_poll_status(self, page, msg):
        st = self._state(page)
        if st["last_poll_status"] != msg:
            st["last_poll_status"] = msg
            if msg:
                print(f"[{self.spec['label']}] {msg}", flush=True)

    def last_poll_status(self, page):
        return self._state(page)["last_poll_status"]

    def use(self, link):
        self.link = link

    def open(self, page, link, front=True):
        self.use(link)
        navigation = page.goto(link, wait_until="domcontentloaded", timeout=60000)
        if navigation and navigation.status >= 400:
            raise RuntimeError(f"{self.spec['label']} returned HTTP {navigation.status}.")
        if front:
            page.bring_to_front()

        combined = ", ".join(f"{sel}:visible" for sel in self.spec["input_selectors"])
        try:
            page.locator(combined).first.wait_for(state="visible", timeout=60000)
        except Exception as err:
            challenge = detect_challenge(page, self.spec["key"])
            if challenge:
                raise RuntimeError(challenge) from err
            raise RuntimeError(f"Could not find {self.spec['label']} message box.") from err

        host = (urlparse(page.url).hostname or "").lower()
        if host not in self.spec["hosts"]:
            raise RuntimeError(f"Unexpected destination: {page.url}")
        print(f"{self.spec['label']} opened: {page.url}", flush=True)

    def _thinking_selector(self, page):
        return find_matching_detector(page, self.spec.get("thinking_detectors"))

    def _is_thinking(self, page):
        return bool(self._thinking_selector(page))

    def _response_snapshot(self, page):
        tc = self.spec.get("turn_completion")
        arg = {"responseSelectors": self.spec["response_selectors"], "turnCompletion": tc} if tc else self.spec["response_selectors"]
        try:
            snap = page.evaluate(SERIALIZE_RESPONSE_JS, arg)
            if isinstance(snap, dict):
                return snap
        except Exception as err:
            log.debug("_response_snapshot failed for %s: %s", self.spec["key"], err)
        return {"count": 0, "text": ""}

    @staticmethod
    def _snapshot_key(snap):
        text = (snap or {}).get("text", "")
        if not text.strip():
            return None
        return (int(snap.get("count", 0)), len(text), text[:120], text[-120:])

    def latest(self, page):
        composer, _ = find_visible_locator(page, self.spec["input_selectors"], timeout=60)
        if composer is None:
            raise RuntimeError(f"Could not find {self.spec['label']} message box.")
        tc = self.spec.get("turn_completion")
        deadline = time.monotonic() + 60
        while True:
            thinking = self._is_thinking(page)
            snap = self._response_snapshot(page) if tc else None
            in_prog = bool(tc and snap and snap.get("state") == "in_progress")
            if not thinking and not in_prog:
                break
            if time.monotonic() >= deadline:
                raise TimeoutError(f"{self.spec['label']} is still generating a previous reply.")
            time.sleep(0.5)
        self.reset_poll_tracking(page)
        st = self._state(page)
        if tc:
            if (
                snap
                and snap.get("turnKey")
                and snap.get("state") == tc["complete_value"]
                and snap.get("copyCount", 0) >= 1
            ):
                key = snap["turnKey"]
            else:
                key = None
            st["previous_key"] = key
            return key
        key = self._snapshot_key(self._response_snapshot(page))
        st["previous_key"] = key
        return key

    def _check_destination(self, page):
        if not self.link:
            return
        current = urlparse(page.url)
        target = urlparse(self.link)
        if (
            current.scheme != "https"
            or (current.hostname or "").lower() not in self.spec["hosts"]
            or current.path.rstrip("/") != target.path.rstrip("/")
        ):
            raise RuntimeError(f"Incorrect {self.spec['label']} conversation: {page.url}")

    def _enter_quill_fallback(self, composer, text):
        composer.evaluate(
            """(el, value) => {
                el.focus();
                el.replaceChildren();
                for (const line of String(value).split('\\n')) {
                    const p = document.createElement('p');
                    p.textContent = line || '\\u00A0';
                    el.appendChild(p);
                }
                el.dispatchEvent(new Event('input', { bubbles: true }));
                el.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'insertText', data: value }));
            }""",
            text,
        )

    def send_message(self, page, message):
        """Enter `message` using the adapter's input strategy and submit."""
        strategy = self.spec["input_strategy"]
        self._check_destination(page)
        composer_loc, _ = find_visible_locator(page, self.spec["input_selectors"], timeout=60)
        if composer_loc is None:
            raise RuntimeError(f"Could not find {self.spec['label']} message box.")
        if composer_loc.count() != 1:
            raise RuntimeError(f"Could not identify a unique {self.spec['label']} composer.")
        composer = composer_loc.first

        if strategy == "fill":
            composer.fill(message)
        elif strategy == "insert":
            composer.click()
            page.keyboard.press("ControlOrMeta+a")
            page.keyboard.press("Delete")
            page.keyboard.insert_text(message)
        elif strategy == "type":
            composer.click()
            page.keyboard.press("ControlOrMeta+a")
            page.keyboard.press("Delete")
            lines = message.split("\n")
            for n, line in enumerate(lines):
                if line:
                    composer.press_sequentially(line, delay=5)
                if n < len(lines) - 1:
                    page.keyboard.press("Shift+Enter")
        elif strategy == "quill":
            composer.click()
            page.keyboard.press("ControlOrMeta+a")
            page.keyboard.press("Delete")
            page.keyboard.insert_text(message)
            try:
                current_text = composer.inner_text(timeout=1000).strip()
            except Exception as err:
                log.debug("Quill composer inner_text check failed: %s", err)
                current_text = ""
            if message.strip() and not current_text:
                self._enter_quill_fallback(composer, message)
        else:
            raise ValueError(f"Unknown entry strategy: {strategy}")

        self._state(page)["last_sent_text"] = message
        print("\nSubmitting one message...", flush=True)

        # Prefer clicking the enabled send button (like Multi-AI Chat Desktop); else Enter.
        sent = False
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            btn_loc, _ = find_visible_locator(page, self.spec["send_button_selectors"], timeout=0)
            if btn_loc is not None:
                btn = btn_loc.first
                try:
                    if btn.is_enabled():
                        btn.click(timeout=5000)
                        sent = True
                        break
                except Exception as err:
                    log.debug("Send button click failed for %s: %s", self.spec["key"], err)
            time.sleep(0.15)
        if not sent:
            composer.press("Enter")

    def _check_tab_attention(self, page):
        challenge = detect_challenge(page, self.spec["key"])
        if challenge:
            return challenge
        if has_any_detector(page, self.spec.get("logged_out_detectors")):
            return f"{self.spec['label']} appears signed out. Sign in on the tab first."
        return None

    def _note_blind_tick(self, page, st):
        now = time.monotonic()
        if st["blind_since"] is None:
            st["blind_since"] = now
            return
        blind_for = now - st["blind_since"]
        if blind_for >= self.ATTENTION_FAIL_FAST_S:
            attn = self._check_tab_attention(page)
            if attn:
                raise ReadIssue("needs_attention", attn)
        if st["saw_thinking"] and blind_for >= self.BLIND_FAIL_FAST_S:
            status = st["last_poll_status"] or "count=0 text=0"
            raise ReadIssue(
                "cant_read",
                f"{self.spec['label']} finished generating, but Switchboard couldn't read a reply ({status}). "
                "The site's DOM/selectors may have changed.",
            )

    def poll(self, page):
        st = self._state(page)
        thinking_sel = self._thinking_selector(page)
        if thinking_sel:
            st["stable_key"] = None
            st["stable_since"] = None
            st["saw_thinking"] = True
            st["blind_since"] = None
            self._record_poll_status(page, f"thinking ({thinking_sel})")
            return None

        tc = self.spec.get("turn_completion")
        snap = self._response_snapshot(page)
        if tc:
            turn_key = snap.get("turnKey")
            state = snap.get("state")
            copy_count = int(snap.get("copyCount") or 0)
            text = str(snap.get("text") or "")
            cancelled = tc.get("cancelled_value")
            if cancelled and state == cancelled and turn_key != st["previous_key"]:
                raise RuntimeError(f"{self.spec['label']} response was cancelled.")
            if not turn_key:
                st["stable_key"] = None
                st["stable_since"] = None
                self._record_poll_status(page, f"no turn element matching {tc['turn_selector']}")
                self._note_blind_tick(page, st)
                return None
            if turn_key == st["previous_key"]:
                st["stable_key"] = None
                st["stable_since"] = None
                st["blind_since"] = None
                self._record_poll_status(
                    page,
                    f"turn={turn_key} state={state} copy={copy_count} text={len(text)} (same as previous)",
                )
                return None
            if state != tc["complete_value"]:
                st["stable_key"] = None
                st["stable_since"] = None
                st["saw_thinking"] = True
                st["blind_since"] = None
                self._record_poll_status(
                    page,
                    f"turn={turn_key} state={state} copy={copy_count} text={len(text)} (waiting for {tc['complete_value']})",
                )
                return None
            if copy_count < 1:
                st["stable_key"] = None
                st["stable_since"] = None
                self._record_poll_status(
                    page,
                    f"turn={turn_key} state={state} copy={copy_count} text={len(text)} (waiting for copy button)",
                )
                self._note_blind_tick(page, st)
                return None
            if not text.strip():
                st["stable_key"] = None
                st["stable_since"] = None
                self._record_poll_status(
                    page,
                    f"turn={turn_key} state={state} copy={copy_count} text=0 (empty text)",
                )
                self._note_blind_tick(page, st)
                return None
            key = turn_key
        else:
            key = self._snapshot_key(snap)
            text = str(snap.get("text") or "")
            if key is None:
                st["stable_key"] = None
                st["stable_since"] = None
                self._record_poll_status(page, f"count={int(snap.get('count') or 0)} text=0 (empty text)")
                self._note_blind_tick(page, st)
                return None
            if key == st["previous_key"]:
                st["stable_key"] = None
                st["stable_since"] = None
                st["blind_since"] = None
                self._record_poll_status(
                    page,
                    f"count={int(snap.get('count') or 0)} text={len(text)} (same as previous)",
                )
                return None

        if st["last_sent_text"] and text.strip() == st["last_sent_text"].strip():
            st["stable_key"] = None
            st["stable_since"] = None
            st["blind_since"] = None
            self._record_poll_status(page, f"text={len(text)} (matches prompt echo)")
            return None

        st["blind_since"] = None
        st["saw_thinking"] = True
        now = time.monotonic()
        if key != st["stable_key"]:
            st["stable_key"] = key
            st["stable_since"] = now
            self._record_poll_status(page, f"stabilizing (text={len(text)})")
            return None

        if now - st["stable_since"] < self.spec["done_delay_s"]:
            self._record_poll_status(page, f"stabilizing (text={len(text)})")
            return None

        self._record_poll_status(page, f"ready (text={len(text)})")
        return key, text

    def read_new(self, context, page, previous, timeout):
        self.reset_poll_tracking(page)
        st = self._state(page)
        st["previous_key"] = previous
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            found = self.poll(page)
            if found and found[0] != previous:
                return found[1]
            time.sleep(0.4)
        detail = self.last_poll_status(page)
        raise TimeoutError(
            f"Timed out waiting for {self.spec['label']} reply."
            + (f" ({detail})" if detail else "")
        )

    def read_now(self, context, page, previous, timeout=8.0):
        """Hot-reload adapter selectors and check immediately without a long wait."""
        self.reload_spec()
        attn = self._check_tab_attention(page)
        if attn:
            raise ReadIssue("needs_attention", attn)
        thinking_sel = self._thinking_selector(page)
        if thinking_sel:
            raise ReadIssue(
                "still_working",
                f"{self.spec['label']} is still generating ({thinking_sel}). Use 'Keep waiting' to give it more time.",
            )
        self.reset_poll_tracking(page)
        st = self._state(page)
        st["previous_key"] = previous
        budget = max(float(timeout), float(self.spec.get("done_delay_s", 4.0)) + 2.5)
        deadline = time.monotonic() + budget
        while time.monotonic() < deadline:
            found = self.poll(page)
            if found and found[0] != previous:
                return found[1]
            time.sleep(0.35)
        thinking_sel = self._thinking_selector(page)
        status = self.last_poll_status(page)
        if thinking_sel or "state=in_progress" in status:
            raise ReadIssue(
                "still_working",
                f"{self.spec['label']} is still generating ({thinking_sel or status}). Use 'Keep waiting' to give it more time.",
            )
        raise ReadIssue(
            "cant_read",
            f"No readable new reply from {self.spec['label']} right now ({status or 'empty'}).",
        )

    def diagnose_read(self, page, error=None):
        """Classify a read error as still_working, cant_read, capture_failed, or needs_attention."""
        status = self.last_poll_status(page) if page is not None else ""
        if isinstance(error, ReadIssue):
            return {"reason": error.reason, "summary": str(error), "poll_status": status}
        if page is not None:
            attn = self._check_tab_attention(page)
            if attn:
                return {"reason": "needs_attention", "summary": attn, "poll_status": status}
            thinking_sel = self._thinking_selector(page)
            if thinking_sel:
                return {
                    "reason": "still_working",
                    "summary": f"{self.spec['label']} appears to still be generating ({thinking_sel}).",
                    "poll_status": status,
                }
        if any(tok in status for tok in ("thinking (", "state=in_progress", "stabilizing (")):
            return {
                "reason": "still_working",
                "summary": f"{self.spec['label']} was still generating or updating when the wait ended ({status}).",
                "poll_status": status,
            }
        if isinstance(error, TimeoutError):
            if any(tok in status for tok in ("count=0", "empty text", "no turn element", "waiting for copy button", "same as previous")):
                return {
                    "reason": "cant_read",
                    "summary": f"{self.spec['label']} is not showing a readable new reply ({status}). Check the tab or adapter selectors.",
                    "poll_status": status,
                }
            return {
                "reason": "still_working",
                "summary": f"{self.spec['label']} did not finish within the wait limit.",
                "poll_status": status,
            }
        return {
            "reason": "capture_failed",
            "summary": f"Reading {self.spec['label']} errored ({type(error).__name__ if error else 'Error'}). Check the tab or paste the reply manually.",
            "poll_status": status,
        }

    def verify(self, page, key):
        if self._is_thinking(page):
            raise RuntimeError(f"{self.spec['label']} started generating again.")
        tc = self.spec.get("turn_completion")
        snap = self._response_snapshot(page)
        if tc:
            if (
                snap.get("turnKey") != key
                or snap.get("state") != tc["complete_value"]
                or int(snap.get("copyCount") or 0) < 1
                or not str(snap.get("text") or "").strip()
            ):
                raise RuntimeError(f"{self.spec['label']} response changed or disappeared.")
        elif self._snapshot_key(snap) is None:
            raise RuntimeError(f"{self.spec['label']} response disappeared.")

    def count(self, page):
        for sel in self.spec.get("turn_selectors", []) + self.spec["response_selectors"]:
            try:
                n = page.locator(sel).count()
                if n > 0:
                    return n
            except Exception as err:
                log.debug("count selector %s failed: %s", sel, err)
                continue
        return 0

    def send_snapshot(self, page):
        """Capture turn count, last-turn signature, and latest reply state before/after sending."""
        selectors = list(self.spec.get("turn_selectors", [])) + list(self.spec["response_selectors"])
        last_turn = None
        try:
            last_turn = page.evaluate(LAST_TURN_SIG_JS, selectors)
        except Exception as err:
            log.debug("send_snapshot last_turn failed for %s: %s", self.spec["key"], err)
            last_turn = None
        snap = self._response_snapshot(page)
        return {
            "count": self.count(page),
            "reply_key": self._snapshot_key(snap),
            "reply_text": str(snap.get("text") or ""),
            "last_turn": last_turn,
        }

    def confirm_sent(self, page, before):
        """Confirm a submitted message appeared, even if DOM virtualization caps turn count."""
        if not isinstance(before, dict):
            return self.count(page) > before
        if self._is_thinking(page):
            return True
        now = self.send_snapshot(page)
        if now["count"] > before.get("count", 0):
            return True
        if (before.get("last_turn") is not None and now.get("last_turn") is not None
                and now.get("last_turn") != before.get("last_turn")):
            return True
        if now.get("reply_key") is not None and now.get("reply_key") != before.get("reply_key"):
            return True
        if now.get("reply_text") and now.get("reply_text") != before.get("reply_text"):
            return True
        return False

    def readiness(self, page):
        return check_site_readiness(page, self.spec)

    def is_ready_for_reuse(self, page, link):
        """Return True if an already-open tab is idle, unchallenged, on the right host, with an input box."""
        if hasattr(page, "is_closed") and page.is_closed():
            return False
        host = (urlparse(getattr(page, "url", "") or "").hostname or "").lower()
        if host not in self.spec["hosts"]:
            return False
        if detect_challenge(page, self.spec["key"]):
            return False
        if self._is_thinking(page):
            return False
        if self.spec.get("turn_completion"):
            snap = self._response_snapshot(page)
            if snap.get("state") == "in_progress":
                return False
        composer, _ = find_visible_locator(page, self.spec["input_selectors"], timeout=2.0)
        return composer is not None


class SiteRouter:
    """Routes a base site key (e.g. 'chatgpt') between its primary adapter
    and any variant adapters (e.g. 'chatgpt-work') based on the live page DOM."""

    def __init__(self, primary, variants):
        self.primary = primary
        self.variants = list(variants)
        self._page_map = {}
        self._last_adapter = primary
        self._hydration_timeout = 5.0
        self.link = ""

    def use(self, link):
        self.link = link
        self.primary.use(link)
        for v in self.variants:
            v.use(link)

    @staticmethod
    def _safe_count(page, selector):
        try:
            return page.locator(selector).count()
        except Exception:
            return 0

    def _primary_composer(self):
        comp = getattr(getattr(self.primary, "send", None), "COMPOSER", None)
        if comp:
            return comp
        sels = self.primary.spec.get("input_selectors", [])
        return sels[0] if sels else None

    def _wait_hydrated(self, page, timeout=None):
        limit = self._hydration_timeout if timeout is None else timeout
        deadline = time.monotonic() + max(0.0, limit)
        primary_comp = self._primary_composer()
        turn_sels = self.primary.spec.get("turn_selectors", [])
        while True:
            for v in self.variants:
                if has_any_detector(page, v.spec.get("detect_selectors")):
                    return
            if primary_comp and has_any_detector(page, [primary_comp]):
                if not turn_sels or any(self._safe_count(page, s) > 0 for s in turn_sels):
                    return
            if time.monotonic() >= deadline:
                return
            time.sleep(0.25)

    def _select(self, page):
        pid = id(page)
        for v in self.variants:
            if has_any_detector(page, v.spec.get("detect_selectors")):
                if self._page_map.get(pid) is not v:
                    self._page_map[pid] = v
                    print(f"Detected {v.spec['label']} layout.", flush=True)
                v.use(self.link)
                self._last_adapter = v
                return v

        prev = self._page_map.get(pid)
        primary_comp = self._primary_composer()
        if prev in self.variants and not (primary_comp and has_any_detector(page, [primary_comp])):
            prev.use(self.link)
            self._last_adapter = prev
            return prev

        self._page_map[pid] = self.primary
        self.primary.use(self.link)
        self._last_adapter = self.primary
        return self.primary

    def open(self, page, link, front=True):
        self.use(link)
        navigation = page.goto(link, wait_until="domcontentloaded", timeout=60000)
        if navigation and navigation.status >= 400:
            raise RuntimeError(f"{self.primary.spec['label']} returned HTTP {navigation.status}.")
        if front:
            page.bring_to_front()

        selectors = []
        primary_comp = self._primary_composer()
        if primary_comp:
            selectors.append(primary_comp)
        selectors.extend(self.primary.spec.get("input_selectors", []))
        for v in self.variants:
            selectors.extend(v.spec.get("input_selectors", []))
        seen = set()
        ordered = [s for s in selectors if s and not (s in seen or seen.add(s))]
        combined = ", ".join(f"{s}:visible" for s in ordered)
        try:
            page.locator(combined).first.wait_for(state="visible", timeout=60000)
        except Exception as err:
            challenge = detect_challenge(page, self.primary.spec["key"])
            if challenge:
                raise RuntimeError(challenge) from err
            raise RuntimeError(f"Could not find {self.primary.spec['label']} message box.") from err

        allowed_hosts = set(self.primary.spec["hosts"])
        for v in self.variants:
            allowed_hosts.update(v.spec["hosts"])
        host = (urlparse(page.url).hostname or "").lower()
        if host not in allowed_hosts:
            raise RuntimeError(f"Unexpected destination: {page.url}")

        self._wait_hydrated(page)
        adapter = self._select(page)
        print(f"{adapter.spec['label']} opened: {page.url}", flush=True)

    def latest(self, page):
        if self._page_map.get(id(page)) not in self.variants:
            self._wait_hydrated(page)
        return self._select(page).latest(page)

    def send_message(self, page, message):
        return self._select(page).send_message(page, message)

    def read_new(self, context, page, previous, timeout):
        return self._select(page).read_new(context, page, previous, timeout)

    def poll(self, page):
        return self._select(page).poll(page)

    def verify(self, page, key):
        return self._select(page).verify(page, key)

    def count(self, page):
        return self._select(page).count(page)

    def send_snapshot(self, page):
        sel = self._select(page)
        return sel.send_snapshot(page) if hasattr(sel, "send_snapshot") else sel.count(page)

    def confirm_sent(self, page, before):
        sel = self._select(page)
        if hasattr(sel, "confirm_sent"):
            return sel.confirm_sent(page, before)
        return sel.count(page) > before

    def readiness(self, page):
        return self._select(page).readiness(page)

    def is_ready_for_reuse(self, page, link):
        sel = self._select(page)
        if hasattr(sel, "is_ready_for_reuse"):
            return sel.is_ready_for_reuse(page, link)
        return False

    def last_poll_status(self, page):
        sel = self._select(page)
        return sel.last_poll_status(page) if hasattr(sel, "last_poll_status") else ""

    def reload_spec(self):
        changed = bool(self.primary.reload_spec())
        for v in self.variants:
            if v.reload_spec():
                changed = True
        return changed

    def reset_poll_tracking(self, page):
        sel = self._select(page)
        if hasattr(sel, "reset_poll_tracking"):
            sel.reset_poll_tracking(page)

    def read_now(self, context, page, previous, timeout=8.0):
        sel = self._select(page)
        if hasattr(sel, "read_now"):
            return sel.read_now(context, page, previous, timeout=timeout)
        return sel.read_new(context, page, previous, timeout)

    def diagnose_read(self, page, error=None):
        sel = self._select(page)
        if hasattr(sel, "diagnose_read"):
            return sel.diagnose_read(page, error)
        return {"reason": "capture_failed", "summary": str(error or ""), "poll_status": ""}


def load_sites(test_mode, fake_site_factory):
    """Return {site_key: site_adapter}."""
    if test_mode:
        return {"test": fake_site_factory()}

    sites = {}
    for key, spec in SITE_SPECS.items():
        primary = AdapterSite(spec)
        variants = [AdapterSite(v) for v in VARIANT_SPECS.get(key, [])]
        sites[key] = SiteRouter(primary, variants) if variants else primary
    return sites
