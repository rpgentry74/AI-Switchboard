#!/usr/bin/env python3
"""Read the latest completed Grok response."""

import json
import os
from pathlib import Path
from time import monotonic

from browser import open_browser
from clipboard import read_clipboard_response, save_response


CONVERSATION = os.environ.get("GROK_CONVERSATION", "")

OUTPUT = Path(__file__).resolve().parent / "grok_response.md"

COMPOSER = '[contenteditable="true"][aria-label="Message Grok"]'
TRANSCRIPT = '[data-testid="chat-transcript-scroller"]'
ROW = '[data-plane-row^="gateway:"]'
ASSISTANT = '[data-testid="assistant-message"]'
CONTENT = ".response-content-markdown"

COPY = (
    '[data-testid="response-footer-actions"] '
    'button[aria-label="Copy response"]'
)


def latest_response(page, timeout=180):

    page.locator(COMPOSER).wait_for(
        state="visible",
        timeout=60000,
    )

    transcript = page.locator(TRANSCRIPT)

    transcript.wait_for(
        state="visible",
        timeout=60000,
    )

    deadline = monotonic() + timeout
    previous = None

    while monotonic() < deadline:

        transcript.evaluate(
            "(element) => element.scrollTop = element.scrollHeight"
        )

        page.wait_for_timeout(250)

        if transcript.get_attribute("aria-busy") != "false":
            continue

        rows = transcript.locator(ROW)

        if rows.count() == 0:
            continue

        latest = rows.last

        if latest.locator(ASSISTANT).count() != 1:
            continue

        key = latest.get_attribute("data-plane-row")

        if not key:
            raise RuntimeError(
                "Response row has no identifier."
            )

        turn = transcript.locator(
            f"[data-plane-row={json.dumps(key)}]"
        )

        if turn.count() != 1:
            raise RuntimeError(
                "Response identifier is not unique."
            )

        copies = turn.locator(COPY)
        count = copies.count()
        status = (key, count)

        if status != previous:

            print(
                f"Turn {key}: "
                f"response Copy buttons: {count}"
            )

            previous = status

        if count > 1:
            raise RuntimeError(
                "Multiple response Copy buttons."
            )

        if count == 1:

            button = copies.first

            if button.is_visible() and button.is_enabled():

                if turn.locator(CONTENT).count() != 1:
                    continue

                if button.get_attribute("aria-disabled") == "true":
                    continue

                return key, button

    raise TimeoutError(
        "Latest Grok response did not become ready for copying."
    )


def verify_response(page, key):
    """Confirm the copied response is still the latest, settled turn."""

    transcript = page.locator(TRANSCRIPT)

    if transcript.get_attribute("aria-busy") != "false":
        raise RuntimeError(
            "Conversation became busy while copying."
        )

    if transcript.locator(ROW).last.get_attribute(
        "data-plane-row"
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
