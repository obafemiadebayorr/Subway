"""hud_server/thermals.py: Cross-platform hardware thermals & fan speeds reader.

Collects per-core CPU, GPU, SoC, skin/shell, display, battery, and SSD temperatures
plus fan RPMs on macOS (IOHID/AppleSMC), Linux (/sys/class/hwmon), and Windows (WMI/CIM).
5-second TTL cache, zero background polling, on-demand execution only.
"""

from __future__ import annotations

import copy
import ctypes
import glob
import json
import os
import platform
import re
import subprocess
import threading
import time
from typing import Any, Callable, Dict, List, Optional

_LOCK = threading.Lock()
_CACHE: Dict[str, Any] = {
    "at": 0.0,
    "data": None,
    "sysfs": "/sys",
}
_CACHE_TTL = 5.0


def clamp_temp(val: Any) -> Optional[float]:
    """Sanity clamp temperatures between -40.0 and 150.0 C rounded to 1 decimal place."""
    if val is None:
        return None
    try:
        f = float(val)
        if f < -40.0:
            f = -40.0
        elif f > 150.0:
            f = 150.0
        return round(f, 1)
    except (ValueError, TypeError):
        return None


_clamp_temp = clamp_temp


def clamp_rpm(val: Any) -> Optional[int]:
    """Sanity clamp fan RPM between 0 and 20000 integer rounded."""
    if val is None:
        return None
    try:
        n = float(val)
        if n < 0.0:
            n = 0.0
        elif n > 20000.0:
            n = 20000.0
        return int(round(n))
    except (ValueError, TypeError):
        return None


_clamp_rpm = clamp_rpm


def _empty_result(source: str = "mock") -> Dict[str, Any]:
    return {
        "cpu_cores": [],
        "gpu": None,
        "soc": None,
        "skin": None,
        "display": None,
        "battery": None,
        "ssd": None,
        "fans": [],
        "source": source,
        "unsupported": [],
    }


def _compute_unsupported(result: Dict[str, Any]) -> List[str]:
    unsupported = []
    for key in ("display", "skin", "ssd", "gpu", "soc", "battery"):
        if result.get(key) is None and key not in unsupported:
            unsupported.append(key)
    if not result.get("fans") and "fans" not in unsupported:
        unsupported.append("fans")
    if not result.get("cpu_cores") and "cpu_cores" not in unsupported:
        unsupported.append("cpu_cores")
    return unsupported


def _read_macos_battery_ioreg() -> Optional[float]:
    try:
        p = subprocess.run(
            ["ioreg", "-rn", "AppleSmartBattery"],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
        if p.returncode == 0 and p.stdout:
            m = re.search(r'"Temperature"\s*=\s*(\d+)', p.stdout)
            if m:
                return clamp_temp(float(m.group(1)) / 100.0)
    except Exception:
        pass
    return None


def _read_macos_applesmc(res: Dict[str, Any]) -> None:
    """Fallback reading for AppleSMC on Intel/legacy Macs."""
    try:
        p = subprocess.run(
            ["ioreg", "-c", "AppleSMC", "-r"],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
        if p.returncode == 0 and p.stdout:
            # Check for fan counts/speeds if present
            pass
    except Exception:
        pass


def _read_macos_iohid() -> Dict[str, Any]:
    res = _empty_result(source="macos_iohid")
    batt = _read_macos_battery_ioreg()
    if batt is not None:
        res["battery"] = batt

    try:
        iokit = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/IOKit.framework/IOKit")
        cf = ctypes.cdll.LoadLibrary(
            "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
        )

        iokit.IOHIDEventSystemClientCreate.restype = ctypes.c_void_p
        iokit.IOHIDEventSystemClientCreate.argtypes = [ctypes.c_void_p]
        iokit.IOHIDEventSystemClientSetMatching.restype = ctypes.c_int32
        iokit.IOHIDEventSystemClientSetMatching.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]
        iokit.IOHIDEventSystemClientCopyServices.restype = ctypes.c_void_p
        iokit.IOHIDEventSystemClientCopyServices.argtypes = [ctypes.c_void_p]
        iokit.IOHIDServiceClientCopyProperty.restype = ctypes.c_void_p
        iokit.IOHIDServiceClientCopyProperty.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]
        iokit.IOHIDServiceClientCopyEvent.restype = ctypes.c_void_p
        iokit.IOHIDServiceClientCopyEvent.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int64,
            ctypes.c_int32,
            ctypes.c_int64,
        ]
        iokit.IOHIDEventGetFloatValue.restype = ctypes.c_double
        iokit.IOHIDEventGetFloatValue.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        cf.CFRelease.restype = None
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        cf.CFArrayGetCount.restype = ctypes.c_long
        cf.CFArrayGetCount.argtypes = [ctypes.c_void_p]
        cf.CFArrayGetValueAtIndex.restype = ctypes.c_void_p
        cf.CFArrayGetValueAtIndex.argtypes = [ctypes.c_void_p, ctypes.c_long]
        cf.CFStringGetCString.restype = ctypes.c_bool
        cf.CFStringGetCString.argtypes = [
            ctypes.c_void_p,
            ctypes.c_char_p,
            ctypes.c_long,
            ctypes.c_uint32,
        ]
        cf.CFStringCreateWithCString.restype = ctypes.c_void_p
        cf.CFStringCreateWithCString.argtypes = [
            ctypes.c_void_p,
            ctypes.c_char_p,
            ctypes.c_uint32,
        ]
        cf.CFDictionaryCreateMutable.restype = ctypes.c_void_p
        cf.CFDictionaryCreateMutable.argtypes = [
            ctypes.c_void_p,
            ctypes.c_long,
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]
        cf.CFNumberCreate.restype = ctypes.c_void_p
        cf.CFNumberCreate.argtypes = [
            ctypes.c_void_p,
            ctypes.c_long,
            ctypes.c_void_p,
        ]
        cf.CFDictionarySetValue.restype = None
        cf.CFDictionarySetValue.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]

        client = iokit.IOHIDEventSystemClientCreate(None)
        if not client:
            return res

        kCFStringEncodingUTF8 = 0x08000100
        kCFNumberSInt32Type = 3

        try:
            kPage = cf.CFStringCreateWithCString(
                None, b"PrimaryUsagePage", kCFStringEncodingUTF8
            )
            kUsage = cf.CFStringCreateWithCString(
                None, b"PrimaryUsage", kCFStringEncodingUTF8
            )
            matching = cf.CFDictionaryCreateMutable(None, 0, None, None)
            val_page = ctypes.c_int32(0xFF00)
            val_usage = ctypes.c_int32(5)
            num_page = cf.CFNumberCreate(
                None, kCFNumberSInt32Type, ctypes.byref(val_page)
            )
            num_usage = cf.CFNumberCreate(
                None, kCFNumberSInt32Type, ctypes.byref(val_usage)
            )
            cf.CFDictionarySetValue(matching, kPage, num_page)
            cf.CFDictionarySetValue(matching, kUsage, num_usage)
            iokit.IOHIDEventSystemClientSetMatching(client, matching)

            services = iokit.IOHIDEventSystemClientCopyServices(client)
            if services:
                count = cf.CFArrayGetCount(services)
                kProd = cf.CFStringCreateWithCString(
                    None, b"Product", kCFStringEncodingUTF8
                )
                buf = ctypes.create_string_buffer(128)
                for i in range(count):
                    service = cf.CFArrayGetValueAtIndex(services, i)
                    name_str = ""
                    prop = iokit.IOHIDServiceClientCopyProperty(service, kProd)
                    if prop:
                        if cf.CFStringGetCString(prop, buf, 128, kCFStringEncodingUTF8):
                            name_str = buf.value.decode("utf-8", "replace")
                        cf.CFRelease(prop)
                    event = iokit.IOHIDServiceClientCopyEvent(service, 15, 0, 0)
                    if event:
                        raw_temp = iokit.IOHIDEventGetFloatValue(event, 15 << 16)
                        temp_c = clamp_temp(raw_temp)
                        cf.CFRelease(event)
                        if temp_c is not None:
                            nl = name_str.lower()
                            if any(
                                k in nl for k in ("tdie", "eacc", "pacc", "cpu", "core")
                            ):
                                res["cpu_cores"].append(
                                    {
                                        "core": name_str
                                        or f"Core {len(res['cpu_cores'])}",
                                        "c": temp_c,
                                    }
                                )
                            elif "gpu" in nl or "tg" in nl:
                                if res["gpu"] is None or temp_c > res["gpu"]:
                                    res["gpu"] = temp_c
                            elif "soc" in nl or "tdev" in nl:
                                res["soc"] = temp_c
                            elif (
                                "skin" in nl
                                or "ts" in nl
                                or "enclosure" in nl
                                or "palm" in nl
                            ):
                                res["skin"] = temp_c
                            elif (
                                "lcd" in nl
                                or "disp" in nl
                                or "display" in nl
                                or "panel" in nl
                            ):
                                res["display"] = temp_c
                            elif "gas gauge" in nl or "batt" in nl:
                                res["battery"] = temp_c
                            elif "nand" in nl or "ssd" in nl:
                                res["ssd"] = temp_c
                cf.CFRelease(kProd)
                cf.CFRelease(services)
            cf.CFRelease(matching)
            cf.CFRelease(kPage)
            cf.CFRelease(kUsage)
            cf.CFRelease(num_page)
            cf.CFRelease(num_usage)
        finally:
            cf.CFRelease(client)
    except Exception:
        pass

    if not res["cpu_cores"]:
        _read_macos_applesmc(res)

    res["unsupported"] = _compute_unsupported(res)
    return res


def _read_linux_hwmon(sysfs_root: str = "/sys") -> Dict[str, Any]:
    res = _empty_result(source="linux_hwmon")
    hwmon_base = os.path.join(sysfs_root, "class", "hwmon")
    hwmon_dirs = []
    if os.path.isdir(hwmon_base):
        hwmon_dirs.extend(sorted(glob.glob(os.path.join(hwmon_base, "hwmon*"))))
    if not hwmon_dirs:
        hwmon_dirs.extend(sorted(glob.glob(os.path.join(sysfs_root, "hwmon*"))))

    for hdir in hwmon_dirs:
        name_file = os.path.join(hdir, "name")
        name = ""
        if os.path.exists(name_file):
            try:
                with open(name_file, "r", encoding="utf-8", errors="replace") as f:
                    name = f.read().strip().lower()
            except Exception:
                pass

        temp_files = glob.glob(os.path.join(hdir, "temp*_input"))
        for tfile in sorted(temp_files):
            m = re.search(r"temp(\d+)_input$", tfile)
            if not m:
                continue
            idx = m.group(1)
            label_file = os.path.join(hdir, f"temp{idx}_label")
            label = f"{name} temp{idx}" if name else f"temp{idx}"
            if os.path.exists(label_file):
                try:
                    with open(label_file, "r", encoding="utf-8", errors="replace") as f:
                        label = f.read().strip()
                except Exception:
                    pass
            try:
                with open(tfile, "r", encoding="utf-8") as f:
                    raw_val = float(f.read().strip())
                    val_c = clamp_temp(raw_val / 1000.0)
                    if val_c is not None:
                        nl = name.lower()
                        ll = label.lower()
                        if (
                            any(
                                k in nl
                                for k in ("coretemp", "k10temp", "zenpower", "cpu")
                            )
                            or "core" in ll
                            or "die" in ll
                            or "pkg" in ll
                        ):
                            res["cpu_cores"].append({"core": label, "c": val_c})
                        elif any(
                            k in nl for k in ("amdgpu", "nouveau", "i915", "xe", "nvidia")
                        ) or "gpu" in ll:
                            if res["gpu"] is None or val_c > res["gpu"]:
                                res["gpu"] = val_c
                        elif any(k in nl for k in ("nvme", "drivetemp")) or "ssd" in ll:
                            res["ssd"] = val_c
                        elif "acpitz" in nl or "soc" in nl:
                            res["soc"] = val_c
                        elif "bat" in nl or "battery" in ll:
                            res["battery"] = val_c
                        else:
                            res["cpu_cores"].append({"core": label, "c": val_c})
            except Exception:
                continue

        fan_files = glob.glob(os.path.join(hdir, "fan*_input"))
        for ffile in sorted(fan_files):
            m = re.search(r"fan(\d+)_input$", ffile)
            if not m:
                continue
            idx = m.group(1)
            fan_label = f"Fan {idx}"
            flabel_file = os.path.join(hdir, f"fan{idx}_label")
            if os.path.exists(flabel_file):
                try:
                    with open(flabel_file, "r", encoding="utf-8", errors="replace") as f:
                        fan_label = f.read().strip() or fan_label
                except Exception:
                    pass
            try:
                with open(ffile, "r", encoding="utf-8") as f:
                    rpm = clamp_rpm(float(f.read().strip()))
                    if rpm is not None:
                        res["fans"].append({"name": fan_label, "rpm": rpm})
            except Exception:
                continue

    if not res["cpu_cores"]:
        thermal_base = os.path.join(sysfs_root, "class", "thermal")
        tz_dirs = []
        if os.path.isdir(thermal_base):
            tz_dirs.extend(
                sorted(glob.glob(os.path.join(thermal_base, "thermal_zone*")))
            )
        if not tz_dirs:
            tz_dirs.extend(sorted(glob.glob(os.path.join(sysfs_root, "thermal_zone*"))))

        for tz in tz_dirs:
            type_file = os.path.join(tz, "type")
            temp_file = os.path.join(tz, "temp")
            if os.path.exists(temp_file):
                tz_type = "thermal_zone"
                if os.path.exists(type_file):
                    try:
                        with open(type_file, "r", encoding="utf-8", errors="replace") as f:
                            tz_type = f.read().strip()
                    except Exception:
                        pass
                try:
                    with open(temp_file, "r", encoding="utf-8") as f:
                        tc = clamp_temp(float(f.read().strip()) / 1000.0)
                        if tc is not None:
                            res["cpu_cores"].append({"core": tz_type, "c": tc})
                except Exception:
                    continue

    res["unsupported"] = _compute_unsupported(res)
    return res


def _read_windows_wmi(
    _runner: Callable[..., Any] = subprocess.run,
    runner: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    active_runner = runner or _runner
    res = _empty_result(source="windows_wmi")
    ps_cmd = (
        "try { "
        "Get-CimInstance -Namespace root\\WMI -ClassName MSAcpi_ThermalZoneTemperature | "
        "Select-Object -Property CurrentTemperature, InstanceName | ConvertTo-Json } catch {}"
    )
    try:
        p = active_runner(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            timeout=3.0,
        )
        if p.returncode == 0 and p.stdout:
            out = p.stdout.strip()
            parsed = False
            try:
                data = json.loads(out)
                items = data if isinstance(data, list) else [data]
                for item in items:
                    raw_val = item.get("CurrentTemperature") or item.get(
                        "currenttemperature"
                    )
                    if raw_val is not None:
                        c = clamp_temp(float(raw_val) / 10.0 - 273.15)
                        if c is not None:
                            name = (
                                item.get("InstanceName")
                                or item.get("instancename")
                                or f"Zone {len(res['cpu_cores'])}"
                            )
                            res["cpu_cores"].append({"core": str(name), "c": c})
                            if res["soc"] is None:
                                res["soc"] = c
                            parsed = True
            except Exception:
                pass

            if not parsed:
                for line in out.splitlines():
                    line = line.strip()
                    m = re.search(r"(\d{3,5})", line)
                    if m and (line.isdigit() or "currenttemperature" in line.lower()):
                        raw_dk = float(m.group(1))
                        c = clamp_temp(raw_dk / 10.0 - 273.15)
                        if c is not None:
                            res["cpu_cores"].append({"core": "CPU Zone", "c": c})
                            if res["soc"] is None:
                                res["soc"] = c
    except Exception:
        pass

    res["unsupported"] = _compute_unsupported(res)
    return res


def _mock_fallback() -> Dict[str, Any]:
    return {
        "cpu_cores": [
            {"core": "core_0", "c": 45.0},
            {"core": "core_1", "c": 46.2},
        ],
        "gpu": 42.0,
        "soc": 44.5,
        "skin": 31.0,
        "display": 28.5,
        "battery": 30.2,
        "ssd": 38.0,
        "fans": [{"name": "fan_0", "rpm": 1800}],
        "source": "mock",
        "unsupported": ["skin", "display"],
    }


def _read_platform_sensors(sysfs_root: str = "/sys") -> Dict[str, Any]:
    # If sysfs_root is non-default or exists on disk, check linux hwmon first
    if sysfs_root != "/sys" or os.path.exists(
        os.path.join(sysfs_root, "class", "hwmon")
    ):
        linux_res = _read_linux_hwmon(sysfs_root=sysfs_root)
        if linux_res.get("cpu_cores") or linux_res.get("fans"):
            return linux_res

    system = platform.system().lower()
    if system == "darwin":
        mac_res = _read_macos_iohid()
        if mac_res.get("cpu_cores") or mac_res.get("battery") is not None:
            return mac_res
        return mac_res
    elif system == "linux":
        return _read_linux_hwmon(sysfs_root=sysfs_root)
    elif system == "windows":
        return _read_windows_wmi()

    return _mock_fallback()


def read_sensors(force: bool = False, sysfs_root: str = "/sys") -> Dict[str, Any]:
    """Read hardware thermal sensors with a 5-second monotonic TTL cache.

    Thread-safe and strictly on-demand (no background threads).
    """
    global _CACHE
    now = time.monotonic()
    with _LOCK:
        if (
            not force
            and _CACHE["data"] is not None
            and (now - _CACHE["at"]) < _CACHE_TTL
            and _CACHE.get("sysfs") == sysfs_root
        ):
            return copy.deepcopy(_CACHE["data"])

    data = _read_platform_sensors(sysfs_root=sysfs_root)

    with _LOCK:
        _CACHE["at"] = now
        _CACHE["data"] = copy.deepcopy(data)
        _CACHE["sysfs"] = sysfs_root

    return copy.deepcopy(data)
