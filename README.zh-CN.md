# optogram

[English](README.md) | **简体中文**

开箱即用、知识导向的视频平台信息总结工具，追求免调参的搜索排序与低 Token 消耗的视频信息获取，以一套按需逐层取证路径为主要核心。

`optogram` 用于搜索 B 站和 YouTube，定位能回答问题的视频片段，并读取带时间戳的字幕。支持 Windows、Linux 和 macOS，既可在命令行使用，也可作为 MCP 服务接入客户端。

Optogram 指留在视网膜上的影像。这里借指视频里值得留下的几帧：先用文本和时间戳定位，再按需抽帧取证，不必把整段视频交给视觉模型。

---

## 核心特性

- **默认精简省上下文**：搜索结果、视觉规划、`[MM:SS]` 字幕和排序评论默认返回高信号精简格式；需要查看完整打分或原始分段时传 `detail=true`。
- **先规划再看画面**：`optogram_plan` 在不下载视频流的前提下，结合字幕、简介分章、评论时间戳、B 站弹幕尖峰与雪碧图切屏、YouTube 高能热力图，标注需要查看画面的时间窗（`REQUIRED` / `VERIFY` / `TEXT_ONLY`）。
- **按需本地媒体管线**：通过 `yt-dlp --download-sections` 有界切片下载（10 分钟以上视频拒绝静默回退全量下载），支持 `ffmpeg` 抽帧与 dHash 去重、2×2 拼接图、RapidOCR（含基于内存管道的硬字幕识别）以及本地 `faster-whisper` 语音转写。
- **默认匿名 & 分作用域只读凭据**：所有请求默认匿名，且搜索探测严格保持匿名。可选 B 站 Cookie 仅保留只读字段（`SESSDATA` / `DedeUserID`，绝不保存 `bili_jct`），经 Windows DPAPI、macOS Keychain 或 Linux Secret Service 加密存储，并按显式作用域开关生效。
- **便携独立目录**：Python、`uv`、FFmpeg、`yt-dlp`、模型权重、缓存与 SQLite 均收口在单一便携目录内。

---

## 快速安装

### npm / npx（CLI 发布到 npm 后可用）

```bash
# 全局安装轻量 CLI 启动器（~10 KB、零依赖），随后运行安装向导
npm i -g optogram
optogram install

# 或使用非交互安装
npx -y optogram install --yes --whisper small
```

### 远程一行安装（无需 Node.js）

**Linux / macOS：**

```bash
# 默认安装到当前目录 ./optogram 并启动交互配置
curl -fsSL https://raw.githubusercontent.com/NAnD71/optogram/main/scripts/install.sh | bash

# 非交互模式：自动接入已探测到的客户端，或指定某几个
curl -fsSL https://raw.githubusercontent.com/NAnD71/optogram/main/scripts/install.sh | bash -s -- --yes
curl -fsSL https://raw.githubusercontent.com/NAnD71/optogram/main/scripts/install.sh | bash -s -- -a opencode -a claude -a pi
```

**Windows（PowerShell 7 `pwsh`）：**

```powershell
# 默认安装到当前目录 .\optogram 并启动交互配置
irm https://raw.githubusercontent.com/NAnD71/optogram/main/scripts/install.ps1 | iex

# 非交互模式，显式指定安装目录、客户端与 Whisper 模型：
$env:OPTOGRAM_ROOT = "D:\optogram"
$env:OPTOGRAM_AGENTS = "opencode,claude,cursor,pi"
$env:OPTOGRAM_WHISPER_MODEL = "small"   # small (~460 MB) | large-v3 (~3.0 GB) | none
irm https://raw.githubusercontent.com/NAnD71/optogram/main/scripts/install.ps1 | iex
```

### 本地克隆安装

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

- **`full` 档位（默认）**：包含抽帧、RapidOCR、MCP/CLI 以及本地 `faster-whisper`。安装期三选一 Whisper 模型：`small`（约 460 MB，默认）、`large-v3`（约 3.0 GB，适合 NVIDIA CUDA 显卡）或 `none`（跳过）。
- **`core` 档位**：仅包含抽帧、RapidOCR、字幕与 MCP/CLI（不含 Whisper）。
- **便携二进制**：`optogram doctor --fix` 支持断点续传，自动下载独立的 `ffmpeg`、`ffprobe` 和 `yt-dlp` 到 `<root>/bin/`。

---

### 从 `vidskim` 升级

先关闭正在使用旧 MCP 服务的客户端，再运行 `optogram install --root <原安装目录>`（也可将该目录传给脚本安装器）。不要先卸载 `vidskim`：卸载会删除整个便携目录。在原目录安装会复用数据库、凭据、二进制和模型，并更新已登记的客户端配置。重启客户端后即可使用 `optogram_*` 工具。

## 客户端配置（`optogram setup`）

随时运行交互式 TUI（`↑`/`↓` 移动、`Space` 多选、`a` 全选），或通过参数非交互配置：

```bash
optogram setup                      # 交互式 TUI（选择客户端与 Whisper 模型）
optogram setup --preview            # 交互预览（不写文件、不下载）
optogram setup --list               # 查看全部 18 款客户端的本机探测状态
optogram setup --yes                # 自动接入本机已探测到的全部客户端
optogram setup -a opencode -a pi    # 指定接入某几个客户端
optogram setup -a none              # 不改文件，直接打印 MCP / 插件 / CLI 配置片段
optogram setup --remove             # 移除所有受管理的客户端配置与 Skill
```

配置前会将已有客户端配置备份至 `<root>/backups/`。移除时删除 `optogram` 管理的条目，不会用旧备份覆盖后续修改。客户端配置和 Skill 写在各客户端的目录中；npm 启动器另存安装路径，默认位置为 `~/.config/optogram/root.json`。

### 支持的客户端（18 款）

| 验证状态 | 接入模式 | 支持的客户端 | 安装内容 |
|---|---|---|---|
| **实测可用** | **插件** | `opencode` | 写入 `~/.config/opencode/opencode.json`（共享 `pool: true` MCP、Skill、按对话隔离 `session_id`、会话删除/分叉自动清理） |
| **实测可用** | **Stdio MCP + Skill** | `claude`, `codex`, `cursor` | 标准 MCP 配置 + `skills/optogram/SKILL.md` |
| **按配置格式适配\*** | **Stdio MCP + Skill** | `windsurf`, `gemini`, `omp`（`oh-my-pi`） | 标准 MCP 配置 + `skills/optogram/SKILL.md` |
| **按配置格式适配\*** | **Stdio MCP** | `vscode`, `claude-desktop`, `cline`, `copilot`, `kimi`, `junie`, `trae`, `codebuddy`, `workbuddy` | 标准 MCP 配置（VS Code 使用 `servers`，其余使用 `mcpServers`） |
| **按配置格式适配\*** | **Skill + CLI** | `pi`, `dsh` | 写入指向便携 CLI 的 `SKILL.md`（无常驻 MCP 进程） |

\* *“按配置格式适配”的客户端已按官方配置/Skill 规范实现并通过自动化写入与卸载单测，但尚未在每个客户端真机应用中逐一端到端实测。*

> **会话隔离说明**：仅 OpenCode 通过插件自动按对话注入独立 `session_id`；其余客户端默认共享 `default` 会话缓存（如需隔离，可显式传 `session_id` 或设置环境变量 `OPTOGRAM_SESSION_ID`）。MCP 服务启动时会自动清理超过 7 天 TTL 的过期会话。

---

## 工具与 CLI

`open`、`plan`、`read` 可直接传入裸 `BV` 号、`b23.tv` 短链、B 站或 YouTube 链接，或 `yt:<id>`。搜索使用查询词。10 个工具有对应的 CLI 子命令；启动后台任务需通过 MCP 调用 `optogram_process`。

1. **`optogram_search`**：默认搜 B 站；用 `platform` 指定 `youtube` 或 `all`。排序结合多路召回名次（RRF）、关键词覆盖，以及按各平台候选池中位数平滑的互动率，再用 MMR 减少相似标题。排序无需训练，用户也不必调权重（融合权重、阈值和多样性系数使用固定默认值）。支持 `recency` 日期筛选，用 `detail=true` 查看完整打分。
2. **`optogram_plan`**：在不下载视频流的前提下定位关键时间窗，综合字幕、简介分章、评论时间戳、B 站弹幕尖峰与雪碧图切屏，或 YouTube 高能热力图。输出 `REQUIRED` / `VERIFY` / `TEXT_ONLY`（建议性标签），并基于简介锚点或 TextTiling 生成语义章节目录（`chunks`）。
3. **`optogram_read`**：按 6 种模式按需读取证据：
   - `transcript`：紧凑 `[MM:SS]` 字幕，附带 `coverage` 覆盖统计与 `chunk=N` 按章直读。
   - `timeline`：按时间窗对齐口播、持久化 OCR/ASR `evidences` 与评论时间戳锚点。
   - `comments`：排序评论，附带 `total_comments` 及部分采样提示 `sample_warning`。
   - `subtitle_ocr`：通过 `ffmpeg` 内存管道扫描底部硬字幕并 OCR（适合 `<=180s` 目标窗口）。
   - `visual`：对显式时间窗（上限 300 秒）进行场景变化 + 均匀抽帧、dHash 去重、生成 2×2 `contact_sheet` 并运行 RapidOCR。
   - `transcribe`：按窗口或整片运行本地 `faster-whisper` 语音转写。
4. **`optogram_ask`**：离线 SQLite FTS5 BM25 检索，覆盖缓存摘要、字幕（支持 ±2 邻域扩展、中英文时间意图解析如 `"12:30"`、`"at 5 minutes"`、`"最后3分钟"`、`"片尾"`，以及无摘要时的 `opening_context` 开头兜底）、持久化 `evidence_id` 与评论。
5. **会话与后台任务**：`optogram_open`、`optogram_assess`、`optogram_finish`、`optogram_process`（仅 MCP；并发上限：元数据 4、转写 2、视觉 1；超过 10 分钟视频支持按 5 分钟分块断点续跑 ASR）、`optogram_status`、`optogram_cancel`、`optogram_jobs`。

### CLI 用法示例

```bash
optogram tools
optogram search "Blender 法线贴图烘焙" --goal "排坑对比"
optogram search "voxel greedy meshing" --platform youtube --recency year
optogram plan BV15PVb6gEiR --goal "核对界面参数"
optogram read BV15PVb6gEiR --kind transcript --chunk 0
optogram read BV15PVb6gEiR --kind subtitle_ocr --start 0 --end 120
optogram read BV15PVb6gEiR --kind visual --start 120 --end 160
optogram ask BV15PVb6gEiR "笼体怎么调不穿模"

optogram setup                # 配置客户端与 Whisper 模型（--whisper small|large-v3|none）
optogram update               # 原地更新并热重载 MCP（--check 仅检查）
optogram login                # B 站官方扫码登录（`credential login-qr` 快捷方式）
optogram uninstall            # 停止进程、清理客户端配置与便携目录
optogram version
```

---

## 可选 B 站个人凭据（分作用域、只读）

YouTube 无需凭据。B 站请求同样默认匿名，且搜索探测严格保持匿名。如需开启个人 B 站 Cookie，仅保存只读字段（`SESSDATA` 与可选 `DedeUserID`），绝不保留 `bili_jct` 写令牌。

扩展能力通过显式作用域开关控制：

- `subtitle`（扫码登录后默认开启）：公开视频只读 CC/AI 字幕补齐。
- `media_hd`（按需开启）：通过阅后即焚 `0600` 临时 cookie 文件为 `visual`/`subtitle_ocr` 拉取 1080p 切片（失效或限流时自动降级匿名 720p）。
- `member_media`（按需开启）：访问本人已充电/大会员视频，严格隔离在当前会话私有目录（绝不写入 `public_videos` 或共享 `cache/media`）。
- `search_fallback`（按需开启）：仅当匿名 WBI 搜索遇到空池或软限流时兜底重试一次。
- `comments`（按需开启）：拉取最多 2 页登录态热评（失效自动退回匿名）。

```bash
# 推荐：官方扫码登录（直写系统钥匙串 / DPAPI）
optogram login

# 开关作用域与实时检查登录/大会员状态
optogram credential scope enable media_hd member_media search_fallback
optogram credential scope disable search_fallback
optogram credential status --live

# 手动隐藏输入或清理
optogram credential set
optogram credential auto-subtitle on   # 或 off
optogram credential qr-prompt on       # 或 off
optogram credential delete
```

- 凭据使用 **Windows DPAPI**、**macOS Keychain** 或 **Linux Secret Service** 加密存储（拒绝明文文件回退，工具输出与日志不打印明文）。
- 遇到风控码（`-352`、`-412`、HTTP `412`/`429`）触发按作用域隔离的 30 分钟冷却（`credential_cooldown`）；`-401`/HTTP `401` 标记 `credential_expired`，均自动降级匿名模式。
- 公开元数据、字幕与下载媒体共享 7 天跨会话缓存（`<root>/cache/media` 与 SQLite `public_videos`）。

---

## 日常维护与卸载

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

**卸载**（反注册受管理的客户端、清理 Skill 与系统钥匙串条目，并删除便携根目录）：

```bash
# 统一命令（通过 npm 或启动器安装后可用）
optogram uninstall
```

或直接运行便携目录内的独立卸载脚本：

```powershell
# Windows
pwsh -File D:\optogram\uninstall.ps1
```

```bash
# Linux / macOS
bash /path/to/optogram/uninstall.sh
```

---

## 许可证

[MIT](LICENSE) — 本仓库及发布包不包含第三方二进制。
