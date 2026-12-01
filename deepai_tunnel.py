#!/usr/bin/env python3
"""DeepAI carrier tunnel: reach api.deepai.org on networks that break direct TLS.

Some carrier/ISP networks route IPv6 for api.deepai.org badly (or blackhole the
AWS ranges), so Node's 250ms Happy Eyeballs timeout kills the connection and the
DeepAI Code app / pi CLI go offline. The fix is a dumb TCP forwarder on
127.0.0.1:443 -> the same AWS IPs api.deepai.org resolves to, over pure IPv4,
with ZERO TLS termination: the client still verifies the real AWS certificate
end-to-end, so requests, routing and billing are byte-identical to a direct
connection — only the transport differs.

Manager CLI (no root needed):
    python3 deepai_tunnel.py status   # hosts entry / process / upstream health
    python3 deepai_tunnel.py prepare # copy the forwarder into ~/.subway/bin and
                                     # print the one-time sudo bootstrap command
    python3 deepai_tunnel.py command-off  # print the one-time sudo teardown
Forwarder (root, because port 443 needs it on macOS):
    sudo python3 deepai_tunnel.py --forward
"""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time

HOST = "api.deepai.org"
UPSTREAMS = ["32.189.151.119", "52.41.92.139", "32.187.202.68", "52.89.33.224"]
LISTEN = ("127.0.0.1", 443)
HOSTS_LINE = f"127.0.0.1 {HOST}"
HOSTS_BAK = "/etc/hosts.bak.subway-deepai"
PIDFILE = os.path.join(os.path.expanduser("~"), ".subway", "deepai_tunnel.pid")
LOG = os.path.join(os.path.expanduser("~"), ".subway", "deepai_tunnel.log")
BIN = os.path.join(os.path.expanduser("~"), ".subway", "bin", "deepai_tunnel.py")


# ---------------------------------------------------------------- forwarder
def _connect_upstream() -> socket.socket:
    last = None
    for host in UPSTREAMS:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(5.0)
            s.connect((host, 443))
            s.settimeout(None)
            return s
        except OSError as e:
            last = e
            try:
                s.close()
            except OSError:
                pass
    raise OSError(f"no upstream reachable: {last}")


def _pipe(src: socket.socket, dst: socket.socket) -> None:
    try:
        while True:
            d = src.recv(32768)
            if not d:
                break
            dst.sendall(d)
    except OSError:
        pass
    finally:
        for s in (src, dst):
            try:
                s.close()
            except OSError:
                pass


def forward() -> int:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(LISTEN)
    srv.listen(64)
    with open(LOG, "a", encoding="utf-8") as log:
        log.write(f"[{time.strftime('%F %T')}] forwarder up on {LISTEN[0]}:{LISTEN[1]}\n")
        log.flush()
        while True:
            try:
                client, _ = srv.accept()
            except OSError:
                continue
            try:
                up = _connect_upstream()
            except OSError as e:
                log.write(f"[{time.strftime('%F %T')}] upstream down: {e}\n")
                try:
                    client.close()
                except OSError:
                    pass
                continue
            threading.Thread(target=_pipe, args=(client, up), daemon=True).start()
            threading.Thread(target=_pipe, args=(up, client), daemon=True).start()


import threading  # noqa: E402  (used by forward())


# ---------------------------------------------------------------- manager
def _hosts_has_entry() -> bool:
    try:
        with open("/etc/hosts", "r", encoding="utf-8", errors="replace") as f:
            return any(re.match(rf"^\s*127\.0\.0\.1\s+{re.escape(HOST)}\s*$", ln) for ln in f)
    except OSError:
        return False


def _tunnel_pid() -> int:
    try:
        pid = int(open(PIDFILE, "r", encoding="utf-8").read().strip())
        os.kill(pid, 0)
        return pid
    except (OSError, ValueError):
        return 0


def _upstream_ok() -> bool:
    for host in UPSTREAMS:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(3.0)
            s.connect((host, 443))
            s.close()
            return True
        except OSError:
            continue
    return False


def _direct_ok() -> bool:
    """Can this machine reach api.deepai.org:443 without the tunnel?"""
    try:
        s = socket.create_connection((HOST, 443), timeout=4.0)
        s.close()
        return True
    except OSError:
        return False


def status() -> dict:
    return {
        "hosts_entry": _hosts_has_entry(),
        "running": bool(_tunnel_pid()),
        "pid": _tunnel_pid(),
        "upstream_ok": _upstream_ok(),
        "direct_ok": _direct_ok(),
        "log": LOG,
    }


def prepare() -> dict:
    """Copy the forwarder where sudo will run it from; return the bootstrap command."""
    os.makedirs(os.path.dirname(BIN), exist_ok=True)
    shutil.copyfile(os.path.abspath(__file__), BIN)
    sudo_cmd = (
        f"sudo cp /etc/hosts {HOSTS_BAK} && "
        f"grep -q '127.0.0.1[[:space:]]*{HOST}' /etc/hosts || echo '{HOSTS_LINE}' | sudo tee -a /etc/hosts >/dev/null; "
        f"sudo nohup python3 '{BIN}' --forward >>'{LOG}' 2>&1 & "
        f"sleep 1; pgrep -f 'deepai_tunnel.py --forward' | sudo tee '{PIDFILE}' >/dev/null; "
        f"sudo dscacheutil -flushcache; sudo killall -HUP mDNSResponder 2>/dev/null; echo TUNNEL_ON"
    )
    return {"prepared": os.path.exists(BIN), "bin": BIN, "command_on": sudo_cmd}


def command_off() -> dict:
    off = (
        f"sudo kill $(cat '{PIDFILE}') 2>/dev/null; "
        f"sudo cp /etc/hosts {HOSTS_BAK}.off 2>/dev/null; "
        f"sudo sed -i '' '/127\\.0\\.0\\.1[[:space:]]*{re.escape(HOST)}/d' /etc/hosts; "
        f"sudo dscacheutil -flushcache; sudo killall -HUP mDNSResponder 2>/dev/null; echo TUNNEL_OFF"
    )
    return {"command_off": off}


def main(argv: list) -> int:
    cmd = argv[1] if len(argv) > 1 else "status"
    if cmd == "--forward":
        return forward()
    if cmd == "status":
        print(json.dumps(status(), indent=1))
        return 0
    if cmd == "prepare":
        print(json.dumps(prepare(), indent=1))
        return 0
    if cmd == "command-off":
        print(json.dumps(command_off(), indent=1))
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
