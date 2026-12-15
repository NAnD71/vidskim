"""Multi-harness setup, detection, config registration, and update checks for optogram."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from .. import __version__
from ..paths import Paths
from .agents import (
    AGENT_SPECS,
    GITHUB_REPO,
    SUPPORTED_AGENTS,
    AgentSpec,
    _agent_layout,
    _real_home,
    _skill_source,
    detect_agents,
    launcher_path,
    normalize_agent_name,
)
from .config_io import (
    _backup_file,
    _install_skill,
    _mcp_server_entry,
    _opencode_plugin_entry,
    _remove_codex_toml,
    _remove_json_mcp,
    _remove_opencode,
    _remove_skill,
    _toml_quote,
    _upsert_codex_toml,
    _upsert_json_mcp,
    _upsert_opencode,
)
from .state import (
    configured_agents,
    effective_profile,
    effective_whisper_model,
    has_state,
    load_state,
    save_state,
)
from .updater import (
    check_for_update,
    perform_uninstall,
    perform_update,
    sync_runtime_profile,
)

_load_state = load_state
_save_state = save_state

__all__ = [
    "AGENT_SPECS",
    "AgentSpec",
    "GITHUB_REPO",
    "SUPPORTED_AGENTS",
    "check_for_update",
    "configure_agents",
    "configured_agents",
    "detect_agents",
    "effective_profile",
    "effective_whisper_model",
    "launcher_path",
    "load_state",
    "perform_uninstall",
    "perform_update",
    "print_manual_snippets",
    "prompt_agent_selection",
    "reconfigure_installation",
    "remove_agents",
    "run_interactive_wizard",
    "save_state",
    "sync_configured_agents",
    "sync_runtime_profile",
]


def print_manual_snippets(paths: Paths) -> dict[str, Any]:
    return {
        "launcher": str(launcher_path(paths)),
        "skill_source": str(_skill_source(paths)),
        "opencode_plugin": _opencode_plugin_entry(paths),
        "mcp_servers_json": {"mcpServers": {"optogram": _mcp_server_entry(paths)}},
        "vscode_mcp_json": {"servers": {"optogram": _mcp_server_entry(paths, include_stdio_type=True)}},
        "codex_toml": (
            "[mcp_servers.optogram]\n"
            f"command = {_toml_quote(str(launcher_path(paths)))}\n"
            'args = ["serve"]\n'
        ),
        "cli_examples": [
            f'"{launcher_path(paths)}" search "Blender 法线贴图烘焙" --goal "排坑对比"',
            f'"{launcher_path(paths)}" plan BV15PVb6gEiR --goal "核对界面参数"',
            f'"{launcher_path(paths)}" read BV15PVb6gEiR --kind visual --start 120 --end 160',
        ],
    }


def configure_agents(
    paths: Paths,
    agents: list[str],
    *,
    home: Path | None = None,
    opencode_project: Path | None = None,
) -> dict[str, Any]:
    """Install optogram configuration and skills into the requested harnesses."""
    base = _real_home(home)
    layout = _agent_layout(base)
    state = _load_state(paths)
    harness_configs: dict[str, dict[str, Any]] = dict(state.get("harnessConfigs") or {})
    opencode_configs: list[str] = list(state.get("openCodeConfigs") or [])

    configured: dict[str, Any] = {}
    errors: dict[str, str] = {}

    for raw_agent in agents:
        agent = normalize_agent_name(raw_agent)
        if agent not in AGENT_SPECS:
            errors[raw_agent] = f"Unsupported agent '{raw_agent}'. Choose from: {', '.join(SUPPORTED_AGENTS)}"
            continue
        spec = AGENT_SPECS[agent]
        info = layout[agent]
        try:
            if agent == "opencode":
                target_dirs = [base / ".config" / "opencode"]
                if opencode_project is not None:
                    project_dir = opencode_project.expanduser().resolve()
                    if not project_dir.is_dir():
                        raise FileNotFoundError(f"OpenCode project does not exist: {project_dir}")
                    target_dirs.append(project_dir)
                written: list[str] = []
                for directory in target_dirs:
                    cfg = _upsert_opencode(paths, directory)
                    cfg_str = str(cfg)
                    written.append(cfg_str)
                    if cfg_str not in opencode_configs:
                        opencode_configs.append(cfg_str)
                harness_configs["opencode"] = {"configs": written, "mode": "plugin"}
                configured["opencode"] = {"configs": written, "skill": "dynamic (via OpenCode plugin)"}

            elif agent == "codex":
                cfg = _upsert_codex_toml(paths, info["config"])
                skill = _install_skill(paths, info["skill_dir"], spec.mode)
                harness_configs["codex"] = {"config": str(cfg), "skill": str(skill), "mode": spec.mode}
                configured["codex"] = {"config": str(cfg), "skill": str(skill)}

            elif agent == "dsh":
                skills_written: list[str] = []
                primary = _install_skill(paths, info["skill_dir"], spec.mode)
                skills_written.append(str(primary))
                dsh_cfg_dir = base / ".config" / "dsh"
                if dsh_cfg_dir.exists():
                    extra = _install_skill(paths, dsh_cfg_dir / "skills" / "optogram", spec.mode)
                    skills_written.append(str(extra))
                harness_configs["dsh"] = {"skills": skills_written, "mode": spec.mode}
                configured["dsh"] = {"skills": skills_written, "launcher": str(launcher_path(paths))}

            elif spec.mode == "skill+cli":
                skill = _install_skill(paths, info["skill_dir"], spec.mode)
                harness_configs[agent] = {"skill": str(skill), "mode": spec.mode}
                configured[agent] = {"skill": str(skill), "launcher": str(launcher_path(paths))}

            else:
                cfg = _upsert_json_mcp(
                    paths,
                    info["config"],
                    json_key=spec.json_key,
                    include_stdio_type=spec.include_stdio_type,
                )
                record: dict[str, Any] = {"config": str(cfg), "mode": spec.mode, "json_key": spec.json_key}
                summary: dict[str, Any] = {"config": str(cfg)}
                if "skill_dir" in info:
                    skill = _install_skill(paths, info["skill_dir"], spec.mode)
                    record["skill"] = str(skill)
                    summary["skill"] = str(skill)
                harness_configs[agent] = record
                configured[agent] = summary
            # Only retire old skills recorded for this installation, and only
            # after the matching replacement was written successfully.
            previous = (state.get("harnessConfigs") or {}).get(agent) or {}
            current = harness_configs[agent]
            old_skills = [previous.get("skill"), *(previous.get("skills") or [])]
            new_skills = [current.get("skill"), *(current.get("skills") or [])]
            for new_skill in filter(None, new_skills):
                new_path = Path(new_skill)
                old_path = new_path.parent.with_name("vidskim") / new_path.name
                if str(old_path) in old_skills and old_path.is_file():
                    _backup_file(paths, old_path)
                    _remove_skill(old_path)
        except Exception as exc:
            errors[agent] = str(exc)

    state["openCodeConfigs"] = opencode_configs
    state["harnessConfigs"] = harness_configs
    _save_state(paths, state)
    return {
        "root": str(paths.root),
        "configured": configured,
        "errors": errors,
    }


def remove_agents(paths: Paths, agents: list[str] | None = None) -> dict[str, Any]:
    """Remove optogram entries from previously configured harnesses."""
    state = _load_state(paths)
    harness_configs: dict[str, dict[str, Any]] = dict(state.get("harnessConfigs") or {})
    opencode_configs: list[str] = list(state.get("openCodeConfigs") or [])
    targets = [normalize_agent_name(a) for a in agents] if agents else list(harness_configs.keys())
    if not agents and opencode_configs and "opencode" not in targets:
        targets.append("opencode")

    removed: dict[str, Any] = {}
    errors: dict[str, str] = {}

    for agent in targets:
        record = harness_configs.get(agent) or {}
        try:
            if agent == "opencode":
                paths_to_clean = list(dict.fromkeys([*(record.get("configs") or []), *opencode_configs]))
                cleaned = [p for p in paths_to_clean if _remove_opencode(paths, Path(p))]
                opencode_configs = [p for p in opencode_configs if p not in paths_to_clean]
                harness_configs.pop("opencode", None)
                removed["opencode"] = {"configs_cleaned": cleaned}
            elif agent == "codex":
                cfg_changed = bool(record.get("config")) and _remove_codex_toml(paths, Path(record["config"]))
                skill_removed = bool(record.get("skill")) and _remove_skill(Path(record["skill"]))
                harness_configs.pop("codex", None)
                removed["codex"] = {"config_cleaned": cfg_changed, "skill_removed": skill_removed}
            elif agent == "dsh":
                skills_removed = [s for s in (record.get("skills") or []) if _remove_skill(Path(s))]
                harness_configs.pop("dsh", None)
                removed["dsh"] = {"skills_removed": skills_removed}
            else:
                json_key = record.get("json_key") or (
                    AGENT_SPECS[agent].json_key if agent in AGENT_SPECS else "mcpServers"
                )
                cfg_changed = bool(record.get("config")) and _remove_json_mcp(
                    paths, Path(record["config"]), json_key=json_key
                )
                skill_removed = bool(record.get("skill")) and _remove_skill(Path(record["skill"]))
                harness_configs.pop(agent, None)
                removed[agent] = {"config_cleaned": cfg_changed, "skill_removed": skill_removed}
        except Exception as exc:
            errors[agent] = str(exc)

    state["openCodeConfigs"] = opencode_configs
    state["harnessConfigs"] = harness_configs
    _save_state(paths, state)
    return {"root": str(paths.root), "removed": removed, "errors": errors}


def sync_configured_agents(
    paths: Paths,
    *,
    home: Path | None = None,
) -> dict[str, Any]:
    """Re-apply configuration & updated skills for all harnesses recorded in install-state.json."""
    state = _load_state(paths)
    existing = configured_agents(state)
    if not existing:
        return {"root": str(paths.root), "synced": {}, "errors": {}, "skipped": True}

    result = configure_agents(paths, existing, home=home)
    # Also refresh any extra project-level OpenCode configs recorded previously.
    base = _real_home(home)
    global_oc = str(base / ".config" / "opencode" / "opencode.json")
    refreshed_projects: list[str] = []
    for cfg in list(state.get("openCodeConfigs") or []):
        if not isinstance(cfg, str) or cfg == global_oc:
            continue
        cfg_path = Path(cfg)
        if cfg_path.parent.is_dir():
            try:
                _upsert_opencode(paths, cfg_path.parent)
                refreshed_projects.append(cfg)
            except Exception as exc:
                result["errors"][f"opencode:{cfg}"] = str(exc)
    if refreshed_projects and "opencode" in result["configured"]:
        configs = list(result["configured"]["opencode"].get("configs") or [])
        for cfg in refreshed_projects:
            if cfg not in configs:
                configs.append(cfg)
        result["configured"]["opencode"]["configs"] = configs
    return {
        "root": str(paths.root),
        "synced": result["configured"],
        "errors": result["errors"],
    }


def prompt_agent_selection(
    detected: dict[str, dict[str, Any]],
    *,
    preselected: set[str] | None = None,
) -> list[str] | None:
    """Interactive TUI multi-select for harnesses (detected sorted first)."""
    from . import tui

    ordered = sorted(SUPPORTED_AGENTS, key=lambda name: (not detected[name]["detected"], SUPPORTED_AGENTS.index(name)))
    choices = [
        tui.Choice(
            value=name,
            label=f"{detected[name]['label']:<18} ({detected[name]['mode']:<9})",
            badge="detected" if detected[name]["detected"] else "not found",
            hint=detected[name]["summary"],
        )
        for name in ordered
    ]
    if preselected is not None:
        default_selected = {name for name in ordered if name in preselected}
    else:
        default_selected = {name for name in ordered if detected[name]["detected"]}
    return tui.multi_select("Select AI harnesses to configure", choices, default_selected=default_selected)


def _apply_profile_and_whisper(
    paths: Paths,
    *,
    profile: str,
    whisper_model: str,
    rebuild_runtime: bool = False,
    download_whisper: bool = True,
) -> dict[str, Any]:
    """Reconcile runtime profile, install-state.json, and Whisper model cache."""
    effective_whisper = "none" if profile == "core" else whisper_model
    runtime_sync = sync_runtime_profile(paths, profile, rebuild=rebuild_runtime)
    state = _load_state(paths)
    state["profile"] = profile
    state["whisperModel"] = effective_whisper
    _save_state(paths, state)

    out: dict[str, Any] = {
        "profile": profile,
        "whisper_model": effective_whisper,
        "runtime_sync": runtime_sync,
    }
    if download_whisper and effective_whisper != "none" and not paths.whisper_model_cached(effective_whisper):
        from .dependencies import ensure_whisper_model

        out["whisper_download"] = ensure_whisper_model(paths, effective_whisper)
    return out


def reconfigure_installation(
    paths: Paths,
    *,
    agents: list[str] | None = None,
    profile: str | None = None,
    whisper_model: str | None = None,
    home: Path | None = None,
    opencode_project: Path | None = None,
    rebuild_runtime: bool = False,
    skip_doctor: bool = False,
    sync_existing: bool = True,
) -> dict[str, Any]:
    """Non-interactive stateful reconfiguration of profile, Whisper model, and harnesses."""
    state = _load_state(paths)
    target_profile = profile if profile in {"core", "full"} else effective_profile(state, default="full")
    target_whisper = (
        whisper_model
        if whisper_model in {"small", "large-v3", "none"}
        else effective_whisper_model(state, profile=target_profile)
    )
    if target_profile == "core":
        target_whisper = "none"

    result: dict[str, Any] = {"root": str(paths.root)}
    if agents is not None:
        harness_res = configure_agents(paths, agents, home=home, opencode_project=opencode_project)
        result["configured"] = harness_res["configured"]
        result["errors"] = harness_res["errors"]
    elif sync_existing:
        sync_res = sync_configured_agents(paths, home=home)
        result["synced"] = sync_res["synced"]
        result["errors"] = sync_res["errors"]
    else:
        result["errors"] = {}

    runtime_res = _apply_profile_and_whisper(
        paths,
        profile=target_profile,
        whisper_model=target_whisper,
        rebuild_runtime=rebuild_runtime,
        download_whisper=not skip_doctor,
    )
    result.update(runtime_res)
    return result


def run_interactive_wizard(
    paths: Paths,
    *,
    home: Path | None = None,
    preview: bool = False,
    profile: str | None = None,
    whisper_model: str | None = None,
    opencode_project: Path | None = None,
    rebuild_runtime: bool = False,
    reconcile_removals: bool = False,
) -> dict[str, Any]:
    """Full Clack/browse-style interactive setup & download-preview wizard."""
    from ..paths import executable_name
    from . import tui

    existing_state = _load_state(paths) if has_state(paths) else {}
    existing_agents = set(configured_agents(existing_state))
    initial_profile = profile if profile in {"core", "full"} else effective_profile(existing_state, default="full")
    initial_whisper = (
        whisper_model
        if whisper_model in {"small", "large-v3", "none"}
        else effective_whisper_model(existing_state, profile=initial_profile)
    )

    mode_label = f"v{__version__} · preview (no changes)" if preview else f"v{__version__}"
    tui.banner("optogram setup", mode_label)

    detected = detect_agents(home)
    preselected = existing_agents if existing_agents else None
    selected_agents = prompt_agent_selection(detected, preselected=preselected)
    if selected_agents is None:
        tui.outro("Cancelled — no changes made.", ok=False)
        return {"cancelled": True, "preview": preview, "root": str(paths.root)}

    bin_dir = paths.root / "bin"
    has_uv = bool(shutil.which("uv") or (paths.runtime / "uv").exists())
    has_python = paths.venv_python.exists()
    has_ffmpeg = (bin_dir / executable_name("ffmpeg")).exists()
    has_ytdlp = (bin_dir / executable_name("yt-dlp")).exists()

    def _build_manifest(model_choice: str) -> dict[str, Any]:
        prof = "core" if model_choice == "none" else "full"
        return tui.download_manifest(
            prof,
            whisper_model=model_choice,
            has_uv=has_uv,
            has_python=has_python,
            has_ffmpeg=has_ffmpeg,
            has_ytdlp=has_ytdlp,
            has_whisper_model=paths.whisper_model_cached(model_choice),
        )

    chosen_whisper = "none" if initial_profile == "core" else initial_whisper
    whisper_choices = [
        tui.Choice(
            value="small",
            label="small  (Recommended)",
            badge="~460 MB",
            hint="Default local Whisper ASR — fast, accurate Chinese/English on CPU & GPU",
        ),
        tui.Choice(
            value="large-v3",
            label="large-v3",
            badge="~3.0 GB",
            hint="Highest accuracy — best with NVIDIA CUDA GPU (mutually exclusive with small)",
        ),
        tui.Choice(
            value="none",
            label="Skip Whisper",
            badge="0 MB",
            hint="Subtitles, RapidOCR, frames & MCP only (smaller core footprint)",
        ),
    ]
    default_whisper_idx = {"small": 0, "large-v3": 1, "none": 2}.get(chosen_whisper, 0)
    selected_whisper = tui.select_one(
        "Select local Whisper model (mutually exclusive)",
        whisper_choices,
        default_index=default_whisper_idx,
        preview_fn=lambda choice: tui.format_download_lines(_build_manifest(choice)),
    )
    if selected_whisper is None:
        tui.outro("Cancelled — no changes made.", ok=False)
        return {"cancelled": True, "preview": preview, "root": str(paths.root)}
    chosen_whisper = selected_whisper
    chosen_profile = "core" if chosen_whisper == "none" else "full"
    manifest = _build_manifest(chosen_whisper)

    deselected_agents = sorted(existing_agents - set(selected_agents)) if reconcile_removals else []
    if selected_agents:
        planned_lines = [
            f"• {AGENT_SPECS[a].label:<18} ({AGENT_SPECS[a].mode}) — {AGENT_SPECS[a].summary}"
            for a in selected_agents
        ]
    else:
        planned_lines = ["• No harnesses selected — will print manual MCP/CLI snippets only."]
    if deselected_agents:
        planned_lines.append(f"• Will remove previously configured harness(es): {', '.join(deselected_agents)}")
    planned_lines.append(
        f"• Estimated upfront download: ~{manifest['total_upfront_mb']} MB "
        f"(profile: {chosen_profile}, whisper: {chosen_whisper})"
    )
    tui.note(f"Target root: {paths.root}", planned_lines)

    if preview:
        proceed = tui.confirm("Simulate applying this plan? (preview only — 0 files modified)", default=True)
        if not proceed:
            tui.outro("Preview cancelled — 0 files modified, 0 bytes downloaded.", ok=False)
            return {"cancelled": True, "preview": True, "root": str(paths.root)}
        completed = tui.simulate_download_progress(manifest, seconds_per_item=5.0)
        if not completed:
            tui.outro("Preview interrupted — 0 files modified, 0 bytes downloaded.", ok=False)
            return {"cancelled": True, "preview": True, "root": str(paths.root)}
        tui.outro(
            f"Preview complete — would configure {len(selected_agents)} harness(es), "
            f"Whisper={chosen_whisper}, ~{manifest['total_upfront_mb']} MB upfront. (0 files modified)",
            ok=True,
        )
        return {
            "preview": True,
            "root": str(paths.root),
            "profile": chosen_profile,
            "whisper_model": chosen_whisper,
            "selected_agents": selected_agents,
            "downloads": manifest,
            "files_modified": 0,
        }

    if not selected_agents and not deselected_agents:
        tui.outro("No harnesses selected — printing manual snippets.", ok=True)
        return {
            "root": str(paths.root),
            "profile": chosen_profile,
            "whisper_model": chosen_whisper,
            "configured": {},
            "snippets": print_manual_snippets(paths),
        }

    if not tui.confirm(f"Write configuration for {len(selected_agents)} harness(es)?", default=True):
        tui.outro("Cancelled — no files modified.", ok=False)
        return {"cancelled": True, "root": str(paths.root)}

    result: dict[str, Any] = {"root": str(paths.root), "configured": {}, "errors": {}}
    if selected_agents:
        result = configure_agents(paths, selected_agents, home=home, opencode_project=opencode_project)
    if deselected_agents:
        rem = remove_agents(paths, deselected_agents)
        result["removed"] = rem["removed"]
        result["errors"].update(rem["errors"])

    runtime_res = _apply_profile_and_whisper(
        paths,
        profile=chosen_profile,
        whisper_model=chosen_whisper,
        rebuild_runtime=rebuild_runtime,
        download_whisper=True,
    )
    result.update(runtime_res)

    ok_count = len(result["configured"])
    err_count = len(result["errors"])
    tui.outro(
        f"Configured {ok_count} harness(es) · Whisper: {chosen_whisper}"
        + (f" ({err_count} error(s))" if err_count else " — ready to use!"),
        ok=err_count == 0,
    )
    return result
