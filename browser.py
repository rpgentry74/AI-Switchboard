"""Shared Chrome and Patchright browser management."""

import os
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


@contextmanager
def open_persistent_context(window_size=None):
    """Launch Chrome once via Patchright with the dedicated persistent profile."""
    launch_args = [f"--profile-directory={CHROME_PROFILE}"]
    if window_size:
        w, h = window_size
        launch_args.extend(["--window-position=0,0", f"--window-size={int(w)},{int(h)}"])

    with sync_playwright() as patchright:
        context = patchright.chromium.launch_persistent_context(
            user_data_dir=USER_DATA_DIR,
            executable_path=CHROME,
            args=launch_args,
            headless=False,
            no_viewport=True,
            chromium_sandbox=True,
            ignore_default_args=[
                "--password-store=basic",
                "--use-mock-keychain",
                "--disable-blink-features=AutomationControlled",
            ],
        )

        try:
            page = context.pages[0] if context.pages else context.new_page()

            if window_size:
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
