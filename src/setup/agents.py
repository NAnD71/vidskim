"""Harness registry, path layouts, skill rendering, and detection for optogram."""

from __future__ import annotations

import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..paths import Paths

GITHUB_REPO = "NAnD71/optogram"
SUPPORTED_AGENTS = (
    "opencode",
    "claude",
    "codex",
    "cursor",
    "vscode",
    "claude-desktop",
    "windsurf",
    "cline",
    "gemini",
    "copilot",
    "kimi",
    "junie",
    "trae",
    "codebuddy",
    "workbuddy",
    "omp",
    "pi",
    "dsh",
)

AGENT_ALIASES: dict[str, str] = {
    "oh-my-pi": "omp",
    "ohmypi": "omp",
}


def normalize_agent_name(name: str) -> str:
    key = name.strip().lower()
    return AGENT_ALIASES.get(key, key)


@dataclass(frozen=True)
class AgentSpec:
    name: str
    label: str
    mode: str  # "plugin" | "mcp+skill" | "mcp" | "skill+cli"
    summary: str
    json_key: str = "mcpServers"  # "mcpServers" or "servers" (VS Code)
    include_stdio_type: bool = False  # VS Code mcp.json expects {"type": "stdio", ...}


AGENT_SPECS: dict[str, AgentSpec] = {
    "opencode": AgentSpec(
        name="opencode",
        label="OpenCode",
        mode="plugin",
        summary="First-class plugin (pooled MCP + dynamic skill + session lifecycle)",
    ),
    "claude": AgentSpec(
        name="claude",
        label="Claude Code",
        mode="mcp+skill",
        summary="Stdio MCP (~/.claude.json) + skill (~/.claude/skills/optogram)",
    ),
    "codex": AgentSpec(
        name="codex",
        label="Codex CLI",
        mode="mcp+skill",
        summary="Stdio MCP (~/.codex/config.toml) + skill (~/.codex/skills/optogram)",
    ),
    "cursor": AgentSpec(
        name="cursor",
        label="Cursor",
        mode="mcp+skill",
        summary="Stdio MCP (~/.cursor/mcp.json) + skill (~/.cursor/skills/optogram)",
    ),
    "vscode": AgentSpec(
        name="vscode",
        label="VS Code",
        mode="mcp",
        summary="Stdio MCP (Code/User/mcp.json)",
        json_key="servers",
        include_stdio_type=True,
    ),
    "claude-desktop": AgentSpec(
        name="claude-desktop",
        label="Claude Desktop",
        mode="mcp",
        summary="Stdio MCP (Claude/claude_desktop_config.json)",
    ),
    "windsurf": AgentSpec(
        name="windsurf",
        label="Windsurf",
        mode="mcp+skill",
        summary="Stdio MCP (~/.codeium/windsurf/mcp_config.json) + skill",
    ),
    "cline": AgentSpec(
        name="cline",
        label="Cline",
        mode="mcp",
        summary="Stdio MCP (~/.cline/data/settings/cline_mcp_settings.json)",
    ),
    "gemini": AgentSpec(
        name="gemini",
        label="Gemini CLI",
        mode="mcp+skill",
        summary="Stdio MCP (~/.gemini/settings.json) + skill",
    ),
    "copilot": AgentSpec(
        name="copilot",
        label="GitHub Copilot",
        mode="mcp",
        summary="Stdio MCP (~/.copilot/mcp-config.json)",
    ),
    "kimi": AgentSpec(
        name="kimi",
        label="Kimi CLI",
        mode="mcp",
        summary="Stdio MCP (~/.kimi/mcp.json)",
    ),
    "junie": AgentSpec(
        name="junie",
        label="JetBrains Junie",
        mode="mcp",
        summary="Stdio MCP (~/.junie/mcp/mcp.json)",
    ),
    "trae": AgentSpec(
        name="trae",
        label="Trae / Trae CN",
        mode="mcp",
        summary="Stdio MCP (Trae/User/mcp.json)",
    ),
    "codebuddy": AgentSpec(
        name="codebuddy",
        label="CodeBuddy",
        mode="mcp",
        summary="Stdio MCP (~/.codebuddy/.mcp.json)",
    ),
    "workbuddy": AgentSpec(
        name="workbuddy",
        label="WorkBuddy",
        mode="mcp",
        summary="Stdio MCP (~/.workbuddy/mcp.json)",
    ),
    "omp": AgentSpec(
        name="omp",
        label="Oh My Pi (omp)",
        mode="mcp+skill",
        summary="Stdio MCP (~/.omp/agent/mcp.json) + skill (~/.omp/agent/skills/optogram)",
        json_key="mcpServers",
        include_stdio_type=True,
    ),
    "pi": AgentSpec(
        name="pi",
        label="pi",
        mode="skill+cli",
        summary="Skill + direct CLI (~/.pi/agent/skills/optogram)",
    ),
    "dsh": AgentSpec(
        name="dsh",
        label="dsh / Agent Skills",
        mode="skill+cli",
        summary="Skill + direct CLI (~/.agents/skills/optogram)",
    ),
}


def launcher_path(paths: Paths) -> Path:
    return paths.root / ("optogram.cmd" if sys.platform == "win32" else "optogram")


def _real_home(home: Path | None = None) -> Path:
    if home is not None:
        return home.expanduser().resolve()
    env_home = os.environ.get("OPTOGRAM_REAL_HOME")
    if env_home:
        return Path(env_home).expanduser().resolve()
    if sys.platform == "win32":
        userprofile = os.environ.get("USERPROFILE")
        if userprofile:
            return Path(userprofile).resolve()
    return Path.home().resolve()


def _app_config_dir(base: Path, app_name: str) -> Path:
    if sys.platform == "win32":
        return base / "AppData" / "Roaming" / app_name
    if sys.platform == "darwin":
        return base / "Library" / "Application Support" / app_name
    return base / ".config" / app_name


def _trae_user_dir(base: Path) -> Path:
    cn = _app_config_dir(base, "Trae CN") / "User"
    intl = _app_config_dir(base, "Trae") / "User"
    if cn.parent.exists():
        return cn
    return intl


def _agent_layout(base: Path) -> dict[str, dict[str, Any]]:
    """Return platform-aware config, skill, detection paths, and binary for every harness."""
    vscode_user = _app_config_dir(base, "Code") / "User"
    claude_desktop_dir = _app_config_dir(base, "Claude")
    trae_user = _trae_user_dir(base)
    return {
        "opencode": {
            "detect_paths": [base / ".config" / "opencode"],
            "binary": "opencode",
            "config": base / ".config" / "opencode" / "opencode.json",
        },
        "claude": {
            "detect_paths": [base / ".claude", base / ".claude.json"],
            "binary": "claude",
            "config": base / ".claude.json",
            "skill_dir": base / ".claude" / "skills" / "optogram",
        },
        "codex": {
            "detect_paths": [base / ".codex"],
            "binary": "codex",
            "config": base / ".codex" / "config.toml",
            "skill_dir": base / ".codex" / "skills" / "optogram",
        },
        "cursor": {
            "detect_paths": [base / ".cursor"],
            "binary": "cursor",
            "config": base / ".cursor" / "mcp.json",
            "skill_dir": base / ".cursor" / "skills" / "optogram",
        },
        "vscode": {
            "detect_paths": [vscode_user],
            "binary": "code",
            "config": vscode_user / "mcp.json",
        },
        "claude-desktop": {
            "detect_paths": [claude_desktop_dir],
            "binary": None,
            "config": claude_desktop_dir / "claude_desktop_config.json",
        },
        "windsurf": {
            "detect_paths": [base / ".codeium" / "windsurf"],
            "binary": "windsurf",
            "config": base / ".codeium" / "windsurf" / "mcp_config.json",
            "skill_dir": base / ".codeium" / "windsurf" / "skills" / "optogram",
        },
        "cline": {
            "detect_paths": [base / ".cline"],
            "binary": None,
            "config": base / ".cline" / "data" / "settings" / "cline_mcp_settings.json",
        },
        "gemini": {
            "detect_paths": [base / ".gemini"],
            "binary": "gemini",
            "config": base / ".gemini" / "settings.json",
            "skill_dir": base / ".gemini" / "skills" / "optogram",
        },
        "copilot": {
            "detect_paths": [base / ".copilot"],
            "binary": None,
            "config": base / ".copilot" / "mcp-config.json",
        },
        "kimi": {
            "detect_paths": [base / ".kimi"],
            "binary": "kimi",
            "config": base / ".kimi" / "mcp.json",
        },
        "junie": {
            "detect_paths": [base / ".junie"],
            "binary": None,
            "config": base / ".junie" / "mcp" / "mcp.json",
        },
        "trae": {
            "detect_paths": [_app_config_dir(base, "Trae CN"), _app_config_dir(base, "Trae")],
            "binary": None,
            "config": trae_user / "mcp.json",
        },
        "codebuddy": {
            "detect_paths": [base / ".codebuddy"],
            "binary": None,
            "config": base / ".codebuddy" / ".mcp.json",
        },
        "workbuddy": {
            "detect_paths": [base / ".workbuddy"],
            "binary": None,
            "config": base / ".workbuddy" / "mcp.json",
        },
        "omp": {
            "detect_paths": [base / ".omp"],
            "binary": "omp",
            "config": base / ".omp" / "agent" / "mcp.json",
            "skill_dir": base / ".omp" / "agent" / "skills" / "optogram",
        },
        "pi": {
            "detect_paths": [base / ".pi"],
            "binary": "pi",
            "skill_dir": base / ".pi" / "agent" / "skills" / "optogram",
        },
        "dsh": {
            "detect_paths": [base / ".config" / "dsh", base / ".dsh", base / ".agents"],
            "binary": "dsh",
            "skill_dir": base / ".agents" / "skills" / "optogram",
        },
    }


def _skill_source(paths: Paths) -> Path:
    installed = paths.root / "app" / "skills" / "optogram" / "SKILL.md"
    if installed.exists():
        return installed
    repo_fallback = Path(__file__).resolve().parents[2] / "skills" / "optogram" / "SKILL.md"
    if repo_fallback.exists():
        return repo_fallback
    raise FileNotFoundError(f"Could not locate SKILL.md under {installed} or {repo_fallback}")


def _render_skill_for_harness(paths: Paths, mode: str) -> str:
    content = _skill_source(paths).read_text(encoding="utf-8").rstrip() + "\n"
    if mode != "skill+cli":
        return content
    cmd = str(launcher_path(paths))
    footer = (
        "\n## Direct CLI usage (no MCP required)\n\n"
        f"Run the portable CLI directly via `{cmd}`:\n\n"
        "```bash\n"
        f'"{cmd}" search "<query>" --goal "<goal>"\n'
        f'"{cmd}" plan <VIDEO_ID_OR_URL> --goal "<goal>"\n'
        f'"{cmd}" read <VIDEO_ID_OR_URL> --kind visual --start 120 --end 160\n'
        f'"{cmd}" ask <VIDEO_ID_OR_URL> "<question>"\n'
        "```\n"
    )
    return content + footer


def detect_agents(home: Path | None = None) -> dict[str, dict[str, Any]]:
    """Detect which supported harnesses are present on this machine."""
    base = _real_home(home)
    layout = _agent_layout(base)
    report: dict[str, dict[str, Any]] = {}
    for name in SUPPORTED_AGENTS:
        spec = AGENT_SPECS[name]
        info = layout[name]
        found_paths = [str(p) for p in info["detect_paths"] if p.exists()]
        binary = info.get("binary")
        found_bin = shutil.which(binary) if binary else None
        report[name] = {
            "name": spec.name,
            "label": spec.label,
            "mode": spec.mode,
            "summary": spec.summary,
            "detected": bool(found_paths or found_bin),
            "paths": found_paths,
            "binary": found_bin,
        }
    return report
