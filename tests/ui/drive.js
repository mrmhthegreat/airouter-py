// Drives the real web UI in jsdom against a live airouter server and prints a JSON report.
// usage: node drive.js BASE_URL API_KEY_OR_ADMIN_TOKEN [KNOWLEDGE_QUESTION]
const { JSDOM, VirtualConsole } = require("jsdom");
const [,, BASE, token] = process.argv;
const errors = [];
const vc = new VirtualConsole();
vc.on("jsdomError", (e) => errors.push("jsdomError: " + ((e.detail && e.detail.stack) || e.message)));
vc.on("error", (...a) => errors.push("console.error: " + a.join(" ")));
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

(async () => {
  const dom = await JSDOM.fromURL(BASE, {
    runScripts: "dangerously", resources: "usable", pretendToBeVisual: true, virtualConsole: vc,
    beforeParse(w) {
      w.fetch = (u, o) => fetch(new URL(u, BASE), o);
      w.TextDecoder = TextDecoder; w.AbortController = AbortController;
      w.sessionStorage.setItem("air_key", token);
      w.matchMedia = w.matchMedia || (() => ({ matches: false, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {} }));
      w.HTMLElement.prototype.scrollIntoView = function () {};
      w.navigator.clipboard = { writeText: async () => {} };
    },
  });
  const d = dom.window.document;
  await sleep(1200);
  const text = (sel) => {
    const el = d.querySelector(sel); if (!el) return "(missing " + sel + ")";
    const c = el.cloneNode(true); c.querySelectorAll(".hidden, script, style, pre").forEach((n) => n.remove());
    return c.textContent.replace(/\s+/g, " ").trim();
  };
  const out = { tabs: {}, visibleTabs: [...d.querySelectorAll("nav [data-tab]")].filter((b) => !b.classList.contains("hidden")).map((b) => b.dataset.tab) };
  for (const t of out.visibleTabs) {
    d.querySelector(`nav [data-tab="${t}"]`).click();
    await sleep(900);
    out.tabs[t] = text("#tab-" + t);
  }
  d.querySelector('nav [data-tab="chat"]').click(); await sleep(200);
  d.getElementById("prompt").value = "Hello from the UI test";
  d.getElementById("send").click();
  await sleep(2000);
  out.chatLog = text("#log");
  out.injected = d.querySelectorAll("#log img, #log script, #log iframe, #log [onerror], #log a[href^='javascript']").length;
  out.formatted = ["strong", "li", ".codebox pre", "table td"].filter((q) => d.querySelector("#log .md " + q));
  out.chatErr = d.getElementById("chatErr").textContent;
  d.querySelector('nav [data-tab="history"]').click(); await sleep(900);
  out.historyAfterChat = text("#tab-history");
  if (process.argv[4]) { // ask a knowledge base
    d.querySelector('nav [data-tab="knowledge"]').click(); await sleep(900);
    d.getElementById("kbQ").value = process.argv[4];
    d.getElementById("kbGo").click(); await sleep(2000);
    out.knowledge = text("#tab-knowledge"); out.cites = d.querySelectorAll("#kbOut .cite").length;
  }
  out.errors = errors;
  console.log(JSON.stringify(out));
  process.exit(0);
})().catch((e) => { console.error("HARNESS FAILED", e); process.exit(1); });
