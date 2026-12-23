#!/usr/bin/env python3
"""Persistent Patchright browser worker that keeps Chrome alive across relay runs."""

import argparse
import contextlib
import json
import logging
import os
import shutil
import signal
import sys
import traceback
from pathlib import Path
from urllib.parse import urlparse

import browser
import browser_options as bo
import relay_engine

log = logging.getLogger(__name__)


def canonical_conversation_url(url):
    """Normalize a conversation URL to (scheme, bare_host, path) without query/fragment."""
    try:
        u = urlparse(str(url or "").strip())
    except Exception:
        return None
    if not u.scheme or not u.hostname:
        return None
    host = u.hostname.lower().removeprefix("www.")
    path = (u.path or "/").rstrip("/") or "/"
    return (u.scheme.lower(), host, path)


class PersistentSession:
    """Holds one live Patchright BrowserContext and manages relay tab reuse across runs."""

    def __init__(self, context, virtual_display=None, virtual_backend=None, size=None, use_connect=False):
        self.context = context
        self.virtual_display = virtual_display
        self.virtual_backend = virtual_backend
        self.size = size
        self.use_connect = bool(use_connect)
        self.relay_pages = []
        self.closed = False
        try:
            if hasattr(context, "on"):
                context.on("close", lambda *_: setattr(self, "closed", True))
            b = getattr(context, "browser", None)
            if b is not None and hasattr(b, "on"):
                b.on("disconnected", lambda *_: setattr(self, "closed", True))
        except Exception as err:
            log.debug("Could not attach context close listener: %s", err)

    def is_alive(self, page=None):
        """Return True if the browser context and optional active page are still alive."""
        if self.closed:
            return False
        b = getattr(self.context, "browser", None)
        if b is not None and hasattr(b, "is_connected") and not b.is_connected():
            self.closed = True
            return False
        if page is not None:
            try:
                if hasattr(page, "is_closed") and page.is_closed():
                    return False
                if hasattr(page, "wait_for_timeout"):
                    page.wait_for_timeout(50)
            except Exception as err:
                log.debug("PersistentSession page health check failed: %s", err)
                self.closed = True
                return False
        return True

    def acquire_pages(self, links, sites, keys):
        """Reuse matching open tabs, open new ones for missing links, and close leftover prior relay tabs."""
        open_pages = []
        for p in getattr(self.context, "pages", None) or []:
            try:
                if hasattr(p, "is_closed") and p.is_closed():
                    continue
                open_pages.append(p)
            except Exception:
                continue

        pages = []
        used_ids = set()
        for link, key in zip(links, keys):
            want = canonical_conversation_url(link)
            match = None
            if want is not None:
                for p in open_pages:
                    if id(p) in used_ids:
                        continue
                    if canonical_conversation_url(getattr(p, "url", "")) == want:
                        match = p
                        break

            site = sites[key]
            if match is not None:
                used_ids.add(id(match))
                page = match
                site.use(link)
                try:
                    page.bring_to_front()
                except Exception as err:
                    log.debug("bring_to_front failed during tab reuse: %s", err)
                if hasattr(site, "is_ready_for_reuse") and site.is_ready_for_reuse(page, link):
                    spec = getattr(site, "spec", None) or getattr(getattr(site, "primary", None), "spec", None)
                    site_label = spec["label"] if spec else key
                    print(f"Reusing open {site_label} tab: {link}", flush=True)
                else:
                    site.open(page, link, front=True)
            else:
                page = self.context.new_page()
                used_ids.add(id(page))
                site.open(page, link, front=True)
            pages.append(page)

        # Close only prior relay-owned tabs that were not reused for this run.
        for prev in self.relay_pages:
            if id(prev) in used_ids:
                continue
            try:
                if not (hasattr(prev, "is_closed") and prev.is_closed()):
                    prev.close()
            except Exception as err:
                log.debug("Closing leftover relay tab failed: %s", err)

        self.relay_pages = list(pages)
        return pages


def _emit(proto_out, payload):
    proto_out.write(json.dumps(payload, ensure_ascii=False) + "\n")
    proto_out.flush()


def run_worker(use_virtual=True, use_connect=False, log_dir=None):
    """Start persistent Xvfb (if requested) + Chrome (pipe or port 9222) and execute queued runs."""
    proto_in = os.fdopen(os.dup(0), "r", encoding="utf-8")
    proto_out = os.fdopen(os.dup(1), "w", encoding="utf-8", buffering=1)
    orig_stdin = sys.stdin
    devnull_in = open(os.devnull, "r", encoding="utf-8")
    sys.stdin = devnull_in
    stop_requested = False

    def _on_sigterm(_signum, _frame):
        nonlocal stop_requested
        stop_requested = True
        raise SystemExit(0)

    prev_sigterm = signal.signal(signal.SIGTERM, _on_sigterm)

    try:
        with contextlib.ExitStack() as stack:
            disp = backend = size = None
            vsize = None
            if use_virtual and shutil.which("Xvfb"):
                vd = stack.enter_context(bo.virtual_display(Path(log_dir) if log_dir else None))
                disp = vd.get("display")
                backend = vd.get("backend")
                size = vd.get("size")
                vsize = tuple(map(int, size.split("x"))) if size else None
            elif use_virtual:
                vsize = bo.detect_screen_size()

            try:
                ctx = stack.enter_context(browser.open_persistent_context(
                    window_size=vsize,
                    use_cdp_port=bool(use_connect),
                    allow_existing_cdp=bool(use_connect and not use_virtual),
                ))
            except Exception as err:
                _emit(proto_out, {"event": "error", "error": f"{type(err).__name__}: {err}"})
                return 1

            session = PersistentSession(
                ctx,
                virtual_display=disp,
                virtual_backend=backend,
                size=size,
                use_connect=bool(use_connect),
            )
            _emit(proto_out, {
                "event": "ready",
                "pid": os.getpid(),
                "virtual_display": disp,
                "virtual_backend": backend,
                "size": size,
                "use_connect": bool(use_connect),
            })

            while not stop_requested and not session.closed:
                line = proto_in.readline()
                if not line:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    req = json.loads(line)
                except json.JSONDecodeError as err:
                    _emit(proto_out, {"event": "error", "error": f"Bad worker command JSON: {err}"})
                    continue

                cmd = req.get("cmd")
                if cmd == "ping":
                    _emit(proto_out, {"event": "pong", "alive": session.is_alive()})
                elif cmd == "shutdown":
                    break
                elif cmd == "run":
                    run_dir = Path(req["run_dir"])
                    rc = 1
                    orig_out, orig_err = sys.stdout, sys.stderr
                    try:
                        with (run_dir / "log.txt").open("a", encoding="utf-8", buffering=1) as log_f:
                            sys.stdout = log_f
                            sys.stderr = log_f
                            try:
                                rc = int(relay_engine.run(run_dir, persistent_session=session) or 0)
                            except Exception:
                                traceback.print_exc()
                                rc = 1
                    finally:
                        sys.stdout = orig_out
                        sys.stderr = orig_err
                    _emit(proto_out, {
                        "event": "run_done",
                        "run_dir": str(run_dir),
                        "rc": rc,
                        "browser_alive": not session.closed,
                    })
                else:
                    _emit(proto_out, {"event": "error", "error": f"Unknown worker command: {cmd}"})

            if session.closed:
                _emit(proto_out, {"event": "browser_closed"})
            else:
                _emit(proto_out, {"event": "closed"})
        return 0
    except SystemExit:
        _emit(proto_out, {"event": "closed"})
        return 0
    finally:
        signal.signal(signal.SIGTERM, prev_sigterm)
        sys.stdin = orig_stdin
        for fh in (devnull_in, proto_in, proto_out):
            try:
                fh.close()
            except Exception:
                pass


def main():
    parser = argparse.ArgumentParser(description="Persistent Chrome worker")
    parser.add_argument("--virtual", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--connect", action=argparse.BooleanOptionalAction, default=False)
    parser.add_argument("--log-dir", default=None)
    args = parser.parse_args()
    raise SystemExit(run_worker(use_virtual=args.virtual, use_connect=args.connect, log_dir=args.log_dir))


if __name__ == "__main__":
    main()
