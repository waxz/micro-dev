# micro-bridge

Cross-platform USB serial proxy bridge for remote ESP32 development (PlatformIO + Arduino / ESP-IDF) over Cloudflare Tunnel.

## Features

- **Symmetric WebSocket transport (`ws://` / `wss://`)**: Works behind Cloudflare Tunnel in either direction (`agent` behind `cloudflared` or `proxy` behind `cloudflared`), with Bearer token authentication, optional Cloudflare Zero Trust Access headers (`CF-Access-Client-Id` / `CF-Access-Client-Secret`), 25s heartbeat keepalive, and automatic reconnect.
- **Cross-platform USB host agent**: Discovers and locks onto boards by port, `VID:PID`, USB serial number, or description on Linux, macOS, and Windows (`pyserial`), and recovers from ESP32-S3/C3 native USB reset re-enumeration.
- **Native RFC 2217 server (`rfc2217://127.0.0.1:2217`)**: Forwards baudrate changes, DTR/RTS auto-reset strapping, parity/stopbits, and purge commands for `pio`, `esptool`, and `idf.py`.
- **Fast Flash Offload (`micro-bridge flash`)**: Avoids WAN + Cloudflare RTT bottlenecks by streaming compiled `.bin` files (with SHA-256 verification) over `wss://` and executing `esptool` locally over USB at `921600`+ baud.
- **Monitor Arbitration**: `micro-bridge monitor` stays attached across flashes—automatically pausing when an upload starts and resuming immediately after reset.

## Installation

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

## PlatformIO Usage

### Option 1: Fast Flash Offload (Recommended over Cloudflare WAN)

Copy or reference `integrations/platformio/micro_bridge_upload.py`:

```ini
[env:esp32dev]
platform = espressif32
board = esp32dev
framework = arduino
extra_scripts = post:/path/to/micro_bridge_upload.py
monitor_port = rfc2217://127.0.0.1:2217
monitor_speed = 115200
upload_speed = 921600
```

Then run `pio run -t upload` and `micro-bridge monitor` (or `pio device monitor`).

### Option 2: Zero-Config RFC 2217

```ini
[env:esp32dev]
platform = espressif32
board = esp32dev
framework = arduino
upload_port = rfc2217://127.0.0.1:2217
monitor_port = rfc2217://127.0.0.1:2217
upload_speed = 460800
monitor_speed = 115200
```

## ESP-IDF Usage

```bash
# Universal RFC 2217 mode:
idf.py -p rfc2217://127.0.0.1:2217 flash monitor

# Or fast offload + auto-resuming monitor:
idf.py build
micro-bridge flash --chip esp32 0x1000 build/bootloader/bootloader.bin 0x8000 build/partition_table/partition-table.bin 0x10000 build/app.bin
micro-bridge monitor
```

## Useful Commands

```bash
micro-bridge detect               # Detect USB serial VID:PID, serial, and agent flags (also: micro-bridge-detect)
micro-bridge detect --flags-only  # Print only --vid-pid/--serial flags for scripting
micro-bridge devices --local      # List serial ports on local machine
micro-bridge devices              # List serial ports on remote USB agent
micro-bridge status               # Check proxy/agent/USB link status
micro-bridge monitor              # Attach to UART stream (Ctrl+] to quit)
```
