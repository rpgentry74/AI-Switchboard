#!/usr/bin/env python3
"""Validate adapters/*.json and optionally check selectors against live Chrome tabs over CDP.

Usage:
    python3 check_adapters.py
    python3 check_adapters.py --cdp [--port 9222] [--url chatgpt.com]
"""

import argparse
import base64
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import urllib.request
from pathlib import Path
from urllib.parse import urlparse


BASE_DIR = Path(__file__).resolve().parent
ADAPTERS_DIR = BASE_DIR / "adapters"
REQUIRED_FIELDS = (
    "key",
    "label",
    "default_timeout",
    "hosts",
    "url_patterns",
    "input_selectors",
    "response_selectors",
)
REQUIRED_TC_FIELDS = (
    "turn_selector",
    "turn_key_attr",
    "state_selector",
    "state_attr",
    "complete_value",
)


def validate_adapters(adapters_dir=ADAPTERS_DIR):
    """Load and validate every adapters/*.json file. Returns (specs, errors)."""
    errors = []
    specs = []
    paths = sorted(Path(adapters_dir).glob("*.json"))
    if not paths:
        return [], [f"No adapter JSON files found in {adapters_dir}"]

    keys_seen = set()
    for path in paths:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:
            errors.append(f"{path.name}: invalid JSON ({e})")
            continue
        if not isinstance(data, dict):
            errors.append(f"{path.name}: top-level value must be an object")
            continue

        for field in REQUIRED_FIELDS:
            if field not in data or data[field] in (None, "", []):
                errors.append(f"{path.name}: missing or empty required field '{field}'")

        key = data.get("key")
        if key:
            if key in keys_seen:
                errors.append(f"{path.name}: duplicate key '{key}'")
            keys_seen.add(key)

        for rx in data.get("url_patterns") or []:
            try:
                re.compile(rx)
            except re.error as e:
                errors.append(f"{path.name}: invalid url_patterns regex {rx!r} ({e})")

        tc = data.get("turn_completion")
        if tc is not None:
            if not isinstance(tc, dict):
                errors.append(f"{path.name}: turn_completion must be an object")
            else:
                for tf in REQUIRED_TC_FIELDS:
                    if not tc.get(tf):
                        errors.append(f"{path.name}: turn_completion missing '{tf}'")

        data["_file"] = path.name
        specs.append(data)

    for data in specs:
        parent = data.get("variant_of")
        if parent and parent not in keys_seen:
            errors.append(f"{data['_file']}: variant_of={parent!r} does not match any adapter key")

    node = shutil.which("node")
    if node:
        try:
            sys.path.insert(0, str(BASE_DIR))
            import sites
            js = f"const f1 = {sites.SERIALIZE_RESPONSE_JS};\nconst f2 = {sites.CHALLENGE_CHECK_JS};\n"
            proc = subprocess.run([node, "--check", "-"], input=js, text=True, capture_output=True)
            if proc.returncode != 0:
                errors.append(f"sites.py embedded JS syntax check failed: {proc.stderr.strip()}")
        except Exception as e:
            errors.append(f"sites.py JS check error: {e}")

    return specs, errors


class CDPClient:
    """Minimal read-only RFC 6455 WebSocket client for Chrome DevTools Protocol."""

    def __init__(self, ws_url, timeout=10):
        u = urlparse(ws_url)
        host = u.hostname or "127.0.0.1"
        port = u.port or 9222
        path = u.path + (f"?{u.query}" if u.query else "")
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self._buf = bytearray()
        self._id = 0

        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "\r\n"
        ).encode("ascii")
        self.sock.sendall(req)

        while b"\r\n\r\n" not in self._buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise RuntimeError("WebSocket handshake closed before completion")
            self._buf.extend(chunk)
        idx = self._buf.index(b"\r\n\r\n")
        header = bytes(self._buf[:idx]).decode("latin1")
        del self._buf[: idx + 4]
        if "101 " not in header.splitlines()[0]:
            raise RuntimeError(f"Unexpected WebSocket upgrade response: {header.splitlines()[0]}")

    def _recv_exact(self, n):
        while len(self._buf) < n:
            chunk = self.sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise RuntimeError("WebSocket closed unexpectedly")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _send_frame(self, opcode, payload):
        header = bytearray([0x80 | (opcode & 0x0F)])
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        mask = os.urandom(4)
        header.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def _recv_frame(self):
        b1, b2 = self._recv_exact(2)
        fin = bool(b1 & 0x80)
        opcode = b1 & 0x0F
        masked = bool(b2 & 0x80)
        length = b2 & 0x7F
        if length == 126:
            length = struct.unpack("!H", self._recv_exact(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", self._recv_exact(8))[0]
        mask = self._recv_exact(4) if masked else None
        payload = self._recv_exact(length)
        if mask:
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        return fin, opcode, payload

    def recv_message(self):
        chunks = []
        while True:
            fin, opcode, payload = self._recv_frame()
            if opcode == 9:
                self._send_frame(10, payload)
                continue
            if opcode == 10:
                continue
            if opcode == 8:
                raise RuntimeError("WebSocket closed by Chrome")
            if opcode in (1, 2, 0):
                chunks.append(payload)
                if fin:
                    return b"".join(chunks).decode("utf-8", errors="replace")

    def call(self, method, params=None):
        self._id += 1
        msg_id = self._id
        body = json.dumps({"id": msg_id, "method": method, "params": params or {}}).encode("utf-8")
        self._send_frame(1, body)
        while True:
            data = json.loads(self.recv_message())
            if data.get("id") == msg_id:
                if "error" in data:
                    raise RuntimeError(f"CDP {method} error: {data['error']}")
                return data.get("result", {})

    def close(self):
        try:
            self._send_frame(8, b"")
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass


AUDIT_JS = r"""(groups) => {
  function isVisible(el) {
    if (!el || el.nodeType !== 1) return false;
    const st = window.getComputedStyle(el);
    if (!st || st.display === "none" || st.visibility === "hidden" || st.opacity === "0") return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  }
  const out = [];
  for (const [group, items] of Object.entries(groups)) {
    for (const raw of items) {
      const sel = typeof raw === "string" ? raw : raw.selector;
      const inc = typeof raw === "string" ? null : (raw.text_includes || null);
      const exc = typeof raw === "string" ? null : (raw.text_excludes || null);
      try {
        let els = Array.from(document.querySelectorAll(sel));
        if (inc || exc) {
          els = els.filter(el => {
            const txt = (el.innerText || "").toLowerCase();
            if (inc && !txt.includes(inc.toLowerCase())) return false;
            if (exc && txt.includes(exc.toLowerCase())) return false;
            return true;
          });
        }
        out.push({ group, selector: sel, total: els.length, visible: els.filter(isVisible).length });
      } catch (e) {
        out.push({ group, selector: sel, error: String(e) });
      }
    }
  }
  return out;
}"""


def inspect_cdp(port, url_filter):
    import sites

    with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=3) as resp:
        targets = json.loads(resp.read().decode("utf-8"))

    pages = [t for t in targets if t.get("type") == "page"]
    if url_filter:
        pages = [t for t in pages if url_filter.lower() in (t.get("url") or "").lower()]

    matched_any = False
    for t in pages:
        url = t.get("url") or ""
        base_key = sites.site_for(url)
        if not base_key:
            continue
        matched_any = True
        cdp = CDPClient(t["webSocketDebuggerUrl"], timeout=10)
        try:
            frame_id = cdp.call("Page.getFrameTree")["frameTree"]["frame"]["id"]
            ctx_id = cdp.call(
                "Page.createIsolatedWorld",
                {"frameId": frame_id, "worldName": "switchboard-check"},
            )["executionContextId"]

            spec = sites.SITE_SPECS[base_key]
            variants = sites.VARIANT_SPECS.get(base_key, [])
            for v in variants:
                det = v.get("detect_selectors") or []
                if not det:
                    continue
                res = cdp.call("Runtime.evaluate", {
                    "expression": f"({AUDIT_JS})({json.dumps({'detect': det})})",
                    "contextId": ctx_id,
                    "returnByValue": True,
                })
                rows = (res.get("result") or {}).get("value") or []
                if any(r.get("visible", 0) > 0 for r in rows):
                    spec = v
                    break

            groups = {
                "input_selectors": spec.get("input_selectors", []),
                "send_button_selectors": spec.get("send_button_selectors", []),
                "response_selectors": spec.get("response_selectors", []),
                "turn_selectors": spec.get("turn_selectors", []),
                "thinking_detectors": spec.get("thinking_detectors", []),
                "logged_out_detectors": spec.get("logged_out_detectors", []),
            }
            tc = spec.get("turn_completion")
            if tc:
                groups["turn_completion"] = [
                    tc["turn_selector"],
                    tc["state_selector"],
                    tc["copy_button_selector"],
                ]

            res = cdp.call("Runtime.evaluate", {
                "expression": f"({AUDIT_JS})({json.dumps(groups)})",
                "contextId": ctx_id,
                "returnByValue": True,
            })
            rows = (res.get("result") or {}).get("value") or []

            print(f"\n=== {spec['label']} ({spec['key']} · {spec['_file']}) ===")
            print(f"URL: {url}")
            for row in rows:
                if "error" in row:
                    print(f"  [ERR] {row['group']}: {row['selector']} -> {row['error']}")
                else:
                    print(f"  [{row['total']:>2}/{row['visible']:<2}] {row['group']}: {row['selector']}")
        finally:
            cdp.close()

    if not matched_any:
        print("No matching supported conversation tabs found on port", port)
        return 1
    return 0


def main():
    parser = argparse.ArgumentParser(description="Validate AI Switchboard adapters")
    parser.add_argument("--cdp", action="store_true", help="Inspect open Chrome tabs over CDP")
    parser.add_argument("--port", type=int, default=9222, help="Chrome CDP port (default: 9222)")
    parser.add_argument("--url", default="", help="Only inspect tabs whose URL contains this text")
    args = parser.parse_args()

    specs, errors = validate_adapters()
    if errors:
        print("Adapter validation failed:", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    print(f"Validated {len(specs)} adapter(s) in {ADAPTERS_DIR}:")
    for s in specs:
        role = f"variant of {s['variant_of']}" if s.get("variant_of") else "base"
        print(f"  - {s['key']:<14} {s['label']:<14} ({role}, {s['_file']})")

    if args.cdp:
        return inspect_cdp(args.port, args.url)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
