# vidskim (CLI launcher)

Lightweight zero-dependency Node.js launcher for [vidskim](https://github.com/NAnD71/vidskim).

## Quick Start

```bash
# Install globally (recommended)
npm i -g vidskim
vidskim install

# Or run directly without global install (non-interactive / agent-friendly)
npx -y vidskim install --yes
```

The runtime, media tools, models and SQLite database live in the selected portable directory. The launcher records its location in `~/.config/vidskim/root.json` (override with `VIDSKIM_CONFIG_DIR`). Client integrations write to client configuration directories. Optional Bilibili credentials use DPAPI on Windows and the system keychain on macOS/Linux.

## Daily Commands

```bash
vidskim setup          # Configure / reconfigure AI harnesses & Whisper model
vidskim update         # In-place update (hot-reloads MCP without dropping connection)
vidskim doctor         # Check & repair portable runtime (--fix / --live)
vidskim login          # Official Bilibili QR login (read-only cookie in OS keychain)
vidskim uninstall      # Cleanly remove harness configs, credentials & portable directory
```
