"""Tests for persistent Patchright worker tab reuse and persistent engine runs."""

import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

if "patchright" not in sys.modules:
    _patchright = types.ModuleType("patchright")
    _sync_api = types.ModuleType("patchright.sync_api")
    _sync_api.sync_playwright = None
    _patchright.sync_api = _sync_api
    sys.modules["patchright"] = _patchright
    sys.modules["patchright.sync_api"] = _sync_api

import browser_worker
import relay_engine


class _FakeWorkerPage:
    def __init__(self, url="about:blank", order_log=None):
        self.url = url
        self.closed = False
        self.brought_to_front = 0
        self.order_log = order_log if order_log is not None else []

    def is_closed(self):
        return self.closed

    def bring_to_front(self):
        self.brought_to_front += 1

    def wait_for_timeout(self, _ms):
        if self.closed:
            raise RuntimeError("Page closed")

    def close(self):
        self.order_log.append(("close", self.url))
        self.closed = True


class _FakeWorkerContext:
    def __init__(self, initial_pages=None):
        self.order_log = []
        self.pages = list(initial_pages or [])

    def on(self, _ev, _fn):
        pass

    def new_page(self):
        p = _FakeWorkerPage("about:blank", order_log=self.order_log)
        self.order_log.append(("new_page", p))
        self.pages.append(p)
        return p


class _StubSite:
    def __init__(self, key, label, ready=True):
        self.spec = {"key": key, "label": label}
        self.ready = ready
        self.used = []
        self.opened = []
        self.calls = 0

    def use(self, link):
        self.used.append(link)

    def is_ready_for_reuse(self, page, link):
        return self.ready

    def open(self, page, link, front=True):
        if page.order_log is not None:
            page.order_log.append(("open", link))
        page.url = link
        self.opened.append(link)

    def latest(self, _page):
        return self.calls

    def send_snapshot(self, _page):
        return {"count": self.calls}

    def send_message(self, _page, _message):
        self.calls += 1

    def confirm_sent(self, _page, _before):
        return True

    def reset_poll_tracking(self, _page):
        pass

    def poll(self, _page):
        return self.calls, f"Reply #{self.calls} from {self.spec['label']}"

    def verify(self, _page, _key):
        pass


class CanonicalUrlTests(unittest.TestCase):
    def test_canonical_conversation_url_strips_www_query_fragment_and_slash(self):
        a = browser_worker.canonical_conversation_url("https://www.grok.com/c/abc-123/?rid=99#top")
        b = browser_worker.canonical_conversation_url("https://grok.com/c/abc-123")
        self.assertEqual(a, ("https", "grok.com", "/c/abc-123"))
        self.assertEqual(a, b)
        self.assertIsNone(browser_worker.canonical_conversation_url(""))


class PersistentSessionTests(unittest.TestCase):
    def test_acquire_pages_reuses_ready_reloads_unready_and_leaves_manual_tabs(self):
        manual_tab = _FakeWorkerPage("https://example.com/notes")
        stale_relay_tab = _FakeWorkerPage("https://claude.ai/chat/old-chat")
        reusable_cg = _FakeWorkerPage("https://chatgpt.com/c/chat-1?foo=bar")
        unready_grok = _FakeWorkerPage("https://grok.com/c/grok-1?rid=1")

        ctx = _FakeWorkerContext([manual_tab, stale_relay_tab, reusable_cg, unready_grok])
        for p in ctx.pages:
            p.order_log = ctx.order_log

        session = browser_worker.PersistentSession(ctx, virtual_display=":101", virtual_backend="xvfb")
        # Previous run owned stale_relay_tab + reusable_cg
        session.relay_pages = [stale_relay_tab, reusable_cg]

        sites = {
            "chatgpt": _StubSite("chatgpt", "ChatGPT", ready=True),
            "grok": _StubSite("grok", "Grok", ready=False),
            "claude": _StubSite("claude", "Claude", ready=True),
        }

        # Run 1 asks for ready chatgpt + unready grok + new claude
        pages = session.acquire_pages(
            [
                "https://chatgpt.com/c/chat-1",
                "https://grok.com/c/grok-1",
                "https://claude.ai/chat/new-chat",
            ],
            sites,
            ["chatgpt", "grok", "claude"],
        )

        self.assertIs(pages[0], reusable_cg)
        self.assertEqual(sites["chatgpt"].opened, [])  # Reused without reload
        self.assertIs(pages[1], unready_grok)
        self.assertEqual(sites["grok"].opened, ["https://grok.com/c/grok-1"])  # Reloaded when not ready
        self.assertEqual(sites["claude"].opened, ["https://claude.ai/chat/new-chat"])  # New tab opened

        # New page was opened BEFORE stale previous relay tab was closed, and manual tab stayed open.
        self.assertTrue(stale_relay_tab.closed)
        self.assertFalse(manual_tab.closed)
        new_idx = next(i for i, item in enumerate(ctx.order_log) if item[0] == "new_page")
        close_idx = next(i for i, item in enumerate(ctx.order_log) if item == ("close", "https://claude.ai/chat/old-chat"))
        self.assertLess(new_idx, close_idx)

    def test_persistent_run_leaves_tabs_open_and_sets_browser_open_true(self):
        ctx = _FakeWorkerContext([_FakeWorkerPage("about:blank")])
        session = browser_worker.PersistentSession(ctx, virtual_display=":101", virtual_backend="xvfb")
        fake_sites = {
            "chatgpt": _StubSite("chatgpt", "ChatGPT", ready=True),
            "grok": _StubSite("grok", "Grok", ready=True),
        }

        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run_persist"
            run_dir.mkdir()
            (run_dir / "settings.json").write_text(json.dumps({
                "test_mode": False,
                "rounds_total": 1,
                "prompt": "Hello persistent Chrome",
                "positions": [
                    {"link": "https://chatgpt.com/c/one", "timeout": 60},
                    {"link": "https://grok.com/c/two", "timeout": 60},
                ],
                "browser": {"browser": "launch", "virtual_display": True},
            }), encoding="utf-8")

            with mock.patch.object(relay_engine, "load_sites", return_value=fake_sites):
                rc = relay_engine.run(run_dir, persistent_session=session)

            self.assertEqual(rc, 0)
            status = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))
            self.assertEqual(status["state"], "finished")
            self.assertTrue(status["browser_open"])
            self.assertEqual(status["virtual_display"], ":101")
            self.assertEqual(len(session.relay_pages), 2)
            self.assertTrue(all(not p.is_closed() for p in session.relay_pages))


if __name__ == "__main__":
    unittest.main()
