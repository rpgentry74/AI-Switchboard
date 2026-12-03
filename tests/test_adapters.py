"""Tests for adapter specs, URL routing rules, and send confirmation snapshots."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))
sys.path.insert(0, str(BASE_DIR / "tools"))

import check_adapters
import relay_engine
import sites


class _StubLocator:
    def __init__(self, n):
        self._n = n

    def count(self):
        return self._n

    def nth(self, _idx):
        return self

    def is_visible(self):
        return self._n > 0


class _StubPage:
    """Minimal page stub for AdapterSite snapshot and SiteRouter tests."""

    def __init__(
        self,
        counts=None,
        last_turn="turn-1",
        reply_text="reply-1",
        thinking=False,
        turn_key="turn-1",
        state="complete",
        copy_count=1,
        url="",
        composer_visible=False,
    ):
        self.counts = dict(counts or {})
        self.last_turn = last_turn
        self.reply_text = reply_text
        self.thinking = thinking
        self.turn_key = turn_key
        self.state = state
        self.copy_count = copy_count
        self.url = url
        self.composer_visible = composer_visible
        self.variant_match = False

    def is_closed(self):
        return False

    def locator(self, selector):
        low = selector.lower()
        if any(k in low for k in ("stop", "streaming", "turnstatus", "loading", "progress", "busy", "thinking")):
            return _StubLocator(1 if self.thinking else 0)
        if ":visible" in low and self.composer_visible:
            return _StubLocator(1)
        if selector in self.counts:
            return _StubLocator(self.counts[selector])
        if self.variant_match and "variant" in selector:
            return _StubLocator(1)
        return _StubLocator(self.counts.get("*", 0))

    def evaluate(self, script, arg=None):
        if "return lastTurnSignature(" in script:
            return self.last_turn
        if "return serializeResponse(" in script:
            return {
                "count": self.counts.get("*", 1),
                "text": self.reply_text,
                "turnKey": self.turn_key,
                "state": self.state,
                "copyCount": self.copy_count,
            }
        if "return checkChallenge(" in script:
            return None
        return None


class AdapterValidationTests(unittest.TestCase):
    def test_validate_adapters_passes_all_and_grok_not_proven(self):
        specs, errors = check_adapters.validate_adapters()
        self.assertEqual(errors, [])
        by_key = {s["key"]: s for s in specs}
        for key in ("chatgpt", "claude", "gemini", "grok", "meta"):
            self.assertIn(key, by_key)
        self.assertFalse(by_key["grok"].get("proven", False))

    def test_site_for_valid_invalid_and_test_urls(self):
        valid_urls = {
            "chatgpt": [
                "https://chatgpt.com/c/abc-123",
                "https://chat.openai.com/c/xyz",
            ],
            "grok": [
                "https://grok.com/c/abc-123",
                "https://grok.com/chat/abc-123",
            ],
            "claude": [
                "https://claude.ai/chat/550e8400-e29b-41d4-a716-446655440000",
            ],
            "gemini": [
                "https://gemini.google.com/app/abc123",
                "https://gemini.google.com/u/1/app/abc123",
                "https://gemini.google.com/gem/my-gem/abc123",
            ],
            "meta": [
                "https://www.meta.ai/c/12345",
                "https://meta.ai/prompt/abc",
            ],
        }
        for key, urls in valid_urls.items():
            for u in urls:
                self.assertEqual(sites.site_for(u), key, f"Expected {key} for {u}")

        invalid_urls = [
            "",
            "http://chatgpt.com/c/abc",
            "https://chatgpt.com/",
            "https://grok.com/",
            "https://claude.ai/chats",
            "https://gemini.google.com/app",
            "https://www.meta.ai/",
            "https://example.com/c/123",
        ]
        for u in invalid_urls:
            self.assertIsNone(sites.site_for(u), f"Expected None for {u}")

        self.assertEqual(sites.site_for("anything-at-all", test_mode=True), "test")

    def test_adapter_url_rules_match_site_for(self):
        rules = sites.adapter_url_rules()
        by_key = {r["key"]: r for r in rules}
        self.assertEqual(set(by_key.keys()), {"chatgpt", "claude", "gemini", "grok", "meta"})
        for key, rule in by_key.items():
            self.assertTrue(rule["label"])
            self.assertTrue(rule["hosts"])
            self.assertTrue(rule["url_patterns"])
            self.assertEqual(sites.site_for(rule["example"]), key)


class AdapterSnapshotTests(unittest.TestCase):
    def setUp(self):
        loaded = sites.load_sites(False, None)
        self.chatgpt = loaded["chatgpt"]
        self.base_spec = sites.SITE_SPECS["claude"]
        self.adapter = sites.AdapterSite(self.base_spec)

    def test_confirm_sent_count_increased(self):
        page = _StubPage(counts={"*": 2}, last_turn="sig-a", reply_text="r1")
        before = self.adapter.send_snapshot(page)
        page.counts["*"] = 3
        page.last_turn = "sig-b"
        self.assertTrue(self.adapter.confirm_sent(page, before))

    def test_confirm_sent_virtualized_dom_flat_count_changed_signature(self):
        page = _StubPage(counts={"*": 10}, last_turn="msg-10", reply_text="r10")
        before = self.adapter.send_snapshot(page)
        # Count capped at 10 by virtualization, but newest turn signature changed.
        page.last_turn = "msg-11"
        self.assertTrue(self.adapter.confirm_sent(page, before))

    def test_confirm_sent_unchanged_returns_false(self):
        page = _StubPage(counts={"*": 2}, last_turn="msg-2", reply_text="r2")
        before = self.adapter.send_snapshot(page)
        self.assertFalse(self.adapter.confirm_sent(page, before))

    def test_site_router_forwards_snapshot_and_confirm_sent(self):
        page = _StubPage(counts={"*": 2}, last_turn="sig-1", reply_text="hi")
        snap = self.chatgpt.send_snapshot(page)
        self.assertIsInstance(snap, dict)
        self.assertFalse(self.chatgpt.confirm_sent(page, snap))
        page.last_turn = "sig-2"
        self.assertTrue(self.chatgpt.confirm_sent(page, snap))

    def test_adapter_interface_parity(self):
        required = (
            "use", "open", "latest", "send_message", "read_new", "read_now",
            "poll", "verify", "count", "send_snapshot", "confirm_sent",
            "readiness", "last_poll_status", "reload_spec",
            "reset_poll_tracking", "diagnose_read",
        )
        loaded = sites.load_sites(False, None)
        for key, site in loaded.items():
            for method in required:
                self.assertTrue(callable(getattr(site, method, None)), f"{key} missing {method}")
        for method in required:
            self.assertTrue(callable(getattr(self.adapter, method, None)), f"AdapterSite missing {method}")

    def test_verify_standard_and_turn_completion_adapters(self):
        # Standard adapter (Claude: no turn_completion)
        claude_page = _StubPage(reply_text="Hello world", thinking=False)
        self.adapter.verify(claude_page, "Hello world")

        claude_page.thinking = True
        with self.assertRaisesRegex(RuntimeError, "started generating again"):
            self.adapter.verify(claude_page, "Hello world")

        claude_page.thinking = False
        claude_page.reply_text = "   "
        with self.assertRaisesRegex(RuntimeError, "response disappeared"):
            self.adapter.verify(claude_page, "Hello world")

        # Turn-completion adapter (ChatGPT)
        chatgpt_primary = sites.AdapterSite(sites.SITE_SPECS["chatgpt"])
        cg_page = _StubPage(reply_text="Answer text", turn_key="turn-2", state="complete", copy_count=1)
        chatgpt_primary.verify(cg_page, "turn-2")

        cg_page.turn_key = "turn-3"
        with self.assertRaisesRegex(RuntimeError, "changed or disappeared"):
            chatgpt_primary.verify(cg_page, "turn-2")

        cg_page.turn_key = "turn-2"
        cg_page.state = "streaming"
        with self.assertRaisesRegex(RuntimeError, "changed or disappeared"):
            chatgpt_primary.verify(cg_page, "turn-2")

    def test_wait_loop_exercises_adapter_site_poll_and_verify(self):
        adapter = sites.AdapterSite(sites.SITE_SPECS["chatgpt"])
        page = _StubPage(reply_text="Ready ChatGPT reply", turn_key="turn-2", state="complete", copy_count=1)
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run_adapter"
            run_dir.mkdir()
            (run_dir / "settings.json").write_text(json.dumps({
                "test_mode": False,
                "rounds_total": 1,
                "prompt": "Hello",
                "positions": [
                    {"link": "https://chatgpt.com/c/abc", "timeout": 60},
                    {"link": "https://grok.com/c/def", "timeout": 60},
                ],
            }), encoding="utf-8")
            r = relay_engine.Run(run_dir)
            with mock.patch.object(adapter, "poll", return_value=("turn-2", "Ready ChatGPT reply")):
                got = relay_engine.wait_loop(
                    r, r.settings, adapter, page, "turn-1", 10,
                    {"round": 1, "position": 0}, "First (ChatGPT)",
                )
        self.assertEqual(got, "Ready ChatGPT reply")

    def test_is_ready_for_reuse_rejects_thinking_and_in_progress_tabs(self):
        # Claude (no turn_completion): ready when idle, rejected when thinking=True
        claude_page = _StubPage(
            url="https://claude.ai/chat/123",
            thinking=False,
            composer_visible=True,
        )
        self.assertTrue(self.adapter.is_ready_for_reuse(claude_page, "https://claude.ai/chat/123"))

        claude_page.thinking = True
        self.assertFalse(self.adapter.is_ready_for_reuse(claude_page, "https://claude.ai/chat/123"))

        # ChatGPT (turn_completion): rejected when snapshot state == "in_progress"
        cg_adapter = sites.AdapterSite(sites.SITE_SPECS["chatgpt"])
        cg_page = _StubPage(
            url="https://chatgpt.com/c/abc",
            thinking=False,
            state="complete",
            composer_visible=True,
        )
        self.assertTrue(cg_adapter.is_ready_for_reuse(cg_page, "https://chatgpt.com/c/abc"))

        cg_page.state = "in_progress"
        self.assertFalse(cg_adapter.is_ready_for_reuse(cg_page, "https://chatgpt.com/c/abc"))


if __name__ == "__main__":
    unittest.main()
