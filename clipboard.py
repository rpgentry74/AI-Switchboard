"""Shared clipboard extraction and response storage."""

from time import monotonic
from uuid import uuid4
from pathlib import Path
from urllib.parse import urlparse


def read_clipboard_response(context, page, copy_button):

    parsed = urlparse(page.url)
    origin = f"{parsed.scheme}://{parsed.netloc}"

    context.grant_permissions(
        ["clipboard-read", "clipboard-write"],
        origin=origin,
    )

    page.bring_to_front()

    marker = f"MASTER-COPY-TEST-{uuid4()}"

    page.evaluate(
        "value => navigator.clipboard.writeText(value)",
        marker,
    )

    if page.evaluate(
        "() => navigator.clipboard.readText()"
    ) != marker:
        raise RuntimeError(
            "Could not verify clipboard marker."
        )

    copy_button.click(timeout=30000)

    deadline = monotonic() + 10

    while monotonic() < deadline:

        result = page.evaluate(
            "() => navigator.clipboard.readText()"
        )

        if result != marker and result.strip():
            return result

        page.wait_for_timeout(250)

    raise TimeoutError(
        "The response Copy button did not supply "
        "fresh clipboard text."
    )


def save_response(result, output):

    output = Path(output)

    temporary_output = output.with_name(
        output.name + ".tmp"
    )

    temporary_output.write_text(
        result,
        encoding="utf-8",
    )

    temporary_output.replace(output)

    print(f"\n{result}\n")

    print(
        f"SUCCESS: {len(result)} characters "
        f"saved to {output}"
    )
