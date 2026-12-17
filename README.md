# browserhitch

> A local-first **capability bridge** that connects an AI agent (e.g. a Claude Code instance) to a
> browser, across multiple backends, behind one stable agent-facing interface — an **MCP server**
> plus a thin **CLI** for testing.

browserhitch is **not an agent**. It contains **zero LLM calls** — the agent is the caller. This
keeps it model-agnostic, free to run, and off any metered API.

Its reason to exist is the **unifying identity/profile manager**: one place that names and manages
your real, logged-in browsers (Chrome/Edge/Brave, Safari, Firefox/Zen), fresh-session Playwright
engines, and stealth identities, with a single agent-facing contract that behaves *identically* across all of them — enforced by a
[parity test suite](tests/contract/) every backend must pass.

## The contract

The agent reads a **token-lean accessibility snapshot** where every actionable element has a stable
ref (`@e1`, `@e2` …), then acts on those refs — never raw CSS/XPath (abridged):

```
- heading "Browserhitch Fixture App" @e1
- textbox "Your name" @e3
- checkbox "Subscribe to updates" [unchecked] @e4
- combobox "Favourite colour" value='red' @e5
- button "Add greeting" @e9
- link "Go to page two" @e11
```

The same ref resolves to the same element across consecutive snapshots of an unchanged page; refs
are re-issued on each `snapshot()` and go stale after a navigation (acting on a stale ref fails
fast with a clear message, never a silent mis-click).

The snapshot also shows what semantic tags miss: elements made clickable by script
(`cursor: pointer`, `onclick`, `tabindex`) appear as `clickable "..."`, and plain text in a
`div`/`span` appears as `text "..."`. It stays within `snapshot_max_chars` (default 8000, about
2k tokens). When a page is bigger, clickable and on-screen elements are kept first, the rest are
counted in a closing `[N more elements not shown…]` line, and `find(text)` searches the whole
page for an element by name, text or value, returning refs you can act on. Like `snapshot()`,
`find()` re-issues refs, so use only refs from the latest of the two.

Dynamic pages: after `goto` and every action, browserhitch waits (briefly, bounded) until the page
stops changing. `wait_for(text)` waits for content that arrives later, and `wait_for()` with no text
returns whatever appears next (both re-snapshot, so they re-issue refs too), `scroll(ref?, direction)` loads lazy and infinite-scroll content (the page,
or the scrolling box around `ref`), and `hover(ref)` reveals hover-only menus. The snapshot reads
open shadow roots and same-origin frames (cross-origin frames are out of reach of page script),
and it leaves out text a person can't see: zero-size or transparent text, visually hidden clips,
content parked off the page, and anything inside hidden containers. Hidden prompt-injection
text and honeypot fields use exactly those tricks. The fresh `safari` backend (safaridriver) shows
shadow/frame content but cannot act on it yet, and it does not implement `hover` or `scroll` (it
refuses them); `safari_attach` does all three.

## Backends

| Backend | "Act as me"? | Notes |
|---|---|---|
| `chromium_attach` | ✅ **your real session** | *Your* running Chrome/Edge/Brave over CDP (`browser = "chrome"`, Chrome 144+ toggle), or one started with a debugging port (`cdp_url`). |
| `safari_attach` | ✅ **your real session** | *Your* running Safari through AppleScript `do JavaScript`, on the Mac or over SSH (`ssh_host`). |
| `extension_attach` | ✅ **your real session** | *Your* running Firefox / Zen through the browserhitch bridge extension ([`extension/firefox`](extension/firefox/)). |
| `playwright_launch` | ❌ fresh | Chromium / Firefox / WebKit, engine-selectable. Headless; works over pure SSH. |
| `stealth` | ❌ fresh identity | Camoufox (primary, fingerprinted), Camoucat (Camoufox's successor), Patchright (undetected Chromium), Nodriver (real Chrome over raw CDP, no WebDriver/Playwright), or invisible_playwright (self-contained hedge). |
| `safari` | ❌ fresh | A separate, clean automation Safari via safaridriver (Apple only lets it start empty). For *your* Safari, use `safari_attach`. |

### Acting as you in your real browser

The three attach backends drive the browser you already use, with your cookies and logins, and
each works **only in tabs it opens** (plus popups those tabs open). It never reads or drives your
own tabs.

- **Chrome / Edge / Brave** (`chromium_attach`, `browser = "chrome"`): turn on remote debugging
  once at `chrome://inspect/#remote-debugging` (Chrome 144+; `edge://`, `brave://`). browserhitch
  reads the `DevToolsActivePort` file the browser writes in its profile folder and connects; the
  browser asks you to **Allow** the connection. (Since Chrome 136, `--remote-debugging-port` is
  ignored on your default profile, so that route needs a separate profile.)
- **Safari** (`safari_attach`): Safari ▸ Settings ▸ Advanced ▸ *Show features for web developers*,
  then Settings ▸ Developer ▸ *Allow JavaScript from Apple Events*. macOS asks once to let
  Terminal (or `sshd`, for `ssh_host`) control Safari. The agent works in a Safari window of its
  own, and `caffeinate` keeps the Mac awake while it does (a sleeping Mac can't be reached).
  Screenshots need Screen Recording permission for the app running browserhitch; without it,
  `screenshot` fails with an error naming the permission. Uploads aren't possible from page
  script, so `safari_attach` declares them unsupported.
- **Firefox / Zen** (`extension_attach`): install the bridge extension and paste the pairing
  token (see [`extension/firefox/README.md`](extension/firefox/README.md)).

Safari and the extension act through page script, so their input is synthetic (`isTrusted` is
false) and CSS `:hover` styles don't apply; the extension can still upload files. Both replace
`alert`/`confirm`/`prompt` in agent tabs so they can't stall a session, but a dialog a page opens
while it is still loading can beat that (in Safari it then waits for someone to answer it).

### Tools beyond the basics

- `scroll_until(text, ref?)` keeps scrolling the page, or a list box, until text appears
  (infinite scroll, long or virtualized lists).
- `dialogs(action?)` lists the `alert`/`confirm`/`prompt` dialogs that appeared, and sets how
  later ones are answered: confirms and prompts are dismissed unless you set `accept` before the
  step that opens them. Action results include `dialogs` whenever one appeared.
- `upload(ref, paths)` fills a file input, only from the configured `upload_dirs`.
- `ask_human(message)` shows a banner in the visible browser and waits until the person clicks
  **Done**, for logins, 2FA, captchas, or payments.

### Stealth engines

All stealth engines are **fresh sessions** (`real_session=false`), never your logged-in browser.
Stealth profiles run **headed by default**: headless is the strongest bot tell (headless
Chromium engines failed all 7 detectors in testing, and the same engines headed passed 6–7).
Set `headless = true` to opt out (needed on a machine with no display, unless a Camoufox-family
engine uses `headless = "virtual"` on Linux); preflight notes that headless is detectable. Camoucat holds up best
headless. Pick an engine per profile with `engine = "..."`:

| Engine | Browser | Approach | `history_nav` | Install |
|---|---|---|---|---|
| `nodriver` | Real Chrome | Raw CDP with no WebDriver, no Playwright and no `Runtime.enable`; trusted input events. Hardest to detect, especially headed. | ✅ | `--extra nodriver` + a local Chrome |
| `patchright` | Chromium | Patched Playwright driver with the CDP automation leaks removed. | ✅ | `--extra patchright` + `patchright install chromium` |
| `camoucat` | Patched Firefox | Generated fingerprint (Camoufox's successor). | ✅ | `--extra camoucat` + `camoucat fetch` |
| `camoufox` | Patched Firefox | Generated fingerprint. | ❌ refuses `back`/`forward` | `--extra stealth` + `camoufox fetch` |
| `invisible_playwright` | Playwright Firefox | Init script strips `navigator.webdriver`; a light, self-contained hedge. | ✅ | built in (needs Playwright firefox) |

`eval_js` always runs in the page's own JavaScript world, so page globals are visible. Camoucat
and Patchright default to an isolated world, and browserhitch opts them out; that is the
trade-off of using this escape hatch on a stealth profile.

### Capability negotiation — honesty is enforced, not documented

Every backend reports `capabilities()`. When an agent asks for something a backend can't truthfully
do, it gets a **structured refusal**, never a silent substitute:

```json
{"error": "unsupported_capability", "capability": "real_session",
 "backend": "playwright_launch", "hint": "use an attach profile for logged-in sessions: chromium_attach (Chrome/Edge/Brave), safari_attach, or extension_attach (Firefox/Zen)"}
```

This is the whole point: an agent that asks for your real session and is handed a fresh one would
make bad decisions. Examples enforced today: `real_session` (attach only), `stealth` (stealth only),
`annotated_screenshots` (chromium CDP only), and `history_nav` (Camoufox's patched Firefox can't do
back/forward, so it refuses loudly instead of silently staying put).

## Install

Requires Python 3.12 and [`uv`](https://docs.astral.sh/uv/).

```bash
uv sync                       # base install (playwright + mcp)
uv run playwright install chromium firefox webkit
```

Optional backends are extras. `uv sync` removes extras you don't name, so either list every
extra you want in one command or add `--inexact`:

```bash
uv sync --extra stealth       # Camoufox; then: uv run camoufox fetch
uv sync --extra camoucat      # Camoucat; then: uv run camoucat fetch
uv sync --extra patchright    # Patchright; then: uv run patchright install chromium
uv sync --extra nodriver      # Nodriver; needs a locally installed Chrome
uv sync --extra safari        # Selenium (the fresh `safari` backend)
```

The attach backends (`chromium_attach`, `safari_attach`, `extension_attach`) need no extras.

## Use it from Claude Code

Register the MCP server. The console script lives in the project venv (not on your global
`PATH`), and Claude Code launches the server in its own environment — so invoke it through `uv`
with an absolute project path:

```bash
claude mcp add browserhitch -s user -- \
  uv --directory /abs/path/to/browserhitch run browserhitch-mcp
```

(If you've installed browserhitch globally, e.g. `uv tool install`, the bare `browserhitch-mcp`
works too.) The MCP server reads `~/.config/browserhitch/browserhitch.toml`; copy the example
there first.

Then install the skill so the agent knows the workflow and capability model (a discovery stub that
points at this repo, so it stays current):

```bash
./scripts/install_skill.sh
```

## Use it from LM Studio (or any client that reconnects)

Some MCP clients start a stdio server for each chat turn and stop it afterwards. LM Studio does
this, so a stdio browserhitch loses its browser, and the page, between turns. Run browserhitch as
one long-lived HTTP server instead; clients can connect and disconnect while a single browser
session stays open:

```bash
browserhitch-mcp --http                 # serves http://127.0.0.1:8931/mcp (local only)
browserhitch-mcp --http --port 9000     # another port; --host to bind elsewhere
```

Then point the client at the URL. For LM Studio, in `~/.lmstudio/mcp.json`:

```json
{ "mcpServers": { "browserhitch": { "url": "http://127.0.0.1:8931/mcp" } } }
```

Start the server at login so it is always there (on Windows, a hidden launcher in the Startup
folder works). Anything that can reach the port can drive the browser, including a real,
logged-in session, so keep the default `127.0.0.1` bind and set a token:

```bash
browserhitch-mcp --http --token-file ~/.config/browserhitch/http-token   # or --token / BROWSERHITCH_TOKEN
```

Requests then need `Authorization: Bearer <token>`; in LM Studio's `mcp.json` add
`"headers": { "Authorization": "Bearer <token>" }` next to `"url"`.

## CLI (the thin tester)

```bash
browserhitch profiles list                      # the profile/identity manager
browserhitch profiles show work-chrome
browserhitch preflight                          # environment checks, fail loud & early
browserhitch open  --profile scratch https://example.com
browserhitch snapshot --profile scratch https://example.com

# Drive a sequence in one persistent session (the real parity tester):
browserhitch run --profile scratch - <<'EOF'
goto https://example.com
snapshot
fill @e3 hello
click @e9
read-text
EOF
```

## Configuration

Copy [`browserhitch.example.toml`](browserhitch.example.toml) to
`~/.config/browserhitch/browserhitch.toml`. A profile is a named binding of *(backend + connection
params + persistence + identity)*. Config keys never silently override a hard capability — e.g.
`real_session = true` is **rejected at load time** on any non-attach backend, and `persistent =
true` requires a `user_data_dir`.

Uploads are off until you list the folders the `upload` tool may take files from:
`[defaults] upload_dirs = ["~/Downloads/agent-uploads"]`. Paths are resolved (symlinks
followed) and must land inside one of them.

For stealth profiles, `fingerprint_os` maps to the engine's OS spoofing; `fingerprint_seed` is
**reserved** — the pinned Camoufox (0.4.x) exposes no deterministic-seed parameter yet, so a seed
is accepted but not yet applied to the generated fingerprint (the same holds for Camoucat).
Patchright and Nodriver do no fingerprint spoofing (they hide the automation instead), so they
ignore both keys. A Nodriver profile also accepts `browser_executable_path` to pick a specific
Chrome.

## Running on a monitor-less Mac (this project's target)

A Mac Mini is **monitor-less, not headless** — macOS keeps WindowServer running for the console
login session, so headful Chrome and visible-window Safari render and are drivable *as long as that
session is logged in*.

- **`chromium_attach`, `safari_attach` and `safari` need a live console GUI session.** Enable
  **auto-login** (System
  Settings → Users & Groups → Automatically log in as …) so the Aqua session survives reboots and
  the agent can attach unattended. Without it, a reboot drops to the login window and these backends
  break until someone logs in.
- `playwright_launch` (headless) and Camoufox `headless="virtual"` do **not** need the console
  session and work over pure SSH.

To act as you in Chrome, turn on the `chrome://inspect/#remote-debugging` toggle once and use a
profile with `browser = "chrome"` (see [Acting as you](#acting-as-you-in-your-real-browser)). To
drive a separate Chrome profile instead, start it with a debug port and attach by `cdp_url`:

```bash
open -a 'Google Chrome' --args --remote-debugging-port=9222 --user-data-dir="$HOME/chrome-agent"
browserhitch open --profile work-chrome https://news.ycombinator.com
```

For your real Safari, use `safari_attach` (setup above). For the fresh `safari` backend:
`safaridriver --enable` once (sudo), then Safari → Develop → **Allow Remote Automation**, then run
its tests with `BROWSERHITCH_TEST_SAFARI=1`.

## Running on Windows

browserhitch is tested on Windows 11 as well:

- **Your real browser (`chromium_attach`)**: use `browser = "chrome"` (or `"edge"`) and the
  `chrome://inspect/#remote-debugging` toggle. To use a separate profile instead, start Chrome
  with `--remote-debugging-port=9222 --user-data-dir="$env:LOCALAPPDATA\chrome-agent"` and set
  `cdp_url`. The `launch_hint` values in the example config are macOS commands.
- **`uv run` / `uv sync` fail with "being used by another process"** while any client (Claude
  Code, Codex, …) has the MCP server running: Windows locks `browserhitch-mcp.exe`. Close those
  clients first, or use `uv run --no-sync` for tests.
- **Install extras together** (`uv sync --extra camoucat --extra patchright --extra nodriver`) or
  add `--inexact`. A plain `uv sync --extra X` removes the extras you didn't name.
- Already handled for you: stealth engine modules are imported before the MCP stdio transport
  starts, because importing native extensions afterwards can deadlock on Windows. Nodriver also
  finds Chrome even when an MCP client's restricted environment omits `PROGRAMFILES`.

## Development

```bash
uv run ruff check . && uv run ruff format --check .
uv run pytest -q          # contract suite drives real browsers; skips backends not available here
```

The [contract/parity suite](tests/contract/) is the spine: every backend runs the identical suite
and must pass identically. Two highest-priority guarantees: **ref stability** and **no silent
degradation**.

The real-browser backends join the suite when you point it at one:

- `BROWSERHITCH_TEST_ZEN="C:\Program Files\Zen Browser\zen.exe"` (any Firefox-family
  executable) runs `extension_attach`: the browser is launched headless with the bridge
  extension as a temporary add-on via `npx web-ext`.
- `BROWSERHITCH_TEST_SAFARI_SSH=you@your-mac` runs `safari_attach` against that Mac's real
  Safari: the fixture pages are copied over and served on the Mac's own localhost, and the
  agent opens a Safari window of its own there.
- `chromium_attach` runs both ways automatically, by `cdp_url` and by `DevToolsActivePort`,
  against a test Chromium.

## License

[MIT](./LICENSE) © Aaron Character
