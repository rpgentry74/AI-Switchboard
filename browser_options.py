"""Optional browser behaviors for the relay.

Everything here is NEW and is only used when its option is switched on.
The proven code (browser.py, clipboard.py and the probes' functions) is not
changed; this module only adds alternatives next to it. To remove a feature,
delete its function here and its option in the relay.

Ideas on how to read replies (confirm the send by your message appearing,
wait while the reply keeps changing, notice a reloaded page, read without
focus) were inspired by Multi-AI Chat Desktop (MIT); no code was copied.
"""

import os
import re
import shutil
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path


DEBUG_URL = "http://127.0.0.1:9222"


# ----------------------------------------------------------------------
# Running JavaScript in the page's own world
# ----------------------------------------------------------------------

def main_eval(page, js, arg=None):
    """Patchright runs page scripts in a hidden, separate world by default.
    Swapping the page's clipboard functions must happen in the page's own
    world, so ask for that explicitly (plain Playwright has no such switch)."""
    try:
        return page.evaluate(js, arg, isolated_context=False)
    except TypeError:
        return page.evaluate(js, arg)


# ----------------------------------------------------------------------
# Browser: connect to the menu Chrome (port 9222), else launch as before
# ----------------------------------------------------------------------

@contextmanager
def connect_or_launch(conversation, launch, on_fallback, open_first=None):
    """Yield (context, first_page, connected).

    connected=True: attached to your already-open Chrome; the relay closes
    only its own tabs at the end and Chrome keeps running.
    connected=False: could not connect, so the proven launch is used."""
    from patchright.sync_api import sync_playwright

    pw_cm = sync_playwright()
    pw = pw_cm.__enter__()
    try:
        browser = pw.chromium.connect_over_cdp(DEBUG_URL, timeout=3000)
        if not browser.contexts:
            raise RuntimeError(
                "Connected to Chrome, but it has no open profile window to attach to."
            )
    except Exception as error:
        pw_cm.__exit__(None, None, None)
        on_fallback("connect", error)
        with launch(conversation) as (context, page):
            yield context, page, False
        return

    page = None
    yielded = False
    try:
        context = browser.contexts[0]
        page = context.new_page()
        print(f"Connected to the open Chrome. Opening: {conversation}", flush=True)
        if open_first is not None:
            open_first(page)
        else:
            page.goto(conversation, wait_until="domcontentloaded", timeout=60000)
        yielded = True
        yield context, page, True
    except BaseException:
        if not yielded and page is not None:
            try:
                page.close()
            except Exception:
                pass
        raise
    finally:
        # Disconnect only; your Chrome keeps running.
        pw_cm.__exit__(None, None, None)


# ----------------------------------------------------------------------
# Entering the message (alternatives to the probes' fill)
# ----------------------------------------------------------------------

class EntryError(Exception):
    """An alternative entry method failed. enter_pressed tells the relay
    whether falling back to fill is safe (only if Enter was NOT pressed)."""

    def __init__(self, message, enter_pressed):
        super().__init__(message)
        self.enter_pressed = enter_pressed


def enter_message(send_module, page, prompt, method):
    """Put the prompt in the message box with insert_text or typing, then
    press Enter. Uses the probe's own COMPOSER selector."""
    try:
        composer = page.locator(send_module.COMPOSER + ":visible")
        composer.first.wait_for(state="visible", timeout=60000)
        if composer.count() != 1:
            raise RuntimeError("Message box is not unique.")
        composer.click()
        page.keyboard.press("ControlOrMeta+a")
        page.keyboard.press("Delete")
        if method == "insert":
            page.keyboard.insert_text(prompt)
        elif method == "type":
            lines = prompt.split("\n")
            for n, line in enumerate(lines):
                if line:
                    composer.press_sequentially(line, delay=5)
                if n < len(lines) - 1:
                    page.keyboard.press("Shift+Enter")
        else:
            raise ValueError(f"Unknown entry method: {method}")
    except Exception as error:
        raise EntryError(f"{type(error).__name__}: {error}", enter_pressed=False)

    try:
        print("\nSubmitting one message...", flush=True)
        composer.press("Enter")
    except Exception as error:
        raise EntryError(f"{type(error).__name__}: {error}", enter_pressed=True)


# ----------------------------------------------------------------------
# In-page capture: catch the site's own Copy output without the clipboard
# ----------------------------------------------------------------------

_HOOK = """() => {
  const c = navigator.clipboard;
  if (!c) return false;
  if (!window.__relayOrig) {
    window.__relayOrig = { writeText: c.writeText, write: c.write };
  }
  window.__relayCopy = null;
  c.writeText = async (t) => { window.__relayCopy = String(t); };
  c.write = async (items) => {
    for (const it of items) {
      if (it.types.includes('text/plain')) {
        const b = await it.getType('text/plain');
        window.__relayCopy = await b.text();
        return;
      }
    }
  };
  return true;
}"""

_RESTORE = """() => {
  const c = navigator.clipboard, o = window.__relayOrig;
  if (c && o) { c.writeText = o.writeText; c.write = o.write; }
  window.__relayOrig = null;
  return true;
}"""


def capture_inpage(page, copy_button, wait_seconds=10):
    """Click the reply's Copy button and read what it produced, without the
    system clipboard and without bringing the window forward."""
    if not main_eval(page, _HOOK):
        raise RuntimeError("This page has no clipboard object to hook.")
    try:
        copy_button.click(timeout=30000)
        deadline = time.monotonic() + wait_seconds
        while time.monotonic() < deadline:
            text = main_eval(page, "() => window.__relayCopy")
            if text and str(text).strip():
                return str(text)
            page.wait_for_timeout(250)
        raise TimeoutError("The Copy button did not produce text in the page.")
    finally:
        try:
            main_eval(page, _RESTORE)
        except Exception:
            pass


# ----------------------------------------------------------------------
# Watching the conversation (counts, activity, reloads)
# ----------------------------------------------------------------------

def _turn_locator(read_module, page):
    if hasattr(read_module, "TURN"):                      # ChatGPT probe
        return page.locator(read_module.TURN)
    if hasattr(read_module, "ROW"):                       # Grok probe
        return page.locator(read_module.TRANSCRIPT).locator(read_module.ROW)
    raise RuntimeError("Probe has no turn selector.")


def count_turns(read_module, page):
    """Number of turns/rows in the conversation (yours and the AI's)."""
    return _turn_locator(read_module, page).count()


def activity_size(read_module, page):
    """Length of the latest turn's text. If it keeps changing, the AI is
    still working."""
    turns = _turn_locator(read_module, page)
    n = turns.count()
    if not n:
        return 0
    return n * 1_000_000 + len(turns.nth(n - 1).inner_text(timeout=3000))


def set_marker(page, marker):
    page.evaluate("(m) => { window.__relayMarker = m; }", marker)


def check_marker(page, marker):
    return page.evaluate("() => window.__relayMarker || null") == marker


# ----------------------------------------------------------------------
# Readiness: message box ready, and not signed out
# ----------------------------------------------------------------------

_SIGNED_OUT = re.compile(r"^\s*(sign in|sign up|log in|log ?in|sign up for free)\s*$", re.I)


def readiness(send_module, page):
    """Return (state, detail): ready / sign_in / no_composer."""
    for role in ("link", "button"):
        signs = page.get_by_role(role, name=_SIGNED_OUT)
        for i in range(min(signs.count(), 5)):
            if signs.nth(i).is_visible():
                return "sign_in", f"Page shows '{signs.nth(i).inner_text().strip()}'. Sign in, then check again."
    composer = page.locator(send_module.COMPOSER + ":visible")
    if composer.count() == 0:
        return "no_composer", "No message box found yet."
    if composer.count() > 1:
        return "no_composer", "More than one message box found."
    if not composer.first.is_editable():
        return "no_composer", "The message box isn't accepting text yet."
    return "ready", "Message box ready."


# ----------------------------------------------------------------------
# Virtual X11 display (Xvfb / xpra) so Chrome never steals desktop focus
# ----------------------------------------------------------------------

def find_free_display(start=99, end=129):
    """Return the first unused X display number in [start, end]."""
    for n in range(start, end + 1):
        if not Path(f"/tmp/.X11-unix/X{n}").exists() and not Path(f"/tmp/.X{n}-lock").exists():
            return n
    raise RuntimeError("No free X11 display number available in :99-:129.")


def _wait_x_socket(sock, proc, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if sock.exists():
            return True
        if proc.poll() is not None:
            return False
        time.sleep(0.15)
    return sock.exists()


def detect_screen_size(default=(1920, 1080)):
    """Match the active desktop X11 display size when available."""
    if os.environ.get("DISPLAY"):
        for cmd, pat in (
            (["xdpyinfo"], r"dimensions:\s+(\d+)x(\d+)\s+pixels"),
            (["xrandr", "--current"], r"current\s+(\d+)\s*x\s*(\d+)"),
        ):
            exe = shutil.which(cmd[0])
            if not exe:
                continue
            try:
                out = subprocess.check_output(
                    [exe] + cmd[1:], stderr=subprocess.DEVNULL, text=True, timeout=2
                )
                m = re.search(pat, out)
                if m:
                    w, h = int(m.group(1)), int(m.group(2))
                    if 1024 <= w <= 3840 and 720 <= h <= 2160:
                        return w, h
            except Exception:
                pass
    return default


@contextmanager
def virtual_display(run_dir=None):
    """Start an isolated Xvfb (falling back to xpra only if x11vnc is absent) and set DISPLAY."""
    xvfb = shutil.which("Xvfb")
    if not xvfb:
        raise RuntimeError("Xvfb is not installed. Install it (e.g. sudo apt install xvfb) to use Virtual display.")
    x11vnc = shutil.which("x11vnc")
    xpra = shutil.which("xpra")
    w, h = detect_screen_size()
    geom = f"{w}x{h}x24"
    n = find_free_display()
    disp = f":{n}"
    sock = Path(f"/tmp/.X11-unix/X{n}")
    log_path = (Path(run_dir) / "vdisplay.log") if run_dir else None

    proc = None
    backend = None
    xpra_conf_dir = None
    log_file = open(log_path, "a", encoding="utf-8") if log_path else None
    sink = log_file if log_file is not None else subprocess.DEVNULL

    def _stop_proc(p, disp_name, kind):
        if kind == "xpra" and xpra:
            try:
                subprocess.run([xpra, "stop", disp_name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
            except Exception:
                pass
        if p is not None and p.poll() is None:
            try:
                p.terminate()
                p.wait(timeout=3)
            except Exception:
                try:
                    p.kill()
                    p.wait(timeout=2)
                except Exception:
                    pass

    try:
        if xpra and not x11vnc:
            xpra_conf_dir = tempfile.TemporaryDirectory(prefix="switchboard_xpra_")
            conf_sub = Path(xpra_conf_dir.name) / "xpra"
            conf_sub.mkdir(parents=True, exist_ok=True)
            (conf_sub / "xpra.conf").write_text("start =\n", encoding="utf-8")
            xpra_env = dict(os.environ, XDG_CONFIG_HOME=xpra_conf_dir.name)
            cmd = [
                xpra, "start", disp,
                "--daemon=no",
                "--systemd-run=no",
                "--mdns=no",
                "--pulseaudio=no",
                "--printing=no",
                "--notifications=no",
                "--bell=no",
                "--webcam=no",
                "--speaker=no",
                "--microphone=no",
                "--start-new-commands=no",
                "--html=off",
                "--dbus-proxy=no",
                "--system-tray=no",
                f"--xvfb={xvfb} +extension Composite -screen 0 {geom} -nolisten tcp -noreset",
            ]
            proc = subprocess.Popen(cmd, env=xpra_env, stdin=subprocess.DEVNULL, stdout=sink, stderr=subprocess.STDOUT, start_new_session=True)
            if _wait_x_socket(sock, proc, 6.0):
                backend = "xpra"
            else:
                _stop_proc(proc, disp, "xpra")
                proc = None

        if backend is None:
            cmd = [xvfb, disp, "-screen", "0", geom, "-nolisten", "tcp", "-noreset"]
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=sink, stderr=subprocess.STDOUT, start_new_session=True)
            if _wait_x_socket(sock, proc, 5.0):
                backend = "xvfb"
            else:
                _stop_proc(proc, disp, "xvfb")
                proc = None
                raise RuntimeError("Could not start a virtual X11 display (Xvfb/xpra).")

        old_display = os.environ.get("DISPLAY")
        os.environ["DISPLAY"] = disp
        try:
            yield {"display": disp, "backend": backend, "pid": proc.pid, "size": f"{w}x{h}"}
        finally:
            if old_display is None:
                os.environ.pop("DISPLAY", None)
            else:
                os.environ["DISPLAY"] = old_display
    finally:
        if proc is not None or backend == "xpra":
            _stop_proc(proc, disp, backend)
        if xpra_conf_dir is not None:
            try:
                xpra_conf_dir.cleanup()
            except Exception:
                pass
        if log_file is not None:
            try:
                log_file.close()
            except Exception:
                pass
