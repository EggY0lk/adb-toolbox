# ADB Toolbox

A single local web dashboard that combines Android-over-ADB tools behind a modular hub.

- **Wi-Fi Manager** (default) — scan nearby Wi-Fi networks on a connected phone and force-connect to a specific BSSID (useful for roaming/band steering tests).
- **Speedtest Lab** — run the official Ookla Speedtest CLI on one or more Android phones over ADB, with live telemetry, batch runs, and saved history.

Runs locally on `http://127.0.0.1:8080`. Open the hub, pick a tool, and switch between tools anytime from the top-right selector.

## Features

### Shared (Hub)
- Portable ADB install/repair + custom ADB path override (shared across tools, configured from the hub)

### Speedtest Lab
- Official Ookla Speedtest CLI provisioning per device (Android-patched copy, pushed over ADB)
- Single-device or multi-device batch runs (1–10,000 iterations or continuous), with delay/countdown
- Auto/selected server, nearby-server lookup, live SSE telemetry, Chart.js trends
- SQLite history (`ookla_results.db`) with CSV/JSON export

### Wi-Fi Manager
- List ADB devices (USB / wireless debugging)
- Wireless pair/connect helper (`adb pair` / `adb connect`)
- Wi-Fi scan (`cmd wifi list-scan-results`), grouped/sorted by SSID
- Force connect to a specific BSSID (`cmd wifi connect-network ... -b <bssid>`) with a Wi-Fi toggle for reliability
- Wi-Fi status, saved profiles (browser localStorage), live command console

## Requirements

- Python 3.10+
- Windows, Linux, or macOS
- Android phone(s) with **Developer options → USB debugging** enabled (and Wireless debugging for Wi-Fi pairing)
- Internet access on the host for the one-time ADB / Ookla downloads (Speedtest Lab)

## Quick start

### Windows (PowerShell)

```powershell
cd adb-toolbox
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe server.py --open
```

### Linux / macOS

```bash
cd adb-toolbox
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python server.py --open
```

Open http://127.0.0.1:8080 (or use `--open` to launch a browser). Add `--host 0.0.0.0` to expose it on your LAN (trusted networks only — there is no authentication).

### Stopping the server

If the server is running in your terminal, press `Ctrl+C`. To stop it from another terminal:

```bash
# Linux / macOS — kill whatever is listening on port 8080
kill $(lsof -ti:8080)
# fallback if lsof is not installed
fuser -k 8080/tcp
```

```powershell
# Windows (PowerShell) — kill whatever is listening on port 8080
Get-NetTCPConnection -LocalPort 8080 -State Listen |
  ForEach-Object { Stop-Process -Id $_.OwningProcess -Force }
```

## Usage

- Open `http://127.0.0.1:8080` to see the **hub**.
- From the hub, **install/configure portable ADB** (shared by all tools) or set a custom ADB path override.
- Pick a tool (Wi-Fi Manager is listed first). Use the **top-right tool selector** to switch tools without going back to the hub (or click **Hub** to return).
- **Wi-Fi Manager:** refresh devices (or pair/connect wirelessly) → scan Wi-Fi nodes → select a BSSID → connect.
- **Speedtest Lab:** refresh devices → provision the phone binary → pick a server/mode → start a batch.

## Notes

- The app binds to `127.0.0.1` by default and is intended for local use.
- Speedtest runs the official Ookla CLI on the phone via `adb shell` (no UI scraping). The Android-patched binary and CA bundle are written to `/data/local/tmp/` on the device.
- Wi-Fi `cmd wifi connect-network` behavior varies by Android version/OEM; some builds ignore `-b`. BSSIDs are normalized to lowercase.
- `static/app.css` and `static/chart.umd.min.js` are vendored; Node is only needed to rebuild CSS (`npm install && npm run build:css`).

## Adding a tool (modular)

The frontend is manifest-driven so new ADB tools can be added without changing the hub UI:

1. Create a new folder: `static/tools/<tool-id>/index.html` (self-contained tool UI; use absolute `/api/...` calls to the backend).
2. Add an entry to `static/tools.json`:
   ```json
   { "id": "my-tool", "name": "My Tool", "description": "What it does", "path": "/static/tools/my-tool/index.html", "accent": "#f59e0b", "tag": "Utility" }
   ```
3. (Optional) Add any backend endpoints in `server.py` under a clear `/api/<tool>/...` prefix, reusing the shared ADB helpers.

The hub and top-right switcher read `static/tools.json` automatically.

## Project layout

```text
adb-toolbox/
├── server.py                  FastAPI backend (shared ADB + tool APIs)
├── static/
│   ├── index.html             hub + top-right tool switcher shell
│   ├── tools.json             tool manifest (add new tools here)
│   ├── app.css                compiled Tailwind build
│   ├── chart.umd.min.js       vendored Chart.js
│   └── tools/
│       ├── wifi/index.html        Wi-Fi Manager UI
│       └── speedtest/index.html   Speedtest Lab UI
├── tools/                     portable ADB + Ookla cache (runtime)
├── ookla_results.db           SQLite history (runtime)
├── requirements.txt
└── package.json               only needed to rebuild CSS
```

## License

MIT. See [LICENSE](LICENSE).
