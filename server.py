"""
ADB Toolbox
===========
A local FastAPI application that combines:
- Ookla ADB Speedtest Lab (official Ookla CLI over ADB)
- ADB Wi-Fi Manager (scan/connect Wi-Fi BSSIDs over ADB)

Run:
    python server.py
    then open http://localhost:8080


Run:
    python server.py
    then open http://localhost:8080

The project directory is self contained:
    tools/platform-tools/   portable adb / fastboot
    tools/ookla-cache/      cached official Ookla Linux static binaries
    ookla_results.db        SQLite result history
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import csv
import io
import ipaddress
import json
import logging
import os
import platform
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.request
import urllib.error
import uuid
import webbrowser
import zipfile
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

APP_NAME = "ADB Toolbox"
APP_VERSION = "1.3.2"
BIND_HOST = "127.0.0.1"
BIND_PORT = 8080

BASE_DIR = Path(__file__).resolve().parent
TOOLS_DIR = Path(os.environ.get("OOKLA_TOOLS_DIR", BASE_DIR / "tools")).resolve()
PLATFORM_TOOLS_DIR = TOOLS_DIR / "platform-tools"
OOKLA_CACHE_DIR = TOOLS_DIR / "ookla-cache"
SETTINGS_PATH = TOOLS_DIR / "settings.json"
DB_PATH = Path(os.environ.get("OOKLA_DB_PATH", BASE_DIR / "ookla_results.db")).resolve()
STATIC_DIR = BASE_DIR / "static"

DEVICE_BINARY = "/data/local/tmp/speedtest"
DEVICE_CA_BUNDLE = "/data/local/tmp/cacert.pem"
DEVICE_SUPPORT_MARKER = "/data/local/tmp/ookla-android-support"
# Android has no /etc/resolv.conf and the static Ookla build uses Go's own
# resolver. The deployed copy is patched to read this path instead; it must
# stay exactly as long as "/etc/resolv.conf" (16 bytes) for the swap.
DEVICE_RESOLV_CONF = "/sdcard/res.conf"
OOKLA_RESOLV_PATH = b"/etc/resolv.conf"
ANDROID_CA_DIRS = (
    "/apex/com.android.conscrypt/cacerts",
    "/system/etc/security/cacerts",
    "/product/etc/security/cacerts",
)
ANDROID_NAMESERVERS = ("8.8.8.8", "1.1.1.1")
OOKLA_CLI_VERSION = os.environ.get("OOKLA_CLI_VERSION", "1.2.0")
OOKLA_URL_TEMPLATE = (
    "https://install.speedtest.net/app/cli/"
    "ookla-speedtest-{version}-linux-{arch}.tgz"
)
PLATFORM_TOOLS_URLS = {
    "windows": "https://dl.google.com/android/repository/platform-tools-latest-windows.zip",
    "linux": "https://dl.google.com/android/repository/platform-tools-latest-linux.zip",
    "darwin": "https://dl.google.com/android/repository/platform-tools-latest-darwin.zip",
}
IS_WINDOWS = os.name == "nt"
ADB_BINARY_NAME = "adb.exe" if IS_WINDOWS else "adb"

logger = logging.getLogger("ookla-adb")
logger.setLevel(logging.INFO)
if not logger.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%H:%M:%S"))
    logger.addHandler(_handler)

LOG_BUFFER: deque[dict[str, str]] = deque(maxlen=400)
SETTINGS_LOCK = threading.RLock()
ACTIVE_PROCS: dict[str, asyncio.subprocess.Process] = {}
START_LOCK = asyncio.Lock()


# ---------------------------------------------------------------------------
# Small utilities
# ---------------------------------------------------------------------------


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _safe_float(value: Any) -> float | None:
    try:
        if value is None or value == "":
            return None
        result = float(value)
        if result != result or result in (float("inf"), float("-inf")):
            return None
        return result
    except (TypeError, ValueError):
        return None


def _round(value: Any, digits: int = 2) -> float | None:
    number = _safe_float(value)
    return round(number, digits) if number is not None else None


def _subprocess_flags() -> dict[str, Any]:
    if IS_WINDOWS:
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {}


def _decode(data: bytes | str | None) -> str:
    if data is None:
        return ""
    if isinstance(data, str):
        return data
    return data.decode("utf-8", errors="replace")


def _trim(text: str, limit: int = 1200) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit].rstrip() + " ..."


class AdbError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# Host / ADB provisioning
# ---------------------------------------------------------------------------


def host_os_key() -> str:
    system = platform.system().strip().lower()
    if system == "windows":
        return "windows"
    if system == "linux":
        return "linux"
    if system == "darwin":
        return "darwin"
    return system or "unknown"


def host_arch() -> str:
    machine = (platform.machine() or "").strip().lower()
    aliases = {
        "amd64": "x86_64",
        "x64": "x86_64",
        "x86_64": "x86_64",
        "arm64": "arm64",
        "aarch64": "arm64",
        "i386": "x86",
        "i686": "x86",
    }
    return aliases.get(machine, machine or "unknown")


def platform_tools_url() -> str | None:
    return PLATFORM_TOOLS_URLS.get(host_os_key())


def portable_adb_path() -> Path:
    return PLATFORM_TOOLS_DIR / ADB_BINARY_NAME


def _is_executable_file(path: Path) -> bool:
    try:
        return path.is_file() and (IS_WINDOWS or os.access(path, os.X_OK))
    except OSError:
        return False


def load_settings() -> dict[str, str]:
    with SETTINGS_LOCK:
        if not SETTINGS_PATH.exists():
            return {"adb_path": "", "stun_public_ip": ""}
        try:
            data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return {"adb_path": "", "stun_public_ip": ""}
            return {
                "adb_path": str(data.get("adb_path") or ""),
                "stun_public_ip": str(data.get("stun_public_ip") or ""),
            }
        except (OSError, json.JSONDecodeError):
            logger.warning("Could not read settings from %s", SETTINGS_PATH)
            return {"adb_path": "", "stun_public_ip": ""}


def save_settings(values: dict[str, str]) -> dict[str, str]:
    with SETTINGS_LOCK:
        TOOLS_DIR.mkdir(parents=True, exist_ok=True)
        current = load_settings()
        current.update({key: str(value or "") for key, value in values.items()})
        temporary = SETTINGS_PATH.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(current, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, SETTINGS_PATH)
        return current


def _stun_public_ip() -> str:
    """Optional public/WAN IP advertised to CPEs for STUN.

    Empty means "use the phone's LAN IP", which keeps the existing behaviour for
    lab setups where the phone and CPEs share one Wi-Fi network.
    """
    return (load_settings().get("stun_public_ip") or "").strip()


def _candidate_custom_adb() -> tuple[Path | None, list[str]]:
    notes: list[str] = []
    values = [("settings", load_settings().get("adb_path", "")), ("environment", os.environ.get("ADB_PATH", ""))]
    for source, raw in values:
        raw = (raw or "").strip().strip('"').strip("'")
        if not raw:
            continue
        expanded = os.path.expandvars(os.path.expanduser(raw))
        candidate = Path(expanded)
        if candidate.is_file() and (IS_WINDOWS or os.access(candidate, os.X_OK)):
            return candidate.resolve(), notes
        if not candidate.is_absolute() and (found := shutil.which(expanded)):
            return Path(found).resolve(), notes
        notes.append(f"Ignored invalid ADB_PATH from {source}: {raw}")
    return None, notes


def resolve_adb() -> dict[str, Any]:
    """Resolution order: portable -> saved/env override -> system PATH."""
    portable = portable_adb_path()
    if _is_executable_file(portable):
        return {"path": portable.resolve(), "source": "portable", "notes": []}

    custom, notes = _candidate_custom_adb()
    if custom is not None:
        return {"path": custom, "source": "custom", "notes": notes}

    system = shutil.which("adb")
    if system:
        return {"path": Path(system).resolve(), "source": "system", "notes": notes}

    return {"path": None, "source": None, "notes": notes}


def _adb_version_of(path: Path) -> tuple[str | None, str | None]:
    try:
        proc = subprocess.run(
            [str(path), "version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            **_subprocess_flags(),
        )
        output = (proc.stdout or proc.stderr or "").strip()
        if proc.returncode != 0:
            return None, _trim(output or f"adb exited with {proc.returncode}")
        first = next((line.strip() for line in output.splitlines() if line.strip()), "")
        return first or "adb responded", None
    except (OSError, subprocess.SubprocessError) as exc:
        return None, str(exc)


def adb_status() -> dict[str, Any]:
    resolved = resolve_adb()
    path: Path | None = resolved["path"]
    notes = list(resolved.get("notes") or [])
    version: str | None = None
    error: str | None = None
    if path is not None:
        version, error = _adb_version_of(path)

    source = resolved["source"] if version else None
    if path is None:
        label = "Not Downloaded"
    elif version is None:
        label = "Portable ADB Broken" if resolved["source"] == "portable" else "ADB Unavailable"
    elif resolved["source"] == "portable":
        label = "Portable ADB Ready"
    elif resolved["source"] == "custom":
        label = "Custom ADB Ready"
    else:
        label = "System ADB Fallback"

    return {
        "ready": bool(path and version),
        "portable_ready": bool(path and version and resolved["source"] == "portable"),
        "portable_present": portable_adb_path().is_file(),
        "path": str(path) if path else None,
        "source": source,
        "label": label,
        "version": version,
        "error": error,
        "notes": notes,
        "host_os": host_os_key(),
        "host_arch": host_arch(),
        "download_url": platform_tools_url(),
        "custom_path": load_settings().get("adb_path", ""),
        "env_adb_path": os.environ.get("ADB_PATH", ""),
        "portable_path": str(portable_adb_path()),
    }


def _download_file(url: str, destination: Path, timeout: int = 180) -> int:
    request = urllib.request.Request(url, headers={"User-Agent": f"{APP_NAME}/{APP_VERSION}"})
    temporary = destination.with_name(destination.name + ".part")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response, temporary.open("wb") as handle:
            shutil.copyfileobj(response, handle, length=1024 * 256)
        size = temporary.stat().st_size
        if size < 1024:
            raise RuntimeError(f"Downloaded file is unexpectedly small ({size} bytes)")
        os.replace(temporary, destination)
        return size
    finally:
        temporary.unlink(missing_ok=True)


def _safe_extract_zip(archive: Path, destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    base = destination.resolve()
    with zipfile.ZipFile(archive) as bundle:
        bad = bundle.testzip()
        if bad:
            raise RuntimeError(f"Corrupt zip member: {bad}")
        for member in bundle.infolist():
            target = (destination / member.filename).resolve()
            if target != base and base not in target.parents:
                raise RuntimeError(f"Unsafe path in zip: {member.filename}")
            bundle.extract(member, destination)


def _replace_directory(source: Path, target: Path) -> Path | None:
    target.parent.mkdir(parents=True, exist_ok=True)
    backup: Path | None = None
    if target.exists():
        backup = target.with_name(f".{target.name}.old-{int(time.time() * 1000)}")
        os.replace(target, backup)
    try:
        shutil.move(str(source), str(target))
    except Exception:
        if backup and backup.exists() and not target.exists():
            os.replace(backup, target)
        raise
    return backup


def install_portable_adb(force: bool = True) -> dict[str, Any]:
    steps: list[str] = []

    def note(message: str) -> None:
        steps.append(message)
        logger.info("[adb] %s", message)

    url = platform_tools_url()
    if not url:
        raise RuntimeError(f"Unsupported host OS: {platform.system()}")

    existing = portable_adb_path()
    if existing.exists() and not force:
        version, _ = _adb_version_of(existing)
        if version:
            note("Portable ADB already present; force was not requested")
            return {
                "ok": True,
                "url": url,
                "steps": steps,
                "status": adb_status(),
                "already_present": True,
            }

    TOOLS_DIR.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".adb-install-", dir=TOOLS_DIR))
    try:
        note(f"Host detected: {host_os_key()} / {host_arch()}")
        note(f"Downloading official Google platform-tools: {url}")
        archive = staging / "platform-tools.zip"
        size = _download_file(url, archive)
        note(f"Downloaded {size / (1024 * 1024):.1f} MiB")

        extract_root = staging / "extract"
        _safe_extract_zip(archive, extract_root)
        note("Verified and extracted platform-tools zip")

        adb_candidates = sorted(
            (p for p in extract_root.rglob(ADB_BINARY_NAME) if p.is_file()),
            key=lambda p: (p.parent.name != "platform-tools", len(p.parts)),
        )
        if not adb_candidates:
            raise RuntimeError(f"{ADB_BINARY_NAME} was not found inside the downloaded archive")
        source_dir = adb_candidates[0].parent
        note(f"Located {ADB_BINARY_NAME} in {source_dir.relative_to(extract_root)}")

        backup = _replace_directory(source_dir, PLATFORM_TOOLS_DIR)
        try:
            target_adb = portable_adb_path()
            if not target_adb.is_file():
                raise RuntimeError("Installed platform-tools does not contain adb")
            if not IS_WINDOWS:
                for item in PLATFORM_TOOLS_DIR.iterdir():
                    if item.is_file():
                        item.chmod(item.stat().st_mode | 0o755)
            note("Installed portable platform-tools into ./tools/platform-tools")

            version, error = _adb_version_of(target_adb)
            if not version:
                raise RuntimeError(f"Portable ADB failed its version check: {error or 'unknown error'}")
            note(f"Verified: {version}")
        except Exception:
            if backup and backup.exists():
                shutil.rmtree(PLATFORM_TOOLS_DIR, ignore_errors=True)
                os.replace(backup, PLATFORM_TOOLS_DIR)
            raise
        else:
            if backup and backup.exists():
                shutil.rmtree(backup, ignore_errors=True)

        return {
            "ok": True,
            "url": url,
            "steps": steps,
            "status": adb_status(),
            "already_present": False,
        }
    finally:
        shutil.rmtree(staging, ignore_errors=True)


# ---------------------------------------------------------------------------
# Wi-Fi Manager helpers (ADB Wi-Fi control)
# ---------------------------------------------------------------------------

DEVICE_RE = re.compile(r"^[A-Za-z0-9._:\-]+$")
MAC_RE = re.compile(r"^([0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}$")
ADDR_RE = re.compile(r"^[\w.\-]+:\d+$")


def _need_device(device_id: str) -> str:
    device_id = str(device_id or "").strip()
    if not device_id or not DEVICE_RE.match(device_id):
        raise HTTPException(status_code=400, detail="Invalid or missing device id")
    return device_id


def _parse_scan_results(text: str) -> list[dict[str, Any]]:
    nodes: list[dict[str, Any]] = []
    for raw_line in (text or "").split("\n"):
        line = raw_line.strip()
        m = re.match(r"^([0-9a-fA-F:]{17})\s+(\d+)\s+(-?\d+)(?:\([^)]*\))?\s+[\d.]+\s*(.*)$", line)
        if not m:
            continue
        bssid = m.group(1).lower()
        freq = int(m.group(2))
        rssi = int(m.group(3))
        rest = m.group(4).strip()
        ssid = rest.split("[", 1)[0].strip() if "[" in rest else rest
        if freq >= 5925:
            band = "6GHz"
        elif freq >= 3000:
            band = "5GHz"
        else:
            band = "2.4GHz"
        nodes.append({"bssid": bssid, "frequency": freq, "band": band, "rssi": rssi, "ssid": ssid})
    return nodes


def _adb_text(args: list[str], timeout: int = 30) -> dict[str, Any]:
    proc = run_adb(args, timeout=timeout, check=False)
    return {
        "command": "adb " + " ".join(str(a) for a in args),
        "stdout": (proc.stdout or "").strip(),
        "stderr": (proc.stderr or "").strip(),
        "code": proc.returncode,
    }


def _adb_text_device(serial: str, shell_args: list[str], timeout: int = 30) -> dict[str, Any]:
    return _adb_text(["-s", serial, "shell", *shell_args], timeout=timeout)


class WifiPairRequest(BaseModel):
    address: str = Field(..., min_length=1)
    code: str = Field(..., min_length=1)


class WifiConnectWirelessRequest(BaseModel):
    address: str = Field(..., min_length=1)


class WifiDeviceRequest(BaseModel):
    deviceId: str = Field("", min_length=0)


class WifiConnectRequest(BaseModel):
    deviceId: str = ""
    ssid: str = ""
    bssid: str = ""
    security: str = ""
    password: str = ""


# ---------------------------------------------------------------------------
# ADB commands and devices
# ---------------------------------------------------------------------------


def run_adb(
    args: Iterable[str],
    serial: str | None = None,
    timeout: int = 30,
    check: bool = False,
) -> subprocess.CompletedProcess[str]:
    resolved = resolve_adb()
    adb_path = resolved["path"]
    if not adb_path:
        raise AdbError("ADB is unavailable. Download portable ADB or install platform-tools.")
    command = [str(adb_path)]
    if serial:
        command.extend(["-s", serial])
    command.extend(str(arg) for arg in args)
    try:
        proc = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            **_subprocess_flags(),
        )
    except subprocess.TimeoutExpired as exc:
        raise AdbError(f"ADB command timed out after {timeout}s: {' '.join(args)}") from exc
    except OSError as exc:
        raise AdbError(f"Could not run ADB: {exc}") from exc
    if check and proc.returncode != 0:
        raise AdbError(_trim(proc.stderr or proc.stdout or f"ADB exited with {proc.returncode}"))
    return proc


def adb_shell(serial: str, command: str, timeout: int = 30, check: bool = False) -> subprocess.CompletedProcess[str]:
    return run_adb(["shell", command], serial=serial, timeout=timeout, check=check)


def pkill_speedtest(serial: str) -> None:
    try:
        adb_shell(serial, f"pkill -f {DEVICE_BINARY}", timeout=10)
    except AdbError:
        pass


def list_devices() -> dict[str, Any]:
    adb = adb_status()
    if not adb["ready"]:
        return {"devices": [], "error": "ADB is not ready", "adb": adb}
    try:
        proc = run_adb(["devices", "-l"], timeout=25)
    except AdbError as exc:
        return {"devices": [], "error": str(exc), "adb": adb}
    if proc.returncode != 0:
        return {
            "devices": [],
            "error": _trim(proc.stderr or proc.stdout or "adb devices failed"),
            "adb": adb,
        }

    devices: list[dict[str, Any]] = []
    for line in (proc.stdout or "").splitlines():
        line = line.strip()
        if not line or line.startswith("List of devices") or line.startswith("*"):
            continue
        match = re.match(r"^(\S+)\s+(\S+)(?:\s+(.*))?$", line)
        if not match:
            continue
        serial, state, tail = match.group(1), match.group(2), match.group(3) or ""
        attrs: dict[str, str] = {}
        for item in tail.split():
            if ":" in item:
                key, value = item.split(":", 1)
                attrs[key] = value
        device = {
            "serial": serial,
            "state": state,
            "model": (attrs.get("model") or "").replace("_", " "),
            "product": attrs.get("product", ""),
            "device": attrs.get("device", ""),
            "transport_id": attrs.get("transport_id", ""),
            "android": "",
            "abi": "",
            "authorized": state == "device",
        }
        if state == "device":
            try:
                props = adb_shell(
                    serial,
                    "getprop ro.product.model; getprop ro.build.version.release; getprop ro.product.cpu.abi",
                    timeout=10,
                )
                lines = [item.strip() for item in (props.stdout or "").splitlines()]
                if len(lines) >= 1 and lines[0]:
                    device["model"] = lines[0]
                if len(lines) >= 2:
                    device["android"] = lines[1]
                if len(lines) >= 3:
                    device["abi"] = lines[2]
            except AdbError:
                pass
        devices.append(device)

    devices.sort(key=lambda item: (not item["authorized"], item["model"].lower(), item["serial"]))
    unauthorized = [d for d in devices if not d["authorized"]]
    warning = None
    if unauthorized and not any(d["authorized"] for d in devices):
        warning = "Devices found but not authorized. Accept the USB debugging prompt on the phone."
    return {"devices": devices, "error": warning, "adb": adb}


# ---------------------------------------------------------------------------
# Ookla binary provisioning
# ---------------------------------------------------------------------------

OOKLA_ARCHES = {"aarch64", "armhf", "x86_64", "i386"}
ARCH_ALIASES = {
    "aarch64": "aarch64",
    "arm64": "aarch64",
    "arm64-v8a": "aarch64",
    "armhf": "armhf",
    "armv8l": "armhf",
    "armv7l": "armhf",
    "armv7": "armhf",
    "arm": "armhf",
    "armeabi-v7a": "armhf",
    "x86_64": "x86_64",
    "x86-64": "x86_64",
    "i686": "i386",
    "i386": "i386",
    "x86": "i386",
}
ELF_MACHINES = {"aarch64": 183, "armhf": 40, "x86_64": 62, "i386": 3}


def normalize_android_arch(raw: str) -> str:
    key = (raw or "").strip().lower()
    arch = ARCH_ALIASES.get(key)
    if arch not in OOKLA_ARCHES:
        raise RuntimeError(
            f"Unsupported Android CPU architecture '{raw or 'unknown'}'. "
            "Supported: aarch64 / armv7l / x86_64 / i386."
        )
    return arch


def device_architecture(serial: str) -> tuple[str, str]:
    proc = adb_shell(serial, "uname -m", timeout=10, check=False)
    raw = ""
    for line in (proc.stdout or "").splitlines():
        if line.strip():
            raw = line.strip()
    if proc.returncode != 0 or not raw:
        raise RuntimeError(_trim(proc.stderr or "Could not detect phone architecture with uname -m"))
    return raw, normalize_android_arch(raw)


def _elf_machine(path: Path) -> int | None:
    try:
        with path.open("rb") as handle:
            header = handle.read(20)
    except OSError:
        return None
    if len(header) < 20 or header[:4] != b"\x7fELF":
        return None
    endian = "little" if header[5] == 1 else "big"
    return int.from_bytes(header[18:20], endian)


def _verify_cached_binary(path: Path, arch: str) -> bool:
    if not path.is_file() or path.stat().st_size < 100_000:
        return False
    expected = ELF_MACHINES.get(arch)
    return expected is None or _elf_machine(path) == expected


def _extract_ookla_binary(archive: Path, binary: Path, arch: str) -> None:
    with tarfile.open(archive, "r:gz") as bundle:
        member = next(
            (item for item in bundle.getmembers() if item.isfile() and Path(item.name).name == "speedtest"),
            None,
        )
        if member is None:
            archive.unlink(missing_ok=True)
            raise RuntimeError("The Ookla archive did not contain a speedtest binary")
        extracted = bundle.extractfile(member)
        if extracted is None:
            raise RuntimeError("Could not read speedtest binary from archive")
        temporary = binary.with_name(binary.name + ".part")
        try:
            with temporary.open("wb") as handle:
                shutil.copyfileobj(extracted, handle, length=1024 * 256)
            if not IS_WINDOWS:
                temporary.chmod(0o755)
            if not _verify_cached_binary(temporary, arch):
                raise RuntimeError("Extracted Ookla binary failed its ELF architecture check")
            os.replace(temporary, binary)
        finally:
            temporary.unlink(missing_ok=True)


def ensure_ookla_binary(arch: str, force: bool = False) -> dict[str, Any]:
    arch = normalize_android_arch(arch)
    OOKLA_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    binary = OOKLA_CACHE_DIR / f"speedtest-{arch}"
    archive = OOKLA_CACHE_DIR / f"ookla-speedtest-{OOKLA_CLI_VERSION}-linux-{arch}.tgz"
    url = OOKLA_URL_TEMPLATE.format(version=OOKLA_CLI_VERSION, arch=arch)

    if not force and _verify_cached_binary(binary, arch):
        return {"path": binary, "archive": archive if archive.exists() else None, "url": url, "downloaded": False, "arch": arch}

    binary.unlink(missing_ok=True)
    if force:
        archive.unlink(missing_ok=True)

    if not archive.exists():
        _download_file(url, archive, timeout=180)
        logger.info("Downloaded Ookla CLI archive: %s", archive.name)

    try:
        _extract_ookla_binary(archive, binary, arch)
    except (tarfile.TarError, EOFError):
        archive.unlink(missing_ok=True)
        _download_file(url, archive, timeout=180)
        logger.info("Re-downloaded corrupt Ookla CLI archive: %s", archive.name)
        _extract_ookla_binary(archive, binary, arch)

    return {"path": binary, "archive": archive, "url": url, "downloaded": True, "arch": arch}


def _patch_android_resolver(source: Path, destination: Path, arch: str) -> Path:
    """Point the static CLI at a resolv.conf path Android can actually use."""
    data = source.read_bytes()
    replacement = DEVICE_RESOLV_CONF.encode("utf-8")
    if len(replacement) != len(OOKLA_RESOLV_PATH):
        raise RuntimeError("Android resolver path must be the same length as /etc/resolv.conf")
    if data.count(OOKLA_RESOLV_PATH) < 1:
        raise RuntimeError(
            "This Ookla build has no /etc/resolv.conf reference to patch. "
            "Use a supported CLI version or update the Android DNS patch."
        )
    temporary = destination.with_name(destination.name + ".part")
    try:
        temporary.write_bytes(data.replace(OOKLA_RESOLV_PATH, replacement))
        if not IS_WINDOWS:
            temporary.chmod(0o755)
        if not _verify_cached_binary(temporary, arch):
            raise RuntimeError("Patched Ookla binary failed its ELF architecture check")
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)
    return destination


def ensure_android_binary(arch: str, force: bool = False) -> dict[str, Any]:
    cached = ensure_ookla_binary(arch, force=force)
    source = Path(cached["path"])
    patched = source.with_name(source.name + "-android")
    stale = force or not patched.is_file() or patched.stat().st_mtime < source.stat().st_mtime
    if stale or not _verify_cached_binary(patched, arch):
        _patch_android_resolver(source, patched, arch)
        logger.info("Prepared Android-patched Ookla binary: %s", patched.name)
    return {**cached, "path": patched, "source_path": source}


def _device_android_support(serial: str) -> bool:
    """True when the deployed binary and its Android DNS/CA files are current."""
    token = f"v1 {DEVICE_RESOLV_CONF} {DEVICE_CA_BUNDLE}"
    command = (
        f"test -s {DEVICE_RESOLV_CONF} && test -s {DEVICE_CA_BUNDLE} "
        f'&& test "$(cat {DEVICE_SUPPORT_MARKER} 2>/dev/null)" = "{token}"'
    )
    try:
        return adb_shell(serial, command, timeout=15).returncode == 0
    except AdbError:
        return False


def _write_device_file(serial: str, path: str, content: str) -> None:
    # Push a real file instead of echoing through the shell: embedded newlines
    # in `adb shell` arguments get mangled on some hosts (notably Windows),
    # which corrupts resolv.conf and breaks every DNS lookup on the phone.
    with tempfile.TemporaryDirectory() as tmp:
        local = Path(tmp) / "payload"
        local.write_bytes(content.encode("utf-8"))
        proc = run_adb(["push", str(local), path], serial=serial, timeout=30)
    if proc.returncode != 0:
        raise RuntimeError(_trim(proc.stderr or proc.stdout or f"Could not write {path}"))


def prepare_android_support(serial: str) -> list[str]:
    """Write the resolv.conf and CA bundle the patched CLI needs on Android."""
    steps: list[str] = []
    resolv = "".join(f"nameserver {server}\n" for server in ANDROID_NAMESERVERS)
    _write_device_file(serial, DEVICE_RESOLV_CONF, resolv)
    steps.append(f"Wrote Android resolver config to {DEVICE_RESOLV_CONF}")

    dirs = " ".join(ANDROID_CA_DIRS)
    command = (
        f"rm -f {DEVICE_CA_BUNDLE}; "
        f'for d in {dirs}; do [ -d "$d" ] && cat "$d"/* >> {DEVICE_CA_BUNDLE}; done; '
        f"test -s {DEVICE_CA_BUNDLE}"
    )
    proc = adb_shell(serial, command, timeout=30)
    if proc.returncode != 0:
        raise RuntimeError(
            "Could not build the phone CA bundle from the Android trust store. "
            + _trim(proc.stderr or proc.stdout or "")
        )
    steps.append(f"Built CA bundle at {DEVICE_CA_BUNDLE}")

    _write_device_file(
        serial,
        DEVICE_SUPPORT_MARKER,
        f"v1 {DEVICE_RESOLV_CONF} {DEVICE_CA_BUNDLE}",
    )
    steps.append("Recorded Android support marker")
    return steps


def device_binary_status(serial: str, verify: bool = True) -> dict[str, Any]:
    arch_raw, arch = device_architecture(serial)
    exists_proc = adb_shell(serial, f"test -x {DEVICE_BINARY}", timeout=10)
    exists = exists_proc.returncode == 0
    support = _device_android_support(serial) if exists else False
    version = None
    error = None
    if exists and not support:
        error = "Android DNS/CA support files are missing or outdated. Provision the phone binary again."
    if exists and verify and not error:
        try:
            proc = adb_shell(serial, f"{DEVICE_BINARY} --version", timeout=35)
            output = (proc.stdout or proc.stderr or "").strip()
            if proc.returncode == 0 and output:
                version = next((line.strip() for line in output.splitlines() if line.strip()), "")
            else:
                error = _trim(output or f"speedtest --version exited with {proc.returncode}")
        except AdbError as exc:
            error = str(exc)
    return {
        "serial": serial,
        "ready": bool(exists and support and (version or not verify)),
        "exists": exists,
        "version": version,
        "error": error,
        "arch": arch,
        "arch_raw": arch_raw,
        "path": DEVICE_BINARY,
        "android_support": support,
        "resolv_conf": DEVICE_RESOLV_CONF,
        "ca_bundle": DEVICE_CA_BUNDLE,
        "cached_binary": str(OOKLA_CACHE_DIR / f"speedtest-{arch}-android"),
    }


def provision_device(serial: str, force: bool = False) -> dict[str, Any]:
    steps: list[str] = []

    def note(message: str) -> None:
        steps.append(message)
        logger.info("[%s] %s", serial, message)

    arch_raw, arch = device_architecture(serial)
    note(f"Phone architecture: {arch_raw} -> {arch}")

    if not force:
        current = device_binary_status(serial, verify=True)
        if current["ready"]:
            note(f"Binary already ready: {current['version'] or DEVICE_BINARY}")
            return {**current, "provisioned": False, "steps": steps}

    cached = ensure_android_binary(arch)
    note(
        f"Ookla CLI cache ready ({'downloaded' if cached['downloaded'] else 'cached'}): "
        f"{cached['path']}"
    )
    push = run_adb(["push", str(cached["path"]), DEVICE_BINARY], serial=serial, timeout=180)
    if push.returncode != 0:
        raise RuntimeError(_trim(push.stderr or push.stdout or "adb push failed"))
    note("Pushed Android-patched binary to " + DEVICE_BINARY)
    chmod = adb_shell(serial, f"chmod 755 {DEVICE_BINARY}", timeout=20)
    if chmod.returncode != 0:
        raise RuntimeError(_trim(chmod.stderr or chmod.stdout or "chmod failed"))
    note("Applied chmod 755")
    for step in prepare_android_support(serial):
        note(step)

    status = device_binary_status(serial, verify=True)
    if not status["ready"]:
        raise RuntimeError(status.get("error") or "Binary is present but did not run")
    note(f"Verified on phone: {status['version']}")
    return {**status, "provisioned": True, "steps": steps}


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------


def parse_json_payload(text: str) -> Any:
    """Parse normal JSON, JSON lines, or a JSON value embedded in chatter."""
    text = (text or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass

    parsed_lines: list[Any] = []
    for line in text.splitlines():
        line = line.strip().rstrip(",")
        if not line or line[0] not in "[{":
            continue
        try:
            parsed_lines.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    if len(parsed_lines) == 1:
        return parsed_lines[0]
    if parsed_lines:
        return parsed_lines

    decoder = json.JSONDecoder()
    found: list[Any] = []
    cursor = 0
    while cursor < len(text):
        positions = [pos for pos in (text.find("{", cursor), text.find("[", cursor)) if pos >= 0]
        if not positions:
            break
        start = min(positions)
        try:
            value, end = decoder.raw_decode(text[start:])
        except json.JSONDecodeError:
            cursor = start + 1
            continue
        found.append(value)
        cursor = start + max(end, 1)
    if len(found) == 1:
        return found[0]
    return found or None


def normalize_server(item: dict[str, Any]) -> dict[str, Any]:
    distance = _safe_float(item.get("distance"))
    return {
        "id": str(item.get("id") or item.get("serverId") or ""),
        "sponsor": str(item.get("sponsor") or ""),
        "name": str(item.get("name") or item.get("location") or ""),
        "country": str(item.get("country") or ""),
        "host": str(item.get("host") or ""),
        "distance": round(distance, 1) if distance is not None else None,
        "url": str(item.get("url") or ""),
    }


OOKLA_NETWORK_MARKERS = (
    "couldn't resolve host name",
    "hostnotfoundexception",
    "non-initialized socket",
)


def _ookla_failure_detail(raw: str) -> str:
    text = re.sub(r"\[\d{4}-\d{2}-\d{2}[^\]]*\]", "\n", raw or "")
    text = text.split('{"type"', 1)[0]
    lines: list[str] = []
    for line in text.splitlines():
        line = re.sub(r"\[\s*(?:error|warning|info|debug)\s*\]", "", line, flags=re.IGNORECASE)
        line = line.strip(" -")
        if not line or line in lines:
            continue
        lines.append(line if len(line) <= 180 else line[:177].rstrip() + "...")
    for line in lines:
        lowered = line.lower()
        if "resolve" in lowered or "configuration" in lowered:
            return line
    return lines[-1] if lines else ""


def describe_ookla_failure(raw: str) -> str:
    """Turn Ookla's noisy multi-line output into an actionable message."""
    text = _trim(raw, 4000)
    lowered = text.lower()
    if "ssl ca cert" in lowered or "ca-certificate" in lowered:
        message = (
            "The phone CA bundle is missing or unreadable. Click 'Provision Phone Binary' "
            "to rebuild it from the Android trust store."
        )
    elif any(marker in lowered for marker in OOKLA_NETWORK_MARKERS):
        message = (
            "The phone binary could not resolve Ookla's host. Re-provision it with "
            "'Provision Phone Binary' to install the Android DNS fix, then check the phone's "
            "internet connection, VPN, Private DNS, or captive portal."
        )
    elif "permission denied" in lowered:
        message = "The phone refused to execute the Ookla binary. Provision it again with 'Provision Phone Binary'."
    elif "no such file" in lowered or "not found" in lowered:
        message = "The Ookla binary is missing on the phone. Provision it first."
    else:
        return text or "Ookla failed without an error message"
    detail = _ookla_failure_detail(text)
    return f"{message} ({detail})" if detail and detail.lower() not in message.lower() else message


def fetch_nearby_servers(serial: str) -> dict[str, Any]:
    binary = device_binary_status(serial, verify=False)
    if not binary["exists"]:
        raise RuntimeError("Phone binary is not provisioned. Use 'Provision Phone Binary' first.")
    if not binary["android_support"]:
        raise RuntimeError(
            "Android DNS/CA support files are missing or outdated. "
            "Use 'Provision Phone Binary' first."
        )
    proc = adb_shell(
        serial,
        f"{DEVICE_BINARY} --accept-license --accept-gdpr --ca-certificate={DEVICE_CA_BUNDLE} "
        "--servers --format=json",
        timeout=90,
    )
    if proc.returncode != 0:
        raw = proc.stderr or proc.stdout or "speedtest --servers failed"
        logger.warning("%s: speedtest --servers failed: %s", serial, _trim(raw, 2000))
        raise RuntimeError(describe_ookla_failure(raw))
    payload = parse_json_payload(proc.stdout or "")
    if isinstance(payload, dict):
        payload = payload.get("servers") or payload.get("result") or []
    if not isinstance(payload, list):
        raise RuntimeError("Could not parse the nearby server list returned by Ookla")

    servers: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in payload:
        if not isinstance(item, dict):
            continue
        server = normalize_server(item)
        if not server["id"] or server["id"] in seen:
            continue
        seen.add(server["id"])
        servers.append(server)
    servers.sort(key=lambda item: (item["distance"] is None, item["distance"] or 0, item["sponsor"]))
    return {"serial": serial, "servers": servers, "count": len(servers), "arch": binary["arch"]}


def _parse_ssid_rssi(text: str) -> tuple[str | None, float | None, str | None]:
    ssid = None
    rssi = None
    link = None
    ssid_match = re.search(r"SSID:\s*(?:\"([^\"]*)\"|([^,\r\n]+))", text, re.IGNORECASE)
    if ssid_match:
        value = (ssid_match.group(1) if ssid_match.group(1) is not None else ssid_match.group(2) or "").strip()
        if value and "<unknown" not in value.lower() and value.lower() not in {"none", "null", "0x"}:
            ssid = value
    rssi_match = re.search(r"RSSI:\s*(-?\d+)", text, re.IGNORECASE)
    if rssi_match:
        rssi = _safe_float(rssi_match.group(1))
    link_match = re.search(r"Link speed:\s*([0-9.]+)\s*Mbps", text, re.IGNORECASE)
    if link_match:
        link = f"{link_match.group(1)} Mbps"
    return ssid, rssi, link


def capture_network_context(serial: str) -> dict[str, Any]:
    wifi_text = ""
    wifi_proc = adb_shell(serial, "cmd wifi status", timeout=15)
    if wifi_proc.returncode == 0:
        wifi_text = wifi_proc.stdout or ""
    dump_proc = None
    if not wifi_text or "SSID:" not in wifi_text:
        dump_proc = adb_shell(serial, "dumpsys wifi", timeout=25)
        if dump_proc.returncode == 0:
            wifi_text = (wifi_text + "\n" + (dump_proc.stdout or "")) if wifi_text else (dump_proc.stdout or "")

    connect_proc = adb_shell(serial, "dumpsys connectivity", timeout=25)
    connectivity = (connect_proc.stdout or "") if connect_proc.returncode == 0 else ""

    if all(proc is not None and proc.returncode != 0 for proc in (wifi_proc, dump_proc, connect_proc)):
        raise RuntimeError(
            _trim(
                wifi_proc.stderr
                or connect_proc.stderr
                or (dump_proc.stderr if dump_proc else "")
                or "The phone did not respond to ADB network queries"
            )
        )

    ssid, rssi, link_speed = _parse_ssid_rssi(wifi_text)
    network_type = None
    cellular_type = None
    transport_match = re.search(r"Transports:\s*([^\r\n]+)", connectivity)
    if transport_match:
        transports = transport_match.group(1).upper()
        if "WIFI" in transports:
            network_type = "Wi-Fi"
        elif "CELLULAR" in transports:
            network_type = "Cellular"
        elif "ETHERNET" in transports:
            network_type = "Ethernet"
        elif "VPN" in transports:
            network_type = "VPN"
    network_info = re.search(r"NetworkInfo:\s*type:\s*([A-Z]+)(?:\[([^\]]+)\])?", connectivity)
    if network_info:
        if network_info.group(2):
            cellular_type = network_info.group(2)
        if network_type is None:
            value = network_info.group(1).upper()
            network_type = {"WIFI": "Wi-Fi", "MOBILE": "Cellular", "ETHERNET": "Ethernet"}.get(value, value.title())
    if network_type is None:
        if ssid:
            network_type = "Wi-Fi"
        elif cellular_type:
            network_type = "Cellular"

    cell_proc = adb_shell(serial, "getprop gsm.network.type", timeout=10)
    cell_prop = (cell_proc.stdout or "").strip()
    if cell_proc.returncode == 0 and cell_prop and cell_prop.lower() not in {"unknown", "none", ""}:
        cellular_type = cellular_type or cell_prop

    pieces: list[str] = []
    if network_type:
        pieces.append(network_type)
    if cellular_type:
        pieces.append(cellular_type)
    if ssid:
        pieces.append(ssid)
    if rssi is not None:
        pieces.append(f"{rssi:g} dBm")
    display = " · ".join(pieces) if pieces else "Network context unavailable"

    return {
        "serial": serial,
        "network_type": network_type or "",
        "ssid": ssid or "",
        "rssi_dbm": rssi,
        "link_speed": link_speed or "",
        "cellular_type": cellular_type or "",
        "display": display,
        "captured_at": utc_now(),
    }


def _normalize_result_server(server: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(server.get("id") or ""),
        "sponsor": str(server.get("sponsor") or server.get("name") or ""),
        "name": str(server.get("name") or server.get("location") or ""),
        "country": str(server.get("country") or ""),
        "host": str(server.get("host") or ""),
        "ip": str(server.get("ip") or ""),
        "port": str(server.get("port") or ""),
        "url": str(server.get("url") or ""),
    }


def _parse_speedtest_message(message: dict[str, Any]) -> dict[str, Any] | None:
    kind = str(message.get("type") or "").lower()
    if kind == "result" or (not kind and "result" in message and "download" in message):
        ping = message.get("ping") or {}
        download = message.get("download") or {}
        upload = message.get("upload") or {}
        result = message.get("result") or {}
        server = message.get("server") or {}
        url = ""
        if isinstance(result, dict):
            url = str(result.get("url") or "")
        elif isinstance(result, str):
            url = result
        return {
            "final": True,
            "phase": "result",
            "download_mbps": _round((_safe_float(download.get("bandwidth")) or 0) * 8 / 1_000_000),
            "upload_mbps": _round((_safe_float(upload.get("bandwidth")) or 0) * 8 / 1_000_000),
            "ping_ms": _round(ping.get("latency")),
            "jitter_ms": _round(ping.get("jitter")),
            "packet_loss": _round(message.get("packetLoss")),
            "download_bytes": int(_safe_float(download.get("bytes")) or 0),
            "upload_bytes": int(_safe_float(upload.get("bytes")) or 0),
            "server": _normalize_result_server(server) if isinstance(server, dict) else {},
            "result_url": url,
            "raw": message,
        }

    if kind == "ping":
        ping = message.get("ping") or {}
        return {
            "final": False,
            "phase": "ping",
            "progress": _safe_float(ping.get("progress")),
            "ping_ms": _round(ping.get("latency")),
            "jitter_ms": _round(ping.get("jitter")),
        }
    if kind in {"download", "upload"}:
        data = message.get(kind) or {}
        bandwidth = _safe_float(data.get("bandwidth")) or 0
        payload: dict[str, Any] = {
            "final": False,
            "phase": kind,
            "progress": _safe_float(data.get("progress")),
            "bandwidth_bps": int(bandwidth),
            f"{kind}_mbps": _round(bandwidth * 8 / 1_000_000),
            f"{kind}_bytes": int(_safe_float(data.get("bytes")) or 0),
        }
        if isinstance(message.get("server"), dict):
            payload["server"] = _normalize_result_server(message["server"])
        return payload
    return None


# ---------------------------------------------------------------------------
# SQLite persistence
# ---------------------------------------------------------------------------

PUBLIC_COLUMNS = [
    "id",
    "batch_id",
    "serial",
    "device_model",
    "started_at",
    "finished_at",
    "iteration",
    "status",
    "error",
    "server_id",
    "server_name",
    "server_sponsor",
    "server_country",
    "server_host",
    "server_url",
    "ping_ms",
    "jitter_ms",
    "packet_loss",
    "download_mbps",
    "upload_mbps",
    "download_bytes",
    "upload_bytes",
    "network_label",
    "network_type",
    "ssid",
    "rssi_dbm",
    "link_speed",
    "cellular_type",
    "result_url",
]

INSERT_COLUMNS = PUBLIC_COLUMNS[1:] + ["raw_json"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id TEXT,
    serial TEXT,
    device_model TEXT,
    started_at TEXT,
    finished_at TEXT,
    iteration INTEGER,
    status TEXT,
    error TEXT,
    server_id TEXT,
    server_name TEXT,
    server_sponsor TEXT,
    server_country TEXT,
    server_host TEXT,
    server_url TEXT,
    ping_ms REAL,
    jitter_ms REAL,
    packet_loss REAL,
    download_mbps REAL,
    upload_mbps REAL,
    download_bytes INTEGER,
    upload_bytes INTEGER,
    network_label TEXT,
    network_type TEXT,
    ssid TEXT,
    rssi_dbm REAL,
    link_speed TEXT,
    cellular_type TEXT,
    result_url TEXT,
    raw_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_runs_batch ON runs(batch_id);
CREATE INDEX IF NOT EXISTS idx_runs_created ON runs(id DESC);
"""


def db_connect() -> sqlite3.Connection:
    connection = sqlite3.connect(DB_PATH, timeout=20)
    connection.row_factory = sqlite3.Row
    return connection


def init_db() -> None:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with db_connect() as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.executescript(SCHEMA)


def insert_run(record: dict[str, Any]) -> dict[str, Any]:
    payload = {column: record.get(column) for column in INSERT_COLUMNS}
    placeholders = ", ".join("?" for _ in INSERT_COLUMNS)
    with db_connect() as connection:
        cursor = connection.execute(
            f"INSERT INTO runs ({', '.join(INSERT_COLUMNS)}) VALUES ({placeholders})",
            [payload[column] for column in INSERT_COLUMNS],
        )
        record = dict(record)
        record["id"] = cursor.lastrowid
        connection.commit()
    return {column: record.get(column) for column in PUBLIC_COLUMNS}


def get_runs(limit: int | None = 200, batch_id: str | None = None) -> list[dict[str, Any]]:
    query = f"SELECT {', '.join(PUBLIC_COLUMNS)} FROM runs"
    params: list[Any] = []
    if batch_id:
        query += " WHERE batch_id = ?"
        params.append(batch_id)
    query += " ORDER BY id DESC"
    if limit:
        query += " LIMIT ?"
        params.append(int(limit))
    with db_connect() as connection:
        rows = connection.execute(query, params).fetchall()
    return [dict(row) for row in rows]


def count_runs() -> int:
    with db_connect() as connection:
        row = connection.execute("SELECT COUNT(*) AS total FROM runs").fetchone()
    return int(row["total"] if row else 0)


def delete_runs() -> int:
    with db_connect() as connection:
        row = connection.execute("SELECT COUNT(*) AS total FROM runs").fetchone()
        total = int(row["total"] if row else 0)
        connection.execute("DELETE FROM runs")
        connection.execute("DELETE FROM sqlite_sequence WHERE name = 'runs'")
        connection.commit()
    return total


def compute_stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
    ok_rows = [row for row in rows if row.get("status") == "ok"]
    payload: dict[str, Any] = {"count": len(ok_rows)}
    for key in ("download_mbps", "upload_mbps", "ping_ms", "jitter_ms"):
        values = [float(row[key]) for row in ok_rows if _safe_float(row.get(key)) is not None]
        if values:
            payload[key] = {
                "min": round(min(values), 2),
                "avg": round(sum(values) / len(values), 2),
                "max": round(max(values), 2),
            }
        else:
            payload[key] = {"min": None, "avg": None, "max": None}
    return payload


# ---------------------------------------------------------------------------
# Event bus and batch state
# ---------------------------------------------------------------------------


class EventBus:
    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._lock = asyncio.Lock()

    async def publish(self, event: dict[str, Any]) -> None:
        async with self._lock:
            subscribers = list(self._subscribers)
        for queue in subscribers:
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                try:
                    queue.get_nowait()
                    queue.put_nowait(event)
                except (asyncio.QueueEmpty, asyncio.QueueFull):
                    pass

    async def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=500)
        async with self._lock:
            self._subscribers.add(queue)
        return queue

    async def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        async with self._lock:
            self._subscribers.discard(queue)


BUS = EventBus()


class AppState:
    def __init__(self) -> None:
        self.running = False
        self.stopping = False
        self.batch_id: str | None = None
        self.total_runs = 1
        self.iteration = 0
        self.delay_seconds = 0
        self.started_at: str | None = None
        self.finished_at: str | None = None
        self.config: dict[str, Any] = {}
        self.devices: dict[str, dict[str, Any]] = {}
        self.stop_event: asyncio.Event | None = None
        self.task: asyncio.Task[Any] | None = None
        self.last_message = "Idle"

    def reset(self, config: dict[str, Any], models: dict[str, str]) -> None:
        self.running = True
        self.stopping = False
        self.batch_id = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
        self.total_runs = int(config["runs"])
        self.iteration = 0
        self.delay_seconds = int(config["delay_seconds"])
        self.started_at = utc_now()
        self.finished_at = None
        self.config = {
            "serials": list(config["serials"]),
            "runs": int(config["runs"]),
            "delay_seconds": int(config["delay_seconds"]),
            "server_id": config.get("server_id"),
            "network_label": config.get("network_label", ""),
            "auto_network_capture": bool(config.get("auto_network_capture", True)),
        }
        self.devices = {
            serial: {
                "serial": serial,
                "model": models.get(serial, serial),
                "status": "idle",
                "phase": "waiting",
                "progress": 0,
                "live": {},
                "error": "",
            }
            for serial in config["serials"]
        }
        self.stop_event = asyncio.Event()
        self.task = None
        self.last_message = "Starting batch"

    def snapshot(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "stopping": self.stopping,
            "batch_id": self.batch_id,
            "total_runs": self.total_runs,
            "iteration": self.iteration,
            "delay_seconds": self.delay_seconds,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "config": dict(self.config),
            "devices": {
                serial: {
                    **{key: value for key, value in device.items() if key != "live"},
                    "live": dict(device.get("live") or {}),
                }
                for serial, device in self.devices.items()
            },
            "last_message": self.last_message,
        }


STATE = AppState()


async def app_log(message: str, level: str = "info") -> None:
    entry = {"ts": utc_now(), "level": level, "message": message}
    LOG_BUFFER.append(entry)
    log_method = getattr(logger, level, logger.info)
    log_method(message)
    await BUS.publish({"type": "log", **entry})


# ---------------------------------------------------------------------------
# Speedtest execution
# ---------------------------------------------------------------------------


def build_speedtest_command(serial: str, server_id: str | None) -> list[str]:
    resolved = resolve_adb()
    if not resolved["path"]:
        raise AdbError("ADB is unavailable. Download portable ADB first.")
    command = [
        str(resolved["path"]),
        "-s",
        serial,
        "shell",
        DEVICE_BINARY,
        "--accept-license",
        "--accept-gdpr",
        f"--ca-certificate={DEVICE_CA_BUNDLE}",
        "--format=json",
        "--progress=yes",
    ]
    if server_id:
        command.append(f"--server-id={server_id}")
    return command


async def _collect_stderr(stream: asyncio.StreamReader) -> str:
    chunks: list[str] = []
    total = 0
    try:
        while True:
            data = await stream.read(4096)
            if not data:
                break
            text = _decode(data)
            chunks.append(text)
            total += len(text)
            if total > 16000:
                break
    except (asyncio.CancelledError, OSError):
        pass
    return _trim("".join(chunks), 4000)


def _base_record(
    *,
    batch_id: str,
    serial: str,
    model: str,
    iteration: int,
    started_at: str,
    config: dict[str, Any],
    network: dict[str, Any],
) -> dict[str, Any]:
    user_label = str(config.get("network_label") or "").strip()
    auto_display = str(network.get("display") or "").strip()
    return {
        "batch_id": batch_id,
        "serial": serial,
        "device_model": model,
        "started_at": started_at,
        "finished_at": None,
        "iteration": iteration,
        "status": "ok",
        "error": "",
        "server_id": "",
        "server_name": "",
        "server_sponsor": "",
        "server_country": "",
        "server_host": "",
        "server_url": "",
        "ping_ms": None,
        "jitter_ms": None,
        "packet_loss": None,
        "download_mbps": None,
        "upload_mbps": None,
        "download_bytes": None,
        "upload_bytes": None,
        "network_label": user_label or auto_display,
        "network_type": str(network.get("network_type") or ""),
        "ssid": str(network.get("ssid") or ""),
        "rssi_dbm": _round(network.get("rssi_dbm")),
        "link_speed": str(network.get("link_speed") or ""),
        "cellular_type": str(network.get("cellular_type") or ""),
        "result_url": "",
        "raw_json": "",
    }


async def _run_one(
    serial: str,
    model: str,
    iteration: int,
    config: dict[str, Any],
    batch_id: str,
) -> dict[str, Any]:
    run_key = f"{batch_id}:{iteration}:{serial}"
    started_at = utc_now()
    network: dict[str, Any] = {}
    device_state = STATE.devices.setdefault(serial, {})
    device_state.update({"status": "running", "phase": "context", "progress": 0, "error": "", "live": {}})

    if config.get("auto_network_capture"):
        try:
            network = await asyncio.to_thread(capture_network_context, serial)
        except Exception as exc:  # best effort context, never fatal
            await app_log(f"{model}: network context capture failed: {exc}", "warning")

    record = _base_record(
        batch_id=batch_id,
        serial=serial,
        model=model,
        iteration=iteration,
        started_at=started_at,
        config=config,
        network=network,
    )
    await BUS.publish(
        {
            "type": "run_start",
            "run_key": run_key,
            "serial": serial,
            "model": model,
            "iteration": iteration,
            "batch_id": batch_id,
            "started_at": started_at,
            "network": network,
            "server_id": config.get("server_id"),
        }
    )
    await app_log(
        f"Run {iteration if config['runs'] else '∞'} started on {model} ({serial})"
        + (f" · {record['network_label']}" if record["network_label"] else "")
    )

    stop_event = STATE.stop_event or asyncio.Event()
    if stop_event.is_set():
        record.update({"status": "aborted", "error": "Stopped by user", "finished_at": utc_now()})
        saved = await asyncio.to_thread(insert_run, record)
        device_state.update({"status": "aborted", "phase": "stopped"})
        await BUS.publish({"type": "run_complete", "record": saved})
        return saved

    partial: dict[str, Any] = {}
    final: dict[str, Any] | None = None
    error = ""
    status = "ok"
    stderr_text = ""
    proc: asyncio.subprocess.Process | None = None
    stderr_task: asyncio.Task[str] | None = None
    last_output = time.monotonic()
    deadline = last_output + 600
    pkill_sent = False

    try:
        command = build_speedtest_command(serial, config.get("server_id"))
        proc = await asyncio.create_subprocess_exec(
            *command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **_subprocess_flags(),
        )
        ACTIVE_PROCS[serial] = proc
        assert proc.stderr is not None
        stderr_task = asyncio.create_task(_collect_stderr(proc.stderr))

        assert proc.stdout is not None
        while True:
            if stop_event.is_set() and not pkill_sent:
                pkill_sent = True
                await asyncio.to_thread(pkill_speedtest, serial)
                await asyncio.sleep(0.4)
                if proc.returncode is None:
                    proc.kill()

            try:
                chunk = await asyncio.wait_for(proc.stdout.readline(), timeout=1.0)
            except asyncio.TimeoutError:
                now = time.monotonic()
                if now > deadline:
                    raise TimeoutError("Speedtest produced no output for 10 minutes")
                if now - last_output > 120:
                    raise TimeoutError("Speedtest stalled for 120 seconds with no progress output")
                if stop_event.is_set() and pkill_sent and proc.returncode is None:
                    proc.kill()
                continue

            if not chunk:
                break
            last_output = time.monotonic()
            text = _decode(chunk).replace("\r", "\n")
            for line in text.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    message = json.loads(line)
                except json.JSONDecodeError:
                    if len(line) < 500:
                        await app_log(f"{model}: {line}", "debug")
                    continue
                if not isinstance(message, dict):
                    continue
                parsed = _parse_speedtest_message(message)
                if parsed is None:
                    continue
                if parsed.get("final"):
                    final = parsed
                    partial.update(parsed)
                    continue
                for key in (
                    "phase",
                    "progress",
                    "ping_ms",
                    "jitter_ms",
                    "packet_loss",
                    "download_mbps",
                    "upload_mbps",
                    "download_bytes",
                    "upload_bytes",
                    "server",
                ):
                    if key in parsed and parsed[key] is not None:
                        partial[key] = parsed[key]
                live = {
                    "download_mbps": partial.get("download_mbps"),
                    "upload_mbps": partial.get("upload_mbps"),
                    "ping_ms": partial.get("ping_ms"),
                    "jitter_ms": partial.get("jitter_ms"),
                    "packet_loss": partial.get("packet_loss"),
                    "server": partial.get("server"),
                }
                device_state.update(
                    {
                        "phase": parsed.get("phase", "running"),
                        "progress": _safe_float(parsed.get("progress")) or 0,
                        "live": live,
                    }
                )
                await BUS.publish(
                    {
                        "type": "progress",
                        "run_key": run_key,
                        "serial": serial,
                        "model": model,
                        "iteration": iteration,
                        "phase": parsed.get("phase", "running"),
                        "progress": _safe_float(parsed.get("progress")),
                        "download_mbps": partial.get("download_mbps"),
                        "upload_mbps": partial.get("upload_mbps"),
                        "ping_ms": partial.get("ping_ms"),
                        "jitter_ms": partial.get("jitter_ms"),
                        "packet_loss": partial.get("packet_loss"),
                        "server": partial.get("server"),
                    }
                )

        return_code = await proc.wait()
        if stderr_task is not None:
            stderr_text = await stderr_task

        if final is None:
            if stop_event.is_set():
                status = "aborted"
                error = "Stopped by user"
            elif return_code != 0:
                status = "error"
                error = stderr_text or f"speedtest exited with code {return_code}"
            else:
                status = "error"
                error = stderr_text or "Speedtest finished without a result payload"
        else:
            status = "ok"
            error = ""
    except asyncio.CancelledError:
        status = "aborted"
        error = "Server shutting down"
        raise
    except Exception as exc:
        status = "error"
        error = str(exc)
    finally:
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except (asyncio.TimeoutError, ProcessLookupError):
                pass
        if stderr_task is not None:
            try:
                stderr_text = await asyncio.wait_for(stderr_task, timeout=3)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                stderr_task.cancel()
        ACTIVE_PROCS.pop(serial, None)

    if final:
        record.update(
            {
                "ping_ms": final.get("ping_ms"),
                "jitter_ms": final.get("jitter_ms"),
                "packet_loss": final.get("packet_loss"),
                "download_mbps": final.get("download_mbps"),
                "upload_mbps": final.get("upload_mbps"),
                "download_bytes": final.get("download_bytes"),
                "upload_bytes": final.get("upload_bytes"),
                "result_url": final.get("result_url", ""),
                "raw_json": json.dumps(final.get("raw") or {}, ensure_ascii=False),
            }
        )
        server = final.get("server") or {}
        record.update(
            {
                "server_id": server.get("id", ""),
                "server_name": server.get("name", ""),
                "server_sponsor": server.get("sponsor", ""),
                "server_country": server.get("country", ""),
                "server_host": server.get("host", ""),
                "server_url": server.get("url", ""),
            }
        )
    else:
        for key in ("ping_ms", "jitter_ms", "packet_loss", "download_mbps", "upload_mbps", "download_bytes", "upload_bytes"):
            record[key] = partial.get(key)

    if status == "error":
        raw_error = error or stderr_text or "Speedtest failed"
        logger.warning("%s: speedtest failed: %s", serial, _trim(raw_error, 2000))
        error = describe_ookla_failure(raw_error)
    record.update(
        {
            "status": status,
            "error": _trim(error or stderr_text, 2000),
            "finished_at": utc_now(),
        }
    )
    saved = await asyncio.to_thread(insert_run, record)

    if status == "ok":
        device_state.update({"status": "ok", "phase": "complete", "progress": 1, "live": {
            "download_mbps": saved.get("download_mbps"),
            "upload_mbps": saved.get("upload_mbps"),
            "ping_ms": saved.get("ping_ms"),
            "jitter_ms": saved.get("jitter_ms"),
            "packet_loss": saved.get("packet_loss"),
            "server": {"id": saved.get("server_id"), "name": saved.get("server_name"),
                       "sponsor": saved.get("server_sponsor"), "country": saved.get("server_country"),
                       "host": saved.get("server_host")},
        }})
        await app_log(
            f"{model} · run {iteration}: ↓ {saved.get('download_mbps')} Mbps · "
            f"↑ {saved.get('upload_mbps')} Mbps · {saved.get('ping_ms')} ms"
        )
    else:
        device_state.update({"status": status, "phase": "stopped" if status == "aborted" else "error",
                             "error": record["error"]})
        await app_log(f"{model} · run {iteration} {status}: {record['error']}", "warning" if status == "aborted" else "error")

    await BUS.publish({"type": "run_complete", "record": saved})
    return saved


async def _countdown(seconds: int, iteration: int, total_runs: int) -> None:
    stop_event = STATE.stop_event or asyncio.Event()
    remaining = max(0, int(seconds))
    STATE.last_message = f"Cooldown before next run: {remaining}s"
    while remaining > 0 and not stop_event.is_set():
        await BUS.publish(
            {
                "type": "countdown",
                "seconds": remaining,
                "iteration": iteration,
                "next_iteration": iteration + 1,
                "total_runs": total_runs,
            }
        )
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=1)
            break
        except asyncio.TimeoutError:
            remaining -= 1
    if not stop_event.is_set():
        await BUS.publish(
            {
                "type": "countdown",
                "seconds": 0,
                "iteration": iteration,
                "next_iteration": iteration + 1,
                "total_runs": total_runs,
            }
        )


async def _run_batch(config: dict[str, Any], models: dict[str, str], batch_id: str) -> None:
    stop_event = STATE.stop_event or asyncio.Event()
    serials = list(config["serials"])
    total_runs = int(config["runs"])
    try:
        iteration = 1
        while not stop_event.is_set():
            STATE.iteration = iteration
            STATE.last_message = f"Running iteration {iteration}" + (f" of {total_runs}" if total_runs else " (continuous)")
            await BUS.publish({"type": "batch", "batch": STATE.snapshot()})
            await asyncio.gather(
                *(
                    _run_one(serial, models.get(serial, serial), iteration, config, batch_id)
                    for serial in serials
                ),
                return_exceptions=True,
            )

            if stop_event.is_set():
                break
            if total_runs and iteration >= total_runs:
                break
            await _countdown(int(config["delay_seconds"]), iteration, total_runs)
            iteration += 1

        if stop_event.is_set():
            STATE.last_message = "Batch stopped by user"
        else:
            STATE.last_message = f"Batch complete · {iteration} iteration(s)"
    except asyncio.CancelledError:
        STATE.last_message = "Batch cancelled"
        raise
    except Exception as exc:
        STATE.last_message = f"Batch failed: {exc}"
        await app_log(f"Batch failed: {exc}", "error")
    finally:
        STATE.running = False
        STATE.stopping = False
        STATE.finished_at = utc_now()
        STATE.task = None
        for serial in list(ACTIVE_PROCS):
            proc = ACTIVE_PROCS.pop(serial, None)
            if proc and proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
        await BUS.publish({"type": "batch", "batch": STATE.snapshot()})
        await app_log(STATE.last_message)


async def _preflight(config: dict[str, Any]) -> dict[str, str]:
    adb = await asyncio.to_thread(adb_status)
    if not adb["ready"]:
        raise RuntimeError("ADB is not ready. Download portable ADB first.")
    payload = await asyncio.to_thread(list_devices)
    available = {device["serial"]: device for device in payload["devices"] if device["state"] == "device"}
    missing = [serial for serial in config["serials"] if serial not in available]
    if missing:
        raise RuntimeError(
            "These devices are not connected/authorized: " + ", ".join(missing)
            + ". Accept the USB debugging prompt and refresh devices."
        )
    models: dict[str, str] = {}
    for serial in config["serials"]:
        status = await asyncio.to_thread(device_binary_status, serial, True)
        if not status["ready"]:
            raise RuntimeError(
                f"Phone binary is not ready on {available[serial]['model']} ({serial}): "
                f"{status.get('error') or 'not provisioned'}. "
                "Click 'Provision Phone Binary'."
            )
        models[serial] = available[serial]["model"] or serial
    return models


# ---------------------------------------------------------------------------
# API models
# ---------------------------------------------------------------------------


class InstallRequest(BaseModel):
    force: bool = True


class SettingsRequest(BaseModel):
    adb_path: str | None = Field(default=None, max_length=1000)
    stun_public_ip: str | None = Field(default=None, max_length=255)


class ProvisionRequest(BaseModel):
    serial: str | None = Field(default=None, max_length=200)
    serials: list[str] = Field(default_factory=list)
    force: bool = False


class BatchRequest(BaseModel):
    serials: list[str] = Field(min_length=1, max_length=16)
    runs: int = Field(default=1, ge=0, le=10000)
    delay_seconds: int = Field(default=0, ge=0, le=300)
    server_id: str | None = Field(default=None, max_length=24)
    network_label: str = Field(default="", max_length=120)
    auto_network_capture: bool = True

    @field_validator("serials")
    @classmethod
    def clean_serials(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        for item in value:
            serial = str(item).strip()
            if serial and serial not in cleaned:
                cleaned.append(serial)
        if not cleaned:
            raise ValueError("Select at least one device")
        return cleaned

    @field_validator("server_id")
    @classmethod
    def clean_server_id(cls, value: str | None) -> str | None:
        value = (value or "").strip()
        if not value:
            return None
        if not value.isdigit():
            raise ValueError("Server ID must contain only digits")
        return value

    @field_validator("network_label")
    @classmethod
    def clean_label(cls, value: str) -> str:
        return (value or "").strip()


# ---------------------------------------------------------------------------
# FastAPI app
# ---------------------------------------------------------------------------


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    adb = await asyncio.to_thread(adb_status)
    logger.info("%s v%s", APP_NAME, APP_VERSION)
    logger.info("ADB: %s · %s", adb["label"], adb["path"] or "no executable")
    if not adb["ready"]:
        logger.warning("No ADB available. Use the web UI to download portable platform-tools.")
    elif not adb["portable_ready"]:
        logger.info("Portable ADB is not installed; currently using %s", adb["source"])
    logger.info("Dashboard: http://localhost:%s  ·  database: %s", BIND_PORT, DB_PATH)
    yield
    if STATE.task is not None and not STATE.task.done():
        if STATE.stop_event:
            STATE.stop_event.set()
        for serial in list(ACTIVE_PROCS):
            await asyncio.to_thread(pkill_speedtest, serial)
            proc = ACTIVE_PROCS.get(serial)
            if proc and proc.returncode is None:
                proc.kill()
        try:
            await asyncio.wait_for(STATE.task, timeout=8)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            STATE.task.cancel()


app = FastAPI(title=APP_NAME, version=APP_VERSION, lifespan=lifespan)


class NoCacheStatic:
    """Pure ASGI middleware (BaseHTTPMiddleware breaks SSE streams)."""

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"].startswith("/api/"):
            return await self.inner(scope, receive, send)

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                headers = [h for h in message.get("headers", []) if h[0].lower() != b"cache-control"]
                headers.append((b"cache-control", b"no-store"))
                message = {**message, "headers": headers}
            await send(message)

        return await self.inner(scope, receive, send_wrapper)


app.add_middleware(NoCacheStatic)


@app.get("/api/health")
async def api_health() -> dict[str, Any]:
    return {
        "ok": True,
        "app": APP_NAME,
        "version": APP_VERSION,
        "time": utc_now(),
        "database": str(DB_PATH),
        "runs": await asyncio.to_thread(count_runs),
    }


@app.get("/api/status")
async def api_status() -> dict[str, Any]:
    adb = await asyncio.to_thread(adb_status)
    return {
        "app": APP_NAME,
        "version": APP_VERSION,
        "time": utc_now(),
        "host": {
            "os": host_os_key(),
            "arch": host_arch(),
            "platform": platform.platform(),
            "download_url": platform_tools_url(),
        },
        "adb": adb,
        "settings": load_settings(),
        "ookla": {
            "version": OOKLA_CLI_VERSION,
            "cache_dir": str(OOKLA_CACHE_DIR),
            "device_path": DEVICE_BINARY,
        },
        "batch": STATE.snapshot(),
        "results_total": await asyncio.to_thread(count_runs),
        "database": str(DB_PATH),
    }


@app.get("/api/adb/status")
async def api_adb_status() -> dict[str, Any]:
    return await asyncio.to_thread(adb_status)


@app.post("/api/adb/install")
async def api_adb_install(payload: InstallRequest | None = None) -> dict[str, Any]:
    force = payload.force if payload else True
    try:
        result = await asyncio.to_thread(install_portable_adb, force)
    except Exception as exc:
        logger.exception("Portable ADB install failed")
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    await BUS.publish({"type": "adb_status", "status": result["status"]})
    await app_log(f"Portable ADB ready: {result['status']['version']}")
    return result


@app.get("/api/settings")
async def api_settings() -> dict[str, str]:
    return load_settings()


@app.post("/api/settings")
async def api_save_settings(payload: SettingsRequest) -> dict[str, Any]:
    updates: dict[str, str] = {}
    if payload.adb_path is not None:
        updates["adb_path"] = payload.adb_path.strip()
    if payload.stun_public_ip is not None:
        updates["stun_public_ip"] = payload.stun_public_ip.strip()
    if updates:
        save_settings(updates)
    adb = await asyncio.to_thread(adb_status)
    await BUS.publish({"type": "adb_status", "status": adb})
    return {"ok": True, "settings": load_settings(), "adb": adb}


@app.get("/api/devices")
async def api_devices() -> dict[str, Any]:
    return await asyncio.to_thread(list_devices)


@app.get("/api/device/binary")
async def api_device_binary(serial: str) -> dict[str, Any]:
    serial = serial.strip()
    if not serial:
        raise HTTPException(status_code=400, detail="serial is required")
    try:
        return await asyncio.to_thread(device_binary_status, serial, True)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/device/provision")
async def api_device_provision(payload: ProvisionRequest | None = None) -> dict[str, Any]:
    payload = payload or ProvisionRequest()
    requested: list[str] = []
    if payload.serial:
        requested.append(payload.serial.strip())
    requested.extend(serial.strip() for serial in payload.serials)
    requested = list(dict.fromkeys(serial for serial in requested if serial))

    devices_payload = await asyncio.to_thread(list_devices)
    available = {device["serial"]: device for device in devices_payload["devices"] if device["state"] == "device"}
    if not requested:
        requested = list(available)
    if not requested:
        raise HTTPException(status_code=400, detail=devices_payload.get("error") or "No authorized Android devices found")

    results: list[dict[str, Any]] = []
    for serial in requested:
        if serial not in available:
            results.append({"serial": serial, "ok": False, "error": "Device is not connected/authorized"})
            continue
        try:
            status = await asyncio.to_thread(provision_device, serial, payload.force)
            status["model"] = available[serial]["model"]
            status["ok"] = True
            results.append(status)
        except Exception as exc:
            logger.exception("Provisioning failed for %s", serial)
            results.append({"serial": serial, "model": available[serial]["model"], "ok": False, "error": str(exc)})

    return {"ok": all(item.get("ok") for item in results), "results": results}


@app.get("/api/servers")
async def api_servers(serial: str) -> dict[str, Any]:
    serial = serial.strip()
    if not serial:
        raise HTTPException(status_code=400, detail="serial is required")
    try:
        return await asyncio.to_thread(fetch_nearby_servers, serial)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/network-context")
async def api_network_context(serial: str) -> dict[str, Any]:
    serial = serial.strip()
    if not serial:
        raise HTTPException(status_code=400, detail="serial is required")
    try:
        return await asyncio.to_thread(capture_network_context, serial)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/batch/start")
async def api_batch_start(payload: BatchRequest) -> dict[str, Any]:
    async with START_LOCK:
        if STATE.running:
            raise HTTPException(status_code=409, detail="A batch is already running")
        config = payload.model_dump()
        try:
            models = await _preflight(config)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        STATE.reset(config, models)
        await BUS.publish({"type": "batch", "batch": STATE.snapshot()})
        await app_log(
            f"Batch {STATE.batch_id} started · {len(config['serials'])} device(s) · "
            f"{'continuous' if not config['runs'] else str(config['runs']) + ' run(s)'} · "
            f"delay {config['delay_seconds']}s"
        )
        STATE.task = asyncio.create_task(_run_batch(config, models, STATE.batch_id or ""))
        return {"ok": True, "batch_id": STATE.batch_id, "batch": STATE.snapshot()}


@app.post("/api/batch/stop")
async def api_batch_stop() -> dict[str, Any]:
    if not STATE.running:
        return {"ok": True, "running": False, "message": "No batch is running"}
    STATE.stopping = True
    STATE.last_message = "Stopping batch"
    if STATE.stop_event:
        STATE.stop_event.set()
    serials = list(STATE.devices)
    for serial in serials:
        await asyncio.to_thread(pkill_speedtest, serial)
    for process in list(ACTIVE_PROCS.values()):
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
    await BUS.publish({"type": "batch", "batch": STATE.snapshot()})
    await app_log("Stop requested; killed phone speedtest processes", "warning")
    return {"ok": True, "running": True, "stopping": True}


@app.get("/api/results")
async def api_results(limit: int = 200, batch_id: str | None = None) -> dict[str, Any]:
    limit = max(1, min(int(limit), 1000))
    rows = await asyncio.to_thread(get_runs, limit, batch_id)
    return {
        "runs": rows,
        "stats": compute_stats(rows),
        "total": await asyncio.to_thread(count_runs),
    }


@app.delete("/api/results")
async def api_clear_results() -> dict[str, Any]:
    if STATE.running:
        raise HTTPException(status_code=409, detail="Stop the running batch before clearing results")
    deleted = await asyncio.to_thread(delete_runs)
    await BUS.publish({"type": "results_cleared", "deleted": deleted})
    await app_log(f"Cleared {deleted} saved run(s)", "warning")
    return {"ok": True, "deleted": deleted}


def _export_rows() -> list[dict[str, Any]]:
    return list(reversed(get_runs(limit=None)))


@app.get("/api/export/csv")
async def api_export_csv() -> Response:
    rows = await asyncio.to_thread(_export_rows)
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=PUBLIC_COLUMNS, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(rows)
    filename = f"ookla-results-{datetime.now().strftime('%Y%m%d-%H%M%S')}.csv"
    return Response(
        buffer.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/api/export/json")
async def api_export_json() -> Response:
    rows = await asyncio.to_thread(_export_rows)
    payload = {
        "app": APP_NAME,
        "version": APP_VERSION,
        "exported_at": utc_now(),
        "count": len(rows),
        "runs": rows,
    }
    filename = f"ookla-results-{datetime.now().strftime('%Y%m%d-%H%M%S')}.json"
    return Response(
        json.dumps(payload, indent=2, ensure_ascii=False),
        media_type="application/json; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _sse(event: dict[str, Any]) -> str:
    return f"data: {json.dumps(event, ensure_ascii=False, default=str)}\n\n"


@app.get("/api/events")
async def api_events(request: Request) -> StreamingResponse:
    queue = await BUS.subscribe()

    async def generator() -> Any:
        try:
            snapshot = {
                "type": "snapshot",
                "time": utc_now(),
                "batch": STATE.snapshot(),
                "logs": list(LOG_BUFFER),
            }
            yield f"data: {json.dumps(snapshot, ensure_ascii=False)}\n\n"
            while True:
                try:
                    message = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield f"data: {json.dumps(message, ensure_ascii=False)}\n\n"
                except asyncio.TimeoutError:
                    yield f": ping {utc_now()}\n\n"
        except asyncio.CancelledError:
            return
        finally:
            await BUS.unsubscribe(queue)

    return StreamingResponse(
        generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# ---------------------------------------------------------------------------
# Wi-Fi Manager API
# ---------------------------------------------------------------------------


@app.get("/api/wifi/devices")
async def api_wifi_devices() -> dict[str, Any]:
    def _work() -> dict[str, Any]:
        r = _adb_text(["devices", "-l"], timeout=25)
        devices = []
        for line in (r.get("stdout") or "").split("\n"):
            tline = line.strip()
            if not tline or tline.startswith("List of devices"):
                continue
            parts = tline.split()
            devices.append({"id": parts[0], "state": parts[1] if len(parts) > 1 else "unknown", "info": " ".join(parts[2:])})
        r["devices"] = devices
        return r
    return await asyncio.to_thread(_work)


@app.post("/api/pair-wireless")
async def api_pair_wireless(payload: WifiPairRequest) -> dict[str, Any]:
    address = payload.address.strip()
    code = payload.code.strip()
    if not ADDR_RE.match(address):
        raise HTTPException(status_code=400, detail="Invalid pairing address (expected host:port)")
    if not re.fullmatch(r"\d{6}", code):
        raise HTTPException(status_code=400, detail="Pairing code must be 6 digits")

    def _work() -> dict[str, Any]:
        resolved = resolve_adb()
        adb_path = resolved["path"]
        if not adb_path:
            raise AdbError("ADB is unavailable. Download portable ADB or install platform-tools.")
        try:
            proc = subprocess.run(
                [str(adb_path), "pair", address],
                input=code + "\n",
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                **_subprocess_flags(),
            )
        except subprocess.TimeoutExpired as exc:
            raise AdbError(f"adb pair timed out: {exc}") from exc
        return {
            "command": f"adb pair {address}  (code: ***)",
            "stdout": (proc.stdout or "").strip(),
            "stderr": (proc.stderr or "").strip(),
            "code": proc.returncode,
        }
    try:
        return await asyncio.to_thread(_work)
    except AdbError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/connect-wireless")
async def api_connect_wireless(payload: WifiConnectWirelessRequest) -> dict[str, Any]:
    address = payload.address.strip()
    if not ADDR_RE.match(address):
        raise HTTPException(status_code=400, detail="Invalid address (expected host:port)")
    try:
        return await asyncio.to_thread(_adb_text, ["connect", address], 30)
    except AdbError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/disconnect")
async def api_disconnect() -> dict[str, Any]:
    try:
        return await asyncio.to_thread(_adb_text, ["disconnect"], 30)
    except AdbError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/wifi/status")
async def api_wifi_status(payload: WifiDeviceRequest) -> dict[str, Any]:
    serial = _need_device(payload.deviceId)
    try:
        return await asyncio.to_thread(_adb_text_device, serial, ["cmd", "wifi", "status"], 30)
    except AdbError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/wifi/scan")
async def api_wifi_scan(payload: WifiDeviceRequest) -> dict[str, Any]:
    serial = _need_device(payload.deviceId)
    def _work() -> dict[str, Any]:
        start = _adb_text_device(serial, ["cmd", "wifi", "start-scan"], 30)
        time.sleep(2)
        listing = _adb_text_device(serial, ["cmd", "wifi", "list-scan-results"], 30)
        nodes = _parse_scan_results(listing.get("stdout") or "")
        return {
            "command": f"adb -s {serial} shell cmd wifi list-scan-results",
            "startStdout": start.get("stdout", ""),
            "startStderr": start.get("stderr", ""),
            "stdout": listing.get("stdout", ""),
            "stderr": listing.get("stderr", ""),
            "code": listing.get("code", -1),
            "nodes": nodes,
        }
    try:
        return await asyncio.to_thread(_work)
    except AdbError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/wifi/disconnect")
async def api_wifi_disconnect(payload: WifiDeviceRequest) -> dict[str, Any]:
    serial = _need_device(payload.deviceId)
    try:
        return await asyncio.to_thread(_adb_text_device, serial, ["cmd", "wifi", "disconnect"], 30)
    except AdbError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/wifi/connect")
async def api_wifi_connect(payload: WifiConnectRequest) -> dict[str, Any]:
    serial = _need_device(payload.deviceId)
    ssid = str(payload.ssid or "")
    bssid = str(payload.bssid or "").strip().replace("-", ":").lower()
    security = str(payload.security or "").strip()
    password = str(payload.password or "")

    if not ssid:
        raise HTTPException(status_code=400, detail="SSID required")
    if not MAC_RE.match(bssid):
        raise HTTPException(status_code=400, detail="Invalid BSSID/MAC format")
    if security not in {"wpa2", "wpa3", "open"}:
        raise HTTPException(status_code=400, detail="Invalid security type")

    args = ["-s", serial, "shell", "cmd", "wifi", "connect-network", ssid, security]
    if security != "open" and password:
        args.append(password)
    args += ["-b", bssid]

    masked_pw = "***" if (security != "open" and password) else ("(saved)" if security != "open" else "")
    masked = f'adb -s {serial} shell cmd wifi connect-network "{ssid}" {security} {masked_pw} -b {bssid}'.strip()

    def _work() -> dict[str, Any]:
        steps: list[dict[str, Any]] = []

        off = _adb_text_device(serial, ["cmd", "wifi", "set-wifi-enabled", "disabled"], 30)
        off["label"] = "wifi-off"
        steps.append(off)
        time.sleep(1.5)

        on = _adb_text_device(serial, ["cmd", "wifi", "set-wifi-enabled", "enabled"], 30)
        on["label"] = "wifi-on"
        steps.append(on)
        time.sleep(3)

        conn = _adb_text(args, 40)
        conn["label"] = "connect-network"
        conn["command"] = masked
        steps.append(conn)
        return {
            "command": masked,
            "steps": steps,
            "stdout": conn.get("stdout", ""),
            "stderr": conn.get("stderr", ""),
            "code": conn.get("code", -1),
        }
    try:
        return await asyncio.to_thread(_work)
    except AdbError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# GenieACS Lab Backend APIs
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# GenieACS Lab Backend APIs
# ---------------------------------------------------------------------------

GENIEACS_DIR = "/data/local/tmp/adb_toolbox_genieacs"

INSTALL_GENIEACS_SH = r"""#!/data/data/com.termux/files/usr/bin/bash
export PATH=$PREFIX/bin:$PATH
# Termux cannot write /data/local/tmp on many Samsung builds (SELinux), so
# write to Termux HOME; the WebGUI reads it through `run-as com.termux`.
LOG_DIR="$HOME/.adb_toolbox_genieacs"
LOG="$LOG_DIR/install.log"
mkdir -p "$LOG_DIR" 2>/dev/null || true
touch "$LOG" 2>/dev/null || true
chmod 666 "$LOG" 2>/dev/null || true
echo "=== GenieACS Installation Started at $(date) ===" >> "$LOG" 2>/dev/null || true
# Capture to log; also mirror to terminal when running interactively.
if command -v tee >/dev/null 2>&1; then
  exec > >(tee -a "$LOG") 2>&1
else
  exec >> "$LOG" 2>&1
fi
set -u
echo "=== GenieACS Script Execution Initialized ==="
echo "Log file: $LOG"
echo "Device: $(uname -a 2>/dev/null || echo unknown)"

# --- Install-time flags (set by the Python side via string replacement) ---
INSTALL_STUN="__INSTALL_STUN__"
STUN_LISTEN_IP="__STUN_LISTEN_IP__"

# --- Snapshot original state so Revert can remove exactly what this installer added ---
STATE_DIR="$HOME/.adb_toolbox_genieacs/state"
mkdir -p "$STATE_DIR" 2>/dev/null || true
echo '1' > "$STATE_DIR/install_marker" 2>/dev/null || true
if [ ! -s "$STATE_DIR/termux_packages_before.txt" ]; then
  dpkg-query -W -f='${Package}\n' 2>/dev/null | sort -u > "$STATE_DIR/termux_packages_before.txt" || true
  echo "Recorded original Termux package list: $STATE_DIR/termux_packages_before.txt"
fi

# Kill any stale dpkg/apt processes holding the lock before updating/installing
pkill -9 apt apt-get dpkg dpkg-deb 2>/dev/null || true
rm -f /data/data/com.termux/files/usr/var/lib/dpkg/lock* /data/data/com.termux/files/usr/var/lib/apt/lists/lock 2>/dev/null || true
dpkg --configure -a || true
pkg update -y && pkg install -y -o Dpkg::Options::="--force-confnew" proot-distro curl wget git proot nodejs-lts ca-certificates openssl-tool
dpkg-query -W -f='${Package}\n' 2>/dev/null | sort -u > "$STATE_DIR/termux_packages_after.txt" || true
if [ -s "$STATE_DIR/termux_packages_before.txt" ]; then
  comm -13 "$STATE_DIR/termux_packages_before.txt" "$STATE_DIR/termux_packages_after.txt" > "$STATE_DIR/termux_packages_added.txt" 2>/dev/null || true
fi

# Setup Ubuntu ARM64 container if not installed
# proot-distro v5 stores containers at containers/<name>/rootfs and prints bare
# names with `list --quiet`; v4 used installed-rootfs/<name>. Support both.
PD_RUNTIME="${PREFIX:-/data/data/com.termux/files/usr}/var/lib/proot-distro"
has_ubuntu_container() {
  if proot-distro list --quiet 2>/dev/null | grep -qx "ubuntu"; then return 0; fi
  if [ -d "$PD_RUNTIME/containers/ubuntu/rootfs" ]; then return 0; fi
  if [ -d "$PD_RUNTIME/installed-rootfs/ubuntu" ]; then return 0; fi
  return 1
}
if ! has_ubuntu_container; then
  echo "Installing Ubuntu ARM64 via proot-distro..."
  proot-distro install ubuntu
fi

echo "Configuring environment inside Ubuntu PRoot..."
if proot-distro login ubuntu -- bash -lc '
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive

apt-get update
apt-get install -y curl wget gnupg git build-essential python3 ca-certificates lsb-release procps iproute2

# Install Node.js 20 LTS if needed
if ! command -v node >/dev/null 2>&1 || [[ "$(node -v 2>/dev/null || true)" != v20* ]]; then
  echo "Installing Node.js 20 LTS..."
  curl -fsSL https://deb.nodesource.com/setup_20.x | bash -
  apt-get install -y nodejs
fi

# Install MongoDB (ARM64) if needed
if ! command -v mongod >/dev/null 2>&1; then
  echo "Installing MongoDB (ARM64)..."
  # Strategy 1: distro package names (varies by Ubuntu release)
  apt-get install -y mongodb-server mongodb || apt-get install -y mongodb || true

  # Strategy 2: official MongoDB repo (try jammy ARM64 as compatible fallback for newer releases)
  if ! command -v mongod >/dev/null 2>&1; then
    echo "Trying official MongoDB apt repository (jammy/7.0 arm64 fallback)..."
    install -d -m 0755 /etc/apt/keyrings || true
    curl -fsSL https://www.mongodb.org/static/pgp/server-7.0.asc | gpg --dearmor -o /etc/apt/keyrings/mongodb-server-7.0.gpg || true
    echo "deb [ arch=arm64 signed-by=/etc/apt/keyrings/mongodb-server-7.0.gpg ] https://repo.mongodb.org/apt/ubuntu jammy/mongodb-org/7.0 multiverse" > /etc/apt/sources.list.d/mongodb-org-7.0.list
    apt-get update || true
    apt-get install -y mongodb-org || true
  fi

  # Strategy 3: official tarball fallback (ARM64 Ubuntu 22.04 build)
  if ! command -v mongod >/dev/null 2>&1; then
    echo "Trying MongoDB tarball fallback..."
    MONGO_VER="7.0.14"
    MONGO_TGZ="mongodb-linux-aarch64-ubuntu2204-${MONGO_VER}.tgz"
    MONGO_URL="https://fastdl.mongodb.org/linux/${MONGO_TGZ}"
    cd /tmp
    rm -rf "mongodb-linux-aarch64-ubuntu2204-${MONGO_VER}" "$MONGO_TGZ" || true
    if curl -fL --retry 3 --retry-delay 2 -o "$MONGO_TGZ" "$MONGO_URL"; then
      tar -xzf "$MONGO_TGZ"
      install -m 0755 "mongodb-linux-aarch64-ubuntu2204-${MONGO_VER}/bin/"* /usr/local/bin/
    else
      echo "ERROR: Failed to download MongoDB tarball from $MONGO_URL"
    fi
  fi
fi

if ! command -v mongod >/dev/null 2>&1; then
  echo "ERROR: mongod is not installed. GenieACS requires MongoDB."
  echo "Please install an ARM64-compatible MongoDB in this Ubuntu proot and rerun."
  exit 20
fi
if ! mongod --version >/dev/null 2>&1; then
  echo "ERROR: mongod exists but cannot run (missing shared libraries?)."
  ldd "$(command -v mongod)" 2>/dev/null | grep "not found" || true
  exit 21
fi

mkdir -p /data/db /var/log/genieacs /opt/genieacs/config
echo "mongod installed: $(command -v mongod) ($(mongod --version | head -n1))"

# Install GenieACS globally
echo "Installing GenieACS..."
npm install -g genieacs

# GenieACS native STUN (GENIEACS_STUN_PORT=3478) is configured in genieacs.env
# and started via --stun-port CLI flags in start.sh. No external Python
# STUN server is deployed, so UDP 3478 is free for genieacs-cwmp.

cat << "EOF" > /opt/genieacs/genieacs.env
GENIEACS_CWMP_IP=0.0.0.0
GENIEACS_CWMP_PORT=7547
GENIEACS_NBI_IP=0.0.0.0
GENIEACS_NBI_PORT=7557
GENIEACS_FS_IP=0.0.0.0
GENIEACS_FS_PORT=7567
GENIEACS_UI_IP=0.0.0.0
GENIEACS_UI_PORT=3000
GENIEACS_UI_JWT_SECRET=adb_toolbox_secure_jwt_secret_2026
MONGODB_URI=mongodb://127.0.0.1:27017/genieacs
# Native STUN (TR-069/TR-111) — GenieACS cwmp binds UDP directly so CPEs can
# reach it on 3478/UDP. This replaces the external Python stun_server.py.
GENIEACS_STUN_PORT=3478
GENIEACS_STUN_INTERFACE=0.0.0.0
EOF

cat << "EOF" > /opt/genieacs/start.sh
#!/bin/bash
set -eu

if [ -f /opt/genieacs/genieacs.env ]; then
  set -a
  # shellcheck disable=SC1091
  . /opt/genieacs/genieacs.env
  set +a
fi

mkdir -p /data/db /var/log/genieacs

if ! command -v mongod >/dev/null 2>&1; then
  echo "ERROR: mongod not found. Install MongoDB first." >&2
  exit 10
fi

start_mongo() {
  if pgrep -x mongod >/dev/null 2>&1; then
    echo "mongod already running"
    return 0
  fi
  echo "Starting mongod..."
  mongod --dbpath /data/db --bind_ip 127.0.0.1 --port 27017 --logpath /var/log/mongodb.log --fork
}

wait_mongo() {
  for i in $(seq 1 30); do
    if command -v mongosh >/dev/null 2>&1; then
      mongosh --quiet --host 127.0.0.1 --port 27017 --eval "db.runCommand({ping:1}).ok" >/dev/null 2>&1 && return 0
    elif command -v mongo >/dev/null 2>&1; then
      mongo --quiet --host 127.0.0.1 --port 27017 --eval "db.runCommand({ping:1}).ok" >/dev/null 2>&1 && return 0
    else
      (echo > /dev/tcp/127.0.0.1/27017) >/dev/null 2>&1 && return 0
    fi
    sleep 1
  done
  return 1
}

start_mongo
if ! wait_mongo; then
  echo "ERROR: MongoDB did not become ready on 127.0.0.1:27017" >&2
  tail -n 60 /var/log/mongodb.log >&2 2>/dev/null || true
  exit 11
fi
echo "MongoDB is ready on 127.0.0.1:27017"

for svc in cwmp nbi fs ui; do
  if ! command -v "genieacs-$svc" >/dev/null 2>&1; then
    echo "ERROR: genieacs-$svc not found in PATH" >&2
    exit 12
  fi
  pkill -f "genieacs-$svc" >/dev/null 2>&1 || true
  if [ "$svc" = "cwmp" ]; then
    # GenieACS native STUN: listen on UDP 3478 so CPEs can reach it directly.
    # CLI flags take precedence over env vars for genieacs-cwmp 1.2.16.
    nohup "genieacs-cwmp" --stun-port 3478 --stun-interface 0.0.0.0 > "/var/log/genieacs/cwmp.log" 2>&1 &
  else
    nohup "genieacs-$svc" > "/var/log/genieacs/$svc.log" 2>&1 &
  fi
  started=0
  for i in $(seq 1 10); do
    if pgrep -f "genieacs-$svc" >/dev/null 2>&1; then
      started=1
      break
    fi
    sleep 1
  done
  if [ "$started" != "1" ]; then
    echo "ERROR: genieacs-$svc failed to start" >&2
    tail -n 80 "/var/log/genieacs/$svc.log" >&2 2>/dev/null || true
    exit 13
  fi
  echo "genieacs-$svc: started"
done

echo "GenieACS services started successfully."
EOF
chmod +x /opt/genieacs/start.sh

cat << "EOF" > /opt/genieacs/stop.sh
#!/bin/bash
set -u
pkill -f "genieacs-" >/dev/null 2>&1 || true
pkill -x mongod >/dev/null 2>&1 || true
echo "GenieACS services stopped."
EOF
chmod +x /opt/genieacs/stop.sh

echo "=== GenieACS install completed (MongoDB + GenieACS present) ==="
'; then
  echo "=== Ubuntu/GenieACS install/config completed ==="
else
  rc=$?
  echo "ERROR: Ubuntu/GenieACS install/config failed (exit $rc). See logs above." >&2
  echo "=== Done (with errors) ==="
  exit "$rc"
fi

echo "=== Starting GenieACS services (persistent session) ==="
KEEPER_PID_FILE="$LOG_DIR/genieacs-session.pid"
if [ -f "$KEEPER_PID_FILE" ]; then
  old_pid=$(cat "$KEEPER_PID_FILE" 2>/dev/null || true)
  [ -n "$old_pid" ] && kill "$old_pid" 2>/dev/null || true
  rm -f "$KEEPER_PID_FILE" 2>/dev/null || true
fi
# Stop services left behind by a previous non-persistent login.
proot-distro login ubuntu -- bash -lc 'if [ -x /opt/genieacs/stop.sh ]; then /opt/genieacs/stop.sh; fi' >/dev/null 2>&1 || true
termux-wake-lock >/dev/null 2>&1 || true
# Keep the proot session alive so Android does not tear down mongod/genieacs
# when the install login exits.
if command -v nohup >/dev/null 2>&1; then
  nohup proot-distro login ubuntu -- bash -lc '/opt/genieacs/start.sh && exec sleep 2147483647' >> "$LOG_DIR/genieacs-session.log" 2>&1 &
else
  proot-distro login ubuntu -- bash -lc '/opt/genieacs/start.sh && exec sleep 2147483647' >> "$LOG_DIR/genieacs-session.log" 2>&1 &
fi
echo $! > "$KEEPER_PID_FILE"
wait_port() {
  for i in $(seq 1 20); do
    (echo > /dev/tcp/127.0.0.1/$1) >/dev/null 2>&1 && return 0
    sleep 1
  done
  return 1
}
if wait_port 27017 && wait_port 7547; then
  echo "=== GenieACS services started successfully (keeper PID $(cat "$KEEPER_PID_FILE" 2>/dev/null)) ==="
  echo "=== Done ==="
  exit 0
else
  echo "WARN: GenieACS ports did not become ready; run Health Check for details." >&2
  echo "=== Done ==="
  exit 0
fi
"""

CONTROL_GENIEACS_SH = r"""#!/data/data/com.termux/files/usr/bin/bash
export PATH=$PREFIX/bin:$PATH
ACTION="$1"
# Termux cannot write /data/local/tmp on many Samsung builds (SELinux), so
# write to Termux HOME; the WebGUI reads it through `run-as com.termux`.
LOG_DIR="$HOME/.adb_toolbox_genieacs"
LOG="$LOG_DIR/runtime.log"
mkdir -p "$LOG_DIR" 2>/dev/null || true
touch "$LOG" 2>/dev/null || true
chmod 666 "$LOG" 2>/dev/null || true
echo "=== GenieACS Control Action: $ACTION at $(date) ===" >> "$LOG" 2>/dev/null || true
if command -v tee >/dev/null 2>&1; then
  exec > >(tee -a "$LOG") 2>&1
else
  exec >> "$LOG" 2>&1
fi
echo "Log file: $LOG"
echo "=== GenieACS Control Action: $ACTION ==="
echo "Device: $(uname -a 2>/dev/null || echo unknown)"

termux-wake-lock || true

KEEPER_PID_FILE="$LOG_DIR/genieacs-session.pid"

stop_keeper() {
  if [ -f "$KEEPER_PID_FILE" ]; then
    pid=$(cat "$KEEPER_PID_FILE" 2>/dev/null || true)
    if [ -n "$pid" ]; then
      kill "$pid" 2>/dev/null || true
      sleep 1
      kill -9 "$pid" 2>/dev/null || true
    fi
    rm -f "$KEEPER_PID_FILE" 2>/dev/null || true
  fi
}

stop_services() {
  proot-distro login ubuntu -- bash -lc 'if [ -x /opt/genieacs/stop.sh ]; then /opt/genieacs/stop.sh; else pkill -f "genieacs-" >/dev/null 2>&1 || true; pkill -x mongod >/dev/null 2>&1 || true; fi' 2>/dev/null || true
}

start_keeper() {
  stop_keeper
  stop_services
  termux-wake-lock >/dev/null 2>&1 || true
  if command -v nohup >/dev/null 2>&1; then
    nohup proot-distro login ubuntu -- bash -lc '/opt/genieacs/start.sh && exec sleep 2147483647' >> "$LOG_DIR/genieacs-session.log" 2>&1 &
  else
    proot-distro login ubuntu -- bash -lc '/opt/genieacs/start.sh && exec sleep 2147483647' >> "$LOG_DIR/genieacs-session.log" 2>&1 &
  fi
  echo $! > "$KEEPER_PID_FILE"
}

wait_port() {
  for i in $(seq 1 20); do
    (echo > /dev/tcp/127.0.0.1/$1) >/dev/null 2>&1 && return 0
    sleep 1
  done
  return 1
}

# UDP port check (for STUN) - use /proc/net/udp which is always available
wait_udp_port() {
  local port=$1
  local port_hex=$(printf "%04X" "$port")
  for i in $(seq 1 10); do
    if grep -q ":$port_hex " /proc/net/udp 2>/dev/null; then
      return 0
    fi
    sleep 1
  done
  return 1
}

# STUN-only control actions (Termux-based Python STUN server)
stun_install() {
  # GenieACS native STUN: STUN is handled by genieacs-cwmp (started via
  # start.sh with --stun-port 3478 --stun-interface 0.0.0.0 and
  # GENIEACS_STUN_PORT/GENIEACS_STUN_INTERFACE in genieacs.env). No external
  # Python stun_server.py is deployed, so UDP 3478 is free for GenieACS.
  TERMUX_HOME="/data/data/com.termux/files/home"
  echo "GenieACS native STUN configured on UDP 3478 (GENIEACS_STUN_PORT=3478)"
  if [ -f "$TERMUX_HOME/stun_server.py" ]; then
    echo "WARN: stale stun_server.py found; removing so UDP 3478 is free for GenieACS"
    rm -f "$TERMUX_HOME/stun_server.py"
  fi
  # Verify genieacs-cwmp is running
  if ! pgrep -f "genieacs-cwmp" >/dev/null 2>&1; then
    echo "ERROR: genieacs-cwmp not running (STUN handled by cwmp)" >&2
    exit 1
  fi
  echo "$$" > "$LOG_DIR/stun.pid"
  echo "GenieACS native STUN active"
  exit 0
}

stun_start() {
  # GenieACS native STUN: cwmp handles STUN via env vars and CLI flags.
  TERMUX_HOME="/data/data/com.termux/files/home"
  if [ -f "$TERMUX_HOME/stun_server.py" ]; then
    echo "WARN: stale stun_server.py found; removing so UDP 3478 is free for GenieACS"
    rm -f "$TERMUX_HOME/stun_server.py"
  fi
  if ! pgrep -f "genieacs-cwmp" >/dev/null 2>&1; then
    echo "ERROR: genieacs-cwmp not running (STUN handled by cwmp)" >&2
    return 1
  fi
  echo "$$" > "$LOG_DIR/stun.pid"
  echo "GenieACS native STUN active"
  return 0
}

stun_stop() {
  # GenieACS native STUN: cwmp handles STUN; nothing to stop separately.
  rm -f "$LOG_DIR/stun.pid"
  echo "GenieACS native STUN (cwmp) unchanged"
  return 0
}

set +e
case "$ACTION" in
  start|restart)
    echo "[proot] starting persistent session..."
    start_keeper
    if wait_port 27017 && wait_port 7547; then
      echo "[proot] services are listening (keeper PID $(cat "$KEEPER_PID_FILE" 2>/dev/null))"
      rc=0
    else
      echo "ERROR: GenieACS ports did not become ready" >&2
      rc=1
    fi
    ;;
  stop)
    echo "[proot] stopping..."
    stop_services
    stop_keeper
    echo "[proot] services stopped"
    rc=0
    ;;
  stun-start)
    echo "[proot] starting turnserver (STUN)..."
    if stun_start; then
      echo "STUN server started"
      rc=0
    else
      echo "ERROR: STUN server failed to start" >&2
      rc=1
    fi
    ;;
  stun-stop)
    echo "[proot] stopping turnserver (STUN)..."
    if stun_stop; then
      echo "STUN server stopped"
      rc=0
    else
      echo "ERROR: STUN server failed to stop" >&2
      rc=1
    fi
    ;;
  stun-restart)
    echo "[proot] restarting turnserver (STUN)..."
    stun_stop
    if stun_start; then
      echo "STUN server restarted"
      rc=0
    else
      echo "ERROR: STUN server failed to restart" >&2
      rc=1
    fi
    ;;
  stun-install)
    echo "[proot] installing coturn (STUN)..."
    if stun_install; then
      echo "STUN server installed and started"
      rc=0
    else
      echo "ERROR: STUN server installation failed" >&2
      rc=1
    fi
    ;;
  *)
    echo "Unknown action: $ACTION" >&2
    rc=2
    ;;
esac
set -e
if [ $rc -ne 0 ]; then
  echo "ERROR: Action $ACTION failed (exit $rc)" >&2
  echo "=== Action $ACTION failed ==="
  exit $rc
fi
echo "=== Action $ACTION finished successfully ==="
"""

HEALTH_GENIEACS_SH = r"""#!/data/data/com.termux/files/usr/bin/bash
export PATH=$PREFIX/bin:$PATH
# Termux cannot write /data/local/tmp on many Samsung builds (SELinux), so
# write to Termux HOME; the WebGUI reads it through `run-as com.termux`.
# Optionally mirror to /sdcard/Download when Termux has storage permission.
LOG_DIR="$HOME/.adb_toolbox_genieacs"
LOG="$LOG_DIR/health.log"
mkdir -p "$LOG_DIR" 2>/dev/null || true
: > "$LOG" 2>/dev/null || true
chmod 666 "$LOG" 2>/dev/null || true
MIRROR_LOG=""
mkdir -p /sdcard/Download/adb_toolbox_genieacs 2>/dev/null || true
if (echo __mirror_test__ >> /sdcard/Download/adb_toolbox_genieacs/health.log) 2>/dev/null; then
  MIRROR_LOG=/sdcard/Download/adb_toolbox_genieacs/health.log
  : > "$MIRROR_LOG" 2>/dev/null || true
  chmod 666 "$MIRROR_LOG" 2>/dev/null || true
fi

termux-wake-lock >/dev/null 2>&1 || true
trap 'termux-wake-unlock >/dev/null 2>&1 || true' EXIT

log_write() {
  printf '%s\n' "$1" >> "$LOG" 2>/dev/null || true
  if [ -n "$MIRROR_LOG" ]; then printf '%s\n' "$1" >> "$MIRROR_LOG" 2>/dev/null || true; fi
}

emit() {
  d=$(printf '%s' "$3" | tr '\n' ' ' | tr -s ' ' 2>/dev/null)
  line="CHECK|$1|$2|$d"
  echo "$line"
  log_write "$line"
}

# Run a command with a hard time limit. Uses coreutils timeout when present,
# otherwise a small watchdog so a stuck proot login can never hang the check.
run_bounded() {
  secs="$1"; shift
  if command -v timeout >/dev/null 2>&1; then
    timeout "$secs" "$@"
    return $?
  fi
  "$@" &
  pid=$!
  ( sleep "$secs"; kill -TERM "$pid" 2>/dev/null; sleep 3; kill -KILL "$pid" 2>/dev/null ) >/dev/null 2>&1 &
  wd=$!
  wait "$pid"; rc=$?
  kill "$wd" 2>/dev/null || true
  return $rc
}

port_open() {
  if command -v timeout >/dev/null 2>&1; then
    timeout 3 bash -c "echo > /dev/tcp/127.0.0.1/$1" >/dev/null 2>&1
  else
    (echo > /dev/tcp/127.0.0.1/$1) >/dev/null 2>&1
  fi
}

HDR="=== GenieACS Health Check at $(date) ==="
echo "$HDR"
log_write "$HDR"

emit termux ok "Termux shell running on $(uname -m)"
if command -v proot-distro >/dev/null 2>&1; then emit termux_proot_distro ok "$(command -v proot-distro)"; else emit termux_proot_distro fail "proot-distro not installed (pkg install proot-distro)"; fi
if command -v proot >/dev/null 2>&1; then emit termux_proot ok "$(command -v proot)"; else emit termux_proot fail "proot not installed (pkg install proot)"; fi
if command -v node >/dev/null 2>&1; then emit termux_node ok "$(node -v 2>/dev/null)"; else emit termux_node warn "node not found in Termux (only needed during install)"; fi
if command -v curl >/dev/null 2>&1; then emit termux_curl ok "$(command -v curl)"; else emit termux_curl warn "curl not found in Termux (needed for install/public IP detection)"; fi
if command -v wget >/dev/null 2>&1; then emit termux_wget ok "$(command -v wget)"; else emit termux_wget warn "wget not found in Termux (needed during install)"; fi

PD_RUNTIME="${PREFIX:-/data/data/com.termux/files/usr}/var/lib/proot-distro"
has_ubuntu_container() {
  if proot-distro list --quiet 2>/dev/null | grep -qx "ubuntu"; then return 0; fi
  if [ -d "$PD_RUNTIME/containers/ubuntu/rootfs" ]; then return 0; fi
  if [ -d "$PD_RUNTIME/installed-rootfs/ubuntu" ]; then return 0; fi
  return 1
}

if has_ubuntu_container; then
  emit ubuntu_distro ok "Ubuntu PRoot container present ($PD_RUNTIME)"

  # Ports are shared with Termux (proot uses the host network namespace), so
  # check them from here: they still work if an in-distro login is stuck.
  for p in 27017 7547 7557 7567 3000; do
    if port_open "$p"; then
      emit "ubuntu_port_$p" ok "127.0.0.1:$p accepting connections"
    else
      emit "ubuntu_port_$p" fail "127.0.0.1:$p not accepting connections"
    fi
  done

  # UDP port check for STUN (3478) is done by ADB-side check (_pc_service_checks)
  # which runs outside proot and can read /proc/net/udp reliably.
  # Skip this check here since proot-distro login cannot read /proc/net/udp.
  emit ubuntu_port_3478_udp skip "checked via ADB-side scan (see _pc_service_checks)"

  INNER='
BT() {
  if command -v timeout >/dev/null 2>&1; then timeout "$@"; else shift; "$@"; fi
}
emit() {
  d=$(printf "%s" "$3" | tr "\n" " " | tr -s " " 2>/dev/null)
  printf "CHECK|%s|%s|%s\n" "$1" "$2" "$d" >> "$HEALTH_LOG" 2>/dev/null || true
}
for b in mongod node npm; do
  if command -v "$b" >/dev/null 2>&1; then
    v=""
    case "$b" in
      mongod) v=$(BT 10 mongod --version 2>/dev/null | head -n1) ;;
      node) v=$(BT 5 node -v 2>/dev/null) ;;
      npm) v=$(BT 10 npm -v 2>/dev/null) ;;
    esac
    emit "ubuntu_bin_$b" ok "$(command -v "$b") ${v}"
  else
    emit "ubuntu_bin_$b" fail "not found in PATH"
  fi
done
for s in cwmp nbi fs ui; do
  b="genieacs-$s"
  if command -v "$b" >/dev/null 2>&1; then
    emit "ubuntu_bin_$b" ok "$(command -v "$b")"
  else
    emit "ubuntu_bin_$b" fail "not found in PATH"
  fi
done
# Check for GenieACS native STUN (replaces external Python stun_server.py).
# Termux home is at /data/data/com.termux/files/home
TERMUX_HOME="/data/data/com.termux/files/home"
if [ -f "$TERMUX_HOME/stun_server.py" ]; then
  emit termux_stun_script warn "stale stun_server.py present (UDP 3478 may conflict with GenieACS)"
else
  emit termux_stun_script ok "no external stun_server.py (GenieACS native STUN on UDP 3478)"
fi
if [ -f /opt/genieacs/genieacs.env ]; then
  if grep -q "^GENIEACS_STUN_PORT=3478$" /opt/genieacs/genieacs.env 2>/dev/null; then
    emit genieacs_stun_env ok "GENIEACS_STUN_PORT=3478 in genieacs.env"
  else
    emit genieacs_stun_env warn "GENIEACS_STUN_PORT not set in genieacs.env (STUN may not work)"
  fi
  if grep -q "^GENIEACS_STUN_INTERFACE=0.0.0.0$" /opt/genieacs/genieacs.env 2>/dev/null; then
    emit genieacs_stun_interface ok "GENIEACS_STUN_INTERFACE=0.0.0.0 in genieacs.env"
  else
    emit genieacs_stun_interface warn "GENIEACS_STUN_INTERFACE not set in genieacs.env"
  fi
else
  emit genieacs_stun_env fail "genieacs.env missing (STUN env vars unavailable)"
fi
if command -v npm >/dev/null 2>&1; then
  root=$(BT 15 npm root -g 2>/dev/null)
  if [ -n "$root" ] && [ -d "$root/genieacs" ]; then
    emit ubuntu_npm_genieacs ok "$root/genieacs"
  else
    emit ubuntu_npm_genieacs fail "genieacs not installed globally via npm"
  fi
else
  emit ubuntu_npm_genieacs fail "npm not found in PATH"
fi
# NOTE: Do not detect processes with `ps` here. This health script is typed
# into the Termux terminal and then runs `proot-distro login`; if the terminal
# is already inside a proot session the new login is nested and only sees its
# own processes, producing false "not running" results. ADB runs outside every
# proot session, so Host-side `ps` in _pc_service_checks() is authoritative.
if command -v mongosh >/dev/null 2>&1; then
  if BT 10 mongosh --quiet --host 127.0.0.1 --port 27017 --eval "db.runCommand({ping:1}).ok" >/dev/null 2>&1; then
    emit ubuntu_mongo_ping ok "MongoDB ping succeeded (mongosh)"
  else
    emit ubuntu_mongo_ping fail "MongoDB ping failed (mongosh)"
  fi
elif command -v mongo >/dev/null 2>&1; then
  if BT 10 mongo --quiet --host 127.0.0.1 --port 27017 --eval "db.runCommand({ping:1}).ok" >/dev/null 2>&1; then
    emit ubuntu_mongo_ping ok "MongoDB ping succeeded (mongo)"
  else
    emit ubuntu_mongo_ping fail "MongoDB ping failed (mongo)"
  fi
elif BT 3 bash -c "echo > /dev/tcp/127.0.0.1/27017" >/dev/null 2>&1; then
  emit ubuntu_mongo_ping ok "TCP 27017 open (mongo shell unavailable; ping not run)"
else
  emit ubuntu_mongo_ping fail "MongoDB not reachable on 127.0.0.1:27017"
fi
# STUN config in GenieACS Admin > Config: cwmp.udpConnectionRequestPort = 3478
if command -v mongosh >/dev/null 2>&1; then
  stun_port=$(BT 10 mongosh --quiet --host 127.0.0.1 --port 27017 genieacs --eval "var d=db.config.findOne({_id: \"cwmp.udpConnectionRequestPort\"}); print(d ? d.value : \"\")" 2>/dev/null | tr -d "[:space:]")
  if [ "$stun_port" = "3478" ]; then
    emit ubuntu_stun_config ok "cwmp.udpConnectionRequestPort=3478"
  elif [ -n "$stun_port" ]; then
    emit ubuntu_stun_config warn "cwmp.udpConnectionRequestPort=$stun_port (expected 3478)"
  else
    emit ubuntu_stun_config warn "cwmp.udpConnectionRequestPort not set (click Apply GenieACS Config)"
  fi
fi
if [ -x /opt/genieacs/start.sh ]; then emit ubuntu_start_script ok "/opt/genieacs/start.sh"; else emit ubuntu_start_script fail "missing or not executable"; fi
if [ -f /opt/genieacs/genieacs.env ]; then emit ubuntu_env_file ok "/opt/genieacs/genieacs.env"; else emit ubuntu_env_file warn "missing (services may use defaults)"; fi
if [ -d /data/db ]; then emit ubuntu_db_dir ok "/data/db"; else emit ubuntu_db_dir fail "missing MongoDB data directory /data/db"; fi
'

  # Expose the health log to the in-distro checks, then bound the whole login
  # so a stuck proot/lock cannot leave the check INCOMPLETE. Create the bind
  # target in the rootfs so proot always has a real directory to mount onto.
  ROOTFS_DIR="$PD_RUNTIME/containers/ubuntu/rootfs"
  [ -d "$ROOTFS_DIR" ] || ROOTFS_DIR="$PD_RUNTIME/installed-rootfs/ubuntu"
  mkdir -p "$ROOTFS_DIR/tmp/genie-health" 2>/dev/null || true
  run_bounded 60 proot-distro login ubuntu --bind "$LOG_DIR:/tmp/genie-health" -- env HEALTH_LOG=/tmp/genie-health/health.log bash --noprofile --norc -c "$INNER" </dev/null 2>/dev/null
  rc=$?
  if [ "$rc" -eq 0 ]; then
    emit ubuntu_proot_cli ok "in-distro checks completed"
  elif [ "$rc" -eq 124 ] || [ "$rc" -eq 137 ] || [ "$rc" -eq 143 ]; then
    emit ubuntu_proot_cli fail "timed out running checks inside Ubuntu (proot login >60s)"
  else
    emit ubuntu_proot_cli fail "proot login failed (exit $rc)"
  fi
else
  emit ubuntu_distro fail "Ubuntu PRoot container not installed"
fi

echo "HEALTH_DONE"
log_write "HEALTH_DONE"
"""

class GenieDeviceRequest(BaseModel):
    serial: str = Field(..., min_length=1)

class GenieProvisionRequest(BaseModel):
    serial: str = Field(..., min_length=1)

class GenieServiceRequest(BaseModel):
    serial: str = Field(..., min_length=1)
    action: str = Field(..., min_length=1)

class GenieCpeTaskRequest(BaseModel):
    serial: str = Field(..., min_length=1)
    deviceId: str = Field(..., min_length=1)
    task: str = Field(..., min_length=1)

class GenieRevertRequest(BaseModel):
    serial: str = Field(..., min_length=1)
    # Full cleanup is the default: remove everything the installer added.
    remove_forwards: bool = True
    remove_staged_files: bool = True
    stop_services: bool = True
    uninstall_genieacs: bool = True
    uninstall_mode: str = Field("proot", min_length=1)  # 'proot' or 'app'
    revert_bootstrap: bool = True
    revert_device_tweaks: bool = True
    remove_termux_packages: bool = True
    revert_stun: bool = True


def _termux_run(serial: str, script_path: str, log_name: str = "install.log", action_label: str = "", stage_name: str = "script.sh") -> dict[str, Any]:
    # Ensure staging/log directories exist and are accessible.
    # /data/local/tmp is adb-readable but may NOT be writable by Termux app UID on some Samsung builds.
    # /sdcard/Download is adb-readable and Termux-writable when storage permission is granted.
    for cmd in [
        "mkdir -p /data/local/tmp/adb_toolbox_genieacs && chmod 777 /data/local/tmp/adb_toolbox_genieacs",
        "mkdir -p /sdcard/Download/adb_toolbox_genieacs 2>/dev/null || true",
    ]:
        try:
            adb_shell(serial, cmd, timeout=10)
        except Exception:
            pass

    for p in (f"/data/local/tmp/adb_toolbox_genieacs/{log_name}", f"/sdcard/Download/adb_toolbox_genieacs/{log_name}"):
        try:
            adb_shell(serial, f"touch {p} 2>/dev/null || true; chmod 666 {p} 2>/dev/null || true", timeout=10)
        except Exception:
            pass

    label = f" ({action_label})" if action_label else ""
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    marker = f"=== ADB Toolbox: staging script{label} at {ts} ==="

    def _log(msg: str) -> None:
        safe = msg.replace("'", "'\"'\"'")
        for p in (f"/data/local/tmp/adb_toolbox_genieacs/{log_name}", f"/sdcard/Download/adb_toolbox_genieacs/{log_name}"):
            try:
                adb_shell(serial, f"echo '{safe}' >> {p} 2>/dev/null || true", timeout=10)
            except Exception:
                pass

    # Marker includes action label so start/stop are distinguishable even if script fails to launch.
    _log(marker)

    # Verify Termux is installed
    try:
        pkg_check = adb_shell(serial, "pm path com.termux 2>/dev/null || echo NOT_INSTALLED", timeout=10)
    except Exception as e:
        pkg_check = None
        _log(f"WARNING: could not check Termux install: {e}")
    if pkg_check is not None and "NOT_INSTALLED" in (pkg_check.stdout or "") and "package:" not in (pkg_check.stdout or ""):
        msg = "Termux (com.termux) is not installed on the device. Install Termux (F-Droid build) first."
        _log(f"ERROR: {msg}")
        return {"ok": False, "method": "termux-input", "error": msg}

    # Push script under an action-specific name so the one-paste fallback for
    # one action never runs a script staged by a different action.
    remote_script = f"/data/local/tmp/adb_toolbox_genieacs/{stage_name}"
    manual_command = f"bash {remote_script}"
    try:
        run_adb(["push", script_path, remote_script], serial=serial, timeout=30)
        adb_shell(serial, f"chmod 755 {remote_script}", timeout=10)
    except Exception as e:
        _log(f"ERROR: failed to stage script: {e}")
        return {"ok": False, "method": "stage", "error": f"Failed to stage script: {e}", "manual_command": manual_command}

    # Launch Termux and type the command directly into the visible terminal.
    # RunCommandService was removed: it needs extra Termux configuration and
    # executes invisibly. Typing the command lets the user see exactly what is
    # run on the phone, together with its output.
    try:
        try:
            run_adb(["shell", "input", "keyevent", "224"], serial=serial, timeout=5)  # wake
        except Exception:
            pass
        run_adb(["shell", "monkey", "-p", "com.termux", "-c", "android.intent.category.LAUNCHER", "1"], serial=serial, timeout=10)
        time.sleep(2.0)
        # Clear any partial prompt text, then type command.
        # Important: use bash (not sh) because our scripts use bash features.
        for _ in range(8):
            try:
                run_adb(["shell", "input", "keyevent", "67"], serial=serial, timeout=5)
            except Exception:
                break
        try:
            run_adb(["shell", "input", "keyevent", "KEYCODE_MOVE_END"], serial=serial, timeout=5)
        except Exception:
            pass
        # Keep the command in the foreground so the Termux terminal visibly shows
        # the entered command and the script output as it runs.
        typed = f"bash {remote_script}"
        cmd_text = typed.replace(" ", "%s")
        run_adb(["shell", "input", "text", cmd_text], serial=serial, timeout=15)
        time.sleep(0.4)
        run_adb(["shell", "input", "keyevent", "66"], serial=serial, timeout=5)  # Enter
        _log(f"=== ADB Toolbox: typed command sent{label}: {typed} ===")
    except Exception as e:
        _log(f"=== ADB Toolbox: typed command failed{label}: {e} ===")
        return {
            "ok": False,
            "method": "termux-input",
            "error": f"Could not type the command into Termux: {e}",
            "manual_command": manual_command,
        }

    return {
        "ok": True,
        "method": "termux-input",
        "message": f"Command typed into the Termux terminal{label}. Keep Termux open/unlocked with the shell prompt focused.",
        "manual_command": manual_command,
    }

def _is_valid_ipv4(value: str) -> bool:
    parts = (value or "").strip().split(".")
    if len(parts) != 4:
        return False
    for p in parts:
        if not p.isdigit() or not (0 <= int(p) <= 255):
            return False
    return True


def _is_public_ipv4(value: str) -> bool:
    """True only for a globally routable IPv4 address (not LAN/CGNAT/loopback)."""
    if not _is_valid_ipv4(value):
        return False
    try:
        addr = ipaddress.IPv4Address(value.strip())
    except ValueError:
        return False
    return not (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


GENIE_STATE_DIR = "/data/local/tmp/adb_toolbox_genieacs/state"


def _capture_device_tweak_state(serial: str) -> dict[str, str]:
    """Record the phone's original settings once, before provisioning changes them."""
    state: dict[str, str] = {}
    try:
        adb_shell(serial, f"mkdir -p {GENIE_STATE_DIR} && chmod 777 {GENIE_STATE_DIR}", timeout=10)
    except Exception:
        return state

    entries = {
        "phantom_procs": "settings get global settings_enable_monitor_phantom_procs",
        "max_phantom": "device_config get activity_manager max_phantom_processes",
        "sync_disabled": "device_config get_sync_disabled_for_tests",
        "termux_whitelisted": "cmd deviceidle whitelist | grep -q com.termux && echo 1 || echo 0",
        "stay_on_while_plugged_in": "settings get global stay_on_while_plugged_in",
    }
    current: dict[str, str] = {}
    for key, cmd in entries.items():
        try:
            proc = adb_shell(serial, f"{cmd} 2>/dev/null | tail -n1", timeout=10)
            current[key] = (proc.stdout or "").strip()
        except Exception:
            current[key] = ""

    # If provisioning is re-run while our tweaks are already active, the live
    # values are not the phone's originals. Store the stock defaults instead so
    # a later revert does not simply re-apply the tweaks.
    looks_tweaked = (
        current.get("phantom_procs") == "false"
        and current.get("max_phantom") == "2147483647"
        and current.get("sync_disabled") == "persistent"
    )
    stock_defaults = {
        "phantom_procs": "null",
        "max_phantom": "32",
        "sync_disabled": "none",
        "termux_whitelisted": "0",
    }

    for key in entries:
        path = f"{GENIE_STATE_DIR}/{key}.txt"
        # Unknown/new keys always capture the live value; only the known legacy
        # tweak keys use hardcoded stock defaults.
        value = stock_defaults[key] if (looks_tweaked and key in stock_defaults) else current.get(key, "")
        safe = value.replace("'", "'\"'\"'")
        # Capture only once: re-provisioning must not overwrite the true original value.
        script = (
            f"if [ ! -f {path} ]; then "
            f"printf '%s\\n' '{safe}' > {path} 2>/dev/null; "
            f"fi; cat {path} 2>/dev/null || echo ''"
        )
        try:
            proc = adb_shell(serial, script, timeout=10)
            lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
            state[key] = lines[-1] if lines else ""
        except Exception:
            state[key] = ""
    return state


def _read_remote_file(serial: str, path: str, timeout: int = 10) -> str:
    """Read a file from the phone, including Termux HOME via run-as when allowed."""
    try:
        proc = adb_shell(serial, f"cat {path} 2>/dev/null || echo ''", timeout=timeout)
        out = (proc.stdout or "").strip()
        if out:
            return out
    except Exception:
        pass
    try:
        proc = run_adb(["shell", "run-as", "com.termux", "cat", path], serial=serial, timeout=timeout)
        out = (proc.stdout or "").strip()
        if out:
            return out
    except Exception:
        pass
    return ""


def _read_log_source(serial: str, log_name: str) -> tuple[str, str]:
    """Return (source, text) for the richest readable copy of a log.

    Termux cannot write to /data/local/tmp on many Samsung builds (SELinux),
    so the scripts log to Termux HOME. Prefer that copy via `run-as`; fall back
    to adb-readable paths, which may only contain WebGUI staging markers.
    """
    home_path = f"/data/data/com.termux/files/home/.adb_toolbox_genieacs/{log_name}"
    try:
        proc = run_adb(["shell", "run-as", "com.termux", "cat", home_path], serial=serial, timeout=10)
        text = (proc.stdout or "").replace("\r\n", "\n")
        if text.strip():
            return home_path, text
    except Exception:
        pass

    for path in (
        f"/data/local/tmp/adb_toolbox_genieacs/{log_name}",
        f"/sdcard/Download/adb_toolbox_genieacs/{log_name}",
    ):
        try:
            proc = adb_shell(serial, f"cat {path} 2>/dev/null || echo ''", timeout=10)
            text = (proc.stdout or "").replace("\r\n", "\n")
            if text.strip():
                return path, text
        except Exception:
            pass
    return "none", ""


def _read_log_text(serial: str, log_name: str) -> str:
    return _read_log_source(serial, log_name)[1]


@app.get("/api/genieacs/status")
async def api_genieacs_status(serial: str) -> dict[str, Any]:
    serial = _need_device(serial)
    def _work() -> dict[str, Any]:
        ip_proc = adb_shell(serial, "ip -4 addr show wlan0 2>/dev/null || ip -4 addr show ap0 2>/dev/null || ip route get 1.1.1.1 2>/dev/null", timeout=10)
        lan_ip = "127.0.0.1"
        for line in (ip_proc.stdout or "").splitlines():
            if "inet " in line:
                parts = line.strip().split()
                for idx, p in enumerate(parts):
                    if p == "inet" and idx + 1 < len(parts):
                        cand = parts[idx + 1].split("/")[0].strip()
                        if _is_valid_ipv4(cand):
                            lan_ip = cand
                            break
            elif "src " in line:
                parts = line.strip().split()
                for idx, p in enumerate(parts):
                    if p == "src" and idx + 1 < len(parts):
                        cand = parts[idx + 1].strip()
                        if _is_valid_ipv4(cand):
                            lan_ip = cand
                            break

        # MAC detection: sysfs and `ip link` are blocked on modern Samsung builds
        # (Permission denied), so prefer `cmd wifi status`, which reports the MAC
        # the router sees (the one a static DHCP reservation must use). Fall back
        # to dumpsys/sysfs/ip-link for older devices.
        wifi_mac = "00:00:00:00:00:00"
        mac_cmd = (
            "cmd wifi status 2>/dev/null | grep -oE 'MAC: ([0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}' | head -n1; "
            "dumpsys wifi 2>/dev/null | grep -oE 'mMacAddress[=: ]+([0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}' | head -n1; "
            "cat /sys/class/net/wlan0/address 2>/dev/null; "
            "ip link show wlan0 2>/dev/null"
        )
        try:
            mac_proc = adb_shell(serial, mac_cmd, timeout=15)
            for line in (mac_proc.stdout or "").splitlines():
                match = re.search(r"([0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}", line)
                if not match:
                    continue
                cand = match.group(0).lower()
                if cand != "00:00:00:00:00:00":
                    wifi_mac = cand
                    break
        except Exception:
            pass

        # Detect Samsung's own public/WAN IP (the network the phone is on), not the VM host's.
        # 1) Try adb-shell available tools across several providers: some networks block
        #    individual public-IP services (e.g. api.ipify.org), so never rely on one.
        pub_cmd = (
            "for url in "
            "https://api.ipify.org http://api.ipify.org "
            "https://ifconfig.me/ip http://ifconfig.me/ip "
            "https://icanhazip.com http://icanhazip.com "
            "https://ident.me http://ident.me "
            "https://checkip.amazonaws.com http://checkip.amazonaws.com; do "
            "ip=''; "
            "if command -v curl >/dev/null 2>&1; then "
            "ip=$(curl -s --max-time 2 \"$url\" 2>/dev/null | tr -d '\\r' | tail -n1); "
            "elif command -v wget >/dev/null 2>&1; then "
            "ip=$(wget -qO- -T 2 \"$url\" 2>/dev/null | tr -d '\\r' | tail -n1); "
            "fi; "
            "if echo \"$ip\" | grep -Eq '^[0-9]+\\.[0-9]+\\.[0-9]+\\.[0-9]+$'; then echo \"$ip\"; fi; "
            "done"
        )
        public_ip = ""
        public_ip_source = ""
        try:
            pub_proc = adb_shell(serial, pub_cmd, timeout=20)
            for line in (pub_proc.stdout or "").splitlines():
                candidate = line.strip()
                if _is_public_ipv4(candidate):
                    public_ip = candidate
                    public_ip_source = "detected"
                    break
        except Exception:
            public_ip = ""

        # 2) Fallback: read cached value written by Termux-side detection/manual set.
        # Prefer adb-readable /data/local/tmp; also try Termux HOME via run-as (may be denied).
        if not public_ip:
            cache_cmd = (
                "cat /data/local/tmp/adb_toolbox_genieacs/public_ip.txt 2>/dev/null || "
                "grep -Eo 'PUBLIC_IP=[0-9.]+' /data/local/tmp/adb_toolbox_genieacs/runtime.log 2>/dev/null | tail -n1 | cut -d= -f2 || "
                "grep -Eo 'PUBLIC_IP=[0-9.]+' /data/local/tmp/adb_toolbox_genieacs/install.log 2>/dev/null | tail -n1 | cut -d= -f2 || "
                "echo ''"
            )
            try:
                cache_proc = adb_shell(serial, cache_cmd, timeout=8)
                for line in (cache_proc.stdout or "").splitlines():
                    cand = line.strip().replace('PUBLIC_IP=', '')
                    if _is_valid_ipv4(cand):
                        public_ip = cand
                        public_ip_source = "cached"
                        break
            except Exception:
                pass

        if not public_ip:
            try:
                runas_proc = run_adb(["shell", "run-as", "com.termux", "cat", "/data/data/com.termux/files/home/.adb_toolbox_genieacs/public_ip.txt"], serial=serial, timeout=8)
                for line in ((runas_proc.stdout or "") + "\n" + (runas_proc.stderr or "")).splitlines():
                    cand = line.strip()
                    if _is_valid_ipv4(cand):
                        public_ip = cand
                        public_ip_source = "termux-home-cache"
                        break
            except Exception:
                pass

        if not public_ip:
            public_ip_source = "lan-fallback"
            public_ip = lan_ip
        elif 'public_ip_source' not in locals() or not public_ip_source:
            public_ip_source = "detected"

        ui_ready = False
        try:
            import urllib.request
            req = urllib.request.urlopen("http://127.0.0.1:3000", timeout=1)
            if req.status == 200:
                ui_ready = True
        except Exception:
            pass

        return {
            "lan_ip": lan_ip,
            "lan_acs_url": f"http://{lan_ip}:7547",
            "public_ip": public_ip,
            "public_acs_url": f"http://{public_ip}:7547",
            "wifi_mac": wifi_mac,
            "ui_ready": ui_ready,
            "public_ip_is_lan_fallback": public_ip == lan_ip,
            "public_ip_source": public_ip_source,
        }
    return await asyncio.to_thread(_work)

def _dispatch_public_ip_detection(serial: str) -> dict[str, Any]:
    """Best-effort: run a Termux-side script to detect Samsung WAN IP and cache it to adb-readable paths."""
    TOOLS_DIR.mkdir(parents=True, exist_ok=True)
    script = r"""#!/data/data/com.termux/files/usr/bin/bash
export PATH=$PREFIX/bin:$PATH
mkdir -p "$HOME/.adb_toolbox_genieacs" 2>/dev/null || true
mkdir -p /data/local/tmp/adb_toolbox_genieacs 2>/dev/null || true

IP=""
for url in https://api.ipify.org http://api.ipify.org https://ifconfig.me/ip http://ifconfig.me/ip https://icanhazip.com http://icanhazip.com https://ident.me http://ident.me https://checkip.amazonaws.com http://checkip.amazonaws.com; do
  if command -v curl >/dev/null 2>&1; then
    IP=$(curl -s --max-time 5 "$url" 2>/dev/null | tr -d '\r' | tail -n1)
  elif command -v wget >/dev/null 2>&1; then
    IP=$(wget -qO- -T 5 "$url" 2>/dev/null | tr -d '\r' | tail -n1)
  fi
  if echo "$IP" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$'; then
    break
  fi
  IP=""
done

if echo "$IP" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$'; then
  # Primary: Termux-writable home (reliable). Also try adb-readable /data/local/tmp.
  printf '%s\n' "$IP" > "$HOME/.adb_toolbox_genieacs/public_ip.txt" 2>/dev/null || true
  ( printf '%s\n' "$IP" > /data/local/tmp/adb_toolbox_genieacs/public_ip.txt ) 2>/dev/null || true
  echo "PUBLIC_IP=$IP"
else
  echo "PUBLIC_IP="
fi
"""
    script_file = TOOLS_DIR / "detect_public_ip.sh"
    script_file.write_text(script, encoding="utf-8", newline="\n")
    # Run through Termux so it uses the phone's network and Termux's curl/wget.
    return _termux_run(serial, str(script_file), log_name="runtime.log", action_label="detect-public-ip", stage_name="detect_public_ip.sh")


@app.post("/api/genieacs/detect-public-ip")
async def api_genieacs_detect_public_ip(payload: GenieDeviceRequest) -> dict[str, Any]:
    serial = _need_device(payload.serial)
    def _work() -> dict[str, Any]:
        res = _dispatch_public_ip_detection(serial)
        # Poll briefly for the cache file written by the Termux-side detection script.
        status = None
        cache_cmd = (
            "cat /data/local/tmp/adb_toolbox_genieacs/public_ip.txt 2>/dev/null || "
            "run-as com.termux cat /data/data/com.termux/files/home/.adb_toolbox_genieacs/public_ip.txt 2>/dev/null || "
            "grep -Eo 'PUBLIC_IP=[0-9.]+' /data/local/tmp/adb_toolbox_genieacs/runtime.log 2>/dev/null | tail -n1 | cut -d= -f2 || "
            "echo ''"
        )
        for _ in range(10):
            try:
                proc = adb_shell(serial, cache_cmd, timeout=8)
                for line in (proc.stdout or "").splitlines():
                    cand = line.strip().replace('PUBLIC_IP=', '')
                    if _is_valid_ipv4(cand):
                        status = cand
                        break
            except Exception:
                status = None
            if status:
                break
            time.sleep(1.0)
        return {
            "ok": True,
            "message": "Public IP detection dispatched in Termux. Refresh IPs in a few seconds." if not status else f"Detected Samsung public IP: {status}",
            "public_ip": status,
            "details": res,
        }
    return await asyncio.to_thread(_work)


_HEALTH_STATIC_LABELS = {
    "termux": "Termux shell",
    "termux_proot_distro": "Termux package: proot-distro",
    "termux_proot": "Termux package: proot",
    "termux_node": "Termux package: Node.js",
    "termux_curl": "Termux package: curl",
    "termux_wget": "Termux package: wget",
    "termux_stun_script": "Termux: STUN server script",
    "ubuntu_distro": "Ubuntu PRoot container",
    "ubuntu_npm_genieacs": "Ubuntu: GenieACS npm package",
    "ubuntu_mongo_ping": "MongoDB ping on 127.0.0.1:27017",
    "ubuntu_start_script": "Ubuntu: /opt/genieacs/start.sh",
    "ubuntu_env_file": "Ubuntu: /opt/genieacs/genieacs.env",
    "ubuntu_db_dir": "Ubuntu: MongoDB data dir /data/db",
    "ubuntu_procps": "Ubuntu: process tools (ps)",
    "ubuntu_proot_cli": "Ubuntu: proot login / in-distro checks",
    "ubuntu_bin_stun_server": "Ubuntu binary: stun_server",
    "ubuntu_run_stun_server": "Ubuntu process: stun_server",
    "ubuntu_port_3478_udp": "Ubuntu port: 3478/UDP (STUN)",
    "ubuntu_stun_config": "Ubuntu: STUN config",
}


def _health_label(cid: str) -> str:
    if cid in _HEALTH_STATIC_LABELS:
        return _HEALTH_STATIC_LABELS[cid]
    if cid.startswith("ubuntu_bin_"):
        return f"Ubuntu binary: {cid[len('ubuntu_bin_'):]}"
    if cid.startswith("ubuntu_run_"):
        return f"Ubuntu process: {cid[len('ubuntu_run_'):]}"
    if cid.startswith("ubuntu_port_"):
        return f"Ubuntu port: {cid[len('ubuntu_port_'):]}"
    if cid.startswith("adb_forward_"):
        return f"ADB tunnel tcp:{cid[len('adb_forward_'):]}"
    return cid.replace("_", " ").strip().title()


def _pc_service_checks(serial: str) -> list[dict[str, Any]]:
    """Best-effort service checks runnable from adb shell.

    These still work if Termux cannot run the health script (for example if the
    Termux app ignores ADB-injected keystrokes). Process detection here is
    authoritative: ADB runs outside every proot session, so it sees the real
    mongod/genieacs/stun_server processes even when a nested in-Termux `proot login` cannot.
    """
    checks: list[dict[str, Any]] = []
    ports = (27017, 7547, 7557, 7567, 3000)
    listening: set[int] = set()
    try:
        proc = adb_shell(serial, "ss -ltn 2>/dev/null || true", timeout=10)
        for line in (proc.stdout or "").splitlines():
            line = line.strip()
            if not line.upper().startswith("LISTEN"):
                continue
            fields = line.split()
            if len(fields) < 4:
                continue
            local = fields[3]
            if ":" not in local:
                continue
            try:
                listening.add(int(local.rsplit(":", 1)[1]))
            except ValueError:
                pass
    except Exception:
        pass
    for port in ports:
        present = port in listening
        checks.append({
            "id": f"ubuntu_port_{port}",
            "label": _health_label(f"ubuntu_port_{port}"),
            "status": "ok" if present else "fail",
            "detail": f"127.0.0.1:{port} accepting connections" if present else f"127.0.0.1:{port} not accepting connections (checked via adb)",
        })

    # UDP port check for STUN (3478) - use /proc/net/udp which is always available
    udp_listening: set[int] = set()
    try:
        proc = adb_shell(serial, "cat /proc/net/udp 2>/dev/null || true", timeout=10)
        for line in (proc.stdout or "").splitlines():
            line = line.strip()
            if not line or line.startswith("sl"):
                continue  # skip header
            fields = line.split()
            if len(fields) < 2:
                continue
            # fields[1] is local_address in format "0100007F:0D96" (little-endian hex IP:port for port 3478)
            local_addr = fields[1]
            if ":" not in local_addr:
                continue
            port_hex = local_addr.split(":")[1]
            try:
                port = int(port_hex, 16)
                udp_listening.add(port)
            except ValueError:
                pass
    except Exception:
        pass
    if 3478 in udp_listening:
        checks.append({
            "id": "ubuntu_port_3478_udp",
            "label": _health_label("ubuntu_port_3478_udp"),
            "status": "ok",
            "detail": "127.0.0.1:3478/UDP listening (STUN)",
        })
    else:
        # STUN is optional; if not listening, mark as skip rather than fail
        checks.append({
            "id": "ubuntu_port_3478_udp",
            "label": _health_label("ubuntu_port_3478_udp"),
            "status": "skip",
            "detail": "STUN not installed or UDP 3478 not listening",
        })

    ps_text = ""
    try:
        proc = adb_shell(serial, "ps -A -o NAME,ARGS 2>/dev/null || ps -A 2>/dev/null || true", timeout=10)
        ps_text = proc.stdout or ""
    except Exception:
        pass
    process_present = {
        "mongod": any("mongod" in ln for ln in ps_text.splitlines()),
        **{svc: any(f"genieacs-{svc}" in ln for ln in ps_text.splitlines()) for svc in ("cwmp", "nbi", "fs", "ui")},
    }
    for name, present in process_present.items():
        cid = "ubuntu_run_mongod" if name == "mongod" else f"ubuntu_run_{name}"
        label_name = "mongod" if name == "mongod" else f"genieacs-{name}"
        checks.append({
            "id": cid,
            "label": _health_label(cid),
            "status": "ok" if present else "fail",
            "detail": f"{label_name} process running" if present else f"{label_name} process not running",
        })
    return checks


def _pc_forward_checks(serial: str) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    try:
        proc = run_adb(["forward", "--list"], serial=serial, timeout=10)
        forward_text = proc.stdout or ""
    except Exception as e:
        return [{"id": "adb_forwards", "label": "ADB port tunnels", "status": "warn", "detail": str(e)}]
    for port in (3000, 7547, 7557, 7567):
        present = any(f"tcp:{port}" in ln for ln in forward_text.splitlines())
        checks.append({
            "id": f"adb_forward_{port}",
            "label": f"ADB tunnel tcp:{port}",
            "status": "ok" if present else "warn",
            "detail": "forward present" if present else "not forwarded (optional; click Enable Tunnels)",
        })
    return checks


_genie_health_lock = threading.Lock()


@app.post("/api/genieacs/health")
async def api_genieacs_health(payload: GenieDeviceRequest) -> dict[str, Any]:
    serial = _need_device(payload.serial)

    def _work() -> dict[str, Any]:
        if not _genie_health_lock.acquire(blocking=False):
            return {
                "ok": False,
                "complete": False,
                "status": "incomplete",
                "serial": serial,
                "summary": {"total": 0, "ok": 0, "warn": 0, "fail": 0, "skip": 0},
                "checks": [],
                "message": "A health check is already running. Wait for it to finish, then retry.",
                "dispatch": {"method": "busy"},
            }
        try:
            return _health_work(serial)
        finally:
            _genie_health_lock.release()

    return await asyncio.to_thread(_work)


def _health_work(serial: str) -> dict[str, Any]:
    checks = _pc_forward_checks(serial)
    checks += _pc_service_checks(serial)
    try:
        adb_shell(
            serial,
            "mkdir -p /data/local/tmp/adb_toolbox_genieacs && chmod 777 /data/local/tmp/adb_toolbox_genieacs; "
            ": > /data/local/tmp/adb_toolbox_genieacs/health.log 2>/dev/null || true; "
            "chmod 666 /data/local/tmp/adb_toolbox_genieacs/health.log 2>/dev/null || true",
            timeout=10,
        )
    except Exception:
        pass

    TOOLS_DIR.mkdir(parents=True, exist_ok=True)
    script_file = TOOLS_DIR / "health_genieacs.sh"
    script_file.write_text(HEALTH_GENIEACS_SH, encoding="utf-8", newline="\n")
    res = _termux_run(serial, str(script_file), log_name="health.log", action_label="health", stage_name="health.sh")

    text = ""
    complete = False
    header = "=== GenieACS Health Check at"
    if res.get("ok", True):
        started_at = time.time()
        header_seen = False
        # If the script never starts, do not make the user wait the full 90s.
        deadline = started_at + 90
        while time.time() < deadline:
            raw = _read_log_text(serial, "health.log")
            # Ignore stale CHECK/HEALTH_DONE lines from earlier runs; only
            # parse the block written by the current run's header.
            idx = raw.rfind(header)
            if idx >= 0:
                text = raw[idx:]
                if not header_seen:
                    header_seen = True
                    deadline = max(deadline, time.time() + 90)
                if "HEALTH_DONE" in text:
                    complete = True
                    break
            time.sleep(1.5)

    parsed: list[dict[str, Any]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("CHECK|"):
            continue
        parts = line.split("|", 3)
        if len(parts) < 4:
            continue
        cid = parts[1].strip()
        cstatus = parts[2].strip().lower()
        detail = parts[3].strip()
        if cstatus not in {"ok", "warn", "fail", "skip"}:
            cstatus = "warn"
        parsed.append({"id": cid, "label": _health_label(cid), "status": cstatus, "detail": detail})

    merged = {c["id"]: c for c in checks}
    for c in parsed:
        # ADB's process/port scans run outside every proot session and are therefore
        # authoritative. Never let a nested in-Termux login's false negative
        # overwrite a process/port that ADB actually saw running.
        existing = merged.get(c["id"])
        if c["id"].startswith(("ubuntu_run_", "ubuntu_port_")) and existing and existing["status"] == "ok":
            continue
        merged[c["id"]] = c
    checks = list(merged.values())
    summary = {
        "total": len(checks),
        "ok": sum(1 for c in checks if c["status"] == "ok"),
        "warn": sum(1 for c in checks if c["status"] == "warn"),
        "fail": sum(1 for c in checks if c["status"] == "fail"),
        "skip": sum(1 for c in checks if c["status"] == "skip"),
    }

    if not complete:
        status = "incomplete"
        message = "Health check did not finish. Keep Termux visible and unlocked with the shell prompt focused, then retry."
        if not res.get("ok", True):
            message = res.get("error") or message
    elif summary["fail"]:
        status = "fail"
        message = f"{summary['fail']} check(s) failed. See the checklist below."
    elif summary["warn"]:
        status = "warn"
        message = f"Required services passed, with {summary['warn']} warning(s)."
    else:
        status = "ok"
        message = "All dependencies and services are installed and running correctly."

    return {
        "ok": complete and summary["fail"] == 0,
        "complete": complete,
        "status": status,
        "serial": serial,
        "summary": summary,
        "checks": checks,
        "message": message,
        "log_tail": "\n".join(text.splitlines()[-120:]),
        "dispatch": res,
    }


@app.post("/api/genieacs/provision")
async def api_genieacs_provision(payload: GenieProvisionRequest) -> dict[str, Any]:
    serial = _need_device(payload.serial)
    def _work() -> dict[str, Any]:
        # Record original settings before applying tweaks so Revert can restore them exactly.
        _capture_device_tweak_state(serial)
        # Best-effort device tweaks (do not fail provisioning if OEM blocks them)
        for cmd in [
            "settings put global settings_enable_monitor_phantom_procs false",
            "device_config set_sync_disabled_for_tests persistent",
            "device_config put activity_manager max_phantom_processes 2147483647",
            "cmd deviceidle whitelist +com.termux",
            "settings put global stay_on_while_plugged_in 3",
        ]:
            try:
                adb_shell(serial, cmd, timeout=5)
            except Exception:
                pass

        # Standard GenieACS install without STUN
        install_script = INSTALL_GENIEACS_SH.replace('__INSTALL_STUN__', 'false').replace('__STUN_LISTEN_IP__', '127.0.0.1')

        TOOLS_DIR.mkdir(parents=True, exist_ok=True)
        script_file = TOOLS_DIR / "install_genieacs.sh"
        script_file.write_text(install_script, encoding="utf-8", newline="\n")
        
        res = _termux_run(serial, str(script_file), log_name="install.log", action_label="install", stage_name="install.sh")

        for port in ("3000", "7547", "7557", "7567"):
            try:
                run_adb(["forward", f"tcp:{port}", f"tcp:{port}"], serial=serial, timeout=10)
            except Exception:
                pass

        if not res.get("ok", True):
            return {"ok": False, "error": res.get("error", "Failed to start Termux command"), "details": res}
        
        return {"ok": True, "message": "Provisioning command dispatched to Termux. Keep Termux on-screen.", "result": res}
    return await asyncio.to_thread(_work)

@app.post("/api/genieacs/service")
async def api_genieacs_service(payload: GenieServiceRequest) -> dict[str, Any]:
    serial = _need_device(payload.serial)
    action = payload.action
    if action not in {"start", "stop", "restart", "stun-start", "stun-stop", "stun-restart", "stun-install"}:
        raise HTTPException(status_code=400, detail="Invalid action")
    def _work() -> dict[str, Any]:
        TOOLS_DIR.mkdir(parents=True, exist_ok=True)
        script_file = TOOLS_DIR / "control_genieacs.sh"
        full_control = CONTROL_GENIEACS_SH.replace('"$1"', f"'{action}'")
        script_file.write_text(full_control, encoding="utf-8", newline="\n")
        res = _termux_run(serial, str(script_file), log_name="runtime.log", action_label=action, stage_name="control.sh")
        if not res.get("ok", True):
            return {"ok": False, "error": res.get("error", "Failed to start Termux command"), "details": res}
        return {"ok": True, "message": f"Service {action} command dispatched to Termux.", "result": res}
    return await asyncio.to_thread(_work)

@app.post("/api/genieacs/forward")
async def api_genieacs_forward(payload: GenieDeviceRequest) -> dict[str, Any]:
    serial = _need_device(payload.serial)
    def _work() -> dict[str, Any]:
        for port in ("3000", "7547", "7557", "7567"):
            run_adb(["forward", f"tcp:{port}", f"tcp:{port}"], serial=serial)
        return {"ok": True}
    return await asyncio.to_thread(_work)


class GenieStunInstallRequest(BaseModel):
    serial: str = Field(..., min_length=1)
    stun_listen_ip: str | None = None  # auto-detect if not provided


@app.post("/api/genieacs/install-stun")
async def api_genieacs_install_stun(payload: GenieStunInstallRequest) -> dict[str, Any]:
    """Enable GenieACS native STUN (GENIEACS_STUN_PORT=3478) instead of
    deploying an external Python stun_server.py. GenieACS cwmp handles STUN
    natively via GENIEACS_STUN_PORT/GENIEACS_STUN_INTERFACE env vars and
    --stun-port/--stun-interface CLI flags, freeing UDP 3478 for GenieACS."""
    serial = _need_device(payload.serial)

    def _work() -> dict[str, Any]:
        # Run the stun-install action through the control script, which now
        # verifies genieacs-cwmp is running (native STUN) and removes any
        # stale stun_server.py so UDP 3478 is free for GenieACS.
        TOOLS_DIR.mkdir(parents=True, exist_ok=True)
        script_file = TOOLS_DIR / "control_genieacs.sh"
        full_control = CONTROL_GENIEACS_SH.replace('"$1"', "'stun-install'")
        full_control = full_control.replace('__STUN_INSTALL_IP__', '0.0.0.0')
        script_file.write_text(full_control, encoding="utf-8", newline="\n")
        res = _termux_run(serial, str(script_file), log_name="runtime.log", action_label="stun-install", stage_name="control.sh")

        if not res.get("ok", True):
            return {"ok": False, "error": res.get("error", "Failed to start Termux command"), "details": res}

        public_ip = _stun_public_ip()
        advertise_ip = public_ip or "0.0.0.0"
        return {
            "ok": True,
            "message": f"GenieACS native STUN enabled (GENIEACS_STUN_PORT=3478, GENIEACS_STUN_INTERFACE=0.0.0.0). CPEs use {advertise_ip}:3478/UDP.",
            "result": res,
            "stun_listen_ip": "0.0.0.0",
            "stun_public_ip": public_ip,
        }
    return await asyncio.to_thread(_work)


# --- STUN / GenieACS NBI config helpers ---
async def _genieacs_nbi_request(serial: str, method: str, path: str, body: str | None = None, auth: tuple[str, str] | None = None) -> dict[str, Any]:
    """Make an HTTP request to GenieACS NBI (port 7557) via ADB forward.
    
    Runs inside Termux/ubuntu using curl, returns parsed JSON or raw text.
    """
    # Ensure NBI port is forwarded
    try:
        run_adb(["forward", "tcp:7557", "tcp:7557"], serial=serial, timeout=10)
    except Exception:
        pass
    
    # Use adb shell to run curl against localhost:7557
    url = f"http://127.0.0.1:7557{path}"
    curl_cmd = ["curl", "-s", "-X", method]
    if auth:
        curl_cmd += ["-u", f"{auth[0]}:{auth[1]}"]
    if body:
        curl_cmd += ["-H", "Content-Type: application/json", "-d", body]
    curl_cmd.append(url)
    
    try:
        proc = adb_shell(serial, " ".join(curl_cmd), timeout=15)
        stdout = proc.stdout or ""
        try:
            return {"ok": True, "data": json.loads(stdout) if stdout else {}}
        except json.JSONDecodeError:
            return {"ok": True, "raw": stdout}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _run_genieacs_mongo(
    serial: str,
    js: str,
    timeout: int = 45,
    remote_name: str = "adb_toolbox_mongo.js",
) -> dict[str, Any]:
    """Run a mongosh script inside the Ubuntu proot through Termux `run-as`.

    The script is base64-encoded so quotes, `$set` and other characters survive
    the nested adb -> Termux -> proot -> bash layers intact. `run-as` is needed
    because proot-distro only exists inside Termux, not in the Android shell.
    """
    encoded = base64.b64encode(js.encode("utf-8")).decode("ascii")
    remote = f"/tmp/{remote_name}"
    cmd = (
        "run-as com.termux env "
        "PATH=/data/data/com.termux/files/usr/bin:/system/bin "
        "/data/data/com.termux/files/usr/bin/proot-distro login ubuntu "
        "-- bash --noprofile --norc -c "
        f"\"echo {encoded} | base64 -d > {remote} && mongosh --quiet genieacs {remote}\""
    )
    proc = adb_shell(serial, cmd, timeout=timeout)
    return {
        "stdout": (proc.stdout or "").strip(),
        "stderr": (proc.stderr or "").strip(),
        "returncode": proc.returncode,
    }


@app.get("/api/genieacs/stun-status")
async def api_genieacs_stun_status(serial: str) -> dict[str, Any]:
    """Fast STUN status for the dashboard.

    Unlike /api/genieacs/health this never types a script into Termux, so it
    completes in a couple of seconds and cannot collide with a running health
    check. Process/port detection runs from ADB, outside every proot session.
    """
    serial = _need_device(serial)

    def _work() -> dict[str, Any]:
        checks = {c["id"]: c for c in _pc_service_checks(serial)}
        listening = checks.get("ubuntu_port_3478_udp", {}).get("status") == "ok"
        running = checks.get("ubuntu_run_stun_server", {}).get("status") == "ok"

        lan_ip = "127.0.0.1"
        try:
            ip_proc = adb_shell(
                serial,
                "ip -4 addr show wlan0 2>/dev/null || ip route get 1.1.1.1 2>/dev/null",
                timeout=10,
            )
            for line in (ip_proc.stdout or "").splitlines():
                parts = line.strip().split()
                if "inet " in line:
                    for idx, part in enumerate(parts):
                        if part == "inet" and idx + 1 < len(parts):
                            cand = parts[idx + 1].split("/")[0].strip()
                            if _is_valid_ipv4(cand):
                                lan_ip = cand
                                break
                elif "src " in line:
                    for idx, part in enumerate(parts):
                        if part == "src" and idx + 1 < len(parts):
                            cand = parts[idx + 1].strip()
                            if _is_valid_ipv4(cand):
                                lan_ip = cand
                                break
        except Exception:
            pass

        # GenieACS native STUN: check that genieacs-cwmp is running (handles
        # STUN natively) and UDP 3478 is listening.
        cwmp_running = checks.get("ubuntu_run_genieacs-cwmp", {}).get("status") == "ok" or checks.get("genieacs-cwmp", {}).get("status") == "ok"

        # UDP 3478 listening check comes from _pc_service_checks (ADB-side /proc/net/udp).
        listening = checks.get("ubuntu_port_3478_udp", {}).get("status") == "ok"

        # Check genieacs.env for STUN env vars (read from phone via adb).
        stun_env_ok = False
        try:
            proc = adb_shell(
                serial,
                "grep -q '^GENIEACS_STUN_PORT=3478$' /opt/genieacs/genieacs.env 2>/dev/null && echo yes || echo no",
                timeout=10,
            )
            stun_env_ok = "yes" in (proc.stdout or "")
        except Exception:
            pass

        stun_installed = cwmp_running or listening or stun_env_ok

        configured = False
        if stun_installed:
            js = (
                'var d=db.config.findOne({_id: "cwmp.udpConnectionRequestPort"}); '
                'print("CWMP_UDP_PORT=" + (d && d.value !== undefined ? String(d.value) : "MISSING"));'
            )
            try:
                res = _run_genieacs_mongo(
                    serial, js, timeout=20, remote_name="adb_toolbox_stun_status.js"
                )
                configured = "CWMP_UDP_PORT=3478" in res.get("stdout", "")
            except Exception:
                pass

        public_ip = _stun_public_ip()
        return {
            "ok": True,
            "serial": serial,
            "installed": stun_installed,
            "script": stun_env_ok,
            "running": cwmp_running,
            "listening": listening,
            "configured": configured,
            "lan_ip": lan_ip,
            "public_ip": public_ip,
            "advertise_ip": public_ip or lan_ip,
        }

    return await asyncio.to_thread(_work)


@app.post("/api/genieacs/apply-stun-config")
async def api_genieacs_apply_stun_config(payload: GenieDeviceRequest) -> dict[str, Any]:
    """Apply STUN-related configuration to GenieACS via NBI and MongoDB.
    
    This is idempotent and safe to run multiple times.
    """
    serial = _need_device(payload.serial)
    
    def _work() -> dict[str, Any]:
        results: list[dict[str, Any]] = []

        def _run_mongo(js: str, timeout: int = 45) -> dict[str, Any]:
            return _run_genieacs_mongo(
                serial, js, timeout=timeout, remote_name="adb_toolbox_stun_config.js"
            )

        def _record(step: str, marker: str, res: dict[str, Any] | None = None, error: Exception | None = None) -> None:
            if error is not None:
                results.append({"step": step, "ok": False, "error": str(error)})
                return
            assert res is not None
            out = res["stdout"]
            ok = marker in out
            results.append({
                "step": step,
                "ok": ok,
                "output": out if ok else None,
                "error": None if ok else (out or res["stderr"] or "value not confirmed in MongoDB"),
            })

        # 1. Admin > Config listing: cwmp.udpConnectionRequestPort = 3478
        config_js = (
            'db.config.updateOne('
            '{_id: "cwmp.udpConnectionRequestPort"}, '
            '{$set: {value: "3478"}}, {upsert: true}); '
            'var cfg = db.config.findOne({_id: "cwmp.udpConnectionRequestPort"}); '
            'print("CWMP_UDP_PORT=" + (cfg && cfg.value !== undefined ? String(cfg.value) : "MISSING"));'
        )
        step = "config cwmp.udpConnectionRequestPort=3478"
        try:
            _record(step, "CWMP_UDP_PORT=3478", _run_mongo(config_js))
        except Exception as e:
            _record(step, "", error=e)

        # 2. Admin > Provisions: refresh_stun (exact script from the STUN guide)
        refresh_stun_script = '''// Read fresh values during each TR-069 session.
const now = Date.now();
const parameters = [
  "Device.ManagementServer.STUNEnable",
  "Device.ManagementServer.STUNServerAddress",
  "Device.ManagementServer.STUNServerPort",
  "Device.ManagementServer.UDPConnectionRequestAddress",
  "Device.ManagementServer.ConnectionRequestUsername",
  "Device.ManagementServer.ConnectionRequestPassword",
  "Device.ManagementServer.STUNMaximumKeepAlivePeriod",
  "Device.ManagementServer.STUNMinimumKeepAlivePeriod",
  "InternetGatewayDevice.ManagementServer.STUNEnable",
  "InternetGatewayDevice.ManagementServer.STUNServerAddress",
  "InternetGatewayDevice.ManagementServer.STUNServerPort",
  "InternetGatewayDevice.ManagementServer.UDPConnectionRequestAddress",
  "InternetGatewayDevice.ManagementServer.ConnectionRequestUsername",
  "InternetGatewayDevice.ManagementServer.ConnectionRequestPassword",
  "InternetGatewayDevice.ManagementServer.STUNMaximumKeepAlivePeriod",
  "InternetGatewayDevice.ManagementServer.STUNMinimumKeepAlivePeriod"
];
for (const parameter of parameters) {
  declare(parameter, {value: now});
}
// Write keep-alive values (TR-111) to prevent CGNAT UDP mapping expiry.
declare("Device.ManagementServer.STUNMaximumKeepAlivePeriod", {value: now}, {value: 15});
declare("Device.ManagementServer.STUNMinimumKeepAlivePeriod", {value: now}, {value: 10});
declare("InternetGatewayDevice.ManagementServer.STUNMaximumKeepAlivePeriod", {value: now}, {value: 15});
declare("InternetGatewayDevice.ManagementServer.STUNMinimumKeepAlivePeriod", {value: now}, {value: 10});
}'''
        provision_js = (
            'db.provisions.replaceOne('
            '{_id: "refresh_stun"}, '
            '{_id: "refresh_stun", script: ' + json.dumps(refresh_stun_script) + '}, '
            '{upsert: true}); '
            'var prov = db.provisions.findOne({_id: "refresh_stun"}); '
            'print("PROVISION=" + (prov && prov.script && prov.script.indexOf("STUNEnable") >= 0 ? "ok" : "MISSING"));'
        )
        step = "provision refresh_stun"
        try:
            _record(step, "PROVISION=ok", _run_mongo(provision_js))
        except Exception as e:
            _record(step, "", error=e)

        # 3. Admin > Presets: stun_refresh runs provision refresh_stun every session
        preset_js = (
            'db.presets.replaceOne('
            '{_id: "stun_refresh"}, '
            '{_id: "stun_refresh", weight: 0, channel: "default", events: {}, '
            'precondition: "", configurations: [{type: "provision", name: "refresh_stun"}]}, '
            '{upsert: true}); '
            'var preset = db.presets.findOne({_id: "stun_refresh"}); '
            'print("PRESET=" + (preset && preset.configurations && preset.configurations.length ? "ok" : "MISSING"));'
        )
        step = "preset stun_refresh"
        try:
            _record(step, "PRESET=ok", _run_mongo(preset_js))
        except Exception as e:
            _record(step, "", error=e)

        # 4. Admin > Provisions: set_stun (pushes public STUN address to CPEs)
        public_ip = _stun_public_ip()
        if not public_ip:
            results.append({
                "step": "provision set_stun",
                "ok": False,
                "error": "Set the STUN public IP first",
            })
        else:
            set_stun_script = (
                'const now = Date.now();\n'
                'declare("Device.ManagementServer.STUNEnable", {value: now}, {value: true});\n'
                'declare("Device.ManagementServer.STUNServerAddress", {value: now}, {value: '
                + json.dumps(public_ip)
                + '});\n'
                'declare("Device.ManagementServer.STUNServerPort", {value: now}, {value: 3478});\n'
                'declare("Device.ManagementServer.STUNMaximumKeepAlivePeriod", {value: now}, {value: 15});\n'
                'declare("Device.ManagementServer.STUNMinimumKeepAlivePeriod", {value: now}, {value: 10});\n'
                'declare("InternetGatewayDevice.ManagementServer.STUNEnable", {value: now}, {value: true});\n'
                'declare("InternetGatewayDevice.ManagementServer.STUNServerAddress", {value: now}, {value: '
                + json.dumps(public_ip)
                + '});\n'
                'declare("InternetGatewayDevice.ManagementServer.STUNServerPort", {value: now}, {value: 3478});\n'
                'declare("InternetGatewayDevice.ManagementServer.STUNMaximumKeepAlivePeriod", {value: now}, {value: 15});\n'
                'declare("InternetGatewayDevice.ManagementServer.STUNMinimumKeepAlivePeriod", {value: now}, {value: 10});\n'
            )
            provision_js = (
                'db.provisions.replaceOne('
                '{_id: "set_stun"}, '
                '{_id: "set_stun", script: ' + json.dumps(set_stun_script) + '}, '
                '{upsert: true}); '
                'var prov = db.provisions.findOne({_id: "set_stun"}); '
                'print("PROVISION=" + (prov && prov.script && prov.script.indexOf("STUNServerAddress") >= 0 ? "ok" : "MISSING"));'
            )
            step = "provision set_stun"
            try:
                _record(step, "PROVISION=ok", _run_mongo(provision_js))
            except Exception as e:
                _record(step, "", error=e)

        # 5. Admin > Presets: set_stun runs provision set_stun every session
        preset_js = (
            'db.presets.replaceOne('
            '{_id: "set_stun"}, '
            '{_id: "set_stun", weight: 0, channel: "default", events: {}, '
            'precondition: "", configurations: [{type: "provision", name: "set_stun"}]}, '
            '{upsert: true}); '
            'var preset = db.presets.findOne({_id: "set_stun"}); '
            'print("PRESET=" + (preset && preset.configurations && preset.configurations.length ? "ok" : "MISSING"));'
        )
        step = "preset set_stun"
        try:
            _record(step, "PRESET=ok", _run_mongo(preset_js))
        except Exception as e:
            _record(step, "", error=e)

        failed = [r["step"] for r in results if not r.get("ok")]
        if failed:
            return {
                "ok": False,
                "message": "STUN config applied with errors: " + ", ".join(failed),
                "steps": results,
            }
        return {
            "ok": True,
            "message": "STUN config applied to GenieACS (config, provision, preset).",
            "steps": results,
        }

    return await asyncio.to_thread(_work)


# STUN binding test from PC side
class GenieStunTestRequest(BaseModel):
    serial: str = Field(..., min_length=1)
    target_ip: str | None = None  # auto-detect phone LAN IP if not provided


@app.post("/api/genieacs/test-stun")
async def api_genieacs_test_stun(payload: GenieStunTestRequest) -> dict[str, Any]:
    """Test STUN binding by sending a real STUN Binding Request to the phone's UDP 3478.
    
    Sends a 20-byte STUN Binding Request (type 0x0001, length 0, magic cookie 0x2112A442,
    random 12-byte transaction id) and expects a Binding Success Response (0x0101)
    with the same transaction id within 2 seconds.
    """
    serial = _need_device(payload.serial)
    
    def _work() -> dict[str, Any]:
        # Prefer the optional public/WAN IP so the probe matches what CPEs use.
        target_ip = payload.target_ip
        public_ip = _stun_public_ip()
        using_public = False
        if not target_ip and public_ip:
            target_ip = public_ip
            using_public = True
        # Get phone LAN IP if not provided
        if not target_ip:
            ip_proc = adb_shell(serial, "ip -4 addr show wlan0 2>/dev/null || ip -4 addr show ap0 2>/dev/null || ip route get 1.1.1.1 2>/dev/null", timeout=10)
            for line in (ip_proc.stdout or "").splitlines():
                if "inet " in line:
                    parts = line.strip().split()
                    for idx, p in enumerate(parts):
                        if p == "inet" and idx + 1 < len(parts):
                            cand = parts[idx + 1].split("/")[0].strip()
                            if _is_valid_ipv4(cand):
                                target_ip = cand
                                break
                elif "src " in line:
                    parts = line.strip().split()
                    for idx, p in enumerate(parts):
                        if p == "src" and idx + 1 < len(parts):
                            cand = parts[idx + 1].strip()
                            if _is_valid_ipv4(cand):
                                target_ip = cand
                                break
                if target_ip:
                    break
        
        if not target_ip:
            return {"ok": False, "error": "Could not determine phone LAN IP for STUN test"}
        
        # Build STUN Binding Request
        import socket
        import struct
        import random
        import time
        
        # STUN message: 20 bytes header
        # 0-1: Message Type (0x0001 = Binding Request)
        # 2-3: Message Length (0 for binding request)
        # 4-7: Magic Cookie (0x2112A442)
        # 8-19: Transaction ID (12 random bytes)
        msg_type = 0x0001
        msg_length = 0
        magic_cookie = 0x2112A442
        transaction_id = random.randbytes(12)
        
        request = struct.pack("!HHI12s", msg_type, msg_length, magic_cookie, transaction_id)
        
        # Send UDP packet and wait for response
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(2.0)
        
        try:
            sock.sendto(request, (target_ip, 3478))
            response, addr = sock.recvfrom(1024)
            sock.close()
            
            # Parse response
            if len(response) >= 20:
                resp_type, resp_length, resp_magic, resp_tid = struct.unpack("!HHI12s", response[:20])
                
                if resp_tid == transaction_id:
                    if resp_type == 0x0101:  # Binding Success Response
                        # Parse XOR-MAPPED-ADDRESS attribute if present
                        mapped_addr = "unknown"
                        if len(response) > 20:
                            # Simple attribute parsing for XOR-MAPPED-ADDRESS (0x0020)
                            attr_offset = 20
                            while attr_offset + 4 <= len(response):
                                attr_type, attr_len = struct.unpack("!HH", response[attr_offset:attr_offset+4])
                                if attr_type == 0x0020:  # XOR-MAPPED-ADDRESS
                                    if attr_offset + 4 + attr_len <= len(response):
                                        attr_val = response[attr_offset+4:attr_offset+4+attr_len]
                                        if attr_len >= 8:
                                            # family (1), port (2), address (4)
                                            family, port, addr_bytes = struct.unpack("!xBH4s", attr_val[:8])
                                            # XOR with magic cookie
                                            port ^= (magic_cookie >> 16) & 0xFFFF
                                            addr_xor = struct.unpack("!I", addr_bytes)[0] ^ magic_cookie
                                            mapped_ip = socket.inet_ntoa(struct.pack("!I", addr_xor))
                                            mapped_addr = f"{mapped_ip}:{port}"
                                attr_offset += 4 + attr_len
                                # Align to 4 bytes
                                attr_offset = (attr_offset + 3) & ~3
                        
                        return {
                            "ok": True,
                            "message": f"STUN binding response OK (mapped address {mapped_addr})",
                            "target_ip": target_ip, "used_public_ip": using_public,
                            "mapped_address": mapped_addr,
                            "response_type": hex(resp_type),
                        }
                    elif resp_type == 0x0111:  # Binding Error Response
                        return {
                            "ok": False,
                            "error": f"STUN Binding Error Response (type 0x0111) from {addr[0]}:{addr[1]}",
                            "target_ip": target_ip, "used_public_ip": using_public,
                        }
                    else:
                        return {
                            "ok": False,
                            "error": f"Unexpected STUN response type 0x{resp_type:04x} from {addr[0]}:{addr[1]}",
                            "target_ip": target_ip, "used_public_ip": using_public,
                        }
                else:
                    return {
                        "ok": False,
                        "error": f"Transaction ID mismatch (received from {addr[0]}:{addr[1]})",
                        "target_ip": target_ip, "used_public_ip": using_public,
                    }
            else:
                return {
                    "ok": False,
                    "error": f"Response too short ({len(response)} bytes) from {addr[0]}:{addr[1]}",
                    "target_ip": target_ip, "used_public_ip": using_public,
                }
        except socket.timeout:
            if using_public:
                hint = "Public STUN address not reachable on UDP 3478; check WAN port forwarding/firewall or clear the public IP setting."
            else:
                hint = "Phone not reachable on UDP 3478 from this PC; check same Wi-Fi/AP isolation."
            return {
                "ok": False,
                "error": f"STUN test timeout: no response from {target_ip}:3478 within 2s. {hint}",
                "target_ip": target_ip, "used_public_ip": using_public,
            }
        except Exception as e:
            return {
                "ok": False,
                "error": f"STUN test error: {e}",
                "target_ip": target_ip, "used_public_ip": using_public,
            }
    
    return await asyncio.to_thread(_work)


def _build_revert_script(req: GenieRevertRequest) -> str:
    """Generate the Termux-side revert script.

    The installer snapshots the original Termux package list and the bootstrap script
    records whether termux.properties already existed. This script uses that state so
    Revert removes only what ADB Toolbox added.
    """
    lines = [
        "#!/data/data/com.termux/files/usr/bin/bash",
        "export PATH=$PREFIX/bin:$PATH",
        'LOG_DIR="$HOME/.adb_toolbox_genieacs"',
        'LOG="$LOG_DIR/revert.log"',
        'mkdir -p "$LOG_DIR" 2>/dev/null || true',
        'touch "$LOG" 2>/dev/null || true',
        'chmod 666 "$LOG" 2>/dev/null || true',
        'if command -v tee >/dev/null 2>&1; then exec > >(tee -a "$LOG") 2>&1; else exec >> "$LOG" 2>&1; fi',
        'set +e',
        'STATE_DIR="$HOME/.adb_toolbox_genieacs/state"',
        'echo "=== ADB Toolbox Full Revert Started at $(date) ==="',
        'echo "Log file: $LOG"',
        'echo "Releasing Termux wake lock (if held)..."; termux-wake-unlock 2>/dev/null || true',
    ]

    if req.revert_stun:
        # Remove the GenieACS-side STUN config/provision/preset before services
        # are stopped (MongoDB must still be running). The JS is base64-encoded
        # so it cannot be mangled by the nested Termux/proot shell layers.
        stun_cleanup_b64 = (
            "ZGIuY29uZmlnLmRlbGV0ZU9uZSh7X2lkOiAiY3dtcC51ZHBDb25uZWN0aW9uUmVxdWVzdFBvcnQifSk7"
            "IGRiLnByb3Zpc2lvbnMuZGVsZXRlT25lKHtfaWQ6ICJyZWZyZXNoX3N0dW4ifSk7"
            "IGRiLnByZXNldHMuZGVsZXRlT25lKHtfaWQ6ICJzdHVuX3JlZnJlc2gifSk7"
        )
        lines += [
            'echo "Removing GenieACS STUN config/provision/preset (best effort)..."',
            'if command -v proot-distro >/dev/null 2>&1; then',
            f'  proot-distro login ubuntu -- bash -lc "echo {stun_cleanup_b64} | base64 -d > /tmp/adb_toolbox_stun_cleanup.js && mongosh --quiet genieacs /tmp/adb_toolbox_stun_cleanup.js" 2>/dev/null || echo "WARN: could not remove GenieACS STUN config (GenieACS may be stopped/uninstalled)."',
            'fi',
        ]

    if req.stop_services:
        lines += [
            'echo "[1/6] Stopping GenieACS services (best effort)..."',
            'if command -v proot-distro >/dev/null 2>&1; then',
            "  proot-distro login ubuntu -- bash -lc 'if [ -x /opt/genieacs/stop.sh ]; then /opt/genieacs/stop.sh; else pkill -f genieacs-; pkill -x mongod; fi' 2>/dev/null || true",
            'fi',
            'pkill -f "genieacs-" 2>/dev/null || true',
            '# Kill the persistent proot keeper so proot-distro remove does not block on its lock.',
            'KEEPER_PID_FILE="$LOG_DIR/genieacs-session.pid"',
            'if [ -f "$KEEPER_PID_FILE" ]; then',
            '  keeper_pid=$(cat "$KEEPER_PID_FILE" 2>/dev/null || true)',
            '  if [ -n "$keeper_pid" ]; then',
            '    kill "$keeper_pid" 2>/dev/null || true',
            '    sleep 1',
            '    kill -9 "$keeper_pid" 2>/dev/null || true',
            '  fi',
            '  rm -f "$KEEPER_PID_FILE" 2>/dev/null || true',
            'fi',
        ]
    else:
        lines += ['echo "[1/6] Skipping service stop."']

    if req.uninstall_genieacs:
        if req.uninstall_mode == "proot":
            lines += [
                'echo "[2/6] Removing Ubuntu proot distro (removes all apt/npm/MongoDB/GenieACS files)..."',
                'if command -v proot-distro >/dev/null 2>&1; then',
                '  proot-distro remove ubuntu || echo "WARN: failed to remove ubuntu proot distro (it may not exist)."',
                'else',
                '  echo "proot-distro not found; nothing to remove."',
                'fi',
            ]
        else:
            lines += [
                'echo "[2/6] Removing GenieACS app, data and logs from Ubuntu proot (keeping distro)..."',
                'if command -v proot-distro >/dev/null 2>&1; then',
                "  proot-distro login ubuntu -- bash -lc 'npm uninstall -g genieacs >/dev/null 2>&1 || true; rm -rf /opt/genieacs /var/log/genieacs /var/log/mongodb.log /data/db; echo GenieACS app, data and logs removed' 2>/dev/null || echo \"WARN: unable to clean GenieACS inside proot.\"",
                'else',
                '  echo "proot-distro not found; nothing to remove."',
                'fi',
            ]
    else:
        lines += ['echo "[2/6] Skipping GenieACS uninstall."']

    if req.revert_bootstrap:
        lines += [
            'echo "[3/6] Reverting Termux bootstrap (allow-external-apps)..."',
            'PROPS="$HOME/.termux/termux.properties"',
            'PREEXISTING=""',
            'EXISTED=""',
            'if [ -f "$STATE_DIR/bootstrap_line_preexisting" ]; then PREEXISTING=$(cat "$STATE_DIR/bootstrap_line_preexisting" 2>/dev/null); fi',
            'if [ -f "$STATE_DIR/bootstrap_props_existed" ]; then EXISTED=$(cat "$STATE_DIR/bootstrap_props_existed" 2>/dev/null); fi',
            'if [ "$PREEXISTING" = "1" ]; then',
            '  echo "allow-external-apps=true existed before ADB Toolbox; leaving it enabled."',
            'elif [ -f "$PROPS" ]; then',
            '  tmp="$PROPS.adb_toolbox_tmp"',
            '  grep -v "^allow-external-apps=true$" "$PROPS" > "$tmp" 2>/dev/null || true',
            '  mv "$tmp" "$PROPS" 2>/dev/null || true',
            '  if [ "$EXISTED" = "0" ] && [ ! -s "$PROPS" ]; then',
            '    rm -f "$PROPS" 2>/dev/null || true',
            '    rmdir "$HOME/.termux" 2>/dev/null || true',
            '    echo "Removed bootstrap-created termux.properties."',
            '  else',
            '    echo "Removed allow-external-apps=true from termux.properties."',
            '  fi',
            'else',
            '  echo "No termux.properties found; nothing to revert."',
            'fi',
            'termux-reload-settings 2>/dev/null || true',
        ]
    else:
        lines += ['echo "[3/6] Skipping Termux bootstrap revert."']

    if req.revert_stun:
        lines += [
            'echo "[4/6] Reverting STUN (cleanup external stun_server.py if present)..."',
            '# Remove any stale external stun_server.py so UDP 3478 is free for GenieACS cwmp',
            'rm -f "/data/data/com.termux/files/home/stun_server.py"',
            'rm -f "$LOG_DIR/stun.pid" "$LOG_DIR/stun.log"',
            '# GenieACS native STUN (cwmp) is managed by start.sh; do not stop it here.',
            'echo "STUN revert complete (GenieACS native STUN unchanged)"',
        ]
    else:
        lines += ['echo "[4/6] Skipping STUN revert."']

    if req.remove_termux_packages:
        lines += [
            'echo "[4/6] Removing Termux packages that the installer added (only newly-added packages)..."',
            'EXPLICIT="proot-distro proot nodejs-lts curl wget git ca-certificates openssl-tool"',
            'ADDED="$STATE_DIR/termux_packages_added.txt"',
            'if [ ! -s "$ADDED" ] && [ -s "$STATE_DIR/termux_packages_before.txt" ]; then',
            '  dpkg-query -W -f="${Package}\\n" 2>/dev/null | sort -u > /tmp/adb_toolbox_current_pkgs.txt',
            '  comm -13 "$STATE_DIR/termux_packages_before.txt" /tmp/adb_toolbox_current_pkgs.txt > "$ADDED" 2>/dev/null || true',
            'fi',
            'TO_REMOVE=""',
            'for p in $EXPLICIT; do',
            '  if [ -s "$ADDED" ] && grep -qx "$p" "$ADDED"; then TO_REMOVE="$TO_REMOVE $p"; fi',
            'done',
            'if [ -n "$TO_REMOVE" ]; then',
            '  echo "Removing:$TO_REMOVE"',
            '  pkg uninstall -y $TO_REMOVE 2>/dev/null || echo "WARN: some Termux packages could not be removed."',
            'else',
            '  echo "No installer-added Termux packages to remove (snapshot unavailable or nothing new)."',
            'fi',
        ]
    else:
        lines += ['echo "[4/6] Skipping Termux package removal."']

    if req.remove_staged_files:
        lines += [
            'echo "[5/6] Removing Termux cache, state and logs..."',
            'rm -rf "$HOME/.adb_toolbox_genieacs" 2>/dev/null || true',
            'rm -rf /sdcard/Download/adb_toolbox_genieacs 2>/dev/null || true',
            'echo "Removed Termux HOME cache/state and shared-storage staging."',
        ]
    else:
        lines += ['echo "[5/6] Keeping Termux cache/state/logs."']

    lines += [
        'echo "[6/6] Termux-side cleanup complete."',
        'echo "REVERT_DONE"',
        '',
    ]
    return "\n".join(lines)


def _restore_device_tweaks(serial: str) -> tuple[str, list[str]]:
    """Restore the settings captured before provisioning. Falls back to sane defaults."""
    def state(key: str) -> str:
        return _read_remote_file(serial, f"{GENIE_STATE_DIR}/{key}.txt").strip()

    phantom = state("phantom_procs")
    max_phantom = state("max_phantom")
    sync_disabled = state("sync_disabled")
    whitelisted = state("termux_whitelisted")
    stay_on = state("stay_on_while_plugged_in")
    have_state = any([phantom, max_phantom, sync_disabled, whitelisted, stay_on])

    applied: list[str] = []
    tweaked_profile = (
        phantom == "false"
        and max_phantom == "2147483647"
        and sync_disabled == "persistent"
    )
    if not have_state or tweaked_profile:
        # State is missing, or it was captured after our tweaks were applied
        # (older installer). Restore stock defaults rather than the tweaks.
        adb_shell(serial, "cmd deviceidle whitelist -com.termux", timeout=10)
        adb_shell(serial, "settings delete global settings_enable_monitor_phantom_procs", timeout=10)
        adb_shell(serial, "device_config put activity_manager max_phantom_processes 32", timeout=10)
        adb_shell(serial, "device_config set_sync_disabled_for_tests none", timeout=10)
        adb_shell(serial, "settings put global stay_on_while_plugged_in 0", timeout=10)
        reason = "snapshot contained ADB Toolbox tweaks" if tweaked_profile else "original state snapshot was missing"
        return f"ok (best-effort stock defaults; {reason})", applied

    if whitelisted == "0":
        adb_shell(serial, "cmd deviceidle whitelist -com.termux", timeout=10)
        applied.append("deviceidle whitelist")

    if phantom:
        if phantom in {"null", ""}:
            adb_shell(serial, "settings delete global settings_enable_monitor_phantom_procs", timeout=10)
        else:
            adb_shell(serial, f"settings put global settings_enable_monitor_phantom_procs {phantom}", timeout=10)
        applied.append("phantom procs")

    if max_phantom:
        if max_phantom in {"null", ""}:
            adb_shell(serial, "device_config delete activity_manager max_phantom_processes", timeout=10)
        else:
            adb_shell(serial, f"device_config put activity_manager max_phantom_processes {max_phantom}", timeout=10)
        applied.append("max phantom processes")

    if sync_disabled:
        if sync_disabled in {"null", ""}:
            adb_shell(serial, "device_config set_sync_disabled_for_tests none", timeout=10)
        else:
            adb_shell(serial, f"device_config set_sync_disabled_for_tests {sync_disabled}", timeout=10)
        applied.append("sync disabled mode")

    if stay_on:
        if stay_on in {"null", ""}:
            adb_shell(serial, "settings delete global stay_on_while_plugged_in", timeout=10)
        else:
            adb_shell(serial, f"settings put global stay_on_while_plugged_in {stay_on}", timeout=10)
        applied.append("stay on while plugged in")

    return "ok (restored original values: " + (", ".join(applied) if applied else "no changes needed") + ")", applied


@app.post("/api/genieacs/revert")
async def api_genieacs_revert(payload: GenieRevertRequest) -> dict[str, Any]:
    serial = _need_device(payload.serial)
    if payload.uninstall_mode not in {"proot", "app"}:
        raise HTTPException(status_code=400, detail="Invalid uninstall_mode")

    def _work() -> dict[str, Any]:
        result: dict[str, Any] = {"ok": True, "steps": {}, "warnings": []}

        if payload.remove_forwards:
            try:
                for port in ("3000", "7547", "7557", "7567"):
                    try:
                        run_adb(["forward", "--remove", f"tcp:{port}"], serial=serial, timeout=10)
                    except Exception:
                        pass
                result["steps"]["remove_forwards"] = "ok"
            except Exception as e:
                result["steps"]["remove_forwards"] = f"error: {e}"
                result["warnings"].append(f"remove_forwards: {e}")

        if payload.revert_device_tweaks:
            try:
                summary, _ = _restore_device_tweaks(serial)
                result["steps"]["revert_device_tweaks"] = summary
            except Exception as e:
                result["steps"]["revert_device_tweaks"] = f"error: {e}"
                result["warnings"].append(f"revert_device_tweaks: {e}")

        needs_termux = any([
            payload.stop_services,
            payload.uninstall_genieacs,
            payload.revert_bootstrap,
            payload.remove_termux_packages,
        ])
        completed = False
        if needs_termux:
            adb_shell(
                serial,
                "mkdir -p /data/local/tmp/adb_toolbox_genieacs && chmod 777 /data/local/tmp/adb_toolbox_genieacs; "
                ": > /data/local/tmp/adb_toolbox_genieacs/revert.log 2>/dev/null || true; "
                "chmod 666 /data/local/tmp/adb_toolbox_genieacs/revert.log 2>/dev/null || true",
                timeout=10,
            )
            script = _build_revert_script(payload)
            script_file = TOOLS_DIR / "revert_genieacs.sh"
            script_file.write_text(script, encoding="utf-8", newline="\n")
            res = _termux_run(serial, str(script_file), log_name="revert.log", action_label="revert", stage_name="revert.sh")
            result["steps"]["termux_revert"] = res
            if not res.get("ok", True):
                result["ok"] = False
                result["error"] = res.get("error", "Failed to start Termux revert command")
            else:
                started_at = time.time()
                deadline = started_at + 180
                text = ""
                started_marker = "=== ADB Toolbox Full Revert Started at"
                run_started = res.get("method") != "termux-input"
                unattended_bail = started_at + 18
                while time.time() < deadline:
                    text = _read_log_text(serial, "revert.log")
                    if started_marker in text:
                        run_started = True
                    if "REVERT_DONE" in text:
                        completed = True
                        break
                    if not run_started and time.time() >= unattended_bail:
                        break
                    time.sleep(2.0)
                result["log_tail"] = "\n".join(text.splitlines()[-200:])
                if not completed:
                    result["ok"] = False
                    if not run_started and res.get("manual_command"):
                        result["error"] = (
                            "Termux could not be driven over ADB. Paste this command in Termux to finish the revert: "
                            + res["manual_command"]
                        )
                    else:
                        result["error"] = "Termux revert did not finish. Keep Termux visible/unlocked and retry."
                    result["warnings"].append(result["error"])
        else:
            completed = True
            adb_shell(serial, "mkdir -p /data/local/tmp/adb_toolbox_genieacs && chmod 777 /data/local/tmp/adb_toolbox_genieacs", timeout=10)
            adb_shell(serial, "echo '=== ADB Toolbox Revert: no Termux-side steps selected ===' >> /data/local/tmp/adb_toolbox_genieacs/revert.log", timeout=10)
            result["steps"]["termux_revert"] = "skipped"

        if payload.remove_staged_files:
            if needs_termux and not completed:
                result["steps"]["remove_staged_files"] = "skipped (Termux revert incomplete; logs kept for retry)"
                result["warnings"].append("Staged files kept because the Termux revert did not finish.")
            else:
                try:
                    adb_shell(serial, "rm -rf /data/local/tmp/adb_toolbox_genieacs /sdcard/Download/adb_toolbox_genieacs", timeout=15)
                    result["steps"]["remove_staged_files"] = "ok"
                except Exception as e:
                    result["steps"]["remove_staged_files"] = f"error: {e}"
                    result["warnings"].append(f"remove_staged_files: {e}")
                # Remove generated PC-side helper scripts too.
                for name in (
                    "install_genieacs.sh",
                    "control_genieacs.sh",
                    "detect_public_ip.sh",
                    "health_genieacs.sh",
                    "revert_genieacs.sh",
                    "bootstrap_termux.sh",
                ):
                    try:
                        (TOOLS_DIR / name).unlink(missing_ok=True)
                    except Exception:
                        pass
        else:
            result["steps"]["remove_staged_files"] = "skipped"

        if result.get("ok", True):
            if result["warnings"]:
                result["message"] = "Full revert completed with warnings. See step details and log tail."
            else:
                result["message"] = "Full revert completed. Everything installed by ADB Toolbox was removed."
        else:
            result["message"] = result.get("error", "Revert incomplete.")
        return result

    return await asyncio.to_thread(_work)


def _parse_local_port_check(output: str, port: int) -> dict[str, Any]:
    lines = [ln.strip() for ln in (output or "").splitlines() if ln.strip()]
    result: dict[str, Any] = {"listening": False, "local_connect": False, "details": lines[-12:]}
    port_token = f":{int(port)}"
    for ln in lines:
        up = ln.upper()
        if ln.startswith("LISTEN_") and str(port) in ln:
            result["listening"] = True
        if ln.startswith("LOCAL_OK_") and ln.endswith(str(port)):
            result["local_connect"] = True
        # Fallback: raw ss/netstat output line showing LISTEN on the port.
        if port_token in ln and ("LISTEN" in up or ln.startswith("tcp") or ln.startswith("udp")):
            # Avoid false positives from unrelated lines; require LISTEN-ish context.
            if "LISTEN" in up or "LISTEN" in ln:
                result["listening"] = True
    return result


@app.get("/api/genieacs/network-check")
async def api_genieacs_netcheck(serial: str, port: int = 7547) -> dict[str, Any]:
    serial = _need_device(serial)
    status = await api_genieacs_status(serial)
    public_ip = status["public_ip"]
    lan_ip = status["lan_ip"]
    wifi_mac = status["wifi_mac"]

    # 1) Check on the Samsung itself (same network as the port-forward target).
    # This answers: "is GenieACS actually listening on the phone LAN IP/port?"
    # It does NOT prove router WAN port-forwarding from the public internet.
    local_cmd = (
        f"PORT={int(port)}; "
        "if command -v ss >/dev/null 2>&1; then ss -ltn 2>/dev/null | grep \":$PORT\" && echo LISTEN_SS_$PORT || true; "
        "elif command -v netstat >/dev/null 2>&1; then netstat -ltn 2>/dev/null | grep \":$PORT\" && echo LISTEN_NETSTAT_$PORT || true; fi; "
        "if command -v curl >/dev/null 2>&1; then curl -s --max-time 2 http://127.0.0.1:$PORT/ >/dev/null 2>&1 && echo LOCAL_OK_$PORT || echo LOCAL_NO_$PORT; "
        "elif command -v wget >/dev/null 2>&1; then wget -qO- -T 2 http://127.0.0.1:$PORT/ >/dev/null 2>&1 && echo LOCAL_OK_$PORT || echo LOCAL_NO_$PORT; "
        "elif command -v nc >/dev/null 2>&1; then nc -z -w2 127.0.0.1 $PORT >/dev/null 2>&1 && echo LOCAL_OK_$PORT || echo LOCAL_NO_$PORT; "
        "else echo LOCAL_UNKNOWN_$PORT; fi"
    )
    try:
        local_proc = await asyncio.to_thread(adb_shell, serial, local_cmd, 12)
        local_out = (local_proc.stdout or "") + "\n" + (local_proc.stderr or "")
    except Exception as e:
        local_out = f"ERROR: {e}"
    local = _parse_local_port_check(local_out, port)
    local_ok = bool(local.get("local_connect") or local.get("listening"))

    # 1b) Reliable fallback on Samsung shells without ss/curl/wget/nc:
    # forward the port over ADB and connect to it from localhost. This still validates the
    # service listening on the phone's own loopback, independent of the VM's LAN/WAN.
    adb_forward_reachable = False
    adb_forward_error = ""
    try:
        await asyncio.to_thread(run_adb, ["forward", f"tcp:{port}", f"tcp:{port}"], serial=serial, timeout=10)
        import socket as _socket
        with _socket.create_connection(("127.0.0.1", port), timeout=3):
            adb_forward_reachable = True
    except Exception as e:
        adb_forward_error = str(e)
    if adb_forward_reachable:
        local_ok = True

    # 2) Optional VM/host-side reachability check for context only.
    # In this user's setup the VM is on a different network (e.g. libvirt NAT), so a failure here
    # does NOT mean the TM router port-forward is broken.
    host_reachable = False
    host_error = ""
    host_target = public_ip
    try:
        import socket
        # Avoid misleading "self-check" when public IP falls back to LAN IP in a different network.
        if host_target and host_target != lan_ip:
            with socket.create_connection((host_target, port), timeout=3):
                host_reachable = True
        else:
            host_error = "Skipped (public IP unavailable or same as LAN fallback)."
    except Exception as e:
        host_error = str(e)

    if local_ok:
        if public_ip and public_ip != lan_ip:
            message = (
                f"GenieACS is reachable on port {port} on the Samsung (LAN {lan_ip}). "
                f"PUBLIC WAN ACS URL: http://{public_ip}:{port}. "
                f"Router port-forward destination: {lan_ip}:{port} (Samsung LAN IP). "
                "The VM/host check to the public IP is cross-WAN context only; test router port-forwarding from an external network."
            )
        else:
            message = (
                f"GenieACS is reachable on port {port} on the Samsung (LAN {lan_ip}), but the phone's public WAN IP could not be detected (showing LAN fallback). "
                f"Router port-forward destination: {lan_ip}:{port} (Samsung LAN IP). "
                "Ensure the phone has internet access, then refresh the status."
            )
    else:
        message = (
            f"GenieACS does not appear to be listening on port {port} on the Samsung (LAN {lan_ip}). "
            f"Router port-forward destination (after it starts): {lan_ip}:{port} (Samsung LAN IP). "
            "Start GenieACS on the phone first, then test router port-forwarding from an external network."
        )

    return {
        "lan_ip": lan_ip,
        "public_ip": public_ip,
        "wifi_mac": wifi_mac,
        "reachable": local_ok,  # backward-compat for existing UI: now means "phone-side/local service reachable"
        "local_service_reachable": local_ok,
        "adb_forward_reachable": adb_forward_reachable,
        "adb_forward_error": adb_forward_error,
        "port_forward_target": f"{lan_ip}:{port}",
        "host_reachable": host_reachable,
        "host_check_target": host_target,
        "host_check_error": host_error,
        "public_ip_is_lan_fallback": bool(status.get("public_ip_is_lan_fallback")),
        "message": message,
        "details": {
            "local_check": local,
            "note": "Host/VM reachability is informational only when VM and phone are on different networks.",
        },
    }

@app.get("/api/genieacs/logs/stream")
async def api_genieacs_logs(serial: str, type: str = "install") -> StreamingResponse:
    serial = _need_device(serial)
    if type not in {"install", "runtime", "revert", "health"}:
        type = "install"
    log_name = f"{type}.log"

    async def generator() -> Any:
        yield f"data: {json.dumps({'line': f'--- Streaming {log_name} from device {serial} ---'})}\n\n"
        last_text = None
        last_source = None
        while True:
            try:
                source, content = await asyncio.to_thread(_read_log_source, serial, log_name)
                if source != last_source:
                    last_source = source
                    if source and source != "none":
                        yield f"data: {json.dumps({'line': f'--- Log source: {source} ---'})}\n\n"

                if content != last_text:
                    # Emit full content on first read or when file was rewritten/truncated.
                    if last_text is None or not content.startswith(last_text):
                        for line in content.splitlines():
                            yield f"data: {json.dumps({'line': line})}\n\n"
                    else:
                        delta = content[len(last_text):]
                        for line in delta.splitlines():
                            yield f"data: {json.dumps({'line': line})}\n\n"
                    last_text = content
            except Exception:
                pass
            await asyncio.sleep(2)

    return StreamingResponse(
        generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive"}
    )

@app.get("/api/genieacs/devices")
async def api_genieacs_cpe_list(serial: str) -> dict[str, Any]:
    serial = _need_device(serial)
    import urllib.request
    devices = []
    try:
        req = urllib.request.urlopen("http://127.0.0.1:7557/devices?projection=_id,_lastInform,Device.DeviceInfo.Manufacturer,Device.DeviceInfo.ProductClass,InternetGatewayDevice.DeviceInfo.Manufacturer,InternetGatewayDevice.DeviceInfo.ProductClass", timeout=3)
        data = json.loads(req.read().decode("utf-8"))
        for d in data:
            dev_id = d.get("_id")
            last_inform = d.get("_lastInform")
            dev_info = d.get("Device", {}).get("DeviceInfo", {}) or d.get("InternetGatewayDevice", {}).get("DeviceInfo", {}) or {}
            devices.append({
                "_id": dev_id,
                "_lastInform": last_inform,
                "Manufacturer": dev_info.get("Manufacturer", {}).get("_value", "Unknown"),
                "ProductClass": dev_info.get("ProductClass", {}).get("_value", "Unknown"),
                "_ip": d.get("_ip", "—")
            })
    except Exception:
        pass
    return {"devices": devices}

@app.post("/api/genieacs/cpe-task")
async def api_genieacs_cpe_task(payload: GenieCpeTaskRequest) -> dict[str, Any]:
    serial = _need_device(payload.serial)
    device_id = payload.deviceId
    task = payload.task
    import urllib.request
    try:
        # Query the CPE's UDPConnectionRequestAddress to decide whether a
        # direct UDP connection request (?connection_request) can reach it.
        # Behind CGNAT this is usually empty, so we fall back to a plain
        # task that GenieACS delivers on the next Periodic Inform (CPE
        # initiates TCP to ACS on 7547, which works through CGNAT).
        nbi_path = f"/devices/{urllib.parse.quote(device_id)}?projection=Device.ManagementServer.UDPConnectionRequestAddress"
        nbi = await _genieacs_nbi_request(serial, "GET", nbi_path)
        udp_addr = ""
        if nbi.get("ok") and nbi.get("data"):
            devices = nbi["data"] if isinstance(nbi["data"], list) else [nbi["data"]]
            for dev in devices:
                ms = dev.get("Device", {}).get("ManagementServer", {})
                ura = ms.get("UDPConnectionRequestAddress", {})
                if isinstance(ura, dict):
                    udp_addr = ura.get("_value", "") or ""
                break

        use_connection_request = bool(udp_addr.strip())

        if use_connection_request:
            url = f"http://127.0.0.1:7557/devices/{urllib.parse.quote(device_id)}/tasks?connection_request"
        else:
            url = f"http://127.0.0.1:7557/devices/{urllib.parse.quote(device_id)}/tasks"

        if task == "reboot":
            payload_data = json.dumps({"name": "reboot"}).encode("utf-8")
        else:
            payload_data = json.dumps({"name": "refreshObject", "objectName": ""}).encode("utf-8")

        req = urllib.request.Request(url, data=payload_data, headers={"Content-Type": "application/json"}, method="POST")
        try:
            res = urllib.request.urlopen(req, timeout=5)
            return {
                "ok": True,
                "status": res.status,
                "queued": use_connection_request is False,
                "message": "Task sent via connection request" if use_connection_request else "Task queued — will execute on next periodic inform",
                "udp_connection_request_address": udp_addr or None,
            }
        except urllib.error.HTTPError as e:
            # HTTP 202 "Device is offline" means GenieACS accepted the task
            # but the CPE is not currently connected; it will be delivered on
            # the next Periodic Inform.
            if e.code == 202 and not use_connection_request:
                return {
                    "ok": True,
                    "status": 202,
                    "queued": True,
                    "message": "Task queued — will execute on next periodic inform",
                    "udp_connection_request_address": udp_addr or None,
                }
            raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/wifi")
async def wifi_page() -> FileResponse:
    return FileResponse(STATIC_DIR / "tools" / "wifi" / "index.html")


@app.get("/speedtest")
async def speedtest_page() -> FileResponse:
    return FileResponse(STATIC_DIR / "tools" / "speedtest" / "index.html")


if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main() -> None:
    global BIND_HOST, BIND_PORT
    parser = argparse.ArgumentParser(description=APP_NAME)
    parser.add_argument("--host", default="127.0.0.1", help="Bind address (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8080, help="Port (default: 8080)")
    parser.add_argument("--open", action="store_true", help="Open the dashboard in a browser")
    args = parser.parse_args()
    BIND_HOST = args.host
    BIND_PORT = args.port
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    if args.open:
        threading.Timer(1.2, lambda: webbrowser.open(f"http://localhost:{args.port}")).start()
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()