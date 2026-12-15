# optogram (CLI launcher)

Lightweight zero-dependency Node.js launcher for [optogram](https://github.com/NAnD71/optogram).

## Quick Start

```bash
# Install globally (recommended)
npm i -g optogram
optogram install

# Or run directly without global install (non-interactive / agent-friendly)
npx -y optogram install --yes
```

The runtime, media tools, models and SQLite database live in the selected portable directory. The launcher records its location in `~/.config/optogram/root.json` (override with `OPTOGRAM_CONFIG_DIR`). Client integrations write to client configuration directories. Optional Bilibili credentials use DPAPI on Windows and the system keychain on macOS/Linux.

## Daily Commands

```bash
optogram setup          # Configure / reconfigure AI harnesses & Whisper model
optogram update         # In-place update (hot-reloads MCP without dropping connection)
optogram doctor         # Check & repair portable runtime (--fix / --live)
optogram login          # Official Bilibili QR login (read-only cookie in OS keychain)
optogram uninstall      # Cleanly remove harness configs, credentials & portable directory
```
