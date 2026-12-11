# OpenCode lifecycle integration

This is a zero-dependency OpenCode V2 local plugin. Install it globally (recommended) via:

```powershell
# Windows
pwsh -File .\scripts\install.ps1 -Root D:\vidskim -Global -SkipDoctor
```

```bash
# Linux/macOS
bash scripts/install.sh --root /path/to/vidskim --global --skip-doctor
```

Or add it manually to the current user's `.config/opencode/opencode.json` (global) or a project's `opencode.json` with an absolute portable root. The example below is Windows; Linux/macOS use absolute POSIX paths:

```json
{
  "plugins": [
    {
      "package": "D:\\vidskim\\app\\integrations\\opencode",
      "options": { "root": "D:\\vidskim" }
    }
  ]
}
```

What the plugin does:

- Registers the `vidskim` MCP server with `pool: true` (shared connection across directories) and the `vidskim` skill.
- Injects the active OpenCode `sessionID` into all 11 `vidskim_*` MCP calls (`vidskim_open`, `vidskim_read`, `vidskim_plan`, `vidskim_assess`, `vidskim_finish`, `vidskim_ask`, `vidskim_search`, `vidskim_process`, `vidskim_status`, `vidskim_cancel`, `vidskim_jobs`).
- Subscribes to live `session.deleted` and `session.forked` events to clean up or copy portable session caches.
- Works seamlessly with `vidskim`'s non-blocking sidebar QR login (`qr_login_url`) when no personal credential is configured.

Use `/mcps` in OpenCode to connect or disconnect `vidskim` on demand. If OpenCode is not running or misses a lifecycle event, the seven-day session TTL, `session prune`, and `cache clean --days N` provide bounded fallback cleanup.
