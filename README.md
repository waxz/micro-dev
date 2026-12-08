# micro-bridge

Cross-platform USB serial proxy bridge for remote ESP32 development (PlatformIO + Arduino / ESP-IDF) over Cloudflare Tunnel.

## Features

- **Symmetric WebSocket transport (`ws://` / `wss://`)**: Works behind Cloudflare Tunnel in either direction (`agent` behind `cloudflared` or `proxy` behind `cloudflared`), with Bearer token authentication, optional Cloudflare Zero Trust Access headers (`CF-Access-Client-Id` / `CF-Access-Client-Secret`), 25s heartbeat keepalive, and automatic reconnect.
- **Cross-platform USB host agent**: Discovers and locks onto boards by port, `VID:PID`, USB serial number, or description on Linux, macOS, and Windows (`pyserial`), and recovers from ESP32-S3/C3 native USB reset re-enumeration.
- **Zero-clone PlatformIO offload (`micro-bridge pio`)**: Injects the bundled upload hook directly from the installed package (`PLATFORMIO_EXTRA_SCRIPTS`) so any standard `platformio.ini` flashes over the bridge with zero extra files.
- **Fast Flash Offload (`micro-bridge flash`)**: Streams compiled `.bin` files (with SHA-256 verification) over `wss://` and runs `esptool` locally over USB at `921600`+ baud (avoiding WAN RTT bottlenecks and RFC 2217 DTR/RTS reset timing issues).
- **Native RFC 2217 server (`rfc2217://127.0.0.1:2217`)**: Supports `pio device monitor`, `idf.py monitor`, and generic serial tools.
- **Monitor Arbitration**: `micro-bridge monitor` stays attached across flashes—automatically pausing when an upload starts and resuming immediately after reset.

## Installation (No Repo Clone Required)

One-liner from GitHub (into your active virtual environment):

```bash
uv pip install git+https://github.com/waxz/micro-dev.git
```

Or install globally as a standalone CLI tool with `uv`:

```bash
uv tool install git+https://github.com/waxz/micro-dev.git
```

From a local clone (development / tests):

```bash
uv sync --extra dev
# Or install into an existing venv with uv pip:
uv pip install -e .
```

## Quick Start with Config File (`micro-bridge.toml`)

Generate `micro-bridge.toml` from your attached USB board without cloning the repo (auto-populates `[device]` and creates an `[auth].token` if missing):

```bash
micro-bridge detect --write
# Or write to a specific path (e.g. ~/.config/micro-bridge/config.toml):
micro-bridge detect --write ~/.config/micro-bridge/config.toml
```

Or create `micro-bridge.toml` from [micro-bridge.example.toml](micro-bridge.example.toml) (auto-loaded from `./micro-bridge.toml`, `~/.config/micro-bridge/config.toml`, `MICRO_BRIDGE_CONFIG`, or `--config PATH`; CLI flags override config values):

```bash
micro-bridge agent
micro-bridge proxy
micro-bridge status
micro-bridge monitor
```

## Quick Start with Cloudflare Tunnel (CLI Flags)

Set a shared secret token on both machines:

```bash
export MICRO_BRIDGE_TOKEN="your-long-random-secret"
```

### Topology A: USB Host behind `cloudflared` (e.g., ARM gateway on your desk -> Cloud VPS)

On the **USB Host** (where the ESP32 is plugged in):

```bash
micro-bridge agent --listen 127.0.0.1:8765 --vid-pid 10c4:ea60 --serial 01FC0A94
cloudflared tunnel --url http://127.0.0.1:8765
# (Or point a named tunnel hostname e.g. wss://esp-lab.example.com/ws -> http://127.0.0.1:8765)
```

On the **Remote Build VPS**:

```bash
micro-bridge proxy --connect wss://esp-lab.example.com/ws
```

### Topology B: Build VPS behind `cloudflared` (e.g., Windows/macOS laptop -> Remote VPS)

On the **Remote Build VPS**:

```bash
micro-bridge proxy --listen 127.0.0.1:8765
# Expose http://127.0.0.1:8765 via cloudflared as https://bridge.example.com
```

On your **Local PC** (no `cloudflared` required on laptop):

```bash
micro-bridge agent --connect wss://bridge.example.com/ws
```

## PlatformIO Usage (Zero Source Files Required)

### Option 1: Wrapper Command (Recommended — Zero `platformio.ini` Changes)

Keep a completely standard `platformio.ini` (optionally set `monitor_port = rfc2217://127.0.0.1:2217`):

```bash
micro-bridge pio run -t upload
micro-bridge monitor
```

`micro-bridge pio` automatically injects the bundled upload hook via `PLATFORMIO_EXTRA_SCRIPTS` and points it at your active `micro-bridge` install and `micro-bridge.toml` control port.

### Option 2: Plain `pio run -t upload` / IDE Upload Button

Reference the installed hook directly or copy it into your project:

```bash
# Print `post:/path/to/site-packages/micro_bridge/pio_upload.py` for platformio.ini:
micro-bridge pio-hook

# Or copy a self-contained micro_bridge_upload.py into your project directory:
micro-bridge pio-init .
```

Then add `extra_scripts = post:micro_bridge_upload.py` (or the `pio-hook` path) to `platformio.ini`.

> **Note on `upload_port = rfc2217://...`**: `rfc2217://127.0.0.1:2217` works well for `monitor_port`, whereas `esptool` uploads over RFC 2217 can miss tight CP2104 DTR/RTS download-mode timing and suffer WAN RTT slowdown. Use `micro-bridge pio` / `micro-bridge flash` for fast, reliable uploads.

## ESP-IDF Usage

```bash
idf.py build
micro-bridge flash --chip esp32 0x1000 build/bootloader/bootloader.bin 0x8000 build/partition_table/partition-table.bin 0x10000 build/app.bin
micro-bridge monitor
# Or serial monitor via RFC 2217:
idf.py -p rfc2217://127.0.0.1:2217 monitor
```

## Useful Commands

```bash
micro-bridge detect               # Detect USB serial VID:PID, serial, and agent flags (also: micro-bridge-detect)
micro-bridge detect --flags-only  # Print only --vid-pid/--serial flags for scripting
micro-bridge pio run -t upload    # Run PlatformIO with bundled upload offload hook
micro-bridge pio-hook             # Print installed `post:...` hook path
micro-bridge pio-init [DIR]       # Copy self-contained upload hook into a PIO project
micro-bridge devices --local      # List serial ports on local machine
micro-bridge devices              # List serial ports on remote USB agent
micro-bridge status               # Check proxy/agent/USB link status
micro-bridge monitor              # Attach to UART stream (Ctrl+] to quit)
```
