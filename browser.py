"""Shared Chrome and Patchright browser management."""

import os
import subprocess
import time
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from patchright.sync_api import sync_playwright


CHROME = os.environ.get("SWITCHBOARD_CHROME", "/usr/bin/google-chrome")
BASE_DIR = Path(__file__).resolve().parent
USER_DATA_DIR = os.environ.get(
    "SWITCHBOARD_CHROME_PROFILE",
    str(BASE_DIR / "browser_profiles" / "chrome"),
)
CHROME_PROFILE = "Default"
DEBUG_PORT = 9222
DEBUG_URL = f"http://127.0.0.1:{DEBUG_PORT}"


def _cdp_ready(url=DEBUG_URL, timeout=0.5):
    try:
        with urllib.request.urlopen(f"{url}/json/version", timeout=timeout) as resp:
            return getattr(resp, "status", 200) == 200
    except Exception:
        return False


def _apply_window_bounds(context, page, window_size):
    if not window_size:
        return
    w, h = window_size
    try:
        cdp = context.new_cdp_session(page)
        wid = cdp.send("Browser.getWindowForTarget")["windowId"]
        cdp.send("Browser.setWindowBounds", {
            "windowId": wid,
            "bounds": {"left": 0, "top": 0, "width": int(w), "height": int(h), "windowState": "normal"},
        })
        cdp.detach()
    except Exception:
        pass


def _stop_proc(proc):
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.wait(timeout=4)
        return
    except Exception:
        pass
    try:
        proc.terminate()
        proc.wait(timeout=4)
        return
    except Exception:
        pass
    try:
        proc.kill()
        proc.wait(timeout=2)
    except Exception:
        pass


@contextmanager
def open_persistent_context(window_size=None, use_cdp_port=False, allow_existing_cdp=False):
    """Launch Chrome once via Patchright pipe or port 9222 CDP with the dedicated profile."""
    if use_cdp_port:
        owned_proc = None
        try:
            if not (allow_existing_cdp and _cdp_ready()):
                Path(USER_DATA_DIR).mkdir(parents=True, exist_ok=True)
                cmd = [
                    CHROME,
                    f"--remote-debugging-port={DEBUG_PORT}",
                    f"--user-data-dir={USER_DATA_DIR}",
                    f"--profile-directory={CHROME_PROFILE}",
                ]
                if window_size:
                    w, h = window_size
                    cmd.extend(["--window-position=0,0", f"--window-size={int(w)},{int(h)}"])
                cmd.append("about:blank")
                owned_proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                deadline = time.monotonic() + 15.0
                while time.monotonic() < deadline:
                    if _cdp_ready():
                        break
                    rc = owned_proc.poll()
                    if rc is not None:
                        raise RuntimeError(
                            f"Chrome exited early (code {rc}) before port {DEBUG_PORT} was ready."
                        )
                    time.sleep(0.15)
                else:
                    raise TimeoutError(f"Timed out waiting for Chrome on {DEBUG_URL}.")

            with sync_playwright() as patchright:
                cdp_browser = patchright.chromium.connect_over_cdp(DEBUG_URL, timeout=10000)
                try:
                    deadline = time.monotonic() + 5.0
                    while not cdp_browser.contexts and time.monotonic() < deadline:
                        time.sleep(0.1)
                    if not cdp_browser.contexts:
                        raise RuntimeError(
                            "Connected to Chrome, but it has no open profile window to attach to."
                        )
                    context = cdp_browser.contexts[0]
                    try:
                        page = context.pages[0] if context.pages else context.new_page()
                        if window_size and owned_proc is not None:
                            _apply_window_bounds(context, page, window_size)
                        yield context
                    finally:
                        if owned_proc is not None:
                            try:
                                p = context.pages[0] if context.pages else None
                                if p is not None:
                                    context.new_cdp_session(p).send("Browser.close")
                            except Exception:
                                pass
                finally:
                    try:
                        cdp_browser.close()
                    except Exception:
                        pass
        finally:
            _stop_proc(owned_proc)
        return

    launch_args = [
        f"--user-data-dir={USER_DATA_DIR}",
        f"--profile-directory={CHROME_PROFILE}",
    ]
    if window_size:
        w, h = window_size
        launch_args.extend(["--window-position=0,0", f"--window-size={int(w)},{int(h)}"])
    launch_args.extend(["--remote-debugging-pipe", "about:blank"])

    with sync_playwright() as patchright:
        context = patchright.chromium.launch_persistent_context(
            user_data_dir=USER_DATA_DIR,
            executable_path=CHROME,
            args=launch_args,
            headless=False,
            no_viewport=True,
            chromium_sandbox=True,
            ignore_default_args=True,
        )

        try:
            page = context.pages[0] if context.pages else context.new_page()
            _apply_window_bounds(context, page, window_size)
            yield context
        finally:
            context.close()


@contextmanager
def open_browser(conversation, front=True, window_size=None):
    """Launch Chrome for a single run/CLI invocation, then wait for Enter to close."""
    with open_persistent_context(window_size=window_size) as context:
        page = context.pages[0] if context.pages else context.new_page()
        print(f"Opening: {conversation}")
        page.goto(
            conversation,
            wait_until="domcontentloaded",
            timeout=60000,
        )
        if front:
            page.bring_to_front()

        try:
            yield context, page
        finally:
            input("\nPress Enter to close the browser...")
