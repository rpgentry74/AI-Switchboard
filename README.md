# AI Switchboard

A local, browser-driven relay for passing prompts and replies turn-by-turn between signed-in AI web chats — no API keys required.

## Supported chats

Site definitions live in `adapters/*.json` so each web UI is isolated and easy to update:

- **ChatGPT** (`adapters/chatgpt.json`) — standard `chatgpt.com/c/...` and project `/g/.../c/...` chats (live-verified)
- **ChatGPT Work** (`adapters/chatgpt-work.json`) — automatically detected when a ChatGPT tab uses the Work layout (live-verified)
- **Grok** (`adapters/grok.json`) — `grok.com/c/...` and `grok.com/chat/...` (DOM adapter)
- **Claude** (`adapters/claude.json`) — `claude.ai/chat/...` (live-verified)
- **Gemini** (`adapters/gemini.json`) — `gemini.google.com/app/...` and `gemini.google.com/gem/.../...` *(initial adapter)*
- **Meta AI** (`adapters/meta.json`) — `meta.ai/c/...`, `meta.ai/chat/...`, `meta.ai/prompt/...` *(initial adapter)*

> **Important:** You need two **existing conversation URLs** (not a site homepage like `https://chatgpt.com` or `https://grok.com`). Start two conversations first with at least one message so each has its own URL (e.g. `/c/...` or `/chat/...`), then paste those links into **First** and **Second**. If an adapter ever breaks after a site UI update, run `python3 tools/check_adapters.py --cdp --port 9222` to inspect its selectors.

## Installation

**Requirements:** Linux, Python 3.10+, and Google Chrome installed at `/usr/bin/google-chrome` (override with `SWITCHBOARD_CHROME` or edit `browser.py`).

Create and activate a virtual environment, then install `patchright`:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

*(Only the `patchright` package is needed — do **not** run `patchright install chromium`, since the relay uses your system Google Chrome directly.)*

## First-time sign-in & Dedicated Chrome

The relay keeps a dedicated Chrome profile in `browser_profiles/chrome/` (or set `SWITCHBOARD_CHROME_PROFILE` to use another directory). Keeping it separate from Chrome's default `~/.config/google-chrome` avoids profile-lock conflicts with your normal browsing, prevents everyday extensions from mutating chat DOMs, and is required because Chrome 136+ blocks `--remote-debugging-port=9222` on the default profile directory.

For first-time sign-in, launch that profile **without** `--remote-debugging-port=9222` (sign-in flows such as Google OAuth or anti-bot checks can reject logins when remote debugging is active):

```bash
google-chrome --user-data-dir="$PWD/browser_profiles/chrome" --profile-directory=Default
```

Sign into each AI web chat you plan to use, then **close that Chrome window** when finished so the profile directory is unlocked.

## Launching

Start the local control server (bound to `127.0.0.1:8765`) and open the UI in Firefox (falling back to `xdg-open`):

```bash
./relay-start.sh
```

Useful flags:

- `./relay-start.sh --no-browser` — start or restart the UI server without opening a new browser tab (safe to run while a relay run is already active).
- `./relay-start.sh --clean` — stop any lingering `relay_engine.py` processes and dedicated `browser_profiles/chrome` windows before starting.

Or run the server directly without the launcher script:

```bash
source .venv/bin/activate
python3 relay_server.py
```
Then open `http://127.0.0.1:8765` in your browser.

### Quick smoke test

To verify everything works before signing into live chats, open **Setup → 3 · Run options**, enable **Use a fake AI** (test mode), enter any prompt, and click **Start relay**.

### Browser modes

- **Launch Chrome (default):** Leave `browser_profiles/chrome` closed; the relay opens and closes it automatically for each run.
- **Connect to my open Chrome (port 9222):** Click **Open browser** in the UI header/Setup (or launch Chrome with `--remote-debugging-port=9222 --user-data-dir="$PWD/browser_profiles/chrome" --profile-directory=Default`) to browse chats, copy conversation links, and let runs attach directly to that window. Chrome stays open across runs, closing only the tabs opened for a finished run (or leaving them open if a run fails so you can inspect them). If port `9222` isn't listening, it falls back to Launch Chrome automatically.

### Run controls

- **Live rounds:** Increase or decrease the total number of rounds while a run is active or paused from the **Run** tab.
- **Early finish (`[[RELAY_DONE]]`):** Optionally let **First only (supervisor)** or **Any position** end the run early; instructions are auto-injected only into allowed positions (and shown in **Preview**).
- **Final wrap-up:** Optionally route the final reply back to **First** for one closing turn when max rounds are reached so no message is left stranded.

## Where files are saved & good to know

- **Local only & run outputs:** The server binds only to `127.0.0.1:8765`. Each run saves `transcript.md`, `events.jsonl`, `log.txt`, and extracted code blocks under `runs/<timestamp>/`.
- **Profile lock:** Any open `browser_profiles/chrome` window blocks starting a new **Launch Chrome** run — close it first (or click **Clean up & start** when prompted), or switch Browser mode to **Connect to my open Chrome (port 9222)** to keep Chrome open across runs.
- **Clipboard capture:** Default Grok reply capture briefly uses the system clipboard when copying a finished reply (the UI displays a warning while capturing).
- **Sign-in & human verification:** If a site asks you to sign in or complete a verification check, complete it directly in the Chrome window — the relay never attempts to bypass checks or challenges. If a site rejects login while running on port `9222`, close that Chrome window, sign in once without `--remote-debugging-port=9222`, close Chrome, and resume.

## Adapter validation & live DOM check

Validate all `adapters/*.json` files and `adapters/dom_helpers.js`:

```bash
python3 tools/check_adapters.py
```

Inspect live selector counts against any open supported tab in Chrome (read-only, isolated world):

```bash
python3 tools/check_adapters.py --cdp --port 9222
```

## Roadmap

- **`@`-routing:** Allow an AI to address another participant explicitly via `@mention` (e.g. `@claude`, `@grok`) so the switchboard routes the next turn dynamically.
- **Self-correcting adapters:**
  - [Phase 1 (#1)](https://github.com/rpgentry74/AI-Switchboard/issues/1) — Sanitized DOM snapshot on failure, local heuristic selector repair, and mid-run hot-reload on retry.
  - [Phase 2 (#2)](https://github.com/rpgentry74/AI-Switchboard/issues/2) — Multi-AI "Adapter Doctor" repair and live verification using separate signed-in AI chats.

## Credits

Inspired by and adapted in part from [Multi-AI Chat Desktop](https://github.com/TED-H-com/multi-ai-chat-desktop) (MIT License) for DOM-to-Markdown serialization, challenge signals, and initial selector definitions. See [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md) for full license notices.

## License

MIT License — see [LICENSE](LICENSE).
