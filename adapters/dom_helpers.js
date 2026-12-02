// Browser-side DOM serialization, anti-bot challenge detection, and turn fingerprinting.
// Adapted from Multi-AI Chat Desktop (MIT License).
// Loaded by sites.py and lintable directly with: node --check adapters/dom_helpers.js

function serializeResponse(arg) {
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
}

function checkChallenge(siteKey) {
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
}

function lastTurnSignature(selectors) {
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
}
