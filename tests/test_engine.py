"""Tests for relay_engine settings, formatting, end-to-end test runs, and recovery."""

import io
import json
import sys
import tempfile
import threading
import time
import types
import unittest
from contextlib import contextmanager, redirect_stdout
from pathlib import Path
from unittest import mock

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

import fake_site
import relay_engine


def _write_run_settings(run_dir, **overrides):
    data = {
        "test_mode": True,
        "rounds_total": 2,
        "name": "Unit Test Run",
        "pause_every_turn": False,
        "prompt": "Hello from test",
        "positions": [
            {"link": "https://chatgpt.com/c/test-1", "note": "Keep brief.", "timeout": 120},
            {"link": "https://claude.ai/chat/test-2", "note": "Reply clearly.", "timeout": 120},
        ],
    }
    data.update(overrides)
    (Path(run_dir) / "settings.json").write_text(json.dumps(data), encoding="utf-8")
    return data


def _send_commands(run_dir, commands, interval=0.05):
    """Background helper writing control.json sequentially as each prior command is consumed."""
    control = Path(run_dir) / "control.json"
    for cmd in commands:
        deadline = time.monotonic() + 5.0
        while control.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        time.sleep(interval)
        control.write_text(json.dumps(cmd), encoding="utf-8")


class EngineConfigTests(unittest.TestCase):
    def test_normalize_backwards_compat_and_ignores_retired_browser_keys(self):
        legacy = {
            "rounds": 3,
            "prompt": "Start",
            "positions": [
                {"link": "https://chatgpt.com/c/one"},
                {"link": "https://grok.com/c/two"},
            ],
            "browser": {
                "browser": "launch",
                "confirm_send": True,
                "readiness": False,
                "virtual_display": True,
                "enter": "paste",
                "read": "inpage",
                "activity": True,
                "mark_turns": True,
                "proven": "always",
                "clipboard": True,
            },
        }
        norm = relay_engine.normalize(legacy)
        # Legacy "rounds" meant extra rounds after round 0 (rounds + 1 = rounds_total).
        self.assertEqual(norm["rounds_total"], 4)
        self.assertEqual(norm["positions"][0]["link"], "https://chatgpt.com/c/one")
        self.assertEqual(norm["positions"][1]["link"], "https://grok.com/c/two")
        self.assertEqual(set(norm["browser"].keys()), {"browser", "confirm_send", "readiness", "virtual_display"})
        self.assertEqual(norm["browser"]["browser"], "launch")
        self.assertTrue(norm["browser"]["confirm_send"])
        self.assertFalse(norm["browser"]["readiness"])
        self.assertTrue(norm["browser"]["virtual_display"])

    def test_validate_catches_errors_and_accepts_test_mode(self):
        bad = relay_engine.normalize({"prompt": "", "test_mode": False})
        problems = relay_engine.validate(bad)
        self.assertGreaterEqual(len(problems), 2)

        ok = relay_engine.normalize({
            "test_mode": True,
            "prompt": "Go",
            "positions": [
                {"link": "a", "timeout": 120},
                {"link": "b", "timeout": 120},
            ],
        })
        self.assertEqual(relay_engine.validate(ok), [])

    def test_handoff_message_and_stop_phrase(self):
        s = relay_engine.normalize({
            "test_mode": True,
            "prompt": "Start",
            "positions": [{"link": "a"}, {"link": "b"}],
        })
        msg = relay_engine.handoff_message(
            s, "From {from} to {to} (round {round}/{rounds_total}): Check edge cases.", "Model answer", 1, 0, 1
        )
        self.assertIn("From First (Test) to Second (Test) (round 1/1): Check edge cases.", msg)
        self.assertIn("Model answer", msg)

        self.assertTrue(relay_engine.matches_stop_phrase("Summary\nDONE\n", "DONE", line_only=True))
        self.assertFalse(relay_engine.matches_stop_phrase("Not DONE yet.", "DONE", line_only=True))
        self.assertTrue(relay_engine.matches_stop_phrase("Not DONE yet.", "DONE", line_only=False))


class EngineRunAndRecoveryTests(unittest.TestCase):
    def test_end_to_end_two_round_test_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run1"
            run_dir.mkdir()
            _write_run_settings(run_dir, rounds_total=2)
            with mock.patch.object(fake_site.FakeSite, "_delay", return_value=0.02):
                relay_engine.run(run_dir)

            status = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))
            self.assertEqual(status["state"], "finished")
            self.assertTrue((run_dir / "transcript.md").is_file())
            self.assertTrue((run_dir / "events.jsonl").is_file())
            transcript = (run_dir / "transcript.md").read_text(encoding="utf-8")
            self.assertIn("Round 1", transcript)
            self.assertIn("Round 2", transcript)
            code_files = list((run_dir / "code").glob("*"))
            self.assertTrue(code_files, "Expected extracted code blocks in code/")

    def test_maybe_pause_show_tab_and_resume_with_edited_message(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run_pause"
            run_dir.mkdir()
            _write_run_settings(run_dir, pause_every_turn=True)
            r = relay_engine.Run(run_dir)
            page = fake_site.FakePage("https://chatgpt.com/c/test")
            t = threading.Thread(
                target=_send_commands,
                args=(run_dir, [{"cmd": "show_tab"}, {"cmd": "resume", "message": "Edited prompt"}]),
                daemon=True,
            )
            t.start()
            returned = relay_engine.maybe_pause(r, r.settings, "Original prompt", None, 1, None, 0, page=page)
            t.join(timeout=3.0)
            self.assertEqual(returned, "Edited prompt")

    def test_send_with_choices_fail_send_resend_and_was_sent(self):
        with tempfile.TemporaryDirectory() as tmp:
            for choice in ("resend", "was_sent"):
                run_dir = Path(tmp) / f"run_{choice}"
                run_dir.mkdir()
                _write_run_settings(run_dir)
                r = relay_engine.Run(run_dir)
                site = fake_site.FakeSite()
                page = fake_site.FakePage("https://chatgpt.com/c/test")
                base = {"round": 1, "position": 0}
                t = threading.Thread(
                    target=_send_commands,
                    args=(run_dir, [{"cmd": choice}]),
                    daemon=True,
                )
                t.start()
                relay_engine.send_with_choices(
                    r, r.settings, site, page.link, page, "Hello [[fail-send]]", base, "First (Test)", "opening", 0
                )
                t.join(timeout=3.0)
                events = (run_dir / "events.jsonl").read_text(encoding="utf-8")
                self.assertIn(f'"choice": "{choice}"', events)
                self.assertIn('"type": "sent"', events)

    def test_wait_loop_and_read_failure_paste_reply_and_skip(self):
        with tempfile.TemporaryDirectory() as tmp:
            # 1) wait_loop surfaces [[fail-read]], then read_failure handles paste_reply
            run_paste = Path(tmp) / "run_paste"
            run_paste.mkdir()
            _write_run_settings(run_paste)
            r = relay_engine.Run(run_paste)
            site = fake_site.FakeSite()
            page = fake_site.FakePage("https://chatgpt.com/c/test")
            with mock.patch.object(fake_site.FakeSite, "_delay", return_value=0.01):
                site.send_message(page, "Prompt [[fail-read]]")
                page.sent_at = time.monotonic() - 1.0
                with self.assertRaises(TimeoutError):
                    relay_engine.wait_loop(r, r.settings, site, page, 0, 5, {"round": 1, "position": 0}, "First (Test)")

            t = threading.Thread(
                target=_send_commands,
                args=(run_paste, [{"cmd": "paste_reply", "message": "Pasted reply body"}]),
                daemon=True,
            )
            t.start()
            choice = relay_engine.read_failure(
                r, site, page, TimeoutError("Simulated read failure."),
                {"round": 1, "position": 0}, "First (Test)", "after sending", 120
            )
            t.join(timeout=3.0)
            self.assertEqual(choice, {"action": "paste_reply", "text": "Pasted reply body"})

            # 2) skip path via read_failure
            run_skip = Path(tmp) / "run_skip"
            run_skip.mkdir()
            _write_run_settings(run_skip)
            r2 = relay_engine.Run(run_skip)
            t2 = threading.Thread(
                target=_send_commands,
                args=(run_skip, [{"cmd": "skip"}]),
                daemon=True,
            )
            t2.start()
            with self.assertRaises(relay_engine.SkipTurn):
                relay_engine.read_failure(
                    r2, site, page, TimeoutError("Simulated read failure."),
                    {"round": 1, "position": 0}, "First (Test)", "while waiting", 120
                )
            t2.join(timeout=3.0)

    def test_virtual_display_defaults_to_xvfb_availability(self):
        with mock.patch.object(relay_engine.shutil, "which", return_value="/usr/bin/Xvfb"):
            self.assertTrue(relay_engine.normalize({})["browser"]["virtual_display"])
            self.assertFalse(relay_engine.normalize({"browser": {"virtual_display": False}})["browser"]["virtual_display"])
        with mock.patch.object(relay_engine.shutil, "which", return_value=None):
            self.assertFalse(relay_engine.normalize({})["browser"]["virtual_display"])

    def test_open_browser_for_falls_back_when_xvfb_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run_fallback"
            run_dir.mkdir()
            _write_run_settings(run_dir, test_mode=False, browser={"browser": "launch", "virtual_display": True})
            r = relay_engine.Run(run_dir)
            s = r.settings

            calls = []

            @contextmanager
            def fake_open_browser(conv, front=True, window_size=None):
                calls.append((conv, front, window_size))
                yield "ctx", "page"

            fake_browser_mod = types.ModuleType("browser")
            fake_browser_mod.open_browser = fake_open_browser
            fake_bo_mod = types.ModuleType("browser_options")
            fake_bo_mod.virtual_display = mock.Mock()

            buf = io.StringIO()
            with mock.patch.object(relay_engine.shutil, "which", return_value=None), \
                 mock.patch.dict(sys.modules, {"browser": fake_browser_mod, "browser_options": fake_bo_mod}), \
                 redirect_stdout(buf):
                with relay_engine.open_browser_for(s, "https://chatgpt.com/c/test-1", r) as (ctx, pg, shared):
                    self.assertEqual((ctx, pg, shared), ("ctx", "page", False))

            self.assertEqual(calls, [("https://chatgpt.com/c/test-1", True, None)])
            fake_bo_mod.virtual_display.assert_not_called()
            self.assertIn("falling back to normal Chrome", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
