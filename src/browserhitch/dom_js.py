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

# (opts {id, direction, amount, sticky}) -> {target, scrolled_px, at_end} | {error}.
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
  // The box a scroll used is marked, so a follow-up scroll (`sticky`) can keep scrolling it even
  // after the element whose ref chose it was re-rendered (virtualized lists replace their rows).
  const MARK = 'data-bh-scrollbox';
  const findMarked = (root) => {
    const hit = root.querySelector('[' + MARK + ']');
    if (hit) return hit;
    for (const e of root.querySelectorAll('*')) {
      if (e.shadowRoot) { const h = findMarked(e.shadowRoot); if (h) return h; }
    }
    return null;
  };
  let box = scrollableAncestor(el);
  if (!el && opts.sticky) {
    const marked = findMarked(document);
    if (marked && marked.isConnected && scrollable(marked)) box = marked;
  }
  if (!el && !box) {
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
    const old = findMarked(document);
    if (old && old !== box) old.removeAttribute(MARK);
    box.setAttribute(MARK, '');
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
  // Scrolling the page: drop any box mark from an earlier scroll, so a later sticky scroll
  // doesn't wander off to that unrelated box.
  const stale = findMarked(document);
  if (stale) stale.removeAttribute(MARK);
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


# (key, policy) -> true. Makes alert/confirm/prompt non-blocking: each is wrapped in a Proxy
# (so Function.prototype.toString still reports native code) that logs the dialog and answers
# from the policy (["accept"|"dismiss", promptText]) instead of opening it. State lives under a
# per-session Symbol.for(key) that is not enumerable. Calling it again updates the policy.
# A real dialog would block the page (and every script call) until someone dismissed it.
DIALOG_SHIM_JS = r"""
(key, policy) => {
  const sym = Symbol.for(key);
  let state = window[sym];
  if (!state) {
    state = {log: [], policy: ['dismiss', null]};
    Object.defineProperty(window, sym, {value: state, enumerable: false});
    const wrap = (name, answer) => {
      const original = window[name];
      if (typeof original !== 'function') return;
      window[name] = new Proxy(original, {
        apply(target, thisArg, args) { return answer(args[0], args[1]); },
      });
    };
    const record = (type, message, handled) => {
      state.log.push({type, message: String(message ?? '').slice(0, 500), handled});
    };
    wrap('alert', (m) => { record('alert', m, 'accepted'); });
    wrap('confirm', (m) => {
      const ok = state.policy[0] === 'accept';
      record('confirm', m, ok ? 'accepted' : 'dismissed');
      return ok;
    });
    wrap('prompt', (m, def) => {
      const ok = state.policy[0] === 'accept';
      record('prompt', m, ok ? 'accepted' : 'dismissed');
      return ok ? (state.policy[1] ?? def ?? '') : null;
    });
  }
  if (policy) state.policy = policy;
  return true;
}
"""

# (key) -> [dialogs] logged by DIALOG_SHIM_JS since the last call.
DIALOG_DRAIN_JS = r"""
(key) => { const s = window[Symbol.for(key)]; return s ? s.log.splice(0) : []; }
"""


# --- Synthetic input, for backends that act through page script (Safari via Apple Events, the
# browser extension): no trusted events are available there, so these dispatch the event
# sequence a real interaction produces. TYPE uses execCommand('insertText'), which fires
# real-looking input events (works with React and contenteditable), with a value-setter fallback.

SYNTH_CLICK_JS = r"""
(el) => {
  el.scrollIntoView({block: 'center', inline: 'center', behavior: 'instant'});
  const r = el.getBoundingClientRect(), x = r.left + r.width / 2, y = r.top + r.height / 2;
  const opts = {bubbles: true, cancelable: true, view: window, clientX: x, clientY: y, button: 0};
  for (const t of ['pointerover', 'mouseover', 'pointerdown', 'mousedown']) {
    el.dispatchEvent(new (t.startsWith('pointer') ? PointerEvent : MouseEvent)(t, opts));
  }
  if (el.focus) el.focus();
  for (const t of ['pointerup', 'mouseup']) {
    el.dispatchEvent(new (t.startsWith('pointer') ? PointerEvent : MouseEvent)(t, opts));
  }
  el.click();
  return true;
}
"""

SYNTH_HOVER_JS = r"""
(el) => {
  el.scrollIntoView({block: 'center', behavior: 'instant'});
  const r = el.getBoundingClientRect();
  const opts = {bubbles: true, view: window,
    clientX: r.left + r.width / 2, clientY: r.top + r.height / 2};
  for (const t of ['pointerover', 'pointerenter', 'mouseover', 'mouseenter', 'mousemove']) {
    const bubbles = !t.endsWith('enter');
    const Ev = t.startsWith('pointer') ? PointerEvent : MouseEvent;
    el.dispatchEvent(new Ev(t, {...opts, bubbles}));
  }
  return true;
}
"""

SYNTH_TYPE_JS = r"""
(el, text, clear) => {
  el.scrollIntoView({block: 'center', behavior: 'instant'});
  el.focus();
  if (clear) {
    if (el.isContentEditable) { document.execCommand('selectAll'); document.execCommand('delete'); }
    else if (el.select) { el.select(); document.execCommand('delete'); }
  } else if (el.setSelectionRange && typeof el.value === 'string') {
    try { el.setSelectionRange(el.value.length, el.value.length); } catch (e) { /* email etc. */ }
  }
  const before = el.isContentEditable ? el.textContent : el.value;
  if (!document.execCommand('insertText', false, text)
      || (el.isContentEditable ? el.textContent : el.value) === before) {
    if (!el.isContentEditable) {
      const proto = Object.getPrototypeOf(el);
      const setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
      setter.call(el, (clear ? '' : el.value) + text);
    } else {
      el.textContent = (clear ? '' : el.textContent) + text;
    }
    el.dispatchEvent(new Event('input', {bubbles: true}));
  }
  el.dispatchEvent(new Event('change', {bubbles: true}));
  return true;
}
"""

SYNTH_SELECT_JS = r"""
(el, value) => {
  const opts = Array.from(el.options || []);
  const opt = opts.find((o) => o.value === value) || opts.find((o) => o.label === value);
  if (!opt) throw new Error('no option with value or label ' + JSON.stringify(value));
  el.value = opt.value;
  el.dispatchEvent(new Event('input', {bubbles: true}));
  el.dispatchEvent(new Event('change', {bubbles: true}));
  return true;
}
"""

SYNTH_KEYS = {
    "Enter": "Enter",
    "Escape": "Escape",
    "Tab": "Tab",
    "ArrowUp": "ArrowUp",
    "ArrowDown": "ArrowDown",
    "ArrowLeft": "ArrowLeft",
    "ArrowRight": "ArrowRight",
    "Backspace": "Backspace",
    "Space": " ",
}

SYNTH_PRESS_JS = r"""
(key) => {
  const el = document.activeElement || document.body;
  const opts = {key, bubbles: true, cancelable: true};
  const go = el.dispatchEvent(new KeyboardEvent('keydown', opts));
  if (go && key === 'Enter' && el.form) {
    if (el.form.requestSubmit) el.form.requestSubmit(); else el.form.submit();
  }
  el.dispatchEvent(new KeyboardEvent('keyup', opts));
  return true;
}
"""
