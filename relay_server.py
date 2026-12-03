#!/usr/bin/env python3
"""Local web page for the relay.  Run:  python3 relay_server.py
Then open http://127.0.0.1:8765 in your normal browser.

Only accepts connections from this computer. Starts relay_engine.py as a
separate process for each run; the relay does all the browser work.
Standard library only.
"""

import argparse
import atexit
import json
import logging
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import relay_engine as engine


log = logging.getLogger(__name__)


BASE_DIR = Path(__file__).resolve().parent
UI_FILE = BASE_DIR / "relay_ui.html"
LAST_FILE = BASE_DIR / "relay_last.json"
PID_FILE = BASE_DIR / "relay_server.pid"
PROFILE_DIR = os.environ.get(
    "SWITCHBOARD_CHROME_PROFILE",
    str(BASE_DIR / "browser_profiles" / "chrome"),
)
CHROME_BIN = os.environ.get("SWITCHBOARD_CHROME", "/usr/bin/google-chrome")
CHROME_PROFILE = "Default"
COMMANDS = {"resume", "end", "resend", "was_sent", "read_now", "retry_read",
            "paste_reply", "skip", "show_tab", "peek", "check_again", "start_anyway"}
PRESETS_DIR = BASE_DIR / "presets"
NOVNC_WEB = Path("/usr/share/novnc")

lock = threading.Lock()
active = {"proc": None, "dir": None}
viewer = {"display": None, "vnc_proc": None, "ws_proc": None, "vnc_port": None, "ws_port": None}
worker = {
    "proc": None,
    "busy": False,
    "use_virtual": None,
    "virtual_display": None,
    "virtual_backend": None,
    "size": None,
}


def detect_capabilities():
    """Return available virtual display / live viewer backends on this machine."""
    xvfb = bool(shutil.which("Xvfb"))
    x11vnc = bool(shutil.which("x11vnc"))
    novnc = bool(shutil.which("websockify")) and (NOVNC_WEB / "vnc.html").is_file()
    vncviewer = bool(shutil.which("vncviewer") or shutil.which("tigervncviewer"))
    xpra = bool(shutil.which("xpra"))
    live_mode = (
        "vncviewer" if (x11vnc and vncviewer) else
        "novnc" if (x11vnc and novnc) else
        "xpra" if (xpra and not x11vnc) else
        None
    )
    return {
        "xvfb": xvfb,
        "x11vnc": x11vnc,
        "novnc": novnc,
        "vncviewer": vncviewer,
        "xpra": xpra,
        "live_mode": live_mode,
    }


def _find_free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_tcp_port(port, proc, timeout=4.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return False
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.15):
                return True
        except OSError:
            time.sleep(0.1)
    return False


def _terminate_proc(p):
    if p is None or p.poll() is not None:
        return
    try:
        p.terminate()
        p.wait(timeout=2)
    except Exception:
        try:
            p.kill()
            p.wait(timeout=1)
        except Exception:
            pass


def stop_viewer():
    """Stop any temporary x11vnc / websockify proxy processes."""
    _terminate_proc(viewer.get("ws_proc"))
    _terminate_proc(viewer.get("vnc_proc"))
    for k in viewer:
        viewer[k] = None


atexit.register(stop_viewer)


def _ensure_x11vnc(disp):
    """Ensure a localhost-only x11vnc server is running for `disp`; return (port, err)."""
    if (viewer.get("display") == disp
            and viewer.get("vnc_proc") is not None
            and viewer["vnc_proc"].poll() is None):
        return viewer["vnc_port"], None
    stop_viewer()
    x11vnc = shutil.which("x11vnc")
    if not x11vnc:
        return None, "x11vnc is not installed (sudo apt install x11vnc)."
    vnc_port = _find_free_port()
    proc = subprocess.Popen(
        [
            x11vnc, "-display", disp,
            "-listen", "127.0.0.1", "-localhost",
            "-rfbport", str(vnc_port),
            "-nopw", "-shared", "-forever",
            "-noxdamage", "-wait", "10", "-defer", "10", "-quiet",
        ],
        cwd=BASE_DIR,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    if not _wait_tcp_port(vnc_port, proc, 4.0):
        _terminate_proc(proc)
        return None, f"x11vnc failed to start on display {disp}."
    viewer["display"] = disp
    viewer["vnc_proc"] = proc
    viewer["vnc_port"] = vnc_port
    return vnc_port, None


# ----- helpers ---------------------------------------------------------

def read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return default


def read_live_rounds(run_dir):
    if not run_dir:
        return None
    p = run_dir / "rounds"
    if not p.exists():
        return None
    try:
        n = int(p.read_text(encoding="utf-8").strip())
        return n if n >= 1 else None
    except (OSError, ValueError):
        return None


def safe_name(name):
    name = Path(name or "file.txt").name
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._") or "file.txt"
    return name[:80]


def run_dir_for(run_id):
    if not run_id or not re.fullmatch(r"[A-Za-z0-9_.-]+", run_id):
        return None
    path = engine.RUNS_DIR / run_id
    return path if path.is_dir() else None


def _write_status(run_dir, status):
    tmp = run_dir / "status.json.tmp"
    tmp.write_text(json.dumps(status, ensure_ascii=False), encoding="utf-8")
    tmp.replace(run_dir / "status.json")


def pid_alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except Exception:
        return False


def _proc_state(pid):
    try:
        raw = Path(f"/proc/{int(pid)}/stat").read_text(encoding="utf-8", errors="replace")
        rparen = raw.rfind(")")
        if rparen >= 0 and len(raw) > rparen + 2:
            return raw[rparen + 2]
    except Exception:
        pass
    return None


def _proc_cmdline(pid):
    try:
        raw = Path(f"/proc/{int(pid)}/cmdline").read_bytes()
        if not raw:
            return []
        return [part for part in raw.decode("utf-8", errors="replace").split("\x00") if part]
    except Exception:
        return None


def is_relay_pid(pid, include_worker=True):
    if not pid or not pid_alive(pid):
        return False
    if _proc_state(pid) == "Z":
        return False
    cmd = _proc_cmdline(pid)
    if cmd is not None:
        joined = " ".join(cmd)
        if "relay_engine.py" in joined or "relay_test.py" in joined:
            return True
        return include_worker and "browser_worker.py" in joined
    return True


def _iter_proc_cmdlines():
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return
    me = os.getpid()
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        p = int(entry.name)
        if p == me or _proc_state(p) == "Z":
            continue
        cmd = _proc_cmdline(p)
        if cmd:
            yield p, cmd


def list_relay_pids(include_managed_worker=True):
    pids = []
    managed_pid = worker["proc"].pid if (not include_managed_worker and worker_alive()) else None
    for p, cmd in _iter_proc_cmdlines():
        if managed_pid is not None and p == managed_pid:
            continue
        joined = " ".join(cmd)
        if "relay_engine.py" in joined or "relay_test.py" in joined or "browser_worker.py" in joined:
            pids.append(p)
    return sorted(pids)


def _is_shell_cmd(cmd):
    exe = Path(cmd[0]).name.lower() if cmd else ""
    return exe in {"sh", "bash", "zsh", "dash", "grep", "rg", "pkill", "pgrep", "ps"}


def list_profile_chrome_pids(include_connect=True):
    pids = []
    needle = PROFILE_DIR
    for p, cmd in _iter_proc_cmdlines():
        joined = " ".join(cmd)
        if needle not in joined:
            continue
        if ("relay_server.py" in joined or "relay_engine.py" in joined
                or "relay_test.py" in joined or "browser_worker.py" in joined or _is_shell_cmd(cmd)):
            continue
        if not include_connect and "--remote-debugging-port=9222" in joined:
            continue
        pids.append(p)
    return sorted(pids)


def has_connect_chrome():
    needle = PROFILE_DIR
    for _, cmd in _iter_proc_cmdlines():
        joined = " ".join(cmd)
        if needle in joined and "--remote-debugging-port=9222" in joined and not _is_shell_cmd(cmd):
            return True
    return False


def terminate_pids(pids, timeout=6.0):
    alive = [int(p) for p in pids if pid_alive(p) and _proc_state(p) != "Z"]
    if not alive:
        return 0
    for p in alive:
        try:
            os.kill(p, signal.SIGTERM)
        except OSError:
            pass
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        alive = [p for p in alive if pid_alive(p) and _proc_state(p) != "Z"]
        if not alive:
            return len(pids)
        time.sleep(0.15)
    for p in alive:
        try:
            os.kill(p, signal.SIGKILL)
        except OSError:
            pass
    kill_deadline = time.monotonic() + 2.0
    while time.monotonic() < kill_deadline:
        alive = [p for p in alive if pid_alive(p) and _proc_state(p) != "Z"]
        if not alive:
            break
        time.sleep(0.1)
    return len(pids)


def worker_alive():
    proc = worker["proc"]
    return proc is not None and proc.poll() is None


def _clear_worker_locked():
    worker.update({
        "proc": None,
        "busy": False,
        "use_virtual": None,
        "virtual_display": None,
        "virtual_backend": None,
        "size": None,
    })


def _clear_worker_and_runs_locked():
    _clear_worker_locked()
    stop_viewer()
    reconcile_stale_runs()


def _stop_worker_locked(force=False):
    stop_viewer()
    proc = worker["proc"]
    if proc is not None and proc.poll() is None:
        if not force:
            try:
                if proc.stdin and not proc.stdin.closed:
                    proc.stdin.write(json.dumps({"cmd": "shutdown"}) + "\n")
                    proc.stdin.flush()
                    proc.stdin.close()
                    proc.wait(timeout=6)
            except Exception as err:
                log.debug("Graceful worker shutdown failed: %s", err)
        if proc.poll() is None:
            terminate_pids([proc.pid], timeout=4.0)
    _clear_worker_and_runs_locked()


def stop_worker(force=False):
    with lock:
        _stop_worker_locked(force=force)


def _worker_reader(proc, ready_ev, startup):
    """Consume JSON lines emitted by browser_worker.py without holding `lock` on wait."""
    try:
        for raw in iter(proc.stdout.readline, ""):
            line = raw.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                log.debug("Non-JSON line from worker: %s", line)
                continue
            kind = ev.get("event")
            if kind == "ready":
                startup["info"] = ev
                ready_ev.set()
            elif kind == "error":
                if not ready_ev.is_set():
                    startup["error"] = ev.get("error") or "Worker startup failed."
                    ready_ev.set()
                else:
                    with lock:
                        if worker["proc"] is proc:
                            worker["busy"] = False
            elif kind == "run_done":
                with lock:
                    if worker["proc"] is proc:
                        worker["busy"] = False
            elif kind in {"browser_closed", "closed"}:
                break
    except Exception as err:
        log.debug("Worker reader exited: %s", err)
    finally:
        if not ready_ev.is_set():
            startup.setdefault("error", "Persistent browser worker exited before becoming ready.")
            ready_ev.set()
        with lock:
            if worker["proc"] is proc:
                _clear_worker_and_runs_locked()


def _ensure_worker_locked(use_virtual):
    """Ensure the persistent Patchright worker is running with matching display mode."""
    if worker_alive():
        if worker["busy"]:
            return 409, {"error": "A relay run is currently active.", "can_cleanup": True}
        if worker["use_virtual"] == bool(use_virtual):
            return 200, None
        _stop_worker_locked()

    if list_profile_chrome_pids(include_connect=True):
        return 409, {
            "error": "A dedicated Chrome window is already open on browser_profiles/chrome. "
                     "Close it (or click 'Clean up instances') before starting.",
            "can_cleanup": True,
        }

    engine.RUNS_DIR.mkdir(exist_ok=True)
    cmd = [
        sys.executable, "-u", str(BASE_DIR / "browser_worker.py"),
        "--virtual" if use_virtual else "--no-virtual",
        "--log-dir", str(engine.RUNS_DIR),
    ]
    worker_log_path = engine.RUNS_DIR / "worker.log"
    with worker_log_path.open("a", encoding="utf-8") as worker_log:
        proc = subprocess.Popen(
            cmd,
            cwd=BASE_DIR,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=worker_log,
            text=True,
            start_new_session=True,
        )
    ready_ev = threading.Event()
    startup = {}
    reader = threading.Thread(target=_worker_reader, args=(proc, ready_ev, startup), daemon=True)
    reader.start()

    if not ready_ev.wait(timeout=25.0):
        terminate_pids([proc.pid], timeout=4.0)
        return 500, {"error": "Timed out starting the persistent browser worker."}

    if startup.get("error") or "info" not in startup:
        terminate_pids([proc.pid], timeout=4.0)
        return 500, {"error": startup.get("error", "Persistent browser worker failed to start.")}

    info = startup["info"]
    worker.update({
        "proc": proc,
        "busy": False,
        "use_virtual": bool(use_virtual),
        "virtual_display": info.get("virtual_display"),
        "virtual_backend": info.get("virtual_backend"),
        "size": info.get("size"),
    })
    return 200, None


def active_status():
    return read_json(active["dir"] / "status.json", {}) if active["dir"] else {}


def process_alive():
    status = active_status()
    if status.get("state") in engine.TERMINAL | {"closed"}:
        return False
    if worker_alive() and worker["busy"]:
        return True
    proc = active["proc"]
    if proc is not None:
        return proc.poll() is None
    # Server restarted: verify the recorded pid is really a live relay_engine.py.
    if active["dir"]:
        return bool(status.get("pid")) and is_relay_pid(status["pid"])
    return False


def find_running_run():
    """After a server restart, find a run that is still going."""
    if not engine.RUNS_DIR.exists():
        return None
    for d in sorted(engine.RUNS_DIR.iterdir(), reverse=True):
        if not d.is_dir():
            continue
        status = read_json(d / "status.json", {})
        if status.get("state") in engine.TERMINAL | {"closed"}:
            continue
        if status.get("pid") and is_relay_pid(status["pid"]):
            return d
    return None


def find_finished_browser_runs():
    """Find terminal runs whose dedicated Chrome window is still open under a live relay_engine.py."""
    found = []
    if not engine.RUNS_DIR.exists():
        return found
    for d in sorted(engine.RUNS_DIR.iterdir(), reverse=True):
        if not d.is_dir():
            continue
        status = read_json(d / "status.json", {})
        if status.get("state") not in engine.TERMINAL or not status.get("browser_open"):
            continue
        pid = status.get("pid")
        if pid and is_relay_pid(pid, include_worker=False):
            found.append((d, status))
    return found


def reconcile_stale_runs():
    """Clear stale running/browser_open flags in status.json when the PID is dead."""
    if not engine.RUNS_DIR.exists():
        return
    live_proc = active["proc"] if (active["proc"] is not None and active["proc"].poll() is None) else None
    busy_dir = active["dir"] if (live_proc is not None or (worker_alive() and worker["busy"])) else None
    for d in engine.RUNS_DIR.iterdir():
        if not d.is_dir():
            continue
        if busy_dir is not None and d == busy_dir:
            continue
        status = read_json(d / "status.json")
        if not isinstance(status, dict) or not status:
            continue
        pid = status.get("pid")
        if pid and is_relay_pid(pid):
            continue
        state_val = status.get("state")
        if state_val not in engine.TERMINAL | {"closed"}:
            updated = dict(status)
            updated.update({
                "state": "stopped",
                "termination": "user_stopped",
                "browser_open": False,
                "updated": engine.now(),
                "detail": "Previous process ended unexpectedly (cleaned up)",
                "closing_note": "[SESSION CLOSED: Stopped by user — Previous process ended unexpectedly]",
            })
            _write_status(d, updated)
        elif status.get("browser_open"):
            updated = dict(status)
            updated["browser_open"] = False
            updated["updated"] = engine.now()
            _write_status(d, updated)


def close_finished_proc(proc, timeout=8):
    """Release a finished run waiting at 'Press Enter to close the browser...'."""
    try:
        if proc.stdin and not proc.stdin.closed:
            proc.stdin.write("\n")
            proc.stdin.flush()
            proc.stdin.close()
    except OSError:
        pass
    try:
        proc.wait(timeout=min(5, timeout))
        return None
    except subprocess.TimeoutExpired:
        pass
    try:
        proc.terminate()
    except OSError:
        pass
    try:
        proc.wait(timeout=timeout)
        return None
    except subprocess.TimeoutExpired:
        return "The previous run finished, but its browser is still closing. Use 'Clean up instances' or close Chrome and try again."


def close_orphaned_finished_browsers():
    """Close finished relay_engine.py processes waiting to close Chrome after a server restart."""
    runs = find_finished_browser_runs()
    if not runs:
        return 0
    pids = [int(st["pid"]) for _, st in runs if st.get("pid")]
    terminate_pids(pids, timeout=6.0)
    closed = 0
    for d, st in runs:
        if not is_relay_pid(st.get("pid")):
            updated = dict(st)
            updated["browser_open"] = False
            updated["updated"] = engine.now()
            _write_status(d, updated)
            closed += 1
    return closed


def prepare_files(settings, files, folder):
    """Write included files into folder/inputs and point settings at them."""
    paths = []
    if files:
        inputs = folder / "inputs"
        inputs.mkdir(parents=True, exist_ok=True)
        for f in files:
            name = safe_name(f.get("name"))
            (inputs / name).write_text(f.get("text", ""), encoding="utf-8")
            paths.append(f"inputs/{name}")
    settings["include_files"] = paths
    return settings


def list_runs():
    runs = []
    if engine.RUNS_DIR.exists():
        for d in sorted(engine.RUNS_DIR.iterdir(), reverse=True):
            if not d.is_dir():
                continue
            s = read_json(d / "settings.json", {})
            status = read_json(d / "status.json", {})
            try:
                labels = [engine.label(engine.normalize(s), i)
                          for i in range(len(s.get("positions", [])))]
            except Exception:
                labels = []
            first = last = None
            events_file = d / "events.jsonl"
            if events_file.exists():
                lines = events_file.read_text(encoding="utf-8").splitlines()
                try:
                    first = json.loads(lines[0])["t"] if lines else None
                    last = json.loads(lines[-1])["t"] if lines else None
                except Exception:
                    pass
            try:
                minutes = round((datetime.fromisoformat(last)
                                 - datetime.fromisoformat(first)).total_seconds() / 60)
            except Exception:
                minutes = None
            runs.append({
                "id": d.name,
                "minutes": minutes,
                "name": s.get("name", ""),
                "state": status.get("state", "unknown"),
                "termination": status.get("termination"),
                "rounds": read_live_rounds(d) or status.get("rounds_total") or (engine.normalize(s)["rounds_total"] if s else None),
                "old_numbering": bool(s) and "rounds_total" not in s,
                "labels": labels,
                "test": s.get("test_mode", False),
            })
    return runs


# ----- actions ---------------------------------------------------------

def start(body):
    with lock:
        reconcile_stale_runs()
        if process_alive():
            return 409, {
                "error": "Another relay instance is still open (running, paused, or waiting). "
                         "End it on the Run tab or clean up background instances first.",
                "can_cleanup": True,
            }

        settings = engine.normalize(body.get("settings", {}))
        files = body.get("files", [])
        settings["include_files"] = [f"inputs/{safe_name(f.get('name'))}" for f in files]

        # Validate with files present so the prompt-or-files check works.
        problems = engine.validate(settings)
        if problems:
            return 400, {"error": "Settings problems", "problems": problems}

        proc = active["proc"]
        if proc is not None and proc.poll() is None:
            err = close_finished_proc(proc)
            if err:
                return 409, {"error": err, "can_cleanup": True}
            active["proc"] = None

        close_orphaned_finished_browsers()
        stop_viewer()

        if not settings["test_mode"] and settings["browser"]["browser"] == "launch":
            if list_relay_pids(include_managed_worker=False):
                return 409, {
                    "error": "Another relay instance is still running in the background. "
                             "Clean up background instances before starting.",
                    "can_cleanup": True,
                }
            want_virtual = bool(settings["browser"].get("virtual_display"))
            use_virtual = want_virtual and bool(shutil.which("Xvfb"))
            code, err = _ensure_worker_locked(use_virtual)
            if code != 200:
                return code, err

            run_dir = engine.new_run_dir(settings.get("name", ""))
            prepare_files(settings, files, run_dir)
            (run_dir / "settings.json").write_text(
                json.dumps(settings, indent=2, ensure_ascii=False), encoding="utf-8")
            LAST_FILE.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")

            log_path = run_dir / "log.txt"
            if want_virtual and not use_virtual:
                log_path.write_text(
                    "Virtual display requested, but Xvfb is not installed; falling back to normal Chrome.\n",
                    encoding="utf-8",
                )
            else:
                log_path.write_text("", encoding="utf-8")

            worker["busy"] = True
            active["proc"], active["dir"] = None, run_dir
            try:
                worker["proc"].stdin.write(json.dumps({"cmd": "run", "run_dir": str(run_dir)}) + "\n")
                worker["proc"].stdin.flush()
            except Exception as exc:
                worker["busy"] = False
                return 500, {"error": f"Failed to start run in persistent worker: {exc}"}
            return 200, {"run": run_dir.name}

        if worker_alive():
            if worker["busy"]:
                return 409, {
                    "error": "Another relay instance is still open (running, paused, or waiting). "
                             "End it on the Run tab or clean up background instances first.",
                    "can_cleanup": True,
                }
            _stop_worker_locked()

        if list_relay_pids():
            return 409, {
                "error": "Another relay instance is still running in the background. "
                         "Clean up background instances before starting.",
                "can_cleanup": True,
            }

        if not settings["test_mode"] and settings["browser"]["browser"] == "launch" and list_profile_chrome_pids(include_connect=True):
            return 409, {
                "error": "A dedicated Chrome window is already open on browser_profiles/chrome. "
                         "Close it (or click 'Clean up instances') before starting in Launch mode.",
                "can_cleanup": True,
            }

        run_dir = engine.new_run_dir(settings.get("name", ""))
        prepare_files(settings, files, run_dir)
        (run_dir / "settings.json").write_text(
            json.dumps(settings, indent=2, ensure_ascii=False), encoding="utf-8")
        LAST_FILE.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")

        with open(run_dir / "log.txt", "w", encoding="utf-8") as log_f:
            proc = subprocess.Popen(
                [sys.executable, "-u", str(BASE_DIR / "relay_engine.py"),
                 "--run", str(run_dir)],
                cwd=BASE_DIR, stdin=subprocess.PIPE,
                stdout=log_f, stderr=subprocess.STDOUT, text=True,
                start_new_session=True,  # Ctrl+C on the server won't kill a run
            )
        active["proc"], active["dir"] = proc, run_dir
        return 200, {"run": run_dir.name}


def preview(body):
    settings = engine.normalize(body.get("settings", {}))
    with tempfile.TemporaryDirectory() as tmp:
        prepare_files(settings, body.get("files", []), Path(tmp))
        problems = engine.validate(settings)
        result = engine.preview(settings, Path(tmp), engine.history_stats())
    result["problems"] = problems
    return 200, result


def control_file(name, create=True):
    if not active["dir"]:
        return 400, {"error": "No active run."}
    path = active["dir"] / name
    if create:
        path.touch()
    else:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
    return 200, {"ok": True}


def command(body):
    if not active["dir"] or not process_alive():
        return 400, {"error": "No run is going."}
    cmd = body.get("cmd")
    if cmd not in COMMANDS:
        return 400, {"error": f"Unknown command: {cmd}"}
    data = {"cmd": cmd}
    if cmd == "paste_reply" and not str(body.get("message") or "").strip():
        return 400, {"error": "Paste a non-empty reply before continuing."}
    if "message" in body and body["message"] is not None:
        data["message"] = str(body["message"])
    if body.get("timeout") is not None:
        try:
            data["timeout"] = max(30, int(body["timeout"]))
        except (TypeError, ValueError):
            return 400, {"error": "Timeout must be a number of seconds."}
        data["persist"] = bool(body.get("persist"))
    if isinstance(body.get("timeouts"), list):
        try:
            data["timeouts"] = [max(30, int(t)) for t in body["timeouts"]]
        except (TypeError, ValueError):
            return 400, {"error": "Timeouts must be numbers of seconds."}
    if isinstance(body.get("notes"), list):
        data["notes"] = [str(n) for n in body["notes"]]
    tmp = active["dir"] / "control.json.tmp"
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(active["dir"] / "control.json")
    return 200, {"ok": True}


def set_rounds(body):
    with lock:
        if not active["dir"] or not process_alive():
            return 400, {"error": "No run is going."}
        d = active["dir"]
        status = read_json(d / "status.json", {})
        settings = read_json(d / "settings.json", {})
        current_total = (
            read_live_rounds(d)
            or status.get("rounds_total")
            or (engine.normalize(settings)["rounds_total"] if settings else 1)
        )
        min_rounds = max(1, int(status.get("round") or 1))

        if body.get("delta") is not None:
            try:
                target = current_total + int(body["delta"])
            except (TypeError, ValueError):
                return 400, {"error": "Delta must be a whole number."}
        elif body.get("rounds_total") is not None:
            try:
                target = int(body["rounds_total"])
            except (TypeError, ValueError):
                return 400, {"error": "Rounds must be a whole number."}
        else:
            return 400, {"error": "Provide rounds_total or delta."}

        if target < min_rounds:
            return 400, {
                "error": f"Already on round {min_rounds}. "
                         f"Set rounds to at least {min_rounds} "
                         "(or use Stop at next handoff)."
            }

        tmp = d / "rounds.tmp"
        tmp.write_text(f"{target}\n", encoding="utf-8")
        tmp.replace(d / "rounds")
        return 200, {"ok": True, "rounds_total": target}


def close_browser():
    with lock:
        stop_viewer()
        if worker_alive():
            if worker["busy"]:
                return 409, {"error": "Cannot close the browser while a relay run is active."}
            _stop_worker_locked()
            return 200, {"ok": True}
    proc = active["proc"]
    if proc is not None and proc.poll() is None:
        try:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.write("\n")
                proc.stdin.flush()
                proc.stdin.close()
        except Exception as e:
            if proc.poll() is not None:
                return 200, {"ok": True}
            return 500, {"error": str(e)}
        return 200, {"ok": True}
    if close_orphaned_finished_browsers() > 0:
        return 200, {"ok": True}
    return 400, {"error": "The relay isn't waiting to close."}


def _requested_browser_settings(body):
    req = (body or {}).get("browser") if isinstance(body, dict) else None
    if isinstance(req, dict):
        return engine.normalize({"browser": req})["browser"]
    last = read_json(LAST_FILE, {}) or {}
    if isinstance(last, dict) and isinstance(last.get("settings"), dict):
        return engine.normalize(last["settings"])["browser"]
    return engine.effective_browser_defaults()


def open_browser(body=None):
    """Open the live virtual display or launch/focus the persistent Switchboard Chrome."""
    with lock:
        reconcile_stale_runs()
        d = active["dir"]
        st = read_json(d / "status.json", {}) if d else {}
        if st.get("virtual_display") and (process_alive() or st.get("browser_open")):
            caps = detect_capabilities()
            backend = st.get("virtual_backend")
            if ((backend == "xpra" and caps["xpra"])
                    or (backend == "xvfb" and caps["x11vnc"] and (caps["novnc"] or caps["vncviewer"]))):
                code, res = _attach_display_locked()
                if code == 200:
                    return 200, {**res, "attached_virtual": True}
                return code, res
            return 409, {
                "error": "This run is using a virtual display without a live viewer installed. "
                         "Use Peek in the top bar, or run: sudo apt install tigervnc-viewer"
            }

        b = _requested_browser_settings(body)
        if b["browser"] == "launch":
            want_virtual = bool(b.get("virtual_display"))
            use_virtual = want_virtual and bool(shutil.which("Xvfb"))
            was_running = worker_alive()
            code, err = _ensure_worker_locked(use_virtual)
            if code != 200:
                return code, err
            if worker["virtual_display"]:
                caps = detect_capabilities()
                backend = worker["virtual_backend"]
                if ((backend == "xpra" and caps["xpra"])
                        or (backend == "xvfb" and caps["x11vnc"] and (caps["novnc"] or caps["vncviewer"]))):
                    vcode, vres = _attach_display_locked()
                    if vcode == 200:
                        return 200, {**vres, "attached_virtual": True, "persistent": True}
                    return vcode, vres
            return 200, {
                "ok": True,
                "persistent": True,
                "already_running": was_running,
                "virtual_display": worker["virtual_display"],
            }

        chrome = shutil.which(CHROME_BIN) or (CHROME_BIN if os.path.isfile(CHROME_BIN) else None)
        if not chrome:
            return 500, {
                "error": f"Chrome not found at {CHROME_BIN}. Set SWITCHBOARD_CHROME or install Google Chrome."
            }
        if process_alive() and not has_connect_chrome():
            return 409, {
                "error": "A relay run is currently active in Launch mode. "
                         "Wait for it to finish, or use Show tab / Peek in the top bar."
            }
        was_running = bool(list_profile_chrome_pids(include_connect=True))
        was_connect = has_connect_chrome()
        Path(PROFILE_DIR).mkdir(parents=True, exist_ok=True)
        cmd = [
            chrome,
            "--remote-debugging-port=9222",
            f"--user-data-dir={PROFILE_DIR}",
            f"--profile-directory={CHROME_PROFILE}",
        ]
        proc = subprocess.Popen(
            cmd,
            cwd=BASE_DIR,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        time.sleep(0.25)
        rc = proc.poll()
        if rc is not None and rc != 0:
            return 500, {
                "error": f"Chrome exited immediately (code {rc}). "
                         "Check that a desktop display is available and Chrome can start."
            }
        return 200, {
            "ok": True,
            "already_running": was_running,
            "connect_chrome": True if not was_running else was_connect,
            "profile": PROFILE_DIR,
        }


def _attach_display_locked(body=None):
    """Attach an interactive live viewer (noVNC / vncviewer / xpra) to the virtual display."""
    d = active["dir"]
    st = read_json(d / "status.json", {}) if d else {}
    if worker_alive() and worker.get("virtual_display"):
        disp = worker["virtual_display"]
        backend = worker["virtual_backend"]
    elif st.get("virtual_display") and (process_alive() or st.get("browser_open")):
        disp = st.get("virtual_display")
        backend = st.get("virtual_backend")
    else:
        return 400, {"error": "No active run is using a virtual display."}
    if backend == "xpra":
        xpra = shutil.which("xpra")
        if not xpra:
            return 500, {"error": "xpra is not installed."}
        cmd = [
            xpra, "attach", disp,
            "--opengl=no",
            "--notifications=no",
            "--bell=no",
            "--speaker=no",
            "--microphone=no",
            "--printing=no",
            "--tray=no",
            "--system-tray=no",
        ]
        proc = subprocess.Popen(
            cmd,
            cwd=BASE_DIR,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        time.sleep(0.25)
        rc = proc.poll()
        if rc is not None and rc != 0:
            return 500, {"error": f"xpra attach exited immediately (code {rc})."}
        return 200, {"ok": True, "mode": "xpra", "display": disp}

    if backend == "xvfb":
        caps = detect_capabilities()
        mode = (body or {}).get("mode") or "auto"
        use_vncviewer = (mode == "vncviewer") or (mode == "auto" and caps["vncviewer"])
        use_novnc = (mode == "novnc") or (mode == "auto" and not use_vncviewer and caps["novnc"])
        if use_novnc:
            if not caps["novnc"]:
                return 400, {"error": "Embedded viewer needs noVNC and websockify. Run: sudo apt install novnc websockify"}
            vnc_port, err = _ensure_x11vnc(disp)
            if err:
                return 500, {"error": err}
            if viewer.get("ws_proc") is not None and viewer["ws_proc"].poll() is None and viewer.get("display") == disp:
                ws_port = viewer["ws_port"]
            else:
                _terminate_proc(viewer.get("ws_proc"))
                ws_port = _find_free_port()
                ws_proc = subprocess.Popen(
                    [
                        shutil.which("websockify"),
                        "--web", str(NOVNC_WEB),
                        f"127.0.0.1:{ws_port}",
                        f"127.0.0.1:{vnc_port}",
                    ],
                    cwd=BASE_DIR,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                if not _wait_tcp_port(ws_port, ws_proc, 4.0):
                    _terminate_proc(ws_proc)
                    return 500, {"error": "websockify failed to start."}
                viewer["ws_proc"] = ws_proc
                viewer["ws_port"] = ws_port
            return 200, {
                "ok": True,
                "mode": "novnc",
                "display": disp,
                "url": f"http://127.0.0.1:{ws_port}/vnc.html?autoconnect=true&resize=scale&path=websockify",
                "can_native": caps["vncviewer"],
            }
        if use_vncviewer:
            vnc_bin = shutil.which("vncviewer") or shutil.which("tigervncviewer")
            if not vnc_bin:
                return 400, {"error": "Native viewer needs tigervnc-viewer. Run: sudo apt install tigervnc-viewer"}
            vnc_port, err = _ensure_x11vnc(disp)
            if err:
                return 500, {"error": err}
            proc = subprocess.Popen(
                [vnc_bin, f"127.0.0.1::{vnc_port}"],
                cwd=BASE_DIR,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            time.sleep(0.25)
            rc = proc.poll()
            if rc is not None and rc != 0:
                return 500, {"error": f"vncviewer exited immediately (code {rc})."}
            return 200, {"ok": True, "mode": "vncviewer", "display": disp}
        return 400, {
            "error": "No live viewer is installed yet. Run: sudo apt install tigervnc-viewer "
                     "(for a native window) or sudo apt install novnc websockify (for embedded Firefox view)."
        }

    return 400, {"error": f"Unsupported virtual display backend: {backend}"}


def attach_display(body=None):
    with lock:
        return _attach_display_locked(body)


def detach_display():
    with lock:
        stop_viewer()
        return 200, {"ok": True}


def cleanup(body=None):
    with lock:
        stop_viewer()
        closed_relays = 0
        if worker_alive():
            _stop_worker_locked(force=True)
            closed_relays += 1
        proc = active["proc"]
        if proc is not None and proc.poll() is None:
            try:
                if active_status().get("state") in engine.TERMINAL and proc.stdin and not proc.stdin.closed:
                    proc.stdin.write("\n")
                    proc.stdin.flush()
                    proc.stdin.close()
                    proc.wait(timeout=3)
                    closed_relays += 1
            except Exception:
                pass
            if proc.poll() is None:
                terminate_pids([proc.pid], timeout=5.0)
                closed_relays += 1
        active["proc"] = None

        relay_pids = list_relay_pids()
        closed_relays += terminate_pids(relay_pids, timeout=5.0)

        include_connect = bool((body or {}).get("include_connect_chrome", True))
        chrome_pids = list_profile_chrome_pids(include_connect=include_connect)
        closed_chrome = terminate_pids(chrome_pids, timeout=5.0)

        st = active_status()
        disp = st.get("virtual_display")
        if disp and st.get("virtual_backend") == "xpra" and shutil.which("xpra"):
            try:
                subprocess.run(["xpra", "stop", disp], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
            except Exception:
                pass

        reconcile_stale_runs()
        return 200, {
            "ok": True,
            "closed_relays": closed_relays,
            "closed_chrome": closed_chrome,
        }


def state():
    d = active["dir"]
    if d is not None:
        raw_st = read_json(d / "status.json", {})
        if raw_st and (raw_st.get("state") not in engine.TERMINAL | {"closed"} or raw_st.get("browser_open")):
            if not (active["proc"] is not None and active["proc"].poll() is None) and not (worker_alive() and worker["busy"]):
                pid = raw_st.get("pid")
                if not pid or not is_relay_pid(pid):
                    reconcile_stale_runs()
    status = read_json(d / "status.json", {}) if d else {}
    live_rounds = read_live_rounds(d) if d else None
    if live_rounds is not None:
        status["rounds_total"] = live_rounds
    w_alive = worker_alive()
    w_busy = bool(w_alive and worker["busy"])
    can_close = bool((w_alive and not w_busy) or (active["proc"] and active["proc"].poll() is None) or find_finished_browser_runs())
    return 200, {
        "run": d.name if d else None,
        "alive": process_alive(),
        "can_close": can_close,
        "worker": {
            "alive": w_alive,
            "busy": w_busy,
            "virtual_display": worker["virtual_display"] if w_alive else None,
            "virtual_backend": worker["virtual_backend"] if w_alive else None,
        },
        "instances": {
            "relays": len(list_relay_pids()),
            "chrome": len(list_profile_chrome_pids(include_connect=True)),
            "connect_chrome": has_connect_chrome(),
        },
        "status": status,
        "pause_requested": bool(d and (d / "pause").exists()),
        "stop_requested": bool(d and (d / "stop").exists()),
        "server_time": engine.now(),
        "last": read_json(LAST_FILE, None),
        "fill_ins": engine.FILL_INS,
        "adapters": engine.adapter_url_rules(),
        "capabilities": detect_capabilities(),
    }


def run_detail(run_id):
    d = run_dir_for(run_id)
    if not d:
        return 404, {"error": "No such run."}
    events = []
    events_file = d / "events.jsonl"
    if events_file.exists():
        for line in events_file.read_text(encoding="utf-8").splitlines():
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    code = sorted(p.name for p in (d / "code").glob("*")) if (d / "code").exists() else []
    inputs = []
    if (d / "inputs").exists():
        for p in sorted((d / "inputs").glob("*")):
            inputs.append({"name": p.name,
                           "text": p.read_text(encoding="utf-8", errors="replace")})
    status = read_json(d / "status.json", {})
    live_rounds = read_live_rounds(d)
    if live_rounds is not None:
        status["rounds_total"] = live_rounds
    return 200, {
        "id": d.name,
        "settings": read_json(d / "settings.json", {}),
        "status": status,
        "events": events,
        "code": code,
        "inputs": inputs,
    }


def log_text(run_id, offset):
    d = run_dir_for(run_id)
    if not d or not (d / "log.txt").exists():
        return 200, {"text": "", "offset": 0}
    data = (d / "log.txt").read_bytes()
    offset = max(0, min(offset, len(data)))
    return 200, {"text": data[offset:].decode("utf-8", errors="replace"),
                 "offset": len(data)}


def transcript_text(run_id):
    d = run_dir_for(run_id)
    if not d or not (d / "transcript.md").exists():
        return 200, {"text": "", "size": 0}
    text = (d / "transcript.md").read_text(encoding="utf-8", errors="replace")
    return 200, {"text": text, "size": len(text)}


def peek_image(run_id):
    d = run_dir_for(run_id)
    if not d or not (d / "peek.png").is_file():
        return 404, {"error": "No screenshot yet."}
    return 200, (d / "peek.png").read_bytes(), "image/png"


def stats():
    summary = engine.summarize_stats(engine.history_stats())
    suggestions = {}
    for site in engine.FIXED_TIMEOUTS:
        secs, source = engine.suggest_timeout(site, summary)
        suggestions[site] = {"seconds": secs, "source": source}
    return 200, {"sites": summary, "suggestions": suggestions,
                 "browser_defaults": engine.effective_browser_defaults(),
                 "adapters": engine.adapter_url_rules(),
                 "capabilities": detect_capabilities()}


# ----- presets: named, saved settings -----------------------------------

def preset_path(name):
    s = engine.slug(name)
    return PRESETS_DIR / f"{s}.json" if s else None


def list_presets():
    items = []
    if PRESETS_DIR.exists():
        for f in sorted(PRESETS_DIR.glob("*.json")):
            data = read_json(f, {})
            items.append({"id": f.stem, "name": data.get("name", f.stem)})
    return 200, {"presets": items}


def load_preset(pid):
    if not pid or not re.fullmatch(r"[a-z0-9-]+", pid):
        return 404, {"error": "No such preset."}
    data = read_json(PRESETS_DIR / f"{pid}.json")
    if not data:
        return 404, {"error": "No such preset."}
    return 200, data


def save_preset(body):
    name = (body.get("name") or "").strip()
    path = preset_path(name)
    if not path:
        return 400, {"error": "Give the preset a name with letters or numbers."}
    PRESETS_DIR.mkdir(exist_ok=True)
    data = {"name": name, "body": body.get("body", {})}
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    return 200, {"id": path.stem}


def delete_preset(body):
    pid = body.get("id", "")
    if not re.fullmatch(r"[a-z0-9-]+", pid or ""):
        return 400, {"error": "Bad preset id."}
    try:
        (PRESETS_DIR / f"{pid}.json").unlink()
    except FileNotFoundError:
        pass
    return 200, {"ok": True}


def code_file(run_id, name):
    d = run_dir_for(run_id)
    if not d or not re.fullmatch(r"[A-Za-z0-9_.-]+", name or ""):
        return 404, {"error": "Not found"}
    path = d / "code" / name
    if not path.is_file():
        return 404, {"error": "Not found"}
    return 200, {"name": name, "text": path.read_text(encoding="utf-8", errors="replace")}


# ----- HTTP ------------------------------------------------------------

def origin_allowed(origin):
    if not origin:
        return True
    try:
        return urlparse(origin).hostname in {"127.0.0.1", "localhost"}
    except Exception:
        return False


class Handler(BaseHTTPRequestHandler):

    def log_message(self, fmt, *args):
        pass  # keep the terminal quiet

    def allowed(self):
        host = (self.headers.get("Host") or "").split(":")[0]
        if host not in {"127.0.0.1", "localhost"}:
            self.reply(403, {"error": "Local connections only."})
            return False
        return True

    def reply(self, code, data, content_type="application/json"):
        body = data if isinstance(data, bytes) else json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self.allowed():
            return
        url = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        routes = {
            "/api/state": lambda: state(),
            "/api/runs": lambda: (200, {"runs": list_runs()}),
            "/api/run": lambda: run_detail(q.get("id")),
            "/api/log": lambda: log_text(q.get("run"), int(q.get("offset", 0) or 0)),
            "/api/code": lambda: code_file(q.get("run"), q.get("file")),
            "/api/transcript": lambda: transcript_text(q.get("run")),
            "/api/peek": lambda: peek_image(q.get("run")),
            "/api/stats": lambda: stats(),
            "/api/presets": lambda: list_presets(),
            "/api/preset": lambda: load_preset(q.get("id")),
        }
        if url.path in ("/", "/index.html"):
            self.reply(200, UI_FILE.read_bytes(), "text/html; charset=utf-8")
        elif url.path in routes:
            self.reply(*routes[url.path]())
        else:
            self.reply(404, {"error": "Not found"})

    def do_POST(self):
        if not self.allowed():
            return
        if not origin_allowed(self.headers.get("Origin")):
            self.reply(403, {"error": "Local origin only."})
            return
        # JSON only: blocks other web pages from posting forms to this server.
        if not (self.headers.get("Content-Type") or "").startswith("application/json"):
            self.reply(415, {"error": "JSON only."})
            return
        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            self.reply(400, {"error": "Bad JSON."})
            return
        routes = {
            "/api/start": lambda: start(body),
            "/api/preview": lambda: preview(body),
            "/api/pause": lambda: control_file("pause"),
            "/api/unpause": lambda: control_file("pause", create=False),
            "/api/stop": lambda: control_file("stop"),
            "/api/unstop": lambda: control_file("stop", create=False),
            "/api/command": lambda: command(body),
            "/api/rounds": lambda: set_rounds(body),
            "/api/close": lambda: close_browser(),
            "/api/open-browser": lambda: open_browser(body),
            "/api/attach-display": lambda: attach_display(body),
            "/api/detach-display": lambda: detach_display(),
            "/api/cleanup": lambda: cleanup(body),
            "/api/presets/save": lambda: save_preset(body),
            "/api/presets/delete": lambda: delete_preset(body),
        }
        path = urlparse(self.path).path
        if path in routes:
            try:
                self.reply(*routes[path]())
            except Exception as e:
                self.reply(500, {"error": f"{type(e).__name__}: {e}"})
        else:
            self.reply(404, {"error": "Not found"})


def main():
    parser = argparse.ArgumentParser(description="AI Switchboard control page")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()

    reconcile_stale_runs()
    running = find_running_run()
    if running:
        active["dir"] = running
        print(f"Found a run still going: {running.name}", flush=True)

    atexit.register(stop_worker)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))

    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    pid = str(os.getpid())
    PID_FILE.write_text(pid, encoding="utf-8")
    print(f"AI Switchboard: http://127.0.0.1:{args.port}   (Ctrl+C to quit)", flush=True)
    try:
        server.serve_forever()
    except (KeyboardInterrupt, SystemExit):
        print("\nServer stopped.")
    finally:
        stop_worker()
        try:
            if PID_FILE.exists() and PID_FILE.read_text(encoding="utf-8").strip() == pid:
                PID_FILE.unlink()
        except OSError:
            pass


if __name__ == "__main__":
    main()
