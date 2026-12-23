"""Tests for relay_server endpoints/capabilities, browser window sizing, and relay_ui.html checks."""

import json
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from contextlib import contextmanager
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

import browser
import relay_server
import sites


class _FakeWorkerStdout:
    """Blocks after emitting the ready JSON line until released on shutdown/tearDown."""

    def __init__(self, first_line, release_ev):
        self._lines = [first_line]
        self._ev = release_ev

    def readline(self):
        if self._lines:
            return self._lines.pop(0)
        self._ev.wait(timeout=5.0)
        return ""


def _make_fake_worker_proc(virtual_display=":101", virtual_backend="xvfb", use_connect=False):
    release_ev = threading.Event()
    proc = mock.Mock()
    proc.pid = 424242
    proc.poll.side_effect = lambda: 0 if release_ev.is_set() else None
    proc.stdin = mock.Mock()
    proc.stdin.closed = False
    proc.stdin.write = mock.Mock()
    proc.stdin.flush = mock.Mock()
    proc.stdin.close = mock.Mock()

    def _finish(*_a, **_kw):
        release_ev.set()

    proc.wait.side_effect = _finish
    proc.stdout = _FakeWorkerStdout(
        json.dumps({
            "event": "ready",
            "pid": 424242,
            "virtual_display": virtual_display,
            "virtual_backend": virtual_backend,
            "size": "1920x1080" if virtual_display else None,
            "use_connect": use_connect,
        }) + "\n",
        release_ev,
    )
    return proc, release_ev


class ServerCapabilitiesAndStateTests(unittest.TestCase):
    def setUp(self):
        self._orig_active = dict(relay_server.active)
        self._orig_viewer = dict(relay_server.viewer)
        self._orig_worker = dict(relay_server.worker)
        self._orig_runs_dir = relay_server.engine.RUNS_DIR
        self._orig_presets_dir = relay_server.PRESETS_DIR
        self._orig_last_file = relay_server.LAST_FILE
        self._release_events = []

    def tearDown(self):
        for ev in self._release_events:
            ev.set()
        relay_server.active.clear()
        relay_server.active.update(self._orig_active)
        relay_server.viewer.clear()
        relay_server.viewer.update(self._orig_viewer)
        relay_server.worker.clear()
        relay_server.worker.update(self._orig_worker)
        relay_server.engine.RUNS_DIR = self._orig_runs_dir
        relay_server.PRESETS_DIR = self._orig_presets_dir
        relay_server.LAST_FILE = self._orig_last_file

    def test_detect_capabilities_mocked(self):
        def fake_which(name):
            return f"/usr/bin/{name}" if name in {"Xvfb", "x11vnc", "websockify", "vncviewer"} else None

        with mock.patch.object(relay_server.shutil, "which", side_effect=fake_which), \
             mock.patch.object(Path, "is_file", return_value=True):
            caps = relay_server.detect_capabilities()

        self.assertTrue(caps["xvfb"])
        self.assertTrue(caps["x11vnc"])
        self.assertTrue(caps["novnc"])
        self.assertTrue(caps["vncviewer"])
        self.assertFalse(caps["xpra"])
        self.assertEqual(caps["live_mode"], "vncviewer")

    def test_state_and_stats_expose_adapter_rules_in_isolated_dirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            relay_server.engine.RUNS_DIR = tmp_path / "runs"
            relay_server.PRESETS_DIR = tmp_path / "presets"
            relay_server.active.update({"proc": None, "dir": None})
            with mock.patch.object(relay_server, "has_connect_chrome", return_value=False), \
                 mock.patch.object(relay_server, "reconcile_stale_runs"):
                code1, st = relay_server.state()
                code2, stats = relay_server.stats()

        expected = sites.adapter_url_rules()
        self.assertEqual(code1, 200)
        self.assertEqual(code2, 200)
        self.assertEqual(st["adapters"], expected)
        self.assertEqual(stats["adapters"], expected)

    def test_open_browser_auto_attaches_virtual_display_and_attach_priority(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run1"
            run_dir.mkdir()
            (run_dir / "status.json").write_text(
                '{"state": "running", "virtual_display": ":99", "virtual_backend": "xvfb", "browser_open": true}',
                encoding="utf-8",
            )
            relay_server.active.update({"proc": None, "dir": run_dir})

            fake_caps = {
                "xvfb": True, "x11vnc": True, "novnc": True,
                "vncviewer": True, "xpra": False, "live_mode": "vncviewer",
            }
            fake_proc = mock.Mock()
            fake_proc.poll.return_value = None

            with mock.patch.object(relay_server, "reconcile_stale_runs"), \
                 mock.patch.object(relay_server, "process_alive", return_value=True), \
                 mock.patch.object(relay_server, "detect_capabilities", return_value=fake_caps), \
                 mock.patch.object(relay_server.shutil, "which", return_value="/usr/bin/vncviewer"), \
                 mock.patch.object(relay_server, "_ensure_x11vnc", return_value=(5900, None)), \
                 mock.patch.object(relay_server, "_wait_tcp_port", return_value=True), \
                 mock.patch.object(relay_server.subprocess, "Popen", return_value=fake_proc), \
                 mock.patch.object(relay_server.time, "sleep"):
                code, res = relay_server.open_browser()
                self.assertEqual(code, 200)
                self.assertTrue(res["attached_virtual"])
                self.assertEqual(res["mode"], "vncviewer")

                # Explicit novnc request overrides native viewer preference.
                with mock.patch.object(relay_server, "_find_free_port", return_value=6080):
                    code2, res2 = relay_server.attach_display({"mode": "novnc"})
                self.assertEqual(code2, 200)
                self.assertEqual(res2["mode"], "novnc")
                self.assertIn(":6080/vnc.html", res2["url"])

                code3, res3 = relay_server.detach_display()
                self.assertEqual(code3, 200)
                self.assertTrue(res3["ok"])

    def test_persistent_worker_open_launch_reuse_and_close_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            relay_server.engine.RUNS_DIR = tmp_path / "runs"
            relay_server.PRESETS_DIR = tmp_path / "presets"
            relay_server.LAST_FILE = tmp_path / "relay_last.json"
            relay_server.active.update({"proc": None, "dir": None})
            relay_server._clear_worker_locked()

            worker_proc, rel_ev = _make_fake_worker_proc()
            self._release_events.append(rel_ev)
            viewer_proc = mock.Mock()
            viewer_proc.poll.return_value = None
            fake_caps = {
                "xvfb": True, "x11vnc": True, "novnc": True,
                "vncviewer": True, "xpra": False, "live_mode": "vncviewer",
            }
            spawn_cmds = []
            worker_stderr_paths = []

            def fake_popen(cmd, **kw):
                spawn_cmds.append(cmd)
                if "browser_worker.py" in " ".join(cmd):
                    err_fh = kw.get("stderr")
                    worker_stderr_paths.append(getattr(err_fh, "name", None))
                    return worker_proc
                return viewer_proc

            with mock.patch.object(relay_server, "reconcile_stale_runs"), \
                 mock.patch.object(relay_server, "list_profile_chrome_pids", return_value=[]), \
                 mock.patch.object(relay_server, "list_relay_pids", return_value=[]), \
                 mock.patch.object(relay_server, "has_connect_chrome", return_value=False), \
                 mock.patch.object(relay_server, "detect_capabilities", return_value=fake_caps), \
                 mock.patch.object(relay_server.shutil, "which", return_value="/usr/bin/Xvfb"), \
                 mock.patch.object(relay_server, "_ensure_x11vnc", return_value=(5900, None)), \
                 mock.patch.object(relay_server.subprocess, "Popen", side_effect=fake_popen), \
                 mock.patch.object(relay_server.time, "sleep"):
                code, res = relay_server.open_browser({"browser": {"browser": "launch", "virtual_display": True}})
                self.assertEqual(code, 200)
                self.assertTrue(res["attached_virtual"])
                self.assertTrue(res["persistent"])

                _, st = relay_server.state()
                self.assertTrue(st["worker"]["alive"])
                self.assertFalse(st["worker"]["busy"])
                self.assertEqual(st["worker"]["virtual_display"], ":101")
                self.assertTrue(st["can_close"])

                # Two sequential Launch runs reuse the same browser_worker.py instance.
                settings_body = {
                    "settings": {
                        "test_mode": False,
                        "rounds_total": 1,
                        "prompt": "Go",
                        "positions": [
                            {"link": "https://chatgpt.com/c/one", "timeout": 60},
                            {"link": "https://grok.com/c/two", "timeout": 60},
                        ],
                        "browser": {"browser": "launch", "virtual_display": True},
                    }
                }
                c1, r1 = relay_server.start(settings_body)
                self.assertEqual(c1, 200)
                self.assertIn("run", r1)

                # Closing is blocked with 409 while the worker is busy.
                cb_busy, _ = relay_server.close_browser()
                self.assertEqual(cb_busy, 409)

                # Mark run finished & worker idle, then start Run 2 on the same worker.
                run1_dir = relay_server.engine.RUNS_DIR / r1["run"]
                (run1_dir / "status.json").write_text('{"state": "finished", "browser_open": true}', encoding="utf-8")
                relay_server.worker["busy"] = False

                c2, r2 = relay_server.start(settings_body)
                self.assertEqual(c2, 200)
                self.assertNotEqual(r1["run"], r2["run"])
                worker_spawns = [c for c in spawn_cmds if "browser_worker.py" in " ".join(c)]
                self.assertEqual(len(worker_spawns), 1)

                # Finish Run 2 and cleanly close the idle persistent browser.
                run2_dir = relay_server.engine.RUNS_DIR / r2["run"]
                (run2_dir / "status.json").write_text('{"state": "finished", "browser_open": true}', encoding="utf-8")
                relay_server.worker["busy"] = False
                cb_ok, res_ok = relay_server.close_browser()
                self.assertEqual(cb_ok, 200)
                self.assertTrue(res_ok["ok"])
                self.assertFalse(relay_server.worker_alive())
                self.assertEqual(worker_stderr_paths, [str(tmp_path / "runs" / "worker.log")])

    def test_open_browser_all_display_and_connection_combinations(self):
        with tempfile.TemporaryDirectory() as tmp:
            relay_server.engine.RUNS_DIR = Path(tmp) / "runs"
            relay_server.PRESETS_DIR = Path(tmp) / "presets"
            relay_server.LAST_FILE = Path(tmp) / "relay_last.json"
            relay_server.active.update({"proc": None, "dir": None})
            relay_server._clear_worker_locked()

            worker_cmds = []
            viewer_proc = mock.Mock()
            viewer_proc.poll.return_value = None
            fake_caps = {
                "xvfb": True, "x11vnc": True, "novnc": True,
                "vncviewer": True, "xpra": False, "live_mode": "vncviewer",
            }
            worker_specs = [
                (":101", "xvfb", True),
                (None, None, True),
                (None, None, False),
            ]

            def fake_popen(cmd, **_kw):
                joined = " ".join(cmd)
                if "browser_worker.py" in joined:
                    worker_cmds.append(cmd)
                    vdisp, vback, uconn = worker_specs.pop(0)
                    wp, ev = _make_fake_worker_proc(
                        virtual_display=vdisp, virtual_backend=vback, use_connect=uconn,
                    )
                    self._release_events.append(ev)
                    return wp
                return viewer_proc

            with mock.patch.object(relay_server, "reconcile_stale_runs"), \
                 mock.patch.object(relay_server, "list_profile_chrome_pids", return_value=[]), \
                 mock.patch.object(relay_server, "has_connect_chrome", return_value=False), \
                 mock.patch.object(relay_server, "detect_capabilities", return_value=fake_caps), \
                 mock.patch.object(relay_server.shutil, "which", return_value="/usr/bin/Xvfb"), \
                 mock.patch.object(relay_server, "_ensure_x11vnc", return_value=(5900, None)), \
                 mock.patch.object(relay_server.subprocess, "Popen", side_effect=fake_popen), \
                 mock.patch.object(relay_server.time, "sleep"):
                # 1. Virtual + Port 9222
                c1, r1 = relay_server.open_browser({"browser": {"browser": "connect", "virtual_display": True}})
                self.assertEqual(c1, 200)
                self.assertTrue(r1["attached_virtual"])
                self.assertTrue(r1["persistent"])
                self.assertTrue(r1["connect_chrome"])
                self.assertIn("--virtual", worker_cmds[0])
                self.assertIn("--connect", worker_cmds[0])
                _, st1 = relay_server.state()
                self.assertTrue(st1["worker"]["use_virtual"])
                self.assertTrue(st1["worker"]["use_connect"])

                # 2. Desktop + Port 9222 (restarts idle worker; also allowed when external connect Chrome exists)
                with mock.patch.object(relay_server, "has_connect_chrome", return_value=True), \
                     mock.patch.object(relay_server, "list_profile_chrome_pids", return_value=[999999]):
                    c2, r2 = relay_server.open_browser({"browser": {"browser": "connect", "virtual_display": False}})
                self.assertEqual(c2, 200)
                self.assertTrue(r2["persistent"])
                self.assertTrue(r2["connect_chrome"])
                self.assertIsNone(r2["virtual_display"])
                self.assertIn("--no-virtual", worker_cmds[1])
                self.assertIn("--connect", worker_cmds[1])
                _, st2 = relay_server.state()
                self.assertFalse(st2["worker"]["use_virtual"])
                self.assertTrue(st2["worker"]["use_connect"])

                # 3. Desktop + Direct pipe
                c3, r3 = relay_server.open_browser({"browser": {"browser": "launch", "virtual_display": False}})
                self.assertEqual(c3, 200)
                self.assertTrue(r3["persistent"])
                self.assertFalse(r3["connect_chrome"])
                self.assertIn("--no-virtual", worker_cmds[2])
                self.assertIn("--no-connect", worker_cmds[2])
                _, st3 = relay_server.state()
                self.assertFalse(st3["worker"]["use_virtual"])
                self.assertFalse(st3["worker"]["use_connect"])

                relay_server.close_browser()


class BrowserWindowSizeTests(unittest.TestCase):
    def test_open_browser_window_size_args_and_cdp_bounds(self):
        cdp = mock.Mock()
        cdp.send.side_effect = [{"windowId": 42}, {}]
        page = mock.Mock()
        context = mock.Mock()
        context.pages = [page]
        context.new_cdp_session.return_value = cdp

        pw = mock.Mock()
        pw.chromium.launch_persistent_context.return_value = context

        @contextmanager
        def fake_sync_playwright():
            yield pw

        with mock.patch.object(browser, "sync_playwright", side_effect=fake_sync_playwright), \
             mock.patch("builtins.input", return_value=""):
            with browser.open_browser("https://chatgpt.com/c/test", front=True, window_size=(1920, 1080)) as (ctx, pg):
                self.assertIs(ctx, context)
                self.assertIs(pg, page)

        launch_kwargs = pw.chromium.launch_persistent_context.call_args.kwargs
        self.assertIs(launch_kwargs["ignore_default_args"], True)
        self.assertIn(f"--user-data-dir={browser.USER_DATA_DIR}", launch_kwargs["args"])
        self.assertIn("--window-position=0,0", launch_kwargs["args"])
        self.assertIn("--window-size=1920,1080", launch_kwargs["args"])
        self.assertIn("--remote-debugging-pipe", launch_kwargs["args"])
        cdp.send.assert_any_call(
            "Browser.setWindowBounds",
            {
                "windowId": 42,
                "bounds": {"left": 0, "top": 0, "width": 1920, "height": 1080, "windowState": "normal"},
            },
        )
        cdp.detach.assert_called_once()

    def test_open_persistent_context_cdp_port_launches_and_closes(self):
        cdp_bounds = mock.Mock()
        cdp_bounds.send.side_effect = [{"windowId": 42}, {}]
        cdp_close = mock.Mock()
        page = mock.Mock()
        context = mock.Mock()
        context.pages = [page]
        context.new_cdp_session.side_effect = [cdp_bounds, cdp_close]

        cdp_browser = mock.Mock()
        cdp_browser.contexts = [context]
        pw = mock.Mock()
        pw.chromium.connect_over_cdp.return_value = cdp_browser

        chrome_proc = mock.Mock()
        chrome_proc.poll.side_effect = [None, 0]
        seen_cmds = []

        def fake_popen(cmd, **_kw):
            seen_cmds.append(cmd)
            return chrome_proc

        @contextmanager
        def fake_sync_playwright():
            yield pw

        with mock.patch.object(browser, "sync_playwright", side_effect=fake_sync_playwright), \
             mock.patch.object(browser, "_cdp_ready", side_effect=[True]), \
             mock.patch.object(browser.subprocess, "Popen", side_effect=fake_popen):
            with browser.open_persistent_context(window_size=(1920, 1080), use_cdp_port=True) as ctx:
                self.assertIs(ctx, context)

        self.assertEqual(len(seen_cmds), 1)
        cmd = seen_cmds[0]
        self.assertIn("--remote-debugging-port=9222", cmd)
        self.assertIn(f"--user-data-dir={browser.USER_DATA_DIR}", cmd)
        self.assertIn("--window-position=0,0", cmd)
        self.assertIn("--window-size=1920,1080", cmd)
        self.assertIn("about:blank", cmd)
        self.assertNotIn("--remote-debugging-pipe", cmd)
        pw.chromium.connect_over_cdp.assert_called_once_with(browser.DEBUG_URL, timeout=10000)
        cdp_close.send.assert_called_once_with("Browser.close")
        cdp_browser.close.assert_called_once()

    def test_open_persistent_context_cdp_port_reuses_existing_without_closing(self):
        page = mock.Mock()
        context = mock.Mock()
        context.pages = [page]
        cdp_browser = mock.Mock()
        cdp_browser.contexts = [context]
        pw = mock.Mock()
        pw.chromium.connect_over_cdp.return_value = cdp_browser

        @contextmanager
        def fake_sync_playwright():
            yield pw

        with mock.patch.object(browser, "sync_playwright", side_effect=fake_sync_playwright), \
             mock.patch.object(browser, "_cdp_ready", return_value=True), \
             mock.patch.object(browser.subprocess, "Popen") as popen_mock:
            with browser.open_persistent_context(use_cdp_port=True, allow_existing_cdp=True) as ctx:
                self.assertIs(ctx, context)

        popen_mock.assert_not_called()
        context.new_cdp_session.assert_not_called()
        cdp_browser.close.assert_called_once()


class UiStaticTests(unittest.TestCase):
    def test_ui_script_syntax_ids_and_no_hardcoded_site_url_rules(self):
        html = (BASE_DIR / "relay_ui.html").read_text(encoding="utf-8")
        m = re.search(r"<script>(.*)</script>", html, re.S)
        self.assertIsNotNone(m, "Expected inline <script> in relay_ui.html")
        script = m.group(1)

        node = shutil.which("node")
        if node:
            with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as f:
                f.write(script)
                js_path = Path(f.name)
            try:
                proc = subprocess.run([node, "--check", str(js_path)], capture_output=True, text=True)
                self.assertEqual(proc.returncode, 0, proc.stderr)
            finally:
                js_path.unlink(missing_ok=True)

        # Verify siteKey/ADAPTERS section contains no hardcoded site domains.
        pos_block = script[script.index("let ADAPTERS"):script.index("function labelOf")]
        for host in ("chatgpt.com", "grok.com", "claude.ai", "gemini.google.com", "meta.ai"):
            self.assertNotIn(host, pos_block)

        # Static HTML ID references must exist in HTML (or be generated dynamically per position).
        html_ids = set(re.findall(r'id="([A-Za-z0-9_-]+)"', html))
        self.assertNotIn("cleanupBtn", html_ids)
        header_match = re.search(r"<header>(.*)</header>", html, re.S)
        self.assertIsNotNone(header_match)
        header_ids = set(re.findall(r'id="([A-Za-z0-9_-]+)"', header_match.group(1)))
        for hdr_id in ("pauseBtn", "stopBtn", "closeBtn", "headerCleanupBtn"):
            self.assertIn(hdr_id, header_ids)
        dynamic_prefixes = {
            "link", "setup", "note", "tmo", "tmoUse", "extra", "extraTag",
            "linkHelp", "setupHelp", "noteHelp", "tmoHint", "pnote", "ptmo",
        }
        for ref_id in set(re.findall(r'(?<!\$)\$\("#([A-Za-z0-9_-]+)"\)', script)):
            if re.match(r"^(" + "|".join(dynamic_prefixes) + r")[01]?$", ref_id):
                continue
            self.assertIn(ref_id, html_ids, f"Missing DOM element for #${ref_id}")


if __name__ == "__main__":
    unittest.main()
