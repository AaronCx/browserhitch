---
name: browserhitch
description: Drive a browser through the browserhitch MCP server — fresh launches, your real logged-in Chrome/Edge/Brave, Safari or Firefox/Zen (act-as-me), stealth identities, or a fresh Safari — behind one ref-based snapshot contract. Use when a task needs to read or act on a web page, especially one that needs your logged-in session.
---

# browserhitch

browserhitch bridges you to a browser through one stable, ref-based contract that behaves
identically across every backend. You observe with `snapshot`, then act on the refs it returns.

## The loop

1. **`use_profile(name)`** — select and start a browser profile. The result includes its
   `capabilities`. Pass `require=["real_session"]` (etc.) to assert what you need up front.
2. **`snapshot()`** — get an accessibility tree where each actionable element has a ref (`@e1`,
   `@e2` …) plus its role, name, and value. Read this, don't screenshot by default.
3. **Act on refs** — `click(ref)`, `fill(ref, text)`, `type(ref, text)`, `select(ref, value)`,
   `press(keys)`. Never pass CSS/XPath; only refs from the latest snapshot.
   Elements made clickable by script show as `clickable "..."` and loose text as `text "..."`.
   On a long page the snapshot keeps clickable and on-screen elements and ends with
   `[N more elements not shown…]`: use **`find(text)`** to get the ref of anything else.
   `find()` re-issues refs just like `snapshot()`: only use refs from the latest of the two.
   More tools: **`scroll_until(text, ref?)`** keeps scrolling a page or list until text appears
   (infinite scroll, long or virtualized lists); **`dialogs(action?)`** shows alert/confirm/prompt
   pop-ups and, with `action="accept"` *before* the step that opens one, accepts confirms
   (they are dismissed by default); **`upload(ref, paths)`** fills a file input, only from the
   configured `upload_dirs`; **`ask_human(message)`** hands a step only a person should do
   (login, 2FA, captcha, payment) to the person at the visible browser and waits for Done.
   Action results include `dialogs` when one appeared.
   Dynamic pages: content that loads late → **`wait_for(text)`**, or **`wait_for()`** with no
   text to get whatever appears next when you don't know its wording (it re-snapshots, so use its
   refs); lazy or infinite lists → **`scroll(ref?, "down")`** then snapshot; hover-only menus or
   captions → **`hover(ref)`** then snapshot. Content in open shadow roots and same-origin frames
   is in the snapshot like any other element.
4. **`snapshot()` again** to observe the result. Refs are re-issued each snapshot and **go stale
   after a navigation** — always re-snapshot after `goto`/`click`-that-navigates/`back`.

Other tools: `goto`, `back`, `forward`, `reload`, `read_text`, `page_info`, `tabs`, `new_tab`,
`switch_tab`, `close_tab`, `capabilities`, `list_profiles`.

## Capability rules (read these — they prevent bad decisions)

- **If the task needs a logged-in session, use an attach profile: `chromium_attach`
  (Chrome/Edge/Brave), `safari_attach` (Safari), or `extension_attach` (Firefox/Zen). No other
  backend has the user's cookies.** `playwright_launch`, `stealth`, and `safari` are always
  *fresh* sessions.
- **`safari` profiles are always fresh sessions** (safaridriver can't attach to the user's real
  Safari). For the real one use a `safari_attach` profile. The attach profiles
  (`chromium_attach`, `safari_attach`, `extension_attach`) work only in tabs they open, plus
  popups those open; they never read or drive the user's own tabs.
- The bridge **never silently degrades**. If you request something a backend can't truthfully do,
  you get `{"error": "unsupported_capability", "capability": ..., "hint": ...}`. Read the hint and
  switch profiles rather than working around it.
- A few capabilities to expect in `capabilities()`: `real_session` (true only for
  the attach backends), `stealth`, `js_eval`, `annotated_screenshots` (chromium only), and
  `history_nav` (false for the Camoufox stealth engine — use `goto` instead of `back`/`forward`).
- Stealth engines: `camoufox` / `camoucat` (patched Firefox with a generated fingerprint),
  `patchright` (Chromium with the automation leaks removed — pick it for Chromium-only sites),
  `nodriver` (real Chrome driven over raw CDP, no WebDriver/Playwright — the hardest to detect),
  `invisible_playwright` (light init-script hedge). All are fresh sessions, never the user's.

## Picking a profile

- Need the user signed in (their accounts, their cookies)? → a `chromium_attach` profile. The user
  must have launched the browser with a remote-debugging port; if `use_profile` reports the endpoint
  unreachable, tell them the `launch_hint`.
- Just need to read/act on a public page? → a `playwright_launch` profile (e.g. `scratch`).
- Need a fresh, non-attributable fingerprinted identity? → a `stealth` profile.

Run `list_profiles()` to see what's configured and each profile's capabilities.

## CLI (for local testing without MCP)

`browserhitch profiles list`, `browserhitch open --profile <p> <url>`,
`browserhitch snapshot --profile <p> <url>`, and `browserhitch run --profile <p> <script>` drive
the same operations from a shell.
