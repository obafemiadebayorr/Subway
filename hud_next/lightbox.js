(() => {
  "use strict";
  const STYLE_ID = "subway-lightbox-style";

  function ensureStyles() {
    if (document.getElementById(STYLE_ID)) return;
    const style = document.createElement("style");
    style.id = STYLE_ID;
    style.textContent = `
.slb-root {
  position: fixed;
  inset: 0;
  z-index: 9999;
  background: rgba(0, 0, 0, 0.78);
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 16px;
  box-sizing: border-box;
}
.slb-box {
  background: var(--ground, #16181d);
  color: var(--ink, #eef0f4);
  border-radius: 12px;
  box-shadow: 0 0 0 1px var(--hair, rgba(255, 255, 255, 0.14));
  max-width: 920px;
  width: 100%;
  max-height: 92vh;
  display: flex;
  flex-direction: column;
  overflow: hidden;
}
.slb-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 10px 14px;
  border-bottom: 1px solid var(--hair, rgba(255, 255, 255, 0.12));
}
.slb-title {
  font-size: 13px;
  font-weight: 600;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  min-width: 0;
}
.slb-body {
  flex: 1;
  min-height: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  background: #000;
  overflow: auto;
  padding: 8px;
}
.slb-img {
  max-width: 100%;
  max-height: 70vh;
  object-fit: contain;
  display: block;
}
.slb-foot {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 10px 14px;
  border-top: 1px solid var(--hair, rgba(255, 255, 255, 0.12));
}
.slb-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.slb-btn {
  height: 32px;
  border: 0;
  border-radius: 8px;
  padding: 6px 12px;
  font: inherit;
  font-size: 13px;
  font-weight: 600;
  background: var(--surface, var(--ground, #1e222a));
  box-shadow: 0 0 0 1px var(--hair, rgba(255, 255, 255, 0.16));
  color: var(--ink, #eef0f4);
  cursor: pointer;
  box-sizing: border-box;
}
.slb-btn:hover:not(:disabled),
.slb-btn:focus-visible {
  box-shadow: 0 0 0 1px var(--ink, #eef0f4);
  outline: none;
}
.slb-btn:disabled {
  opacity: 0.45;
  cursor: default;
}
@media (prefers-reduced-motion: reduce) {
  .slb-root, .slb-box, .slb-btn {
    transition: none !important;
    animation: none !important;
  }
}
@media (max-width: 640px) {
  .slb-root {
    padding: 0;
  }
  .slb-box {
    max-width: 100vw;
    max-height: 100vh;
    height: 100vh;
    border-radius: 0;
    box-shadow: none;
  }
  .slb-img {
    max-height: calc(100vh - 140px);
  }
  .slb-close,
  .slb-nav {
    min-width: 44px;
    min-height: 44px;
  }
}
`;
    document.head.appendChild(style);
  }

  function open(items, index = 0) {
    if (!Array.isArray(items) || !items.length) return;
    ensureStyles();
    let cur = Math.max(0, Math.min(index | 0, items.length - 1));
    const prevFocus = document.activeElement;

    const lb = document.createElement("div");
    lb.className = "slb-root";
    lb.setAttribute("role", "dialog");
    lb.setAttribute("aria-modal", "true");

    const box = document.createElement("div");
    box.className = "slb-box";
    const head = document.createElement("div");
    head.className = "slb-head";
    const title = document.createElement("div");
    title.className = "slb-title";
    const closeBtn = document.createElement("button");
    closeBtn.type = "button";
    closeBtn.className = "slb-btn slb-close";
    closeBtn.textContent = "Close";
    head.append(title, closeBtn);

    const body = document.createElement("div");
    body.className = "slb-body";
    const foot = document.createElement("div");
    foot.className = "slb-foot";

    const navGrp = document.createElement("div");
    navGrp.className = "slb-actions";
    const prevBtn = document.createElement("button");
    prevBtn.type = "button";
    prevBtn.className = "slb-btn slb-nav";
    prevBtn.textContent = "Prev";
    const nextBtn = document.createElement("button");
    nextBtn.type = "button";
    nextBtn.className = "slb-btn slb-nav";
    nextBtn.textContent = "Next";
    navGrp.append(prevBtn, nextBtn);

    const actGrp = document.createElement("div");
    actGrp.className = "slb-actions";
    const openThreadBtn = document.createElement("button");
    openThreadBtn.type = "button";
    openThreadBtn.className = "slb-btn";
    openThreadBtn.textContent = "Open thread";
    const copyBtn = document.createElement("button");
    copyBtn.type = "button";
    copyBtn.className = "slb-btn";
    copyBtn.textContent = "Copy path";

    foot.append(navGrp, actGrp);
    box.append(head, body, foot);
    lb.append(box);
    document.body.append(lb);

    function draw() {
      const it = items[cur];
      if (!it) return;
      title.textContent = it.name || it.path || "";
      if (it.kind === "video") {
        const v = document.createElement("video");
        v.className = "slb-img";
        v.src = it.src;
        v.controls = true;
        body.replaceChildren(v);
      } else {
        const img = document.createElement("img");
        img.className = "slb-img";
        img.src = it.src;
        img.alt = it.name || "";
        body.replaceChildren(img);
      }
      prevBtn.disabled = cur <= 0;
      nextBtn.disabled = cur >= items.length - 1;
      copyBtn.textContent = "Copy path";
      const acts = [];
      if (it.chat_id) acts.push(openThreadBtn);
      if (it.path) acts.push(copyBtn);
      actGrp.replaceChildren(...acts);
    }

    function close() {
      document.removeEventListener("keydown", onKey, true);
      lb.remove();
      if (prevFocus && typeof prevFocus.focus === "function") prevFocus.focus();
    }

    function onKey(e) {
      if (e.key === "Escape") {
        e.preventDefault();
        close();
      } else if (e.key === "ArrowLeft" && cur > 0) {
        e.preventDefault();
        cur -= 1;
        draw();
      } else if (e.key === "ArrowRight" && cur < items.length - 1) {
        e.preventDefault();
        cur += 1;
        draw();
      } else if (e.key === "Tab") {
        const focusables = Array.from(box.querySelectorAll("button:not(:disabled):not([hidden])"));
        if (!focusables.length) return;
        const first = focusables[0];
        const last = focusables[focusables.length - 1];
        if (e.shiftKey && document.activeElement === first) {
          e.preventDefault();
          last.focus();
        } else if (!e.shiftKey && document.activeElement === last) {
          e.preventDefault();
          first.focus();
        }
      }
    }

    closeBtn.addEventListener("click", close);
    lb.addEventListener("click", (e) => { if (e.target === lb) close(); });
    prevBtn.addEventListener("click", () => { if (cur > 0) { cur -= 1; draw(); } });
    nextBtn.addEventListener("click", () => { if (cur < items.length - 1) { cur += 1; draw(); } });
    openThreadBtn.addEventListener("click", () => {
      const it = items[cur];
      if (it?.chat_id) {
        close();
        location.hash = "#threads/" + encodeURIComponent(it.chat_id);
      }
    });
    copyBtn.addEventListener("click", () => {
      const it = items[cur];
      if (it?.path && navigator.clipboard?.writeText) {
        navigator.clipboard.writeText(it.path).then(() => { copyBtn.textContent = "Copied"; }).catch(() => {});
      }
    });

    document.addEventListener("keydown", onKey, true);
    draw();
    closeBtn.focus();
  }

  window.SubwayLightbox = { open };
})();
