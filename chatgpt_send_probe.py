#!/usr/bin/env python3
"""Send one connectivity test message to ChatGPT."""

import os
from uuid import uuid4

from browser import open_browser


CONVERSATION = os.environ.get("CHATGPT_CONVERSATION", "")

COMPOSER = 'div.ProseMirror[contenteditable="true"][aria-label="Ask ChatGPT"]'
TURN = "[data-turn-key]"

TIMEOUT = 120000


def send_message(page, prompt):
    """Submit exactly one message to the open ChatGPT conversation."""

    composer = page.locator(COMPOSER + ":visible")

    composer.first.wait_for(
        state="visible",
        timeout=60000,
    )

    if composer.count() != 1:
        raise RuntimeError(
            "Could not identify a unique ChatGPT composer."
        )

    if page.url.rstrip("/") != CONVERSATION.rstrip("/"):
        raise RuntimeError(
            "Incorrect ChatGPT conversation."
        )

    composer.fill(prompt)

    print("\nSubmitting one message...")

    composer.press("Enter")


def main():

    nonce = uuid4().hex[:10].upper()
    expected = f"ACK {nonce}"

    prompt = (
        "Connectivity test from AI Switchboard. "
        f"Please reply exactly: {expected}. "
        "This is only a test packet; take no other action."
    )

    submitted = False

    try:

        with open_browser(CONVERSATION) as (context, page):

            print(f"Test packet: {prompt}")
            print(f"Expected response: {expected}")

            submitted = True
            send_message(page, prompt)

            print("Waiting for acknowledgment...")

            acknowledgment = page.locator(TURN).get_by_text(
                expected,
                exact=True,
            )

            acknowledgment.first.wait_for(
                state="visible",
                timeout=TIMEOUT,
            )

            print(f"\nChatGPT acknowledgment: {expected}")
            print("PASS: Expected acknowledgment received.")

        return 0

    except Exception as error:

        print(f"\nTEST FAILED: {error}")

        if submitted:
            print(
                "Check ChatGPT before running again. "
                "Submission outcome may be unknown."
            )

        print("No automatic retries performed.")

        return 1


if __name__ == "__main__":
    raise SystemExit(main())
