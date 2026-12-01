/* Home composer panel: opening the composer on Home shows a white panel (90% wide, 80% tall) over a wallpaper.
   Top: chats from the provider picked in the panel strip (independent of the composer's provider). Body: blank for now. Bottom: provider strip, composer sits just above it.
   Collab / Terminal / Files / Approvals collapse to icons in a left rail on the wallpaper.
   Wallpaper: set --hp-wallpaper on :root to use an image. */
window.WALLPAPERS={default:"",dusk:"linear-gradient(135deg,#2b1f33,#4a2c4f 55%,#7a4a5a)",ocean:"linear-gradient(135deg,#0f2430,#1d4352 55%,#2f6a73)",forest:"linear-gradient(135deg,#17241c,#24402c 55%,#3d5a3a)",graphite:"linear-gradient(135deg,#1a1a1c,#2a2a2e 55%,#3a3a40)"};
window.applyWallpaper=v=>{const r=document.documentElement.style,W=window.WALLPAPERS;v=String(v||"default");if(v.startsWith("custom:")){r.setProperty("--hp-wallpaper",`url("${v.slice(7).replace(/["\\)]/g,"")}")`);}else if(W[v])r.setProperty("--hp-wallpaper",W[v]);else r.removeProperty("--hp-wallpaper");};
fetch("/api/settings",{cache:"no-store"}).then(r=>r.json()).then(j=>window.applyWallpaper((j.values||{}).hud_wallpaper)).catch(()=>{});
(function(){
const CSS=`
.hp{position:fixed;inset:0;z-index:45;background:var(--hp-wallpaper,linear-gradient(135deg,#1f2433 0%,#2c3446 55%,#3a3550 100%)) center/cover no-repeat,
  radial-gradient(120% 90% at 15% 10%,#E9E4FB 0,transparent 55%),radial-gradient(90% 80% at 90% 90%,#F6E7C9 0,transparent 60%),var(--hair);
  animation:hp-in 220ms cubic-bezier(.23,1,.32,1)}
.hp[hidden]{display:none}
@keyframes hp-in{from{opacity:0}to{opacity:1}}
.hp-slot{position:absolute;right:16px;top:12px;font-size:11px;letter-spacing:.04em;color:color-mix(in srgb,var(--ink) 45%,transparent);pointer-events:none}
.hp-panel{position:absolute;left:12px;right:12px;top:72px;bottom:calc(24px + var(--h) + 16px + var(--hp-ch,200px) + 12px);display:flex;flex-direction:column;
  background:var(--surface);border-radius:16px;box-shadow:0 1px 2px rgba(17,17,17,.06),0 24px 64px -24px rgba(17,17,17,.28);overflow:hidden;
  animation:hp-up 260ms cubic-bezier(.23,1,.32,1)}
@keyframes hp-up{from{transform:translateY(12px) scale(.985);opacity:0}to{transform:none;opacity:1}}
/* tab bar: browser-style tabs; the selected tab joins the white body with curved feet */
.hp-tbar{display:flex;align-items:flex-end;gap:4px;background:var(--cloud);padding:8px 6px 0;flex-shrink:0}
.hp-tabs{flex:1;min-width:0;display:flex;align-items:flex-end;padding:0 10px;overflow-x:auto;overflow-y:hidden;scrollbar-width:none}
.hp-tabs::-webkit-scrollbar{display:none}
.hp-tab{position:relative;display:flex;align-items:center;gap:8px;flex:0 0 150px;height:38px;padding:0 14px;border:0;border-radius:10px 10px 0 0;
  background:transparent;font:inherit;font-size:13px;color:var(--muted);cursor:pointer;text-align:left;transition:background 150ms,color 150ms}
.hp-tab svg{width:16px;height:16px;flex-shrink:0}
.hp-tab span{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.hp-tab:hover{color:var(--ink);background:color-mix(in srgb,var(--surface) 55%,transparent)}
.hp-tab[aria-selected="true"]{background:var(--surface);color:var(--ink);font-weight:500;z-index:1}
.hp-tab[aria-selected="true"]::before,.hp-tab[aria-selected="true"]::after{content:"";position:absolute;bottom:0;width:10px;height:10px;pointer-events:none}
.hp-tab[aria-selected="true"]::before{left:-10px;background:radial-gradient(circle at 0 0,transparent 9.5px,var(--surface) 10px)}
.hp-tab[aria-selected="true"]::after{right:-10px;background:radial-gradient(circle at 100% 0,transparent 9.5px,var(--surface) 10px)}
.hp-tab.live svg{color:var(--sky-ink)}
.hp-tab .hp-pin{font-size:11px;color:var(--sky-ink);opacity:.8}
.hp-tab .hp-badge{font-size:10px;font-weight:600;color:var(--ochre);border:1px solid var(--ochre);border-radius:6px;padding:0 4px;line-height:16px}
.hp-link{font-size:.7rem;padding:0 .35rem;border-radius:999px;border:1px solid currentColor;opacity:.75;margin-left:.25rem;cursor:pointer;white-space:nowrap}.hp-link:hover{opacity:1}
.hp-tact{display:grid;place-items:center;flex-shrink:0;width:34px;height:34px;margin-bottom:4px;border:0;border-radius:10px;background:transparent;color:var(--muted);cursor:pointer}
.hp-tact:hover{background:color-mix(in srgb,var(--surface) 70%,transparent);color:var(--ink)}
.hp-tab:focus-visible,.hp-tact:focus-visible,.hp-prov:focus-visible,.hp-ic:focus-visible,.hp-scope:focus-visible,.hp-menu button:focus-visible{outline:2px solid var(--ochre);outline-offset:-2px}
.hp-tabs-empty{font-size:13px;color:var(--muted);padding:0 6px 12px}
.hp-body{position:relative;flex:1;min-height:0}
.hp-frame{position:absolute;inset:0;width:100%;height:100%;border:0;background:var(--bg,var(--ground))}
.hp-frame[hidden]{display:none}
.hp-chat{position:absolute;inset:0;overflow-y:auto;padding:20px 16px 24px;display:flex;flex-direction:column;gap:14px}
.hp-chat[hidden]{display:none}
/* the selected chat: transit strip, an expandable sheet, then the transcript (flex column) */
.hp-thread{position:absolute;inset:0;display:flex;flex-direction:column;min-height:0}
.hp-thread[hidden]{display:none}
.hp-thread>.hp-chat{position:relative;inset:auto;flex:1;min-height:0}
.hp-transit{display:flex;align-items:center;gap:8px;flex-wrap:wrap;padding:8px 14px;background:var(--cloud);border-bottom:1px solid var(--hair);font-size:12px}
.hp-transit[hidden]{display:none}
.hp-tchip{border:1px solid var(--hair);background:var(--surface);border-radius:999px;padding:3px 10px;font:inherit;font-size:12px;color:var(--ink);cursor:pointer}
.hp-tchip:hover{background:var(--ground)}
.hp-tchip[aria-pressed="true"]{background:var(--sky-chip-hi);color:var(--sky-ink);border-color:transparent}
.hp-tchip:focus-visible{outline:2px solid var(--ochre);outline-offset:1px}
.hp-sheet{padding:12px 16px;background:var(--ground);border-bottom:1px solid var(--hair);display:flex;flex-direction:column;gap:10px;max-height:46%;overflow:auto}
.hp-sheet[hidden]{display:none}
.hp-sheet-grid{display:flex;flex-direction:column;gap:8px}
.hp-sheet-row{display:grid;grid-template-columns:120px minmax(0,1fr);gap:10px;align-items:center;font-size:12px}
.hp-task-row{display:grid;grid-template-columns:auto 1fr auto;gap:8px;align-items:center;padding:6px 0;border-bottom:1px solid var(--hair)}
.hp-task-st{font-size:11px;text-transform:uppercase;letter-spacing:.04em;font-variant-numeric:tabular-nums;color:var(--muted)}
.hp-task-st[data-st="doing"]{color:var(--ink)}
.hp-task-t{min-width:0;overflow-wrap:anywhere}
.hp-task-add{display:flex;gap:8px;margin-top:10px}
.hp-task-add input{flex:1;min-width:0;font:inherit}
.hp-sheet-k{color:var(--muted)}
.hp-sheet-v{display:flex;align-items:center;gap:8px;flex-wrap:wrap;min-width:0;overflow-wrap:anywhere}
.hp-sheet select,.hp-sheet input{font:inherit;font-size:12px;color:var(--ink);background:var(--surface);border:1px solid var(--hair);border-radius:8px;padding:4px 8px;max-width:100%}
.hp-sheet input[type="number"]{width:120px}
.hp-sheet-list{display:flex;flex-direction:column;gap:6px;width:100%}
.hp-sheet-item{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:10px;align-items:center;padding:6px 8px;border:1px solid var(--hair);border-radius:8px;background:var(--surface);min-width:0}
.hp-sheet-item b{font-weight:500}
.hp-sheet-item span{color:var(--muted);white-space:nowrap}
.hp-sheet-empty{color:var(--muted);font-size:12px}
.hp-media{display:flex;flex-wrap:wrap;gap:8px}
.hp-media img{display:block;max-width:180px;max-height:140px;border-radius:8px;border:1px solid var(--hair);object-fit:cover}
.hp-media-file{display:inline-flex;align-items:center;gap:6px;max-width:100%;padding:6px 10px;border:1px solid var(--hair);border-radius:8px;background:var(--surface);font-size:12px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
@media (max-width:639px){.hp-sheet-row{grid-template-columns:1fr}.hp-sheet{max-height:52%}}
.hp-msg.user.pending{opacity:.85}.hp-newchat{display:flex;flex-direction:column;gap:6px;align-items:center;justify-content:center;text-align:center;min-height:40%;padding:48px 16px;color:var(--muted);font-size:14px}.hp-newchat b{color:var(--ink);font-size:18px;font-weight:600}
.md p{margin:0 0 10px}.md p:last-child{margin-bottom:0}
.md .md-h{font-weight:600;margin:16px 0 6px;letter-spacing:-.01em}.md .md-h1{font-size:17px}.md .md-h2{font-size:15.5px}.md .md-h3{font-size:14px}
.md .md-h:first-child{margin-top:0}
.md ul,.md ol{margin:0 0 10px;padding-left:20px}.md li{margin:3px 0}.md li.d1{margin-left:18px}.md li.d2{margin-left:36px}.md li.d3{margin-left:54px}
.md li::marker{color:var(--muted)}
.md code{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:.88em;background:var(--cloud);border:1px solid var(--hair);border-radius:5px;padding:1px 5px}
.md pre{margin:0 0 10px;background:var(--cloud);border:1px solid var(--hair);border-radius:10px;padding:10px 12px;overflow-x:auto;white-space:pre}
.md pre code{background:none;border:0;padding:0;font-size:12.5px}
.md strong{font-weight:600}.md a{color:var(--sky-ink)}
.md blockquote{margin:0 0 10px;padding:2px 12px;border-left:3px solid var(--hair);color:var(--muted)}
.md hr{border:0;height:1px;background:var(--hair);margin:14px 0}
.md .md-tw{overflow-x:auto;margin:0 0 10px}.md table{border-collapse:collapse;font-size:13px}.md th,.md td{border-bottom:1px solid var(--hair);padding:6px 10px;text-align:left;white-space:nowrap}.md th{font-weight:600}
.hp-msg.assistant{white-space:normal}
.hp-steps{align-self:flex-start;list-style:none;margin:0;padding:10px 14px;border:1px solid var(--hair);border-radius:12px;background:var(--cloud);display:flex;flex-direction:column;gap:8px;min-width:min(320px,100%);max-width:min(560px,100%);font-size:13px}
.hp-steps li{display:grid;grid-template-columns:16px 1fr;column-gap:10px;align-items:center}
.hp-steps .hp-si{display:grid;place-items:center;width:16px;height:16px}
.hp-steps .hp-sl{color:var(--ink)}.hp-steps .st-pending .hp-sl{color:var(--muted)}.hp-steps .st-error .hp-sl{color:#B42318}
.hp-si-dot{width:var(--dot);height:var(--dot);border-radius:50%;background:var(--hair)}
.hp-si-spin{width:14px;height:14px;animation:hp-spin .8s linear infinite}.hp-si-spin circle{stroke:var(--hair)}.hp-si-spin path{stroke:var(--sky-ink)}
@keyframes hp-spin{to{transform:rotate(360deg)}}
.hp-si-ok{width:14px;height:14px;color:var(--sky-ink)}.hp-si-ok path{stroke-dasharray:16;stroke-dashoffset:16;animation:hp-draw .3s cubic-bezier(.23,1,.32,1) .05s forwards}
@keyframes hp-draw{to{stroke-dashoffset:0}}
.hp-si-err{width:14px;height:14px;color:#B42318}
.hp-slog{grid-column:2;margin-top:4px;font:12px/20px ui-monospace,SFMono-Regular,Menlo,monospace;color:var(--muted)}
.hp-slog.fade{-webkit-mask-image:linear-gradient(to bottom,rgba(0,0,0,.25),#000 70%);mask-image:linear-gradient(to bottom,rgba(0,0,0,.25),#000 70%)}
.hp-slog div{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;animation:hp-line .24s cubic-bezier(.23,1,.32,1)}
@keyframes hp-line{from{opacity:0;transform:translateY(6px)}to{opacity:1;transform:none}}
.hp-steps.folded{flex-direction:row;align-items:center;gap:8px;color:var(--muted);padding:6px 12px;min-width:0}
.hp-steps.folded svg{width:14px;height:14px;color:var(--sky-ink)}
@media (prefers-reduced-motion:reduce){.hp-si-spin,.hp-slog div{animation:none}.hp-si-ok path{animation:none;stroke-dashoffset:0}}
.cmp-pic{width:16px;height:16px;flex-shrink:0;object-fit:contain;border-radius:4px}
.cmp-apps{flex:1;min-width:0;display:flex;align-items:center;gap:10px}
.cmp-apps[hidden],.cmp-head-ic[hidden],.cmp-head-txt[hidden]{display:none}
.cmp-apps-ics{display:flex;align-items:center;gap:10px;min-width:0;overflow:hidden}
.cmp-apps-ics img{width:18px;height:18px;object-fit:contain;flex-shrink:0}
.cmp-apps-go{display:flex;align-items:center;gap:6px;flex-shrink:0;border:0;background:transparent;font:inherit;font-size:13px;color:var(--muted);cursor:pointer;padding:4px 6px;border-radius:8px}
.cmp-apps-go:hover{color:var(--ink);background:color-mix(in srgb,var(--ink) 5%,transparent)}
.cmp-apps-go .cmp-ic{display:grid}
@media (max-width:639px){.cmp-apps-go{font-size:0;gap:0}.cmp-apps-go .cmp-ic{font-size:13px}}
.cmp-chatto{display:flex;align-items:center;gap:8px;margin:0 4px 6px;padding:6px 10px;border-radius:10px;background:var(--sky-chip);color:var(--sky-ink);font-size:13px;min-width:0}
.cmp-chatto[hidden]{display:none}
.cmp-chatto b{font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;min-width:0}
.cmp-chatto-l,.cmp-chatto-src{opacity:.7;flex-shrink:0}
.cmp-chatto-x{margin-left:auto;flex-shrink:0;border:0;background:transparent;color:inherit;font:inherit;font-size:12px;text-decoration:underline;cursor:pointer;padding:2px 4px;border-radius:6px}
.cmp-chatto-x:focus-visible{outline:2px solid var(--ochre)}
.hp-msg{max-width:min(720px,88%);font-size:14px;line-height:1.55;white-space:pre-wrap;overflow-wrap:anywhere;color:var(--ink)}
.hp-msg.user{align-self:flex-end;background:var(--sky-chip);color:var(--sky-ink);padding:10px 14px;border-radius:14px 14px 4px 14px}
.hp-msg.assistant{align-self:flex-start;padding:2px 2px}
.hp-msg{content-visibility:auto;contain-intrinsic-size:auto 96px;position:relative}.hp-msg:nth-last-child(-n+10){content-visibility:visible}.hp-mmenu{position:absolute;top:4px;right:4px;opacity:0;border:0;background:transparent;color:var(--muted);cursor:pointer;border-radius:8px;padding:2px 6px;font:inherit}.hp-msg:hover .hp-mmenu,.hp-mmenu:focus-visible{opacity:1}@media (hover:none){.hp-mmenu{opacity:.6}}.hp-chat-note{margin:auto;font-size:13px;color:var(--muted);text-align:center}.hp-skel{display:flex;flex-direction:column;gap:14px}.hp-skel i{display:block;height:44px;border-radius:12px;background:color-mix(in srgb,var(--ink) 7%,transparent);animation:hp-skel 1.1s ease-in-out infinite alternate}.hp-skel i:nth-child(odd){width:60%;align-self:flex-end;height:28px}@keyframes hp-skel{to{opacity:.45}}@media (prefers-reduced-motion:reduce){.hp-skel i{animation:none}}.hp-older{align-self:center;border:1px solid var(--line,color-mix(in srgb,var(--ink) 14%,transparent));background:transparent;border-radius:999px;padding:6px 14px;font:inherit;font-size:12px;color:var(--muted);cursor:pointer}.hp-older:disabled{opacity:.6;cursor:default}.hp-empty{margin:auto;display:flex;flex-direction:column;gap:12px;width:min(360px,100%);padding:24px 16px}.hp-empty-h{font-size:13px;font-weight:600;color:var(--ink);margin:0}.hp-empty-list{display:flex;flex-direction:column;gap:2px}.hp-empty-row{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:9px 10px;border:0;border-radius:8px;background:none;text-align:left;font:inherit;font-size:13px;color:var(--ink);cursor:pointer}.hp-empty-row:hover,.hp-empty-row:focus-visible{background:var(--ground)}.hp-empty-t{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.hp-empty-m{flex-shrink:0;font-size:11px;color:var(--muted)}.hp-empty-new{align-self:flex-start;padding:8px 14px;border:0;border-radius:8px;background:var(--ink);color:#fff;font:inherit;font-size:13px;font-weight:600;cursor:pointer}
@media (min-width:768px){.hp-chat{padding:28px max(24px,calc((100% - 820px)/2)) 32px}}
.hp-tab.page{padding-right:6px}
.hp-tx,.hp-tmore{display:grid;place-items:center;margin-left:auto;width:22px;height:22px;border:0;border-radius:6px;background:transparent;color:inherit;cursor:pointer;flex-shrink:0;opacity:0}
.hp-tab:hover .hp-tx,.hp-tab:focus-within .hp-tx,.hp-tab[aria-selected="true"] .hp-tx,
.hp-tab:hover .hp-tmore,.hp-tab:focus-within .hp-tmore,.hp-tab[aria-selected="true"] .hp-tmore{opacity:1}
.hp-tx:hover,.hp-tmore:hover{background:var(--hair)}
.hp-tx svg,.hp-tmore svg{width:12px;height:12px}
.hp-strip{display:flex;align-items:center;justify-content:flex-start;gap:6px;padding:10px;overflow-x:auto;scrollbar-width:none;flex-shrink:0}
.hp-strip::-webkit-scrollbar{display:none}
.hp-scope{display:flex;align-items:center;gap:6px;flex-shrink:0;height:28px;padding:0 10px;border:1px solid var(--hair);border-radius:8px;background:var(--sky-chip);font:inherit;font-size:12px;font-weight:500;color:var(--sky-ink);cursor:pointer}
.hp-scope:hover{background:var(--sky-chip-hi)}
.hp-prov{display:flex;align-items:center;gap:6px;flex-shrink:0;height:28px;padding:0 10px;border:1px solid var(--hair);border-radius:8px;
  background:var(--surface);font:inherit;font-size:12px;font-weight:500;color:var(--ink);cursor:pointer;transition:background 150ms,border-color 150ms}
.hp-prov:hover{background:var(--cloud)}
.hp-prov em{font-style:normal;font-weight:400;color:var(--muted)}
.hp-prov[aria-pressed="true"]{background:var(--ink);border-color:var(--ink);color:var(--surface)}.hp-prov[aria-pressed="true"] *{color:inherit}
.hp-prov[aria-pressed="true"] em{color:var(--muted)}
.hp-menu,.hp-hover{position:fixed;z-index:60;background:var(--surface);border:1px solid var(--hair);border-radius:12px;box-shadow:0 12px 40px -16px rgba(17,17,17,.35);padding:6px;min-width:220px;color:var(--ink)}
.hp-menu[hidden],.hp-hover[hidden]{display:none}
.hp-menu button,.hp-menu .hp-mi{display:flex;align-items:center;gap:8px;width:100%;border:0;background:transparent;font:inherit;font-size:13px;text-align:left;padding:8px 10px;border-radius:8px;color:inherit;cursor:pointer}
.hp-menu button:hover,.hp-menu .hp-mi:hover{background:var(--sky-chip);color:var(--sky-ink)}
.hp-menu .danger{color:#B42318}.hp-menu .danger:hover{background:#FEECEC;color:#B42318}
.hp-sep{height:1px;background:var(--hair);margin:4px 2px}
.hp-hover{min-width:260px;max-width:340px;padding:10px 12px;font-size:12.5px}
.hp-hover .t{font-size:13px;font-weight:600;margin-bottom:6px;white-space:normal}
.hp-hover .r{display:flex;align-items:center;gap:8px;color:var(--muted);margin-top:4px}
.hp-hover svg{width:14px;height:14px;color:var(--sky-ink);flex-shrink:0}
/* nav mirrored on the right (tablet and up; phones keep the bottom dock) */
.hp-nav{position:absolute;display:none;gap:8px}
.hp-ic.on{background:var(--sky-ink);color:#fff}
/* section icons */
.hp-ic{position:relative;display:grid;place-items:center;width:40px;height:40px;border-radius:var(--radius);background:var(--sky-chip);color:var(--sky-ink);
  border:0;cursor:pointer;text-decoration:none;transition:transform 150ms,background 150ms,color 150ms}
.hp-ic:hover{background:var(--sky-chip-hi);transform:translateY(-1px)}
.hp-ic svg{width:18px;height:18px}
.hp-ic.needs::after{content:"";position:absolute;top:6px;right:6px;width:7px;height:7px;border-radius:50%;background:var(--ochre);box-shadow:0 0 0 2px var(--sky-chip)}
/* rail on the wallpaper (phones: a row above the panel) */
.hp-rail{position:absolute;top:16px;left:50%;transform:translateX(-50%);display:flex;gap:8px}
/* the composer moves into the panel, above the provider strip */
body.hp-on .cmp{width:calc(100vw - 24px);bottom:calc(24px + var(--h) + 16px)}
/* child threads: a paper clip on the strip opens a bottom-right tray (KokonutUI smooth-drawer, ported) */
.hp-panel{--hp-live:#3FA66B}
:root[data-theme="dark"] .hp-panel{--hp-live:#6CC48E}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]) .hp-panel{--hp-live:#6CC48E}}
.hp-clip{display:flex;align-items:center;gap:6px;flex-shrink:0;margin-left:auto;height:28px;padding:0 10px;border:1px solid var(--hair);border-radius:8px;
  background:var(--surface);font:inherit;font-size:12px;font-weight:500;color:var(--ink);cursor:pointer;transition:background 150ms,border-color 150ms}
.hp-clip:hover{background:var(--cloud)}
.hp-clip svg{width:15px;height:15px;transform:rotate(-45deg)}
.hp-clip em{font-style:normal;font-weight:400;color:var(--muted)}
.hp-clip i{width:6px;height:6px;border-radius:50%;background:var(--hp-live)}
.hp-clip[aria-expanded="true"]{background:var(--ink);border-color:var(--ink);color:var(--surface)}.hp-clip[aria-expanded="true"] em{color:inherit;opacity:.7}
.hp-tab.kid{flex-basis:140px}.hp-tab.kid>svg:first-child{color:var(--muted)}
.hp-tray{position:absolute;right:16px;bottom:0;z-index:6;width:min(420px,calc(100% - 32px));display:flex;flex-direction:column;
  max-height:calc(100% - 24px);background:var(--surface);color:var(--ink);border:1px solid var(--hair);border-bottom:0;border-radius:16px 16px 0 0;
  box-shadow:0 -12px 40px -20px rgba(17,17,17,.35);transform:translateY(0);transition:transform 320ms cubic-bezier(.32,.72,0,1)}
.hp-tray[hidden]{display:none}
.hp-tray.enter{transform:translateY(100%)}
.hp-tray.dragging{transition:none}
.hp-tray-grip{display:flex;align-items:center;justify-content:center;height:24px;flex-shrink:0;cursor:grab;touch-action:none}
.hp-tray-grip span{width:36px;height:4px;border-radius:999px;background:var(--hair)}
.hp-tray-top{flex-shrink:0;padding:4px 20px 0}
.hp-tray-head{display:flex;align-items:flex-start;justify-content:space-between;gap:16px}
.hp-tray-head h3{margin:0;font-size:15px;font-weight:600;letter-spacing:-.01em}
.hp-tray-head p{margin:2px 0 0;font-size:13px;color:var(--muted)}
.hp-tray-x{display:grid;place-items:center;width:28px;height:28px;border:0;border-radius:8px;background:transparent;color:var(--muted);cursor:pointer;flex-shrink:0}
.hp-tray-x:hover{background:var(--cloud);color:var(--ink)}
.hp-tray-x svg{width:14px;height:14px}
.hp-tray-go{display:flex;align-items:center;justify-content:center;gap:8px;width:100%;height:44px;margin-top:16px;border:0;border-radius:12px;background:var(--ink);color:var(--surface);
  font:inherit;font-size:14px;font-weight:500;cursor:pointer;transition:opacity 150ms}
.hp-tray-go:hover{opacity:.9}.hp-tray-go:active{opacity:.8}
.hp-tray-go span{overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
.hp-tray-more{display:flex;align-items:center;justify-content:center;gap:6px;width:100%;height:40px;margin-top:4px;border:0;border-radius:8px;background:transparent;
  font:inherit;font-size:13px;color:var(--muted);cursor:pointer;transition:color 150ms}
.hp-tray-more:hover{color:var(--ink)}
.hp-tray-more svg{width:14px;height:14px;transition:transform 300ms cubic-bezier(.32,.72,0,1)}
.hp-tray[data-snap="full"] .hp-tray-more svg{transform:rotate(180deg)}
.hp-tray-body{display:grid;grid-template-rows:0fr;min-height:0;transition:grid-template-rows 320ms cubic-bezier(.32,.72,0,1)}
.hp-tray[data-snap="full"] .hp-tray-body{grid-template-rows:1fr}
.hp-tray-in{min-height:0;overflow:hidden;padding:0 20px;opacity:0;translate:0 12px;transition:opacity 300ms cubic-bezier(.32,.72,0,1),translate 300ms cubic-bezier(.32,.72,0,1)}
.hp-tray[data-snap="full"] .hp-tray-in{overflow-y:auto;opacity:1;translate:0 0;padding-bottom:20px}
.hp-tray-sec{border-top:1px solid var(--hair);padding-top:16px}
.hp-tray-sec+.hp-tray-sec{margin-top:16px}
.hp-tray-cap{margin:0 0 10px;font-size:12px;color:var(--muted)}
.hp-map{display:grid;grid-template-columns:minmax(0,.9fr) 18px minmax(0,1.1fr);align-items:center}
.hp-map-kids{display:flex;flex-direction:column;gap:8px;position:relative}
.hp-map-link{align-self:stretch;position:relative}
.hp-map-link::before{content:"";position:absolute;left:0;top:50%;width:9px;border-top:1px solid var(--hair)}
.hp-map-link::after{content:"";position:absolute;left:9px;top:var(--hp-l-top,50%);bottom:var(--hp-l-bot,50%);border-left:1px solid var(--hair)}
.hp-node{display:flex;align-items:flex-start;gap:8px;min-width:0;padding:8px 10px;border:1px solid var(--hair);border-radius:10px;background:var(--surface);
  font:inherit;color:inherit;text-align:left}
.hp-map-kids .hp-node{position:relative;cursor:pointer;transition:background 150ms,border-color 150ms}
.hp-map-kids .hp-node::before{content:"";position:absolute;left:-10px;top:50%;width:9px;border-top:1px solid var(--hair)}
.hp-map-kids .hp-node:hover{background:var(--cloud)}
.hp-map-kids .hp-node:focus-visible,.hp-tray button:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.hp-node i{width:7px;height:7px;margin-top:5px;border-radius:50%;background:var(--muted);opacity:.6;flex-shrink:0}
.hp-node i.on{background:var(--hp-live);opacity:1}
.hp-node div{min-width:0}
.hp-node b{display:block;font-size:13px;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.hp-node small{display:block;margin-top:1px;font-size:12px;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.hp-bg{display:flex;flex-direction:column;gap:8px}
@media (prefers-reduced-motion:reduce){.hp-tray,.hp-tray-body,.hp-tray-in,.hp-tray-more svg{transition:none}.hp-tray-in{translate:0 0}}
@media (min-width:768px){
  .hp-panel{left:max(5vw,64px);right:max(5vw,64px);top:3vh;bottom:calc(16px + var(--hp-ch,200px) + 12px)}
  .hp-rail{top:50%;left:max(12px,calc(2.5vw - 20px));transform:translateY(-50%);flex-direction:column}
  body.hp-on .cmp{width:var(--hp-cw,min(960px,calc(90vw - 128px)));bottom:16px}
  .hp-nav{display:flex;top:50%;right:max(12px,calc(2.5vw - 20px));transform:translateY(-50%);flex-direction:column}
  body.hp-on .dock{display:none}
  .hp-tab{flex-basis:200px}.hp-strip{padding:10px 14px}}`;
document.head.append(Object.assign(document.createElement("style"),{id:"hp-css",textContent:CSS}));
if(!document.querySelector('link[data-hp-cp]')){const l=document.createElement("link");l.rel="stylesheet";l.href="checkpoint.css";l.dataset.hpCp="1";document.head.appendChild(l);}

const ICONS=[["approvals","Approvals","#workers","check"],["files","Files","#landing","git-merge"],
  ["collab","Collab","#collab/sessions","users-three"],["terminal","Terminal","#terminal","terminal-window"]];
const icons=()=>ICONS.map(([id,t,href,ic])=>`<a class="hp-ic" href="${href}" data-hp-ic="${id}" title="${t}" aria-label="${t}">${(typeof TI!=="undefined"&&TI[ic])||""}</a>`).join("");
const esc=s=>String(s).replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"})[c]);
/* In-page ask/confirm: IDE webviews (VS Code, Cursor, Antigravity preview) block window.prompt and
   window.confirm (they return null/false at once), which made Fork, Revert, Rename and Delete do nothing there. */
function hpDialog(title,{label="",value="",ok="OK",danger=false,input=true}={}){return new Promise(res=>{const d=document.createElement("dialog");d.className="hp-dlg";d.setAttribute("aria-label",title);
  d.innerHTML=`<form class="hp-dlg-form"><p class="hp-dlg-title">${esc(title)}</p>${input?`<label class="hp-dlg-label">${esc(label)}<input class="hp-dlg-input" autocomplete="off"></label>`:(label?`<p class="hp-dlg-text">${esc(label)}</p>`:"")}<div class="hp-dlg-btns"><button type="button" class="hp-dlg-cancel">Cancel</button><button type="submit" class="hp-dlg-ok${danger?" is-danger":""}">${esc(ok)}</button></div></form>`;
  let out=input?null:false;const f=d.querySelector("form"),i=d.querySelector("input");if(i)i.value=value;
  f.addEventListener("submit",e=>{e.preventDefault();out=i?i.value:true;d.close();});d.querySelector(".hp-dlg-cancel").addEventListener("click",()=>d.close());
  d.addEventListener("click",e=>{if(e.target===d)d.close();});d.addEventListener("close",()=>{d.remove();res(out);});
  document.body.append(d);d.showModal();if(i){i.focus();i.select();}else d.querySelector(".hp-dlg-ok").focus();});}
const hpAsk=(title,label,value)=>hpDialog(title,{label,value});
const hpConfirm=(title,text,ok,danger)=>hpDialog(title,{label:text,ok:ok||"OK",danger:!!danger,input:false});
/* Providers a fork can start on, from /api/fork_targets (launcher + binary present); refreshed each minute. */
let forkTargets=null,forkTargetsAt=0;
async function loadForkTargets(){if(forkTargets&&Date.now()-forkTargetsAt<60000)return forkTargets;try{const r=SC.forkTargets?await SC.forkTargets():null;if(r&&r.ok&&r.data&&r.data.targets){forkTargets=r.data.targets;forkTargetsAt=Date.now();}}catch(_){}return forkTargets;}
let forking=false;

const hp=document.createElement("div");hp.className="hp";hp.hidden=true;
hp.innerHTML=`<span class="hp-slot" aria-hidden="true"></span>
<nav class="hp-rail" aria-label="Sections">${icons()}</nav>
<nav class="hp-nav" aria-label="Pages"></nav>
<section class="hp-panel hp-keep" role="region" aria-label="Composer panel">
  <div class="hp-tbar"><div class="hp-tabs" role="tablist" aria-label="Chats"></div><button type="button" class="hp-tact" data-hp-new title="New chat" aria-label="New chat"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M12 5v14M5 12h14"/></svg></button></div>
  <div class="hp-body"></div>
  <div class="hp-strip" role="group" aria-label="Providers"></div>
  <div class="hp-tray" id="hp-tray" role="dialog" aria-label="Thread map" data-snap="peek" hidden></div>
</section>
<div class="hp-menu" id="hp-menu" hidden></div>
<div class="hp-hover" id="hp-hover" hidden></div>`;
document.body.append(hp);
const tabsEl=hp.querySelector(".hp-tabs"),stripEl=hp.querySelector(".hp-strip"),menuEl=hp.querySelector("#hp-menu"),hoverEl=hp.querySelector("#hp-hover");
hoverEl.style.pointerEvents="none";

const SRC={claude:"Claude",pi:"Pi",opencode:"OpenCode",antigravity:"Antigravity",copilot:"Copilot",cursor:"Cursor",devin:"Devin"};
const BRANCH='<svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="6" cy="5" r="2"/><circle cx="18" cy="12" r="2"/><path d="M6 7v10a2 2 0 0 0 2 2h8M6 12h10"/></svg>';
const BUBBLE='<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round" aria-hidden="true"><path d="M4 5h16v11H9l-5 4z"/></svg>';
const PIN='<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round" aria-hidden="true"><path d="M14 4l6 6-2 1-2 5 3 3-1 1-4-4-4 4-1-1 3-3-5 2-1-2 6-6z"/></svg>';
const FOLDER='<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round" aria-hidden="true"><path d="M3 7h6l2 2h10v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/><path d="M3 7V6a2 2 0 0 1 2-2h4l2 2"/></svg>';
const CLOCK='<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></svg>';
const DOTS='<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><circle cx="5" cy="12" r="1.8"/><circle cx="12" cy="12" r="1.8"/><circle cx="19" cy="12" r="1.8"/></svg>';
const kidTabs=(()=>{try{const v=JSON.parse(localStorage.getItem("hp-kids")||"{}");return v&&typeof v==="object"?v:{};}catch(_){return{};}})();
let starting={id:"",until:0,timer:0};let chats=[],chatsAt=0,picked=null,pprov=(()=>{try{return localStorage.getItem("hp-prov")||"claude";}catch(_){return"claude";}})();
let coverage={},coverageAt=0,hudProject="",hudProjectAt=0,hoverTimer=0,hoverGuard=0,showArchived=false;
const C=()=>window.SubwayComposer;

function jget(k,d){try{const v=JSON.parse(localStorage.getItem(k)||"null");return v==null?d:v;}catch(_){return d;}}
function jset(k,v){try{localStorage.setItem(k,JSON.stringify(v));}catch(_){}}
/* One HUD server serves many editor windows: ?folder= (or #folder=) pins THIS window to a project. */
function sjget(k,d){try{const v=JSON.parse(sessionStorage.getItem(k)||"null");return v==null?d:v;}catch(_){return d;}}
function sjset(k,v){try{sessionStorage.setItem(k,JSON.stringify(v));}catch(_){}}
const windowFolder=(()=>{try{const q=String(location.search||"")+String(location.hash||"");const m=q.match(/[?&#]folder=([^&#]*)/);if(!m||!m[1]){const old=sjget("hp-window-folder","");return typeof old==="string"?old:"";}let v=m[1];try{v=decodeURIComponent(v);}catch(_){}if(v)sjset("hp-window-folder",v);return v;}catch(_){return"";}})();
function closedMap(){const m=jget("hp-closed",{});return m&&typeof m==="object"?m:{};}
function closedFor(p){const a=closedMap()[p];return Array.isArray(a)?a:[];}
function setClosedFor(p,arr){const m=closedMap();m[p]=arr;jset("hp-closed",m);}
function isClosed(c){const rec=closedFor(c.source).find(x=>x&&x.id===c.id);if(!rec)return false;const up=Number(c.updated||0);if(rec.closedAt&&up>Number(rec.closedAt))return false;return true;}
async function saveHomePrefs(patch){try{await fetch("/api/home_prefs",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(patch)});}catch(_){}}
function closeTab(c){const a=closedFor(c.source).filter(x=>x.id!==c.id);a.push({id:c.id,closedAt:Date.now()/1000,title:chatTitle(c)});setClosedFor(c.source,a);saveHomePrefs({closed:closedMap()});if(picked===c.id)picked=null;renderStrip();renderTabs();showBody();}
function unclose(id,src){setClosedFor(src||pprov,closedFor(src||pprov).filter(x=>x.id!==id));saveHomePrefs({closed:closedMap()});renderStrip();renderTabs();}
function scopeMap(){const m=jget("hp-scope",{});return m&&typeof m==="object"?m:{};}
function scopeMapWin(){const m=sjget("hp-scope-win",{});return m&&typeof m==="object"?m:{};}
function getScope(p){const w=scopeMapWin()[p];if(w&&typeof w==="object")return w;if(windowFolder)return{mode:"folder",folder:windowFolder};const s=scopeMap()[p];return s&&typeof s==="object"?s:{mode:"all"};}
async function setScope(p,s){if(windowFolder){const m=scopeMapWin();m[p]=s;sjset("hp-scope-win",m);}else{const m=scopeMap();m[p]=s;jset("hp-scope",m);saveHomePrefs({scopes:m});}chatsAt=0;await loadChats(true);renderStrip();renderTabs();showBody();}
/* Titles often start with an injected relay line ("[SUBWAY: …] Branch: …", "<task-notification>…"); show the human part. */
const cleanTitle=t=>{let x=String(t||"").trim();for(let i=0;i<3;i++)x=x.replace(/^\[(?:SUBWAY|subway)[^\]]*\]\s*/,"").replace(/^<[^>]{1,40}>\s*/,"").replace(/^Branch:\s*\S+\s*/,"").trim();return x;};
function chatTitle(c){const meta=c.meta||{};const al=c.aliases&&c.aliases[0]&&"@"+String(c.aliases[0]).replace(/^@/,"");return cleanTitle(meta.title)||cleanTitle(c.title)||al||cleanTitle(c.tab_name)||"Untitled";}
function chatMeta(c){return c.meta||{};}
async function loadCoverage(){if(Date.now()-coverageAt<60000)return;coverageAt=Date.now();try{coverage=await(await fetch("/api/delivery_coverage",{cache:"no-store"})).json();}catch(_){ }}
async function loadHudProject(){if(Date.now()-hudProjectAt<30000)return;hudProjectAt=Date.now();try{const d=await(await fetch("/api/status?view=next",{cache:"no-store"})).json();hudProject=String((d.settings&&d.settings.project_dir)||(d.project_dir)||"");}catch(_){}}
async function loadChats(force=false){if(!force&&Date.now()-chatsAt<30000)return;chatsAt=Date.now();try{const d=await(await fetch("/api/chats?limit=2000",{cache:"no-store"})).json();chats=(Array.isArray(d)?d:(d.threads||d.chats||[])).filter(c=>!c.subagent&&(!c.worker||c.thread));}catch(_){chats=[];}
  for(const c of chats){const f=c.fork_of;if(!f||kidParent(c.id))continue;const src=chats.find(x=>x.id===f);registerForkKid(kidTabs,f,{id:c.id,source:c.source},src?chatTitle(src):(c.title||"Chat"));}
  saveKids();}
let links=[],linksAt=0;async function loadLinks(){if(Date.now()-linksAt<15000)return;linksAt=Date.now();try{const r=await fetch("/api/conversation/links",{cache:"no-store"});const d=await r.json();links=Array.isArray(d.links)?d.links:[];}catch(_){}}
function linkBadges(id){const out=links.filter(l=>l.from===id);if(!out.length)return"";return out.map(l=>`<span class="hp-link" data-hp-jump="${esc(l.to)}" data-hp-jprov="${esc(l.to_provider)}" title="Same conversation continues on ${esc(SRC[l.to_provider]||l.to_provider)}">↔ ${esc((SRC[l.to_provider]||l.to_provider).slice(0,10))}</span>`).join("");}
function sameProject(a,b){const x=String(a||"").replace(/[\\/]+$/,""),y=String(b||"").replace(/[\\/]+$/,"");if(!x||!y)return false;if(x===y)return true;const bare=s=>!/[\\/]/.test(s),last=s=>s.split(/[\\/]/).filter(Boolean).pop()||"";return(bare(x)&&last(y)===x)||(bare(y)&&last(x)===y);}
function chatInScope(c){const s=getScope(c.source||pprov);if(s.mode==="project"&&hudProject)return sameProject(c.project||"",hudProject);if(s.mode==="folder"&&s.folder)return sameProject(c.project||"",s.folder);if(s.mode==="open")return !!(c.open||c.live||c.is_open);return true;}
function srcOf(id){const c=chats.find(x=>x.id===id);return(c&&c.source)||pprov;}
function visibleChats(){let list=chats.filter(c=>c.source===pprov);list=list.filter(c=>!isClosed(c)&&(showArchived?!!chatMeta(c).archived:!chatMeta(c).archived));list=list.filter(chatInScope);list.sort((a,b)=>{const ap=chatMeta(a).pinned?1:0,bp=chatMeta(b).pinned?1:0;if(bp!==ap)return bp-ap;return (b.open|0)-(a.open|0)||(Number(b.updated)||0)-(Number(a.updated)||0);});return list;}
/* Provider pills stay put when a window's scope filters their chats to zero. */
const seenProv=new Set(Object.keys(SRC));
const srcs=()=>{const n={};for(const c of chats){if(c.kidstub||isClosed(c)||(!showArchived&&chatMeta(c).archived))continue;if(!chatInScope(c))continue;n[c.source]=(n[c.source]||0)+1;}for(const k of Object.keys(n))if(n[k])seenProv.add(k);if(!n[pprov])n[pprov]=0;const ids=[...new Set([...Object.keys(SRC),...seenProv,...Object.keys(n)])];return ids.map(k=>({id:k,label:SRC[k]||k[0].toUpperCase()+k.slice(1),n:n[k]||0}));};
async function postAction(id,action,value){const r=await fetch("/api/thread_action",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({id,action,value:value==null?"":value})});const d=await r.json().catch(()=>({}));if(!r.ok||d.ok===false)throw new Error(d.error||d.message||`HTTP ${r.status}`);return d;}
function hideMenu(){menuEl.hidden=true;menuEl.innerHTML="";} function hideHover(){clearTimeout(hoverTimer);clearInterval(hoverGuard);hoverTimer=0;hoverGuard=0;hoverEl.hidden=true;}
function openInNewTab(c){openPage("threads/"+encodeURIComponent(c.id));}
function showHover(ev,c){if(!menuEl.hidden)return;clearTimeout(hoverTimer);clearInterval(hoverGuard);const x=ev.clientX,y=ev.clientY;hoverTimer=setTimeout(()=>{if(!menuEl.hidden||!tabsEl.matches(":hover"))return;const el=document.elementFromPoint?.(x,y);if(el&&!tabsEl.contains(el))return;const t=chatTitle(c),proj=c.project||c.project_dir||"";const when=Number(c.updated||0);const ds=when?new Date(when*1000).toLocaleString():"Unknown";hoverEl.innerHTML=`<div class="t">${esc(t)}</div>${proj?`<div class="r">${FOLDER}<span>${esc(proj)}</span></div>`:""}<div class="r">${CLOCK}<span>Updated ${esc(ds)}</span></div>`;hoverEl.style.left=Math.min(x+12,innerWidth-360)+"px";hoverEl.style.top=Math.min(y+14,innerHeight-140)+"px";hoverEl.hidden=false;hoverGuard=setInterval(()=>{if(!tabsEl.matches(":hover")||!menuEl.hidden)hideHover();},120);},500);}

/* Working mode: links to other pages open as tabs here (an embedded copy of that page) instead of leaving Home. */
const PAGE_T={threads:"Threads",devices:"Devices",workers:"Workers",settings:"Settings",usage:"Usage",landing:"Landing",help:"Help",collab:"Collab",terminal:"Terminal"};
const WIN='<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="4" width="18" height="16" rx="2"/><path d="M3 9h18"/></svg>';
const XS='<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" aria-hidden="true"><path d="M6 6l12 12M18 6L6 18"/></svg>';
const pageLabel=r=>PAGE_T[r]||r[0].toUpperCase()+r.slice(1);
const pageIcon=r=>{const a=document.querySelector(`.mseg a[href="#${r}"] svg`);return a?a.outerHTML:WIN;};
let pages=[],sel={kind:"chat"};
const frameSrc=f=>location.pathname+"?embed=1#"+f;
function openPage(full){const r=full.split("/")[0];if(!r||r==="home"){sel={kind:"chat"};renderTabs();showBody();return;}let p=pages.find(x=>x.r===r);if(!p){p={r,full};pages.push(p);}else if(full!==p.full){p.full=full;if(p.frame)p.frame.src=frameSrc(full);}sel={kind:"page",r};renderTabs();showBody();}
function closePage(r){const i=pages.findIndex(p=>p.r===r);if(i<0)return;pages[i].frame?.remove();pages.splice(i,1);if(sel.kind==="page"&&sel.r===r){const n=pages[i]||pages[i-1];sel=n?{kind:"page",r:n.r}:{kind:"chat"};}renderTabs();showBody();}
/* The selected chat's recent turns (read from the manifest: text events), rendered as markdown. */
const SC=window.SubwayChat;let chatEl=null;const msgMemo=new Map();let winN=20;let olderLoad={inFlight:false,forId:"",hasOlder:true};let olderObs=null;
const SKEL='<div class="hp-skel" aria-busy="true" aria-label="Loading chat"><i></i><i></i><i></i><i></i></div>';
const PC_KEY="hp-chatcache";
function pcLoad(id){try{const m=JSON.parse(localStorage.getItem(PC_KEY)||"{}");return m[id]||null;}catch(_){return null;}}
function pcSave(id,d){try{const m=JSON.parse(localStorage.getItem(PC_KEY)||"{}");m[id]={d:{...d,turns:(d.turns||[]).slice(-50),live:null},at:Date.now()};const ks=Object.keys(m).sort((a,b)=>m[b].at-m[a].at);for(const k of ks.slice(8))delete m[k];const keep=ks.slice(0,8);let s=JSON.stringify(m);while(s.length>400000&&keep.length>1){delete m[keep.pop()];s=JSON.stringify(m);}localStorage.setItem(PC_KEY,s);}catch(_){}}
function lastPick(p){try{return(JSON.parse(localStorage.getItem("hp-last")||"{}")||{})[p]||null;}catch(_){return null;}}
function setLastPick(p,id){try{const m=JSON.parse(localStorage.getItem("hp-last")||"{}")||{};m[p]=id;localStorage.setItem("hp-last",JSON.stringify(m));}catch(_){}}
function msgHtml(m){const k=m.role+"\u0001"+(m.tid||"")+"\u0001"+m.text;let h=msgMemo.get(k);if(h==null){const tid=m.tid||"",menu=tid?`<button type="button" class="hp-mmenu" data-hp-mmenu="${esc(tid)}" aria-label="Message actions">⋯</button>`:"";h=m.role==="user"?`<div class="hp-msg user" data-tid="${esc(tid)}">${esc(m.text)}${menu}</div>`:`<div class="hp-msg assistant md" data-tid="${esc(tid)}">${md(m.text)}${menu}</div>`;if(msgMemo.size>600)msgMemo.clear();msgMemo.set(k,h);}return h;}
/* Context meter for the picked chat: used / compacts-at, plus Compact and Split when the provider supports it. */
const ctxNote={};
const splitState={};
function splitSheetHtml(cid){
  const st=splitState[cid];if(!st||!st.open||!st.plan)return "";
  const items=Array.isArray(st.plan.highlights)?st.plan.highlights:[];
  const hasProposed=items.some(x=>String(x.status||"proposed").toLowerCase()==="proposed");
  const rows=items.map(hl=>{
    const status=String(hl.status||"proposed").toLowerCase();
    const files=Array.isArray(hl.files)?hl.files.length:0;
    const fc=`${files} ${files===1?"file":"files"}`;
    const cb=status==="proposed"?`<input type="checkbox" class="hp-split-cb" data-hp-split-id="${esc(hl.id||"")}" checked aria-label="Select ${esc(hl.title||"topic")}">`:`<span class="hp-split-dot" aria-hidden="true"></span>`;
    const firstLine=status==="completed"?String(hl.result_summary||"").split(/\r?\n/)[0].trim():"";
    const summary=firstLine?`<div class="hp-split-summary">${esc(firstLine)}</div>`:"";
    const link=(status==="completed"||status==="continued")&&hl.target_id?`<button type="button" class="hp-split-link" data-hp-split-thread="${esc(hl.target_id)}">${status==="continued"?"Open chat":"Open thread"}</button>`:"";
    /* Suggest marks topics with open questions: they read better as a live chat than as a solo thread. */
    const needs=status==="proposed"&&hl.suggest==="continuation_chat"?`<div class="hp-split-summary">Has open questions: best continued in a chat with you.</div>`:"";
    return `<li class="hp-split-row"><label class="hp-split-main">${cb}<span class="hp-split-title">${esc(hl.title||"Untitled")}</span><span class="hp-split-files">${esc(fc)}</span><span class="hp-split-chip hp-split-chip-${esc(status)}">${esc(status)}</span></label>${summary||link||needs?`<div class="hp-split-meta">${needs}${summary}${link}</div>`:""}</li>`;
  }).join("");
  return `<div class="hp-split-sheet" role="dialog" aria-label="Split topics" tabindex="-1"><div class="hp-split-head"><span>Split topics</span><button type="button" class="hp-split-x" data-hp-split-close aria-label="Close split sheet">×</button></div><ul class="hp-split-list">${rows||'<li class="hp-split-empty">No topics found.</li>'}</ul><div class="hp-split-actions"><button type="button" class="hp-split-btn primary" data-hp-split-act="spin"${hasProposed?"":" disabled"}>Spin selected</button><button type="button" class="hp-split-btn" data-hp-split-act="continue"${hasProposed?"":" disabled"}>Continue in a chat</button><button type="button" class="hp-split-btn" data-hp-split-act="park"${hasProposed?"":" disabled"}>Park selected</button></div></div>`;
}
function splitResultText(d,action,count){
  const items=Array.isArray(d&&d.highlights)?d.highlights:[];
  const spun=items.filter(x=>x.status==="spun"||x.status==="completed").length;
  const parked=items.filter(x=>x.status==="parked").length;
  const chatsN=Array.isArray(d&&d.continued)?d.continued.length:0;
  if(chatsN>0)return `Opened ${chatsN} ${chatsN===1?"chat":"chats"}`+(parked>0?`, parked ${parked}`:"");
  if(spun>0&&parked>0)return `Spun ${spun} ${spun===1?"thread":"threads"}, parked ${parked}`;
  if(spun>0)return `Spun ${spun} ${spun===1?"thread":"threads"}`;
  if(parked>0)return `Parked ${parked} ${parked===1?"thread":"threads"}`;
  return `${action==="spin"?"Spun":action==="continue"?"Opened":"Parked"} ${count}`;
}
function ctxBarHtml(x,note){const st=`<p class="hp-ctx-status" role="status" aria-live="polite">${esc(note||"")}</p>`;if(!x)return note?st:"";
  const hasMeter=x.used!=null&&x.at>0;if(!hasMeter&&!x.can_compact)return note?st:"";const pct=Math.max(0,x.pct||0),name=SRC[x.provider]||x.provider||"This chat";
  const title=x.can_compact?`Context used · compacts at ${fmtK(x.at)}`:`${name} compacts on its own at the threshold`;
  const meter=hasMeter?`<div class="hp-ctx" title="${esc(title)}" role="meter" aria-label="Context used" aria-valuemin="0" aria-valuemax="${x.at}" aria-valuenow="${Math.min(x.used,x.at)}" aria-valuetext="${Math.round(pct)}% of compact threshold"><span class="hp-ctx-bar${pct>=100?" over":pct>=80?" warn":""}"><i style="width:${Math.min(100,pct)}%"></i></span><span class="hp-ctx-num">${fmtK(x.used)} / ${fmtK(x.at)}</span></div>`:"";
  const isOpen=Boolean(picked&&splitState[picked]&&splitState[picked].open);
  const sheet=x.can_compact&&isOpen?splitSheetHtml(picked):"";
  return `<div class="hp-ctxbar">${meter}${x.can_compact?`<button type="button" class="hp-compact" data-hp-compact>Compact</button><button type="button" class="hp-split" data-hp-split aria-expanded="${String(isOpen)}">Split</button>`:""}</div>${sheet}${st}`;}
function fmtK(n){return n>=1000?Math.round(n/1000)+"K":String(n);}
/* Transit strip + expandable thread sheet: the selected chat's route, allocation,
   workers, media and per-thread settings sit in a flex column above the transcript. */
let activeSheet="";
let peersCache=null,peersLoading=false,vmsCache=null,vmsLoading=false,sandboxMode="",sandboxLoading=false;
const threadSettingsCache=new Map(),threadSettingsLoading=new Set();
const threadTasksCache=new Map(),threadTasksLoading=new Set();
let threadEl=null,transitEl=null,sheetEl=null;

function targetMap(){try{const m=JSON.parse(localStorage.getItem("hp-target")||"{}");return m&&typeof m==="object"?m:{};}catch(_){return{};}}
function targetFor(id){return targetMap()[id||""]||"this";}
function setTargetFor(id,v){try{const m=targetMap();m[id||""]=v||"this";localStorage.setItem("hp-target",JSON.stringify(m));}catch(_){}}
function targetLabel(v){
  if(!v||v==="this")return "This station";
  if(v.indexOf("peer:")===0){const p=(peersCache||[]).find(x=>String(x.peer_id||"")===v.slice(5));return p?String(p.name||p.alias||p.device_id||"Peer station"):"Peer station";}
  if(v.indexOf("vm:")===0)return "VM "+v.slice(3).split(":").pop();
  return String(v);
}
async function loadPeers(){if(peersCache||peersLoading)return;peersLoading=true;
  try{const r=await fetch("/api/peers",{cache:"no-store"});const d=await r.json();peersCache=r.ok&&Array.isArray(d.peers)?d.peers:[];}catch(_){peersCache=[];}
  finally{peersLoading=false;}renderTransit();}
async function loadVms(){if(vmsCache||vmsLoading)return;vmsLoading=true;
  try{const r=await fetch("/api/vms",{cache:"no-store"});const d=await r.json();vmsCache=r.ok&&Array.isArray(d.vms)?d.vms:[];}catch(_){vmsCache=[];}
  finally{vmsLoading=false;}renderTransit();}
async function loadSandboxMode(){if(sandboxMode||sandboxLoading)return;sandboxLoading=true;
  try{const d=await(await fetch("/api/settings",{cache:"no-store"})).json();const v=(d.values||{})["sandbox.state_mode"];sandboxMode=v==="dry_run"?"dry_run":"live";}catch(_){sandboxMode="live";}
  finally{sandboxLoading=false;}renderTransit();}
async function loadThreadSettings(id){if(!id||threadSettingsCache.has(id)||threadSettingsLoading.has(id))return;threadSettingsLoading.add(id);
  try{const d=await(await fetch("/api/thread_settings?id="+encodeURIComponent(id),{cache:"no-store"})).json();threadSettingsCache.set(id,d&&typeof d==="object"?d:{});}catch(_){threadSettingsCache.set(id,{});}
  finally{threadSettingsLoading.delete(id);}renderTransit();}
async function loadThreadTasks(id,force){if(!id||(!force&&threadTasksCache.has(id))||threadTasksLoading.has(id))return;threadTasksLoading.add(id);
  try{const d=await(await fetch("/api/tasks?thread="+encodeURIComponent(id),{cache:"no-store"})).json();threadTasksCache.set(id,Array.isArray(d&&d.tasks)?d.tasks:[]);}catch(_){threadTasksCache.set(id,[]);}
  finally{threadTasksLoading.delete(id);}renderTransit();}

/* Turn media is provider-shaped: accept bare paths, objects with url/src/path, or data URLs. */
const threadArtifactsCache=new Map();
const threadArtifactsInflight=new Set();
function loadThreadArtifacts(id){
  if(!id||threadArtifactsCache.has(id)||threadArtifactsInflight.has(id))return;
  threadArtifactsInflight.add(id);
  fetch(`/api/thread_artifacts?id=${encodeURIComponent(id)}`)
    .then(r=>r.ok?r.json():null)
    .then(d=>{
      if(d&&typeof d==="object")threadArtifactsCache.set(id,d);
      else threadArtifactsCache.set(id,{media:[],files:[],links:[]});
      if(activeSheet==="media"&&picked===id&&sheetEl){
        const ch=chats.find(x=>x.id===picked)||{id:picked,source:pprov};
        sheetEl.innerHTML=sheetHtml("media",ch);
      }
    })
    .catch(()=>{})
    .finally(()=>{threadArtifactsInflight.delete(id);});
}
function artifactFileUrl(id,m){
  const q=m&&m.ref?`ref=${encodeURIComponent(m.ref)}`:`path=${encodeURIComponent((m&&m.path)||"")}`;
  return `/api/artifact_file?id=${encodeURIComponent(id)}&${q}`;
}
function linkHostPath(raw){
  try{const u=new URL(raw);return `${u.host}${u.pathname}${u.search||""}${u.hash||""}`;}catch(_){return raw;}
}
function mediaHtml(id){
  const cached=threadArtifactsCache.get(id);
  if(!cached){
    loadThreadArtifacts(id);
    return '<span class="hp-sheet-empty">Loading media…</span>';
  }
  const media=(Array.isArray(cached.media)?cached.media:[]).filter(m=>m.exists!==false);
  const files=Array.isArray(cached.files)?cached.files:[];
  const links=Array.isArray(cached.links)?cached.links:[];
  if(!media.length&&!files.length&&!links.length){
    return '<span class="hp-sheet-empty">No media in this thread yet.</span>';
  }
  let html='<div class="hp-artifacts" style="display:flex;flex-direction:column;gap:12px;overflow-x:hidden;">';
  if(media.length){
    html+='<section class="hp-art-sec"><div class="hp-art-hdr" style="font-size:12px;font-weight:600;margin-bottom:6px;">Media</div>';
    html+='<div class="hp-media hp-art-grid" style="display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,140px),1fr));gap:8px;overflow-x:hidden;">';
    let imgIdx=0;
    html+=media.map(m=>{
      const url=artifactFileUrl(id,m);
      const name=esc(m.name||m.path||"file");
      if(m.kind==="image"){
        return `<a href="${esc(url)}" target="_blank" rel="noopener noreferrer" data-hp-lb-chat="${esc(id)}" data-hp-lb-idx="${imgIdx++}" title="${esc(m.path||"")}" style="display:block;overflow:hidden;border-radius:6px;"><img src="${esc(url)}" alt="${name}" loading="lazy" style="width:100%;height:110px;object-fit:cover;display:block;"></a>`;
      }
      return `<a href="${esc(url)}" target="_blank" rel="noopener noreferrer" class="hp-media-file" title="${esc(m.path||"")}" style="display:flex;align-items:center;justify-content:center;padding:10px;border-radius:6px;border:1px solid var(--border,rgba(128,128,128,.25));text-decoration:none;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(m.kind==="video"?"🎬 ":"📄 ")}${name}</a>`;
    }).join("");
    html+='</div></section>';
  }
  if(files.length){
    html+='<section class="hp-art-sec"><div class="hp-art-hdr" style="font-size:12px;font-weight:600;margin-bottom:6px;">Files</div>';
    html+='<div class="hp-art-files" style="display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,180px),1fr));gap:6px;overflow-x:hidden;">';
    html+=files.map(f=>`<button type="button" class="hp-art-file" data-hp-copy-path="${esc(f.path||"")}" title="${esc(f.path||"")}" style="text-align:left;padding:8px;border-radius:6px;border:1px solid var(--border,rgba(128,128,128,.25));background:transparent;cursor:pointer;overflow:hidden;">`+
      `<div style="font-weight:500;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(f.name||f.path||"")}</div>`+
      `<div style="font-size:11px;opacity:.65;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(f.path||"")}</div>`+
      `</button>`).join("");
    html+='</div></section>';
  }
  if(links.length){
    html+='<section class="hp-art-sec"><div class="hp-art-hdr" style="font-size:12px;font-weight:600;margin-bottom:6px;">Links</div>';
    html+='<div class="hp-art-links" style="display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,180px),1fr));gap:6px;overflow-x:hidden;">';
    html+=links.map(l=>`<a href="${esc(l.url||"")}" target="_blank" rel="noopener noreferrer" title="${esc(l.url||"")}" style="display:block;padding:8px;border-radius:6px;border:1px solid var(--border,rgba(128,128,128,.25));text-decoration:none;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(linkHostPath(l.url||""))}</a>`).join("");
    html+='</div></section>';
  }
  html+='</div>';
  return html;
}
if(typeof document!=="undefined"){
  document.addEventListener("click",e=>{
    const lbEl=e.target&&e.target.closest?e.target.closest("[data-hp-lb-chat]"):null;
    if(lbEl&&window.SubwayLightbox){
      e.preventDefault();
      const cid=lbEl.getAttribute("data-hp-lb-chat")||"";
      const idx=parseInt(lbEl.getAttribute("data-hp-lb-idx")||"0",10)||0;
      const cached=threadArtifactsCache.get(cid);
      const imgs=(Array.isArray(cached?.media)?cached.media:[]).filter(m=>m.kind==="image");
      if(imgs.length){
        window.SubwayLightbox.open(imgs.map(m=>({src:artifactFileUrl(cid,m),name:m.name||m.path||"file",path:m.path||"",chat_id:cid})),idx);
      }
      return;
    }
    const btn=e.target&&e.target.closest?e.target.closest("[data-hp-copy-path]"):null;
    if(!btn)return;
    const p=btn.getAttribute("data-hp-copy-path")||"";
    if(!p)return;
    if(navigator.clipboard&&navigator.clipboard.writeText){
      navigator.clipboard.writeText(p).catch(()=>{});
    }
    if(typeof showToast==="function")showToast("Path copied");
    else if(typeof toast==="function")toast("Path copied");
  });
}
function sheetSelect(key,label,value,choices){
  return `<label class="hp-sheet-row"><span class="hp-sheet-k">${esc(label)}</span><span class="hp-sheet-v"><select data-hp-tset="${esc(key)}">${choices.map(([v,t])=>`<option value="${esc(v)}"${String(v)===String(value==null?"":value)?" selected":""}>${esc(t)}</option>`).join("")}</select></span></label>`;
}
function allocationHtml(ch){
  const id=ch.id||picked,cur=targetFor(id);
  const all=peersCache||[],own=all.filter(p=>String(p.relation||"")==="own"),usePeers=own.length?own:all;
  const opts=['<option value="this"'+ (cur==="this"?" selected":"") +'>This station</option>'];
  for(const p of usePeers){const pid=String(p.peer_id||"");if(!pid)continue;const v="peer:"+pid;
    opts.push(`<option value="${esc(v)}"${cur===v?" selected":""}>${esc(String(p.name||p.alias||p.device_id||"Peer"))}</option>`);}
  for(const vm of vmsCache||[]){if(!vm||!vm.name)continue;const v="vm:"+String(vm.backend||"vm")+":"+String(vm.name);
    opts.push(`<option value="${esc(v)}"${cur===v?" selected":""}>${esc("VM "+vm.name)}</option>`);}
  const state=!peersCache?"Loading peers…":(usePeers.length?`${usePeers.length} peer station${usePeers.length>1?"s":""}`:"No linked stations");
  const vmState=!vmsCache?"Loading VMs…":((vmsCache||[]).length?`${(vmsCache||[]).length} VM${(vmsCache||[]).length>1?"s":""}`:"No VMs");
  const live=sandboxMode==="dry_run"?"dry_run":"live";
  return `<label class="hp-sheet-row"><span class="hp-sheet-k">Station / VM</span><span class="hp-sheet-v"><select data-hp-target>${opts.join("")}</select><span class="hp-sheet-empty">${esc(state)} · ${esc(vmState)}</span></span></label>`+
    `<div class="hp-sheet-row"><span class="hp-sheet-k">Principal</span><span class="hp-sheet-v">${esc((ch.meta&&ch.meta.principal_id)||"none")}</span></div>`+
    `<div class="hp-sheet-row"><span class="hp-sheet-k">Paid by</span><span class="hp-sheet-v">${esc(ch.paid_by||ch.source||"unknown")}</span></div>`+
    `<div class="hp-sheet-row"><span class="hp-sheet-k">Sandbox mode</span><span class="hp-sheet-v">`+
    `<button type="button" class="hp-tchip" data-hp-sandbox="live" aria-pressed="${String(live==="live")}">live</button>`+
    `<button type="button" class="hp-tchip" data-hp-sandbox="dry_run" aria-pressed="${String(live==="dry_run")}">dry_run</button></span></div>`;
}
function workersHtml(ch){
  const list=Array.isArray(ch.workers)?ch.workers:[];
  if(!list.length)return '<span class="hp-sheet-empty">No workers on this thread yet.</span>';
  return `<div class="hp-sheet-list">${list.map(w=>{
    const who=[w.provider,w.model].filter(Boolean).join(" · ")||"no model";
    const tok=Number(w.tokens||0);
    return `<div class="hp-sheet-item"><span><b>${esc(w.role||"Worker")}</b> · ${esc(who)}</span><span>${esc(w.status||"unknown")} · ${esc(fmtK(tok))} tok</span></div>`;}).join("")}</div>`;
}
function settingsHtml(ch){
  const id=ch.id||picked,ts=threadSettingsCache.get(id)||{},eff=ts.effective||{},ov=ch.thread_settings||{},ly=ts.layers||{};
  const get=(k,d)=>eff[k]!=null?eff[k]:(ov[k]!=null?ov[k]:d);
  const inherited=k=>{const L=ly[k];if(!L||L.value==null||L.source==="chat")return "Use project/device";
    return `Use project/device (${L.source}: ${L.value})`;};
  const boolVal=k=>ov[k]===true?"true":ov[k]===false?"false":"";
  const modes=[["",inherited("permission_mode")],["ask","Ask"],["auto_safe","Auto-safe"],["auto_approve","Auto-approve"]];
  const comp=[["","Use global"],["suggest","Suggest"],["auto","Auto"],["never","Never"]];
  const budget=get("budget_tokens",""),wb=ov.worker_budget,budgetVal=wb==null?"":wb;
  return sheetSelect("permission_mode","Permissions",ov.permission_mode||"",modes)+
    sheetSelect("terminal_mode","Terminal",ov.terminal_mode||"",modes)+
    sheetSelect("work_mode","Work mode",ov.work_mode||"",[["",inherited("work_mode")],["build","Build"],["plan","Plan"],["explore","Explore"]])+
    `<label class="hp-sheet-row"><span class="hp-sheet-k">Default provider</span><span class="hp-sheet-v"><input type="text" placeholder="${esc(inherited("default_provider"))}" value="${esc(ov.default_provider||"")}" data-hp-tset="default_provider"></span></label>`+
    `<label class="hp-sheet-row"><span class="hp-sheet-k">Default model</span><span class="hp-sheet-v"><input type="text" placeholder="${esc(inherited("default_model"))}" value="${esc(ov.default_model||"")}" data-hp-tset="default_model"></span></label>`+
    sheetSelect("split_at_compaction","Split at compaction",boolVal("split_at_compaction"),[["",inherited("split_at_compaction")],["true","Split"],["false","Don't split"]])+
    `<label class="hp-sheet-row"><span class="hp-sheet-k">Worker budget</span><span class="hp-sheet-v"><input type="number" min="0" step="1000" placeholder="${esc(inherited("worker_budget"))}" value="${esc(budgetVal)}" data-hp-tset="worker_budget"></span></label>`+
    `<label class="hp-sheet-row"><span class="hp-sheet-k">Budget tokens</span><span class="hp-sheet-v"><input type="number" min="0" step="1000" placeholder="global" value="${esc(budget)}" data-hp-tset="budget_tokens"></span></label>`+
    sheetSelect("compaction","Compaction",get("compaction",""),comp)+
    sheetSelect("auto_handoff","Auto-handoff",boolVal("auto_handoff"),[["",inherited("auto_handoff")],["true","On"],["false","Off"]]);
}
const TASK_STATUSES=["doing","research","todo","blocked","stalled","handoff","migrate","done","dropped","scrapped"];
const OPEN_TASK_ORDER=["doing","research","todo","blocked","stalled","handoff","migrate"];
function taskStatusLabel(s){return String(s||"").replace(/_/g," ").replace(/\b\w/g,c=>c.toUpperCase());}
function tasksHtml(ch){
  const id=ch.id||picked;
  if(!threadTasksCache.has(id))return`<p class="hp-sheet-note">Loading tasks…</p>`;
  const all=threadTasksCache.get(id)||[];
  const open=all.filter(t=>t&&OPEN_TASK_ORDER.includes(t.status)).sort((a,b)=>OPEN_TASK_ORDER.indexOf(a.status)-OPEN_TASK_ORDER.indexOf(b.status));
  const done=all.filter(t=>t&&t.status==="done").slice(-5);
  const rows=open.concat(done);
  const listHtml=rows.length?rows.map(t=>`<div class="hp-task-row"><span class="hp-task-st" data-st="${esc(t.status)}">${esc(taskStatusLabel(t.status))}</span><span class="hp-task-t">${esc(t.title)}</span><select data-hp-taskst="${esc(t.id)}" aria-label="Status of ${esc(t.title)}">${TASK_STATUSES.map(s=>`<option value="${esc(s)}"${t.status===s?" selected":""}>${esc(taskStatusLabel(s))}</option>`).join("")}</select></div>`).join(""):`<p class="hp-sheet-note">No tasks for this chat yet.</p>`;
  return listHtml+`<form class="hp-task-add" data-hp-taskadd><input name="t" placeholder="Add a task to this chat" aria-label="New task" maxlength="300"><button type="submit" class="hp-tchip">Add</button></form><div style="margin-top:8px"><button type="button" class="hp-tchip" data-hp-alltasks>All tasks ↗</button></div>`;
}
function sheetHtml(kind,ch){
  if(kind==="allocation")return allocationHtml(ch);
  if(kind==="workers")return workersHtml(ch);
  if(kind==="tasks")return tasksHtml(ch);
  if(kind==="media"){return mediaHtml(ch.id||picked);}
  if(kind==="settings")return settingsHtml(ch);
  return "";
}
function openSheet(kind){
  if(!kind)return;
  activeSheet=kind;
  renderTransit();
}
window.addEventListener("subway:open-sheet",ev=>{const k=ev&&ev.detail&&ev.detail.kind;if(k)openSheet(String(k));});
function renderTransit(){
  if(!transitEl||!sheetEl)return;
  const show=sel.kind==="chat"&&!!picked;
  transitEl.hidden=!show;
  if(!show){sheetEl.hidden=true;sheetEl.innerHTML="";return;}
  const ch=chats.find(x=>x.id===picked)||{id:picked,source:pprov};
  const id=ch.id||picked,workers=Array.isArray(ch.workers)?ch.workers:[];
  loadThreadTasks(id);
  const cachedTasks=threadTasksCache.get(id);
  const n=Array.isArray(cachedTasks)?cachedTasks.filter(t=>t&&t.status!=="done"&&t.status!=="dropped"&&t.status!=="scrapped").length:0;
  const route=ch.project?String(ch.project).split(/[\\/]/).pop():"Local";
  const lifecycle=ch.lifecycle||(ch.open?"live":"ready");
  const mode=sandboxMode||"live";
  transitEl.innerHTML=`<span>${esc(route)} · ${esc(lifecycle)}</span>`+
    `<button type="button" class="hp-tchip" data-hp-sheet="allocation" aria-pressed="${String(activeSheet==="allocation")}">Allocation · ${esc(targetLabel(targetFor(id)))} · ${esc(mode)}</button>`+
    `<button type="button" class="hp-tchip" data-hp-sheet="workers" aria-pressed="${String(activeSheet==="workers")}">Workers (${workers.length})</button>`+
    `<button type="button" class="hp-tchip" data-hp-sheet="tasks" aria-pressed="${String(activeSheet==="tasks")}">Tasks${n?` (${n})`:""}</button>`+
    `<button type="button" class="hp-tchip" data-hp-sheet="media" aria-pressed="${String(activeSheet==="media")}">Media</button>`+
    `<button type="button" class="hp-tchip" data-hp-sheet="settings" aria-pressed="${String(activeSheet==="settings")}">Settings</button>`+
    `<button type="button" class="hp-tchip" data-hp-atlas>Atlas ↗</button>`;
  if(!activeSheet){sheetEl.hidden=true;sheetEl.innerHTML="";return;}
  sheetEl.hidden=false;
  sheetEl.innerHTML=`<div class="hp-sheet-grid">${sheetHtml(activeSheet,ch)}</div>`;
  if(activeSheet==="allocation"){loadPeers();loadVms();loadSandboxMode();}
  else if(activeSheet==="settings")loadThreadSettings(id);
  else if(activeSheet==="tasks")loadThreadTasks(id);
}
async function saveSandboxMode(v){
  const mode=v==="dry_run"?"dry_run":"live",id=picked;
  if(!id)return;
  sandboxMode=mode;renderTransit();
  try{
    const r=await fetch("/api/settings",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({"sandbox.state_mode":mode,thread:id})});
    const d=await r.json().catch(()=>({}));
    if(!r.ok)throw new Error(d.error||`HTTP ${r.status}`);
    window.toast?.(`Sandbox mode: ${mode}`);
  }catch(err){window.toast?.error?.(String(err.message||err));}
}
async function saveThreadSetting(id,key,raw){
  if(!id)return;
  let value=raw;
  if(key==="budget_tokens"||key==="worker_budget"){const s=String(raw==null?"":raw).trim();value=s?Number(s):"";if(value!==""&&(!Number.isFinite(value)||value<0)){window.toast?.error?.("Budget must be a number of 0 or more");return;}}
  else if(key==="split_at_compaction"||key==="auto_handoff"){const s=String(raw==null?"":raw).trim();value=s===""?"":s==="true"?true:s==="false"?false:"";}
  else if(key==="default_provider"||key==="default_model"){value=String(raw==null?"":raw).trim();}
  try{
    const r=await fetch("/api/thread_settings",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({id,[key]:value})});
    const d=await r.json().catch(()=>({}));
    if(!r.ok)throw new Error(d.error||`HTTP ${r.status}`);
    threadSettingsCache.set(id,d&&typeof d==="object"?d:{});
    renderTransit();window.toast?.("Thread settings saved");
  }catch(err){window.toast?.error?.(String(err.message||err));}
}
async function saveTaskStatus(tid,status){
  if(!tid)return;
  try{
    const r=await fetch("/api/tasks",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({id:tid,status})});
    const d=await r.json().catch(()=>({}));
    if(!r.ok)throw new Error(d.error||`HTTP ${r.status}`);
    loadThreadTasks(picked,true);
  }catch(err){window.toast?.error?.(String(err.message||err));}
}
function onSheetClick(e){
  const sb=e.target.closest("[data-hp-sandbox]");
  if(sb){e.stopPropagation();saveSandboxMode(sb.dataset.hpSandbox);return;}
  if(e.target.closest("[data-hp-alltasks]")){e.stopPropagation();location.hash="#tasks";}
}
function onSheetChange(e){
  const tk=e.target.closest("[data-hp-taskst]");
  if(tk){e.stopPropagation();saveTaskStatus(tk.dataset.hpTaskst,tk.value);return;}
  const ts=e.target.closest("[data-hp-tset]");
  if(ts){e.stopPropagation();saveThreadSetting(picked,ts.dataset.hpTset,ts.value);return;}
  const tg=e.target.closest("[data-hp-target]");
  if(tg){e.stopPropagation();setTargetFor(picked,tg.value);renderTransit();}
}
async function onSheetSubmit(e){
  const f=e.target.closest("form[data-hp-taskadd]");
  if(!f)return;
  e.preventDefault();
  const inp=f.querySelector("input[name='t']");
  const title=String(inp&&inp.value||"").trim();
  if(!title||!picked)return;
  try{
    const r=await fetch("/api/tasks",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({title,thread:picked,status:"todo"})});
    const d=await r.json().catch(()=>({}));
    if(!r.ok)throw new Error(d.error||`HTTP ${r.status}`);
    if(inp)inp.value="";
    loadThreadTasks(picked,true);
  }catch(err){window.toast?.error?.(String(err.message||err));}
}
function ensureThread(body){
  if(!chatEl){chatEl=document.createElement("div");chatEl.className="hp-chat";chatEl.setAttribute("aria-live","polite");}
  if(!threadEl||!threadEl.isConnected){
    threadEl=document.createElement("div");threadEl.className="hp-thread";
    transitEl=document.createElement("div");transitEl.className="hp-transit";
    sheetEl=document.createElement("div");sheetEl.className="hp-sheet";sheetEl.hidden=true;
    sheetEl.addEventListener("click",onSheetClick);
    sheetEl.addEventListener("change",onSheetChange);
    sheetEl.addEventListener("submit",onSheetSubmit);
    threadEl.append(transitEl,sheetEl,chatEl);
    body.prepend(threadEl);
  }else if(chatEl.parentNode!==threadEl)threadEl.append(chatEl);
}

/* One data layer (chatcore.js): open() reads the chat and its context in parallel and keeps one live stream on it.
   A saved copy paints at once while the read is in flight. */
function fetchChat(id,turns){const s=SC.get(id);if(!s.d){const seed=pcLoad(id);if(seed&&seed.d)SC.seed(id,seed.d);}return SC.open(id,srcOf(id),{turns:turns||winN});}
function chatView(id){const s=SC.get(id);if(s.d)return{d:s.d,ctx:s.context,live:s.live};if(s.error)return{err:s.error};return null;}
let frefN=0;
function fref(p){const m=p.match(/^([\w.\-~/]+\/([\w.\-]+\.[A-Za-z0-9]{1,8}))(?::(\d+)|#L(\d+)(?:-L?\d+)?)?$/);if(!m)return null;const line=m[3]||m[4]||"",id="cvh"+(++frefN);return `<span class="cv-fref" tabindex="0" aria-describedby="${id}"><code class="cv-fref-chip">${m[2]}${line?":"+line:""}</code><span class="cv-hover" role="tooltip" id="${id}">${m[1]}${line?" · line "+line:""}</span></span>`;}
/* smoothui ai-citation: a pill (h-4 min-w-4 rounded-full ring, 10px medium muted) that opens a 288px source card
   growing out of it (origin bottom centre, scale .94 + y 4 -> 1, spring 0.25s): host with a globe and an up-right
   arrow (xs muted), the title (sm medium snug), an excerpt (xs relaxed muted). Opens on hover and focus, holds
   CLOSE_DELAY 120ms so the pointer can cross the gap, closes on Escape. Plain links get the same card. Text
   reaching here is already escaped. */
const CITE_GLOBE='<svg viewBox="0 0 24 24" width="11" height="11" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><circle cx="12" cy="12" r="10"/><path d="M2 12h20M12 2a15.3 15.3 0 0 1 4 10 15.3 15.3 0 0 1-4 10 15.3 15.3 0 0 1-4-10 15.3 15.3 0 0 1 4-10z"/></svg>';
const CITE_ARROW='<svg class="cv-cite-go" viewBox="0 0 24 24" width="12" height="12" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M7 7h10v10M7 17 17 7"/></svg>';
let citeN=0;
const citeHost=u=>((String(u).match(/^https?:\/\/(?:www\.)?([^/?#:]+)/i)||[])[1]||u);
function citeCard(id,url,title,desc){return `<span class="cv-cite-card" role="tooltip" id="${id}"><span class="cv-cite-head"><span class="cv-cite-icon">${CITE_GLOBE}</span><span class="cv-cite-host">${url?citeHost(url):"Note"}</span>${url?CITE_ARROW:""}</span><span class="cv-cite-title">${title}</span>${desc?`<span class="cv-cite-desc">${desc}</span>`:""}</span>`;}
function cite(n,url,title,desc){const id="cvc"+(++citeN);
  const pill=url?`<a class="cv-cite-pill" href="${url}" target="_blank" rel="noopener noreferrer" aria-describedby="${id}">${n}</a>`:`<span class="cv-cite-pill" tabindex="0" aria-describedby="${id}">${n}</span>`;
  return `<span class="cv-cite">${pill}${citeCard(id,url,title||(url?citeHost(url):"Note "+n),desc||(url&&!title?url:""))}</span>`;}
function citeLink(text,url){const id="cvc"+(++citeN);
  return `<span class="cv-cite is-link"><a class="cv-link" href="${url}" target="_blank" rel="noopener noreferrer" aria-describedby="${id}">${text}</a>${citeCard(id,url,text,url)}</span>`;}
let citeRefs=null;  // [n]: url "title" definitions of the message being rendered
if(typeof document!=="undefined")document.addEventListener("keydown",e=>{if(e.key!=="Escape")return;
  document.querySelectorAll(".cv-cite:hover,.cv-cite:focus-within").forEach(c=>{c.dataset.hush="1";const a=document.activeElement;if(a&&c.contains(a))a.blur();
    c.addEventListener("mouseleave",()=>{delete c.dataset.hush;},{once:true});});});

function inl(t){return t.split(/(`[^`\n]+`)/).map((p,i)=>i%2?(fref(p.slice(1,-1))||`<code>${p.slice(1,-1)}</code>`):p
  .replace(/\*\*([^*\n]+)\*\*/g,"<strong>$1</strong>").replace(/(^|[^*\w])\*([^*\s][^*\n]*?)\*(?!\w)/g,"$1<em>$2</em>")
  .replace(/\[(\d{1,3})\]\((https?:\/\/[^)\s]+)\)/g,(_,n,u)=>cite(n,u)).replace(/\[\^(\d{1,3})\]/g,(_,n)=>cite(n,""))
  .replace(/\[(\d{1,3})\](?![(:])/g,(m,n)=>{const r=citeRefs&&citeRefs.get(n);return r?cite(n,r.url,r.title):m;})
  .replace(/\[([^\]\n]+)\]\((https?:\/\/[^)\s]+)\)/g,(_,t,u)=>citeLink(t,u))).join("");}
function codeBlock(lang,html){
  const copy=`<button type="button" class="cv-code-copy" data-cv-copy aria-label="Copy">Copy</button>`;
  if(/^(sh|bash|zsh|shell|console|terminal)$/.test(lang)){
    const lines=html.split("\n").map(l=>{if(l.startsWith("$ "))return `<span class="tok-prompt">$</span> ${l.slice(2)}`;return `<span class="tok-out">${l}</span>`;}).join("\n");
    return `<div class="cv-term"><div class="cv-code-h"><span class="cv-code-lang">Terminal</span>${copy}</div><pre><code>${lines}</code></pre></div>`;
  }
  const hl=s=>s.replace(/(\/\*[\s\S]*?\*\/|\/\/[^\n]*|#[^\n]*|&quot;(?:[^&]|&(?!quot;))*?&quot;|'(?:[^'\\]|\\.)*?'|`(?:[^`\\]|\\.)*?`|\b\d+(?:\.\d+)?\b|\b(?:const|let|var|function|return|if|else|for|while|class|import|from|export|async|await|def|None|True|False|null|true|false|new)\b)/g,m=>{
    if(/^\/[/*]/.test(m)||m[0]==="#")return `<span class="tok-com">${m}</span>`;
    if(/^(&quot;|'|\`)/.test(m))return `<span class="tok-str">${m}</span>`;
    if(/^\d/.test(m))return `<span class="tok-num">${m}</span>`;
    return `<span class="tok-kw">${m}</span>`;
  });
  return `<div class="cv-code"><div class="cv-code-h"><span class="cv-code-lang">${lang||"text"}</span>${copy}</div><pre><code>${hl(html)}</code></pre></div>`;
}
const MD_SECT_LINES=25,MD_CHEV='<svg class="cv-sect-chev" viewBox="0 0 16 16" aria-hidden="true"><path d="M6 4l4 4-4 4" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg>';
/* ai-elements schema-display (defaultOpen collapsible): a heading section longer than MD_SECT_LINES source lines folds. */
function mdSections(out,secs,total){for(let k=secs.length-1;k>=0;k--){const s=secs[k];let e=k+1;while(e<secs.length&&secs[e].h>s.h)e++;const endL=e<secs.length?secs[e].l:total,endO=e<secs.length?secs[e].o:out.length;const n=endL-s.l-1;if(n<=MD_SECT_LINES)continue;
  const body=out.slice(s.o+1,endO).join("");out.splice(s.o,endO-s.o,`<details class="cv-sect" open><summary class="cv-sect-sum">${MD_CHEV}<span class="cv-sect-title md-h${Math.min(s.h,3)}">${s.t}</span><span class="cv-sect-meta">${n} lines</span></summary><div class="cv-sect-body">${body}</div></details>`);}}
/* smoothui ai-task-list TaskBox for "- [ ]" / "- [x]" items. */
function mdTaskBox(done){return`<i class="cv-todo-mark" aria-hidden="true"><svg class="cv-task-box" viewBox="0 0 14 14"><rect x="1" y="1" width="12" height="12" rx="3.5" fill="currentColor" fill-opacity="${done?"0.12":"0"}" stroke="currentColor" stroke-width="1.4"/>${done?'<path d="M 3.5 7.5 L 6 10 L 10.5 4.5" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>':""}</svg></i>`;}
function md(src){let L=esc(src).split("\n");const out=[],secs=[];let para=[];
  /* Reference sources ([1]: https://… "Title") leave the prose; their [1] markers become pills and the list
     is drawn once at the end as Sources. */
  const refs=new Map(),REF=/^\s*\[(\d{1,3})\]:\s*(https?:\/\/\S+?)(?:\s+&quot;(.*?)&quot;)?\s*$/;
  L=L.filter(ln=>{const m=ln.match(REF);if(!m)return true;refs.set(m[1],{url:m[2],title:m[3]||""});return false;});
  const prevRefs=citeRefs;citeRefs=refs.size?refs:null;
  try{return mdBody(L,out,secs,para);}finally{citeRefs=prevRefs;}}
function mdSources(){if(!citeRefs)return"";
  return `<div class="cv-sources"><p class="cv-sources-head">Sources</p><ol class="cv-sources-list">${[...citeRefs].map(([n,r])=>`<li><a class="cv-source" href="${r.url}" target="_blank" rel="noopener noreferrer"><span class="cv-cite-pill">${n}</span><span class="cv-source-title">${r.title||citeHost(r.url)}</span><span class="cv-source-host">${citeHost(r.url)}</span>${CITE_ARROW}</a></li>`).join("")}</ol></div>`;}
function mdBody(L,out,secs,para){
  const flush=()=>{if(para.length){out.push(`<p>${para.map(inl).join("<br>")}</p>`);para=[];}};
  for(let i=0;i<L.length;i++){const ln=L[i];
    if(/^\s*```/.test(ln)){flush();const lang=(ln.match(/```\s*([\w+#.-]*)/)||[])[1]||"";const code=[];i++;while(i<L.length&&!/^\s*```/.test(L[i]))code.push(L[i++]);out.push(codeBlock(lang,code.join("\n")));continue;}
    if(/^\s*\|/.test(ln)&&i+1<L.length&&/^\s*\|?\s*:?-{2,}/.test(L[i+1])){flush();const row=r=>r.trim().replace(/^\||\|$/g,"").split("|").map(c=>inl(c.trim()));
      const head=row(ln);i+=2;const body=[];while(i<L.length&&/^\s*\|/.test(L[i]))body.push(row(L[i++]));i--;
      out.push(`<div class="cv-table"><table><thead><tr>${head.map(c=>`<th>${c}</th>`).join("")}</tr></thead><tbody>${body.map(r=>`<tr>${r.map(c=>`<td>${c}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`);continue;}
    let m=ln.match(/^(#{1,6})\s+(.*)$/);if(m){flush();secs.push({o:out.length,l:i,h:m[1].length,t:inl(m[2])});out.push(`<p class="md-h md-h${Math.min(m[1].length,3)}">${inl(m[2])}</p>`);continue;}
    if(/^\s*(-{3,}|\*{3,})\s*$/.test(ln)){flush();out.push("<hr>");continue;}
    if(/^\s*([-*+]|\d+[.)])\s+/.test(ln)){flush();const items=[];let ordered=/^\s*\d/.test(ln);
      while(i<L.length&&(m=L[i].match(/^(\s*)([-*+]|\d+[.)])\s+(.*)$/))){items.push([Math.min(3,Math.floor(m[1].length/2)),m[3]]);i++;}i--;
      const task=([,t])=>/^\[[ xX]\]\s/.test(t);
      if(!ordered&&items.every(task)){out.push(`<ul class="cv-todo-list cv-md-tasks">${items.map(([d,t])=>{const done=/^\[[xX]\]/.test(t);return`<li class="cv-todo cv-todo-${done?"completed":"pending"}${d?" is-child":""}" data-status="${done?"done":"pending"}">${mdTaskBox(done)}<span class="cv-todo-label">${inl(t.slice(4))}</span></li>`;}).join("")}</ul>`);continue;}
      out.push(`<${ordered?"ol":"ul"}>${items.map(([d,t])=>`<li${d?` class="d${d}"`:""}>${inl(t)}</li>`).join("")}</${ordered?"ol":"ul"}>`);continue;}
    if(/^&gt;\s?/.test(ln)){flush();out.push(`<blockquote>${inl(ln.replace(/^&gt;\s?/,""))}</blockquote>`);continue;}
    if(!ln.trim()){flush();continue;}
    para.push(ln);}
  flush();mdSections(out,secs,L.length);return out.join("")+mdSources();}
/* Feedback after a send, in the spirit of KokonutUI ai-loading: a short step list (deliver → wait → reply),
   the running step shows its latest log lines, and the list folds into one line once the reply lands. */
const pend=new Map();
const SI={pending:'<span class="hp-si-dot"></span>',
  running:'<svg class="hp-si-spin" viewBox="0 0 16 16" fill="none"><circle cx="8" cy="8" r="6.25" stroke-width="1.5"/><path d="M8 1.75a6.25 6.25 0 0 1 6.25 6.25" stroke-width="1.5" stroke-linecap="round"/></svg>',
  done:'<svg class="hp-si-ok" viewBox="0 0 16 16" fill="none"><path d="M3.5 8.5 6.5 11.5 12.5 4.5" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"/></svg>',
  error:'<svg class="hp-si-err" viewBox="0 0 16 16" fill="none"><path d="M4.5 4.5l7 7m0-7-7 7" stroke="currentColor" stroke-width="1.75" stroke-linecap="round"/></svg>'};
function stepsHtml(p){if(p.folded)return`<div class="hp-steps folded">${SI.done}<span>${esc(p.folded)}</span></div>`;
  /* No running checklist while the agent works (its own reply is the progress); only a failure shows, then one "Replied in N" line. */
  if(!p.steps.some(s=>s.status==="error"))return"";
  return`<ol class="hp-steps" role="status" aria-label="Progress">${p.steps.map(s=>{const lines=(s.detail||[]).slice(-3);
    return`<li class="st-${s.status}"><span class="hp-si">${SI[s.status]}</span><span class="hp-sl">${esc(s.label)}</span>${s.status!=="pending"&&lines.length?`<div class="hp-slog${(s.detail||[]).length>2?" fade":""}">${lines.map(l=>`<div>${esc(l)}</div>`).join("")}</div>`:""}</li>`;}).join("")}</ol>`;}
const lastA=t=>{for(let k=t.length-1;k>=0;k--)if(t[k].role==="assistant")return t[k].text;return"";};
const secs=p=>Math.round((Date.now()-p.at)/1000);
const CP_WAVE=`<span class="hp-cp-wave" aria-hidden="true"></span>`;
function cpWho(id){const c=(chats||[]).find(x=>x.id===id||(x.aliases||[]).some(a=>String(a).replace(/^@/,"")===String(id).replace(/^@/,"")));const prov=c&&(c.source||c.provider)||"";const name=prov?prov[0].toUpperCase()+prov.slice(1):(String(id).slice(0,8)||"?");return name;}
function cpTime(sec){const d=new Date(sec*1000);return d.toLocaleString([], {weekday:"short",month:"short",day:"numeric",hour:"2-digit",minute:"2-digit"});}
function cpHtml(cp){const t=cpTime(cp.at);if(cp.kind==="compact")return `<div class="hp-cp hp-cp-compact" role="separator" aria-label="Context compacted at ${esc(t)}">${CP_WAVE}<span class="hp-cp-label"><span class="hp-cp-prov">Compacted</span><span class="hp-cp-time">${esc(t)}</span></span>${CP_WAVE}</div>`;const lbl=`<span class="hp-cp-prov">${esc(cpWho(cp.from))}</span><span class="hp-cp-arrow">→</span><span class="hp-cp-prov">${esc(cpWho(cp.to))}</span><span class="hp-cp-time">${esc(t)}</span>`;return `<div class="hp-cp" role="separator" aria-label="${esc(`Principal swapped from ${cpWho(cp.from)} to ${cpWho(cp.to)} at ${t}`)}" title="${esc(cp.reason||"Principal swapped")}">${CP_WAVE}<span class="hp-cp-label">${lbl}</span>${CP_WAVE}</div>`;}
const MANIFEST_WINDOW=300; /* render only the newest N visible events; grows as older pages load */
const blockCache=new Map(); /* thread id -> Map(event id:seq[:result seq] -> rendered node), reused across renders */
const cvState=new Map(); /* thread id -> chatview open/closed step groups */
const renderState=new Map(); /* thread id -> {wrap, keys, start, window, live, ...} */
const BLOCK_CACHE_KEEP=3; /* open thread + last 2 opened */
let chatShell=null; /* persistent shell inside chatEl; innerHTML is never reset on live updates */
let jumpBottomBtn=null;
function ensureJumpBottom(){
  if(!chatEl) return null;
  if(!jumpBottomBtn){
    jumpBottomBtn=document.createElement("button");
    jumpBottomBtn.type="button";
    jumpBottomBtn.className="cv-jump-bottom";
    jumpBottomBtn.setAttribute("aria-label","Scroll to latest");
    jumpBottomBtn.innerHTML='<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="6 9 12 15 18 9"></polyline></svg>';
    jumpBottomBtn.addEventListener("click",()=>{
      const reduce=window.matchMedia&&window.matchMedia("(prefers-reduced-motion: reduce)").matches;
      chatEl.scrollTo({top:chatEl.scrollHeight,behavior:reduce?"auto":"smooth"});
    });
    chatEl.addEventListener("scroll",()=>{
      const fromBottom=chatEl.scrollHeight-chatEl.scrollTop-chatEl.clientHeight;
      jumpBottomBtn.classList.toggle("is-visible",fromBottom>200);
    },{passive:true});
  }
  if(jumpBottomBtn.parentNode!==chatEl) chatEl.appendChild(jumpBottomBtn);
  return jumpBottomBtn;
}
let blockOrder=[]; /* LRU order for blockCache */
function renderStateFor(id){let rs=renderState.get(id);if(!rs){rs={thread:id,wrap:null,keys:[],start:0,window:MANIFEST_WINDOW,liveNodes:new Map(),nodes:new Map(),hiddenDirty:false};renderState.set(id,rs);}return rs;}
function trimBlockCache(keepId){const keep=new Set([keepId,...blockOrder.filter(x=>x!==keepId).slice(0,BLOCK_CACHE_KEEP-1)]);for(const k of Array.from(blockCache.keys()))if(!keep.has(k))blockCache.delete(k);for(const k of Array.from(cvState.keys()))if(!keep.has(k))cvState.delete(k);for(const k of Array.from(renderState.keys()))if(!keep.has(k))renderState.delete(k);}
function noteBlockThread(id){blockOrder=blockOrder.filter(x=>x!==id);blockOrder.unshift(id);if(blockOrder.length>BLOCK_CACHE_KEEP+1)blockOrder.length=BLOCK_CACHE_KEEP+1;trimBlockCache(id);}
function ensureChatShell(){if(chatShell&&chatShell.root===chatEl&&chatEl.contains(chatShell.wrapHost)){ensureJumpBottom();return chatShell;}
  chatEl.innerHTML="";
  const ctxHost=document.createElement("div");ctxHost.className="hp-ctxhost";
  const older=document.createElement("button");older.type="button";older.className="hp-older";older.setAttribute("data-hp-older","");older.textContent="Load older messages";older.hidden=true;
  const note=document.createElement("div");note.className="hp-notehost";
  const wrapHost=document.createElement("div");wrapHost.className="hp-listhost";
  const pend=document.createElement("div");pend.className="hp-pendhost";
  chatEl.appendChild(ctxHost);chatEl.appendChild(older);chatEl.appendChild(note);chatEl.appendChild(wrapHost);chatEl.appendChild(pend);
  ensureJumpBottom();
  chatShell={root:chatEl,ctxHost,older,note,wrapHost,pend};return chatShell;}
function resetChatShell(){chatShell=null;}
function persistentWrap(rs,shell,id){if(!rs.wrap||!rs.wrap.dataset){rs.wrap=document.createElement("div");rs.wrap.className="hp-manifest-list";rs.wrap.dataset.manifestThread=id;}rs.wrap.dataset.manifestThread=id;if(shell.wrapHost.firstElementChild!==rs.wrap){while(shell.wrapHost.firstElementChild)shell.wrapHost.removeChild(shell.wrapHost.firstElementChild);shell.wrapHost.appendChild(rs.wrap);}return rs.wrap;}
function clearEl(el){if(!el)return;if(typeof el.replaceChildren==="function"){el.replaceChildren();return;}while(el.firstChild)el.removeChild(el.firstChild);}
/* append-detection: rendered keys contiguous, nothing removed, nothing inserted before, new keys after */
/* classify change vs rendered run: append (new after last rendered), noop (nothing rendered changed),
   or rebuild (older inserted / rendered key changed / rendered removed / thread changed). */
function changeInfo(rs,curKeys){
  const prev=rs.keys;const n=prev.length;const start=rs.start;
  let intact=n>0;
  for(let k=0;k<n;k++){ if(curKeys[start+k]!==prev[k]){intact=false;break;} }
  if(!intact) return {append:null,noop:false};
  const appended=curKeys.slice(start+n);
  if(appended.length) return {append:appended,noop:false};
  return {append:null,noop:true};
}
/* Live-node tracking for streamed partials. key -> {el, kind, text}. */
function liveKey(id,ev){return String(ev&&ev.id!=null?ev.id:id);}
function domRemove(el){if(!el)return;if(el.parentNode&&typeof el.parentNode.removeChild==="function"){try{el.parentNode.removeChild(el);return;}catch(_){}}if(typeof el.remove==="function"){try{el.remove();}catch(_){}}}
function lastTurnEl(wrap){const kids=wrap.children||[];for(let i=kids.length-1;i>=0;i--){const k=kids[i];if(k&&k.className&&(" "+k.className+" ").indexOf(" cv-turn ")>=0)return k;}return null;}
function openStepsBody(wrap){
  const turn=lastTurnEl(wrap);if(!turn)return null;const kids=turn.children||[];
  for(let i=kids.length-1;i>=0;i--){const k=kids[i];if(!k||!k.className)continue;const cls=" "+k.className+" ";
    if(cls.indexOf(" cv-steps ")>=0){const body=(k.querySelector&&k.querySelector(".cv-steps-body"));if(body)return body;}
    if(cls.indexOf(" cv-single ")>=0){/* promote a lone step into a group would need layout; append beside it */return turn;}}
  return turn;
}
function renderBlockSafe(ev,renderMd){try{const SB=window.SubwayBlocks;if(SB&&SB.renderBlock)return SB.renderBlock(ev,{renderMarkdown:renderMd||md});}catch(_){}return null;}
/* Replay current chatcore partials in place (idempotent). Used on render + when events arrive while hidden. */
function renderPartials(id,wrap,partials){const list=Array.isArray(partials)?partials:[];for(const pv of list){if(!pv||pv.id==null)continue;handleDelta(id,{...pv,kind:pv.kind||pv.block&&pv.block.type||"text"});}}
/* syncLivePartials: prune live nodes whose partial no longer exists; (re)render survivors in place. */
function syncLivePartials(id,wrap,partials){
  const rs=renderStateFor(id);const list=Array.isArray(partials)?partials:[];
  const live=list.map(pv=>String(pv&&pv.id!=null?pv.id:"")).filter(Boolean);const keep=new Set(live);
  for(const [k,rec] of Array.from(rs.liveNodes.entries())){if(!keep.has(k)){domRemove(rec.el);rs.liveNodes.delete(k);}}
  /* rebuild live rendering is owned by handleDelta; nothing to layout here */
}
/* kind "text"|"thinking"|"tool_input" partial: update only its live node. No layout pass. */
function handleDelta(id,ev){
  if(id!==picked)return;const rs=renderStateFor(id);const wrap=rs.wrap;if(!wrap)return;
  const kind=String(ev.kind||ev.block&&ev.block.type||"text");
  const key=liveKey(id,ev);if(!key)return;
  const SB=window.SubwayBlocks;
  let rec=rs.liveNodes.get(key);const prevText=rec?rec.text:"";
  const text=ev.text!=null?String(ev.text):(prevText+String(ev.delta||""));
  if(kind==="thinking"){
    if(!rec){const node=renderBlockSafe({...ev,block:{type:"thinking",text:""}},md)||document.createElement("div");if(!node.className)node.className="blk-thinking";
      const row=document.createElement("div");row.className="cv-mid cv-single cv-live-thought";row.appendChild(node);
      const host=openStepsBody(wrap)||wrap;host.appendChild(row);rec={el:row,kind,node,text:""};rs.liveNodes.set(key,rec);}
    rec.text=text;const node=rec.node;
    /* update the live thought line in place */
    const body=node.querySelector?(node.querySelector(".blk-reason-body")||node.querySelector(".blk-thinking-body")||node.querySelector(".blk-reason-text")):null;
    if(body)body.textContent=text;else node.textContent=text;
    if(typeof node.className==="string"&&node.className.indexOf("blk-live")<0)node.className=(node.className+" blk-live").trim();
  }else if(kind==="tool_input"){
    if(!rec){const node=renderBlockSafe({...ev,block:{...(ev.block||{}),type:"tool_call",live:true}},md)||document.createElement("div");
      if(!node.className.includes("blk-tool-call"))node.className=(node.className+" blk-tool-call").trim();if(!node.className.includes("blk-live"))node.className=(node.className+" blk-live").trim();
      const row=document.createElement("div");row.className="cv-mid cv-event cv-live-tool";row.appendChild(node);
      const host=openStepsBody(wrap)||wrap;host.appendChild(row);rec={el:row,kind,node,text:""};rs.liveNodes.set(key,rec);}
    rec.text=text;const node=rec.node;const args=node.querySelector?node.querySelector(".blk-tool-args"):null;
    if(args)args.textContent=text; /* tool_input into the live tool card's IN row */
  }else{ /* text */
    if(!rec){const bubble=document.createElement("div");bubble.className="hp-msg assistant md hp-live";
      const turn=lastTurnEl(wrap);const row=document.createElement("div");row.className="cv-reply cv-live";row.appendChild(bubble);
      if(turn)turn.appendChild(row);else wrap.appendChild(row);rec={el:row,kind,node:bubble,text:""};rs.liveNodes.set(key,rec);}
    rec.text=text;rec.node.innerHTML=md(text); /* text goes into the live reply bubble */
  }
  /* keep pinned to bottom if we were near it */
  const chat=chatEl;if(chat&&chat.scrollHeight-chat.scrollTop-chat.clientHeight<120)chat.scrollTop=chat.scrollHeight;
}
/* On a final with the same id, the live node is replaced. */
function clearLiveForFinal(id,evId){const rs=renderState.get(id);if(!rs||evId==null)return;const k=String(evId);const rec=rs.liveNodes.get(k);if(rec){domRemove(rec.el);rs.liveNodes.delete(k);}}
function renderChat(){const body=hp.querySelector(".hp-body");ensureThread(body);
  chatEl.hidden=sel.kind!=="chat"&&sel.kind!=="new";threadEl.hidden=chatEl.hidden;if(sel.kind!=="chat")return;
  renderTransit();
  if(!picked){resetChatShell();const rec=visibleChats().slice(0,6);chatEl.innerHTML=`<div class="hp-empty"><p class="hp-empty-h">${rec.length?"Pick up where you left off":"No chats yet"}</p>${rec.length?`<div class="hp-empty-list">${rec.map(c=>`<button type="button" class="hp-empty-row" data-hp-pick="${esc(c.id)}"><span class="hp-empty-t">${esc(chatTitle(c))}</span><span class="hp-empty-m">${esc(c.source||"")}</span></button>`).join("")}</div>`:""}<button type="button" class="hp-empty-new" data-hp-emptynew>New chat</button></div>`;ensureJumpBottom();return;}
  const id=picked;bindChat(id);const c=chatView(id),p=pend.get(id);
  if(!c){resetChatShell();chatEl.innerHTML=SKEL;ensureJumpBottom();renderState.delete(id);return;}
  if(olderLoad.forId===id && c.d){ olderLoad.inFlight=false; if(olderObs&&olderObs.setInFlight) olderObs.setInFlight(false); }
  const kickStart=()=>{if(starting.timer)return;starting.timer=setTimeout(()=>{starting.timer=0;if(picked===id&&sel.kind==="chat")SC.refresh(id);},1500);};
  if(c.err){
    /* A chat started a moment ago may not have a transcript yet: keep "Starting…" until SSE updates arrive. */
    if(starting.id===id&&Date.now()<starting.until){resetChatShell();chatEl.innerHTML=`<p class="hp-chat-note">Starting the session…</p>`;ensureJumpBottom();kickStart();return;}
    resetChatShell();chatEl.innerHTML=`<p class="hp-chat-note">Couldn't load this chat: ${esc(c.err)}</p>`;ensureJumpBottom();renderState.delete(id);return;}
  if(starting.timer){clearTimeout(starting.timer);starting.timer=0;}
  const ms=SC.getManifestState(id);const near=chatEl.scrollHeight-chatEl.scrollTop-chatEl.clientHeight<80;const fromBottom=chatEl.scrollHeight-chatEl.scrollTop;
  const cut=ms.cut||(c&&c.cut)||null;
  const mEvents=Array.from(ms.eventsBySeq.values()).filter(ev=>!(SC.isSeqCut&&SC.isSeqCut(ev&&ev.seq,cut))&&!(ev&&ev.hidden)).sort((a,b)=>(a.seq||0)-(b.seq||0));
  const mPartials=Array.from(ms.partialsById.values());const t=c.d.turns||[];
  if(!mEvents.length&&((ms&&ms.starting)||(starting.id===id&&Date.now()<starting.until))){resetChatShell();chatEl.innerHTML=`<p class="hp-chat-note">Starting the session…</p>`;ensureJumpBottom();kickStart();renderState.delete(id);return;}
  const shell=ensureChatShell();noteBlockThread(id);const rs=renderStateFor(id);const wrap=persistentWrap(rs,shell,id);
  const resByCall=new Map(),callIds=new Set();for(const ev of mEvents){const b=ev.block||{};if(b.type==="tool_result"&&b.call_id)resByCall.set(String(b.call_id),ev);else if(b.type==="tool_call"&&b.call_id)callIds.add(String(b.call_id));}
  const SB=window.SubwayBlocks,seen=new Map(),prev=blockCache.get(id)||new Map(),allItems=[];
  /* task and queue entries are state patches: keep each item's latest entry and fold a run of them into one list */
  /* permission, schedule and mail entries are state changes of one record: only its latest entry shows */
  const FOLD={task:"task_list",queue_item:"queue_list"},LATEST={permission:1,schedule:1,mail:1},latest=new Map();
  for(const ev of mEvents){const b=ev.block||{};if((FOLD[b.type]||LATEST[b.type])&&b.entity_id)latest.set(b.type+":"+b.entity_id,ev);}
  for(let ev of mEvents){let b=ev.block||{};if(b.visibility==="hidden"||b.type==="meta")continue;
    if(LATEST[b.type]&&b.entity_id&&latest.get(b.type+":"+b.entity_id)!==ev)continue;
    if(FOLD[b.type]){const ek=b.entity_id?b.type+":"+b.entity_id:"";if(ek&&latest.get(ek)!==ev)continue;
      const last=allItems[allItems.length-1];if(last&&last.fold===FOLD[b.type]){last.evs.push(ev);continue;}
      allItems.push({fold:FOLD[b.type],evs:[ev],ev,node:null,result:null,key:`fold:${ev.id||""}:${ev.seq||0}`});continue;}
    /* compaction boundary: the existing Compacted separator */
    if(b.type==="compact"){const key=`${ev.id||""}:${ev.seq||0}`;let node=prev.get(key)||null;
      if(!node){const at=typeof ev.ts==="number"?(ev.ts>1e12?ev.ts/1000:ev.ts):(Date.parse(ev.ts)/1000||Date.now()/1000);
        const d=document.createElement("div");d.innerHTML=cpHtml({kind:"compact",at});node=d.firstElementChild;}
      if(node){seen.set(key,node);allItems.push({ev,node,result:null,key});}continue;}
    /* long texts are stored as a blob reference {blob, preview}: show the full text once fetched */
    if(b.type==="text"&&b.text&&typeof b.text==="object"){const full=blobText(ev.thread||id,b.text,id);
      b={...b,text:full!=null?full:String(b.text.preview||""),_blobFull:full!=null};ev={...ev,block:b};}
    if(b.type==="thinking"&&SB&&SB.isEmptyThinking&&SB.isEmptyThinking(ev))continue;
    const r=b.type==="tool_call"&&b.call_id?resByCall.get(String(b.call_id)):null;
    if(b.type==="tool_result"&&b.call_id&&callIds.has(String(b.call_id)))continue;
    const key=`${ev.id||""}:${ev.seq||0}`;const cacheKey=key+`:${r?r.seq||0:""}`+(b._blobFull?":f":"");let node=prev.get(cacheKey)||null;
    if(!node){try{node=SB&&SB.renderBlock?window.SubwayBlocks.renderBlock(ev,{renderMarkdown:md,result:r||undefined}):null;}catch(_){}
      if(!node&&b.type==="text"){node=document.createElement("div");node.innerHTML=msgHtml({role:ev.role,text:String(b.text||"")});node=node.firstElementChild;}}
    if(node){seen.set(cacheKey,node);allItems.push({ev,node,result:r,key});}}
  for(const it of allItems){if(!it.fold)continue;const ck=it.key+":"+it.evs.map(e=>`${e.id||""}.${e.seq||0}`).join(",");let node=prev.get(ck)||null;
    const last=it.evs[it.evs.length-1];
    if(!node){try{node=SB&&SB.renderBlock?SB.renderBlock({id:it.key,seq:last.seq,ts:last.ts,thread:last.thread,block:{type:it.fold,items:it.evs.map(e=>e.block)}},{renderMarkdown:md}):null;}catch(_){}}
    it.node=node;if(node)seen.set(ck,node);}
  for(let i=allItems.length-1;i>=0;i--)if(allItems[i].fold&&!allItems[i].node)allItems.splice(i,1);
  blockCache.set(id,seen);
  const CV=window.SubwayChatView;if(!cvState.has(id))cvState.set(id,{});const cv=cvState.get(id);
  const curKeys=allItems.map(it=>it.key);
  /* render only the newest `window` visible events; window grows as older pages load */
  const windowed=allItems.slice(Math.max(0,allItems.length-rs.window));
  /* update already-rendered nodes in place when re-rendered (e.g. tool_result paired to a tool_call) */
  if(!rs.nodes)rs.nodes=new Map();
  for(const it of allItems){const old=rs.nodes.get(it.key);if(old&&old!==it.node&&old.parentNode){try{old.parentNode.replaceChild(it.node,old);}catch(_){}}rs.nodes.set(it.key,it.node);}
  /* append path: only new events after the last rendered seq -> no full rebuild, no innerHTML reset */
  const info=(rs.thread===id)?changeInfo(rs,curKeys):{append:null,noop:false};
  const addedKeys=info.append;
  const canAppend=Boolean(CV&&CV.append&&addedKeys&&rs.wrap===wrap&&wrap.parentNode);
  const noop=!canAppend&&rs.thread===id&&info.noop&&rs.wrap===wrap;
  const newItems=[];
  if(canAppend){const byKey=new Map(allItems.map(it=>[it.key,it]));for(const k of addedKeys)if(byKey.has(k))newItems.push(byKey.get(k));}
  if(canAppend&&newItems.length){
    for(const it of newItems)clearLiveForFinal(id,it.ev&&it.ev.id);
    CV.append(wrap,newItems,cv);
    rs.keys=curKeys.slice(rs.start,curKeys.length); /* contiguous rendered run; rs.start unchanged */
  }else if(noop){
    /* nothing rendered changed; no layout pass (in-place updates + live already applied) */
  }else{
    /* full layout only when older events were inserted or the thread changed */
    clearEl(wrap);rs.liveNodes.clear();rs.nodes.clear();
    const items=windowed;
    if(CV&&CV.layout){CV.layout(wrap,items,cv);}else for(const it of items)wrap.appendChild(it.node);
    const rendered=items.map(it=>it.key);
    rs.keys=rendered;rs.start=curKeys.length-rendered.length;if(rs.start<0)rs.start=0;
    rs.thread=id;
  }
  /* live partials ride separate nodes; prune orphans, render on delta without a layout pass */
  syncLivePartials(id,wrap,mPartials);renderPartials(id,wrap,mPartials);
  /* pending (optimistic) rendered in its own slot, never inside the manifest list */
  clearEl(shell.pend);shell.pend.innerHTML="";
  const reverted=(c&&c.d&&c.d.reverted)||(c&&c.reverted)||0;
  if(!mEvents.length&&!mPartials.length&&!p&&(!rs.keys.length))shell.note.innerHTML=`<p class="hp-chat-note">No messages in this chat yet.</p>`;
  else if(reverted>0){const u=cut&&!cut.sent?` · <button type="button" data-hp-undo style="background:none;border:0;padding:0;color:var(--accent);cursor:pointer;font:inherit">Undo</button>`:"";shell.note.innerHTML=`<p class="hp-chat-note" style="color:var(--muted)">${reverted} ${reverted===1?"message":"messages"} reverted${u}</p>`;}
  else if(shell.note.firstChild)clearEl(shell.note);
  if(p&&!p.folded&&!t.slice(-3).some(m=>m.role==="user"&&m.text.trim()===p.text.trim()))shell.pend.insertAdjacentHTML("beforeend",`<div class="hp-msg user pending">${esc(p.text)}</div>`);
  if(p)shell.pend.insertAdjacentHTML("beforeend",stepsHtml(p));
  if(!(canAppend&&newItems.length)){shell.ctxHost.innerHTML=ctxBarHtml(c.ctx,ctxNote[picked]);renderSplitSheet(id);} /* ctx/sheet untouched on live append */
  /* Load older */
  {const ob=shell.older;const hasOlder=!!ms.hasOlder;
   olderLoad.hasOlder=hasOlder;olderLoad.forId=id;ob.hidden=!hasOlder;ob.disabled=false;ob.textContent="Load older messages";
   if(olderObs){olderObs.disconnect();olderObs=null;}
   if(hasOlder){
     const minSeq=ms.minSeq;const H=window.SubwayHomePanel||{};const attach=H.attachOlderObserver;
     const onLoad=({before_seq})=>{if(olderLoad.inFlight)return;olderLoad.inFlight=true;olderLoad.forId=id;ob.disabled=true;ob.textContent="Loading…";rs.window+=MANIFEST_WINDOW;SC.loadOlderManifest(id,40).then(()=>{olderLoad.inFlight=false;if(picked===id)renderChat();});};
     if(typeof attach==="function"){olderObs=attach(chatEl,ob,onLoad,{minSeq,hasOlder:true,bottomThreshold:200,rootMargin:"300px 0px 0px 0px"});}
     else if(typeof IntersectionObserver!=="undefined"){const io=new IntersectionObserver(es=>{if(es.some(x=>x.isIntersecting)&&chatEl.scrollHeight-chatEl.scrollTop-chatEl.clientHeight>200&&!olderLoad.inFlight){io.disconnect();onLoad({before_seq:minSeq});}},{root:chatEl,rootMargin:"300px 0px 0px 0px"});io.observe(ob);olderObs={disconnect(){io.disconnect();},setHasOlder(v){if(!v)io.disconnect();},setInFlight(v){olderLoad.inFlight=!!v;}};}
   }else if(olderObs){olderObs.setHasOlder(false);}}
  const pin=near||p||chatEl.dataset.hpFor!==id;chatEl.dataset.hpFor=id;
  const place=()=>{chatEl.scrollTop=pin?chatEl.scrollHeight:chatEl.scrollHeight-fromBottom;};place();
  /* culled rows resolve their real height a frame later; place again so the view doesn't bounce */
  requestAnimationFrame(()=>{place();requestAnimationFrame(place);});}
/* Blob-backed texts (over the inline size cap): fetch once, cache by sha, repaint when ready. */
const blobTexts=new Map();
function blobText(thread,ref,id){const sha=ref&&ref.blob;if(!sha)return null;const got=blobTexts.get(sha);
  if(typeof got==="string")return got;if(got)return null;
  blobTexts.set(sha,fetch(`/api/manifest/blob?thread=${encodeURIComponent(thread)}&sha=${encodeURIComponent(sha)}`,{cache:"force-cache"})
    .then(r=>r.ok?r.text():null).then(t=>{if(t==null){blobTexts.delete(sha);return;}blobTexts.set(sha,t);repaint(id);}).catch(()=>blobTexts.delete(sha)));
  return null;}
let paintQ=0;/* live events coalesce into one redraw per frame (a burst used to redraw the whole chat twice per event) */
function panelHidden(){return hp.hidden||document.hidden;}
function repaint(id){if(picked===id&&sel.kind==="chat"&&!panelHidden()&&!paintQ)paintQ=requestAnimationFrame(()=>{paintQ=0;if(sel.kind==="chat"&&!panelHidden())renderChat();});}
/* Delivery steps follow the chat's state from chatcore. "Replied" waits for the run to stop,
   or, where a provider reports no run state, for the transcript to go quiet. */
const PEND_GIVEUP_MS=240000,PEND_QUIET_MS=2500;
function stepPend(id,s){const p=pend.get(id);if(!p||p.done||p.steps[0].status!=="done")return;
  const waitIdx=p.steps.length>3?Math.max(1,p.steps.length-2):1,replyIdx=p.steps.length>3?p.steps.length-1:2;
  const t=s.turns||[],L=s.live||{},want=p.text.trim();
  const i=t.map(m=>m.role==="user"&&String(m.text||"").trim()===want).lastIndexOf(true);
  const mine=i>=0||(L.user&&want.startsWith(String(L.user).trim().slice(0,60)));
  if(mine&&!p.seen){p.seen=true;p.steps[waitIdx].detail.push(`message is in the chat · ${secs(p)}s`);}
  (L.activity||[]).forEach(a=>{if(a&&!p.steps[waitIdx].detail.includes(a))p.steps[waitIdx].detail.push(a);});
  const la=lastA(t),answered=(i>=0&&t.slice(i+1).some(m=>m.role==="assistant"))||(la&&la!==p.baseLast&&(s.total||0)>p.baseTotal);
  const replying=answered||(L.running&&L.text&&String(L.text).trim());
  if(replying&&p.steps[waitIdx].status!=="done"){p.steps[waitIdx].status="done";p.steps[waitIdx].label="Agent is replying";p.steps[replyIdx].status="running";}
  clearTimeout(p.quiet);
  if(answered&&!L.running)p.quiet=setTimeout(()=>{if(p.done)return;clearTimeout(p.timer);p.steps[waitIdx].label="Agent replied";p.steps[replyIdx].status="done";p.done=true;repaint(id);
    setTimeout(()=>{p.folded=`Replied in ${(n=>n<60?n+"s":Math.floor(n/60)+"m"+(n%60?" "+n%60+"s":""))(secs(p))}`;repaint(id);},1200);},PEND_QUIET_MS);}
/* A send to a chat that isn't the open tab keeps its own subscription until the reply lands. */
function followPend(id){if(id===subId)return;const p=pend.get(id);if(!p||p.done||p.unsub)return;
  p.unsub=SC.subscribe(id,s=>{stepPend(id,s);repaint(id);if(p.done&&p.unsub){p.unsub();p.unsub=null;if(id!==subId)SC.close(id);}});fetchChat(id);}
document.addEventListener("composer:sending",e=>{const {chat:id,text,label}=e.detail||{};if(!id)return;const prev=pend.get(id);if(prev){clearTimeout(prev.timer);clearTimeout(prev.quiet);if(prev.unsub)prev.unsub();}
  const s=SC.get(id),t=s.turns||[];
  pend.set(id,{text:String(text||""),at:Date.now(),baseLast:lastA(t),baseTotal:s.total||0,steps:[
    {label:`Sending to ${label}`,status:"running",detail:[]},{label:"Waiting for the reply",status:"pending",detail:[]},{label:"Reply in the panel",status:"pending",detail:[]}]});repaint(id);});
document.addEventListener("composer:sent",async e=>{const {chat:id,method,provider:nextProv,handoff_stats:hs}=e.detail||{};
  if(method==="new"&&id){starting={id,until:Date.now()+60000,timer:0};picked=id;setLastPick(pprov,id);winN=20;chatOptOut=null;sel={kind:"chat"};chatsAt=0;
    chatEl.innerHTML=`<p class="hp-chat-note">Starting the session…</p>`;await loadChats(true).catch(()=>{});renderTabs();showBody();return;}
  const p=pend.get(id);if(!p)return;
  const srcProv=nextProv||pprov;
  if(hs&&Array.isArray(hs.stages)&&hs.stages.length){
    const modeTxt=hs.full?"Full conversation":`k=${hs.k} (Turns ${hs.slice_range?`${hs.slice_range[0]}..${hs.slice_range[1]}`:"tail"} of ${hs.total_turns||"?"})`;
    const tokTxt=`${hs.raw_tokens||0} → ${hs.normalized_tokens||0} tok (-${hs.reduction_pct||0}%)`;
    p.steps=[
      ...hs.stages.map(st=>typeof st==="string"?({label:st,status:"done",detail:[]}):({label:st.label||st.id||String(st),status:st.status==="error"?"error":"done",detail:st.detail?[st.detail]:[]})),
      {label:`Waiting for ${SRC[srcProv]||srcProv}`,status:"running",detail:[modeTxt,tokTxt,"watching live"]},
      {label:"Reply in the panel",status:"pending",detail:[]}
    ];
  }else{
    p.steps[0].status="done";p.steps[0].label="Delivered";p.steps[0].detail=[`via ${method||"live delivery"} · ${secs(p)}s`];
    p.steps[1].status="running";p.steps[1].detail=["watching live"];
  }
  const waitIdx=Math.max(1,p.steps.length-2);
  p.timer=setTimeout(()=>{if(p.done)return;clearTimeout(p.quiet);p.steps[waitIdx].status="error";p.steps[waitIdx].label="No reply after 4 minutes";p.steps[waitIdx].detail.push("the chat may be idle or waiting on a permission");p.done=true;repaint(id);},PEND_GIVEUP_MS);
  if(id===subId){SC.open(id,srcOf(id),{turns:winN});if(SC.openManifestWindow)SC.openManifestWindow(id).catch(()=>{});}else followPend(id);
  stepPend(id,SC.get(id));repaint(id);});
document.addEventListener("composer:send-failed",e=>{const {chat:id,error}=e.detail||{};const p=pend.get(id);if(!p)return;clearTimeout(p.timer);clearTimeout(p.quiet);
  p.steps[0].status="error";p.steps[0].label="Not delivered";p.steps[0].detail=[String(error||"unknown error")];p.done=true;repaint(id);});
/* The composer sends to the selected chat tab while one is showing. */
let chatOptOut=null;
function syncTarget(){const c=C();if(!c?.setChat||sel.kind==="new")return;
  const open=!hp.hidden&&sel.kind==="chat"&&picked&&picked!==chatOptOut;
  const ch=open?(chats.find(x=>x.id===picked)||{id:picked,source:pprov,srcLabel:SRC[pprov]||pprov,label:"this chat"}):null;
  const curProv = (SC.get(picked)?.conversation?.current_provider) || "";
  c.setChat(ch?{id:ch.id,source:ch.source,srcLabel:SRC[ch.source]||ch.source,label:(ch.aliases&&ch.aliases[0]&&"@"+String(ch.aliases[0]).replace(/^@/,""))||ch.tab_name||ch.title||ch.label||"this chat",...(curProv?{current:curProv,conv:true}:{})}:null);}
document.addEventListener("composer:chat-cleared",()=>{chatOptOut=picked;});
/* Principal swap: an explicit "Make principal" menu click makes a chat the principal of every live work thread.
   POST /api/composer/principal moves the thread's workers (reports follow), open permissions and leases,
   and briefs the new chat. */
let ini=(()=>{try{return JSON.parse(localStorage.getItem("hp-initiator")||"null");}catch(_){return null;}})();
const chatLabel=ch=>(ch.aliases&&ch.aliases[0]&&"@"+String(ch.aliases[0]).replace(/^@/,""))||cleanTitle(ch.tab_name)||cleanTitle(ch.title)||ch.id.slice(0,8);
async function liveRoots(){const r=await fetch("/api/status?view=next",{cache:"no-store"});const d=await r.json();
  const live=(d.workers||[]).filter(w=>!/^(completed|failed|stopped|rejected|cancelled|error)$/.test(String(w.status||"")));
  return[...new Set(live.map(w=>w.thread_root).filter(Boolean))];}
/* The open chat: one subscription and one live stream (chatcore), dropped when the panel hides or the tab changes. */
let subId="",unsub=null,unsubManifest=null;const savedD=new WeakSet();
function onChatState(id,s){if(s.d&&!savedD.has(s.d)){savedD.add(s.d);pcSave(id,s.d);}
  const cp=s.conversation&&s.conversation.current_provider;if(cp)C()?.followProvider?.(id,cp);stepPend(id,s);repaint(id);}
function bindChat(id){id=id||"";if(id===subId)return;if(unsub){unsub();unsub=null;}if(unsubManifest){unsubManifest();unsubManifest=null;}const old=subId;subId=id;
  if(old){if(SC.closeManifestStream)SC.closeManifestStream(old);cvState.delete(old);trimBlockCache(id);const p=pend.get(old);if(p&&!p.done)followPend(old);else SC.close(old);}
  if(id){unsub=SC.subscribe(id,s=>onChatState(id,s));fetchChat(id);
    if(SC.connectManifestStream)SC.connectManifestStream(id);
    if(SC.subscribeManifest)unsubManifest=SC.subscribeManifest(id,(payload)=>{
      const kind=payload&&payload.kind;
      if(kind==="delta"){
        /* events arriving while hidden accumulate; render once on show */
        if(panelHidden()||!chatEl||chatEl.hidden){const rs=renderState.get(id);if(rs)rs.hiddenDirty=true;return;}
        handleDelta(id,payload.event||{});return;
      }
      repaint(id); /* kind "event": append new events after the last rendered seq */
    });}}
document.addEventListener("subway:permission-answer",e=>{const d=e.detail||{};const rid=d.request_id||d.id;if(!rid)return;
  fetch("/api/answer_permission",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({request_id:rid,decision:d.decision})}).catch(()=>{});});
function showBody(){const body=hp.querySelector(".hp-body");renderChat();syncTarget();if(sel.kind!=="chat"||!picked)bindChat("");
  for(const p of pages){const on=sel.kind==="page"&&sel.r===p.r;
    if(on&&!p.frame){p.frame=document.createElement("iframe");p.frame.className="hp-frame";p.frame.title=pageLabel(p.r);p.frame.src=frameSrc(p.full);body.append(p.frame);}
    if(p.frame)p.frame.hidden=!on;}}
function renderTabs(){let list=withKids(visibleChats());
  if(sel.kind==="chat"&&picked&&!list.some(c=>c.id===picked)){const k=chats.find(c=>c.id===picked&&c.source===pprov);if(k&&chatInScope(k))list.unshift(k);else if(starting.id===picked&&Date.now()<starting.until){list.unshift({id:picked,source:pprov,title:"Starting…",project:""});}}
  const ptabs=pages.map(p=>{const on=sel.kind==="page"&&sel.r===p.r;return`<div class="hp-tab page" role="tab" tabindex="0" data-hp-page="${esc(p.r)}" aria-selected="${String(on)}">${pageIcon(p.r)}<span>${esc(pageLabel(p.r))}</span><button type="button" class="hp-tx" data-hp-close="${esc(p.r)}" aria-label="Close ${esc(pageLabel(p.r))}">${XS}</button></div>`;}).join("");
  const scope=getScope(pprov);const cap=coverage[pprov];const scopeLabel=scope.mode==="project"?"This project":scope.mode==="folder"?(scope.folder||"Folder"):scope.mode==="open"?"Open windows":"All chats";
  const head=`<button type="button" class="hp-scope" data-hp-scope title="Load scope: ${esc(scopeLabel)}">Load: ${esc(scopeLabel)}</button>`;
  if(!list.length){tabsEl.innerHTML=ptabs+head+(sel.kind==="new"?`<button type="button" class="hp-tab" role="tab" aria-selected="true" data-hp-newtab><span>New ${esc(SRC[pprov]||pprov)} chat</span></button>`:"")+`<span class="hp-tabs-empty">${chatsAt?`No ${esc(SRC[pprov]||pprov)} chats.`:"Loading chats…"}</span>`;tabsEl.querySelector('[aria-selected="true"]')?.scrollIntoView({block:"nearest",inline:"nearest"});return;}
  if(sel.kind!=="new"&&!list.some(c=>c.id===picked)){const lp=lastPick(pprov);picked=(lp&&list.some(c=>c.id===lp))?lp:list[0].id;winN=20;if(!hp.hidden)queueMicrotask(showBody);}
  tabsEl.innerHTML=ptabs+head+(sel.kind==="new"?`<button type="button" class="hp-tab" role="tab" aria-selected="true" data-hp-newtab><span>New ${esc(SRC[pprov]||pprov)} chat</span></button>`:"")+list.map(c=>{const m=chatMeta(c),n=chatTitle(c),on=sel.kind==="chat"&&c.id===picked,kid=!!kidParent(c.id);
    const badge=cap==="none"?`<span class="hp-badge" title="Can't be principal">!</span>`:cap==="spool"?`<span class="hp-badge" title="Spool delivery">~</span>`:"";
    return`<button type="button" class="hp-tab${c.open?" live":""}${kid?" kid":""}" role="tab" data-hp-tab="${esc(c.id)}" aria-selected="${String(on)}" aria-label="${esc(kid?"Child thread: "+n:n)}" data-hp-chat="${esc(c.id)}">${kid?BRANCH:BUBBLE}${m.pinned?`<span class="hp-pin" aria-label="Pinned">${PIN}</span>`:""}${badge}${linkBadges(c.id)}<span>${esc(n.slice(0,80))}</span><button type="button" class="hp-tmore" data-hp-more="${esc(c.id)}" title="More actions" aria-label="More actions">${DOTS}</button><button type="button" class="hp-tx" data-hp-closechat="${esc(c.id)}" title="Close tab" aria-label="Close tab">${XS}</button></button>`;}).join("");
  tabsEl.querySelector('[aria-selected="true"]')?.scrollIntoView({block:"nearest",inline:"nearest"});}

function renderStrip(){const list=srcs();if(list.length&&!list.some(p=>p.id===pprov))pprov=list[0].id;
  stripEl.innerHTML=list.map(p=>`<button type="button" class="hp-prov" data-hp-prov="${esc(p.id)}" aria-pressed="${String(p.id===pprov)}" title="${esc(p.label)} · ${p.n} chats">${esc(p.label)}<em>${p.n}</em></button>`).join("")+clipHtml();
  if(!trayEl.hidden)renderTray();}
/* Child threads: the paper clip shows while the open chat has child threads; the tray is its agent map. */
const trayEl=hp.querySelector("#hp-tray");
const CLIP_SVG='<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M8 7v9a4 4 0 0 0 8 0V6a2.5 2.5 0 0 0-5 0v9.5a1 1 0 0 0 2 0V7"/></svg>';
const CHEV_SVG='<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m18 15-6-6-6 6"/></svg>';
const X_SVG='<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M18 6 6 18M6 6l12 12"/></svg>';
let trayTick=0;
function curChat(){return sel.kind==="chat"&&picked?chats.find(c=>c.id===picked)||null:null;}
function kidsOf(c){return c&&Array.isArray(c.child_threads)?c.child_threads:[];}
function bgOf(c){return(c&&Array.isArray(c.workers)?c.workers:[]).filter(w=>["running","starting","pending","claimed","launching"].includes(String(w.status||"")));}
function clipHtml(){const k=kidsOf(curChat());if(!k.length){if(!trayEl.hidden)closeTray();return"";}const live=k.some(x=>x.status==="running");
  return `<button type="button" class="hp-clip" data-hp-clip aria-haspopup="dialog" aria-controls="hp-tray" aria-expanded="${String(!trayEl.hidden)}" title="Child threads">${CLIP_SVG}<span>Threads</span><em>${k.length}</em>${live?"<i aria-hidden=\"true\"></i>":""}</button>`;}
function ago(t){const s=Math.max(0,Math.round(Date.now()/1000-Number(t||0)));return s<60?s+"s":s<3600?Math.floor(s/60)+"m "+(s%60)+"s":Math.floor(s/3600)+"h "+Math.floor(s%3600/60)+"m";}
function ktok(n){n=Number(n||0);return n>=1000?(n/1000).toFixed(1)+"k":String(n);}
function provName(p){return SRC[p]||(p?p[0].toUpperCase()+p.slice(1):"");}
function kidLine(k){const run=k.status==="running",bits=[];if(run&&k.started)bits.push(`<span data-hp-ago="${esc(k.started)}">${ago(k.started)}</span>`);else bits.push(esc(k.status||"idle"));
  if(k.tokens)bits.push(ktok(k.tokens)+" tokens");else if(k.model||k.provider)bits.push(esc(k.model||provName(k.provider)));return bits.join(" · ");}
function renderTray(){const c=curChat(),k=kidsOf(c);if(!c||!k.length){closeTray();return;}
  const bg=bgOf(c),first=k[0],run=k.filter(x=>x.status==="running").length;
  const parentSub=[c.model||provName(c.source),c.tokens?ktok(c.tokens)+" tokens in context":""].filter(Boolean).map(esc).join(" · ");
  const kids=k.map(x=>`<button type="button" class="hp-node" data-hp-child="${esc(x.thread_id)}" title="Switch to ${esc(x.name)}"><i class="${x.status==="running"?"on":""}" aria-hidden="true"></i><div><b>${esc(x.name)}</b><small>${kidLine(x)}</small></div></button>`).join("");
  const bgs=bg.map(w=>`<div class="hp-node"><i class="on" aria-hidden="true"></i><div><b>${esc(w.summary||w.role||w.id)}</b><small>worker · ${w.created_at?`<span data-hp-ago="${esc(w.created_at)}">${ago(w.created_at)}</span>`:esc(w.status)}</small></div></div>`).join("");
  trayEl.innerHTML=`<div class="hp-tray-grip" data-hp-tray-grip aria-hidden="true"><span></span></div>
  <div class="hp-tray-top"><div class="hp-tray-head"><div><h3>Thread map</h3><p>${k.length} child thread${k.length===1?"":"s"}${run?` · ${run} running`:""} · click one to open it</p></div>
  <button type="button" class="hp-tray-x" data-hp-tray-close aria-label="Close thread map">${X_SVG}</button></div>
  <button type="button" class="hp-tray-go" data-hp-child="${esc(first.thread_id)}"><span>Open ${esc(first.name)}</span></button>
  <button type="button" class="hp-tray-more" data-hp-tray-more aria-expanded="${String(trayEl.dataset.snap==="full")}">${trayEl.dataset.snap==="full"?"Hide map":"Show map"}${CHEV_SVG}</button></div>
  <div class="hp-tray-body"><div class="hp-tray-in"${trayEl.dataset.snap==="full"?"":" inert"}>
  <div class="hp-tray-sec"><p class="hp-tray-cap">${k.length+1} threads · click one to open it beside this chat</p>
  <div class="hp-map"><div class="hp-node"><i class="on" aria-hidden="true"></i><div><b>${esc(chatTitle(c))}</b><small>${parentSub}</small></div></div>
  <div class="hp-map-link" aria-hidden="true"></div><div class="hp-map-kids">${kids}</div></div></div>
  ${bg.length?`<div class="hp-tray-sec"><p class="hp-tray-cap">${bg.length} background task${bg.length===1?"":"s"}</p><div class="hp-bg">${bgs}</div></div>`:""}
  </div></div>`;
  fitLinks();}
function fitLinks(){const kidsEl=trayEl.querySelector(".hp-map-kids"),link=trayEl.querySelector(".hp-map-link");if(!kidsEl||!link)return;const n=kidsEl.children;if(n.length<2){link.style.setProperty("--hp-l-top","50%");link.style.setProperty("--hp-l-bot","50%");return;}
  const box=kidsEl.getBoundingClientRect(),a=n[0].getBoundingClientRect(),b=n[n.length-1].getBoundingClientRect();if(!box.height)return;
  link.style.setProperty("--hp-l-top",(a.top+a.height/2-box.top)+"px");link.style.setProperty("--hp-l-bot",(box.bottom-(b.top+b.height/2))+"px");}
function tickAgo(){for(const el of trayEl.querySelectorAll("[data-hp-ago]"))el.textContent=ago(el.dataset.hpAgo);}
function openTray(){if(!kidsOf(curChat()).length)return;trayEl.dataset.snap="peek";renderTray();trayEl.hidden=false;trayEl.classList.add("enter");
  requestAnimationFrame(()=>requestAnimationFrame(()=>trayEl.classList.remove("enter")));clearInterval(trayTick);trayTick=setInterval(tickAgo,1000);
  stripEl.querySelector("[data-hp-clip]")?.setAttribute("aria-expanded","true");trayEl.querySelector(".hp-tray-go")?.focus({preventScroll:true});}
function closeTray(){if(trayEl.hidden)return;clearInterval(trayTick);trayTick=0;const fin=()=>{trayEl.hidden=true;trayEl.innerHTML="";trayEl.removeEventListener("transitionend",fin);};
  stripEl.querySelector("[data-hp-clip]")?.setAttribute("aria-expanded","false");
  if(matchMedia("(prefers-reduced-motion: reduce)").matches){fin();return;}trayEl.classList.add("enter");trayEl.addEventListener("transitionend",fin);setTimeout(fin,400);}
function setSnap(full){trayEl.dataset.snap=full?"full":"peek";const m=trayEl.querySelector("[data-hp-tray-more]");if(m){m.setAttribute("aria-expanded",String(full));m.firstChild.textContent=full?"Hide map":"Show map";}
  trayEl.querySelector(".hp-tray-in")?.toggleAttribute("inert",!full);if(full)requestAnimationFrame(fitLinks);}
function switchToChild(tid){const c=curChat(),k=kidsOf(c).find(x=>x.thread_id===tid);if(!c||!k)return;const id=k.conversation||k.thread_id;
  const real=chats.find(x=>x.id===id),src=real?real.source:(k.provider&&k.provider!=="auto"?k.provider:c.source);
  const list=kidTabs[c.id]||(kidTabs[c.id]=[]);if(!list.some(r=>r.id===id))list.push({id,source:src,title:k.name,thread_id:k.thread_id});saveKids();
  picked=id;setLastPick(pprov,id);winN=20;chatOptOut=null;sel={kind:"chat"};closeTray();renderStrip();renderTabs();showBody();}
/* Child tabs: a child opened from the tray sits right after its parent's tab, in the parent's strip, until closed. */
function saveKids(){try{localStorage.setItem("hp-kids",JSON.stringify(kidTabs));}catch(_){}}
function kidParent(id){for(const p in kidTabs)if((kidTabs[p]||[]).some(r=>r.id===id))return p;return"";}
function withKids(list){return orderForkTabs(list,kidTabs,chats);}
function closeKid(id){const p=kidParent(id);if(!p)return false;kidTabs[p]=kidTabs[p].filter(r=>r.id!==id);if(!kidTabs[p].length)delete kidTabs[p];saveKids();
  chats=chats.filter(x=>!(x.kidstub&&x.id===id));if(picked===id){picked=p;setLastPick(pprov,p);winN=20;}renderStrip();renderTabs();showBody();return true;}
trayEl.addEventListener("click",e=>{const ch=e.target.closest("[data-hp-child]");if(ch){e.stopPropagation();switchToChild(ch.dataset.hpChild);return;}
  if(e.target.closest("[data-hp-tray-close]")){e.stopPropagation();closeTray();stripEl.querySelector("[data-hp-clip]")?.focus();return;}
  if(e.target.closest("[data-hp-tray-more]")){e.stopPropagation();setSnap(trayEl.dataset.snap!=="full");}});
trayEl.addEventListener("keydown",e=>{if(e.key==="Escape"){e.stopPropagation();closeTray();stripEl.querySelector("[data-hp-clip]")?.focus();}});
/* drag the grip like the drawer: up opens the map, down folds it, a long pull down closes */
(()=>{let y0=0,dy=0,on=false;trayEl.addEventListener("pointerdown",e=>{if(!e.target.closest("[data-hp-tray-grip]"))return;on=true;y0=e.clientY;dy=0;trayEl.classList.add("dragging");e.target.setPointerCapture?.(e.pointerId);});
  trayEl.addEventListener("pointermove",e=>{if(!on)return;dy=e.clientY-y0;trayEl.style.transform=dy>0?`translateY(${dy}px)`:"";});
  const end=()=>{if(!on)return;on=false;trayEl.classList.remove("dragging");trayEl.style.transform="";const full=trayEl.dataset.snap==="full";
    if(dy<-30)setSnap(true);else if(dy>140||(dy>40&&!full))closeTray();else if(dy>40)setSnap(false);};
  trayEl.addEventListener("pointerup",end);trayEl.addEventListener("pointercancel",end);})();
document.addEventListener("pointerdown",e=>{if(trayEl.hidden||trayEl.contains(e.target)||e.target.closest("[data-hp-clip]"))return;closeTray();});

function openScopeMenu(anchor){hideHover();const s=getScope(pprov),provChats=chats.filter(c=>c.source===pprov);
  const folders=[...new Set(provChats.map(c=>String(c.project||"").trim()).filter(Boolean))].map(f=>({f,n:provChats.filter(c=>String(c.project||"")===f).length})).sort((a,b)=>b.n-a.n||a.f.localeCompare(b.f));
  const item=(label,val,desc)=>{const on=s.mode===val.mode&&(!val.folder||s.folder===val.folder);return`<button type="button" data-hp-scope-set='${esc(JSON.stringify(val))}'>${on?"✓ ":""}${esc(label)}${desc?` <span style="color:var(--muted)">(${esc(desc)})</span>`:""}</button>`;};
  let html=(windowFolder?item("This window ("+(windowFolder.split(/[\\/]/).filter(Boolean).pop()||windowFolder)+")",{mode:"folder",folder:windowFolder},"this window"):"")+item("This project",{mode:"project"},hudProject?hudProject.split("/").slice(-2).join("/"):"HUD project")+item("Open windows",{mode:"open"})+item("All chats",{mode:"all"});
  if(folders.length){html+=`<div class="hp-sep"></div>`;folders.slice(0,12).forEach(x=>{html+=item(x.f.split("/").slice(-2).join("/")||x.f,{mode:"folder",folder:x.f},String(x.n));});}
  menuEl.innerHTML=html;menuEl.hidden=false;const r=anchor.getBoundingClientRect();menuEl.style.left=Math.min(r.left,innerWidth-260)+"px";menuEl.style.top=Math.min(r.bottom+6,innerHeight-300)+"px";}

/* A folder scope holds the chat's project label, which some providers set to a bare name (Antigravity: the workspace name).
   New chats need a real path, so resolve it from a chat in that scope; with none, the "in folder" option is not offered. */
const isAbsDir=p=>/^(\/|[A-Za-z]:[\\/]|\\\\)/.test(p);
function chatDir(c){const raw=c.project_dir||(Array.isArray(c._project_path)?c._project_path[0]:c._project_path)||c.cwd||c.project||"";
  let p=String(raw||"");if(p.startsWith("file://")){try{p=decodeURIComponent(p.slice(7));}catch(_){p=p.slice(7);}}return isAbsDir(p)?p:"";}
function scopeDir(sc){if(sc.mode!=="folder"||!sc.folder){const c=hudProject?null:chats.find(x=>x.source===pprov&&chatInScope(x)&&chatDir(x));return hudProject||(c?chatDir(c):"");}if(isAbsDir(sc.folder))return sc.folder;
  const c=chats.find(x=>x.source===pprov&&String(x.project||"")===sc.folder&&chatDir(x))||chats.find(x=>x.source===pprov&&chatInScope(x)&&chatDir(x));return c?chatDir(c):(hudProject||"");}
function openPicker(anchor){hideHover();const closed=closedFor(pprov);const archived=chats.filter(c=>c.source===pprov&&chatMeta(c).archived);
  const label=SRC[pprov]||pprov;
  const sc=getScope(pprov),dir=scopeDir(sc),base=dir.split(/[\\/]/).filter(Boolean).pop()||"";
  let html=(dir?`<button type="button" data-hp-newchat data-dir="${esc(dir)}" title="${esc(dir)}">New ${esc(label)} chat in ${esc(base)}</button>`:"")+`<button type="button" data-hp-newchat data-dir="">New ${esc(label)} chat · no folder</button><div class="hp-sep"></div><div style="padding:6px 10px;font-size:12px;color:var(--muted)">Closed / hidden (${esc(pprov)})</div>`;
  if(closed.length) closed.slice().reverse().forEach(x=>{html+=`<button type="button" data-hp-unclose="${esc(x.id)}">${esc(x.title||x.id)}</button>`;}); else html+=`<div style="padding:6px 10px;font-size:13px">No closed tabs.</div>`;
  html+=`<div class="hp-sep"></div><button type="button" data-hp-toggle-archived">${showArchived?"Hide archived":"Show archived"}</button>`;
  if(showArchived&&archived.length){html+=`<div class="hp-sep"></div><div style="padding:6px 10px;font-size:12px;color:var(--muted)">Archived</div>`;archived.slice(0,20).forEach(c=>{html+=`<button type="button" data-hp-unarchive="${esc(c.id)}">${esc(chatTitle(c))}</button>`;});}
  menuEl.innerHTML=html;menuEl.hidden=false;const r=anchor.getBoundingClientRect();menuEl.style.left=Math.min(r.left,innerWidth-260)+"px";menuEl.style.top=Math.min(r.bottom+6,innerHeight-320)+"px";}

function openTabMenu(c,x,y){hideHover();const m=chatMeta(c),pinned=!!m.pinned,unread=(m.tags||[]).includes("unread");
  menuEl.innerHTML=`<button type="button" data-act="rename">Rename</button><button type="button" data-act="pin">${pinned?"Unpin":"Pin"}</button><button type="button" data-act="unread">${unread?"Mark read":"Mark unread"}</button><button type="button" data-act="settle">${m.settled?"Unsettle":"Settle"}</button><button type="button" data-act="snooze">Snooze 1h</button><button type="button" data-act="initiator">Make principal</button><div class="hp-sep"></div><button type="button" data-act="copy-id">Copy chat ID</button><button type="button" data-act="copy-path">Copy path</button><div class="hp-sep"></div><button type="button" data-act="open-tab">Open in new tab</button><button type="button" data-act="close-tab">Close tab</button><div class="hp-sep"></div><button type="button" data-act="archive">Archive</button><button type="button" data-act="delete">Remove from Subway</button><button type="button" class="danger" data-act="delete-permanent">Delete from ${esc(SRC[c.source]||c.source||"provider")}</button>`;
  menuEl.hidden=false;menuEl.style.left=Math.min(x,innerWidth-240)+"px";menuEl.style.top=Math.min(y,innerHeight-360)+"px";
  menuEl.onclick=async ev=>{const b=ev.target.closest("button");if(!b)return;const act=b.dataset.act;hideMenu();
    try{
      if(act==="rename"){const t=await hpAsk("Rename chat","Name",chatTitle(c)); if(t!=null&&t.trim()){await postAction(c.id,"rename",t); await loadChats(true); renderStrip(); renderTabs(); showBody();}}
      else if(act==="pin"){await postAction(c.id,"pin",pinned?"off":"on"); await loadChats(true); renderStrip(); renderTabs(); showBody();}
      else if(act==="unread"){await postAction(c.id,"tag",unread?{remove:"unread"}:{add:"unread"}); await loadChats(true); renderStrip(); renderTabs(); showBody();}
      else if(act==="settle"){await postAction(c.id,"settle",m.settled?"off":"on"); await loadChats(true); renderStrip(); renderTabs(); showBody();}
      else if(act==="snooze"){await postAction(c.id,"snooze",3600); await loadChats(true); renderStrip(); renderTabs(); showBody();}
      else if(act==="initiator"){await handOver(c);}
      else if(act==="copy-id"){await navigator.clipboard?.writeText(String(c.id||"")); window.toast?.("Copied chat ID");}
      else if(act==="copy-path"){await navigator.clipboard?.writeText(String(c.path||c.project||c.project_dir||c.id||"")); window.toast?.("Copied path");}
      else if(act==="open-tab"){openInNewTab(c);}
      else if(act==="close-tab"){if(!closeKid(c.id))closeTab(c);}
      else if(act==="archive"){await postAction(c.id,"archive","on"); await loadChats(true); renderStrip(); renderTabs(); showBody();}
      else if(act==="delete"){const src=SRC[c.source]||c.source||"provider"; if(await hpConfirm("Remove chat",`Remove from Subway? The chat stays in ${src} and can be recalled.`,"Remove")){await postAction(c.id,"delete","on"); await postAction(c.id,"archive","on"); await loadChats(true); renderStrip(); renderTabs(); showBody();}}
      else if(act==="delete-permanent"){const src=SRC[c.source]||c.source||"provider"; if(await hpConfirm("Delete permanently",`Permanently delete this chat from ${src} AND Subway? This deletes the session on disk and cannot be undone.`,"Delete",true)){await postAction(c.id,"delete_permanent","on"); await loadChats(true); renderStrip(); renderTabs(); showBody();}}
    }catch(e){window.toast?.error?.(String(e.message||e));}
  };
}

tabsEl.addEventListener("click",e=>{const j=e.target.closest('[data-hp-jump]'); if(j){e.stopPropagation();e.preventDefault();const jp=j.dataset.hpJprov; if(jp&&jp!==pprov){pprov=jp;try{localStorage.setItem("hp-prov",pprov);}catch(_){}}picked=j.dataset.hpJump;chatOptOut=null;sel={kind:"chat"};renderStrip();renderTabs();showBody();return;}
  const un=e.target.closest('[data-hp-unclose]'); // not in tabs but safety
  const scopeBtn=e.target.closest('[data-hp-scope]'); if(scopeBtn){e.stopPropagation(); openScopeMenu(scopeBtn); return;}
  const more=e.target.closest('[data-hp-more]'); if(more){e.stopPropagation(); const c=chats.find(x=>x.id===more.dataset.hpMore); if(c) openTabMenu(c, e.clientX, e.clientY); return;}
  const xc=e.target.closest('[data-hp-closechat]'); if(xc){e.stopPropagation(); if(closeKid(xc.dataset.hpClosechat)) return; const c=chats.find(x=>x.id===xc.dataset.hpClosechat); if(c) closeTab(c); return;}
  const x=e.target.closest("[data-hp-close]");if(x){e.stopPropagation();closePage(x.dataset.hpClose);return;}
  const pg=e.target.closest("[data-hp-page]");if(pg){sel={kind:"page",r:pg.dataset.hpPage};renderTabs();showBody();return;}
  const b=e.target.closest("[data-hp-tab]");if(!b)return;picked=b.dataset.hpTab;setLastPick(pprov,picked);winN=20;chatOptOut=null;sel={kind:"chat"};renderTabs();showBody();});
function sayCtx(cid,m){ctxNote[cid]=m;const st=chatEl.querySelector(".hp-ctx-status");if(st)st.textContent=m;else chatEl.insertAdjacentHTML("afterbegin",`<p class="hp-ctx-status" role="status" aria-live="polite">${esc(m)}</p>`);}
function renderSplitSheet(cid){
  const cur=chatEl.querySelector(".hp-split-sheet");if(cur)cur.remove();
  const btn=chatEl.querySelector("[data-hp-split]");
  const isOpen=Boolean(cid&&splitState[cid]&&splitState[cid].open);
  if(btn)btn.setAttribute("aria-expanded",String(isOpen));
  if(!isOpen)return;
  const bar=chatEl.querySelector(".hp-ctxbar");
  const html=splitSheetHtml(cid);
  if(bar&&html)bar.insertAdjacentHTML("afterend",html);
}
hp.addEventListener("click",async e=>{const cp=e.target.closest("[data-cv-copy]");if(cp){e.stopPropagation();const pre=cp.closest(".cv-code,.cv-term")?.querySelector("pre");if(pre)navigator.clipboard?.writeText(pre.innerText).then(()=>{cp.textContent="Copied";setTimeout(()=>cp.textContent="Copy",1200);});return;}const sh=e.target.closest("[data-hp-sheet]");if(sh){e.stopPropagation();const k=sh.dataset.hpSheet;activeSheet=activeSheet===k?"":k;renderTransit();return;}const at=e.target.closest("[data-hp-atlas]");if(at){e.stopPropagation();if(picked)openPage("threads/"+encodeURIComponent(picked));return;}const mm=e.target.closest("[data-hp-mmenu]");if(mm){e.stopPropagation();hideHover();const tid=mm.dataset.hpMmenu||(mm.dataset.seq?"seq:"+mm.dataset.seq:"");if(!tid)return;const cur=chats.find(x=>x.id===picked),prov=cur&&cur.source||pprov;const ft=await loadForkTargets(),can=p=>!ft||!!(ft[p]&&ft[p].launch);let h=`<button type="button" data-hp-cut="${esc(tid)}">Revert to here</button>`;if(can(prov))h+=`<button type="button" data-hp-fork="${esc(tid)}" data-prov="${esc(prov)}">Fork here</button>`;for(const s of srcs())if(s.id!==prov&&can(s.id))h+=`<button type="button" data-hp-fork="${esc(tid)}" data-prov="${esc(s.id)}">Fork to ${esc(s.label)}</button>`;menuEl.innerHTML=h;menuEl.hidden=false;const r=mm.getBoundingClientRect();menuEl.style.left=Math.min(r.left,innerWidth-260)+"px";menuEl.style.top=Math.min(r.bottom+6,innerHeight-300)+"px";return;}const cb=e.target.closest("[data-hp-compact]");if(cb){e.stopPropagation();const btn=cb,cid=picked;btn.disabled=true;btn.textContent="Compacting…";sayCtx(cid,"Compacting…");try{const res=await SC.compact(cid),d=res.data||{};if(res.ok)sayCtx(cid,`Compaction requested (${d.command||d.method||""}) · the agent will summarise and continue`);else sayCtx(cid,res.error);}catch(err){sayCtx(cid,String(err.message||err));}finally{btn.disabled=false;btn.textContent="Compact";}return;}const sb=e.target.closest("[data-hp-split]");if(sb){e.stopPropagation();const btn=sb,cid=picked;if(splitState[cid]&&splitState[cid].open){splitState[cid].open=false;renderSplitSheet(cid);return;}btn.disabled=true;btn.textContent="Checking…";try{const res=await SC.splitPlan(cid,true),d=res.data||{};if(!res.ok){sayCtx(cid,res.error||"Could not check split plan");return;}if(!d.split_needed){splitState[cid]={open:false,plan:d};renderSplitSheet(cid);sayCtx(cid,"One topic in this chat: nothing to split.");return;}splitState[cid]={open:true,plan:d};renderSplitSheet(cid);chatEl.querySelector(".hp-split-sheet")?.focus();}catch(err){sayCtx(cid,String(err.message||err));}finally{btn.disabled=false;btn.textContent="Split";}return;}const sc=e.target.closest("[data-hp-split-close]");if(sc){e.stopPropagation();if(picked&&splitState[picked]){splitState[picked].open=false;renderSplitSheet(picked);chatEl.querySelector("[data-hp-split]")?.focus();}return;}const stLink=e.target.closest("[data-hp-split-thread]");if(stLink){e.stopPropagation();const tid=stLink.dataset.hpSplitThread;if(tid)openPage("threads/"+encodeURIComponent(tid));return;}const actBtn=e.target.closest("[data-hp-split-act]");if(actBtn){e.stopPropagation();const act=actBtn.dataset.hpSplitAct,cid=picked,sheet=chatEl.querySelector(".hp-split-sheet");const ids=sheet?[...sheet.querySelectorAll('input[data-hp-split-id]:checked')].map(el=>el.dataset.hpSplitId).filter(Boolean):[];if(!ids.length){sayCtx(cid,"Select at least one proposed topic.");return;}const btns=sheet?[...sheet.querySelectorAll(".hp-split-btn")]:[];for(const b of btns)b.disabled=true;try{const res=await SC.split(cid,act,ids);if(!res.ok){sayCtx(cid,res.error||"Split failed");return;}const d=res.data||{};splitState[cid]={open:true,plan:d};renderSplitSheet(cid);sayCtx(cid,splitResultText(d,act,ids.length));}catch(err){sayCtx(cid,String(err.message||err));}finally{for(const b of btns)b.disabled=false;}return;}const ob=e.target.closest("[data-hp-older]");if(ob){e.stopPropagation();if(olderLoad.inFlight)return;olderLoad.inFlight=true;olderLoad.forId=picked;ob.disabled=true;ob.textContent="Loading…";winN+=20;fetchChat(picked,winN);return;}const p=e.target.closest("[data-hp-pick]");if(p){e.stopPropagation();picked=p.dataset.hpPick;setLastPick(pprov,picked);winN=20;chatOptOut=null;sel={kind:"chat"};renderTabs();showBody();return;}const undo=e.target.closest("[data-hp-undo]");if(undo){e.stopPropagation();try{const id=picked,res=await SC.uncut(id);if(!res.ok){chatEl.insertAdjacentHTML("beforeend",`<p class="hp-chat-note">${esc(res.error)}</p>`);return;}SC.refresh(id);}catch(err){chatEl.insertAdjacentHTML("beforeend",`<p class="hp-chat-note">${esc(String(err.message||err))}</p>`);}return;}if(e.target.closest("[data-hp-emptynew]")){e.stopPropagation();hp.querySelector("[data-hp-new]")?.click();}});
tabsEl.addEventListener("contextmenu",e=>{const b=e.target.closest("[data-hp-tab]"); if(!b) return; e.preventDefault(); const c=chats.find(x=>x.id===b.dataset.hpTab); if(c) openTabMenu(c,e.clientX,e.clientY);});
tabsEl.addEventListener("pointerover",e=>{const b=e.target.closest("[data-hp-tab]"); if(!b){hideHover();return;} const c=chats.find(x=>x.id===b.dataset.hpTab); if(c) showHover(e,c);});
tabsEl.addEventListener("pointerout",e=>{if(!e.relatedTarget||!e.relatedTarget.closest?.("[data-hp-tab]"))hideHover();});
tabsEl.addEventListener("mouseleave",hideHover);
tabsEl.addEventListener("pointerleave",hideHover);
tabsEl.addEventListener("scroll",hideHover,{passive:true});
addEventListener("blur",hideHover);
document.addEventListener("mouseleave",hideHover);
tabsEl.addEventListener("keydown",e=>{const pg=e.target.closest("[data-hp-page]");if(pg&&e.target===pg&&(e.key==="Enter"||e.key===" ")){e.preventDefault();pg.click();}
  const b=e.target.closest("[data-hp-tab]"); if(!b) return; if(e.key==="ArrowRight"||e.key==="ArrowLeft"){const tabs=[...tabsEl.querySelectorAll('.hp-tab[role="tab"][data-hp-tab]')];const i=tabs.indexOf(b);const n=tabs[e.key==="ArrowRight"?i+1:i-1]; if(n){e.preventDefault(); n.focus(); n.click();}} if(e.key==="Escape"){hideMenu(); hideHover();}});
document.addEventListener("click",e=>{if(menuEl.hidden)return; if(e.target.closest('.hp-menu')||e.target.closest('[data-hp-more]')||e.target.closest('[data-hp-scope]')||e.target.closest('[data-hp-new]'))return; hideMenu();});
document.addEventListener("keydown",e=>{if(e.key==="Escape"){hideMenu(); hideHover();if(picked&&splitState[picked]&&splitState[picked].open){splitState[picked].open=false;renderSplitSheet(picked);chatEl.querySelector("[data-hp-split]")?.focus();}}});
hp.addEventListener("click",async e=>{const u=e.target.closest("[data-hp-undo]");if(!u)return;e.stopPropagation();u.disabled=true;const res=await SC.uncut(picked).catch(err=>({ok:false,error:String(err&&err.message||err)}));if(!res||!res.ok){u.disabled=false;const T=window.toast;if(T&&T.error)T.error("Undo failed: "+((res&&res.error)||"no reply"));}});
menuEl.addEventListener("click",async e=>{const b=e.target.closest('button'); if(!b) return; if(b.dataset.hpCut!=null||b.dataset.hpFork!=null){hideMenu();const fork=b.dataset.hpFork!=null,tid=fork?b.dataset.hpFork:b.dataset.hpCut,id=picked;
   const srcChat=chats.find(c=>c.id===id),sourceTitle=srcChat?chatTitle(srcChat):"";
  /* A toast, not a line in the chat: a live chat re-renders its body and wiped the old notes, so a refused fork looked like nothing happened. */
  const note=(t,kind)=>{const T=window.toast;if(T&&kind&&typeof T[kind]==="function")T[kind](t);else if(typeof T==="function")T(t);else chatEl.insertAdjacentHTML("beforeend",`<p class="hp-chat-note">${esc(t)}</p>`);};
  if(forking){note("A fork or revert is already running…");return;}
  if(!fork&&!await hpConfirm("Revert to here","Messages after this point are hidden. Code changes stay; use Landing to roll back files.","Revert"))return;
  let text="";if(fork){const to=SRC[b.dataset.prov]||b.dataset.prov||"";const v=await hpAsk(to?`Fork to ${to}`:"Fork here","First message for the fork (optional)","Continue from here.");if(v===null)return;text=v.trim()||"Continue from here.";note("Forking… starting a new session");}
  forking=true;let res;try{
    let at=null;
    if(tid.startsWith("seq:")){
      const n=Number(tid.slice(4));
      const ms=SC.getManifestState(id);
      const ev=ms&&ms.eventsBySeq?(ms.eventsBySeq.get(n)||ms.eventsBySeq.get(String(n))||null):null;
      if(!ev||!ev.block){note("That message is no longer loaded; reopen the chat and try again","error");return;}
      at={role:ev.role==="user"?"user":"assistant",ts:ev.ts||0,text:String(ev.block.text||"").slice(0,400),seq:n};
    }
    res=fork?await SC.fork(id,at?"":tid,b.dataset.prov||"",text,at):await SC.cut(id,at?"":tid,at);
  }catch(err){res={ok:false,error:String(err&&err.message||err)};}finally{forking=false;}
  if(!res||!res.ok){note((fork?"Fork failed: ":"Revert failed: ")+((res&&res.error)||"no reply"),"error");return;}const d=res.data||{};
  if(fork){note(`Forked to ${SRC[d.provider]||d.provider} · ${d.method==="transplant"?"full history":"summary"}`);
    if(d.chat_id){registerForkKid(kidTabs,id,{id:d.chat_id,source:d.provider||pprov},sourceTitle);saveKids();
      if(d.provider&&d.provider!==pprov){pprov=d.provider;try{localStorage.setItem("hp-prov",pprov);}catch(_){}}
      starting={id:d.chat_id,until:Date.now()+60000,timer:0};picked=d.chat_id;setLastPick(pprov,picked);winN=20;chatOptOut=null;sel={kind:"chat"};chatsAt=0;loadChats(true).then(()=>{renderStrip();renderTabs();showBody();},()=>{});}return;}
  SC.refresh(id);return;}
if(b.dataset.hpNewchat!=null){hideMenu(); const label=SRC[pprov]||pprov; const cmp=C(); if(cmp&&!cmp.isOpen)cmp.open?.(); const dir=b.dataset.dir||""; cmp?.newChat?.({source:pprov,label,project_dir:dir});
  /* Show the fresh chat in the panel too, so the click visibly does something. */
  picked=null; sel={kind:"new"}; hp.querySelectorAll("[data-hp-pick]").forEach(t=>t.setAttribute("aria-selected","false")); renderTabs();
  chatEl.innerHTML=`<div class="hp-newchat"><b>New ${esc(label)} chat</b><span>Write the first message below. It starts a fresh ${esc(label)} session ${dir?`in ${esc(dir)}`:"with no project folder"} and opens here.</span></div>`;
  requestAnimationFrame(()=>document.querySelector(".cmp textarea")?.focus()); return;} if(b.dataset.hpScopeSet){setScope(pprov,JSON.parse(b.dataset.hpScopeSet)); hideMenu(); return;} if(b.dataset.hpUnclose){unclose(b.dataset.hpUnclose,pprov); hideMenu(); return;} if(b.dataset.hpToggleArchived!=null){showArchived=!showArchived; hideMenu(); renderStrip(); renderTabs(); return;} if(b.dataset.hpUnarchive){try{await postAction(b.dataset.hpUnarchive,"archive","off"); chatsAt=0; await loadChats(); renderStrip(); renderTabs();}catch(err){window.toast?.error?.(String(err.message||err));} hideMenu(); return;}});

document.addEventListener("click",e=>{if(hp.hidden)return;const a=e.target.closest('a[href^="#"]');if(!a||a.closest(".cmp"))return;
  const f=a.getAttribute("href").slice(1);if(!f)return;e.preventDefault();e.stopPropagation();openPage(f);},true);
addEventListener("hashchange",()=>{if(hp.hidden)return;const f=location.hash.slice(1)||"home";if(f.split("/")[0]==="home")return;
  history.replaceState(null,"","#home");dispatchEvent(new HashChangeEvent("hashchange"));openPage(f);});
hp.querySelector("[data-hp-new]").addEventListener("click",e=>{e.stopPropagation(); openPicker(e.currentTarget);});
stripEl.addEventListener("click",e=>{if(e.target.closest("[data-hp-clip]")){e.stopPropagation();if(trayEl.hidden)openTray();else closeTray();return;}});
stripEl.addEventListener("click",e=>{const b=e.target.closest("[data-hp-prov]");if(!b||b.dataset.hpProv===pprov)return;
  pprov=b.dataset.hpProv;try{localStorage.setItem("hp-prov",pprov);}catch(_){}picked=null;sel={kind:"chat"};renderStrip();renderTabs();});

function renderNav(){const r=(location.hash.slice(1)||"home").split("/")[0];
  hp.querySelector(".hp-nav").innerHTML=[...document.querySelectorAll(".mseg a")].map(a=>{const href=a.getAttribute("href")||"#",t=a.textContent.trim(),on=href.slice(1).split("/")[0]===r;
    return`<a class="hp-ic${on?" on":""}" href="${esc(href)}" title="${esc(t)}" aria-label="${esc(t)}"${on?' aria-current="page"':""} >${a.querySelector("svg")?.outerHTML||esc(t[0]||"")}</a>`;}).join("");}
function fitComposer(){if(innerWidth<768){document.body.style.removeProperty("--hp-cw");return;}
  const cx=innerWidth/2;let l=0,r=innerWidth;
  for(const e of document.body.children){if(e===hp||e.matches(".cmp,.dock,.hp"))continue;const cs=getComputedStyle(e);
    if(cs.position!=="fixed"||cs.display==="none"||cs.visibility==="hidden")continue;
    for(const n of [e,...e.querySelectorAll("*")].slice(0,40)){const b=n.getBoundingClientRect();
      if(!b.width||!b.height||b.top<innerHeight-260||b.width>innerWidth*.45)continue;
      if(b.right<=cx)l=Math.max(l,b.right);else if(b.left>=cx)r=Math.min(r,b.left);}}
  const w=Math.max(320,Math.min(960,innerWidth*.9-128,2*Math.min(cx-l,r-cx)-32));
  document.body.style.setProperty("--hp-cw",w+"px");}
addEventListener("resize",()=>{if(!hp.hidden)fitComposer();});
async function loadNeeds(){const get=u=>fetch(u,{cache:"no-store"}).then(r=>r.ok?r.json():{}).catch(()=>({}));
  const [st,ld]=await Promise.all([get("/api/status?view=next"),get("/api/landing")]);
  const n={approvals:(st.workers||[]).filter(w=>w.status==="pending_approval").length,files:Array.isArray(ld.conflicts)?ld.conflicts.length:Number(ld.conflicts)||0};
  for(const a of hp.querySelectorAll("[data-hp-ic]")){const k=n[a.dataset.hpIc]||0,t=a.title;
    a.classList.toggle("needs",k>0);a.setAttribute("aria-label",k?`${t} (${k} need${k===1?"s":""} you)`:t);}}
const onHome=()=>(location.hash.slice(1)||"home").split("/")[0]==="home";
async function handOver(ch,quiet){const to=ch.id;if(ini&&ini.id===to)return;const prev=ini;
  const label=chatLabel(ch),src=ch.source||pprov,cap=(coverage&&coverage[src])||"live";const srcLabel=SRC[src]||src||"Provider";
  if(!quiet){await loadCoverage(); const c2=(coverage&&coverage[src])||cap;
    if(c2==="none"){window.toast?.error?.(`Can't make ${label} the principal: ${srcLabel} chats can't receive reports or permission requests yet.`);return;}
    if(c2==="spool"){window.toast?.warning?.(`Reports reach ${label} on its next Subway call, not instantly.`);}
  }
  ini={id:to,label,source:src};try{localStorage.setItem("hp-initiator",JSON.stringify(ini));}catch(_){}
  C()?.setPrincipal?.({id:ini.label,chat:to});
  let roots=[];try{roots=await liveRoots();}catch(_){}
  if(prev&&prev.id&&!roots.includes(prev.id))roots.push(prev.id);
  const post=root=>fetch("/api/composer/principal",{method:"POST",headers:{"Content-Type":"application/json"},
    body:JSON.stringify({thread:root,principal_id:to,note:"Principal switched from the HUD panel"})}).then(async r=>{if(!r.ok)throw new Error((await r.json().catch(()=>({}))).error||`HTTP ${r.status}`);});
  const res=await Promise.allSettled(roots.map(post));const bad=res.find(x=>x.status==="rejected");
  if(quiet)return;
  if(bad)window.toast?.error?.("Principal not switched",{description:String(bad.reason?.message||bad.reason)});
  else if((coverage&&coverage[src])!=="spool")window.toast?.success?.(roots.length?`Principal → ${ini.label}`:"No threads to move",{description:roots.length?`${roots.length} live thread${roots.length>1?"s":""} handed over: workers, permissions and leases now report here.`:"New work from the composer reports here.",
    action:prev?{label:"Undo",onClick:()=>{const p=chats.find(x=>x.id===prev.id)||{id:prev.id,title:prev.label,source:prev.source};handOver(p,true).then(()=>window.toast?.("Principal back to "+prev.label));}}:undefined});}
let prefsLoaded=false;
async function loadHomePrefs(){if(prefsLoaded)return;prefsLoaded=true;try{const d=await(await fetch("/api/home_prefs",{cache:"no-store"})).json();if(d&&typeof d==="object"){if(d.scopes&&typeof d.scopes==="object")jset("hp-scope",{...scopeMap(),...d.scopes});if(d.closed&&typeof d.closed==="object")jset("hp-closed",{...closedMap(),...d.closed});}}catch(_){}}
function sync(){const show=onHome()&&!!C()?.isOpen;
  if(show===!hp.hidden)return;hp.hidden=!show;document.body.classList.toggle("hp-on",show);if(!show){C()?.setChat(null);bindChat("");}
  if(show){fitComposer();loadNeeds();renderNav();Promise.all([loadHomePrefs(),loadCoverage(),loadHudProject(),loadChats()]).then(()=>{loadLinks().then(()=>{if(!hp.hidden)renderTabs();});renderStrip();renderTabs();showBody();});}}
addEventListener("focus",()=>{if(!hp.hidden&&Date.now()-chatsAt>5000)loadChats(true).then(()=>{renderStrip();renderTabs();showBody();});});
let pushAt=0;
addEventListener("subway:push",ev=>{if(hp.hidden)return;const types=ev.detail&&ev.detail.types||ev.detail&&ev.detail.type?[].concat(ev.detail.types||ev.detail.type||[]):[];
  if(types.some(t=>String(t).includes("task"))){threadTasksCache.delete(picked);if(activeSheet==="tasks")loadThreadTasks(picked,true);}
  if(!types.some(t=>t==="message"||t==="status"))return;const now=Date.now();if(now-pushAt<400)return;pushAt=now;
  loadChats(true).then(()=>{renderStrip();renderTabs();showBody();});});
addEventListener("subway:event",ev=>{if(hp.hidden)return;const n=String((ev.detail&&ev.detail.name)||"");
  if(n!=="message"&&n!=="status"&&n!=="connect")return;
  const id=picked,c=id?chatView(id):null;
  const isStarting=(starting.id&&Date.now()<starting.until)||(c&&c.d&&c.d.starting);
  if(!isStarting)return;
  chatsAt=0;loadChats(true).then(()=>{renderStrip();renderTabs();if(picked===id&&sel.kind==="chat")SC.refresh(id);}).catch(()=>{});});
const cmp=document.querySelector(".cmp");
if(cmp&&window.ResizeObserver)new ResizeObserver(()=>{if(!cmp.hidden)document.body.style.setProperty("--hp-ch",cmp.offsetHeight+"px");}).observe(cmp);
if(cmp)new MutationObserver(sync).observe(cmp,{attributes:true,attributeFilter:["hidden"]});
addEventListener("hashchange",sync);
document.addEventListener("visibilitychange",()=>{SC.setVisible(!document.hidden);if(!document.hidden&&!hp.hidden)repaint(picked);});SC.setVisible(!document.hidden);
/* Back from bfcache, a frozen tab or offline: streams may have dropped silently, so reconnect and catch up. */
for(const t of ["pageshow","resume","online"])(t==="resume"?document:window).addEventListener(t,e=>{if(t==="pageshow"&&!e.persisted)return;SC.reviveManifestStreams();if(!hp.hidden)repaint(picked);});
})();

/* Testable helpers for page-up scroll preservation (Task 5.3). */
/* Fork tabs: register the fork as a child of its source tab and place child rows
   directly after the parent. Shared by the fork handler, loadChats and renderTabs. */
var registerForkKid = function(kids, sourceId, fork, sourceTitle){
  const list = kids[sourceId] || (kids[sourceId] = []);
  if(!list.some(r => r.id === fork.id)) list.push({ id: fork.id, source: fork.source || "",
    title: String(sourceTitle || "Chat") + " (fork)", fork: true });
  return list;
};
var orderForkTabs = function(list, kids, chats){
  const ids = new Set(list.map(c => c.id)), kidIds = new Set();
  const titleOf = c => (c && c.meta && c.meta.title) || (c && c.title) || (c && c.tab_name) || "";
  for(const p in kids){
    if(!Array.isArray(kids[p]) || !ids.has(p)) continue;
    for(const r of kids[p]){
      kidIds.add(r.id);
      if(!chats.some(x => x.id === r.id)) chats.push({ id: r.id, source: r.source, title: r.title,
        thread: true, thread_id: r.thread_id, thread_kind: "child", updated: 0, kidstub: true, fork: !!r.fork });
    }
  }
  if(!kidIds.size) return list;
  const out = [];
  for(const c of list){
    if(kidIds.has(c.id)) continue;
    out.push(c);
    for(const r of kids[c.id] || []){
      let row = chats.find(x => x.id === r.id);
      if(!row) continue;
      // Only stamp the generated "(fork)" title while it is still the source's
      // title; once renamed, the server/meta title wins.
      if(r.fork && r.title && titleOf(row) === String(r.title).replace(/ \(fork\)$/, ""))
        row = Object.assign({}, row, { title: r.title, fork: true });
      out.push(row);
    }
  }
  return out;
};
(function(){
  function preserveScrollPrepend(container, prependFn){
    const before = container.scrollHeight - container.scrollTop;
    prependFn();
    container.scrollTop = container.scrollHeight - before;
    return container.scrollTop;
  }
  function attachOlderObserver(container, sentinel, onLoadOlder, opts){
    opts = opts || {};
    let inFlight = false;
    let hasOlder = opts.hasOlder !== false;
    let io = null;
    function trigger(){
      if(!hasOlder || inFlight) return false;
      // reader must be scrolled up - never on bottom-pinned initial paint
      if(container.scrollHeight - container.scrollTop - container.clientHeight <= (opts.bottomThreshold||200)) return false;
      inFlight = true;
      const payload = { before_seq: (opts.minSeq != null ? opts.minSeq : null) };
      if(typeof onLoadOlder === 'function') onLoadOlder(payload);
      return true;
    }
    const IO = opts.IntersectionObserver || (typeof IntersectionObserver === 'function' ? IntersectionObserver : null) || (typeof window !== 'undefined' && typeof window.IntersectionObserver === 'function' ? window.IntersectionObserver : null) || (typeof globalThis !== 'undefined' && typeof globalThis.IntersectionObserver === 'function' ? globalThis.IntersectionObserver : null);
    if(typeof IO === 'function'){
      io = new IO((es)=>{
        if(es.some(x=>x.isIntersecting)) trigger();
      }, {root: container, rootMargin: (opts.rootMargin||'300px 0px 0px 0px')});
      if(sentinel) io.observe(sentinel);
    }
    const api = {
      trigger,
      setInFlight(v){ inFlight = !!v; },
      isInFlight(){ return inFlight; },
      setHasOlder(v){ hasOlder = !!v; if(!hasOlder && io){ io.disconnect(); io=null; } },
      hasOlder(){ return hasOlder; },
      disconnect(){ if(io){ io.disconnect(); io=null; } }
    };
    return api;
  }
  if(typeof window !== 'undefined'){
    window.SubwayHomePanel = window.SubwayHomePanel || {};
    window.SubwayHomePanel.preserveScrollPrepend = preserveScrollPrepend;
    window.SubwayHomePanel.attachOlderObserver = attachOlderObserver;
  }
  function flashMessageNode(node, opts = {}){
    if(!node) return { node: null, clearTimer: () => {} };
    const durationMs = opts.durationMs !== undefined ? opts.durationMs : 1500;
    const setTimer = opts.setTimer || setTimeout;
    const clearTimer = opts.clearTimer || clearTimeout;
    if(node.__blkFlashTimer != null) clearTimer(node.__blkFlashTimer);
    if(node.classList && typeof node.classList.add === 'function') node.classList.add('blk-flash');
    const timer = setTimer(() => {
      if(node.classList && typeof node.classList.remove === 'function') node.classList.remove('blk-flash');
      node.__blkFlashTimer = null;
    }, durationMs);
    node.__blkFlashTimer = timer;
    return { clearTimer: () => { clearTimer(timer); if(node.__blkFlashTimer === timer) node.__blkFlashTimer = null; }, node };
  }

  async function openThreadAt(threadId, targetSeq, opts = {}){
    if(targetSeq == null) return { ok: false, fetched: false, found: false, node: null };
    const container = opts.container;
    const limit = opts.limit != null ? opts.limit : 60;
    const store = opts.store || opts.SC;
    const fetcher = opts.fetcher || (typeof fetch !== 'undefined' ? fetch : null);
    const onEvents = opts.onEvents;

    const inCache = () => {
      if(!store) return false;
      const hasMap = store.eventsBySeq && typeof store.eventsBySeq.has === 'function';
      if(hasMap && store.eventsBySeq.has(targetSeq)) return true;
      const min = store.minSeq;
      const max = store.maxSeq;
      if(min != null && max != null && targetSeq >= min && targetSeq <= max) return true;
      return false;
    };

    let fetched = false;
    if(!inCache() && fetcher){
      fetched = true;
      const url = '/api/manifest?thread=' + encodeURIComponent(threadId) + '&around_seq=' + encodeURIComponent(targetSeq) + '&limit=' + encodeURIComponent(limit);
      try{
        const resp = await fetcher(url);
        let data = resp;
        if(resp && typeof resp.json === 'function') data = await resp.json();
        const events = (data && data.events) || [];
        if(typeof onEvents === 'function') onEvents(events);
        if(store && store.eventsBySeq && typeof store.eventsBySeq.set === 'function'){
          for(const ev of events){ if(ev && ev.seq != null) store.eventsBySeq.set(ev.seq, ev); }
        }
        if(store){
          for(const ev of events){
            if(!ev || ev.seq == null) continue;
            if(store.minSeq == null || ev.seq < store.minSeq) store.minSeq = ev.seq;
            if(store.maxSeq == null || ev.seq > store.maxSeq) store.maxSeq = ev.seq;
          }
        }
      }catch(_){ /* safe: no throw */ }
    }

    let node = null;
    if(container && typeof container.querySelector === 'function'){
      node = container.querySelector('[data-seq="' + String(targetSeq) + '"]');
    }
    const found = !!node;
    if(node){
      if(typeof node.scrollIntoView === 'function') node.scrollIntoView({ block: 'center' });
      flashMessageNode(node, opts);
    }
    return { ok: found, fetched, found, node };
  }

  if(typeof window !== 'undefined'){
    window.SubwayHomePanel = window.SubwayHomePanel || {};
    window.SubwayHomePanel.preserveScrollPrepend = preserveScrollPrepend;
    window.SubwayHomePanel.attachOlderObserver = attachOlderObserver;
    window.SubwayHomePanel.flashMessageNode = flashMessageNode;
    window.SubwayHomePanel.openThreadAt = openThreadAt;
  }
  if(typeof module !== 'undefined' && module.exports){ module.exports = { preserveScrollPrepend, attachOlderObserver, flashMessageNode, openThreadAt, registerForkKid, orderForkTabs }; }
})();
