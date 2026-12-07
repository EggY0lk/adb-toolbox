# ADB Toolbox

A single local web dashboard that combines two Android-over-ADB tools:

- **Speedtest Lab** — run the official Ookla Speedtest CLI on one or more Android phones over ADB, with live telemetry, batch runs, and saved history.
- **Wi-Fi Manager** — scan nearby Wi-Fi networks on a connected phone and force-connect to a specific BSSID (useful for roaming/band steering tests).

Runs locally on `http://127.0.0.1:8080` with a tabbed web UI.

## Features

### Speedtest Lab
- Portable ADB (downloads official Google platform-tools into `./tools/platform-tools/`)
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

## Usage

- Use the top tabs to switch between **Speedtest Lab** and **Wi-Fi Manager** (both run in the same app).
- **Speedtest Lab:** install portable ADB → refresh devices → provision the phone binary → pick a server/mode → start a batch.
- **Wi-Fi Manager:** refresh devices (or pair/connect wirelessly) → scan Wi-Fi nodes → select a BSSID → connect.

## Notes

- The app binds to `127.0.0.1` by default and is intended for local use.
- Speedtest runs the official Ookla CLI on the phone via `adb shell` (no UI scraping). The Android-patched binary and CA bundle are written to `/data/local/tmp/` on the device.
- Wi-Fi `cmd wifi connect-network` behavior varies by Android version/OEM; some builds ignore `-b`. BSSIDs are normalized to lowercase.
- `static/app.css` and `static/chart.umd.min.js` are vendored; Node is only needed to rebuild CSS (`npm install && npm run build:css`).

## Project layout

```text
adb-toolbox/
├── server.py              FastAPI backend (speedtest + wifi APIs)
├── static/
│   ├── index.html         tabbed shell
│   ├── speedtest.html     Speedtest Lab UI
│   ├── wifi.html          Wi-Fi Manager UI
│   ├── app.css            compiled Tailwind build
│   └── chart.umd.min.js   vendored Chart.js
├── tools/                 portable ADB + Ookla cache (runtime)
├── ookla_results.db       SQLite history (runtime)
├── requirements.txt
└── package.json           only needed to rebuild CSS
```

## License

MIT. See [LICENSE](LICENSE).
