/* uiConfirm: an in-page confirm. IDE webviews (VS Code, Cursor, Antigravity) block window.confirm
   and it returns false at once, so buttons that asked first (Install, Uninstall, Delete data,
   Stop worker ...) silently did nothing inside the editor. Resolves true or false.
   Styles: .hp-dlg in rail.css. */
(function () {
  const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]);
  window.uiConfirm = function uiConfirm(text, opts) {
    const o = opts || {};
    if (typeof HTMLDialogElement === "undefined") return Promise.resolve(window.confirm(String(text)));
    return new Promise((res) => {
      const d = document.createElement("dialog");
      d.className = "hp-dlg";
      d.setAttribute("aria-label", o.title || "Confirm");
      d.innerHTML = `<div class="hp-dlg-form">${o.title ? `<p class="hp-dlg-title">${esc(o.title)}</p>` : ""}`
        + `<p class="hp-dlg-text" style="white-space:pre-wrap;overflow-wrap:anywhere;color:var(--ink)">${esc(text)}</p>`
        + `<div class="hp-dlg-btns"><button type="button" class="hp-dlg-cancel">${esc(o.cancel || "Cancel")}</button>`
        + `<button type="button" class="hp-dlg-ok${o.danger ? " is-danger" : ""}">${esc(o.ok || "OK")}</button></div></div>`;
      let out = false;
      const ok = d.querySelector(".hp-dlg-ok");
      ok.addEventListener("click", () => { out = true; d.close(); });
      d.querySelector(".hp-dlg-cancel").addEventListener("click", () => d.close());
      d.addEventListener("click", (e) => { if (e.target === d) d.close(); });
      d.addEventListener("close", () => { d.remove(); res(out); });
      document.body.append(d);
      d.showModal();
      ok.focus();
    });
  };

  /* uiPrompt: in-page window.prompt (blocked in IDE webviews too). Resolves the text, or null. */
  window.uiPrompt = function uiPrompt(text, opts) {
    const o = opts || {};
    if (typeof HTMLDialogElement === "undefined") return Promise.resolve(window.prompt(String(text), o.value || ""));
    return new Promise((res) => {
      const d = document.createElement("dialog");
      d.className = "hp-dlg";
      d.setAttribute("aria-label", o.title || String(text));
      d.innerHTML = `<form class="hp-dlg-form" method="dialog">${o.title ? `<p class="hp-dlg-title">${esc(o.title)}</p>` : ""}`
        + `<label class="hp-dlg-text" style="display:block;white-space:pre-wrap;color:var(--ink)">${esc(text)}`
        + `<input class="hp-dlg-input" type="text" autocomplete="off" style="display:block;width:100%;margin-top:8px;box-sizing:border-box"></label>`
        + `<div class="hp-dlg-btns"><button type="button" class="hp-dlg-cancel">${esc(o.cancel || "Cancel")}</button>`
        + `<button type="submit" class="hp-dlg-ok">${esc(o.ok || "OK")}</button></div></form>`;
      const input = d.querySelector("input");
      input.value = o.value || "";
      let out = null;
      d.querySelector("form").addEventListener("submit", (e) => { e.preventDefault(); out = input.value; d.close(); });
      d.querySelector(".hp-dlg-cancel").addEventListener("click", () => d.close());
      d.addEventListener("click", (e) => { if (e.target === d) d.close(); });
      d.addEventListener("close", () => { d.remove(); res(out); });
      document.body.append(d);
      d.showModal();
      input.focus();
    });
  };
})();
