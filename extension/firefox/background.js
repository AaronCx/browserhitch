/* browserhitch bridge — background page.
 *
 * Connects OUT to browserhitch on 127.0.0.1 (WebSocket, pairing token) and runs its commands.
 * It only ever touches tabs it opened itself (plus popups those tabs open); the user's own tabs
 * are never read or driven. Page work runs as content scripts (tabs.executeScript), which page
 * CSP can't block.
 */
"use strict";

const owned = new Set();           // tab ids the agent opened (or that its tabs opened)
const navPending = new Map();      // agent tab id -> time a top-level navigation started
let ws = null;
let backoff = 1000;
let dialogShim = null;             // code installed in agent tabs at document start
let dialogPolicy = ["dismiss", null];

// --- mutual authentication -------------------------------------------------------------------
// Both sides prove they know the pairing token (HMAC over each other's random challenge); the
// token itself is never sent, and no command runs until browserhitch has proven itself, so a
// program squatting on the port can't drive this browser.
async function hmacHex(token, text) {
  const enc = new TextEncoder();
  const key = await crypto.subtle.importKey(
    "raw", enc.encode(token), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  const sig = new Uint8Array(await crypto.subtle.sign("HMAC", key, enc.encode(text)));
  return [...sig].map((b) => b.toString(16).padStart(2, "0")).join("");
}
function sameText(a, b) {
  if (typeof a !== "string" || typeof b !== "string" || a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i += 1) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return diff === 0;
}
function randomHex(bytes) {
  return [...crypto.getRandomValues(new Uint8Array(bytes))]
    .map((b) => b.toString(16).padStart(2, "0")).join("");
}

async function settings() {
  const stored = await browser.storage.local.get(["port", "token"]);
  return {
    port: stored.port || BH_CONFIG.port,
    token: stored.token || BH_CONFIG.token,
  };
}

async function connect() {
  const { port, token } = await settings();
  if (!token) {
    setBadge("off", "#777");
    setTimeout(connect, 5000);     // wait for the user to paste a token in the options
    return;
  }
  let socket;
  try {
    socket = new WebSocket(`ws://127.0.0.1:${port}/browserhitch`);
  } catch (e) {
    return retry();
  }
  ws = socket;
  let authed = false;
  let serverNonce = null;
  let myNonce = null;
  // Messages are taken in order (the handshake steps await crypto, and browserhitch sends its
  // first command right after its proof); once paired, each command runs without blocking others.
  let inbox = Promise.resolve();
  socket.onmessage = (event) => {
    inbox = inbox.then(() => receive(event.data)).catch(() => socket.close());
  };
  async function receive(data) {
    const msg = JSON.parse(data);
    if (!authed) {
      if (msg.type === "challenge" && typeof msg.nonce === "string" && !serverNonce) {
        serverNonce = msg.nonce;
        myNonce = randomHex(16);
        const mac = await hmacHex(token, `ext:${serverNonce}:${myNonce}`);
        socket.send(JSON.stringify({ type: "auth", nonce: myNonce, mac }));
      } else if (msg.type === "auth_ok" && myNonce
                 && sameText(msg.mac, await hmacHex(token, `srv:${myNonce}:${serverNonce}`))) {
        authed = true;
        backoff = 1000;
        setBadge("on", "#16a34a");
      } else {
        socket.close();          // not browserhitch (or the wrong token): run nothing
      }
      return;
    }
    runCommand(msg);             // not awaited: commands may overlap
  }
  async function runCommand(msg) {
    let reply;
    try {
      reply = { id: msg.id, ok: true, result: await handle(msg) };
    } catch (e) {
      reply = { id: msg.id, ok: false, error: String((e && e.message) || e) };
    }
    if (socket.readyState === WebSocket.OPEN) socket.send(JSON.stringify(reply));
  }
  socket.onclose = () => { if (ws === socket) ws = null; setBadge("", "#777"); retry(); };
  socket.onerror = () => {};       // onclose follows
}

function retry() {
  setTimeout(connect, backoff);
  backoff = Math.min(backoff * 2, 2000);  // localhost: retrying is cheap
}

function setBadge(text, color) {
  browser.browserAction.setBadgeText({ text });
  browser.browserAction.setBadgeBackgroundColor({ color });
}

function requireOwned(tabId) {
  if (!owned.has(tabId)) throw new Error(`tab ${tabId} is not an agent tab`);
}

function waitForLoad(tabId, timeoutMs = 20000) {
  return new Promise((resolve) => {
    const done = () => {
      browser.tabs.onUpdated.removeListener(listener);
      clearTimeout(timer);
      resolve();
    };
    const listener = (id, info) => { if (id === tabId && info.status === "complete") done(); };
    const timer = setTimeout(done, timeoutMs);
    browser.tabs.onUpdated.addListener(listener);
  });
}

async function exec(tabId, code) {
  requireOwned(tabId);
  const results = await browser.tabs.executeScript(tabId, { code, runAt: "document_idle" });
  return results && results.length ? results[0] : null;
}

async function handle(msg) {
  switch (msg.op) {
    case "hello": {
      // A new browserhitch session: forget the previous session's tabs (they stay open).
      owned.clear();
      navPending.clear();
      dialogShim = msg.dialogShim || null;
      const info = await browser.runtime.getBrowserInfo();
      return { browser: `${info.name} ${info.version}`, extension: browser.runtime.getManifest().version };
    }
    case "openTab": {
      const tab = await browser.tabs.create({ url: msg.url || "about:blank", active: msg.active !== false });
      owned.add(tab.id);
      if (msg.url && msg.url !== "about:blank") await waitForLoad(tab.id);
      return { tabId: tab.id };
    }
    case "listTabs": {
      const out = [];
      for (const id of [...owned]) {
        try {
          const t = await browser.tabs.get(id);
          out.push({ tabId: t.id, url: t.url, title: t.title, active: t.active });
        } catch (e) {
          owned.delete(id);        // closed
        }
      }
      return out;
    }
    case "activate": {
      requireOwned(msg.tabId);
      const t = await browser.tabs.update(msg.tabId, { active: true });
      await browser.windows.update(t.windowId, { focused: true });
      return true;
    }
    case "closeTab":
      requireOwned(msg.tabId);
      await browser.tabs.remove(msg.tabId);
      owned.delete(msg.tabId);
      return true;
    case "navigate": {
      requireOwned(msg.tabId);
      const loaded = waitForLoad(msg.tabId);
      await browser.tabs.update(msg.tabId, { url: msg.url });
      await loaded;
      return true;
    }
    case "history": {
      requireOwned(msg.tabId);
      const loaded = waitForLoad(msg.tabId, 8000);
      if (msg.direction === "back") await browser.tabs.goBack(msg.tabId);
      else if (msg.direction === "forward") await browser.tabs.goForward(msg.tabId);
      else await browser.tabs.reload(msg.tabId);
      await loaded;
      return true;
    }
    case "exec":
      return await exec(msg.tabId, msg.code);
    case "policy":
      dialogPolicy = msg.policy;
      return true;
    case "navState":
      requireOwned(msg.tabId);
      return navPending.has(msg.tabId);
    case "screenshot": {
      requireOwned(msg.tabId);
      const t = await browser.tabs.update(msg.tabId, { active: true });
      const url = await browser.tabs.captureVisibleTab(t.windowId, { format: "png" });
      return url.slice(url.indexOf(",") + 1);  // base64
    }
    default:
      throw new Error(`unknown op ${msg.op}`);
  }
}

// Popups opened by an agent tab (window.open, target=_blank) belong to the agent too.
browser.tabs.onCreated.addListener((tab) => {
  if (tab.openerTabId !== undefined && owned.has(tab.openerTabId)) owned.add(tab.id);
});
browser.tabs.onRemoved.addListener((tabId) => { owned.delete(tabId); navPending.delete(tabId); });

// Track in-flight top-level navigations of agent tabs (a click on a link starts one a moment
// later), so browserhitch can wait for the new page instead of reading the old one.
browser.webNavigation.onBeforeNavigate.addListener((d) => {
  if (d.frameId === 0 && owned.has(d.tabId)) navPending.set(d.tabId, Date.now());
});
for (const ev of [browser.webNavigation.onCompleted, browser.webNavigation.onErrorOccurred]) {
  ev.addListener((d) => { if (d.frameId === 0) navPending.delete(d.tabId); });
}

// Install the non-blocking dialog shim in agent tabs before page scripts run.
browser.webNavigation.onCommitted.addListener((details) => {
  if (details.frameId !== 0 || !owned.has(details.tabId) || !dialogShim) return;
  const code = `${dialogShim}; window.__bhPolicy = ${JSON.stringify(dialogPolicy)}; true`;
  browser.tabs.executeScript(details.tabId, { code, runAt: "document_start" }).catch(() => {});
});

browser.storage.onChanged.addListener(() => { if (ws) ws.close(); });
connect();
