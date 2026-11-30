#!/usr/bin/env python3
"""Read the latest completed ChatGPT response."""

import json
import os
from pathlib import Path
from time import monotonic

from browser import open_browser
from clipboard import read_clipboard_response, save_response


CONVERSATION = os.environ.get("CHATGPT_CONVERSATION", "")

OUTPUT = Path(__file__).resolve().parent / "chatgpt_response.md"

COMPOSER = 'div.ProseMirror[contenteditable="true"][aria-label="Ask ChatGPT"]'
TURN = "[data-turn-key]"
STATE = "[data-talvt-turn-state]"
COPY = '.turn-action-controls button[aria-label="Copy"]'


def latest_response(page, timeout=180):

    page.locator(COMPOSER + ":visible").first.wait_for(
        state="visible",
        timeout=60000,
    )

    latest = page.locator(TURN).last
    latest.wait_for(state="attached", timeout=60000)
    latest.scroll_into_view_if_needed(timeout=30000)

    key = latest.get_attribute("data-turn-key")

    if not key:
        raise RuntimeError("Latest rendered turn has no identifier.")

    turn = page.locator(f"[data-turn-key={json.dumps(key)}]")

    deadline = monotonic() + timeout
    previous = None

    while monotonic() < deadline:

        if latest.get_attribute("data-turn-key", timeout=5000) != key:
            raise RuntimeError("Latest turn changed during capture.")

        if turn.count() != 1:
            raise RuntimeError("Turn identifier is no longer unique.")

        states = turn.locator(STATE)

        if states.count() == 1:

            state = states.get_attribute("data-talvt-turn-state")
            copies = states.locator(COPY)
            count = copies.count()
            status = (state, count)

            if status != previous:
                print(
                    f"Turn {key}: {state}; "
                    f"response Copy buttons: {count}"
                )
                previous = status

            if state == "cancelled":
                raise RuntimeError("Latest response was cancelled.")

            if state == "complete" and count == 1:
                if copies.is_visible():
                    return key, copies

            if count > 1:
                raise RuntimeError(
                    "Multiple response Copy buttons; capture ambiguous."
                )

        elif states.count() > 1:
            raise RuntimeError(
                "Multiple state elements in latest turn."
            )

        page.wait_for_timeout(250)

    raise TimeoutError(
        "Latest turn did not become a completed response."
    )


def verify_response(page, key):
    """Confirm the copied response is still the latest turn."""

    if page.locator(TURN).last.get_attribute(
        "data-turn-key"
    ) != key:
        raise RuntimeError(
            "Latest turn changed while copying."
        )


def read_new_response(context, page, previous, timeout=600):
    """Wait for a completed response newer than `previous`, then copy it."""

    deadline = monotonic() + timeout

    while monotonic() < deadline:

        try:
            key, copy_button = latest_response(page, timeout=10)
        except Exception as error:
            if "cancelled" in str(error):
                raise
            page.wait_for_timeout(500)
            continue

        if key != previous:
            result = read_clipboard_response(context, page, copy_button)
            verify_response(page, key)
            return key, result

        page.wait_for_timeout(500)

    raise TimeoutError("No new completed response appeared.")


def main():

    try:

        with open_browser(CONVERSATION) as (context, page):

            key, copy_button = latest_response(page)

            result = read_clipboard_response(
                context, page, copy_button
            )

            verify_response(page, key)

            save_response(result, OUTPUT)

            print(f"Turn ID: {key}")

        return 0

    except Exception as error:
        print(f"\nTEST FAILED: {error}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
