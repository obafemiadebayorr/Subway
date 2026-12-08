/* Reusable "proximity-sidebar" scroller rail.
   Exposes window.SubwayProxRail.mount(opts) -> { update(items), syncScroll(), destroy() }.
   Reuses rail.css `.prox` / `.prox-col` / `.prox-dash` / `.prox-bar` classes and the exact
   spring physics from hud_next/help.js (RADIUS=40,MAX_W=110,IDLE=80,K=320,D=34,M=0.7),
   honouring prefers-reduced-motion. Supports a custom `scrollEl` (window or an element)
   and an optional `className` so it never collides with `.hp-rail` or help.js's own `.prox`. */
(function () {
  "use strict";

  /* rail constants, as in the original */
  const RADIUS = 40, MAX_W = 110, IDLE = 80, K = 320, D = 34, M = 0.7;
  const PRESET = {
    title: { base: 40, bump: 70, cls: "strong" },
    subtitle: { base: 36, bump: 64, cls: "strong" },
    section: { base: 30, bump: 56, cls: "" },
    body: { base: 24, bump: 50, cls: "" },
  };

  function reduceMotion() {
    try { return !!(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches); }
    catch (_) { return false; }
  }

  function innerHeight() {
    try { return (window && window.innerHeight) || (globalThis && globalThis.innerHeight) || 800; }
    catch (_) { return 800; }
  }

  function mount(opts) {
    opts = opts || {};
    const doc = (typeof document !== "undefined") ? document : null;
    if (!doc || !doc.createElement) throw new Error("SubwayProxRail.mount: document unavailable");

    const scrollEl = opts.scrollEl || (typeof window !== "undefined" ? window : null);
    const scrollTarget = scrollEl || (typeof window !== "undefined" ? window : null);
    const mountEl = opts.mountEl || doc.body || doc.documentElement;
    const className = opts.className || "";
    const ariaLabel = opts.ariaLabel || "Page sections";
    const onSelect = typeof opts.onSelect === "function" ? opts.onSelect : null;

    let rail = doc.createElement("nav");
    rail.className = ("prox " + className).trim();
    rail.setAttribute("aria-label", ariaLabel);
    let col = doc.createElement("div");
    col.className = "prox-col";
    rail.appendChild(col);
    if (mountEl && mountEl.appendChild) mountEl.appendChild(rail);

    let dashes = [];
    let mouseY = Infinity, inside = false, resetT = 0, raf = 0, last = 0, activeId = null, scrollRaf = 0, destroyed = false;

    function isWindow(el) { return !el || el === (typeof window !== "undefined" ? window : null); }

    function viewport() {
      if (isWindow(scrollEl)) return { top: 0, height: innerHeight() };
      let r = null;
      try { r = scrollEl.getBoundingClientRect ? scrollEl.getBoundingClientRect() : null; } catch (_) { r = null; }
      return { top: r ? r.top : 0, height: (r && r.height) || scrollEl.clientHeight || innerHeight() };
    }

    function targetEl(d) {
      if (d.el) return d.el;
      if (d.target) return d.target;
      if (d.id && doc.getElementById) return doc.getElementById(d.id);
      return null;
    }

    /* ---- spring physics (verbatim from help.js) ---- */
    function targets() {
      for (const d of dashes) {
        const p = PRESET[d.kind] || PRESET.body;
        let dist = Infinity;
        try { const r = d.b.getBoundingClientRect(); dist = Math.abs(mouseY - (r.top + r.height / 2)); } catch (_) {}
        const k = Math.max(0, 1 - dist / RADIUS);
        d.t = (p.base + p.bump * k) / MAX_W;
      }
    }

    function step(now) {
      const dt = Math.min(0.032, (now - (last || now)) / 1000) || 0.016;
      last = now; targets(); let moving = false;
      const reduce = reduceMotion();
      for (const d of dashes) {
        if (reduce) { d.x = d.t; d.v = 0; }
        else { d.v += ((-K * (d.x - d.t) - D * d.v) / M) * dt; d.x += d.v * dt; }
        if (Math.abs(d.v) > 1e-4 || Math.abs(d.x - d.t) > 1e-4) moving = true;
        else { d.x = d.t; d.v = 0; }
        d.bar.style.transform = `scaleX(${d.x})`;
      }
      raf = moving ? requestAnimationFrame(step) : 0;
      if (!moving) last = 0;
    }

    function kick() { if (destroyed) return; if (!raf) raf = requestAnimationFrame(step); }

    function pulse(id) {
      const d = dashes.find(x => x.id === id); if (!d) return;
      try { const r = d.b.getBoundingClientRect(); mouseY = r.top + r.height / 2; } catch (_) {}
      kick(); clearTimeout(resetT);
      if (!inside) resetT = setTimeout(() => { mouseY = Infinity; kick(); }, IDLE);
    }

    function setActive(id) {
      activeId = id;
      for (const d of dashes) {
        if (d.id === id) d.b.setAttribute("aria-current", "location");
        else d.b.removeAttribute("aria-current");
      }
    }

    function select(d) {
      const el = targetEl(d); if (!el) { setActive(d.id); pulse(d.id); return; }
      const reduce = reduceMotion();
      try { el.scrollIntoView({ behavior: reduce ? "auto" : "smooth", block: "start" }); }
      catch (_) { try { el.scrollIntoView(); } catch (__) {} }
      setActive(d.id); pulse(d.id);
      if (onSelect) { try { onSelect(d); } catch (_) {} }
    }

    /* ---- active highlight while scrolling ---- */
    function syncScroll() {
      if (destroyed || scrollRaf) return;
      scrollRaf = requestAnimationFrame(() => {
        scrollRaf = 0; if (destroyed) return;
        const vp = viewport(); const y = vp.top + vp.height * 0.4; let best = null, bd = Infinity;
        for (const d of dashes) {
          const el = targetEl(d); if (!el || !el.getBoundingClientRect) continue;
          let r = null; try { r = el.getBoundingClientRect(); } catch (_) { continue; }
          if (!r) continue;
          const dist = r.top <= y && r.bottom >= y ? 0 : Math.min(Math.abs(r.top - y), Math.abs(r.bottom - y));
          if (dist < bd) { bd = dist; best = d.id; }
        }
        if (best && best !== activeId) { setActive(best); if (!inside) pulse(best); }
        kick();
      });
    }

    function onPointerMove(e) {
      clearTimeout(resetT); inside = true; mouseY = e.clientY; kick();
    }
    function onPointerLeave() { inside = false; mouseY = Infinity; kick(); }
    function onResize() { if (!destroyed) { layoutGap(); syncScroll(); kick(); } }

    function layoutGap() {
      const n = Math.max(1, dashes.length);
      const gap = Math.max(3, Math.min(8, (innerHeight() * 0.72 - n) / n));
      col.style.gap = gap + "px";
    }

    col.addEventListener("pointermove", onPointerMove);
    col.addEventListener("pointerleave", onPointerLeave);
    if (scrollTarget && scrollTarget.addEventListener) {
      scrollTarget.addEventListener("scroll", syncScroll, { passive: true });
      scrollTarget.addEventListener("resize", onResize);
    }
    if (typeof window !== "undefined" && window.addEventListener && !isWindow(scrollEl)) {
      window.addEventListener("resize", onResize);
    }

    /* ---- public API ---- */
    function update(items) {
      if (destroyed) return;
      items = Array.isArray(items) ? items : [];
      /* rebuild dashes */
      dashes = [];
      col.replaceChildren ? col.replaceChildren() : (col.textContent = "");
      const reduce = reduceMotion();
      items.forEach((s, i) => {
        const kind = (s && s.kind && PRESET[s.kind]) ? s.kind : "body";
        const id = (s && s.id != null) ? String(s.id) : ("prox-" + i);
        const label = (s && (s.label != null ? s.label : s.title != null ? s.title : "")) || "";
        const b = doc.createElement("button");
        b.type = "button"; b.className = "prox-dash"; b.title = label; b.setAttribute("aria-label", `Go to ${label}`);
        const bar = doc.createElement("span"); bar.className = "prox-bar " + (PRESET[kind].cls || ""); b.appendChild(bar); col.appendChild(b);
        const p = PRESET[kind]; const x = p.base / MAX_W;
        const d = {
          id, kind, b, bar, x, v: 0, t: x,
          el: s && s.el, target: s && s.target,
        };
        b.addEventListener("click", () => select(d));
        bar.style.transform = `scaleX(${x})`;
        dashes.push(d);
      });
      layoutGap();
      if (reduce) { /* no-op; step handles reduced motion */ }
      activeId = null; syncScroll(); kick();
    }

    function destroy() {
      if (destroyed) return; destroyed = true;
      if (raf) { try { cancelAnimationFrame(raf); } catch (_) {} raf = 0; }
      if (scrollRaf) { try { cancelAnimationFrame(scrollRaf); } catch (_) {} scrollRaf = 0; }
      clearTimeout(resetT);
      col.removeEventListener("pointermove", onPointerMove);
      col.removeEventListener("pointerleave", onPointerLeave);
      if (scrollTarget && scrollTarget.removeEventListener) {
        scrollTarget.removeEventListener("scroll", syncScroll, { passive: true });
        scrollTarget.removeEventListener("resize", onResize);
      }
      if (typeof window !== "undefined" && window.removeEventListener && !isWindow(scrollEl)) {
        window.removeEventListener("resize", onResize);
      }
      if (rail && rail.remove) rail.remove();
      else if (rail && rail.parentNode) rail.parentNode.removeChild(rail);
      dashes = []; rail = null; col = null;
    }

    if (opts.items) update(opts.items);
    return { update, syncScroll, destroy };
  }

  const api = { mount };
  if (typeof window !== "undefined") window.SubwayProxRail = api;
  if (typeof globalThis !== "undefined") globalThis.SubwayProxRail = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})();
