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
def open_browser(conversation):

    with sync_playwright() as patchright:

        context = patchright.chromium.launch_persistent_context(
            user_data_dir=USER_DATA_DIR,
            executable_path=CHROME,
            args=[f"--profile-directory={CHROME_PROFILE}"],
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
            page = (
                context.pages[0]
                if context.pages
                else context.new_page()
            )

            print(f"Opening: {conversation}")

            page.goto(
                conversation,
                wait_until="domcontentloaded",
                timeout=60000,
            )

            page.bring_to_front()

            yield context, page

        finally:
            try:
                input("\nPress Enter to close the browser...")
            finally:
                context.close()
