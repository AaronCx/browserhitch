"""Accessibility-tree snapshots with stable, agent-facing refs.

The snapshot is the core observation contract. The agent reads a token-lean text tree where
every actionable element carries a ref (``@e1``, ``@e2`` …) and then acts on those refs — it
never sends raw CSS/XPath. The cardinal property (contract test #2) is **ref stability**: on
an unchanged page, the same ref resolves to the same element across consecutive snapshots.

How stability is achieved without depending on unstable Playwright internals: a single injected
JS function walks the live DOM in document order, applies a fixed "interesting element" filter,
and assigns ``e1, e2, …`` in that deterministic order, tagging each element with a
``data-bh-ref`` attribute. Because the traversal and filter are identical every call, an
unchanged DOM yields identical refs; and because elements are tagged, resolving a ref later is a
robust attribute selector (``[data-bh-ref="e1"]``) rather than a positional guess.

This module holds the injected script plus the *pure* Python helpers (ref normalization, node →
Snapshot building, text rendering) so they are unit-testable without launching a browser.
"""

from __future__ import annotations

import re
from typing import Any

from browserhitch.models import Snapshot, SnapshotNode

_REF_RE = re.compile(r"^e\d+$")

# Roles we treat as directly actionable by the agent.
INTERACTIVE_ROLES = frozenset(
    {
        "link",
        "button",
        "textbox",
        "searchbox",
        "checkbox",
        "radio",
        "combobox",
        "listbox",
        "option",
        "slider",
        "spinbutton",
        "menuitem",
        "menuitemcheckbox",
        "menuitemradio",
        "tab",
        "switch",
        # Not an ARIA role: an element made clickable by script (cursor:pointer, onclick,
        # tabindex) with no semantic role, e.g. <span class="link" onclick=...>.
        "clickable",
    }
)

# The injected snapshot function. Returns a flat, document-ordered list of node descriptors and
# tags each described element with data-bh-ref so refs can be resolved as attribute selectors.
# Self-contained and engine-agnostic (chromium/firefox/webkit/camoufox all run it identically).
SNAPSHOT_JS = r"""
() => {
  const ROLE_BY_TAG = {
    A: 'link', BUTTON: 'button', SELECT: 'combobox', TEXTAREA: 'textbox',
    H1: 'heading', H2: 'heading', H3: 'heading', H4: 'heading', H5: 'heading', H6: 'heading',
    NAV: 'navigation', MAIN: 'main', HEADER: 'banner', FOOTER: 'contentinfo', FORM: 'form',
    UL: 'list', OL: 'list', LI: 'listitem', IMG: 'img', LABEL: 'label', P: 'paragraph',
    TABLE: 'table', SECTION: 'region', ARTICLE: 'article', SUMMARY: 'button', OPTION: 'option',
  };
  const INPUT_ROLE = (t) => {
    t = (t || 'text').toLowerCase();
    if (t === 'checkbox') return 'checkbox';
    if (t === 'radio') return 'radio';
    if (t === 'button' || t === 'submit' || t === 'reset') return 'button';
    if (t === 'range') return 'slider';
    if (t === 'search') return 'searchbox';
    if (t === 'hidden') return null;
    if (t === 'number') return 'spinbutton';
    return 'textbox';
  };
  const collapse = (s) => (s || '').replace(/\s+/g, ' ').trim();
  // Elements may live in open shadow roots or same-origin frames: style them with their own
  // window, and walk "up" across shadow hosts and frame elements.
  const cs = (el) => (el.ownerDocument.defaultView || window).getComputedStyle(el);
  const parentOf = (el) => {
    if (el.parentElement) return el.parentElement;
    const root = el.getRootNode && el.getRootNode();
    if (root && root.host) return root.host;
    const win = el.ownerDocument && el.ownerDocument.defaultView;
    return (win && win.frameElement) || null;
  };
  const visible = (el) => {
    const s = cs(el);
    if (s.display === 'none' || s.visibility === 'hidden' || s.opacity === '0') return false;
    if (el.hasAttribute('hidden')) return false;
    if (el.getAttribute('aria-hidden') === 'true') return false;
    return true;
  };
  const roleOf = (el) => {
    const explicit = el.getAttribute('role');
    if (explicit) return collapse(explicit).split(' ')[0];
    if (el.tagName === 'INPUT') return INPUT_ROLE(el.getAttribute('type'));
    return ROLE_BY_TAG[el.tagName] || null;
  };
  const nameOf = (el) => {
    const al = el.getAttribute('aria-label');
    if (al && collapse(al)) return collapse(al);
    const scope = el.getRootNode ? el.getRootNode() : document;  // document or shadow root
    const lb = el.getAttribute('aria-labelledby');
    if (lb) {
      const txt = lb.split(/\s+/).map((id) => {
        const e = scope.getElementById ? scope.getElementById(id) : null;
        return e ? e.innerText : '';
      }).join(' ');
      if (collapse(txt)) return collapse(txt);
    }
    if (el.id && scope.querySelector) {
      const escaped = window.CSS ? CSS.escape(el.id) : el.id;
      const lab = scope.querySelector('label[for="' + escaped + '"]');
      if (lab && collapse(lab.innerText)) return collapse(lab.innerText);
    }
    const wrap = el.closest && el.closest('label');
    if (wrap && collapse(wrap.innerText)) return collapse(wrap.innerText);
    for (const attr of ['placeholder', 'alt', 'title', 'value']) {
      const v = el.getAttribute(attr);
      if (v && collapse(v)) return collapse(v);
    }
    const TEXT_TAGS = [
      'BUTTON', 'A', 'H1', 'H2', 'H3', 'H4', 'H5', 'H6', 'LABEL', 'LI', 'P', 'SUMMARY', 'OPTION',
    ];
    if (TEXT_TAGS.includes(el.tagName)) {
      const t = collapse(el.innerText);
      if (t) return t.slice(0, 200);
    }
    // An image-only link or icon-only button is named by its image's alt or icon's label.
    if (el.tagName === 'A' || el.tagName === 'BUTTON') {
      const media = el.querySelector('img[alt], svg[aria-label], svg title, [aria-label]');
      if (media) {
        const label = media.getAttribute('alt') || media.getAttribute('aria-label')
          || media.textContent;
        if (collapse(label)) return collapse(label).slice(0, 200);
      }
    }
    return '';
  };
  const valueOf = (el) => {
    if (el.tagName === 'INPUT') {
      const t = (el.getAttribute('type') || 'text').toLowerCase();
      if (t === 'checkbox' || t === 'radio') return null;  // 'checked' conveys state, not value
      return el.value || '';
    }
    if (el.tagName === 'TEXTAREA' || el.tagName === 'SELECT') return el.value || '';
    return null;
  };
  const depthOf = (el) => {
    let d = 0, p = el;
    while (p && p !== document.body) { p = parentOf(p); d += 1; }
    return Math.min(d, 20);
  };
  const interactiveRoles = new Set([
    'link', 'button', 'textbox', 'searchbox', 'checkbox', 'radio', 'combobox', 'listbox',
    'option', 'slider', 'spinbutton', 'menuitem', 'menuitemcheckbox', 'menuitemradio',
    'tab', 'switch', 'clickable',
  ]);
  const SKIP_TAGS = new Set(['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEMPLATE']);
  // Roles that say nothing about clickability, so script-made interactivity may upgrade them
  // (custom dropdown options are usually <li>). Not 'paragraph': text inside a <p> must stay.
  const UPGRADABLE = new Set(['listitem', 'img']);
  // An element with no semantic role that script made interactive. cursor:pointer is
  // inherited, so only the element where it starts counts (not every child of a link).
  const scriptRole = (el) => {
    if (el.tagName === 'BODY') return null;  // `body {cursor:pointer}` is an iOS workaround
    if (el.isContentEditable && !(el.parentElement && el.parentElement.isContentEditable)) {
      return 'textbox';
    }
    const tabindex = (el.getAttribute('tabindex') || '').trim();
    if (el.hasAttribute('onclick') || (tabindex !== '' && Number(tabindex) >= 0)) {
      return 'clickable';
    }
    const parent = parentOf(el);
    if (cs(el).cursor === 'pointer'
        && !(parent && parent !== document.body && cs(parent).cursor === 'pointer')) {
      return 'clickable';
    }
    return null;
  };
  const ownText = (el) => collapse(Array.from(el.childNodes)
    .filter((c) => c.nodeType === 3).map((c) => c.textContent).join(' '));
  // Bounding box in top-level viewport coordinates (adds enclosing frames' offsets).
  const topRect = (el) => {
    const b = el.getBoundingClientRect();
    let x = b.left, y = b.top;
    for (let w = el.ownerDocument.defaultView; w && w.frameElement; w = w.parent) {
      const f = w.frameElement.getBoundingClientRect();
      x += f.left; y += f.top;
    }
    return {left: x, top: y, right: x + b.width, bottom: y + b.height,
      width: b.width, height: b.height};
  };
  const inView = (el) => {
    const b = topRect(el);
    return b.width > 0 && b.height > 0 && b.bottom > 0 && b.right > 0
      && b.top < window.innerHeight && b.left < window.innerWidth;
  };
  // Present in the DOM but not visible to a person: zero-size or transparent text, a visually
  // hidden clip, or parked so far off the page that no scrolling reaches it. Hidden prompt
  // injections and honeypot fields use exactly these tricks, so such nodes are not offered.
  // Something on screen besides text: an image or icon inside, a background image, a ::before /
  // ::after glyph, or gradient text (background-clip:text, whose `color` is transparent).
  const MEDIA = 'img,svg,canvas,video,picture,input,select,textarea';
  const drawsSomething = (el) => {
    if (el.matches(MEDIA) || (el.querySelector && el.querySelector(MEDIA))) return true;
    for (let p = el, i = 0; p && i < 4; i += 1, p = parentOf(p)) {
      const ps = cs(p);
      if (ps.backgroundClip === 'text' || ps.webkitBackgroundClip === 'text') return true;
    }
    const s = cs(el);
    if (s.backgroundImage && s.backgroundImage !== 'none') return true;
    const view = el.ownerDocument.defaultView || window;
    for (const pseudo of ['::before', '::after']) {
      const content = view.getComputedStyle(el, pseudo).content;
      if (content && content !== 'none' && content !== 'normal' && content !== '""') return true;
    }
    return false;
  };
  const sizeOrColorHidesText = (s) => {
    if (parseFloat(s.fontSize) < 1) return true;
    // Fully transparent text: alpha 0 in rgba(r, g, b, 0) or rgb(r g b / 0). (Not merely a
    // color ending in 0: black is rgb(0, 0, 0).)
    const c = s.color.replace(/\s/g, '');
    return c === 'transparent' || /^rgba\([\d.]+,[\d.]+,[\d.]+,0(\.0+)?\)$/.test(c)
      || /\/0(\.0+)?%?\)$/.test(c);
  };
  const clipped = (s) => /rect\(0(px)?,0(px)?,0(px)?,0(px)?\)/.test(s.clip.replace(/\s/g, ''))
    || /inset\(50%\)/.test(s.clipPath);
  const effectivelyInvisible = (el, role) => {
    // Zero-size / transparent text only hides plain text: links and buttons styled that way are
    // usually icon or image controls, and anything that draws an image or glyph is visible.
    if (!interactiveRoles.has(role) && sizeOrColorHidesText(cs(el)) && !drawsSomething(el)) {
      return true;
    }
    const b = el.getBoundingClientRect(), w = el.ownerDocument.defaultView || window;
    const offPage = b.right + w.scrollX <= 0 || b.bottom + w.scrollY <= 0;
    for (let p = el, i = 0; p && i < 6; i += 1, p = parentOf(p)) {
      const ps = cs(p);
      // A visually hidden (sr-only) clip on the element or a near ancestor.
      if (clipped(ps)) return true;
      // Parked off the page with absolute/fixed positioning (the classic `left:-9999px`), and
      // actually at negative page coordinates: a popover placed above its anchor is not.
      if (offPage && (ps.position === 'absolute' || ps.position === 'fixed')
          && (parseFloat(ps.left) <= -500 || parseFloat(ps.top) <= -500)) return true;
    }
    return false;
  };
  // Elements whose emitted name already includes all of their text (so descendants' text is
  // not repeated as separate text nodes).
  const NAMED_BY_TEXT = new Set(['BUTTON', 'A', 'H1', 'H2', 'H3', 'H4', 'H5', 'H6', 'LI', 'P',
    'SUMMARY', 'OPTION']);
  const coversText = new Set();
  const actionable = new Set();  // emitted interactive elements (a click inside one is theirs)
  const within = (el, set) => {
    for (let p = parentOf(el); p; p = parentOf(p)) if (set.has(p)) return true;
    return false;
  };
  // Text coverage stops at shadow-root and frame boundaries: an ancestor's innerText (its name)
  // never includes shadow or frame content, so it can't stand in for it.
  const coveredText = (el) => {
    for (let p = el.parentElement; p; p = p.parentElement) if (coversText.has(p)) return true;
    return false;
  };
  // Own computed style is not enough: children of a display:none, [hidden] or visibility:hidden
  // container still report their own style as visible but render nothing. An opacity:0 ancestor
  // counts only on screen: off screen it is usually a reveal-on-scroll animation's start state.
  // Exempt: <option>s of a closed <select>, image-map <area>s, and display:contents elements,
  // none of which have a box of their own.
  const rendered = (el) => {
    if (['OPTION', 'OPTGROUP', 'AREA'].includes(el.tagName)) return true;
    if (cs(el).display === 'contents') return true;
    if (!el.checkVisibility) return el.getClientRects().length > 0;
    if (!el.checkVisibility({visibilityProperty: true})) return false;
    return el.checkVisibility({opacityProperty: true}) || !inView(el);
  };
  // The element's emitted name holds all of its text only if that text fits the 200-char name.
  const nameHoldsAllText = (el) => collapse(el.innerText || el.textContent).length <= 200;
  const svgName = (el) => {
    const t = el.querySelector('title');
    return collapse(el.getAttribute('aria-label') || (t ? t.textContent : ''));
  };
  const MAX_NODES = 2000;  // non-text nodes
  const MAX_TEXT = 3000;   // text nodes get their own cap so they can't crowd out controls

  // Document order across open shadow roots and same-origin frames (frameset pages included:
  // their `body` is the <frameset>). Cross-origin frames can't be read from page script.
  const all = [];
  const collect = (root) => {
    for (const el of root.querySelectorAll('*')) {
      all.push(el);
      if (el.shadowRoot) collect(el.shadowRoot);
      if (el.tagName === 'IFRAME' || el.tagName === 'FRAME') {
        let d = null;
        try { d = el.contentDocument; } catch (e) { d = null; }
        if (d && d.body) { all.push(d.body); collect(d.body); }
      }
    }
  };
  const out = [];
  let n = 0, nMain = 0, nText = 0;
  if (!document.body) return out;
  all.push(document.body);
  collect(document.body);
  for (const el of all) el.removeAttribute('data-bh-ref');  // refs are re-issued every snapshot
  for (const el of all) {
    if (SKIP_TAGS.has(el.tagName.toUpperCase())) continue;
    if (el.ownerSVGElement) continue;  // inside an <svg>: the <svg> itself is the leaf
    const isSvg = el.tagName.toLowerCase() === 'svg';
    let r = isSvg ? null : roleOf(el);
    if (r === 'label') {  // labels only name their inputs; their text is already in that name
      coversText.add(el);
      continue;
    }
    let name = '';
    if (UPGRADABLE.has(r) && scriptRole(el) === 'clickable') r = 'clickable';
    if (!r) {
      r = scriptRole(el);
      if (r === 'clickable') {
        if (!visible(el) || !rendered(el) || within(el, actionable)) continue;
        name = (isSvg ? svgName(el)
          : collapse(el.getAttribute('aria-label') || el.innerText)).slice(0, 200);
      } else if (r === null) {
        if (isSvg) {  // a non-interactive icon or chart: keep it only if it is labelled
          const label = svgName(el);
          if (!label || !rendered(el)) continue;
          r = 'img';
          name = label.slice(0, 200);
        } else {
        // Plain text sitting directly in an unnamed element (div/span/td...).
        const t = ownText(el);
        if (!t || coveredText(el) || !visible(el) || !rendered(el)) continue;
        if (nText >= MAX_TEXT) continue;
        r = 'text';
        name = t.slice(0, 200);
        }
      }
    }
    if (!visible(el) || !rendered(el) || effectivelyInvisible(el, r)) continue;
    if (!name) name = nameOf(el);
    const interactive = interactiveRoles.has(r);
    if (!interactive && !name && r !== 'heading') continue;
    // A wrapper whose text overflows its name must not hide what is inside it.
    const wholeText = nameHoldsAllText(el);
    if ((r === 'clickable' || NAMED_BY_TEXT.has(el.tagName)) && wholeText) coversText.add(el);
    if (interactive && (r !== 'clickable' || wholeText)) actionable.add(el);
    if (r === 'text') nText += 1; else nMain += 1;
    n += 1;
    const ref = 'e' + n;
    el.setAttribute('data-bh-ref', ref);
    const isCheck = el.tagName === 'INPUT' && (el.type === 'checkbox' || el.type === 'radio');
    out.push({
      ref,
      role: r,
      name,
      value: valueOf(el),
      depth: depthOf(el),
      disabled: !!(el.disabled || el.getAttribute('aria-disabled') === 'true'),
      checked: isCheck ? !!el.checked : null,
      in_view: inView(el),
    });
    if (nMain >= MAX_NODES) break;
  }
  return out;
}
"""


def normalize_ref(ref: str) -> str:
    """Validate and canonicalize an agent-supplied ref to its ``eN`` data-attribute form.

    Accepts ``"@e1"`` or ``"e1"``. Raises ``ValueError`` on anything else — this is also the
    guard against injection through the ref selector (only ``e\\d+`` is ever interpolated).
    """
    if not isinstance(ref, str):
        raise ValueError(f"ref must be a string, got {type(ref).__name__}")
    cleaned = ref.strip()
    if cleaned.startswith("@"):
        cleaned = cleaned[1:]
    if not _REF_RE.match(cleaned):
        raise ValueError(
            f"invalid ref {ref!r}; expected a snapshot ref like '@e1' (use refs from snapshot())"
        )
    return cleaned


def ref_selector(ref: str) -> str:
    """CSS selector that resolves a normalized/raw ref to its tagged element."""
    return f'[data-bh-ref="{normalize_ref(ref)}"]'


def _display_ref(raw: str) -> str:
    """Agent-facing form of a JS-returned ref id (``e1`` → ``@e1``)."""
    return raw if raw.startswith("@") else f"@{raw}"


def build_snapshot(
    url: str,
    title: str,
    raw_nodes: list[dict[str, Any]],
    max_chars: int,
) -> Snapshot:
    """Build a :class:`Snapshot` from the JS node descriptors plus a rendered text tree."""
    nodes = tuple(
        SnapshotNode(
            ref=_display_ref(str(node["ref"])),
            role=str(node.get("role", "")),
            name=str(node.get("name", "") or ""),
            value=(None if node.get("value") is None else str(node.get("value"))),
            depth=int(node.get("depth", 0) or 0),
            disabled=bool(node.get("disabled", False)),
            checked=node.get("checked"),
            in_view=bool(node.get("in_view", True)),
        )
        for node in raw_nodes
    )
    full_text = render_nodes_text(nodes)
    if len(full_text) <= max_chars:
        return Snapshot(url=url, title=title, nodes=nodes, text=full_text, truncated=False)
    return Snapshot(
        url=url, title=title, nodes=nodes, text=_prioritized_text(nodes, max_chars), truncated=True
    )


def _priority(node: SnapshotNode) -> int:
    """Lower is kept first: what the agent can act on and see now, then the rest of the page."""
    interactive = node.role in INTERACTIVE_ROLES
    if node.in_view:
        return 0 if interactive else 1
    if interactive:
        return 2
    return 3 if node.role == "heading" else 4


def _prioritized_text(nodes: tuple[SnapshotNode, ...], max_chars: int) -> str:
    """Fit the snapshot into ``max_chars`` by priority, not document order.

    Plain truncation keeps only the top of the page, so on a long page most controls vanish.
    Instead nodes are admitted by :func:`_priority` (interactive + on-screen first) until the
    budget is spent, then rendered in document order, with a closing line that says how much
    was left out and how to reach it.
    """

    def footer(omitted: int) -> str:
        return (
            f"- [{omitted} more elements not shown; "
            "use find(text) to locate one by its name or text]"
        )

    # Upper bound per line: its zero-indent rendering plus the indent it can have relative to
    # the shallowest node overall (the kept set's shallowest node is never shallower), + newline.
    base = min(n.depth for n in nodes)
    lengths = [len(render_nodes_text((n,))) + 2 * (n.depth - base) + 1 for n in nodes]
    order = sorted(range(len(nodes)), key=lambda i: (_priority(nodes[i]), i))
    budget = max_chars - len(footer(len(nodes)))  # widest footer this page can need
    kept: set[int] = set()
    for i in order:
        if lengths[i] <= budget:
            kept.add(i)
            budget -= lengths[i]
    tail = footer(len(nodes) - len(kept))
    if not kept:
        return tail[:max_chars]  # only if max_chars cannot even hold the footer
    return f"{render_nodes_text(tuple(nodes[i] for i in sorted(kept)))}\n{tail}"


def render_nodes_text(nodes: tuple[SnapshotNode, ...]) -> str:
    """Render nodes as an indented, token-lean tree the agent reads."""
    lines: list[str] = []
    base = min((n.depth for n in nodes), default=0)
    for node in nodes:
        indent = "  " * max(0, node.depth - base)
        parts = [f"{node.role}"]
        if node.name:
            parts.append(f'"{node.name}"')
        if node.value:
            parts.append(f"value={node.value!r}")
        flags = []
        if node.disabled:
            flags.append("disabled")
        if node.checked is not None:
            flags.append("checked" if node.checked else "unchecked")
        if flags:
            parts.append(f"[{', '.join(flags)}]")
        lines.append(f"{indent}- {' '.join(parts)} {node.ref}")
    return "\n".join(lines)
