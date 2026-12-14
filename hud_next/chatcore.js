// hud_next/chatcore.js - Single data layer for Home panel and Composer (window.SubwayChat)

// Cache duration for chats list before background revalidation (ms)
const CHAT_LIST_STALE_MS = 30000;
// Stale duration for per-chat context before re-fetching (ms)
const CHAT_CONTEXT_STALE_MS = 15000;
// Stale duration for per-chat read cache before background revalidation (ms)
const CHAT_CACHE_STALE_MS = 10000;
// Turns loaded when a chat opens; the panel grows it with "Load older messages"
const CHAT_DEFAULT_TURNS = 20;
// Initial retry delay for SSE stream reconnection on readyState 2 (ms)
const SSE_RETRY_DELAY_MS = 1500;
const OLDER_PAGE_EVENTS = 120;   /* events per "Load older" request */
/* One click pages until this many messages were added... A busy chat can hold thousands of
   tool/meta events between two messages; with 2 requests a click often added nothing and
   "Load older" looked dead. Pages answer in ~10ms, so a dozen per click is still instant. */
const OLDER_WANT_VISIBLE = 20;
const OLDER_MAX_REQUESTS = 12;   /* ...or this many requests, whichever comes first */
function isVisibleMessage(ev) {
  const b = ev && ev.block;
  return Boolean(b && b.type === "text" && !ev.hidden && !(ev.meta && ev.meta.hidden));
}
const MANIFEST_MAX_EVENTS = 800; /* per-thread event cap; evict lowest seqs unless pinned by loadOlderManifest */
// Backoff factor for SSE stream reconnection
const SSE_BACKOFF_FACTOR = 1.5;
// Maximum backoff delay for SSE stream reconnection (ms)
const SSE_BACKOFF_MAX_MS = 15000;
// Queues refresh on "mail" events from the HUD event stream (push.js), debounced by this much (ms). No polling.
const QUEUE_EVENT_DEBOUNCE_MS = 250;
// Speculative handoff pre-warm: ignore the same chat/provider/model for this long (ms).
const PREWARM_DEDUPE_MS = 10000;

// Terminal states for mail items
const MAIL_TERMINAL_STATES = new Set(["done", "dropped", "cancelled", "failed"]);

// Helper for making requests with {cache: "no-store"} and surfacing JSON errors as {ok: false, error}
async function request(url, options = {}) {
  const fetchFn = globalThis.fetch;
  if (typeof fetchFn !== "function") {
    return { ok: false, error: "fetch is not available" };
  }
  const opts = {
    ...options,
    cache: "no-store",
    headers: {
      ...(options.body ? { "Content-Type": "application/json" } : {}),
      ...(options.headers || {}),
    },
  };
  try {
    const res = await fetchFn(url, opts);
    let data;
    try {
      data = await res.json();
    } catch (_) {
      data = {};
    }
    if (!res.ok) {
      return { ok: false, error: (data && (data.error || data.message)) || `HTTP ${res.status}` };
    }
    return { ok: true, data };
  } catch (err) {
    return { ok: false, error: (err && err.message) || String(err) };
  }
}

class SubwayChatStore {
  constructor() {
    this._chatList = [];
    this._chatListAt = 0;
    this._listSubscribers = new Set();
    this._chatStates = new Map(); // id -> state
    this._chatSubscribers = new Map(); // id -> Set of callbacks
    this._streams = new Map(); // id -> { es, source, retryDelay, retryTimer }
    this._openChats = new Map(); // id -> source
    this._visible = true;
    this._microtaskQueued = new Set();
    this._skillsCache = null;
    this._hubServersCache = null;
    this._queueRefreshTimer = 0;
    this._prewarmAt = new Map(); // `${chat}:${provider}:${model}` -> last POST time
    // push.js re-emits each /api/events event as "subway:event"; postmail emits "mail" on every item change.
    const bus = typeof window !== "undefined" ? window : globalThis;
    if (bus && typeof bus.addEventListener === "function") {
      bus.addEventListener("subway:event", (e) => {
        const n = e && e.detail && e.detail.name;
        if (n === "mail" || n === "connect") this._refreshQueues();
        if (n === "message" || n === "status" || n === "connect") {
          for (const id of this._openChats.keys()) {
            const st = this._chatStates.get(id);
            if (st && st.starting) this._refetchChat(id);
          }
        }
      });
    }
    this._queueItems = new Map(); // chatId -> items
    this._queueSubscribers = new Map(); // chatId -> Set of callbacks
    this._manifestStates = new Map(); // threadId -> manifest state
    this._manifestStreams = new Map(); // threadId -> { es, retryDelay, retryTimer, closed, clearTimer }
    this._manifestSubscribers = new Map(); // threadId -> Set of callbacks

    // Queue API namespace
    this.queue = {
      list: (chatId) => this._queueList(chatId),
      add: (chatId, params) => this._queueAdd(chatId, params),
      edit: (mailId, fields) => this._queueEdit(mailId, fields),
      cancel: (mailId, reason) => this._queueCancel(mailId, reason),
      sendNow: (mailId) => this._queueSendNow(mailId),
      subscribe: (chatId, fn) => this._subscribeQueue(chatId, fn),
    };

    // Cached actions refresh helpers
    this.skills.refresh = () => this.skills({ refresh: true });
    this.hubServers.refresh = () => this.hubServers({ refresh: true });
  }

  // --- Subscriptions & Batching ---

  _notifyChat(id) {
    if (!this._chatSubscribers.has(id) || this._chatSubscribers.get(id).size === 0) return;
    if (this._microtaskQueued.has(id)) return;
    this._microtaskQueued.add(id);
    const queueMicro = typeof queueMicrotask === "function" ? queueMicrotask : (fn) => Promise.resolve().then(fn);
    queueMicro(() => {
      this._microtaskQueued.delete(id);
      const state = this.get(id);
      const subs = this._chatSubscribers.get(id);
      if (subs) {
        for (const fn of Array.from(subs)) {
          try { fn(state); } catch (_) { /* ignore callback errors */ }
        }
      }
    });
  }

  _notifyList() {
    const list = this._chatList;
    for (const fn of Array.from(this._listSubscribers)) {
      try { fn(list); } catch (_) { /* ignore callback errors */ }
    }
  }

  subscribeList(fn) {
    this._listSubscribers.add(fn);
    return () => this._listSubscribers.delete(fn);
  }

  subscribe(id, fn) {
    if (!this._chatSubscribers.has(id)) {
      this._chatSubscribers.set(id, new Set());
    }
    this._chatSubscribers.get(id).add(fn);
    return () => {
      const set = this._chatSubscribers.get(id);
      if (set) {
        set.delete(fn);
        if (set.size === 0) this._chatSubscribers.delete(id);
      }
    };
  }

  get(id) {
    let state = this._chatStates.get(id);
    if (!state) {
      state = {
        id,
        source: "",
        turns: [],
        total: 0,
        cut: null,
        reverted: 0,
        context: null,
        d: null,
        live: { text: "", running: false, user: "", activity: [] },
        pending: [],
        conversation: null,
        error: null,
        _readAt: 0,
        _ctxAt: 0,
        _turns: CHAT_DEFAULT_TURNS,
      };
      this._chatStates.set(id, state);
    }
    return state;
  }

  // so with merge=true the older rows already loaded are kept in front of it.
  _apply(state, d, merge = false) {
    d = d || {};
    let turns = Array.isArray(d.turns) ? d.turns : [];
    const prev = state.turns || [];
    if (merge && turns.length && prev.length > turns.length) {
      const f = turns[0];
      const k = prev.findIndex((m) => m.role === f.role && m.text === f.text);
      if (k > 0) turns = prev.slice(0, k).concat(turns);
    }
    state.turns = turns;
    state.total = d.total !== undefined ? d.total : turns.length;
    if (merge) {
      if (d.cut !== undefined) state.cut = d.cut;
      if (d.reverted !== undefined) state.reverted = d.reverted;
    } else {
      state.cut = d.cut !== undefined ? d.cut : null;
      state.reverted = d.reverted !== undefined ? d.reverted : 0;
    }
    if (d.live || merge) {
      const L = d.live || {};
      state.live = {
        text: L.text || "",
        running: Boolean(L.running !== undefined ? L.running : L.working),
        user: L.user || "",
        activity: L.activity || [],
      };
    }
    if (d.conversation) state.conversation = d.conversation;
    const checkpoints = d.checkpoints || (state.d && state.d.checkpoints) || [];
    state.d = { ...d, turns, total: state.total, cut: state.cut, reverted: state.reverted, checkpoints };
    state.error = null;
    state._readAt = Date.now();
  }

  // Keep at most MANIFEST_MAX_EVENTS per thread by evicting the lowest seqs, never the
  // newest tail window. Once the user has paged into history (ms.pinned) nothing is
  // evicted: dropping events then either cut a gap between that history and the tail or
  // threw away the page just loaded, so minSeq snapped back, the next click refetched the
  // same page and "Load older" looked dead. The held set shrinks again on reopen.
  _putManifestEvent(ms, seq, ev) {
    if (ev && ev.id != null) {
      const idStr = String(ev.id);
      if (!ms.seqById || ms.seqById.size < ms.eventsBySeq.size) {
        ms.seqById = new Map();
        for (const [s, e] of ms.eventsBySeq.entries()) {
          if (e && e.id != null) ms.seqById.set(String(e.id), s);
        }
      }
      const prevSeq = ms.seqById.get(idStr);
      if (prevSeq != null && prevSeq !== seq) {
        ms.eventsBySeq.delete(prevSeq);
      }
      ms.seqById.set(idStr, seq);
    }
    ms.eventsBySeq.set(seq, ev);
  }

  _evictManifest(ms) {
    if (!ms || ms.eventsBySeq.size <= MANIFEST_MAX_EVENTS) return;
    if (ms.pinned && ms.pinned.size) { this._recomputeSeqBounds(ms); return; }
    const seqs = Array.from(ms.eventsBySeq.keys()).sort((a, b) => a - b);
    const keepNewest = new Set(seqs.slice(-60));
    for (const seq of seqs) {
      if (ms.eventsBySeq.size <= MANIFEST_MAX_EVENTS) break;
      if (keepNewest.has(seq)) continue;
      ms.eventsBySeq.delete(seq);
      ms.hasOlder = true;
    }
    this._recomputeSeqBounds(ms);
  }
  _recomputeSeqBounds(ms) {
    let minSeq = null, maxSeq = null;
    for (const seq of ms.eventsBySeq.keys()) {
      if (minSeq === null || seq < minSeq) minSeq = seq;
      if (maxSeq === null || seq > maxSeq) maxSeq = seq;
    }
    ms.minSeq = minSeq;
    ms.maxSeq = maxSeq;
  }

  // Derive the chat view state (turns, total, live text) from the manifest window only.
  _applyManifestSoon(threadId) {
    const q = this._applyQ || (this._applyQ = new Set());
    if (q.has(threadId)) return;
    q.add(threadId);
    setTimeout(() => { q.delete(threadId); this._applyManifest(this.get(threadId)); this._notifyChat(threadId); }, 50);
  }
  isSeqCut(seq, cut) {
    if (!cut || seq === undefined || seq === null) return false;
    const n = Number(seq);
    if (!Number.isFinite(n)) return false;
    if (!cut.sent && cut.seq !== undefined && cut.seq !== null) {
      const cs = Number(cut.seq);
      if (Number.isFinite(cs) && n > cs) return true;
    }
    if (Array.isArray(cut.ranges)) {
      for (const r of cut.ranges) {
        if (!r) continue;
        const from = Number(r.from_seq);
        const to = Number(r.to_seq);
        if (Number.isFinite(from) && Number.isFinite(to) && n > from && n <= to) return true;
      }
    }
    return false;
  }
  _applyManifest(state) {
    const ms = this.getManifestState(state.id);
    const cut = ms.cut || null;
    const evs = Array.from(ms.eventsBySeq.values()).filter(ev => !(ev && ev.hidden) && !((ev && ev.meta) && ev.meta.hidden)).sort((a, b) => (a.seq || 0) - (b.seq || 0));
    const turns = [];
    let reverted = 0;
    for (const ev of evs) {
      const b = ev && ev.block;
      if (!b || b.type !== "text") continue;
      if (this.isSeqCut(ev && ev.seq, cut)) {
        reverted += 1;
        continue;
      }
      turns.push({ role: ev.role === "user" ? "user" : "assistant", text: String(b.text || ""), ts: ev.ts || 0, provider: ev.provider || "", seq: ev.seq });
    }
    let live = "";
    for (const pv of ms.partialsById.values()) live = String(pv.text || pv.delta || live);
    state.turns = turns;
    state.total = ms.hasOlder ? turns.length + 1 : turns.length;
    state.cut = cut;
    state.reverted = reverted;
    state.live = { text: live, running: Boolean(live), user: "", activity: [] };
    state.starting = Boolean(ms.starting && !turns.length);
    state.d = { turns, total: state.total, live: state.live, starting: state.starting, checkpoints: [], cut, reverted };
    state.error = null;
    state._readAt = Date.now();
    // Live stream frames land here too: advance in chat -> replying -> replied as they arrive.
    this._updatePendingSteps(state.id);
  }

  // The user scrolled back to the newest entry: unpin the history pages they loaded so the
  // held set trims back to the cap (a busy chat would otherwise grow until it was reopened).
  // "Load older" still works afterwards: minSeq moves up and paging starts from there again.
  releaseOlderManifest(threadId) {
    const ms = this.getManifestState(threadId);
    if (!ms.pinned || !ms.pinned.size) return false;
    ms.pinned.clear();
    this._evictManifest(ms);
    this._applyManifest(this.get(threadId));
    return true;
  }

  // Page older events before the oldest one held. Tool calls, results and meta far
  // outnumber messages, so one click keeps paging (bigger pages, a few requests at most)
  // until it has added enough visible messages, then renders once.
  async loadOlderManifest(threadId, limit = 40, opts = {}) {
    const ms = this.getManifestState(threadId);
    if (ms.minSeq == null) return { ok: false, error: "empty" };
    const wantVisible = opts.wantVisible != null ? opts.wantVisible : OLDER_WANT_VISIBLE;
    const maxRequests = opts.maxRequests || OLDER_MAX_REQUESTS;
    const pageSize = Math.max(limit, OLDER_PAGE_EVENTS);
    if (!ms.pinned) ms.pinned = new Set();
    let added = 0, fetched = 0;
    try {
      for (let i = 0; i < maxRequests && ms.minSeq != null; i++) {
        const res = await globalThis.fetch(`/api/manifest?thread=${encodeURIComponent(threadId)}&before_seq=${ms.minSeq}&limit=${pageSize}&skip_meta=1`);
        if (!res || !res.ok) {
          if (i === 0) return { ok: false, error: `HTTP ${res ? res.status : "no_response"}` };
          break;
        }
        const data = await res.json();
        for (const ev of data.events || []) {
          if (ev && ev.seq != null) {
            const seq = Number(ev.seq);
            this._putManifestEvent(ms, seq, ev);
            ms.pinned.add(seq);  // user-paged older events are not evicted
            fetched += 1;
            if (isVisibleMessage(ev)) added += 1;
          }
        }
        const seqs = Array.from(ms.eventsBySeq.keys());
        let nextMin = seqs.length ? Math.min(...seqs) : null;
        if (typeof data.min_seq === "number") {
          nextMin = nextMin == null ? data.min_seq : Math.min(nextMin, data.min_seq);
        }
        ms.minSeq = nextMin;
        ms.hasOlder = Boolean(data.has_more);
        if (!ms.hasOlder || !(data.events || []).length || added >= wantVisible) break;
      }
      this._evictManifest(ms);
      this._applyManifest(this.get(threadId));
      this._notifyChat(threadId);
      return { ok: true, state: ms, added, fetched };
    } catch (err) {
      return { ok: false, error: err && err.message ? err.message : String(err) };
    }
  }

  // Paint a chat at once from a saved copy; it stays stale so open() still fetches.
  seed(id, d) {
    const state = this.get(id);
    if (state.d || !d) return state;
    this._apply(state, d);
    state._readAt = 0;
    return state;
  }

  refresh(id) {
    const state = this.get(id);
    state._readAt = 0;
    return this._refetchChat(id);
  }

  // --- Chat list (GET /api/chats with stale-while-revalidate) ---

  async listChats({ force = false } = {}) {
    const now = Date.now();
    const isStale = now - this._chatListAt >= CHAT_LIST_STALE_MS;

    if (!force && this._chatListAt > 0) {
      if (isStale) {
        this._revalidateChats().catch(() => {});
      }
      return { ok: true, data: this._chatList };
    }
    return this._revalidateChats();
  }

  async _revalidateChats() {
    const res = await request("/api/chats?limit=2000");
    if (!res.ok) {
      return res;
    }
    const d = res.data;
    const raw = Array.isArray(d) ? d : (d && (d.threads || d.chats)) || [];
    this._chatList = raw.filter((c) => !c.worker && !c.subagent);
    this._chatListAt = Date.now();
    this._notifyList();
    return { ok: true, data: this._chatList };
  }

  // --- Chat open / close / visibility / SSE ---

  async open(id, source = "", opts = {}) {
    const state = this.get(id);
    if (source) state.source = source;
    this._openChats.set(id, state.source);
    const turns = Math.max(1, Number(opts.turns) || state._turns || CHAT_DEFAULT_TURNS);
    const grew = turns > state._turns;
    state._turns = turns;

    const hasCache = state._readAt > 0;
    const isStale = grew || !hasCache || (Date.now() - state._readAt >= CHAT_CACHE_STALE_MS);

    // Emit cached state at once if any
    if (hasCache) {
      this._notifyChat(id);
    }

    // Bug fix (threads loading from the top / history replaying from seq #1):
    // load the newest manifest tail FIRST so ms.maxSeq is set, and ONLY THEN
    // attach the live stream — otherwise /api/manifest/stream connects without
    // after_seq and receives historical events from seq #1 as ingest runs.
    const ms = this.getManifestState(id);
    const needsWindow = isStale || ms.maxSeq == null;
    if (needsWindow) {
      const limit = Math.max(60, turns * 3);
      // The context bar must not hold back the newest entries: apply the manifest
      // tail as soon as it lands and fill the context in when it arrives.
      request(`/api/chat_context?id=${encodeURIComponent(id)}`).then((ctxRes) => {
        if (!ctxRes || !ctxRes.ok) return;
        state.context = ctxRes.data;
        state._ctxAt = Date.now();
        this._notifyChat(id);
      }).catch(() => {});
      const mres = await this.openManifestWindow(id, { limit });
      if (mres && mres.ok) {
        if (typeof mres.resolved_id === "string" && mres.resolved_id && mres.resolved_id !== id) state.resolvedId = mres.resolved_id;
        else delete state.resolvedId;
        this._applyManifest(state);
      }
      else if (!state.d) state.error = (mres && mres.error) || "manifest unavailable";
      this._updatePendingSteps(id);
      this._notifyChat(id);
    }

    // Live updates come from the manifest stream; attach only after
    // openManifestWindow has resolved so after_seq=${ms.maxSeq} is always passed.
    if (this._visible) this._attachStream(id, state.source);

    return state;
  }

  close(id) {
    this._openChats.delete(id);
    this._detachStream(id);
    this.closeManifestStream(id);
  }

  setVisible(bool) {
    if (bool && !this._visible) { this._refreshQueues(); this.reviveManifestStreams(); }
    const visible = Boolean(bool);
    if (this._visible === visible) return;
    this._visible = visible;

    if (!this._visible) {
      for (const id of Array.from(this._streams.keys())) {
        this._detachStream(id);
      }
      this.pauseManifestStreams();
    } else {
      for (const [id, source] of this._openChats.entries()) {
        this._attachStream(id, source);
      }
    }
  }

  _attachStream(id, source, initialDelay = SSE_RETRY_DELAY_MS) {
    // The chat view reads only the manifest: one live manifest stream per open chat.
    if (this._manifestStreams.has(id)) return;
    this.connectManifestStream(id);
    return;
  }

  _detachStream(id) {
    const streamInfo = this._streams.get(id);
    if (streamInfo) {
      if (streamInfo.retryTimer) {
        clearTimeout(streamInfo.retryTimer);
      }
      if (streamInfo.es && typeof streamInfo.es.close === "function") {
        streamInfo.es.close();
      }
      this._streams.delete(id);
    }
  }

  async _refetchChat(id) {
    const state = this.get(id);
    const res = await this.openManifestWindow(id, { limit: Math.max(60, state._turns * 3) });
    if (res && res.ok) this._applyManifest(state);
    else if (!state.d) state.error = (res && res.error) || "manifest unavailable";
    this._updatePendingSteps(id);
    this._notifyChat(id);
  }

  // --- Send and pending delivery steps ---

  async send(id, { text, attachments = [], previews = [], model = "", effort = "", provider = "", source = "" } = {}) {
    const state = this.get(id);
    const key = `send_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`;
    const at = Date.now();
    const pendingEntry = {
      key,
      text,
      at,
      steps: [],
      error: null,
      baseTotal: state.total || 0,
      baseTurnsCount: (state.turns || []).length,
      baseSeq: (state.turns || []).reduce((m, t) => Math.max(m, Number(t.seq) || 0), 0),  // the window is capped, so counts stop growing; seq always does
      // lightweight optimistic preview descriptors for staged attachments: {name, mime, previewUrl, isImage}
      attachments: Array.isArray(previews) ? previews.slice() : [],
      previews: Array.isArray(previews) ? previews.slice() : [],
    };
    Object.defineProperty(pendingEntry, "step", {
      get() { return this.steps[this.steps.length - 1] || null; },
    });
    Object.defineProperty(pendingEntry, "status", {
      get() { return this.steps[this.steps.length - 1] || null; },
    });

    state.pending.push(pendingEntry);

    const payload = {
      chat_id: id,
      text,
      source: source || state.source || "",
      model: model || "",
      effort: effort || "",
      provider: provider || "",
      attachments: attachments || [],
    };

    const res = await request("/api/chat", {
      method: "POST",
      body: JSON.stringify(payload),
    });

    if (res.ok) {
      pendingEntry.steps.push("sent");
      this._updatePendingSteps(id);
      this._notifyChat(id);
      return { ok: true, data: res.data };
    } else {
      pendingEntry.error = res.error;
      this._notifyChat(id);
      return { ok: false, error: res.error };
    }
  }

  // An assistant turn newer than the send. Seqs decide when the chat had any; the
  // count fallbacks only serve a chat that was empty at send time (a new user turn
  // must not read as a reply just because an older assistant turn exists).
  _assistantAfterSend(p, state, turns) {
    if (p.baseSeq > 0) return turns.some((t) => t.role === "assistant" && Number(t.seq) > p.baseSeq);
    return turns.slice(p.baseTurnsCount).some((t) => t.role === "assistant") ||
      (turns.some((t) => t.role === "assistant") && (state.total || turns.length) > p.baseTotal);
  }

  _updatePendingSteps(id, extra = {}) {
    const state = this.get(id);
    if (!state.pending || state.pending.length === 0) return;

    const turns = state.turns || [];
    const live = state.live || { text: "", running: false, user: "", activity: [] };

    for (const p of state.pending) {
      if (p.error || p.steps.includes("replied")) continue;

      const pText = (p.text || "").trim();

      // 1. "in chat": user turn/live.user matching text arrives
      if (p.steps.includes("sent") && !p.steps.includes("in chat")) {
        const matchLive = live.user && (
          pText.startsWith(live.user.trim().slice(0, 60)) ||
          live.user.trim().startsWith(pText.slice(0, 60))
        );
        const matchTurn = turns.some((t) =>
          t.role === "user" &&
          t.text &&
          (t.text.trim().startsWith(pText.slice(0, 60)) || pText.startsWith(t.text.trim().slice(0, 60)))
        );
        if (matchLive || matchTurn) {
          p.steps.push("in chat");
        }
      }

      // 2. "replying": first non-empty delta or new assistant turn
      if (p.steps.includes("sent") && !p.steps.includes("replying")) {
        const hasDelta = (extra.isDelta && extra.deltaText && extra.deltaText.trim()) ||
                         (live.text && live.text.trim());
        const hasNewAssistantTurn = this._assistantAfterSend(p, state, turns);
        if (hasDelta || hasNewAssistantTurn) {
          if (!p.steps.includes("in chat")) {
            p.steps.push("in chat");
          }
          p.steps.push("replying");
        }
      }

      // 3. "replied": running false and an assistant turn newer than the send
      if (p.steps.includes("sent") && !p.steps.includes("replied")) {
        const notRunning = !live.running;
        const hasAssistantReply = this._assistantAfterSend(p, state, turns);
        if (notRunning && hasAssistantReply) {
          if (!p.steps.includes("in chat")) p.steps.push("in chat");
          if (!p.steps.includes("replying")) p.steps.push("replying");
          p.steps.push("replied");
          p.done = true;
        }
      }
    }
  }

  // --- Actions returning {ok, data|error} ---

  // POST /api/chat/new needs the provider and the first message (text); it starts the session with it.
  async newChat({ provider = "", source = "", text = "", model = "", effort = "", project_dir = "", no_folder = false } = {}) {
    const res = await request("/api/chat/new", {
      method: "POST",
      body: JSON.stringify({ provider: provider || source, text, model, effort, project_dir, no_folder: Boolean(no_folder) }),
    });
    if (res.ok) {
      this.listChats({ force: true }).catch(() => {});
    }
    return res;
  }

  async swap(id, options = {}) {
    let to_provider = "";
    let model = "";
    let effort = "";
    let text = "";
    if (typeof options === "string") {
      to_provider = options;
    } else if (options && typeof options === "object") {
      to_provider = options.provider || options.to_provider || "";
      model = options.model || "";
      effort = options.effort || "";
      text = options.text || "";
    }
    return request("/api/conversation/swap", {
      method: "POST",
      body: JSON.stringify({
        chat_id: id,
        to_provider,
        model,
        effort,
        text,
      }),
    });
  }

  async cut(id, tid, at = null) {
    const res = await request("/api/thread_cut", {
      method: "POST",
      body: JSON.stringify({ id, tid, ...(at ? { at } : {}) }),
    });
    if (res.ok) {
      const state = this.get(id);
      const ms = this.getManifestState(id);
      ms.cut = (res.data && res.data.cut) || null;
      this._applyManifest(state);
      state._readAt = 0;
      this._notifyChat(id);
    }
    return res;
  }

  async uncut(id) {
    const res = await request("/api/thread_cut", {
      method: "POST",
      body: JSON.stringify({ id, tid: "" }),
    });
    if (res.ok) {
      const state = this.get(id);
      const ms = this.getManifestState(id);
      ms.cut = null;
      this._applyManifest(state);
      state._readAt = 0;
      this._notifyChat(id);
    }
    return res;
  }

  async forkTargets() {
    return request("/api/fork_targets", { method: "GET" });
  }

  async fork(id, tid, provider = "", text = "", at = null) {
    const res = await request("/api/thread_fork", {
      method: "POST",
      body: JSON.stringify({ id, tid, provider, text, ...(at ? { at } : {}) }),
    });
    if (res.ok) {
      this.listChats({ force: true }).catch(() => {});
    }
    return res;
  }

  async compact(id) {
    const res = await request("/api/chat_compact", {
      method: "POST",
      body: JSON.stringify({ id }),
    });
    if (res.ok) {
      const state = this.get(id);
      state._ctxAt = 0;
    }
    return res;
  }

  async splitPlan(id, propose = false) {
    const q = `chat_id=${encodeURIComponent(id)}${propose ? "&action=plan" : ""}`;
    return request(`/api/compaction_split?${q}`);
  }

  async split(id, action, ids = []) {
    return request("/api/compaction_split", {
      method: "POST",
      body: JSON.stringify({ chat_id: id, action, ids }),
    });
  }

  /* Speculative handoff pre-warm: the backend starts preparing a provider swap while
     the user is still typing. Fire-and-forget, deduped per chat/provider/model so a
     burst of composer renders costs one request. Errors stay silent by design. */
  prewarmSwap(id, toProvider, model = "", effort = "") {
    const chatId = String(id || "").trim();
    const provider = String(toProvider || "").trim();
    if (!chatId || !provider) return undefined;
    const modelId = String(model || "");
    const key = `${chatId}:${provider}:${modelId}`;
    const now = Date.now();
    const last = this._prewarmAt.get(key) || 0;
    if (now - last < PREWARM_DEDUPE_MS) return undefined;
    this._prewarmAt.set(key, now);
    if (this._prewarmAt.size > 64) {
      for (const [k, at] of this._prewarmAt) {
        if (now - at >= PREWARM_DEDUPE_MS) this._prewarmAt.delete(k);
      }
    }
    return request("/api/handoff/prewarm", {
      method: "POST",
      body: JSON.stringify({
        chat_id: chatId,
        to_provider: provider,
        model: modelId,
        effort: String(effort || ""),
      }),
    }).catch(() => null);
  }

  async upload(file) {
    if (!file) return { ok: false, error: "file is required" };
    let b64 = file.data_base64 || file.base64 || "";
    if (!b64 && typeof file.arrayBuffer === "function") {
      try {
        const buf = await file.arrayBuffer();
        if (typeof Buffer !== "undefined") {
          b64 = Buffer.from(buf).toString("base64");
        } else if (typeof btoa === "function") {
          let binary = "";
          const bytes = new Uint8Array(buf);
          for (let i = 0; i < bytes.byteLength; i++) {
            binary += String.fromCharCode(bytes[i]);
          }
          b64 = btoa(binary);
        }
      } catch (e) {
        return { ok: false, error: (e && e.message) || String(e) };
      }
    }
    return request("/api/composer/upload", {
      method: "POST",
      body: JSON.stringify({
        name: file.name || "upload",
        type: file.type || "application/octet-stream",
        data_base64: b64,
      }),
    });
  }

  async skills({ refresh = false } = {}) {
    if (!refresh && this._skillsCache !== null) {
      return { ok: true, data: this._skillsCache };
    }
    const res = await request("/api/skills");
    if (res.ok) {
      this._skillsCache = res.data;
    }
    return res;
  }

  async apps({ refresh = false } = {}) {
    if (!refresh && this._appsCache !== null) {
      return { ok: true, data: this._appsCache };
    }
    const res = await request("/api/apps");
    if (res.ok) {
      this._appsCache = res.data;
    }
    return res;
  }

  async connectApp(id) {
    const res = await request("/api/apps/connect", {
      method: "POST",
      body: JSON.stringify({ id }),
    });
    this._appsCache = null;
    return res;
  }

  async disconnectApp(id) {
    const res = await request("/api/apps/disconnect", {
      method: "POST",
      body: JSON.stringify({ id }),
    });
    this._appsCache = null;
    return res;
  }

  async hubServers({ refresh = false } = {}) {
    if (!refresh && this._hubServersCache !== null) {
      return { ok: true, data: this._hubServersCache };
    }
    const res = await request("/api/mcp/hub/servers");
    if (res.ok) {
      this._hubServersCache = res.data;
    }
    return res;
  }

  // --- Queue (server-side, postmail) ---

  async _queueList(chatId) {
    const res = await request("/api/mail?state=active&limit=500");
    if (!res.ok) return res;
    const rawItems = res.data && res.data.items ? res.data.items : (Array.isArray(res.data) ? res.data : []);
    const allItems = Array.isArray(rawItems) ? rawItems : Object.values(rawItems);

    let chatItems = allItems;
    if (chatId) {
      chatItems = allItems.filter((it) => {
        const delivChat = it.deliver && it.deliver.chat_id;
        const condChat = it.condition && it.condition.chat_id;
        return delivChat === chatId || condChat === chatId;
      });
    }

    // "*" holds every item (the composer's All tab); a chat id holds that chat's items.
    const key = chatId || "*";
    this._queueItems.set(key, chatItems);
    this._notifyQueue(key);

    return { ok: true, data: chatItems };
  }

  // chatId "" queues a worker task for this thread; a chat id delivers the text into that chat.
  // condition_type/condition override the default (chat items wait for the chat to be idle).
  async _queueAdd(chatId, { text, source = "", model = "", effort = "", provider = "", attachments = [], when = {},
                            condition_type = "", condition = null, position = null } = {}) {
    let ctype = condition_type;
    let cond = condition;
    if (!ctype) {
      if (when && when.kind === "at") {
        ctype = "time";
        cond = { run_at: when.run_at, repeat: when.repeat || "once" };
      } else if (chatId) {
        ctype = "chat_idle";
        cond = { chat_id: chatId, source: (source || "").toLowerCase() };
      } else {
        ctype = "time";
        cond = { delay_seconds: 0, repeat: "once" };
      }
    }
    const payload = {
      role: chatId ? "Chat message" : "Queued task",
      prompt: text,
      condition_type: ctype,
      condition: cond || {},
      model: model || "",
      effort: effort || "",
    };
    if (provider) payload.provider = provider;
    if (position !== null && position !== undefined) payload.position = position;
    if (chatId) {
      payload.deliver = {
        kind: "chat",
        chat_id: chatId,
        source: (source || "").toLowerCase(),
        model: model || "",
        effort: effort || "",
        attachments: attachments || [],
      };
    }
    const res = await request("/api/mail", {
      method: "POST",
      body: JSON.stringify(payload),
    });
    if (res.ok && chatId) {
      this._queueList(chatId).catch(() => {});
    }
    return res;
  }

  async _queueEdit(mailId, fields = {}) {
    return request("/api/mail/edit", {
      method: "POST",
      body: JSON.stringify({ mail_id: mailId, updates: fields, ...fields }),
    });
  }

  async _queueCancel(mailId, reason = "Cancelled by user/agent") {
    return request("/api/mail/cancel", {
      method: "POST",
      body: JSON.stringify({ mail_id: mailId, reason }),
    });
  }

  async _queueSendNow(mailId) {
    const now = Math.floor(Date.now() / 1000);
    return this._queueEdit(mailId, {
      condition_type: "time",
      condition: {
        type: "time",
        run_at: now,
        repeat: "once",
      },
    });
  }

  // Refresh every watched queue once after a burst of events (or on reconnect / becoming visible).
  _refreshQueues() {
    clearTimeout(this._queueRefreshTimer);
    this._queueRefreshTimer = setTimeout(() => {
      this._queueRefreshTimer = 0;
      for (const key of Array.from(this._queueSubscribers.keys())) {
        this._queueList(key === "*" ? "" : key).catch(() => {});
      }
    }, QUEUE_EVENT_DEBOUNCE_MS);
  }

  _notifyQueue(chatId) {
    const subs = this._queueSubscribers.get(chatId);
    if (subs) {
      const items = this._queueItems.get(chatId) || [];
      for (const fn of Array.from(subs)) {
        try { fn(items); } catch (_) {}
      }
    }
  }

  _subscribeQueue(chatId, fn) {
    if (!this._queueSubscribers.has(chatId)) {
      this._queueSubscribers.set(chatId, new Set());
    }
    this._queueSubscribers.get(chatId).add(fn);
    return () => {
      const subs = this._queueSubscribers.get(chatId);
      if (subs) {
        subs.delete(fn);
        if (subs.size === 0) this._queueSubscribers.delete(chatId);
      }
    };
  }

  // --- Manifest Window (Task 5.2) ---

  _defaultManifestState() {
    return {
      eventsBySeq: new Map(),
      partialsById: new Map(),
      entitiesById: new Map(),
      pinned: new Set(), /* seqs loaded by loadOlderManifest: never evicted */
      minSeq: null,
      maxSeq: null,
      headSeq: null,
      hasOlder: false,
      hasNewer: false,
      cut: null,
    };
  }

  getManifestState(threadId) {
    if (!this._manifestStates.has(threadId)) {
      this._manifestStates.set(threadId, this._defaultManifestState());
    }
    return this._manifestStates.get(threadId);
  }

  async openManifestWindow(threadId, opts = {}) {
    const limit = opts.limit || 60;
    const fetcher = opts.fetcher || globalThis.fetch;
    const url = `/api/manifest?thread=${encodeURIComponent(threadId)}&limit=${encodeURIComponent(limit)}`;
    try {
      const res = await fetcher(url);
      if (!res || !res.ok) {
        const status = res ? res.status : "no_response";
        return { ok: false, error: `HTTP ${status}` };
      }
      const data = await res.json();
      const events = Array.isArray(data.events) ? data.events : [];
      const headSeqRaw = data.head_seq !== undefined ? data.head_seq : data.headSeq;
      const hasOlderRaw = data.has_older !== undefined ? data.has_older : (data.has_more !== undefined ? data.has_more : data.hasOlder);
      const hasNewerRaw = data.has_newer !== undefined ? data.has_newer : data.hasNewer;

      const state = this.getManifestState(threadId);
      state.starting = Boolean(data.starting);  // launched, transcript not written yet
      if (data.cut !== undefined) state.cut = data.cut || null;
      const nextEvents = new Map();
      for (const ev of events) {
        if (!ev || ev.seq === undefined || ev.seq === null) continue;
        const seq = Number(ev.seq);
        if (!Number.isFinite(seq)) continue;
        nextEvents.set(seq, ev);
      }
      const reachedBeginning = Boolean(state.pinned && state.pinned.size) && state.hasOlder === false;
      for (const seq of state.pinned || []) {
        if (!nextEvents.has(seq) && state.eventsBySeq.has(seq)) {
          nextEvents.set(seq, state.eventsBySeq.get(seq));
        }
      }
      state.eventsBySeq = nextEvents;
      this._recomputeSeqBounds(state);
      this._evictManifest(state);
      state.headSeq = headSeqRaw === null || headSeqRaw === undefined ? null : Number(headSeqRaw);
      if (state.headSeq !== null && !Number.isFinite(state.headSeq)) state.headSeq = null;
      state.hasOlder = !reachedBeginning && Boolean(hasOlderRaw) && (state.minSeq === null || state.minSeq > 1);
      state.hasNewer = Boolean(hasNewerRaw);
      return { ok: true, state, ...(typeof data.resolved_id === "string" && data.resolved_id ? { resolved_id: data.resolved_id } : {}) };
    } catch (err) {
      return { ok: false, error: err && err.message ? err.message : String(err) };
    }
  }

  subscribeManifest(threadId, listener) {
    if (typeof listener !== "function") return () => {};
    if (!this._manifestSubscribers.has(threadId)) {
      this._manifestSubscribers.set(threadId, new Set());
    }
    const subs = this._manifestSubscribers.get(threadId);
    subs.add(listener);
    return () => {
      const current = this._manifestSubscribers.get(threadId);
      if (current) {
        current.delete(listener);
        if (current.size === 0) this._manifestSubscribers.delete(threadId);
      }
    };
  }

  _notifyManifest(threadId, payload) {
    const subs = this._manifestSubscribers.get(threadId);
    if (!subs || subs.size === 0) return;
    for (const fn of Array.from(subs)) {
      try {
        fn(payload);
      } catch (_) {
        // Isolate listener errors
      }
    }
  }

  connectManifestStream(threadId, opts = {}) {
    this.closeManifestStream(threadId);
    const EventSourceCtor = opts.EventSource || globalThis.EventSource;
    if (typeof EventSourceCtor !== "function") {
      return { ok: false, error: "EventSource is not available" };
    }
    const setTimer = opts.setTimer || globalThis.setTimeout.bind(globalThis);
    const clearTimer = opts.clearTimer || globalThis.clearTimeout.bind(globalThis);

    const entry = {
      es: null,
      retryDelay: SSE_RETRY_DELAY_MS,
      retryTimer: null,
      closed: false,
      clearTimer,
    };
    this._manifestStreams.set(threadId, entry);

    const openStream = () => {
      if (entry.closed) return;
      const state = this.getManifestState(threadId);
      state.partialsById.clear();  // stale live partials don't survive a stream reconnect; replay rebuilds finals
      // No events held yet: live only. after_seq=0 replayed the whole history (200k+ frames) and froze the tab.
      const url = `/api/manifest/stream?thread=${encodeURIComponent(threadId)}` + (state.maxSeq == null ? "" : `&after_seq=${encodeURIComponent(state.maxSeq)}`);
      const es = new EventSourceCtor(url);
      entry.es = es;

      es.onopen = () => {
        if (entry.closed || entry.es !== es) return;
        entry.retryDelay = SSE_RETRY_DELAY_MS;
      };

      const onFrame = (event) => {
        if (entry.closed || entry.es !== es) return;
        let ev;
        try {
          ev = typeof event.data === "string" ? JSON.parse(event.data) : event.data;
        } catch (_) {
          return;
        }
        if (!ev || typeof ev !== "object") return;
        entry.retryDelay = SSE_RETRY_DELAY_MS;

        const curState = this.getManifestState(threadId);

        // A committed final supersedes an earlier streamed partial.  The server
        // sends {"event":"replace-partial","id":final_id,"replace_id":delta_id};
        // drop the partial so the same text is not shown twice.
        if (ev.event === "replace-partial") {
          const oldId = ev.replace_id != null ? ev.replace_id : ev.i;
          if (oldId != null) curState.partialsById.delete(String(oldId));
          this._applyManifest(this.get(threadId));
          this._notifyManifest(threadId, { kind: "delta", event: ev, state: curState });
          return;
        }

        const isPartial =
          event.type === "patch-by-id" ||
          ev.partial === true ||
          ev.type === "delta" ||
          ev.seq == null;
        if (isPartial) {
          if (ev.id != null) {
            curState.partialsById.set(ev.id, ev);
          }
          this._applyManifestSoon(threadId);
          this._notifyManifest(threadId, { kind: "delta", event: ev, state: curState });
          return;
        }

        const seq = Number(ev.seq);
        if (!Number.isFinite(seq)) return;
        // Reconnect replay can redeliver events already shown: eventsBySeq is keyed by seq (dedup).
        if (ev.id != null) {
          curState.partialsById.delete(String(ev.id));
        }
        this._putManifestEvent(curState, seq, ev);  // dedups by both seq and ev.id across resequences
        if (curState.minSeq === null || seq < curState.minSeq) curState.minSeq = seq;
        if (curState.maxSeq === null || seq > curState.maxSeq) curState.maxSeq = seq;
        if (curState.headSeq === null || seq > curState.headSeq) curState.headSeq = seq;
        if (ev.block && ev.block.entity_id) {
          curState.entitiesById.set(ev.block.entity_id, ev);
        }
        this._evictManifest(curState);
        this._applyManifestSoon(threadId);  // a burst re-derives turns once, not once per frame
        this._notifyManifest(threadId, { kind: "event", event: ev, state: curState });
      };

      es.onmessage = onFrame;
      if (typeof es.addEventListener === "function") {
        es.addEventListener("entry", onFrame);
        es.addEventListener("append", onFrame);
        es.addEventListener("patch-by-id", onFrame);
        es.addEventListener("tool_call_partial", onFrame);
        es.addEventListener("final", onFrame);
        es.addEventListener("reset", () => {
          if (entry.closed || entry.es !== es) return;
          this.openManifestWindow(threadId).catch(() => {});
        });
      }

      es.onerror = () => {
        if (entry.closed || entry.es !== es) return;
        try {
          es.close();
        } catch (_) {
          // ignore close errors
        }
        entry.es = null;
        if (entry.retryTimer !== null) return;
        const delay = entry.retryDelay;
        entry.retryDelay = Math.min(
          Math.round(entry.retryDelay * SSE_BACKOFF_FACTOR),
          SSE_BACKOFF_MAX_MS
        );
        entry.retryTimer = setTimer(() => {
          entry.retryTimer = null;
          if (!entry.closed) openStream();
        }, delay);
      };
    };

    entry.open = openStream;
    openStream();
    return { ok: true, state: this.getManifestState(threadId) };
  }

  /* Coming back to the page (tab shown, bfcache restore, frozen tab resumed, network back):
     a backgrounded tab's stream can be dropped without an error, so every open manifest
     stream reconnects at once from its last seq and catches up. Event-driven, no timer. */
  reviveManifestStreams() {
    for (const entry of this._manifestStreams.values()) {
      if (entry.closed || typeof entry.open !== "function") continue;
      if (entry.retryTimer !== null) {
        entry.clearTimer(entry.retryTimer);
        entry.retryTimer = null;
      }
      if (entry.es) {
        try { entry.es.close(); } catch (_) { /* ignore */ }
        entry.es = null;
      }
      entry.retryDelay = SSE_RETRY_DELAY_MS;
      entry.open();
    }
  }

  /* Hidden tab: drop every live manifest connection but keep its entry, so
     reviveManifestStreams() reconnects from the last seq when the tab shows again. */
  pauseManifestStreams() {
    for (const entry of this._manifestStreams.values()) {
      if (entry.retryTimer !== null) {
        entry.clearTimer(entry.retryTimer);
        entry.retryTimer = null;
      }
      if (entry.es) {
        try { entry.es.close(); } catch (_) { /* ignore */ }
        entry.es = null;
      }
    }
  }

  closeManifestStream(threadId) {
    const entry = this._manifestStreams.get(threadId);
    if (!entry) return;
    entry.closed = true;
    if (entry.retryTimer !== null) {
      entry.clearTimer(entry.retryTimer);
      entry.retryTimer = null;
    }
    if (entry.es) {
      try {
        entry.es.close();
      } catch (_) {
        // ignore close errors
      }
      entry.es = null;
    }
    this._manifestStreams.delete(threadId);
  }
}

const SubwayChat = new SubwayChatStore();

if (typeof window !== "undefined") {
  window.SubwayChat = SubwayChat;
}
if (typeof module === "object" && module.exports) {
  module.exports = { SubwayChatStore, SubwayChat };
}
