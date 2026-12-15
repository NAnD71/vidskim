from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any

from . import __version__
from .bilibili import CredentialError, CredentialStore
from .bilibili.credentials import secret_storage_name
from .paths import Paths, executable_name
from .store import Store


def emit(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, default=str))


def directory_size(path: Path) -> int:
    if not path.exists():
        return 0
    total = 0
    seen: set[tuple[int, int]] = set()
    for item in path.rglob("*"):
        if not item.is_file() or item.is_symlink():
            continue
        stat = item.stat()
        identity = (stat.st_dev, stat.st_ino)
        if identity in seen:
            continue
        seen.add(identity)
        total += stat.st_size
    return total


_CLI_HELP_EPILOG = """\
Core commands:
  setup                 Configure / reconfigure AI harnesses & Whisper model (interactive TUI or --yes)
  update                Update optogram in place while preserving configuration (--check to inspect)
  doctor                Check & repair portable runtime, FFmpeg, yt-dlp, and Bilibili endpoints
  uninstall             Remove harness configs, credentials, and the portable directory
  login                 Sign in to Bilibili via official QR code (read-only cookie in OS keychain)

Maintenance:
  credential            Manage Bilibili credentials, scopes, and status
  cache                 Inspect or clean downloaded media, models, and caches
  model                 Configure optional OpenAI-compatible vision model
  session               List, fork, delete, or prune session caches
  version               Print optogram version

Agent / MCP commands:
  serve                 Run the stdio MCP server
  search, open, plan, read, ask, finish, assess, status, cancel, jobs
                        Direct CLI mirror of MCP tools (for pi, dsh, and shell scripting)
"""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="optogram",
        description="Portable Bilibili and YouTube search & video evidence MCP/CLI.",
        epilog=_CLI_HELP_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--root", help="Portable installation root; defaults to OPTOGRAM_HOME")
    commands = parser.add_subparsers(dest="command", required=True, metavar="<command>")

    commands.add_parser("version")
    commands.add_parser("tools")
    commands.add_parser("paths")
    commands.add_parser("serve")
    commands.add_parser("mcp")
    commands.add_parser("opencode-config")

    setup_cmd = commands.add_parser(
        "setup",
        description="Configure or reconfigure optogram harnesses, profile, and local Whisper model.",
    )
    setup_cmd.add_argument(
        "-a",
        "--agent",
        action="append",
        dest="agents",
        help="Target harness(es): opencode, claude, codex, cursor, vscode, claude-desktop, windsurf, cline, gemini, copilot, kimi, junie, trae, codebuddy, workbuddy, pi, dsh, '*' for all, or 'none'",
    )
    setup_cmd.add_argument("-y", "--yes", action="store_true", help="Configure every detected harness without prompting")
    setup_cmd.add_argument("--sync", action="store_true", help="Re-apply config & skills for harnesses already recorded in install-state.json")
    setup_cmd.add_argument("--opencode-project", type=Path, help="Also register OpenCode plugin in a specific project directory")
    setup_cmd.add_argument("--list", action="store_true", help="List supported harnesses and detection status")
    setup_cmd.add_argument("--remove", action="store_true", help="Remove optogram from configured harnesses")
    setup_cmd.add_argument("--preview", "--dry-run", dest="preview", action="store_true", help="Run the interactive TUI wizard without modifying files or downloading anything")
    setup_cmd.add_argument("--profile", default=None, choices=("core", "full"), help="Dependency profile (inferred from --whisper or install-state.json when omitted)")
    setup_cmd.add_argument("--whisper", "--whisper-model", dest="whisper_model", default=None, choices=("small", "large-v3", "none"), help="Local Whisper model: small | large-v3 | none ('none' uses core profile)")
    setup_cmd.add_argument("--rebuild-runtime", action="store_true", help="Rebuild the portable venv when changing profile")
    setup_cmd.add_argument("--skip-doctor", action="store_true", help="Skip downloading/verifying Whisper model when applying non-interactively")
    setup_cmd.add_argument("--json", dest="json_output", action="store_true", help="Always emit machine-readable JSON on stdout even in interactive TUI mode")
    setup_cmd.add_argument("--home", type=Path, help="Override user home directory (for testing)")

    # Backwards-compatible alias for `setup`
    reconfig_cmd = commands.add_parser("reconfigure")
    reconfig_cmd.add_argument("-a", "--agent", action="append", dest="agents")
    reconfig_cmd.add_argument("-y", "--yes", action="store_true")
    reconfig_cmd.add_argument("--opencode-project", type=Path)
    reconfig_cmd.add_argument("--preview", "--dry-run", dest="preview", action="store_true")
    reconfig_cmd.add_argument("--profile", default=None, choices=("core", "full"))
    reconfig_cmd.add_argument("--whisper", "--whisper-model", dest="whisper_model", default=None, choices=("small", "large-v3", "none"))
    reconfig_cmd.add_argument("--rebuild-runtime", action="store_true")
    reconfig_cmd.add_argument("--skip-doctor", action="store_true")
    reconfig_cmd.add_argument("--json", dest="json_output", action="store_true")
    reconfig_cmd.add_argument("--home", type=Path)

    update_cmd = commands.add_parser(
        "update",
        description="Check for or install optogram updates while preserving current configuration.",
    )
    update_cmd.add_argument("--check", action="store_true", help="Only check for updates without modifying the installation")
    update_cmd.add_argument("--from", dest="from_source", help="Override update source: local checkout path or GitHub 'owner/repo'")
    update_cmd.add_argument("--version", help="Install a specific GitHub release tag (e.g. v0.2.0)")
    update_cmd.add_argument("--profile", default=None, choices=("core", "full"), help="Optionally switch profile during update")
    update_cmd.add_argument("--whisper", "--whisper-model", dest="whisper_model", default=None, choices=("small", "large-v3", "none"), help="Optionally switch Whisper model during update")
    update_cmd.add_argument("--pull", action="store_true", help="When updating from a local git checkout, run 'git pull --ff-only' first")
    update_cmd.add_argument("--rebuild-runtime", action="store_true", help="Force rebuilding the portable venv during update")
    update_cmd.add_argument("--skip-doctor", action="store_true", help="Skip 'doctor --fix' during update")
    update_cmd.add_argument("--dry-run", action="store_true", help="Print the resolved update plan without modifying anything")

    uninstall_cmd = commands.add_parser(
        "uninstall",
        description="Remove harness configs, credentials, and the portable optogram directory.",
    )
    uninstall_cmd.add_argument("-y", "--yes", action="store_true", help="Skip interactive confirmation prompt")
    uninstall_cmd.add_argument("--skip-keychain", action="store_true", help="Skip OS keychain cleanup (Linux/macOS)")
    uninstall_cmd.add_argument("--dry-run", action="store_true", help="Print the resolved uninstall plan without modifying anything")

    login_cmd = commands.add_parser(
        "login",
        description="Shortcut for 'credential login-qr' (burn-after-use official Bilibili QR login).",
    )
    login_cmd.add_argument("--timeout", type=int, default=0, help="Seconds before timeout (0 = unlimited, auto-refresh QR)")
    login_cmd.add_argument("--no-auto-subtitle", action="store_true")
    login_cmd.add_argument("--url-file", type=Path, help="Optional temp file to write the ephemeral localhost QR URL")

    def _add_tool_common(sub: argparse.ArgumentParser) -> None:
        sub.add_argument("--session", default=os.environ.get("OPTOGRAM_SESSION_ID"), help="Session ID (or set OPTOGRAM_SESSION_ID)")
        sub.add_argument("--json", dest="json_args", help="JSON object of tool arguments (merged with CLI flags)")

    t_search = commands.add_parser("search")
    t_search.add_argument("query", nargs="?", help="Search query")
    t_search.add_argument("--goal", default="summary")
    t_search.add_argument("--related", action="append", default=[], help="Related query (repeatable)")
    t_search.add_argument("--limit", type=int, default=10)
    t_search.add_argument("--page", type=int, default=1)
    t_search.add_argument("--probe", type=int, default=2)
    t_search.add_argument("--min-duration", type=int)
    t_search.add_argument("--max-duration", type=int)
    t_search.add_argument("--recency", choices=("any", "day", "week", "month", "year"), default="any")
    t_search.add_argument("--platform", choices=("bilibili", "youtube", "all"), default="bilibili")
    t_search.add_argument("--detail", action="store_true")
    _add_tool_common(t_search)

    t_open = commands.add_parser("open")
    t_open.add_argument("target", nargs="?", help="BV ID, b23.tv link, or full URL")
    t_open.add_argument("--goal", default="summary")
    t_open.add_argument("--depth", default="quick", choices=("quick", "standard", "deep"))
    t_open.add_argument("--allow-user-credential", action="store_true")
    _add_tool_common(t_open)

    t_plan = commands.add_parser("plan")
    t_plan.add_argument("video_id", nargs="?", help="BV ID or opened video_id")
    t_plan.add_argument("--goal", default="summary")
    t_plan.add_argument("--max-candidates", type=int, default=6)
    t_plan.add_argument("--no-danmaku", action="store_true")
    t_plan.add_argument("--detail", action="store_true")
    _add_tool_common(t_plan)

    t_read = commands.add_parser("read")
    t_read.add_argument("video_id", nargs="?", help="BV ID or opened video_id")
    t_read.add_argument("--kind", default="transcript", choices=("transcript", "comments", "visual", "transcribe", "subtitle_ocr", "timeline"))
    t_read.add_argument("--query")
    t_read.add_argument("--start", type=float)
    t_read.add_argument("--end", type=float)
    t_read.add_argument("--chunk", type=int)
    t_read.add_argument("--max-chars", type=int, default=6000)
    t_read.add_argument("--max-frames", type=int, default=6)
    t_read.add_argument("--detail", action="store_true")
    _add_tool_common(t_read)

    t_ask = commands.add_parser("ask")
    t_ask.add_argument("video_id", nargs="?", help="BV ID or opened video_id")
    t_ask.add_argument("question", nargs="?", help="Follow-up question")
    t_ask.add_argument("--max-chars", type=int, default=6000)
    t_ask.add_argument("--detail", action="store_true")
    _add_tool_common(t_ask)

    t_finish = commands.add_parser("finish")
    t_finish.add_argument("video_id", nargs="?", help="BV ID or opened video_id")
    t_finish.add_argument("--summary", default="")
    t_finish.add_argument("--comment-review", default="")
    _add_tool_common(t_finish)

    t_assess = commands.add_parser("assess")
    t_assess.add_argument("video_id", nargs="?", help="BV ID or opened video_id")
    t_assess.add_argument("--goal", default="summary")
    _add_tool_common(t_assess)

    t_status = commands.add_parser("status")
    t_status.add_argument("job_id", nargs="?")
    t_status.add_argument("--wait", type=float, default=0.0)
    t_status.add_argument("--include-report", action="store_true")
    _add_tool_common(t_status)

    t_cancel = commands.add_parser("cancel")
    t_cancel.add_argument("job_id", nargs="?")
    _add_tool_common(t_cancel)

    t_jobs = commands.add_parser("jobs")
    t_jobs.add_argument("--limit", type=int, default=20)
    _add_tool_common(t_jobs)

    session = commands.add_parser("session")
    session_commands = session.add_subparsers(dest="session_command", required=True)
    session_commands.add_parser("list")
    delete = session_commands.add_parser("delete")
    delete.add_argument("session_id")
    delete.add_argument("--yes", action="store_true")
    fork = session_commands.add_parser("fork")
    fork.add_argument("parent_id")
    fork.add_argument("session_id")
    session_commands.add_parser("prune", help="Delete sessions whose TTL has expired")

    cache = commands.add_parser("cache")
    cache_commands = cache.add_subparsers(dest="cache_command", required=True)
    cache_commands.add_parser("status")
    clear = cache_commands.add_parser("clear")
    clear.add_argument("kind", choices=("downloads", "models", "sessions", "all"))
    clear.add_argument("--yes", action="store_true")
    clean = cache_commands.add_parser("clean")
    clean.add_argument("--days", type=int, default=7)

    credential = commands.add_parser("credential")
    credential_commands = credential.add_subparsers(dest="credential_command", required=True)
    cred_set = credential_commands.add_parser("set")
    cred_set.add_argument("--auto-subtitle", action="store_true", help="Allow read-only CC/AI subtitle fallback")
    cred_status = credential_commands.add_parser("status")
    cred_status.add_argument("--live", action="store_true", help="Actively verify cookie login & VIP status via /x/web-interface/nav")
    credential_commands.add_parser("delete")
    cred_qr = credential_commands.add_parser("login-qr", help="Burn-after-use official Bilibili QR login to the OS keychain")
    cred_qr.add_argument("--timeout", type=int, default=0, help="Seconds before timeout (0 = unlimited, auto-refresh QR)")
    cred_qr.add_argument("--no-auto-subtitle", action="store_true")
    cred_qr.add_argument("--url-file", type=Path, help="Optional temp file to write the ephemeral localhost QR URL")
    cred_sub = credential_commands.add_parser("auto-subtitle", help="Toggle automatic read-only subtitle credential fallback")
    cred_sub.add_argument("state", choices=("on", "off"))
    cred_scope = credential_commands.add_parser("scope", help="Enable or disable opt-in read-only credential scopes")
    cred_scope.add_argument("action", choices=("enable", "disable"))
    cred_scope.add_argument("scopes", nargs="+", choices=CredentialStore.ALL_SCOPES)
    cred_prompt = credential_commands.add_parser("qr-prompt", help="Toggle automatic first-run QR login prompt")
    cred_prompt.add_argument("state", choices=("on", "off"))

    model = commands.add_parser("model")
    model_commands = model.add_subparsers(dest="model_command", required=True)
    model_set = model_commands.add_parser("set")
    model_set.add_argument("--base-url", required=True)
    model_set.add_argument("--model", required=True)
    model_set.add_argument("--strong-model")
    model_commands.add_parser("status")
    model_commands.add_parser("delete")

    doctor = commands.add_parser("doctor")
    doctor.add_argument("--fix", action="store_true")
    doctor.add_argument("--whisper", "--whisper-model", dest="whisper_model", choices=("small", "large-v3", "none"), help="When used with --fix, pre-download the selected Whisper model (small ~460 MB, large-v3 ~3.0 GB, or none)")
    doctor.add_argument("--live", action="store_true", help="Probe live anonymous Bilibili endpoints")
    doctor.add_argument("--bvid", default="BV15aytzcENP", help="Public BV ID used for --live health check")
    return parser


def main() -> None:
    args = build_parser().parse_args()
    paths = Paths.resolve(args.root)
    paths.ensure_base()
    store = Store(paths)

    if args.command == "version":
        print(__version__)
        return
    if args.command == "tools":
        emit(
            {
                "version": __version__,
                "tools": {
                    "search": "Search and rank Bilibili or YouTube videos with anonymous probes",
                    "open": "Open a Bilibili or YouTube video and fetch available public text",
                    "plan": "Plan visual windows from text, danmaku, sprites or replay heatmaps without downloading video",
                    "read": "Read bounded transcript, comments, visual contact sheet, or local Whisper audio",
                    "ask": "Query cached summaries, transcripts, and comments offline",
                    "finish": "Save a summary for multi-turn reuse",
                    "assess": "Check evidence coverage gaps for a video",
                    "process": "Start bounded background jobs (MCP)",
                    "status": "Inspect a session-owned background job",
                    "cancel": "Cancel a session-owned background job",
                    "jobs": "List recent session-owned background jobs",
                },
            }
        )
        return
    if args.command == "paths":
        paths.write_manifest()
        emit(paths.manifest())
        return
    if args.command in {"serve", "mcp"}:
        from .mcp_server import main as serve

        serve()
        return
    if args.command in {"setup", "reconfigure"}:
        handle_setup(paths, args)
        return
    if args.command == "update":
        handle_update(paths, args)
        return
    if args.command == "uninstall":
        handle_uninstall(paths, args)
        return
    if args.command == "login":
        args.credential_command = "login-qr"
        handle_credential(paths, args)
        return
    if args.command in {"search", "open", "plan", "read", "ask", "finish", "assess", "status", "cancel", "jobs"}:
        handle_tool_mirror(paths, args)
        return
    if args.command == "opencode-config":
        plugin = paths.app / "integrations" / "opencode"
        emit(
            {
                "plugins": [
                    {
                        "package": str(plugin),
                        "options": {"root": str(paths.root)},
                    }
                ]
            }
        )
        return
    if args.command == "session":
        handle_session(store, args)
        return
    if args.command == "cache":
        handle_cache(paths, store, args)
        return
    if args.command == "credential":
        handle_credential(paths, args)
        return
    if args.command == "model":
        handle_model(paths, args)
        return
    if args.command == "doctor":
        handle_doctor(paths, args.fix, live=args.live, bvid=args.bvid, whisper_model=args.whisper_model)
        return


def _expand_agent_tokens(raw_agents: list[str] | None) -> list[str]:
    if not raw_agents:
        return []
    tokens: list[str] = []
    for item in raw_agents:
        for part in item.split(","):
            cleaned = part.strip().lower()
            if cleaned and cleaned not in tokens:
                tokens.append(cleaned)
    return tokens


def _resolve_profile_from_args(profile: str | None, whisper_model: str | None) -> str | None:
    if profile in {"core", "full"}:
        return profile
    if whisper_model == "none":
        return "core"
    if whisper_model in {"small", "large-v3"}:
        return "full"
    return None


def handle_setup(paths: Paths, args: argparse.Namespace) -> None:
    from .setup import (
        SUPPORTED_AGENTS,
        configure_agents,
        detect_agents,
        print_manual_snippets,
        reconfigure_installation,
        remove_agents,
        run_interactive_wizard,
        sync_configured_agents,
        tui,
    )

    tokens = _expand_agent_tokens(args.agents)
    if getattr(args, "list", False):
        emit({"root": str(paths.root), "agents": detect_agents(args.home)})
        return
    if getattr(args, "remove", False):
        target = None if (not tokens or "*" in tokens or "all" in tokens) else tokens
        emit(remove_agents(paths, target))
        return
    if getattr(args, "sync", False):
        emit(sync_configured_agents(paths, home=args.home))
        return
    if "none" in tokens:
        emit(print_manual_snippets(paths))
        return

    resolved_profile = _resolve_profile_from_args(args.profile, args.whisper_model)
    if args.preview:
        result = run_interactive_wizard(
            paths,
            home=args.home,
            preview=True,
            profile=resolved_profile,
            whisper_model=args.whisper_model,
            opencode_project=args.opencode_project,
            rebuild_runtime=args.rebuild_runtime,
            reconcile_removals=True,
        )
        if args.json_output or not sys.stdout.isatty():
            emit(result)
        return

    runtime_change_requested = bool(
        resolved_profile is not None
        or args.whisper_model is not None
        or args.rebuild_runtime
        or args.command == "reconfigure"
    )
    explicit_non_interactive = bool(args.yes or tokens or runtime_change_requested)

    if not explicit_non_interactive and tui.is_interactive():
        result = run_interactive_wizard(
            paths,
            home=args.home,
            preview=False,
            profile=resolved_profile,
            whisper_model=args.whisper_model,
            opencode_project=args.opencode_project,
            rebuild_runtime=args.rebuild_runtime,
            reconcile_removals=True,
        )
        if args.json_output or not sys.stdout.isatty():
            emit(result)
        return

    if runtime_change_requested:
        agents_arg: list[str] | None = None
        if "*" in tokens or "all" in tokens:
            agents_arg = list(SUPPORTED_AGENTS)
        elif tokens:
            agents_arg = tokens
        result = reconfigure_installation(
            paths,
            agents=agents_arg,
            profile=resolved_profile,
            whisper_model=args.whisper_model,
            home=args.home,
            opencode_project=args.opencode_project,
            rebuild_runtime=args.rebuild_runtime,
            skip_doctor=getattr(args, "skip_doctor", False),
            sync_existing=True,
        )
        emit(result)
        return

    detected = detect_agents(args.home)
    if "*" in tokens or "all" in tokens:
        selected = list(SUPPORTED_AGENTS)
    elif tokens:
        selected = tokens
    else:
        selected = [name for name in SUPPORTED_AGENTS if detected[name]["detected"]]

    if not selected:
        emit(
            {
                "root": str(paths.root),
                "configured": {},
                "message": "No harnesses selected or detected. Printing manual snippets.",
                "snippets": print_manual_snippets(paths),
            }
        )
        return
    emit(configure_agents(paths, selected, home=args.home, opencode_project=args.opencode_project))


def handle_update(paths: Paths, args: argparse.Namespace) -> None:
    from .setup import check_for_update, perform_update

    if args.check:
        emit(check_for_update(paths, from_source=args.from_source))
        return

    resolved_profile = _resolve_profile_from_args(args.profile, args.whisper_model)
    result = perform_update(
        paths,
        from_source=args.from_source,
        version=args.version,
        profile=resolved_profile,
        whisper_model=args.whisper_model,
        rebuild_runtime=args.rebuild_runtime,
        skip_doctor=args.skip_doctor,
        pull=args.pull,
        dry_run=args.dry_run,
    )
    emit(result)


def handle_uninstall(paths: Paths, args: argparse.Namespace) -> None:
    from .setup import perform_uninstall

    result = perform_uninstall(
        paths,
        yes=args.yes,
        skip_keychain=args.skip_keychain,
        dry_run=args.dry_run,
    )
    emit(result)


def handle_tool_mirror(paths: Paths, args: argparse.Namespace) -> None:
    from .service import OptogramService

    svc = OptogramService(paths)
    extra: dict[str, Any] = {}
    if getattr(args, "json_args", None):
        parsed = json.loads(args.json_args)
        if not isinstance(parsed, dict):
            raise SystemExit("--json must be a JSON object")
        extra = parsed

    cmd = args.command
    session_id = extra.pop("session_id", None) or args.session

    if cmd == "search":
        query = extra.pop("query", None) or args.query
        if not query:
            raise SystemExit("search requires a query (positional or in --json)")
        res = asyncio.run(
            svc.search(
                query=query,
                session_id=session_id,
                goal=extra.pop("goal", args.goal),
                related_queries=extra.pop("related_queries", args.related or None),
                limit=int(extra.pop("limit", args.limit)),
                page=int(extra.pop("page", args.page)),
                probe=int(extra.pop("probe", args.probe)),
                min_duration=extra.pop("min_duration", args.min_duration),
                max_duration=extra.pop("max_duration", args.max_duration),
                recency=extra.pop("recency", args.recency),
                platform=extra.pop("platform", args.platform),
                detail=bool(extra.pop("detail", args.detail)),
            )
        )
    elif cmd == "open":
        target = extra.pop("target", None) or args.target
        if not target:
            raise SystemExit("open requires a target (BV/b23/URL)")
        res = asyncio.run(
            svc.open(
                target=target,
                session_id=session_id,
                goal=extra.pop("goal", args.goal),
                depth=extra.pop("depth", args.depth),
                allow_user_credential=bool(extra.pop("allow_user_credential", args.allow_user_credential)),
            )
        )
    elif cmd == "plan":
        video_id = extra.pop("video_id", None) or args.video_id
        if not video_id:
            raise SystemExit("plan requires a video_id or BV ID")
        res = asyncio.run(
            svc.plan(
                video_id=video_id,
                goal=extra.pop("goal", args.goal),
                session_id=session_id,
                max_candidates=int(extra.pop("max_candidates", args.max_candidates)),
                include_danmaku=bool(extra.pop("include_danmaku", not args.no_danmaku)),
                detail=bool(extra.pop("detail", args.detail)),
            )
        )
    elif cmd == "read":
        video_id = extra.pop("video_id", None) or args.video_id
        if not video_id:
            raise SystemExit("read requires a video_id or BV ID")
        res = asyncio.run(
            svc.read(
                video_id=video_id,
                kind=extra.pop("kind", args.kind),
                session_id=session_id,
                query=extra.pop("query", args.query),
                start=extra.pop("start", args.start),
                end=extra.pop("end", args.end),
                chunk=extra.pop("chunk", args.chunk),
                max_chars=int(extra.pop("max_chars", args.max_chars)),
                max_frames=int(extra.pop("max_frames", args.max_frames)),
                detail=bool(extra.pop("detail", args.detail)),
            )
        )
    elif cmd == "ask":
        video_id = extra.pop("video_id", None) or args.video_id
        question = extra.pop("question", None) or args.question
        if not video_id or not question:
            raise SystemExit("ask requires video_id and question")
        res = svc.ask(
            video_id=video_id,
            question=question,
            session_id=session_id,
            max_chars=int(extra.pop("max_chars", args.max_chars)),
            detail=bool(extra.pop("detail", args.detail)),
        )
    elif cmd == "finish":
        video_id = extra.pop("video_id", None) or args.video_id
        summary = extra.pop("summary", None) or args.summary
        if not video_id or not summary:
            raise SystemExit("finish requires video_id and --summary")
        res = svc.finish(
            video_id=video_id,
            summary=summary,
            goal=extra.pop("goal", "summary"),
            comment_review=extra.pop("comment_review", args.comment_review),
            session_id=session_id,
        )
    elif cmd == "assess":
        video_id = extra.pop("video_id", None) or args.video_id
        if not video_id:
            raise SystemExit("assess requires video_id")
        assessment = extra.pop("assessment", None) or {"goal": extra.pop("goal", args.goal)}
        res = svc.assess(video_id=video_id, assessment=assessment, session_id=session_id)
    elif cmd in {"status", "cancel", "jobs"}:
        from .jobs import ProcessManager
        from .store import normalize_session_id

        mgr = ProcessManager(svc.store)
        norm_session = normalize_session_id(session_id)
        if cmd == "status":
            job_id = extra.pop("job_id", None) or args.job_id
            if not job_id:
                raise SystemExit("status requires job_id")
            res = asyncio.run(
                mgr.wait(
                    job_id,
                    seconds=float(extra.pop("wait_seconds", args.wait)),
                    include_report=bool(extra.pop("include_report", args.include_report)),
                    session_id=norm_session,
                )
            )
        elif cmd == "cancel":
            job_id = extra.pop("job_id", None) or args.job_id
            if not job_id:
                raise SystemExit("cancel requires job_id")
            res = asyncio.run(mgr.cancel(job_id, session_id=norm_session))
        else:
            res = {"status": "ok", "jobs": mgr.list(norm_session)}
    else:
        raise SystemExit(f"Unsupported tool command: {cmd}")
    emit(res)


def handle_session(store: Store, args: argparse.Namespace) -> None:
    if args.session_command == "list":
        emit(store.list_sessions())
    elif args.session_command == "delete":
        if not args.yes:
            raise SystemExit("Refusing deletion without --yes")
        emit(store.delete_session(args.session_id))
    elif args.session_command == "fork":
        emit(store.fork_session(args.parent_id, args.session_id))
    elif args.session_command == "prune":
        emit(store.prune_expired())


def handle_cache(paths: Paths, store: Store, args: argparse.Namespace) -> None:
    if args.cache_command == "status":
        session_sizes = {
            item["id"]: directory_size(Path(item["path"])) for item in store.list_sessions()
        }
        emit(
            {
                "root": str(paths.root),
                "bytes": {
                    "sessions": sum(session_sizes.values()),
                    "public_media": directory_size(paths.public_media),
                    "shared_models": directory_size(paths.models),
                    "portable_cache": directory_size(paths.cache),
                    "total_root": directory_size(paths.root),
                },
                "public_cached_videos": store.public_cache_count(),
                "sessions": session_sizes,
                "session_deletion": "Deleting a session removes its notes, assessments, frames, and temp files; public media/transcripts are shared with a 7-day TTL.",
                "shared_models": "Model weights are shared and only removed by cache clear models or uninstall.",
            }
        )
        return
    if args.cache_command == "clean":
        if args.days < 0:
            raise SystemExit("--days must be non-negative")
        cutoff = time.time() - args.days * 86400
        victims = [item["id"] for item in store.list_sessions() if item["last_used"] < cutoff]
        result = store.delete_many(victims)
        emit({**result, "older_than_days": args.days})
        return
    if not args.yes:
        raise SystemExit("Refusing cache deletion without --yes")
    session_cleanup = {"deleted": [], "errors": {}}
    if args.kind in {"sessions", "all"}:
        session_cleanup = store.delete_many([item["id"] for item in store.list_sessions()])
    if args.kind in {"models", "all"} and paths.models.exists():
        shutil.rmtree(paths.models)
        paths.models.mkdir(parents=True, exist_ok=True)
    if args.kind in {"downloads", "all"}:
        if paths.public_media.exists():
            shutil.rmtree(paths.public_media)
            paths.public_media.mkdir(parents=True, exist_ok=True)
        store.clear_public_cache()
        for item in store.list_sessions():
            for subdir in ("media", "watch-skill/cache"):
                cache = Path(item["path"]) / subdir
                if cache.exists():
                    shutil.rmtree(cache)
        if args.kind == "all":
            for child in paths.cache.iterdir():
                if child == paths.models:
                    continue
                if child.is_dir():
                    shutil.rmtree(child)
                else:
                    child.unlink()
            paths.cache.mkdir(parents=True, exist_ok=True)
    emit({"cleared": args.kind, "root": str(paths.root), "session_cleanup": session_cleanup})


def handle_credential(paths: Paths, args: argparse.Namespace) -> None:
    credentials = CredentialStore(paths)
    if args.credential_command == "set":
        value = getpass.getpass("Paste a Bilibili cookie containing SESSDATA (input hidden): ")
        try:
            credentials.set_cookie(value)
            if getattr(args, "auto_subtitle", False):
                credentials.set_auto_subtitle(True)
        except CredentialError as error:
            raise SystemExit(str(error)) from error
        emit(
            {
                "saved": True,
                "storage": secret_storage_name(),
                "auto_subtitle": credentials.auto_subtitle_enabled(),
                "plaintext_displayed": False,
            }
        )
    elif args.credential_command == "login-qr":
        from .bilibili import login_with_qr

        try:
            result = login_with_qr(
                paths,
                timeout_seconds=None if args.timeout <= 0 else args.timeout,
                auto_subtitle=not args.no_auto_subtitle,
                url_file=args.url_file,
            )
        except CredentialError as error:
            raise SystemExit(str(error)) from error
        emit(result)
    elif args.credential_command == "auto-subtitle":
        emit(credentials.set_auto_subtitle(args.state == "on"))
    elif args.credential_command == "scope":
        try:
            updates = {name: args.action == "enable" for name in args.scopes}
            emit(credentials.set_scopes(updates))
        except CredentialError as error:
            raise SystemExit(str(error)) from error
    elif args.credential_command == "qr-prompt":
        emit(credentials.set_qr_prompt_disabled(args.state == "off"))
    elif args.credential_command == "status":
        status = credentials.status()
        if getattr(args, "live", False):
            from .bilibili import BiliClient

            client = BiliClient(credentials)
            status["live_probe"] = asyncio.run(client.probe_credential("cli_credential_status"))
        emit(status)
    elif args.credential_command == "delete":
        try:
            emit({"deleted": credentials.clear()})
        except CredentialError as error:
            raise SystemExit(str(error)) from error


def handle_model(paths: Paths, args: argparse.Namespace) -> None:
    from .setup.model_config import ModelConfig

    models = ModelConfig(paths)
    if args.model_command == "set":
        api_key = getpass.getpass("OpenAI-compatible API key (hidden; empty means 'none'): ")
        try:
            models.configure(args.base_url, args.model, api_key, args.strong_model)
        except CredentialError as error:
            raise SystemExit(str(error)) from error
        emit(
            {
                "saved": True,
                "base_url": args.base_url,
                "model": args.model,
                "key_storage": secret_storage_name(),
            }
        )
    elif args.model_command == "status":
        emit(models.status())
    elif args.model_command == "delete":
        try:
            emit({"deleted": models.clear()})
        except CredentialError as error:
            raise SystemExit(str(error)) from error


def _check_module(name: str) -> bool:
    import importlib.util

    return importlib.util.find_spec(name) is not None


async def _live_bilibili_probe(paths: Paths, bvid: str) -> dict[str, Any]:
    from .bilibili import BiliClient

    client = BiliClient(CredentialStore(paths))
    probe: dict[str, Any] = {"bvid": bvid}
    try:
        search = await client.search_videos("Python", "doctor_live", limit=3)
        probe["search"] = {"ok": bool(search), "count": len(search)}
    except Exception as error:
        probe["search"] = {"ok": False, "error": str(error)[:200]}

    video: dict[str, Any] | None = None
    try:
        video = await client.metadata(bvid, 1, allow_credential=False, session_id="doctor_live")
        probe["metadata"] = {"ok": True, "title": video.get("title", "")[:60]}
    except Exception as error:
        probe["metadata"] = {"ok": False, "error": str(error)[:200]}

    if video:
        try:
            sub = await client.transcript(video, allow_credential=False, session_id="doctor_live")
            probe["subtitle"] = {"ok": True, "status": sub.get("status")}
        except Exception as error:
            probe["subtitle"] = {"ok": False, "error": str(error)[:200]}
        try:
            comm = await client.comments(video, session_id="doctor_live", limit=5)
            probe["comments"] = {"ok": comm.get("status") == "available", "count": len(comm.get("comments") or [])}
        except Exception as error:
            probe["comments"] = {"ok": False, "error": str(error)[:200]}
        try:
            dm = await client.danmaku(video, session_id="doctor_live", limit=50)
            probe["danmaku"] = {"ok": dm.get("status") == "available", "count": dm.get("count", 0)}
        except Exception as error:
            probe["danmaku"] = {"ok": False, "error": str(error)[:200]}
    return probe


def handle_doctor(
    paths: Paths,
    fix: bool,
    live: bool = False,
    bvid: str = "BV15aytzcENP",
    whisper_model: str | None = None,
) -> None:
    from .setup.dependencies import _valid_binary, repair_dependencies

    report: dict[str, Any] = {
        "root": str(paths.root),
        "python": sys.executable,
        "venv_python_exists": paths.venv_python.exists(),
        "writes_outside_root_required": False,
        "credential_storage": secret_storage_name(),
        "credential_storage_outside_portable_root": sys.platform != "win32",
    }
    if fix:
        report["portable_repair"] = repair_dependencies(paths, whisper_model=whisper_model)

    bin_dir = paths.root / "bin"
    ffmpeg = bin_dir / executable_name("ffmpeg")
    ffprobe = bin_dir / executable_name("ffprobe")
    ytdlp = bin_dir / executable_name("yt-dlp")
    report["binaries"] = {
        "ffmpeg": ffmpeg.exists() and _valid_binary(ffmpeg, "-version"),
        "ffprobe": ffprobe.exists() and _valid_binary(ffprobe, "-version"),
        "yt_dlp": ytdlp.exists() and _valid_binary(ytdlp, "--version"),
    }
    report["packages"] = {
        "pillow": _check_module("PIL"),
        "rapidocr": _check_module("rapidocr_onnxruntime"),
        "faster_whisper": _check_module("faster_whisper"),
    }
    report["whisper_model"] = paths.default_whisper_model()
    if live:
        import asyncio

        report["live_endpoints"] = asyncio.run(_live_bilibili_probe(paths, bvid))
    emit(report)


if __name__ == "__main__":
    main()
