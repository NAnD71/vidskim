# OpenCode lifecycle integration

This is a zero-dependency OpenCode V2 local plugin. Install it globally (recommended) via:

```powershell
# Windows
pwsh -File .\scripts\install.ps1 -Root D:\optogram -Global -SkipDoctor
```

```bash
# Linux/macOS
bash scripts/install.sh --root /path/to/optogram --global --skip-doctor
```

Or add it manually to the current user's `.config/opencode/opencode.json` (global) or a project's `opencode.json` with an absolute portable root. The example below is Windows; Linux/macOS use absolute POSIX paths:

```json
{
  "plugins": [
    {
      "package": "D:\\optogram\\app\\integrations\\opencode",
      "options": { "root": "D:\\optogram" }
    }
  ]
}
```

What the plugin does:

- Registers the `optogram` MCP server with `pool: true` (shared connection across directories) and the `optogram` skill.
- Injects the active OpenCode `sessionID` into all 11 `optogram_*` MCP calls (`optogram_open`, `optogram_read`, `optogram_plan`, `optogram_assess`, `optogram_finish`, `optogram_ask`, `optogram_search`, `optogram_process`, `optogram_status`, `optogram_cancel`, `optogram_jobs`).
- Subscribes to live `session.deleted` and `session.forked` events to clean up or copy portable session caches.
- Works seamlessly with `optogram`'s non-blocking sidebar QR login (`qr_login_url`) when no personal credential is configured.

Use `/mcps` in OpenCode to connect or disconnect `optogram` on demand. If OpenCode is not running or misses a lifecycle event, the seven-day session TTL, `session prune`, and `cache clean --days N` provide bounded fallback cleanup.
