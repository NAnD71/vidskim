# optogram

**English** | [简体中文](README.zh-CN.md)

An out-of-the-box, knowledge-oriented video retrieval and summarization tool focused on tuning-free search ranking and low-token evidence extraction, built around a progressive, on-demand evidence path.

`optogram` searches Bilibili and YouTube, locates the video segments that answer a question, and reads timestamped transcripts. It runs on Windows, Linux, and macOS as a CLI or an MCP server.

An optogram is an image imprinted on the retina. Here the name refers to the few frames worth keeping: the tool starts with text and timestamps, then extracts visual evidence only where needed.

---

## Highlights

- **Concise by default**: search results, visual plans, `[MM:SS]` transcripts, and ranked comments are compacted to save context tokens. Pass `detail=true` when you need full scores or raw segments.
- **Plan before touching media**: `optogram_plan` inspects subtitles, chapters, comment timestamps, Bilibili danmaku spikes / sprite transitions, and YouTube replay heatmaps to suggest which windows need visual inspection (`REQUIRED`, `VERIFY`, or `TEXT_ONLY`) without downloading video streams.
- **Targeted local media tools**: bounded clip downloads via `yt-dlp --download-sections` (blocking silent full-file fallbacks on videos over 10 minutes), `ffmpeg` frame sampling with dHash deduplication, 2×2 contact sheets, RapidOCR (including pipe-based burned-in subtitle OCR), and local `faster-whisper` transcription.
- **Anonymous by default**: all requests start anonymous, and search probes stay strictly anonymous. Optional Bilibili cookies are read-only (`SESSDATA` / `DedeUserID` only — never `bili_jct`), encrypted via Windows DPAPI, macOS Keychain, or Linux Secret Service, and gated by explicit scopes.
- **Self-contained portable runtime**: Python, `uv`, FFmpeg, `yt-dlp`, models, caches, and SQLite live inside a single portable directory.

---

## Quick Install

### npm / npx (when the CLI is published to npm)

```bash
# Install the lightweight (~10 KB, zero-dep) CLI wrapper globally and run setup
npm i -g optogram
optogram install

# Or install non-interactively
npx -y optogram install --yes --whisper small
```

### Remote one-liner (no Node.js required)

**Linux / macOS:**

```bash
# Installs into ./optogram and launches interactive setup
curl -fsSL https://raw.githubusercontent.com/NAnD71/optogram/main/scripts/install.sh | bash

# Non-interactive: auto-configure detected clients, or target specific ones
curl -fsSL https://raw.githubusercontent.com/NAnD71/optogram/main/scripts/install.sh | bash -s -- --yes
curl -fsSL https://raw.githubusercontent.com/NAnD71/optogram/main/scripts/install.sh | bash -s -- -a opencode -a claude -a pi
```

**Windows (PowerShell 7 `pwsh`):**

```powershell
# Installs into .\optogram and launches interactive setup
irm https://raw.githubusercontent.com/NAnD71/optogram/main/scripts/install.ps1 | iex

# Non-interactive with explicit directory, clients, and Whisper model:
$env:OPTOGRAM_ROOT = "D:\optogram"
$env:OPTOGRAM_AGENTS = "opencode,claude,cursor,pi"
$env:OPTOGRAM_WHISPER_MODEL = "small"   # small (~460 MB) | large-v3 (~3.0 GB) | none
irm https://raw.githubusercontent.com/NAnD71/optogram/main/scripts/install.ps1 | iex
```

### Local clone install

```powershell
# Windows (PowerShell 7)
pwsh -File .\scripts\install.ps1 -Root D:\optogram -Yes
pwsh -File .\scripts\install.ps1 -Root D:\optogram -Agent opencode,pi -Profile core
pwsh -File .\scripts\install.ps1 -Root D:\optogram -DryRun
```

```bash
# Linux / macOS (Bash 3.2+)
bash scripts/install.sh --yes
bash scripts/install.sh --root /path/to/optogram -a opencode -a claude --whisper-model large-v3
bash scripts/install.sh --root /path/to/optogram --profile core
bash scripts/install.sh --root /path/to/optogram --dry-run
```

- **`full` profile (default)**: frames, RapidOCR, MCP/CLI, and local `faster-whisper`. Pick one Whisper model during install: `small` (~460 MB, default), `large-v3` (~3.0 GB, best on NVIDIA CUDA), or `none` (skip).
- **`core` profile**: frames, RapidOCR, subtitles, and MCP/CLI without Whisper.
- **Portable binaries**: `optogram doctor --fix` downloads standalone `ffmpeg`, `ffprobe`, and `yt-dlp` into `<root>/bin/` with resumable progress.

---

### Upgrade from `vidskim`

Close any clients using the old MCP server. Run `optogram install --root <existing-install-directory>` (or pass that directory to the shell installer). Do not uninstall `vidskim` first: the uninstaller deletes the portable directory. Installing into the same root reuses the database, credentials, binaries, and models, and updates the recorded client configurations. Restart clients to load the `optogram_*` tools.

## Client Setup (`optogram setup`)

Run the interactive TUI anytime (`↑`/`↓` move, `Space` toggle, `a` select all), or configure non-interactively with flags:

```bash
optogram setup                      # interactive TUI (clients + Whisper model)
optogram setup --preview            # interactive dry run (no writes, no downloads)
optogram setup --list               # show detection status across all 18 supported clients
optogram setup --yes                # auto-configure every detected client
optogram setup -a opencode -a pi    # configure specific clients
optogram setup -a none              # print copy-paste MCP/plugin/CLI snippets without editing files
optogram setup --remove             # unregister all managed client configs and skills
```

Setup backs up existing client configuration files under `<root>/backups/`. Removal deletes the managed entries rather than restoring an older copy over later edits. Client configs and installed skills live in the clients' own directories; the npm launcher also saves a root pointer (normally `~/.config/optogram/root.json`).

### Supported Clients (18)

| Status | Mode | Clients | What gets installed |
|---|---|---|---|
| **Verified** | **Plugin** | `opencode` | Plugin entry in `~/.config/opencode/opencode.json` (shared `pool: true` MCP, skill, per-chat `session_id`, `session.deleted`/`forked` cleanup) |
| **Verified** | **Stdio MCP + Skill** | `claude`, `codex`, `cursor` | Standard MCP config + `skills/optogram/SKILL.md` |
| **Config-adapted\*** | **Stdio MCP + Skill** | `windsurf`, `gemini`, `omp` (`oh-my-pi`) | Standard MCP config + `skills/optogram/SKILL.md` |
| **Config-adapted\*** | **Stdio MCP** | `vscode`, `claude-desktop`, `cline`, `copilot`, `kimi`, `junie`, `trae`, `codebuddy`, `workbuddy` | Standard MCP config (`servers` for VS Code, `mcpServers` for others) |
| **Config-adapted\*** | **Skill + CLI** | `pi`, `dsh` | `SKILL.md` pointing to the portable CLI launcher (no resident MCP process) |

\* *Config-adapted clients follow each client's documented config/skill format and are covered by automated config-merge/removal tests, but have not been individually end-to-end verified in each live client app.*

> **Session isolation**: OpenCode injects a per-conversation `session_id` automatically via its plugin. Other clients share the `default` session cache unless you pass `session_id` explicitly or set `OPTOGRAM_SESSION_ID`. Expired sessions (7-day TTL) are pruned automatically on MCP server startup.

---

## Tools & CLI

`open`, `plan`, and `read` accept a bare `BV` ID, `b23.tv` link, Bilibili or YouTube URL, or `yt:<id>`. Search takes a query. Ten tools have matching CLI subcommands; start background jobs with `optogram_process` through MCP.

1. **`optogram_search`**: searches Bilibili by default; set `platform` to `youtube` or `all`. Combines multi-channel ranks (RRF), lexical coverage, and engagement smoothed toward each platform's pool median, then applies MMR to reduce duplicate titles. Ranking requires no training or user-tuned weights (fusion weights, thresholds, and diversity settings are fixed defaults). Supports `recency` date filtering and `detail=true` for full score diagnostics.
2. **`optogram_plan`**: locates key time windows without downloading video streams, using subtitles, description chapters, comment timestamps, Bilibili danmaku spikes and sprite transitions, or YouTube replay heatmaps. Labels windows `REQUIRED`, `VERIFY`, or `TEXT_ONLY` (advisory) and generates semantic topic chapters (`chunks`) from description anchors or TextTiling.
3. **`optogram_read`**: reads targeted evidence in six modes:
   - `transcript`: compact `[MM:SS]` text with `coverage` tracking and `chunk=N` chapter slicing.
   - `timeline`: aligned speech, persisted OCR/ASR `evidences`, and timestamped comment anchors for a window.
   - `comments`: ranked comments with `total_comments` and `sample_warning` when only a partial slice is available.
   - `subtitle_ocr`: bottom-ROI OCR via `ffmpeg` rawvideo pipe for burned-in subtitles (best for `<=180s` windows).
   - `visual`: scene-change + uniform frames for an explicit window (max 300s), deduplicated with dHash, assembled into a 2×2 `contact_sheet`, and run through RapidOCR.
   - `transcribe`: windowed or full-video local `faster-whisper` transcription.
4. **`optogram_ask`**: offline SQLite FTS5 BM25 search across cached summaries, transcripts (with ±2-segment neighbor expansion, bilingual time-intent parsing such as `"12:30"`, `"at 5 minutes"`, `"最后3分钟"`, `"片尾"`, and automatic `opening_context` fallback), persisted `evidence_id` records, and comments.
5. **Session & background jobs**: `optogram_open`, `optogram_assess`, `optogram_finish`, `optogram_process` (MCP-only; concurrency caps: metadata 4, transcribe 2, visual 1; resumable 5-min chunked ASR for `>10 min` videos), `optogram_status`, `optogram_cancel`, and `optogram_jobs`.

### CLI Examples

```bash
optogram tools
optogram search "Blender normal map baking" --goal "troubleshooting"
optogram search "voxel greedy meshing" --platform youtube --recency year
optogram plan BV15PVb6gEiR --goal "check UI settings"
optogram read BV15PVb6gEiR --kind transcript --chunk 0
optogram read BV15PVb6gEiR --kind subtitle_ocr --start 0 --end 120
optogram read BV15PVb6gEiR --kind visual --start 120 --end 160
optogram ask BV15PVb6gEiR "how to fix cage clipping"

optogram setup                # configure clients and Whisper model (--whisper small|large-v3|none)
optogram update               # update in place and hot-reload MCP (--check to inspect)
optogram login                # Bilibili QR login (shorthand for `credential login-qr`)
optogram uninstall            # stop proxy/worker, remove client configs and portable directory
optogram version
```

---

## Optional Bilibili Credentials (Scoped & Read-Only)

YouTube works without credentials. Bilibili requests also default to anonymous, and search probes stay strictly anonymous. If you opt in to personal Bilibili cookies, only read-only fields (`SESSDATA` and optional `DedeUserID`) are stored — CSRF write tokens (`bili_jct`) are never retained.

Capabilities are gated by explicit per-scope toggles:

- `subtitle` (enabled after QR login): read-only CC/AI subtitle fallback on public videos.
- `media_hd` (opt-in): 1080p bounded clips for `visual`/`subtitle_ocr` via burn-after-use `0600` cookie jars (falls back to anonymous 720p on expiry or rate limit).
- `member_media` (opt-in): access your own charging/VIP videos in session-private storage (never written to `public_videos` or shared `cache/media`).
- `search_fallback` (opt-in): single-shot retry only when anonymous WBI search returns an empty pool or rate limit.
- `comments` (opt-in): up to 2 pages of authenticated hot comments (falls back to anonymous).

```bash
# Recommended: official QR login (stored directly in OS Keychain / DPAPI)
optogram login

# Toggle opt-in scopes and check live login/VIP health
optogram credential scope enable media_hd member_media search_fallback
optogram credential scope disable search_fallback
optogram credential status --live

# Manual hidden prompt or cleanup
optogram credential set
optogram credential auto-subtitle on   # or off
optogram credential qr-prompt on       # or off
optogram credential delete
```

- Credentials are encrypted with **Windows DPAPI**, **macOS Keychain**, or **Linux Secret Service** (no plaintext-file fallback; secrets are never printed in tool output or logs).
- Risk codes (`-352`, `-412`, HTTP `412`/`429`) trigger a 30-minute per-scope cooldown (`credential_cooldown`); `-401`/HTTP `401` marks `credential_expired`. Both fall back to anonymous operation.
- Public metadata, transcripts, and downloaded media share a 7-day cross-session cache (`<root>/cache/media` and SQLite `public_videos`).

---

## Maintenance & Uninstall

```bash
optogram paths
optogram doctor --fix
optogram doctor --live
optogram cache status
optogram cache clean --days 7
optogram cache clear downloads --yes
optogram cache clear models --yes
optogram session list
```

**Uninstall** (unregisters managed clients, removes skills and keychain entries, and deletes the portable directory):

```bash
# Unified command (if installed via npm or launcher)
optogram uninstall
```

Or run the standalone uninstall script directly:

```powershell
# Windows
pwsh -File D:\optogram\uninstall.ps1
```

```bash
# Linux / macOS
bash /path/to/optogram/uninstall.sh
```

---

## License

[MIT](LICENSE) — Third-party binaries are not bundled in this repository or its releases.
