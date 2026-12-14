"""Page-side helpers shared by every backend that evaluates JavaScript.

The snapshot (``snapshot.SNAPSHOT_JS``) tags elements inside open shadow roots and same-origin
frames, not just the top document, so the helpers that act on a ref must look in the same places.
Each constant is a function expression; backends call it as ``(<JS>)(args)``.
"""

from __future__ import annotations

# (id) -> Element | null. Finds [data-bh-ref=id] in the document, open shadow roots, and
# same-origin frames (cross-origin frames are unreachable from page script).
DEEP_FIND_JS = r"""
(id) => {
  const sel = '[data-bh-ref="' + id + '"]';
  const search = (root) => {
    const hit = root.querySelector(sel);
    if (hit) return hit;
    for (const el of root.querySelectorAll('*')) {
      if (el.shadowRoot) { const h = search(el.shadowRoot); if (h) return h; }
      if (el.tagName === 'IFRAME' || el.tagName === 'FRAME') {
        let d = null;
        try { d = el.contentDocument; } catch (e) { d = null; }
        if (d) { const h = search(d); if (h) return h; }
      }
    }
    return null;
  };
  return search(document);
}
"""

# (opts) -> Promise<{quiet: bool, waited_ms: int}>. Resolves once the DOM has gone `quiet_ms`
# without structural or text changes, or after `max_ms`. Attribute/style churn (animations) is
# ignored so a spinner's CSS doesn't keep it waiting.
SETTLE_JS = r"""
(opts) => new Promise((resolve) => {
  const quietMs = opts.quiet_ms || 300, maxMs = opts.max_ms || 2500, t0 = Date.now();
  if (!document.documentElement) { resolve({quiet: true, waited_ms: 0}); return; }
  let timer = null;
  const done = (quiet) => {
    obs.disconnect(); clearTimeout(timer); clearTimeout(cap);
    resolve({quiet, waited_ms: Date.now() - t0});
  };
  const obs = new MutationObserver(() => {
    clearTimeout(timer);
    timer = setTimeout(() => done(true), quietMs);
  });
  // Observers don't cross shadow roots or frames, so watch each open shadow root and
  // same-origin frame document present now (web components render inside their roots).
  const watch = {childList: true, subtree: true, characterData: true};
  const roots = [document.documentElement];
  const walk = (root) => {
    for (const el of root.querySelectorAll('*')) {
      if (el.shadowRoot) { roots.push(el.shadowRoot); walk(el.shadowRoot); }
      if (el.tagName === 'IFRAME' || el.tagName === 'FRAME') {
        let d = null;
        try { d = el.contentDocument; } catch (e) { d = null; }
        if (d && d.documentElement) { roots.push(d.documentElement); walk(d); }
      }
    }
  };
  try { walk(document); } catch (e) { /* observe what was collected */ }
  for (const r of roots) obs.observe(r, watch);
  timer = setTimeout(() => done(true), quietMs);
  const cap = setTimeout(() => done(false), maxMs);
})
"""

# (opts {id, direction, amount}) -> {target, scrolled_px, at_end} | {error}.
# Scrolls the scrollable container around the ref'd element (or the element itself when it
# scrolls), else the page, by `amount` viewport-heights.
SCROLL_JS = r"""
(opts) => {
  const find = __FIND__;
  let el = opts.id ? find(opts.id) : null;
  if (opts.id && !el) return {error: 'stale_ref'};
  const scrollable = (e) => {
    const s = (e.ownerDocument.defaultView || window).getComputedStyle(e);
    return /(auto|scroll|overlay)/.test(s.overflowY) && e.scrollHeight > e.clientHeight + 1;
  };
  const scrollableAncestor = (start) => {
    for (let p = start; p && p !== p.ownerDocument.body && p !== p.ownerDocument.documentElement;
         p = p.parentElement || (p.getRootNode() && p.getRootNode().host) || null) {
      if (scrollable(p)) return p;
    }
    return null;
  };
  let box = scrollableAncestor(el);
  if (!el) {
    // App-style layouts (html/body overflow:hidden with an inner scrolling <main>): the window
    // can't scroll, so use the scroll container under the viewport centre, else the largest.
    const doc = document.scrollingElement || document.documentElement;
    if (doc.scrollHeight <= window.innerHeight + 1) {
      box = scrollableAncestor(document.elementFromPoint(innerWidth / 2, innerHeight / 2));
      if (!box) {
        let best = 0;
        for (const e of document.querySelectorAll('*')) {
          const room = e.scrollHeight - e.clientHeight;
          if (room > best && scrollable(e)) { best = room; box = e; }
        }
      }
    }
  }
  const sign = opts.direction === 'up' ? -1 : 1;
  const amount = Math.max(0.1, Math.min(opts.amount || 1, 10));
  if (box) {
    const before = box.scrollTop;
    // `instant`: with smooth scrolling (the default in headed Chrome) the position would only
    // change over the next few hundred ms, after this function has returned.
    box.scrollBy({top: sign * amount * box.clientHeight * 0.8, behavior: 'instant'});
    // The native scroll event only fires on the next rendering pass, which can come after the
    // caller has finished waiting; fire it now so lazy loaders run as part of this scroll.
    box.dispatchEvent(new Event('scroll'));
    const atEnd = sign > 0
      ? box.scrollTop + box.clientHeight >= box.scrollHeight - 2 : box.scrollTop <= 0;
    return {target: 'element', scrolled_px: Math.round(box.scrollTop - before), at_end: atEnd};
  }
  const win = el ? (el.ownerDocument.defaultView || window) : window;
  const before = win.scrollY;
  win.scrollBy({top: sign * amount * win.innerHeight * 0.8, behavior: 'instant'});
  win.dispatchEvent(new Event('scroll'));
  win.document.dispatchEvent(new Event('scroll'));
  const doc = win.document.scrollingElement || win.document.documentElement;
  const atEnd = sign > 0 ? win.scrollY + win.innerHeight >= doc.scrollHeight - 2 : win.scrollY <= 0;
  return {target: 'page', scrolled_px: Math.round(win.scrollY - before), at_end: atEnd};
}
"""

# (opts {id}) -> {x, y} in top-level viewport CSS pixels, or {error}. Scrolls the element
# into view first; adds each enclosing frame's offset so the point is valid for Input events.
POINT_JS = r"""
(opts) => {
  const el = (__FIND__)(opts.id);
  if (!el) return {error: 'stale_ref'};
  el.scrollIntoView({block: 'center', inline: 'center', behavior: 'instant'});
  const r = el.getBoundingClientRect();
  let x = r.left + r.width / 2, y = r.top + r.height / 2;
  for (let w = el.ownerDocument.defaultView; w && w.frameElement; w = w.parent) {
    const f = w.frameElement.getBoundingClientRect();
    x += f.left + w.frameElement.clientLeft;
    y += f.top + w.frameElement.clientTop;
  }
  return {x, y};
}
"""


# The ref finder is inlined (not passed as a string and eval'd) so strict-CSP pages that forbid
# eval() still work.
SCROLL_JS = SCROLL_JS.replace("__FIND__", DEEP_FIND_JS.strip())
POINT_JS = POINT_JS.replace("__FIND__", DEEP_FIND_JS.strip())


def call(fn: str, arg_js: str) -> str:
    """Expression invoking a helper with a JS-literal argument."""
    return f"({fn.strip()})({arg_js})"
