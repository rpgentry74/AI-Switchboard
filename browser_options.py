"""Browser connection and isolated virtual display helpers for the relay."""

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
# Virtual X11 display (Xvfb / x11vnc / xpra) so Chrome stays off desktop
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
