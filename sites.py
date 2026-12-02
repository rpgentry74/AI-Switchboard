"""Site adapters for the relay: URL matching, sending, waiting, and reading.

Per-site selector definitions live in adapters/*.json so each chat (including
variants like ChatGPT Work in adapters/chatgpt-work.json) is isolated in its
own file. Grok uses the proven probe scripts through ProvenSite; ChatGPT,
ChatGPT Work, Claude, Gemini, and Meta AI use AdapterSite, whose
selectors, challenge signals, and DOM-to-Markdown serializer are adapted from:
    TED-H-com/multi-ai-chat-desktop (MIT License)
    https://github.com/TED-H-com/multi-ai-chat-desktop
"""

import json
import re
import time
from pathlib import Path
from urllib.parse import urlparse


# ----------------------------------------------------------------------
# Site specifications (loaded from adapters/*.json)
# ----------------------------------------------------------------------

ADAPTERS_DIR = Path(__file__).resolve().parent / "adapters"
_PREFERRED_ORDER = ["chatgpt", "grok", "claude", "gemini", "meta"]


def _compile_url_check(patterns):
    compiled = [re.compile(p) for p in patterns]
    return lambda path: any(rx.search(path) for rx in compiled)


def _load_single_spec(path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    spec = dict(data)
    spec["hosts"] = {h.lower() for h in data.get("hosts", [])}
    spec["url_check"] = _compile_url_check(data.get("url_patterns", []))
    spec["_file"] = Path(path).name
    return spec


def load_adapter_specs(adapters_dir=ADAPTERS_DIR):
    """Load site and variant specs from adapters/*.json."""
    raw = [_load_single_spec(path) for path in sorted(Path(adapters_dir).glob("*.json"))]

    by_key = {}
    variants = {}
    for spec in raw:
        parent = spec.get("variant_of")
        if parent:
            variants.setdefault(parent, []).append(spec)
        else:
            by_key[spec["key"]] = spec

    ordered = {}
    for k in _PREFERRED_ORDER:
        if k in by_key:
            ordered[k] = by_key.pop(k)
    for k in sorted(by_key):
        ordered[k] = by_key[k]
    return ordered, variants


SITE_SPECS, VARIANT_SPECS = load_adapter_specs()

FIXED_TIMEOUTS = {k: v["default_timeout"] for k, v in SITE_SPECS.items()} | {"test": 60}
SITE_LABELS = {k: v["label"] for k, v in SITE_SPECS.items()} | {"test": "Test"}

_SIGNED_OUT_RE = re.compile(r"^\s*(sign in|sign up|log in|log ?in|sign up for free)\s*$", re.I)


class ReadIssue(RuntimeError):
    """Structured read failure carrying a machine-readable reason."""

    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason  # "still_working" | "cant_read" | "capture_failed" | "needs_attention"


def site_for(link, test_mode=False):
    """Return the site key for a conversation link, or None."""
    if test_mode:
        return "test"
    try:
        url = urlparse((link or "").strip())
    except Exception:
        return None
    if url.scheme != "https":
        return None
    host = (url.hostname or "").lower()
    for key, spec in SITE_SPECS.items():
        if host in spec["hosts"] and spec["url_check"](url.path or ""):
            return key
    return None


def supported_examples():
    """Human-readable list of supported conversation link examples."""
    return ", ".join(spec["example"] for spec in SITE_SPECS.values())


# ----------------------------------------------------------------------
# Browser-side DOM serialization & challenge detection (from Multi-AI Chat Desktop)
# ----------------------------------------------------------------------

SERIALIZE_RESPONSE_JS = r"""(arg) => {
  const isObj = arg && !Array.isArray(arg);
  const selectors = isObj ? (arg.responseSelectors || []) : (arg || []);
  const tc = isObj ? arg.turnCompletion : null;
  const ELEMENT_NODE = 1;
  const TEXT_NODE = 3;
  const BLOCK_TAGS = new Set([
    "ADDRESS", "ARTICLE", "ASIDE", "DD", "DETAILS", "DIV", "DL", "DT",
    "FIGCAPTION", "FIGURE", "FOOTER", "HEADER", "MAIN", "NAV", "P", "SECTION"
  ]);
  const OMITTED_TAGS = new Set(["BUTTON", "NOSCRIPT", "SCRIPT", "STYLE", "SVG", "TEMPLATE"]);
  const TABLE_SECTION_TAGS = new Set(["TBODY", "TFOOT", "THEAD"]);
  const USER_ANCESTOR = [
    '[data-message-author-role="user"]',
    '[data-testid="user-message"]',
    '[data-user-message]',
    'user-query',
    '.message-bubble.user',
    '[data-user-message-bubble]'
  ].join(", ");

  function attr(el, name) {
    try { return el.getAttribute ? (el.getAttribute(name) ?? undefined) : undefined; }
    catch { return undefined; }
  }
  function tagName(el) { return (el.tagName || "").toUpperCase(); }
  function classList(el) { return (attr(el, "class") || "").split(/\s+/).filter(Boolean); }
  function directChildren(el) {
    return Array.from(el.childNodes || []).filter(c => c.nodeType === ELEMENT_NODE && typeof c.tagName === "string");
  }
  function firstDescendantByTag(el, wanted) {
    for (const child of directChildren(el)) {
      if (tagName(child) === wanted) return child;
      const d = firstDescendantByTag(child, wanted);
      if (d) return d;
    }
    return undefined;
  }
  function normalizeText(v) { return String(v || "").replace(/[\t\r\n ]+/g, " "); }
  function normalizeDoc(v) {
    return String(v || "")
      .replace(/\r\n?/g, "\n")
      .split("\n")
      .map(line => (line.trim() ? line.replace(/[\t ]+$/g, "") : ""))
      .join("\n")
      .replace(/\n{3,}/g, "\n\n")
      .trim();
  }
  function block(c) {
    const n = String(c || "").replace(/^\n+|\n+$/g, "");
    return n ? "\n\n" + n + "\n\n" : "";
  }
  function wrapInline(c, marker) {
    const lead = (c.match(/^\s*/) || [""])[0];
    const trail = (c.match(/\s*$/) || [""])[0];
    const core = c.slice(lead.length, c.length - trail.length);
    return core ? lead + marker + core + marker + trail : c;
  }
  function token(idx) { return "\uE000MAC_PRE_" + idx + "\uE001"; }

  function isMathRoot(el, tag) {
    if (tag === "MATH" || tag === "MJX-CONTAINER") return true;
    const cls = classList(el);
    return cls.includes("katex") || cls.includes("katex-display");
  }
  function texAnnotation(el) {
    if (tagName(el) === "ANNOTATION" && attr(el, "encoding") === "application/x-tex") {
      return el.textContent || "";
    }
    for (const child of directChildren(el)) {
      const found = texAnnotation(child);
      if (found !== null) return found;
    }
    return null;
  }
  function mathText(el, tag) {
    const tex = (texAnnotation(el) || "").trim();
    if (tex) {
      const cls = classList(el);
      const display = cls.includes("katex-display") ||
        (tag === "MJX-CONTAINER" && attr(el, "display") === "true") ||
        (tag === "MATH" && attr(el, "display") === "block");
      return display ? block("$$" + tex + "$$") : "$" + tex + "$";
    }
    return normalizeText(el.textContent || "").trim();
  }
  function codeLanguage(el) {
    const cls = attr(el, "class") || "";
    const m = cls.match(/(?:^|\s)language-([\w+-]+)/i);
    const cand = (m && m[1]) || attr(el, "data-language") || "";
    return /^[\w+-]+$/.test(cand) ? cand : "";
  }
  function preformattedText(el) {
    const raw = el.textContent || "";
    const rendered = el.innerText;
    if (typeof rendered !== "string" || !rendered.includes("\n")) return raw;
    return raw.trim().includes("\n") ? raw : rendered;
  }
  function protectCodeBlock(el, ctx) {
    const codeEl = firstDescendantByTag(el, "CODE");
    const target = codeEl || el;
    const code = preformattedText(target).replace(/\r\n?/g, "\n");
    const lang = codeLanguage(target);
    let longest = 0;
    for (const m of code.matchAll(/`+/g)) {
      if (m[0].length > longest) longest = m[0].length;
    }
    const fence = "`".repeat(Math.max(3, longest + 1));
    const blk = fence + lang + "\n" + code + (code.endsWith("\n") ? "" : "\n") + fence;
    const idx = ctx.protectedBlocks.push(blk) - 1;
    return token(idx);
  }
  function inlineCode(val) {
    const code = String(val || "").replace(/\s*\n\s*/g, " ");
    if (!code) return "";
    let longest = 0;
    for (const m of code.matchAll(/`+/g)) {
      if (m[0].length > longest) longest = m[0].length;
    }
    const fence = "`".repeat(Math.max(1, longest + 1));
    const pad = /^\s|\s$|^`|`$/.test(code) ? " " : "";
    return fence + pad + code + pad + fence;
  }
  function safeHttpUrl(val) {
    if (!val || Array.from(val).some(ch => ch.charCodeAt(0) <= 31)) return undefined;
    try {
      const u = new URL(val, location.href);
      return (u.protocol === "http:" || u.protocol === "https:") ? u.href : undefined;
    } catch { return undefined; }
  }
  function serializeLink(el, content) {
    const label = normalizeText(content).trim();
    const href = safeHttpUrl(attr(el, "href"));
    if (!label) return href || "";
    if (!href || label === href) return label;
    const escLabel = label.replace(/(\\|\[|\])/g, "\\$1");
    const escHref = href.replace(/\(/g, "%28").replace(/\)/g, "%29").replace(/\s/g, "%20");
    return "[" + escLabel + "](" + escHref + ")";
  }
  function tableCellChildren(el) {
    let out = "";
    for (const child of Array.from(el.childNodes || [])) {
      if (child.nodeType === TEXT_NODE) { out += child.textContent || ""; continue; }
      if (child.nodeType !== ELEMENT_NODE || typeof child.tagName !== "string") continue;
      const t = tagName(child);
      if (OMITTED_TAGS.has(t)) continue;
      if (t === "BR") out += " ";
      else out += " " + tableCellChildren(child) + " ";
    }
    return out;
  }
  function tableToMarkdown(table) {
    const rows = [];
    const visit = (c) => {
      for (const ch of directChildren(c)) {
        const t = tagName(ch);
        if (t === "TR") rows.push(ch);
        else if (TABLE_SECTION_TAGS.has(t)) visit(ch);
      }
    };
    visit(table);
    const parsed = rows
      .map(r => directChildren(r).filter(c => { const t = tagName(c); return t === "TH" || t === "TD"; })
        .map(c => tableCellChildren(c).replace(/\s+/g, " ").trim().replace(/\\/g, "\\\\").replace(/\|/g, "\\|")))
      .filter(r => r.length > 0);
    if (!parsed.length) return "";
    const width = Math.max(...parsed.map(r => r.length));
    const norm = parsed.map(r => r.concat(Array.from({ length: width - r.length }, () => "")));
    const line = (cells) => "| " + cells.join(" | ") + " |";
    const [header, ...body] = norm;
    return [line(header), line(Array.from({ length: width }, () => "---")), ...body.map(line)].join("\n");
  }
  function serializeListItem(item, marker, ctx, depth) {
    let content = "";
    const nested = [];
    for (const child of Array.from(item.childNodes || [])) {
      if (child.nodeType === ELEMENT_NODE) {
        const ct = tagName(child);
        if (ct === "UL" || ct === "OL") {
          const nl = serializeList(child, ct === "OL", ctx, depth + 1);
          if (nl) nested.push(nl);
          continue;
        }
      }
      content += serializeNode(child, ctx);
    }
    const indent = "  ".repeat(depth);
    const contIndent = indent + " ".repeat(marker.length + 1);
    const lines = normalizeDoc(content).split("\n").filter((l, i, all) => l || (i > 0 && i < all.length - 1));
    const first = lines.shift() || "";
    const out = [indent + marker + (first ? " " + first : "")];
    for (const l of lines) out.push(contIndent + l);
    for (const n of nested) out.push(n);
    return out.join("\n");
  }
  function serializeList(el, ordered, ctx, depth) {
    const items = directChildren(el).filter(c => tagName(c) === "LI");
    return items.map((it, i) => serializeListItem(it, ordered ? (i + 1) + "." : "-", ctx, depth)).filter(Boolean).join("\n");
  }
  function serializeBlockquote(el, ctx) {
    const content = normalizeDoc(serializeChildren(el, ctx));
    if (!content) return "";
    return content.split("\n").map(l => (l ? "> " + l : ">")).join("\n");
  }
  function serializeChildren(el, ctx) {
    let out = "";
    for (const child of Array.from(el.childNodes || [])) out += serializeNode(child, ctx);
    return out;
  }
  function serializeNode(node, ctx) {
    if (node.nodeType === TEXT_NODE) return normalizeText(node.textContent || "");
    if (node.nodeType !== ELEMENT_NODE || typeof node.tagName !== "string") return "";
    const t = tagName(node);
    if (OMITTED_TAGS.has(t)) return "";
    if (isMathRoot(node, t)) return mathText(node, t);
    if (attr(node, "aria-hidden") === "true") return "";
    if (!node.childNodes) return normalizeText(node.textContent || "");
    if (t === "BR") return "\n";
    if (t === "HR") return block("---");
    if (t === "PRE") return block(protectCodeBlock(node, ctx));
    if (t === "TABLE") return block(tableToMarkdown(node));
    if (t === "UL" || t === "OL") return block(serializeList(node, t === "OL", ctx, 0));
    if (t === "BLOCKQUOTE") return block(serializeBlockquote(node, ctx));
    if (/^H[1-6]$/.test(t)) {
      const c = serializeChildren(node, ctx).trim();
      return c ? block("#".repeat(Number(t[1])) + " " + c) : "";
    }
    const content = serializeChildren(node, ctx);
    if (t === "STRONG" || t === "B") return wrapInline(content, "**");
    if (t === "EM" || t === "I") return wrapInline(content, "*");
    if (t === "DEL" || t === "S" || t === "STRIKE") return wrapInline(content, "~~");
    if (t === "CODE") return inlineCode(node.textContent || content);
    if (t === "A") return serializeLink(node, content);
    if (t === "IMG" || t === "CANVAS" || t === "VIDEO") return "";
    if (t === "LI") return block(content);
    return BLOCK_TAGS.has(t) ? block(content) : content;
  }
  function serializeRoot(root) {
    const ctx = { protectedBlocks: [] };
    let text = normalizeDoc(serializeNode(root, ctx));
    ctx.protectedBlocks.forEach((blk, idx) => {
      text = text.replace(token(idx), () => blk);
    });
    return text;
  }

  function serializeIn(scope) {
    for (const sel of selectors) {
      let matches = [];
      try { matches = Array.from(scope.querySelectorAll(sel)); } catch { continue; }
      const filtered = matches.filter(el => !el.closest(USER_ANCESTOR));
      for (let i = filtered.length - 1; i >= 0; i--) {
        const text = serializeRoot(filtered[i]);
        if (text && text.trim()) {
          return { count: filtered.length, text };
        }
      }
    }
    return { count: 0, text: "" };
  }

  if (tc) {
    const turns = Array.from(document.querySelectorAll(tc.turn_selector));
    if (turns.length === 0) {
      return { count: 0, text: "", turnCount: 0, turnKey: null, state: null, copyCount: 0 };
    }
    const lastTurn = turns[turns.length - 1];
    const turnKey = lastTurn.getAttribute(tc.turn_key_attr) || null;
    const stateEl = tc.state_selector ? lastTurn.querySelector(tc.state_selector) : lastTurn;
    const state = stateEl ? (stateEl.getAttribute(tc.state_attr) || null) : null;
    let copyCount = 0;
    if (tc.copy_button_selector) {
      const copyScope = stateEl || lastTurn;
      const copies = Array.from(copyScope.querySelectorAll(tc.copy_button_selector));
      copyCount = copies.filter(b => {
        const st = window.getComputedStyle(b);
        return !st || (st.display !== "none" && st.visibility !== "hidden");
      }).length;
    }
    const resp = serializeIn(lastTurn);
    return {
      count: turns.length,
      text: resp.text,
      turnCount: turns.length,
      turnKey,
      state,
      copyCount,
    };
  }

  return serializeIn(document);
}"""


CHALLENGE_CHECK_JS = r"""(siteKey) => {
  const host = (location.hostname || "").toLowerCase();
  const path = location.pathname || "";
  if (siteKey === "gemini" && host === "www.google.com" && (path === "/sorry" || path.startsWith("/sorry/"))) {
    return "Google verification (/sorry) is showing.";
  }
  const markers = [
    "#challenge-running", "#challenge-stage", "#cf-challenge-running",
    "form#challenge-form", ".h-captcha", "[data-hcaptcha-widget-id]",
    'iframe[src*="hcaptcha.com"]', 'iframe[src*="challenges.cloudflare.com"]'
  ].join(", ");
  if (document.querySelector(markers)) {
    return "A security check / CAPTCHA is showing in the tab.";
  }
  const title = (document.title || "").trim().toLowerCase();
  const titleSignals = [
    "just a moment", "attention required", "security verification",
    "performing security verification", "請稍候", "请稍候", "安全驗證",
    "安全性驗證", "安全验证", "セキュリティ検証", "sicherheitsüberprüfung"
  ];
  if (titleSignals.some(s => title.includes(s))) {
    return "A security check page is showing in the tab.";
  }
  const body = (document.body ? (document.body.innerText || "") : "").slice(0, 2000).toLowerCase();
  const bodySignals = [
    "verifying you are human", "verify you are human",
    "performing security verification", "checking if the site connection is secure",
    "complete the security check"
  ];
  if (bodySignals.some(s => body.includes(s))) {
    return "A security check / human verification prompt is showing in the tab.";
  }
  return null;
}"""


# ----------------------------------------------------------------------
# Shared DOM helpers
# ----------------------------------------------------------------------

def detect_challenge(page, site_key):
    """Return a human-readable challenge message if an anti-bot/sorry page is active."""
    try:
        return page.evaluate(CHALLENGE_CHECK_JS, site_key)
    except Exception:
        return None


def find_matching_detector(page, detectors):
    """Return the selector string of the first detector matching a visible element, or None."""
    for d in detectors or []:
        if isinstance(d, str):
            sel = d
            loc = page.locator(d)
            inc = exc = None
        else:
            sel = d["selector"]
            loc = page.locator(sel)
            inc = d.get("text_includes")
            exc = d.get("text_excludes")
        try:
            count = min(loc.count(), 10)
            for i in range(count):
                el = loc.nth(i)
                if not el.is_visible():
                    continue
                if inc or exc:
                    txt = el.inner_text(timeout=1000)
                    if inc and inc.lower() not in txt.lower():
                        continue
                    if exc and exc.lower() in txt.lower():
                        continue
                return sel
        except Exception:
            continue
    return None


def has_any_detector(page, detectors):
    """True if any detector (CSS selector string or {selector, text_includes, text_excludes})
    matches a visible element on the page."""
    return bool(find_matching_detector(page, detectors))


def find_visible_locator(page, selectors, timeout=0):
    """Return (locator, selector) for the first selector with a visible element,
    or (None, None)."""
    deadline = time.monotonic() + max(0, timeout)
    while True:
        for sel in selectors:
            try:
                loc = page.locator(sel + ":visible")
                if loc.count() > 0:
                    return loc, sel
            except Exception:
                continue
        if time.monotonic() >= deadline:
            return None, None
        time.sleep(0.25)


def check_site_readiness(page, spec, primary_composer=None):
    """Return (state, detail): ready / challenge / sign_in / no_composer."""
    challenge = detect_challenge(page, spec["key"])
    if challenge:
        return "challenge", f"{challenge} Complete it in the tab, then check again."

    if has_any_detector(page, spec.get("logged_out_detectors")):
        return "sign_in", f"{spec['label']} appears signed out. Sign in, then check again."

    for role in ("link", "button"):
        try:
            signs = page.get_by_role(role, name=_SIGNED_OUT_RE)
            for i in range(min(signs.count(), 5)):
                if signs.nth(i).is_visible():
                    txt = signs.nth(i).inner_text().strip()
                    return "sign_in", f"Page shows '{txt}'. Sign in, then check again."
        except Exception:
            pass

    selectors = ([primary_composer] if primary_composer else []) + list(spec["input_selectors"])
    # Preserve order while deduplicating.
    seen = set()
    ordered = [s for s in selectors if s and not (s in seen or seen.add(s))]

    composer, _ = find_visible_locator(page, ordered, timeout=0)
    if composer is None:
        return "no_composer", "No message box found yet."
    if composer.count() > 1:
        return "no_composer", "More than one message box found."
    try:
        if not composer.first.is_editable():
            return "no_composer", "The message box isn't accepting text yet."
    except Exception:
        return "no_composer", "The message box isn't accepting text yet."
    return "ready", "Message box ready."


# ----------------------------------------------------------------------
# Proven adapters (ChatGPT and Grok probes)
# ----------------------------------------------------------------------

def open_chatgpt(page, chatgpt_read, front=True):
    """Open ChatGPT exactly as the original relay did (front=True)."""
    navigation = page.goto(
        chatgpt_read.CONVERSATION,
        wait_until="domcontentloaded",
        timeout=60000,
    )
    if navigation and navigation.status >= 400:
        raise RuntimeError(f"ChatGPT returned HTTP {navigation.status}.")
    if front:
        page.bring_to_front()
    composer = page.locator(chatgpt_read.COMPOSER + ":visible")
    composer.first.wait_for(state="visible", timeout=60000)
    if composer.count() != 1:
        raise RuntimeError("ChatGPT composer is not unique.")
    if "chatgpt.com" not in page.url:
        raise RuntimeError(f"Unexpected destination: {page.url}")
    print(f"ChatGPT opened: {page.url}", flush=True)


def open_grok(page, grok_read, front=True):
    """Open Grok in a new tab the same way browser.py opens the first tab."""
    page.goto(
        grok_read.CONVERSATION,
        wait_until="domcontentloaded",
        timeout=60000,
    )
    if front:
        page.bring_to_front()
    page.locator(grok_read.COMPOSER + ":visible").first.wait_for(
        state="visible",
        timeout=60000,
    )
    if "grok.com" not in page.url:
        raise RuntimeError(f"Unexpected destination: {page.url}")
    print(f"Grok opened: {page.url}", flush=True)


class ProvenSite:
    """Calls the proven probes directly; optional features delegate to browser_options.py."""

    uses_clipboard = True

    def __init__(self, spec, send, read, opener):
        self.spec = spec
        self.send = send
        self.read = read
        self.opener = opener

    def use(self, link):
        # Probes check the page against CONVERSATION, so point them at this
        # position's link before each use (supports same site in two positions).
        self.send.CONVERSATION = link
        self.read.CONVERSATION = link

    def reload_spec(self):
        return False

    def open(self, page, link, front=True):
        self.use(link)
        self.opener(page, self.read, front)

    # ----- proven -----
    def latest(self, page):
        key, _ = self.read.latest_response(page)
        return key

    def send_message(self, page, message):
        self.send.send_message(page, message)

    def read_new(self, context, page, previous, timeout):
        _, reply = self.read.read_new_response(
            context, page, previous, timeout=timeout
        )
        return reply

    def capture_clipboard(self, context, page, button):
        from clipboard import read_clipboard_response
        return read_clipboard_response(context, page, button)

    # ----- relay wait loop -----
    def poll(self, page):
        try:
            return self.read.latest_response(page, timeout=10)
        except Exception as e:
            if "cancelled" in str(e):
                raise
            return None

    def verify(self, page, key):
        self.read.verify_response(page, key)

    # ----- optional -----
    def enter_alt(self, page, message, method):
        import browser_options as bo
        bo.enter_message(self.send, page, message, method)

    def capture_inpage(self, context, page, button):
        import browser_options as bo
        return bo.capture_inpage(page, button)

    def count(self, page):
        import browser_options as bo
        return bo.count_turns(self.read, page)

    def activity(self, page):
        import browser_options as bo
        return bo.activity_size(self.read, page)

    def set_marker(self, page, marker):
        import browser_options as bo
        bo.set_marker(page, marker)

    def check_marker(self, page, marker):
        import browser_options as bo
        return bo.check_marker(page, marker)

    def readiness(self, page):
        return check_site_readiness(page, self.spec, primary_composer=self.send.COMPOSER)


# ----------------------------------------------------------------------
# Adapter-based sites (Claude, Gemini, Meta AI)
# ----------------------------------------------------------------------

class AdapterSite:
    """Site adapter driven by SITE_SPECS selectors and DOM-to-Markdown capture."""

    uses_clipboard = False
    BLIND_FAIL_FAST_S = 20.0
    ATTENTION_FAIL_FAST_S = 5.0

    def __init__(self, spec):
        self.spec = spec
        self.link = ""
        self._page_state = {}

    def _state(self, page):
        pid = id(page)
        st = self._page_state.get(pid)
        if st is None:
            st = {
                "last_sent_text": "",
                "previous_key": None,
                "stable_key": None,
                "stable_since": None,
                "last_poll_status": "",
                "saw_thinking": False,
                "blind_since": None,
            }
            self._page_state[pid] = st
        return st

    def reset_poll_tracking(self, page):
        st = self._state(page)
        st["stable_key"] = None
        st["stable_since"] = None
        st["last_poll_status"] = ""
        st["saw_thinking"] = False
        st["blind_since"] = None

    def reload_spec(self):
        fname = self.spec.get("_file")
        if not fname:
            return False
        path = ADAPTERS_DIR / fname
        if not path.is_file():
            return False
        try:
            new_spec = _load_single_spec(path)
            if not new_spec.get("response_selectors") or not new_spec.get("input_selectors"):
                return False
            cur_cmp = {k: v for k, v in self.spec.items() if k != "url_check"}
            new_cmp = {k: v for k, v in new_spec.items() if k != "url_check"}
            if new_cmp != cur_cmp:
                self.spec = new_spec
                print(f"Reloaded adapter spec: {fname}", flush=True)
                return True
        except Exception:
            pass
        return False

    def _record_poll_status(self, page, msg):
        st = self._state(page)
        if st["last_poll_status"] != msg:
            st["last_poll_status"] = msg
            if msg:
                print(f"[{self.spec['label']}] {msg}", flush=True)

    def last_poll_status(self, page):
        return self._state(page)["last_poll_status"]

    def use(self, link):
        self.link = link

    def open(self, page, link, front=True):
        self.use(link)
        navigation = page.goto(link, wait_until="domcontentloaded", timeout=60000)
        if navigation and navigation.status >= 400:
            raise RuntimeError(f"{self.spec['label']} returned HTTP {navigation.status}.")
        if front:
            page.bring_to_front()

        combined = ", ".join(f"{sel}:visible" for sel in self.spec["input_selectors"])
        try:
            page.locator(combined).first.wait_for(state="visible", timeout=60000)
        except Exception as err:
            challenge = detect_challenge(page, self.spec["key"])
            if challenge:
                raise RuntimeError(challenge) from err
            raise RuntimeError(f"Could not find {self.spec['label']} message box.") from err

        host = (urlparse(page.url).hostname or "").lower()
        if host not in self.spec["hosts"]:
            raise RuntimeError(f"Unexpected destination: {page.url}")
        print(f"{self.spec['label']} opened: {page.url}", flush=True)

    def _thinking_selector(self, page):
        return find_matching_detector(page, self.spec.get("thinking_detectors"))

    def _is_thinking(self, page):
        return bool(self._thinking_selector(page))

    def _response_snapshot(self, page):
        tc = self.spec.get("turn_completion")
        arg = {"responseSelectors": self.spec["response_selectors"], "turnCompletion": tc} if tc else self.spec["response_selectors"]
        try:
            snap = page.evaluate(SERIALIZE_RESPONSE_JS, arg)
            if isinstance(snap, dict):
                return snap
        except Exception:
            pass
        return {"count": 0, "text": ""}

    @staticmethod
    def _snapshot_key(snap):
        text = (snap or {}).get("text", "")
        if not text.strip():
            return None
        return (int(snap.get("count", 0)), len(text), text[:120], text[-120:])

    def latest(self, page):
        composer, _ = find_visible_locator(page, self.spec["input_selectors"], timeout=60)
        if composer is None:
            raise RuntimeError(f"Could not find {self.spec['label']} message box.")
        tc = self.spec.get("turn_completion")
        deadline = time.monotonic() + 60
        while True:
            thinking = self._is_thinking(page)
            snap = self._response_snapshot(page) if tc else None
            in_prog = bool(tc and snap and snap.get("state") == "in_progress")
            if not thinking and not in_prog:
                break
            if time.monotonic() >= deadline:
                raise TimeoutError(f"{self.spec['label']} is still generating a previous reply.")
            time.sleep(0.5)
        self.reset_poll_tracking(page)
        st = self._state(page)
        if tc:
            if (
                snap
                and snap.get("turnKey")
                and snap.get("state") == tc["complete_value"]
                and snap.get("copyCount", 0) >= 1
            ):
                key = snap["turnKey"]
            else:
                key = None
            st["previous_key"] = key
            return key
        key = self._snapshot_key(self._response_snapshot(page))
        st["previous_key"] = key
        return key

    def _check_destination(self, page):
        if not self.link:
            return
        current = urlparse(page.url)
        target = urlparse(self.link)
        if (
            current.scheme != "https"
            or (current.hostname or "").lower() not in self.spec["hosts"]
            or current.path.rstrip("/") != target.path.rstrip("/")
        ):
            raise RuntimeError(f"Incorrect {self.spec['label']} conversation: {page.url}")

    def _enter_quill_fallback(self, composer, text):
        composer.evaluate(
            """(el, value) => {
                el.focus();
                el.replaceChildren();
                for (const line of String(value).split('\\n')) {
                    const p = document.createElement('p');
                    p.textContent = line || '\\u00A0';
                    el.appendChild(p);
                }
                el.dispatchEvent(new Event('input', { bubbles: true }));
                el.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'insertText', data: value }));
            }""",
            text,
        )

    def _enter_and_send(self, page, message, strategy, wrap_entry_error=False):
        from browser_options import EntryError

        enter_pressed = False
        try:
            self._check_destination(page)
            composer_loc, _ = find_visible_locator(page, self.spec["input_selectors"], timeout=60)
            if composer_loc is None:
                raise RuntimeError(f"Could not find {self.spec['label']} message box.")
            if composer_loc.count() != 1:
                raise RuntimeError(f"Could not identify a unique {self.spec['label']} composer.")
            composer = composer_loc.first

            if strategy == "fill":
                composer.fill(message)
            elif strategy == "insert":
                composer.click()
                page.keyboard.press("ControlOrMeta+a")
                page.keyboard.press("Delete")
                page.keyboard.insert_text(message)
            elif strategy == "type":
                composer.click()
                page.keyboard.press("ControlOrMeta+a")
                page.keyboard.press("Delete")
                lines = message.split("\n")
                for n, line in enumerate(lines):
                    if line:
                        composer.press_sequentially(line, delay=5)
                    if n < len(lines) - 1:
                        page.keyboard.press("Shift+Enter")
            elif strategy == "quill":
                composer.click()
                page.keyboard.press("ControlOrMeta+a")
                page.keyboard.press("Delete")
                page.keyboard.insert_text(message)
                try:
                    current_text = composer.inner_text(timeout=1000).strip()
                except Exception:
                    current_text = ""
                if message.strip() and not current_text:
                    self._enter_quill_fallback(composer, message)
            else:
                raise ValueError(f"Unknown entry strategy: {strategy}")

            self._state(page)["last_sent_text"] = message
            print("\nSubmitting one message...", flush=True)
            enter_pressed = True

            # Prefer clicking the enabled send button (like Multi-AI Chat Desktop); else Enter.
            sent = False
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                btn_loc, _ = find_visible_locator(page, self.spec["send_button_selectors"], timeout=0)
                if btn_loc is not None:
                    btn = btn_loc.first
                    try:
                        if btn.is_enabled():
                            btn.click(timeout=5000)
                            sent = True
                            break
                    except Exception:
                        pass
                time.sleep(0.15)
            if not sent:
                composer.press("Enter")
        except Exception as error:
            if wrap_entry_error:
                raise EntryError(f"{type(error).__name__}: {error}", enter_pressed=enter_pressed)
            raise

    def send_message(self, page, message):
        self._enter_and_send(page, message, self.spec["input_strategy"], wrap_entry_error=False)

    def enter_alt(self, page, message, method):
        self._enter_and_send(page, message, method, wrap_entry_error=True)

    def _check_tab_attention(self, page):
        challenge = detect_challenge(page, self.spec["key"])
        if challenge:
            return challenge
        if has_any_detector(page, self.spec.get("logged_out_detectors")):
            return f"{self.spec['label']} appears signed out. Sign in on the tab first."
        return None

    def _note_blind_tick(self, page, st):
        now = time.monotonic()
        if st["blind_since"] is None:
            st["blind_since"] = now
            return
        blind_for = now - st["blind_since"]
        if blind_for >= self.ATTENTION_FAIL_FAST_S:
            attn = self._check_tab_attention(page)
            if attn:
                raise ReadIssue("needs_attention", attn)
        if st["saw_thinking"] and blind_for >= self.BLIND_FAIL_FAST_S:
            status = st["last_poll_status"] or "count=0 text=0"
            raise ReadIssue(
                "cant_read",
                f"{self.spec['label']} finished generating, but Switchboard couldn't read a reply ({status}). "
                "The site's DOM/selectors may have changed.",
            )

    def poll(self, page):
        st = self._state(page)
        thinking_sel = self._thinking_selector(page)
        if thinking_sel:
            st["stable_key"] = None
            st["stable_since"] = None
            st["saw_thinking"] = True
            st["blind_since"] = None
            self._record_poll_status(page, f"thinking ({thinking_sel})")
            return None

        tc = self.spec.get("turn_completion")
        snap = self._response_snapshot(page)
        if tc:
            turn_key = snap.get("turnKey")
            state = snap.get("state")
            copy_count = int(snap.get("copyCount") or 0)
            text = str(snap.get("text") or "")
            cancelled = tc.get("cancelled_value")
            if cancelled and state == cancelled and turn_key != st["previous_key"]:
                raise RuntimeError(f"{self.spec['label']} response was cancelled.")
            if not turn_key:
                st["stable_key"] = None
                st["stable_since"] = None
                self._record_poll_status(page, f"no turn element matching {tc['turn_selector']}")
                self._note_blind_tick(page, st)
                return None
            if turn_key == st["previous_key"]:
                st["stable_key"] = None
                st["stable_since"] = None
                st["blind_since"] = None
                self._record_poll_status(
                    page,
                    f"turn={turn_key} state={state} copy={copy_count} text={len(text)} (same as previous)",
                )
                return None
            if state != tc["complete_value"]:
                st["stable_key"] = None
                st["stable_since"] = None
                st["saw_thinking"] = True
                st["blind_since"] = None
                self._record_poll_status(
                    page,
                    f"turn={turn_key} state={state} copy={copy_count} text={len(text)} (waiting for {tc['complete_value']})",
                )
                return None
            if copy_count < 1:
                st["stable_key"] = None
                st["stable_since"] = None
                self._record_poll_status(
                    page,
                    f"turn={turn_key} state={state} copy={copy_count} text={len(text)} (waiting for copy button)",
                )
                self._note_blind_tick(page, st)
                return None
            if not text.strip():
                st["stable_key"] = None
                st["stable_since"] = None
                self._record_poll_status(
                    page,
                    f"turn={turn_key} state={state} copy={copy_count} text=0 (empty text)",
                )
                self._note_blind_tick(page, st)
                return None
            key = turn_key
        else:
            key = self._snapshot_key(snap)
            text = str(snap.get("text") or "")
            if key is None:
                st["stable_key"] = None
                st["stable_since"] = None
                self._record_poll_status(page, f"count={int(snap.get('count') or 0)} text=0 (empty text)")
                self._note_blind_tick(page, st)
                return None
            if key == st["previous_key"]:
                st["stable_key"] = None
                st["stable_since"] = None
                st["blind_since"] = None
                self._record_poll_status(
                    page,
                    f"count={int(snap.get('count') or 0)} text={len(text)} (same as previous)",
                )
                return None

        if st["last_sent_text"] and text.strip() == st["last_sent_text"].strip():
            st["stable_key"] = None
            st["stable_since"] = None
            st["blind_since"] = None
            self._record_poll_status(page, f"text={len(text)} (matches prompt echo)")
            return None

        st["blind_since"] = None
        st["saw_thinking"] = True
        now = time.monotonic()
        if key != st["stable_key"]:
            st["stable_key"] = key
            st["stable_since"] = now
            self._record_poll_status(page, f"stabilizing (text={len(text)})")
            return None

        if now - st["stable_since"] < self.spec["done_delay_s"]:
            self._record_poll_status(page, f"stabilizing (text={len(text)})")
            return None

        self._record_poll_status(page, f"ready (text={len(text)})")
        return key, text

    def read_new(self, context, page, previous, timeout):
        self.reset_poll_tracking(page)
        st = self._state(page)
        st["previous_key"] = previous
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            found = self.poll(page)
            if found and found[0] != previous:
                return found[1]
            time.sleep(0.4)
        detail = self.last_poll_status(page)
        raise TimeoutError(
            f"Timed out waiting for {self.spec['label']} reply."
            + (f" ({detail})" if detail else "")
        )

    def read_now(self, context, page, previous, timeout=8.0):
        """Hot-reload adapter selectors and check immediately without a long wait."""
        self.reload_spec()
        attn = self._check_tab_attention(page)
        if attn:
            raise ReadIssue("needs_attention", attn)
        thinking_sel = self._thinking_selector(page)
        if thinking_sel:
            raise ReadIssue(
                "still_working",
                f"{self.spec['label']} is still generating ({thinking_sel}). Use 'Keep waiting' to give it more time.",
            )
        self.reset_poll_tracking(page)
        st = self._state(page)
        st["previous_key"] = previous
        budget = max(float(timeout), float(self.spec.get("done_delay_s", 4.0)) + 2.5)
        deadline = time.monotonic() + budget
        while time.monotonic() < deadline:
            found = self.poll(page)
            if found and found[0] != previous:
                return found[1]
            time.sleep(0.35)
        thinking_sel = self._thinking_selector(page)
        status = self.last_poll_status(page)
        if thinking_sel or "state=in_progress" in status:
            raise ReadIssue(
                "still_working",
                f"{self.spec['label']} is still generating ({thinking_sel or status}). Use 'Keep waiting' to give it more time.",
            )
        raise ReadIssue(
            "cant_read",
            f"No readable new reply from {self.spec['label']} right now ({status or 'empty'}).",
        )

    def diagnose_read(self, page, error=None):
        """Classify a read error as still_working, cant_read, capture_failed, or needs_attention."""
        status = self.last_poll_status(page) if page is not None else ""
        if isinstance(error, ReadIssue):
            return {"reason": error.reason, "summary": str(error), "poll_status": status}
        if page is not None:
            attn = self._check_tab_attention(page)
            if attn:
                return {"reason": "needs_attention", "summary": attn, "poll_status": status}
            thinking_sel = self._thinking_selector(page)
            if thinking_sel:
                return {
                    "reason": "still_working",
                    "summary": f"{self.spec['label']} appears to still be generating ({thinking_sel}).",
                    "poll_status": status,
                }
        if any(tok in status for tok in ("thinking (", "state=in_progress", "stabilizing (")):
            return {
                "reason": "still_working",
                "summary": f"{self.spec['label']} was still generating or updating when the wait ended ({status}).",
                "poll_status": status,
            }
        if isinstance(error, TimeoutError):
            if any(tok in status for tok in ("count=0", "empty text", "no turn element", "waiting for copy button", "same as previous")):
                return {
                    "reason": "cant_read",
                    "summary": f"{self.spec['label']} is not showing a readable new reply ({status}). Check the tab or adapter selectors.",
                    "poll_status": status,
                }
            return {
                "reason": "still_working",
                "summary": f"{self.spec['label']} did not finish within the wait limit.",
                "poll_status": status,
            }
        return {
            "reason": "capture_failed",
            "summary": f"Reading {self.spec['label']} errored ({type(error).__name__ if error else 'Error'}). Check the tab or paste the reply manually.",
            "poll_status": status,
        }

    def capture_clipboard(self, context, page, text):
        return text

    def capture_inpage(self, context, page, text):
        return text

    def verify(self, page, key):
        if self._is_thinking(page):
            raise RuntimeError(f"{self.spec['label']} started generating again.")
        tc = self.spec.get("turn_completion")
        snap = self._response_snapshot(page)
        if tc:
            if (
                snap.get("turnKey") != key
                or snap.get("state") != tc["complete_value"]
                or int(snap.get("copyCount") or 0) < 1
                or not str(snap.get("text") or "").strip()
            ):
                raise RuntimeError(f"{self.spec['label']} response changed or disappeared.")
        elif self._snapshot_key(snap) is None:
            raise RuntimeError(f"{self.spec['label']} response disappeared.")

    def count(self, page):
        for sel in self.spec.get("turn_selectors", []) + self.spec["response_selectors"]:
            try:
                n = page.locator(sel).count()
                if n > 0:
                    return n
            except Exception:
                continue
        return 0

    _LAST_TURN_SIG_JS = r"""(selectors) => {
      for (const sel of selectors) {
        let els = [];
        try { els = Array.from(document.querySelectorAll(sel)); } catch { continue; }
        if (!els.length) continue;
        const last = els[els.length - 1];
        const key = last.getAttribute("data-turn-key")
          || last.getAttribute("data-testid")
          || last.getAttribute("data-message-id")
          || last.id
          || "";
        const txt = (last.innerText || last.textContent || "").trim().replace(/\s+/g, " ");
        return `${sel}|${els.length}|${key}|${txt.slice(0, 120)}`;
      }
      return null;
    }"""

    def send_snapshot(self, page):
        """Capture turn count, last-turn signature, and latest reply state before/after sending."""
        selectors = list(self.spec.get("turn_selectors", [])) + list(self.spec["response_selectors"])
        last_turn = None
        try:
            last_turn = page.evaluate(self._LAST_TURN_SIG_JS, selectors)
        except Exception:
            last_turn = None
        snap = self._response_snapshot(page)
        return {
            "count": self.count(page),
            "reply_key": self._snapshot_key(snap),
            "reply_text": str(snap.get("text") or ""),
            "last_turn": last_turn,
        }

    def confirm_sent(self, page, before):
        """Confirm a submitted message appeared, even if DOM virtualization caps turn count."""
        if not isinstance(before, dict):
            return self.count(page) > before
        if self._is_thinking(page):
            return True
        now = self.send_snapshot(page)
        if now["count"] > before.get("count", 0):
            return True
        if (before.get("last_turn") is not None and now.get("last_turn") is not None
                and now.get("last_turn") != before.get("last_turn")):
            return True
        if now.get("reply_key") is not None and now.get("reply_key") != before.get("reply_key"):
            return True
        if now.get("reply_text") and now.get("reply_text") != before.get("reply_text"):
            return True
        return False

    def activity(self, page):
        snap = self._response_snapshot(page)
        return int(snap.get("count") or 0) * 1_000_000 + len(str(snap.get("text") or ""))

    def set_marker(self, page, marker):
        import browser_options as bo
        bo.set_marker(page, marker)

    def check_marker(self, page, marker):
        import browser_options as bo
        return bo.check_marker(page, marker)

    def readiness(self, page):
        return check_site_readiness(page, self.spec)


class SiteRouter:
    """Routes a base site key (e.g. 'chatgpt') between its primary adapter
    and any variant adapters (e.g. 'chatgpt-work') based on the live page DOM."""

    def __init__(self, primary, variants):
        self.primary = primary
        self.variants = list(variants)
        self._page_map = {}
        self._last_adapter = primary
        self._hydration_timeout = 5.0
        self.link = ""

    @property
    def uses_clipboard(self):
        return getattr(self._last_adapter, "uses_clipboard", True)

    def use(self, link):
        self.link = link
        self.primary.use(link)
        for v in self.variants:
            v.use(link)

    @staticmethod
    def _safe_count(page, selector):
        try:
            return page.locator(selector).count()
        except Exception:
            return 0

    def _primary_composer(self):
        comp = getattr(getattr(self.primary, "send", None), "COMPOSER", None)
        if comp:
            return comp
        sels = self.primary.spec.get("input_selectors", [])
        return sels[0] if sels else None

    def _wait_hydrated(self, page, timeout=None):
        limit = self._hydration_timeout if timeout is None else timeout
        deadline = time.monotonic() + max(0.0, limit)
        primary_comp = self._primary_composer()
        turn_sels = self.primary.spec.get("turn_selectors", [])
        while True:
            for v in self.variants:
                if has_any_detector(page, v.spec.get("detect_selectors")):
                    return
            if primary_comp and has_any_detector(page, [primary_comp]):
                if not turn_sels or any(self._safe_count(page, s) > 0 for s in turn_sels):
                    return
            if time.monotonic() >= deadline:
                return
            time.sleep(0.25)

    def _select(self, page):
        pid = id(page)
        for v in self.variants:
            if has_any_detector(page, v.spec.get("detect_selectors")):
                if self._page_map.get(pid) is not v:
                    self._page_map[pid] = v
                    print(f"Detected {v.spec['label']} layout.", flush=True)
                v.use(self.link)
                self._last_adapter = v
                return v

        prev = self._page_map.get(pid)
        primary_comp = self._primary_composer()
        if prev in self.variants and not (primary_comp and has_any_detector(page, [primary_comp])):
            prev.use(self.link)
            self._last_adapter = prev
            return prev

        self._page_map[pid] = self.primary
        self.primary.use(self.link)
        self._last_adapter = self.primary
        return self.primary

    def open(self, page, link, front=True):
        self.use(link)
        navigation = page.goto(link, wait_until="domcontentloaded", timeout=60000)
        if navigation and navigation.status >= 400:
            raise RuntimeError(f"{self.primary.spec['label']} returned HTTP {navigation.status}.")
        if front:
            page.bring_to_front()

        selectors = []
        primary_comp = self._primary_composer()
        if primary_comp:
            selectors.append(primary_comp)
        selectors.extend(self.primary.spec.get("input_selectors", []))
        for v in self.variants:
            selectors.extend(v.spec.get("input_selectors", []))
        seen = set()
        ordered = [s for s in selectors if s and not (s in seen or seen.add(s))]
        combined = ", ".join(f"{s}:visible" for s in ordered)
        try:
            page.locator(combined).first.wait_for(state="visible", timeout=60000)
        except Exception as err:
            challenge = detect_challenge(page, self.primary.spec["key"])
            if challenge:
                raise RuntimeError(challenge) from err
            raise RuntimeError(f"Could not find {self.primary.spec['label']} message box.") from err

        allowed_hosts = set(self.primary.spec["hosts"])
        for v in self.variants:
            allowed_hosts.update(v.spec["hosts"])
        host = (urlparse(page.url).hostname or "").lower()
        if host not in allowed_hosts:
            raise RuntimeError(f"Unexpected destination: {page.url}")

        self._wait_hydrated(page)
        adapter = self._select(page)
        print(f"{adapter.spec['label']} opened: {page.url}", flush=True)

    def latest(self, page):
        if self._page_map.get(id(page)) not in self.variants:
            self._wait_hydrated(page)
        return self._select(page).latest(page)

    def send_message(self, page, message):
        return self._select(page).send_message(page, message)

    def read_new(self, context, page, previous, timeout):
        return self._select(page).read_new(context, page, previous, timeout)

    def capture_clipboard(self, context, page, target):
        return self._select(page).capture_clipboard(context, page, target)

    def capture_inpage(self, context, page, target):
        return self._select(page).capture_inpage(context, page, target)

    def poll(self, page):
        return self._select(page).poll(page)

    def verify(self, page, key):
        return self._select(page).verify(page, key)

    def enter_alt(self, page, message, method):
        return self._select(page).enter_alt(page, message, method)

    def count(self, page):
        return self._select(page).count(page)

    def send_snapshot(self, page):
        sel = self._select(page)
        return sel.send_snapshot(page) if hasattr(sel, "send_snapshot") else sel.count(page)

    def confirm_sent(self, page, before):
        sel = self._select(page)
        if hasattr(sel, "confirm_sent"):
            return sel.confirm_sent(page, before)
        return sel.count(page) > before

    def activity(self, page):
        return self._select(page).activity(page)

    def set_marker(self, page, marker):
        return self._select(page).set_marker(page, marker)

    def check_marker(self, page, marker):
        return self._select(page).check_marker(page, marker)

    def readiness(self, page):
        return self._select(page).readiness(page)

    def last_poll_status(self, page):
        sel = self._select(page)
        return sel.last_poll_status(page) if hasattr(sel, "last_poll_status") else ""

    def reload_spec(self):
        changed = bool(self.primary.reload_spec())
        for v in self.variants:
            if v.reload_spec():
                changed = True
        return changed

    def reset_poll_tracking(self, page):
        sel = self._select(page)
        if hasattr(sel, "reset_poll_tracking"):
            sel.reset_poll_tracking(page)

    def read_now(self, context, page, previous, timeout=8.0):
        sel = self._select(page)
        if hasattr(sel, "read_now"):
            return sel.read_now(context, page, previous, timeout=timeout)
        return sel.read_new(context, page, previous, timeout)

    def diagnose_read(self, page, error=None):
        sel = self._select(page)
        if hasattr(sel, "diagnose_read"):
            return sel.diagnose_read(page, error)
        return {"reason": "capture_failed", "summary": str(error or ""), "poll_status": ""}


def load_sites(test_mode, fake_site_factory):
    """Return {site_key: site_adapter}. Imports probes only when not in test mode."""
    if test_mode:
        return {"test": fake_site_factory()}

    import grok_send_probe as grok_send
    import grok_read_probe as grok_read
    import chatgpt_send_probe as chatgpt_send
    import chatgpt_read_probe as chatgpt_read

    proven = {
        "grok": (grok_send, grok_read, open_grok),
        "chatgpt": (chatgpt_send, chatgpt_read, open_chatgpt),
    }

    sites = {}
    for key, spec in SITE_SPECS.items():
        if spec.get("proven") and key in proven:
            primary = ProvenSite(spec, *proven[key])
        else:
            primary = AdapterSite(spec)
        variants = [AdapterSite(v) for v in VARIANT_SPECS.get(key, [])]
        sites[key] = SiteRouter(primary, variants) if variants else primary
    return sites
