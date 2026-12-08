(function () {
  "use strict";
  var B = window.SubwayBlocks;
  var CATS = [["all", "All"], ["decision", "Decision"], ["patch", "Patch"], ["citations", "Citations"], ["media", "Media"], ["timeline", "Timeline"], ["delegation", "Delegation"], ["unknown", "Unknown Fallback"]];
  var DIFF1 = "@@ -1,4 +1,6 @@\n const a = 1;\n-const b = 2;\n+const b = 3;\n+const c = 4;\n function f() {}\n+f();";
  var DIFF2 = "@@ -10,3 +10,3 @@\n def run():\n-    return 1\n+    return 2\n     pass";
  var DIFF3 = "@@ -1,2 +1,3 @@\n .a{color:red}\n+.b{color:blue}\n+.c{margin:0}";
  var SVG = "data:image/svg+xml;utf8," + encodeURIComponent('<svg xmlns="http://www.w3.org/2000/svg" width="640" height="360"><rect width="640" height="360" fill="#2692A6"/><rect x="24" y="24" width="592" height="40" rx="8" fill="#fff" opacity=".85"/><circle cx="320" cy="200" r="70" fill="#D4A64A"/></svg>');
  function ev(id, block) { return { id: id, seq: 1, block: block }; }
  var DEMOS = [
    ["decision", "Decision · waiting", { type: "decision", title: "Apply migration to production?", text: "The worker wants to run 0042_add_index on the live database.", options: [{ label: "Approve", value: "approve" }, { label: "Review diff", value: "review" }, { label: "Cancel", value: "cancel" }], status: "pending" }],
    ["decision", "Decision · decided", { type: "decision", title: "Merge branch?", text: "All checks passed.", options: ["Merge", "Cancel"], status: "decided", chosen: "Merge" }],
    ["patch", "Patch · 3 files, first expanded", { type: "patch", expanded: true, files: [{ path: "hud_next/app.js", added: 3, removed: 1, diff: DIFF1 }, { path: "server/run.py", added: 1, removed: 1, diff: DIFF2 }, { path: "styles/main.css", added: 2, removed: 0, diff: DIFF3 }] }],
    ["patch", "Patch · collapsed single file", { type: "patch", files: [{ path: "README.md", added: 2, removed: 0, diff: "+hello\n+world" }] }],
    ["citations", "Citations · web, file, symbol", { type: "citations", items: [{ label: "MDN: fetch", url: "https://developer.mozilla.org/en-US/docs/Web/API/fetch", snippet: "The fetch() method starts fetching a resource.", kind: "web" }, { label: "blocks.js", path: "hud_next/blocks.js", snippet: "renderBlock dispatches to registered renderers.", kind: "file" }, { label: "renderBlock", kind: "symbol", snippet: "function renderBlock(ev, opts)" }] }],
    ["media", "Media · screenshot", { type: "media_preview", media_kind: "image", url: SVG, caption: "Home page after deploy", mime: "image/svg+xml" }],
    ["media", "Media · PDF (no image)", { type: "media_preview", media_kind: "document", path: "docs/spec-v2.pdf", mime: "application/pdf", caption: "Spec v2" }],
    ["timeline", "Timeline · branch", { type: "timeline_marker", marker_kind: "branch_summary", label: "Branched from main", detail: "Forked at commit 0c8cd512 to try the semantic cards." }],
    ["timeline", "Timeline · retry", { type: "timeline_marker", marker_kind: "retry", label: "Retry 2/3", detail: "Rate limited; backing off." }],
    ["timeline", "Timeline · model switch + summary", { type: "timeline_marker", marker_kind: "model_switch", label: "sonnet → opus", detail: "Escalated for review." }],
    ["timeline", "", { type: "timeline_marker", marker_kind: "summary", label: "Summary saved", detail: "" }],
    ["delegation", "Delegation · live", { type: "delegation", target_id: "thr_8f3a21c9", role: "builder", provider: "opencode", status: "running", title: "Port the semantic cards to the mobile app" }],
    ["delegation", "Delegation · completed", { type: "delegation", target_id: "thr_11aa22bb", role: "reviewer", provider: "claude", status: "completed", title: "Audit the diff" }],
    ["unknown", "Unknown future provider widget", { type: "holo_widget_v9", title: "Future widget", message: "A block type nobody has named yet.", options: [{ label: "Accept", description: "Do it" }, { label: "Decline" }] }],
  ];
  var demos = document.getElementById("demos");
  var filters = document.getElementById("filters");
  var log = document.getElementById("log");
  var filter = "all";

  function build() {
    demos.textContent = "";
    var lastCat = "";
    DEMOS.forEach(function (d, i) {
      var sec = document.querySelector('[data-cat="' + d[0] + '"]');
      if (!sec) {
        sec = document.createElement("section");
        sec.setAttribute("data-cat", d[0]);
        var h = document.createElement("h2");
        h.textContent = (CATS.filter(function (c) { return c[0] === d[0]; })[0] || [0, d[0]])[1];
        sec.appendChild(h);
        demos.appendChild(sec);
      }
      if (d[1]) { var h3 = document.createElement("h3"); h3.textContent = d[1]; sec.appendChild(h3); }
      sec.appendChild(B.renderBlock(ev("demo-" + i, JSON.parse(JSON.stringify(d[2])))));
    });
    applyFilter();
  }
  function applyFilter() {
    Array.prototype.forEach.call(demos.children, function (s) {
      s.hidden = filter !== "all" && s.getAttribute("data-cat") !== filter;
    });
  }
  CATS.forEach(function (c) {
    var b = document.createElement("button");
    b.className = "chip"; b.type = "button"; b.textContent = c[1];
    b.setAttribute("aria-pressed", c[0] === "all" ? "true" : "false");
    b.addEventListener("click", function () {
      filter = c[0];
      Array.prototype.forEach.call(filters.children, function (x) { x.setAttribute("aria-pressed", x === b ? "true" : "false"); });
      applyFilter();
    });
    filters.appendChild(b);
  });
  function group(attr, apply) {
    Array.prototype.forEach.call(document.querySelectorAll("[" + attr + "]"), function (b) {
      b.addEventListener("click", function () {
        apply(b.getAttribute(attr));
        Array.prototype.forEach.call(document.querySelectorAll("[" + attr + "]"), function (x) { x.setAttribute("aria-pressed", x === b ? "true" : "false"); });
      });
    });
  }
  group("data-theme-set", function (v) { document.documentElement.setAttribute("data-theme", v); });
  group("data-density-set", function (v) { document.body.setAttribute("data-density", v); });

  document.addEventListener("subway:block-reply", function (e) {
    var empty = log.querySelector(".empty");
    if (empty) empty.remove();
    var line = document.createElement("div");
    var t = document.createElement("b");
    t.textContent = new Date().toLocaleTimeString() + " subway:block-reply ";
    line.appendChild(t);
    var d = e.detail || {};
    var slim = {};
    Object.keys(d).forEach(function (k) { if (["reply", "text", "message", "formatted", "formattedReply"].indexOf(k) < 0 || k === "reply") slim[k] = d[k]; });
    line.appendChild(document.createTextNode(JSON.stringify(slim)));
    log.insertBefore(line, log.firstChild);
  });
  build();
})();
