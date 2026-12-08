/* Knowledge-work vs SWE layout toggle.
   window.SubwayWorkMode: get() / set(mode) / toggle() / mountToggle(container).
   Mode "swe" (default) or "knowledge"; persisted in localStorage "subway-workmode";
   applied as document.documentElement.dataset.workmode; synced across same-origin iframes. */
(function () {
  "use strict";

  var STORAGE_KEY = "subway-workmode";
  var EVENT_NAME = "subway-workmode-change";
  var MODES = { swe: true, knowledge: true };
  var DEFAULT_MODE = "swe";
  var root = typeof document !== "undefined" ? document.documentElement : null;

  function normalize(mode) {
    mode = String(mode == null ? "" : mode).toLowerCase();
    return MODES[mode] ? mode : DEFAULT_MODE;
  }

  function readStored() {
    try {
      return normalize(window.localStorage.getItem(STORAGE_KEY));
    } catch (_) {
      return DEFAULT_MODE;
    }
  }

  function get() {
    if (root && root.dataset && root.dataset.workmode && MODES[normalize(root.dataset.workmode)]) {
      return normalize(root.dataset.workmode);
    }
    return readStored();
  }

  function applyTo(doc, mode) {
    try {
      var el = (doc && doc.documentElement) ? doc.documentElement : doc;
      if (el && el.dataset) el.dataset.workmode = mode;
    } catch (_) { /* cross-origin or detached */ }
  }

  /* Push the mode into every same-origin iframe inside this document. */
  function syncIframes(mode, doc) {
    doc = doc || (typeof document !== "undefined" ? document : null);
    if (!doc) return;
    var frames;
    try {
      frames = doc.querySelectorAll("iframe");
    } catch (_) {
      return;
    }
    for (var i = 0; i < frames.length; i++) {
      var frame = frames[i];
      try {
        var inner = frame.contentDocument;
        if (!inner) continue; // cross-origin: cannot touch it
        applyTo(inner, mode);
        syncIframes(mode, inner); // nested same-origin iframes
      } catch (_) { /* cross-origin */ }
    }
  }

  /* Bubble up to a same-origin parent and re-sync its other iframes. */
  function syncParent(mode) {
    try {
      if (window.parent && window.parent !== window) {
        var pdoc = window.parent.document; // throws if cross-origin
        applyTo(pdoc, mode);
        syncIframes(mode, pdoc);
      }
    } catch (_) { /* cross-origin parent */ }
  }

  function dispatch(mode) {
    try {
      window.dispatchEvent(new CustomEvent(EVENT_NAME, { detail: { mode: mode } }));
    } catch (_) {
      try {
        var ev = document.createEvent("CustomEvent");
        ev.initCustomEvent(EVENT_NAME, false, false, { mode: mode });
        window.dispatchEvent(ev);
      } catch (_) { /* noop */ }
    }
  }

  function set(mode) {
    mode = normalize(mode);
    try {
      window.localStorage.setItem(STORAGE_KEY, mode);
    } catch (_) { /* storage blocked */ }
    applyTo(root, mode);
    syncIframes(mode);
    syncParent(mode);
    dispatch(mode);
    return mode;
  }

  function toggle() {
    return set(get() === "knowledge" ? "swe" : "knowledge");
  }

  var PILL_CSS = [
    ".swm-pill{display:inline-flex;align-items:center;gap:2px;padding:2px;border-radius:999px;",
    "border:1px solid color-mix(in srgb,currentColor 18%,transparent);",
    "background:color-mix(in srgb,currentColor 6%,transparent);",
    "font:inherit;font-size:11px;line-height:1;white-space:nowrap;user-select:none}",
    ".swm-pill button{appearance:none;border:0;margin:0;padding:5px 11px;border-radius:999px;",
    "background:transparent;color:inherit;opacity:.62;cursor:pointer;font:inherit;font-weight:600;",
    "letter-spacing:.02em;transition:background .15s ease,opacity .15s ease,color .15s ease}",
    ".swm-pill button:hover{opacity:.9}",
    ".swm-pill button[aria-checked=\"true\"]{",
    "background:color-mix(in srgb,currentColor 14%,transparent);opacity:1}",
    ".swm-pill button:focus-visible{outline:2px solid currentColor;outline-offset:1px}"
  ].join("");

  function injectStyle(doc) {
    if (!doc || !doc.head) return;
    if (doc.getElementById("swm-pill-style")) return;
    var style = doc.createElement("style");
    style.id = "swm-pill-style";
    style.textContent = PILL_CSS;
    doc.head.appendChild(style);
  }

  /* Build a sleek segmented pill: SWE | Knowledge. container: element or selector. */
  function mountToggle(container) {
    var doc = typeof document !== "undefined" ? document : null;
    if (!doc) return function () {};
    var host = container;
    if (typeof host === "string") host = doc.querySelector(host);
    if (!host) return function () {};

    injectStyle(doc);

    var pill = doc.createElement("div");
    pill.className = "swm-pill";
    pill.setAttribute("role", "radiogroup");
    pill.setAttribute("aria-label", "Work mode");
    pill.setAttribute("data-workmode-toggle", "");

    var sweBtn = doc.createElement("button");
    sweBtn.type = "button";
    sweBtn.setAttribute("role", "radio");
    sweBtn.setAttribute("data-mode", "swe");
    sweBtn.textContent = "SWE";

    var knowledgeBtn = doc.createElement("button");
    knowledgeBtn.type = "button";
    knowledgeBtn.setAttribute("role", "radio");
    knowledgeBtn.setAttribute("data-mode", "knowledge");
    knowledgeBtn.textContent = "Knowledge";

    pill.appendChild(sweBtn);
    pill.appendChild(knowledgeBtn);

    function render(mode) {
      mode = normalize(mode);
      sweBtn.setAttribute("aria-checked", String(mode === "swe"));
      knowledgeBtn.setAttribute("aria-checked", String(mode === "knowledge"));
      sweBtn.tabIndex = mode === "swe" ? 0 : -1;
      knowledgeBtn.tabIndex = mode === "knowledge" ? 0 : -1;
      pill.setAttribute("data-mode", mode);
    }

    function onSwe() { render(set("swe")); }
    function onKnowledge() { render(set("knowledge")); }
    function onExternal(ev) {
      render((ev && ev.detail && ev.detail.mode) || get());
    }
    function onStorage(ev) {
      if (ev && ev.key === STORAGE_KEY) { render(normalize(ev.newValue)); applyTo(root, normalize(ev.newValue)); syncIframes(normalize(ev.newValue)); }
      else if (ev && ev.key === null) render(get());
    }

    sweBtn.addEventListener("click", onSwe);
    knowledgeBtn.addEventListener("click", onKnowledge);
    pill.addEventListener("keydown", function (ev) {
      if (ev.key === "ArrowLeft" || ev.key === "ArrowRight" || ev.key === " " || ev.key === "Enter") {
        ev.preventDefault();
        toggle();
      }
    });
    window.addEventListener(EVENT_NAME, onExternal);
    window.addEventListener("storage", onStorage);

    host.appendChild(pill);
    render(get());

    return function unmount() {
      sweBtn.removeEventListener("click", onSwe);
      knowledgeBtn.removeEventListener("click", onKnowledge);
      window.removeEventListener(EVENT_NAME, onExternal);
      window.removeEventListener("storage", onStorage);
      if (pill.parentNode) pill.parentNode.removeChild(pill);
    };
  }

  /* Keep listening so external changes (other tabs, parent frame) stay in sync. */
  try {
    window.addEventListener("storage", function (ev) {
      if (ev && ev.key === STORAGE_KEY) {
        var mode = normalize(ev.newValue);
        applyTo(root, mode);
        syncIframes(mode);
      }
    });
  } catch (_) { /* noop */ }

  // Apply persisted mode on load.
  applyTo(root, readStored());

  var api = { get: get, set: set, toggle: toggle, mountToggle: mountToggle };
  window.SubwayWorkMode = api;

  if (typeof module !== "undefined" && module.exports) module.exports = api; // node --check / require friendliness
})();
