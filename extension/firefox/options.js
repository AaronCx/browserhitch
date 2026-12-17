"use strict";
const $ = (id) => document.getElementById(id);

async function load() {
  const s = await browser.storage.local.get(["port", "token"]);
  $("port").value = s.port || BH_CONFIG.port;
  $("token").value = s.token || "";
}

$("save").addEventListener("click", async () => {
  await browser.storage.local.set({
    port: Number($("port").value) || BH_CONFIG.port,
    token: $("token").value.trim(),
  });
  $("state").textContent = "Saved. The bridge reconnects automatically.";
});

load();
