# BROWSERHITCH_BUILD.md

> Handoff spec for autonomous Claude Code execution.
> Branch-per-phase, PR-to-`main`. Pushover at each phase transition (see Phase Hooks).

---

## 0. Naming & locked decisions

The original handoff used the working name `BrowserLink`, which collides with a deprecated Microsoft
Visual Studio / ASP.NET Core feature. The project ships as **`browserhitch`**.

Decisions from Section 13, locked before Phase 0:

1. **Name** — `browserhitch`. Package, CLI (`browserhitch`), MCP server (`browserhitch-mcp`),
   config dir `~/.config/browserhitch/`, config file `browserhitch.toml`, env prefix `BROWSERHITCH_`.
2. **Language** — **Python 3.12** (spec default; the stealth backends are Python-native).
3. **Stealth scope (V1)** — build the **swappable pair** (Camoufox primary + invisible_playwright
   alternate) behind one `StealthBackend` interface from the start (the honest hedge against
   Camoufox instability).
4. **Safari** — **in scope** as the V2 stretch (Phase 5). Real-session impossibility is baked into
   `capabilities()`; it adds engine-fidelity coverage, not "act as me" magic.

---

## 1. What this is (and what it is NOT)

**browserhitch is a local-first capability bridge that connects an AI agent (your Claude Code
instance) to a browser, across multiple backends, behind one stable agent-facing interface (an MCP
server + a thin CLI for testing).**

It is **not** an agent. It contains **zero LLM calls** — the agent is the caller. This keeps it
model-agnostic, free to run, and off any metered API. (Do not add an LLM dependency anywhere in this
codebase. If a future feature seems to want one, that logic belongs in the calling agent, not here.)

### Honest prior-art context (so you don't rebuild solved problems)

- **vercel-labs/agent-browser** already does unified-backend, fresh-session automation (Chromium via
  CDP, Safari via WebDriver-for-iOS, cloud providers) with a skill-based Claude Code integration.
  Study it. Do not clone it.
- **browser-use/browser-harness** owns the "attach to my real, logged-in Chromium and act as me" path.
- **HayoDev/safari-devtools-mcp** already drives real desktop Safari for agents via safaridriver.
- **daijro/camoufox** and **feder-cr/invisible_playwright** own local stealth (C++-patched Firefox).

browserhitch's reason to exist is **the unifying identity/profile manager** (Section 4.3) — one place
that names and manages real-session Chromium profiles, fresh-session Playwright engines, and stealth
identities, with a single agent-facing contract that behaves identically across all of them. That
manager is the product. Everything else is plumbing on top of existing primitives.

---

## 2. Hard constraints (these are physics, not preferences — encode them, don't fight them)

1. **"Act as me" (real, persistent, logged-in session) generalizes only to the Chromium family.**
   Chrome / Brave / Edge / Arc expose CDP and can be attached to via `--remote-debugging-port`.
   Firefox real-session attach is possible but out of V1 scope. **Safari cannot do this**:
   safaridriver spawns an isolated automation session and will not attach to your real signed-in
   Safari, by Apple's design. Surface this to the agent as a capability flag; never pretend a Safari
   backend has the user's cookies.
2. **Safari backend limits:** macOS-only, single concurrent WebDriver session, no headless mode (a
   visible window is required), no real-profile reuse. V2 stretch only.
3. **Playwright's bundled "WebKit" is NOT Safari.** It is a patched WebKit build. Use it for cheap
   cross-engine fresh-session coverage; do not label it "Safari" anywhere user- or agent-facing.
4. **Camoufox is a moving target in 2026.** It went through a maintenance gap, current releases are
   explicitly beta, and primary development moved repos. Therefore the stealth backend MUST be
   swappable (Camoufox ⇄ invisible_playwright) behind the same interface, and MUST pin a known-good
   version. Do not hard-couple to Camoufox internals.
5. **WebDriver BiDi does not cover Safari.** Supported on Chrome + Firefox and maturing; Safari/WebKit
   is absent. Do not architect around "BiDi everywhere." BiDi is an *optional future optimization*
   for the Chromium/Firefox launch backends, not a foundation.

---

## 3. Core technical decisions

| Decision | Choice | Rationale |
|---|---|---|
| Language | **Python 3.12** | Camoufox + invisible_playwright are Python-native; Playwright-Python drives the rest; MCP Python SDK is mature. |
| Driver substrate | **Playwright (Python)** | One library drives Chromium (CDP), Firefox (Juggler), WebKit, and Camoufox (Juggler-compatible). |
| Agent interface | **MCP server over stdio** + a **thin CLI** for local testing | MCP slots into Claude Code via `claude mcp add`; CLI drives backends without the MCP layer during dev. |
| Page model | **Accessibility-tree snapshot with stable refs** (`@e1`, `@e2` …) | Deterministic targeting, token-efficient, non-vision-friendly. Screenshots are *optional*. |
| Stealth backend | **Camoufox primary, invisible_playwright alternate**, both behind one `StealthBackend`, version-pinned | Camoufox instability (Constraint #4). |
| Packaging | `uv`-managed, `pyproject.toml`, console entry points `browserhitch` (CLI) and `browserhitch-mcp` (server) | Matches tooling. |

---

## 4. Architecture

### 4.1 The Backend ABC (the spine)

Every backend implements one interface (`src/browserhitch/backends/base.py`). The agent-facing
surface never knows which backend it's talking to:

- lifecycle: `start(profile)`, `stop()`
- navigation: `goto(url)`, `back()`, `forward()`, `reload()`
- observation (the core contract): `snapshot()`, `read_text()`, `page_info()`
- interaction (ref-based, never raw CSS from the agent): `click(ref)`, `type(ref, text)`,
  `fill(ref, text)`, `press(keys)`, `select(ref, value)`
- escape hatches / optional: `eval_js(script)`, `screenshot(ref)`
- tabs: `tabs()`, `new_tab(url)`, `switch_tab(tab_id)`, `close_tab(tab_id)`
- introspection: `capabilities()`

### 4.2 Capability negotiation (so honesty is enforced, not documented)

`Capabilities` (`src/browserhitch/capabilities.py`) carries: `real_session`, `stealth`, `headless`,
`annotated_screenshots`, `js_eval`, `cross_engine`, `concurrent_sessions`.

The MCP layer reads `capabilities()` and, when the agent requests an unsupported operation, returns a
structured error like
`{"error": "unsupported_capability", "capability": "real_session", "backend": "playwright_launch", "hint": "use a chromium_attach profile for logged-in sessions"}`.
**Never silently degrade.** An agent that asks for the real session and gets a fresh one will make
bad decisions.

### 4.3 The Profile / Identity Manager (the actual product)

A profile is a named binding of `(backend type + connection params + persistence + fingerprint/identity config)`.

- `work-chrome` → ChromiumAttach, port 9222, real profile
- `personal-brave` → ChromiumAttach, port 9223, real Brave profile
- `scratch` → PlaywrightLaunch, engine=chromium, ephemeral
- `ff-test` → PlaywrightLaunch, engine=firefox, persistent dir
- `clean-7` → Stealth, engine=camoufox, fingerprint seed 7, virtual display
- `real-safari` → Safari (V2), macOS-only, fresh automation session

`browserhitch profiles list` / `browserhitch profiles show <name>` are first-class CLI commands. The
MCP server exposes a `use_profile` tool. This manager differentiates browserhitch from the field.

### 4.4 Backends to implement (in build order)

1. `PlaywrightLaunchBackend` — fresh Chromium/Firefox/WebKit (engine-selectable). **Build first.**
2. `ChromiumAttachBackend` — `connect_over_cdp(endpoint)`. **The headline "act as me" capability.**
3. `StealthBackend` — Camoufox (+ invisible_playwright alternate) via Playwright.
4. `SafariBackend` — safaridriver via Selenium. macOS-only, V2 stretch.

---

## 5. Repository layout

```
browserhitch/
├── pyproject.toml
├── README.md
├── BROWSERHITCH_BUILD.md
├── browserhitch.example.toml
├── src/browserhitch/
│   ├── __init__.py
│   ├── cli.py                    # `browserhitch` entry point
│   ├── mcp_server.py             # `browserhitch-mcp` entry point
│   ├── profiles.py
│   ├── capabilities.py
│   ├── models.py                 # PageInfo, Snapshot, TabInfo, Profile dataclasses
│   ├── preflight.py              # environment checks (Section 9)
│   ├── snapshot.py               # a11y-tree → ref-keyed snapshot normalization
│   └── backends/
│       ├── base.py
│       ├── playwright_launch.py
│       ├── chromium_attach.py
│       ├── stealth.py
│       └── safari.py             # V2
├── skills/browserhitch/SKILL.md  # Claude Code skill (Section 8)
└── tests/
    ├── conftest.py
    ├── contract/                 # THE parity suite — every backend runs it (Section 6)
    │   └── test_backend_contract.py
    ├── fixtures/app/             # local static HTML app
    ├── test_profiles.py
    ├── test_snapshot.py
    └── test_capabilities.py
```

---

## 6. The Backend Contract / Parity Test Suite (centerpiece)

`tests/contract/test_backend_contract.py` is parametrized over all available backends (skipping ones
whose preconditions aren't met). It serves a local fixture HTML app (`tests/fixtures/app/`) so tests
never depend on the live internet, and asserts:

1. `goto` reaches the fixture and `page_info().url` matches.
2. `snapshot()` returns stable refs; the *same* ref resolves to the *same* element across two
   consecutive snapshots.
3. `click(ref)` mutates page state observable in the next `snapshot()`/`read_text()`.
4. `type`/`fill` into an input is reflected in the next snapshot.
5. `read_text()` returns the fixture's known body text.
6. `tabs()`/`new_tab`/`switch_tab`/`close_tab` round-trip correctly.
7. `capabilities()` is internally consistent.
8. Unsupported ops raise the structured `unsupported_capability` error rather than degrading.

**Highest-priority tests:** #2 (ref stability) and #8 (no silent degradation).

---

## 7. Config format (`browserhitch.toml`)

See `browserhitch.example.toml`. Keys must never silently override a hard capability. If a config
sets `real_session = true` on a stealth profile, **reject at load time** with a clear error.

---

## 8. Claude Code integration

1. **MCP server:** `claude mcp add browserhitch -s user -- browserhitch-mcp`
2. **Skill** at `skills/browserhitch/SKILL.md` — teaches the workflow (resolve a profile → `snapshot`
   → act on refs → re-`snapshot`) and the capability model. Install via a discovery stub at
   `~/.claude/skills/browserhitch/SKILL.md` that points at the repo copy so it stays current.

The SKILL.md must state plainly: "If the task needs a logged-in session, use a `chromium_attach`
profile; no other backend has the user's cookies. Safari profiles are always fresh sessions."

---

## 9. Preflight checks (`preflight.py`) — fail loud, fail early

- Playwright browsers installed? If not: `playwright install chromium firefox webkit`.
- `chromium_attach`: is the CDP endpoint reachable? If not, print the profile's `launch_hint`.
- `stealth`: is Camoufox/invisible_playwright fetched and the pinned version present?
- `safari`: macOS? `Allow Remote Automation` enabled and `safaridriver` authorized once? Print exact
  enablement steps; do not auto-enable.

---

## 10. Deployment note for the target machine (Mac Mini)

This box is **monitor-less, not headless** — macOS keeps WindowServer running for the console login
session, so real (headful) Chrome and visible-window Safari render and are drivable as long as that
session is logged in.

- **`chromium_attach` and `safari` backends require a live console GUI session.** Enable
  **auto-login** so the Aqua session survives reboots and the agent can attach unattended.
- `playwright_launch` (headless) and Camoufox `headless="virtual"` do **not** need the console
  session and work over pure SSH.

---

## 11. Phased build plan

Each phase = one branch, one PR to `main`, Pushover at transition.

- **Phase 0 — Scaffold** (`phase-0-scaffold`): pyproject (uv), skeleton, entry points, CI
  (ruff+pytest), `models.py`, `capabilities.py`, `backends/base.py` (ABC only), `profiles.py` +
  example toml. Acceptance: `browserhitch profiles list` runs; `pytest` collects; `ruff` clean.
- **Phase 1 — PlaywrightLaunch + agent surface** (`phase-1-launch`): backend (chromium first),
  `snapshot.py`, core MCP tools, CLI parity, contract suite passing (esp. #2 & #8).
- **Phase 2 — ChromiumAttach / "act as me"** (`phase-2-attach`): `connect_over_cdp`,
  `real_session=True` only here, CDP preflight + `launch_hint`, multi-port profiles.
- **Phase 3 — Cross-engine fresh sessions** (`phase-3-engines`): firefox + webkit engines, snapshot
  normalization across engines, WebKit labelled WebKit.
- **Phase 4 — Stealth backend** (`phase-4-stealth`): Camoufox (version-pinned) +
  invisible_playwright alternate, fingerprint config, virtual display, honest `capabilities()`.
- **Phase 5 — Safari** (V2 stretch, `phase-5-safari`): safaridriver/Selenium, macOS-only, preflight
  enablement, `real_session=False` asserted.

---

## 12. Phase Hooks (Pushover)

At each phase merge to `main`:
`browserhitch: phase-<n> merged — <one-line summary>. Next: phase-<n+1>.`
On a contract suite going red mid-work:
`browserhitch: phase-<n> contract suite RED — <failing test>.`
(Read the Pushover token from env; do not embed secrets in the repo.)

---

## 13. Definition of done (V1 = Phases 0–4)

- `chromium_attach` (act-as-me), `playwright_launch` (chromium/firefox/webkit fresh), and `stealth`
  backends all pass the identical contract suite.
- One MCP server + CLI; profile manager with the example profiles working.
- Capability negotiation enforced (no silent degradation; tests prove it).
- Claude Code skill + MCP install documented in README; macOS auto-login note included.
- Zero LLM calls in the codebase; no secrets committed; CI green.

(Phase 5 / Safari ships on top as the V2 stretch.)
