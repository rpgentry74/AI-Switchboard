"""Fake AI browser/site implementation for Test mode and automated engine tests."""

import re
import time
from contextlib import contextmanager


class FakePage:
    """In-memory stand-in for a Playwright Page in test mode."""

    def __init__(self, link=""):
        self.link = link
        self.replies = 0
        self.turns = 0
        self.last_message = ""
        self.sent_at = None
        self.once = set()

    def bring_to_front(self):
        pass

    def close(self):
        pass

    def trigger(self, tag):
        """Return True the first time a `[[tag]]` marker is seen on this page."""
        if f"[[{tag}]]" in self.last_message and tag not in self.once:
            self.once.add(tag)
            return True
        return False


class FakeContext:
    """In-memory stand-in for a Playwright BrowserContext in test mode."""

    def new_page(self):
        return FakePage()


@contextmanager
def fake_browser(link):
    print(f"[test] Opening: {link}", flush=True)
    yield FakeContext(), FakePage(link)
    print("[test] Browser closed.", flush=True)


class FakeSite:
    """Echoes what it receives. Markers in a message simulate problems once:
    [[fail-send]] [[fail-read]] [[slow]] (8 s reply) [[no-confirm]].
    A link containing 'not-ready' fails the readiness check once."""

    uses_clipboard = False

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

    def poll(self, page):
        time.sleep(0.25)
        if self._ready(page):
            if page.trigger("fail-read"):
                raise TimeoutError("Simulated read failure.")
            self._finish(page)
            return page.replies, self._reply_text(page)
        return None

    def verify(self, page, key):
        if page.replies != key:
            raise RuntimeError("Latest turn changed while reading.")

    def count(self, page):
        return page.turns

    def readiness(self, page):
        if "not-ready" in page.link and "not-ready" not in page.once:
            page.once.add("not-ready")
            return "sign_in", "Simulated: page shows 'Sign in'."
        return "ready", "Message box ready."

    def reset_poll_tracking(self, page):
        pass

    def last_poll_status(self, page):
        return ""

    def reload_spec(self):
        return False

    def read_now(self, context, page, previous, timeout=8.0):
        return self.read_new(context, page, previous, timeout=min(timeout, 3.0))

    def diagnose_read(self, page, error=None):
        return {
            "reason": "still_working",
            "summary": str(error or "Simulated read failure."),
            "poll_status": "",
        }
