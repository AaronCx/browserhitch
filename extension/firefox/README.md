# browserhitch bridge (Firefox / Zen)

Lets browserhitch's `extension_attach` backend work in your **real** Firefox or Zen session: your
cookies, your logins. It only ever touches tabs it opens itself, plus tabs opened *from* those
tabs (popups, and links you open in a new tab from an agent tab). Your other tabs are never read
or driven.

## How it works

The extension connects *out* to browserhitch on `127.0.0.1` (WebSocket, default port 8932). Both
sides then prove they know the pairing token (each signs the other's random challenge; the token
itself never crosses the socket), and the extension runs nothing until browserhitch has proven
itself, so another program listening on that port can't drive your browser. Web pages can't
connect at all. browserhitch then sends commands: open a tab, navigate, run a content script
(snapshot, click, type…), take a screenshot. Content scripts can't be blocked by a page's CSP.
Dialogs in agent tabs are made non-blocking as each page starts loading; a dialog in a page's
very first script can occasionally beat that.

## Install

Firefox release builds and Zen only install **signed** extensions permanently (Zen ignores
`xpinstall.signatures.required`).

- **Try it now (until the browser restarts):** open `about:debugging#/runtime/this-firefox`,
  click *Load Temporary Add-on…* and pick this folder's `manifest.json`.
- **Keep it installed:** sign it for yourself as an *unlisted* add-on (free addons.mozilla.org
  account; it is not published):

  ```bash
  npx web-ext sign --channel=unlisted --api-key=$AMO_JWT_ISSUER --api-secret=$AMO_JWT_SECRET
  ```

  then open the resulting `.xpi` in Firefox / Zen.

## Pair

1. Use a profile with `backend = "extension_attach"` once (e.g. `use_profile("my-zen")`).
   browserhitch creates a token in `~/.config/browserhitch/extension-token` (or set `token` in
   the profile).
2. Click the extension's toolbar button, paste the token, keep port 8932 (or the profile's
   `port`), and Save. The badge shows **on** while connected.

## Limits

- Input is synthetic (`isTrusted` is false) and CSS `:hover` styles don't apply.
- `eval_js` runs in the page's own JavaScript world; on pages whose CSP forbids `eval` it falls
  back to the content-script world (DOM access, no page globals).
