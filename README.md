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
- **GenieACS Lab** — run a standalone GenieACS (TR-069 / CWMP) server on a Samsung / Android phone, provisioned entirely over ADB.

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

### GenieACS Lab (TR-069 / CWMP)
- **1-Click Install & Provision** — installs PRoot Ubuntu, Node.js 20 LTS, MongoDB 7, and GenieACS on the phone over ADB
- Commands are **typed into the visible Termux terminal**, so you can watch exactly what runs (no root, no `RunCommandService`, no hidden shell)
- **Start / Stop / Restart** the GenieACS daemons from the WebGUI
- **Copy cards** for Samsung LAN IP, LAN ACS URL, Public WAN ACS URL, and Wi-Fi MAC (for static DHCP reservations)
- Automatic public WAN IP detection (multiple providers, IPv4-only)
- **ADB port tunnels** for the UI and services (no router changes needed from the laptop)
- **Port 7547 reachability** test for WAN port-forward verification
- **Live logs** for install, runtime, and revert
- **Health check** across Termux packages, Ubuntu PRoot, MongoDB, GenieACS binaries, processes, listening ports, and ADB tunnels
- **Full revert** to the phone's original state (removes installed packages, container, device tweaks, tunnels, logs, and state)
- **Connected CPE table** — list registered routers / ONTs and trigger tasks such as reboot or refresh

## Requirements

- Python 3.10+
- Windows, Linux, or macOS
- Android phone(s) with **Developer options → USB debugging** enabled (and Wireless debugging for Wi-Fi pairing)
- **Termux installed from [F-Droid](https://f-droid.org/packages/com.termux/)** for GenieACS Lab
  (the Google Play build is not supported — it has no usable package repo)
- Internet access on the host for the one-time ADB / Ookla downloads, and on the phone for GenieACS provisioning

## Quick start

Run these commands from the project folder (the one containing `server.py`).

### Windows (PowerShell)

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe server.py --open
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

**GenieACS Lab:** select the phone → **1-Click Install & Provision** → keep Termux open/unlocked with the shell prompt focused → **Check Health** → **Open GenieACS UI**. See [GenieACS Lab details](#genieacs-lab-details) below.

## GenieACS Lab details

The server runs on the phone inside a PRoot Ubuntu container managed by Termux. The dashboard drives it over ADB, while all heavy work (apt, npm, MongoDB, GenieACS) happens on the phone.

### Ports

| Service | Port | Bind address | Purpose |
|---|---|---|---|
| CWMP | 7547 | `0.0.0.0` | TR-069 ACS endpoint used by CPEs |
| NBI | 7557 | `0.0.0.0` | Northbound API |
| FS | 7567 | `0.0.0.0` | File server |
| UI | 3000 | `0.0.0.0` | GenieACS web UI |
| STUN | 3478/UDP | `0.0.0.0` | STUN for TR-069 UDP connection requests (optional) |
| MongoDB | 27017 | `127.0.0.1` | Database (loopback only) |

The GenieACS services listen on every interface, so they are reachable on the phone at `127.0.0.1`, on the LAN at the phone's IP, and on the internet **only if** the router forwards the ports to the phone.

### ACS URLs and port forwarding

- **LAN ACS URL** — `http://<phone-lan-ip>:7547`, used by routers on the same network.
- **Public WAN ACS URL** — `http://<public-ip>:7547`, used by remote CPEs. Requires a router port-forward:
  - external TCP `7547` → phone LAN IP `:7547`
- The WebGUI shows a copyable public URL and a **Test Reachability** button for TCP 7547.
- **ADB tunnels** map the phone's ports to your laptop, so `http://localhost:3000` opens the GenieACS UI without touching the router.

### STUN server (GenieACS native)

The **STUN Server** card enables GenieACS's built-in STUN listener (`GENIEACS_STUN_PORT=3478`) so CPEs can reach GenieACS directly on UDP `3478`. GenieACS `genieacs-cwmp` handles STUN natively — it receives STUN Binding Requests from CPEs, extracts their public IP:port, and populates `UDPConnectionRequestAddress` and `NATDetected`. No external Python `stun_server.py` is deployed, so UDP 3478 is free for GenieACS.

- CPEs must reach the phone's **Wi-Fi LAN IP** on UDP `3478` directly (same LAN); ADB port forwarding is TCP-only, so it cannot carry STUN traffic.
- **STUN public IP** (optional): set it in the STUN card when CPEs reach the phone through a WAN address. It is used for `STUNServerAddress`, the CPE reachability note, and **Test STUN**; leave it empty to use the detected LAN IP. GenieACS binds `0.0.0.0:3478`.
- **Apply GenieACS Config** is idempotent and writes the settings from the STUN guide:
  - `Admin > Config`: `cwmp.udpConnectionRequestPort` = `3478`
  - `Admin > Provisions`: `refresh_stun` (declares `Device.ManagementServer.STUNEnable`, `STUNServerAddress`, `STUNServerPort`, `UDPConnectionRequestAddress`, `ConnectionRequestUsername`, `ConnectionRequestPassword`, `STUNMaximumKeepAlivePeriod=15`, `STUNMinimumKeepAlivePeriod=10` with `value: now`)
  - `Admin > Presets`: `stun_refresh`, runs `refresh_stun` on every session
- The provision uses TR-181 `Device.` paths. For TR-098 CPEs, change the prefix to `InternetGatewayDevice.` in the provision script.
- **Test STUN** sends a real STUN Binding Request from the PC to the configured STUN public IP, or the phone's UDP `3478` when the public IP is empty.
- Full Revert removes stale `stun_server.py` (if present) and deletes the GenieACS config, provision, and preset it added. GenieACS native STUN (cwmp) is managed by start.sh and is not stopped by Revert.

**CGNAT / connection requests behind carrier-grade NAT:**
When `UDPConnectionRequestAddress` is empty or `NATDetected` is `false`, GenieACS cannot send a direct UDP connection request to the CPE. In this case, tasks (Refresh, Reboot) are submitted without `?connection_request` and are delivered on the CPE's next Periodic Inform (the CPE initiates TCP to GenieACS ACS on 7547, which works through CGNAT). The UI shows `"Task queued — will execute on next periodic inform"` in this case.

### Notes and limitations

- The Wi-Fi MAC shown for static DHCP reservations is normally the phone's **randomized MAC** for that network. That is the correct value to reserve as long as the network keeps using it; switching the network to "Phone MAC" changes what the router sees.
- On some Samsung builds, `/sys/class/net/wlan0/address` and `ip link` are blocked; the MAC is read from `cmd wifi status` instead.
- Commands are typed into Termux, so a job only starts if Termux is open, unlocked, and focused on the shell prompt. If typing fails, the dashboard exposes a copyable one-line command.
- The **Full Revert** removes everything the 1-Click Provision installed and restores captured device settings. Termux-side steps also require Termux to be visible and unlocked.

## Security

- Binds to `127.0.0.1` by default, no authentication (`--host 0.0.0.0` for trusted LAN only)
- Ookla license/GDPR acceptance handled during provisioning
- Inputs validated via Pydantic models
- ADB commands executed via `spawn` with argument arrays (no shell interpolation)

## Screenshots

<!-- TODO: Add screenshots of hub with tool switcher, Wi-Fi Manager scan results, Speedtest Lab live telemetry, GenieACS Lab health check -->

## Adding a tool (modular)

The frontend is manifest-driven so new ADB tools can be added without changing the hub UI:

1. Create `static/tools/<tool-id>/index.html` — a self-contained UI that calls absolute `/api/...` endpoints.
2. Add an entry to `static/tools.json`:
   ```json
   { "id": "my-tool", "name": "My Tool", "description": "What it does", "path": "/static/tools/my-tool/index.html", "accent": "#f59e0b", "tag": "Utility" }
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
│       ├── speedtest/index.html   Speedtest Lab UI
│       └── genieacs/index.html    GenieACS Lab UI
├── tools/                         runtime: portable ADB + cached scripts/binaries
├── ookla_results.db               SQLite history (runtime, git-ignored)
├── requirements.txt
├── package.json                   only needed to rebuild CSS
└── tailwind.config.js
```

Runtime data (`tools/`, portables, caches, database, generated scripts) is git-ignored and created on first use.

## License

MIT. See [LICENSE](LICENSE).
