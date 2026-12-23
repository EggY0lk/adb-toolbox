# adb-toolbox

![Python](https://img.shields.io/badge/python-3776AB?style=flat-square&labelColor=1a1b26&logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/fastapi-009688?style=flat-square&labelColor=1a1b26&logo=fastapi&logoColor=white)
![Tailwind](https://img.shields.io/badge/tailwindcss-06B6D4?style=flat-square&labelColor=1a1b26&logo=tailwindcss&logoColor=white)
![Node.js](https://img.shields.io/badge/node.js-339933?style=flat-square&labelColor=1a1b26&logo=nodedotjs&logoColor=white)
![ADB](https://img.shields.io/badge/adb-4285F4?style=flat-square&labelColor=1a1b26&logo=android&logoColor=white)
![License](https://img.shields.io/badge/license-MIT-7aa2f7?style=flat-square&labelColor=1a1b26)

A single, local web dashboard that puts several Android-over-ADB tools behind a modular hub.

- **Wi-Fi Manager** — scan nearby Wi-Fi networks and force-connect a phone to a specific BSSID (useful for roaming / band-steering tests).
- **Speedtest Lab** — run the official Ookla Speedtest CLI on one or more Android phones over ADB, with live telemetry, batch runs, and saved history.

The dashboard runs locally at `http://127.0.0.1:8080`. Pick a tool from the hub and switch anytime with the top-right selector.

## Features

### Shared (Hub)
- Portable ADB install / repair, plus a custom ADB path override (shared by every tool)
- Device discovery over USB or wireless debugging
- No authentication — intended for local use on a trusted machine

### Wi-Fi Manager
- List connected ADB devices
- Wireless pair / connect helper (`adb pair` / `adb connect`)
- Wi-Fi scan (`cmd wifi list-scan-results`), grouped and sorted by SSID
- Force-connect to a specific BSSID with a Wi-Fi toggle for reliability
- Wi-Fi status, saved profiles (browser localStorage), and a live command console

### Speedtest Lab
- Provisions the official Ookla Speedtest CLI per device (Android-patched copy, pushed over ADB)
- Single-device or multi-device batch runs (1–10,000 iterations or continuous), with delay / countdown
- Auto or selected server, nearby-server lookup, live SSE telemetry, Chart.js trends
- SQLite history (`ookla_results.db`) with CSV / JSON export

## Requirements

- Python 3.10+
- Windows, Linux, or macOS
- Android phone(s) with **Developer options → USB debugging** enabled (and Wireless debugging for Wi-Fi pairing)
- Internet access on the host for the one-time ADB / Ookla downloads

## Quick start

Run these commands from the project folder (the one containing `server.py`).

### Windows (PowerShell)

```powershell
python -m venv .venv
.\\.venv\\Scripts\\python.exe -m pip install -r requirements.txt
.\\.venv\\Scripts\\python.exe server.py --open
```

### Linux / macOS

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python server.py --open
```

Open <http://127.0.0.1:8080> (or use `--open` to launch a browser). Add `--host 0.0.0.0` to expose it on your LAN — **trusted networks only**, there is no authentication.

### Stopping the server

If the server is running in your terminal, press `Ctrl+C`. To stop it from another terminal, use the command for your OS:

**Windows (PowerShell):**

```powershell
Get-NetTCPConnection -LocalPort 8080 -State Listen |
  ForEach-Object { Stop-Process -Id $_.OwningProcess -Force }
```

**Linux / macOS:**

```bash
kill $(lsof -ti:8080)
# fallback if lsof is not installed
fuser -k 8080/tcp
```

## Usage

1. Open <http://127.0.0.1:8080> to see the **hub**.
2. Install/configure **portable ADB** (shared by all tools) or set a custom ADB path override.
3. Pick a tool (or use the top-right selector to switch without returning to the hub).

**Wi-Fi Manager:** refresh devices (or pair / connect wirelessly) → scan → select a BSSID → connect.

**Speedtest Lab:** refresh devices → provision the phone binary → pick a server / mode → start a batch.

## Security

- Binds to `127.0.0.1` by default, no authentication (`--host 0.0.0.0` for trusted LAN only)
- Ookla license/GDPR acceptance handled during provisioning
- Inputs validated via Pydantic models
- ADB commands executed via `spawn` with argument arrays (no shell interpolation)

## Screenshots

<!-- TODO: Add screenshots of hub with tool switcher, Wi-Fi Manager scan results, Speedtest Lab live telemetry -->

## Adding a tool (modular)

The frontend is manifest-driven so new ADB tools can be added without changing the hub UI:

1. Create `static/tools/<tool-id>/index.html` — a self-contained UI that calls absolute `/api/...` endpoints.
2. Add an entry to `static/tools.json`:
   ```json
   { \"id\": \"my-tool\", \"name\": \"My Tool\", \"description\": \"What it does\", \"path\": \"/static/tools/my-tool/index.html\", \"accent\": \"#f59e0b\", \"tag\": \"Utility\" }
   ```
3. (Optional) Add backend endpoints in `server.py` under a clear `/api/<tool>/...` prefix, reusing the shared ADB helpers.

The hub and top-right switcher read `static/tools.json` automatically.

## Project layout

```text
adb-toolbox/
├── server.py                      FastAPI backend (shared ADB + tool APIs)
├── static/
│   ├── index.html                 hub + top-right tool switcher
│   ├── tools.json                 tool manifest (add new tools here)
│   ├── app.css                    compiled Tailwind build
│   ├── chart.umd.min.js           vendored Chart.js
│   └── tools/
│       ├── wifi/index.html        Wi-Fi Manager UI
│       └── speedtest/index.html   Speedtest Lab UI
├── tools/                         runtime: portable ADB + cached scripts/binaries
├── ookla_results.db               SQLite history (runtime, git-ignored)
├── requirements.txt
├── package.json                   only needed to rebuild CSS
└── tailwind.config.js
```

Runtime data (`tools/`, portables, caches, database, generated scripts) is git-ignored and created on first use.

## License

MIT. See [LICENSE](LICENSE).
