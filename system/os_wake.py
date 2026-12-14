"""OS wake registration for Subway schedules.

Registers a one-shot OS wake ~lead_seconds before a schedule's next_run so
the machine can wake from sleep. The in-process scheduler remains the backup.

Platform dispatch is discovery-based via shutil.which (no hardcoded paths).
All public functions never raise and return structured dicts.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from typing import Any, Dict, Optional

_WAKES_FILE = "os_wakes.json"


def _server():
    try:
        import server
        return server
    except Exception:
        return None


def _subway_dir() -> str:
    srv = _server()
    if srv is not None and getattr(srv, "SUBWAY_DIR", None):
        return str(srv.SUBWAY_DIR)
    env = os.environ.get("SUBWAY_DIR")
    if env:
        return env
    return os.path.join(os.path.expanduser("~"), ".subway")


def _wakes_path() -> str:
    return os.path.join(_subway_dir(), _WAKES_FILE)


def _load_wakes() -> Dict[str, Any]:
    path = _wakes_path()
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_wakes(data: Dict[str, Any]) -> None:
    path = _wakes_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".os_wakes-", suffix=".tmp", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, sort_keys=True)
        os.replace(tmp, path)
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass


def _result(ok: bool, backend: str, wake_at: Optional[float], error: Optional[str]) -> Dict[str, Any]:
    return {"ok": bool(ok), "backend": str(backend or ""), "wake_at": wake_at, "error": error}


def _target_wake(wake_ts: float, lead_seconds: int) -> float:
    now = time.time()
    try:
        ts = float(wake_ts)
    except Exception:
        ts = now
    try:
        lead = int(lead_seconds)
    except Exception:
        lead = 60
    if lead < 0:
        lead = 0
    return max(now, ts - lead)


def _fmt_pmset(ts: float) -> str:
    # pmset schedule wake "MM/dd/yy HH:mm:ss"
    return datetime.fromtimestamp(float(ts)).strftime("%m/%d/%y %H:%M:%S")


def _run(cmd, **kwargs):
    kw = {"capture_output": True, "text": True}
    kw.update(kwargs)
    return subprocess.run(cmd, **kw)


# --- darwin ---

def _schedule_darwin(schedule_id: str, wake_at: float) -> Dict[str, Any]:
    pmset = shutil.which("pmset")
    if not pmset:
        return _result(False, "pmset", None, "pmset not found")
    ts_str = _fmt_pmset(wake_at)
    try:
        # Cancel previous wake for this schedule if we know it
        wakes = _load_wakes()
        prev = wakes.get(schedule_id)
        if isinstance(prev, dict) and prev.get("pmset_ts"):
            try:
                _run([pmset, "schedule", "cancel", "wake", str(prev["pmset_ts"])])
            except Exception:
                pass
        r = _run([pmset, "schedule", "wake", ts_str])
        if r.returncode != 0:
            err = (r.stderr or r.stdout or "").strip() or f"pmset exited {r.returncode}"
            return _result(False, "pmset", wake_at, err)
        wakes = _load_wakes()
        wakes[schedule_id] = {"wake_at": wake_at, "pmset_ts": ts_str, "backend": "pmset"}
        _save_wakes(wakes)
        return _result(True, "pmset", wake_at, None)
    except PermissionError as e:
        return _result(False, "pmset", wake_at, str(e))
    except Exception as e:
        return _result(False, "pmset", wake_at, str(e))


def _cancel_darwin(schedule_id: str) -> Dict[str, Any]:
    pmset = shutil.which("pmset")
    wakes = _load_wakes()
    prev = wakes.get(schedule_id)
    ts_str = None
    if isinstance(prev, dict):
        ts_str = prev.get("pmset_ts")
    if not pmset:
        if schedule_id in wakes:
            wakes.pop(schedule_id, None)
            _save_wakes(wakes)
        return _result(False, "pmset", None, "pmset not found")
    try:
        if ts_str:
            r = _run([pmset, "schedule", "cancel", "wake", str(ts_str)])
            if r.returncode != 0:
                err = (r.stderr or r.stdout or "").strip() or f"pmset exited {r.returncode}"
                wakes.pop(schedule_id, None)
                _save_wakes(wakes)
                return _result(False, "pmset", None, err)
        wakes.pop(schedule_id, None)
        _save_wakes(wakes)
        return _result(True, "pmset", None, None)
    except PermissionError as e:
        return _result(False, "pmset", None, str(e))
    except Exception as e:
        return _result(False, "pmset", None, str(e))


# --- windows ---

def _ps_quote(s: str) -> str:
    return "'" + str(s).replace("'", "''") + "'"


def _schedule_windows(schedule_id: str, wake_at: float) -> Dict[str, Any]:
    task_name = f"SubwayWake_{schedule_id}"
    ps = shutil.which("powershell") or shutil.which("pwsh")
    schtasks = shutil.which("schtasks")
    dt = datetime.fromtimestamp(float(wake_at))
    date_s = dt.strftime("%Y-%m-%d")
    time_s = dt.strftime("%H:%M:%S")
    # Prefer PowerShell for WakeToRun
    if ps:
        ps_script = (
            f"$tn={_ps_quote(task_name)};"
            f"try{{Unregister-ScheduledTask -TaskName $tn -Confirm:$false -ErrorAction SilentlyContinue}}catch{{}};"
            f"$action=New-ScheduledTaskAction -Execute 'cmd.exe' -Argument '/c exit 0';"
            f"$trigger=New-ScheduledTaskTrigger -Once -At ([datetime]::Parse({_ps_quote(dt.strftime('%Y-%m-%dT%H:%M:%S'))}));"
            f"$settings=New-ScheduledTaskSettingsSet -WakeToRun -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable;"
            f"Register-ScheduledTask -TaskName $tn -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null"
        )
        try:
            r = _run([ps, "-NoProfile", "-NonInteractive", "-Command", ps_script])
            if r.returncode != 0:
                err = (r.stderr or r.stdout or "").strip() or f"powershell exited {r.returncode}"
                # fall through to schtasks if available
                if not schtasks:
                    return _result(False, "powershell", wake_at, err)
            else:
                wakes = _load_wakes()
                wakes[schedule_id] = {"wake_at": wake_at, "task_name": task_name, "backend": "powershell"}
                _save_wakes(wakes)
                return _result(True, "powershell", wake_at, None)
        except Exception as e:
            if not schtasks:
                return _result(False, "powershell", wake_at, str(e))
    if schtasks:
        try:
            sd = dt.strftime("%m/%d/%Y")
            st = dt.strftime("%H:%M:%S")
            cmd = [schtasks, "/Create", "/F", "/SC", "ONCE", "/SD", sd, "/ST", st,
                   "/TN", task_name, "/TR", "cmd.exe /c exit 0"]
            r = _run(cmd)
            if r.returncode != 0:
                err = (r.stderr or r.stdout or "").strip() or f"schtasks exited {r.returncode}"
                return _result(False, "schtasks", wake_at, err)
            wakes = _load_wakes()
            wakes[schedule_id] = {"wake_at": wake_at, "task_name": task_name, "backend": "schtasks"}
            _save_wakes(wakes)
            return _result(True, "schtasks", wake_at, None)
        except Exception as e:
            return _result(False, "schtasks", wake_at, str(e))
    return _result(False, "windows", None, "no powershell/pwsh or schtasks found")


def _cancel_windows(schedule_id: str) -> Dict[str, Any]:
    task_name = f"SubwayWake_{schedule_id}"
    wakes = _load_wakes()
    prev = wakes.get(schedule_id)
    if isinstance(prev, dict):
        task_name = str(prev.get("task_name", task_name))
    ps = shutil.which("powershell") or shutil.which("pwsh")
    schtasks = shutil.which("schtasks")
    errors = []
    ok_any = False
    if ps:
        ps_script = f"Unregister-ScheduledTask -TaskName {_ps_quote(task_name)} -Confirm:$false -ErrorAction SilentlyContinue"
        try:
            r = _run([ps, "-NoProfile", "-NonInteractive", "-Command", ps_script])
            if r.returncode == 0:
                ok_any = True
            else:
                errors.append((r.stderr or r.stdout or "").strip())
        except Exception as e:
            errors.append(str(e))
    if schtasks and not ok_any:
        try:
            r = _run([schtasks, "/Delete", "/TN", task_name, "/F"])
            if r.returncode == 0:
                ok_any = True
            else:
                errors.append((r.stderr or r.stdout or "").strip())
        except Exception as e:
            errors.append(str(e))
    if not ps and not schtasks:
        if schedule_id in wakes:
            wakes.pop(schedule_id, None)
            _save_wakes(wakes)
        return _result(False, "windows", None, "no powershell/pwsh or schtasks found")
    wakes.pop(schedule_id, None)
    _save_wakes(wakes)
    if ok_any or not errors:
        return _result(True, "powershell" if ps else "schtasks", None, None)
    return _result(False, "powershell" if ps else "schtasks", None, "; ".join([e for e in errors if e]) or "cancel failed")


# --- linux ---

def _schedule_linux_rtcwake(schedule_id: str, wake_at: float, rtcwake: str) -> Dict[str, Any]:
    try:
        ts = str(int(float(wake_at)))
        cmd = [rtcwake, "-m", "no", "-t", ts]
        r = _run(cmd)
        if r.returncode != 0:
            err = (r.stderr or r.stdout or "").strip() or f"rtcwake exited {r.returncode}"
            return _result(False, "rtcwake", wake_at, err)
        wakes = _load_wakes()
        wakes[schedule_id] = {"wake_at": wake_at, "backend": "rtcwake"}
        _save_wakes(wakes)
        return _result(True, "rtcwake", wake_at, None)
    except Exception as e:
        return _result(False, "rtcwake", wake_at, str(e))


def _schedule_linux(schedule_id: str, wake_at: float) -> Dict[str, Any]:
    systemd_run = shutil.which("systemd-run")
    rtcwake = shutil.which("rtcwake")
    if systemd_run:
        try:
            when = datetime.fromtimestamp(float(wake_at)).strftime("%Y-%m-%d %H:%M:%S")
            unit = f"subway-wake-{schedule_id}".replace("/", "-")
            cmd = [systemd_run, "--unit", unit,
                   "--timer-property=WakeSystem=true",
                   "--on-calendar", when,
                   "/bin/true"]
            r = _run(cmd)
            if r.returncode != 0:
                err = (r.stderr or r.stdout or "").strip() or f"systemd-run exited {r.returncode}"
                cmd2 = [systemd_run,
                        "--unit", unit,
                        "--timer-property=WakeSystem=true",
                        "--on-calendar", when,
                        "/bin/true"]
                r2 = _run(cmd2)
                if r2.returncode != 0:
                    err2 = (r2.stderr or r2.stdout or "").strip() or err
                    if rtcwake:
                        return _schedule_linux_rtcwake(schedule_id, wake_at, rtcwake)
                    return _result(False, "systemd-run", wake_at, err2)
                wakes = _load_wakes()
                wakes[schedule_id] = {"wake_at": wake_at, "backend": "systemd-run", "unit": unit, "user": False}
                _save_wakes(wakes)
                return _result(True, "systemd-run", wake_at, None)
            wakes = _load_wakes()
            wakes[schedule_id] = {"wake_at": wake_at, "backend": "systemd-run", "unit": unit, "user": True}
            _save_wakes(wakes)
            return _result(True, "systemd-run", wake_at, None)
        except Exception as e:
            if rtcwake:
                return _schedule_linux_rtcwake(schedule_id, wake_at, rtcwake)
            return _result(False, "systemd-run", wake_at, str(e))
    if rtcwake:
        return _schedule_linux_rtcwake(schedule_id, wake_at, rtcwake)
    return _result(False, "linux", None, "no systemd-run or rtcwake found")


def _cancel_linux(schedule_id: str) -> Dict[str, Any]:
    wakes = _load_wakes()
    prev = wakes.get(schedule_id) if isinstance(wakes.get(schedule_id), dict) else {}
    backend = str(prev.get("backend") or "")
    if backend == "systemd-run":
        unit = str(prev.get("unit") or f"subway-wake-{schedule_id}").replace("/", "-")
        systemctl = shutil.which("systemctl")
        try:
            if systemctl:
                cmd = [systemctl]
                if prev.get("user"):
                    cmd.append("--user")
                cmd += ["stop", f"{unit}.timer"]
                _run(cmd)
                cmd2 = [systemctl]
                if prev.get("user"):
                    cmd2.append("--user")
                cmd2 += ["reset-failed", f"{unit}.service", f"{unit}.timer"]
                _run(cmd2)
            wakes.pop(schedule_id, None)
            _save_wakes(wakes)
            return _result(True, "systemd-run", None, None)
        except Exception as e:
            wakes.pop(schedule_id, None)
            _save_wakes(wakes)
            return _result(False, "systemd-run", None, str(e))
    if backend == "rtcwake":
        rtcwake = shutil.which("rtcwake")
        try:
            if rtcwake:
                _run([rtcwake, "-m", "disable"])
        except Exception:
            pass
        wakes.pop(schedule_id, None)
        _save_wakes(wakes)
        return _result(True, "rtcwake", None, None)
    if schedule_id in wakes:
        wakes.pop(schedule_id, None)
        _save_wakes(wakes)
    return _result(True, backend or "linux", None, None)


# --- public API ---

def schedule_wake(schedule_id: str, wake_ts: float, lead_seconds: int = 60) -> Dict[str, Any]:
    try:
        sid = str(schedule_id or "").strip()
        if not sid:
            return _result(False, "", None, "missing schedule_id")
        wake_at = _target_wake(wake_ts, lead_seconds)
        plat = sys.platform
        if plat == "darwin":
            return _schedule_darwin(sid, wake_at)
        if plat == "win32":
            return _schedule_windows(sid, wake_at)
        if plat.startswith("linux"):
            return _schedule_linux(sid, wake_at)
        return _result(False, plat or "unknown", None, f"unsupported platform: {plat}")
    except Exception as e:
        return _result(False, str(getattr(sys, "platform", "")), None, str(e))


def cancel_wake(schedule_id: str) -> Dict[str, Any]:
    try:
        sid = str(schedule_id or "").strip()
        if not sid:
            return _result(False, "", None, "missing schedule_id")
        plat = sys.platform
        if plat == "darwin":
            return _cancel_darwin(sid)
        if plat == "win32":
            return _cancel_windows(sid)
        if plat.startswith("linux"):
            return _cancel_linux(sid)
        wakes = _load_wakes()
        if sid in wakes:
            wakes.pop(sid, None)
            _save_wakes(wakes)
        return _result(False, plat or "unknown", None, f"unsupported platform: {plat}")
    except Exception as e:
        return _result(False, str(getattr(sys, "platform", "")), None, str(e))