"""SSE streaming handlers for SubwayHUDHandler (extracted from hud_server.handlers)."""
from __future__ import annotations

import contextlib
import json
import os
import queue
import select
import threading
import time
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple

from network import pairing as pairing
import server as _s
import sse_stream
from hud_server import git_cache
from hud_server.helpers import _landing_diff


def _peer_frame_ok(*a, **k):
    from hud_server import handlers as _h
    return _h._peer_frame_ok(*a, **k)


def _replay_gap(since: int, oldest) -> bool:
    return since >= 0 and oldest is not None and oldest > 0 and since < oldest - 1


# SSE event name for live streaming tool-call partials.
TOOL_CALL_PARTIAL_EVENT = "tool_call"


def format_tool_call_partial(event: Dict[str, Any]) -> str:
    """Format a partial `tool_call` SSE frame for live tool-argument streaming.

    Guarantees `{type: "tool_call", id, tool, args_partial, input, streaming: True}`.
    """
    data = dict(event or {})
    data.setdefault("type", "tool_call")
    data["type"] = "tool_call"
    data.setdefault("kind", "tool_call")
    data["streaming"] = True
    if "args_partial" not in data:
        data["args_partial"] = data.get("input") or {}
    if "input" not in data:
        data["input"] = data.get("args_partial") or {}
    if data.get("id") is None and data.get("event_id") is not None:
        data["id"] = data.get("event_id")
    data.pop("event_id", None)
    # reuse manifest SSE serialization but name the event `tool_call`
    try:
        from manifest.sse import format_sse_event
        return format_sse_event(None, TOOL_CALL_PARTIAL_EVENT, data)
    except Exception:
        return f"event: {TOOL_CALL_PARTIAL_EVENT}\ndata: {json.dumps(data, separators=(',', ':'), default=str)}\n\n"


class StreamingMixin:
    """Server-Sent Events streaming endpoints mixed into SubwayHUDHandler."""

    def _stream_events(self) -> None:
        """Server-sent events via SSEBroadcaster (Roadmap Item 38a2): simultaneous events to multiple concurrent subscribers.

        A reconnecting client sends `Last-Event-ID` (or `?since=`); the frames it missed are
        replayed first, so a phone that was suspended for ten minutes loses nothing.
        """
        b = sse_stream.get_broadcaster()
        sub_q = b.subscribe()
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        since_raw = (self.headers.get("Last-Event-ID") or "").strip()
        if not since_raw:
            since_raw = (qs.get("since", [""])[0] or "").strip()
        try:
            since = int(since_raw)
        except (TypeError, ValueError):
            since = -1
        thread_spec = (qs.get("thread", [""])[0] or "").strip()
        poll_raw = (qs.get("poll_interval", [""])[0] or "").strip()
        try:
            poll_interval = max(0.01, float(poll_raw)) if poll_raw else 2.0
        except (TypeError, ValueError):
            poll_interval = 2.0
        min_interval = 0.01 if poll_raw else 2.0
        tail_stop = threading.Event() if thread_spec else None
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        cors = self._cors_origin()
        if cors:
            self.send_header("Access-Control-Allow-Origin", cors)
            self.send_header("Vary", "Origin")
        self._security_headers()
        self.end_headers()

        replay = b.replay_since(since) if since >= 0 else []
        init_msg = f"event: connect\ndata: {json.dumps({'status': 'connected', 'subscribers': b.subscriber_count(), 'replayed': len(replay), 'last_seq': b.last_seq(), 'gap': _replay_gap(since, b.oldest_seq())})}\n\n"
        try:
            self.wfile.write(init_msg.encode("utf-8"))
            for frame in replay:
                self.wfile.write(frame.encode("utf-8"))
            self.wfile.flush()
            if thread_spec and tail_stop is not None:
                def _emit_tail(frame: str) -> None:
                    try:
                        sub_q.put_nowait(frame)
                    except queue.Full:
                        pass
                threading.Thread(
                    target=sse_stream.tail_remote_thread,
                    args=(thread_spec, _emit_tail),
                    kwargs={"stop_event": tail_stop, "poll_interval": poll_interval, "min_interval": min_interval},
                    name="subway-thread-tail",
                    daemon=True,
                ).start()
            while True:
                try:
                    msg = sub_q.get(timeout=15.0)
                    self.wfile.write(msg.encode("utf-8"))
                    self.wfile.flush()
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            if tail_stop is not None:
                tail_stop.set()
            b.unsubscribe(sub_q)

    def _stream_manifest(self) -> None:
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        thread = (qs.get("thread", [""])[0] or "").strip()
        if not thread:
            self.send_json({"ok": False, "error": "thread is required"}, status=400)
            return
        after_raw = (qs.get("after_seq", [""])[0] or "").strip()
        last_id = (self.headers.get("Last-Event-ID") or "").strip() or after_raw or None

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        cors = self._cors_origin()
        if cors:
            self.send_header("Access-Control-Allow-Origin", cors)
            self.send_header("Vary", "Origin")
        self._security_headers()
        self.end_headers()

        try:
            head_seq = 0
            try:
                from manifest import index as _midx
                _seqs, _ = _midx._get_arrays(thread, base_dir=getattr(_s, "SUBWAY_DIR", None))
                if _seqs:
                    head_seq = int(_seqs[-1])
            except Exception:
                pass
            init_msg = f"event: connect\ndata: {json.dumps({'thread': thread, 'status': 'connected', 'head_seq': head_seq})}\n\n"
            self.wfile.write(init_msg.encode("utf-8"))
            if last_id is not None:
                try:
                    if int(last_id) > head_seq and head_seq > 0:
                        reset_msg = f"event: reset\ndata: {json.dumps({'thread': thread, 'head_seq': head_seq})}\n\n"
                        self.wfile.write(reset_msg.encode("utf-8"))
                except (TypeError, ValueError):
                    pass
            self.wfile.flush()
            from manifest.sse import stream_thread

            for frame in stream_thread(
                thread,
                last_event_id=last_id,
                base_dir=getattr(_s, "SUBWAY_DIR", None),
                keepalive_interval_s=15.0,
            ):
                pm = getattr(self, "_peer_manifest", None)
                if pm and not _peer_frame_ok(frame, pm == "decisions"):
                    continue
                self.wfile.write(frame.encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _stream_worker_log(self, query: Dict[str, List[str]]) -> None:
        """Live SSE for a worker log: a `log` event whenever the tail changes, `done` on terminal status."""
        wid = query.get("id", [""])[0]
        if not _s.WORKER_ID_RE.match(wid):
            self._deny(400, "invalid worker id")
            return

        archive_dir = _s._archive_dir()

        def _read_state() -> Tuple[str, Dict[str, object]]:
            meta = _s._load_worker(wid) or {}
            if not meta:
                arch_json = os.path.join(archive_dir, f"{wid}.json")
                if os.path.exists(arch_json):
                    with contextlib.suppress(Exception):
                        with open(arch_json, "r", encoding="utf-8") as af:
                            meta = json.load(af) or {}
            log_path = meta.get("log_file") or _s._log_file(wid)
            archived = os.path.join(archive_dir, f"{wid}.log")
            if not os.path.exists(log_path) and os.path.exists(archived):
                log_path = archived
            log = ""
            if os.path.exists(log_path):
                log = _s._log_tail(log_path, 200)
            else:
                for gz_path in (f"{log_path}.gz", os.path.join(archive_dir, f"{wid}.log.gz")):
                    if os.path.exists(gz_path):
                        import gzip
                        with contextlib.suppress(Exception):
                            with gzip.open(gz_path, "rt", encoding="utf-8", errors="replace") as gf:
                                log = "".join(gf.readlines()[-200:]).strip()
                        break
            payload = json.dumps({"id": wid, "log": log, "status": meta.get("status"),
                                  "exit_code": meta.get("exit_code")}, separators=(",", ":"))
            return log_path, meta, payload

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        cors = self._cors_origin()
        if cors:
            self.send_header("Access-Control-Allow-Origin", cors)
            self.send_header("Vary", "Origin")
        self._security_headers()
        self.end_headers()

        deadline = time.monotonic() + 900.0
        last_payload: Optional[str] = None
        last_sent = time.monotonic()
        terminal = {"completed", "failed", "stopped", "rejected", "cancelled", "error"}
        try:
            while time.monotonic() < deadline:
                try:
                    log_path, meta, payload = _read_state()
                except Exception:
                    log_path, meta, payload = "", {}, json.dumps({"id": wid, "log": "", "status": None,
                                                                 "exit_code": None}, separators=(",", ":"))
                if payload != last_payload:
                    self.wfile.write(f"event: log\ndata: {payload}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    last_payload = payload
                    last_sent = time.monotonic()
                elif time.monotonic() - last_sent >= 15.0:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    last_sent = time.monotonic()
                if meta.get("status") in terminal and payload == last_payload:
                    self.wfile.write(b"event: done\ndata: {}\n\n")
                    self.wfile.flush()
                    return
                fd = kq = None
                try:
                    if log_path and os.path.exists(log_path) and hasattr(select, "kqueue"):
                        fd = os.open(log_path, os.O_RDONLY)
                        kq = select.kqueue()
                        ev = select.kevent(fd, select.KQ_FILTER_VNODE,
                                           select.KQ_EV_ADD | select.KQ_EV_ENABLE,
                                           select.NOTE_WRITE | select.NOTE_EXTEND | select.NOTE_ATTRIB | select.NOTE_RENAME)
                        kq.control([ev], 0)
                        kq.control(None, 1, 1.0)
                    else:
                        time.sleep(0.5)
                finally:
                    if kq is not None:
                        with contextlib.suppress(Exception):
                            kq.close()
                    if fd is not None:
                        with contextlib.suppress(Exception):
                            os.close(fd)
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

    def _stream_diff(self, query: Dict[str, List[str]]) -> None:
        """Live SSE for the landing diff: a `diff` event whenever the patch changes."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        cors = self._cors_origin()
        if cors:
            self.send_header("Access-Control-Allow-Origin", cors)
            self.send_header("Vary", "Origin")
        self._security_headers()
        self.end_headers()

        deadline = time.monotonic() + 900.0
        last_payload: Optional[str] = None
        last_sent = time.monotonic()
        try:
            while time.monotonic() < deadline:
                code, body = _landing_diff(query)
                payload = json.dumps({**body, "status": code}, separators=(",", ":"))
                if payload != last_payload:
                    self.wfile.write(f"event: diff\ndata: {payload}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    last_payload = payload
                    last_sent = time.monotonic()
                elif time.monotonic() - last_sent >= 15.0:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    last_sent = time.monotonic()
                time.sleep(0.25)
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

    def _stream_diagnostics(self) -> None:
        """Live SSE for the diagnostics panel: a `diag` event whenever the sample changes."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        cors = self._cors_origin()
        if cors:
            self.send_header("Access-Control-Allow-Origin", cors)
            self.send_header("Vary", "Origin")
        self._security_headers()
        self.end_headers()

        from hud_server import diagnostics as _diag

        deadline = time.monotonic() + 900.0
        try:
            first = _diag.compute()
            last_at = float(_diag._cache.get("at") or 0.0)
            self.wfile.write(f"event: diag\ndata: {json.dumps(first, ensure_ascii=False, default=str)}\n\n".encode("utf-8"))
            self.wfile.flush()
            while time.monotonic() < deadline:
                d = _diag.wait_sample(last_at, timeout=15.0)
                if d is None:
                    self.wfile.write(b": ping\n\n")
                else:
                    last_at = float(_diag._cache.get("at") or last_at)
                    self.wfile.write(f"event: diag\ndata: {json.dumps(d, ensure_ascii=False, default=str)}\n\n".encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            return
