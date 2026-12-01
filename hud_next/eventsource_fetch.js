/* EventSource over fetch, inlined into the HUD page by the server (after the fetch shim).
   Native EventSource cannot send headers, so it authenticates only by cookie, and an IDE webview
   (an iframe under a vscode-webview:// top frame) drops the SameSite=Strict cookie as cross-site:
   every stream got 401 there and the HUD never went live. fetch() carries the page's header.
   Same API surface the HUD uses: onopen/onmessage/onerror, addEventListener, close, readyState,
   Last-Event-ID and retry: on reconnect, permanent failure on an HTTP error (as native does). */
(function () {
  "use strict";
  var Native = window.EventSource;
  if (!window.fetch || !window.ReadableStream || !window.TextDecoder || !window.AbortController) return;

  function emit(target, ev) {
    var h = target["on" + ev.type];
    if (typeof h === "function") {
      try { h.call(target, ev); } catch (e) { setTimeout(function () { throw e; }); }
    }
    var ls = (target._l[ev.type] || []).slice();
    for (var i = 0; i < ls.length; i++) {
      try { ls[i].call(target, ev); } catch (e2) { (function (x) { setTimeout(function () { throw x; }); })(e2); }
    }
  }

  function FetchEventSource(url, opts) {
    this.url = String(url);
    this.withCredentials = !!(opts && opts.withCredentials);
    this.readyState = 0;
    this.onopen = null; this.onmessage = null; this.onerror = null;
    this._l = {}; this._ctrl = null; this._last = ""; this._retry = 3000; this._closed = false; this._timer = 0;
    var self = this;
    setTimeout(function () { self._connect(); }, 0);
  }
  FetchEventSource.CONNECTING = 0; FetchEventSource.OPEN = 1; FetchEventSource.CLOSED = 2;
  var P = FetchEventSource.prototype;
  P.CONNECTING = 0; P.OPEN = 1; P.CLOSED = 2;

  P.addEventListener = function (type, fn) {
    if (typeof fn !== "function") return;
    var a = this._l[type] || (this._l[type] = []);
    if (a.indexOf(fn) < 0) a.push(fn);
  };
  P.removeEventListener = function (type, fn) {
    var a = this._l[type]; if (!a) return;
    var i = a.indexOf(fn); if (i >= 0) a.splice(i, 1);
  };
  P.dispatchEvent = function (ev) { emit(this, ev); return true; };

  P.close = function () {
    this._closed = true; this.readyState = 2;
    clearTimeout(this._timer);
    if (this._ctrl) { try { this._ctrl.abort(); } catch (_) {} }
  };

  P._fail = function (permanent) {
    if (this._closed) return;
    if (permanent) { this._closed = true; this.readyState = 2; emit(this, new Event("error")); return; }
    this.readyState = 0;
    emit(this, new Event("error"));
    if (this._closed) return;  // the handler closed it
    var self = this;
    this._timer = setTimeout(function () { self._connect(); }, this._retry);
  };

  P._connect = function () {
    if (this._closed) return;
    var self = this, ctrl = new AbortController();
    this._ctrl = ctrl; this.readyState = 0;
    var headers = { "Accept": "text/event-stream", "Cache-Control": "no-cache" };
    if (this._last) headers["Last-Event-ID"] = this._last;
    window.fetch(this.url, { headers: headers, signal: ctrl.signal, cache: "no-store",
                             credentials: this.withCredentials ? "include" : "same-origin" })
      .then(function (res) {
        if (self._closed) return;
        var ct = (res.headers.get("Content-Type") || "").toLowerCase();
        if (!res.ok || !res.body || ct.indexOf("text/event-stream") < 0) { self._fail(true); return; }
        self.readyState = 1;
        emit(self, new Event("open"));
        var reader = res.body.getReader(), dec = new TextDecoder(), buf = "", data = [], type = "";
        function line(l) {
          if (l === "") {
            if (data.length) {
              emit(self, new MessageEvent(type || "message", { data: data.join("\n"), lastEventId: self._last, origin: location.origin }));
            }
            data = []; type = "";
            return;
          }
          if (l.charAt(0) === ":") return;
          var i = l.indexOf(":"), f = i < 0 ? l : l.slice(0, i), v = i < 0 ? "" : l.slice(i + 1);
          if (v.charAt(0) === " ") v = v.slice(1);
          if (f === "data") data.push(v);
          else if (f === "event") type = v;
          else if (f === "id") { if (v.indexOf("\u0000") < 0) self._last = v; }
          else if (f === "retry") { var n = parseInt(v, 10); if (!isNaN(n) && n >= 0) self._retry = n; }
        }
        function pump() {
          return reader.read().then(function (r) {
            if (self._closed) return;
            if (r.done) { self._fail(false); return; }
            buf += dec.decode(r.value, { stream: true });
            var parts = buf.split(/\r\n|\r|\n/);
            buf = parts.pop();
            for (var k = 0; k < parts.length && !self._closed; k++) line(parts[k]);
            return pump();
          });
        }
        return pump();
      })
      .catch(function () { if (!self._closed) self._fail(false); });
  };

  FetchEventSource.Native = Native;
  window.EventSource = FetchEventSource;
})();
