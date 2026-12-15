"""Config file IO (JSON/TOML/OpenCode/Skill install & removal) for optogram."""

from __future__ import annotations

import json
import os
import re
import shutil
import tomllib
import uuid
from pathlib import Path
from typing import Any

from ..paths import Paths
from .agents import _render_skill_for_harness, launcher_path


def _backup_file(paths: Paths, target: Path) -> Path | None:
    if not target.exists():
        return None
    backups = paths.root / "backups"
    backups.mkdir(parents=True, exist_ok=True)
    backup = backups / f"{target.name}-{uuid.uuid4().hex[:8]}.bak"
    shutil.copy2(target, backup)
    return backup


def _atomic_write(target: Path, text: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f"{target.name}.optogram.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, target)


def _read_json(target: Path) -> dict[str, Any]:
    if not target.exists():
        return {}
    raw = target.read_text(encoding="utf-8-sig").strip()
    if not raw:
        return {}
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {target}")
    return data


def _write_json(paths: Paths, target: Path, data: dict[str, Any]) -> None:
    _backup_file(paths, target)
    _atomic_write(target, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def _mcp_server_entry(paths: Paths, *, include_stdio_type: bool = False) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "command": str(launcher_path(paths)),
        "args": ["serve"],
    }
    if include_stdio_type:
        entry = {"type": "stdio", **entry}
    return entry


def _opencode_plugin_entry(paths: Paths) -> dict[str, Any]:
    return {
        "package": str(paths.root / "app" / "integrations" / "opencode"),
        "options": {"root": str(paths.root)},
    }


def _is_legacy_server(paths: Paths, entry: Any) -> bool:
    launcher = launcher_path(paths)
    old_launcher = launcher.with_name("vidskim.cmd" if launcher.suffix == ".cmd" else "vidskim")
    command = entry.get("command") if isinstance(entry, dict) else None
    return isinstance(command, str) and Path(command) == old_launcher


def _upsert_opencode(paths: Paths, config_dir: Path) -> Path:
    jsonc = config_dir / "opencode.jsonc"
    config_path = config_dir / "opencode.json"
    if jsonc.exists() and not config_path.exists():
        raise ValueError(
            f"{jsonc} requires manual integration; run `optogram setup --agent none` for the snippet."
        )
    data = _read_json(config_path) if config_path.exists() else {"$schema": "https://opencode.ai/config.json"}
    plugins = data.get("plugins")
    if not isinstance(plugins, list):
        plugins = []
    entry = _opencode_plugin_entry(paths)
    root_str = str(paths.root)
    plugin_pkg = entry["package"]
    filtered = [
        item
        for item in plugins
        if not (
            isinstance(item, dict)
            and (
                item.get("package") == plugin_pkg
                or (isinstance(item.get("options"), dict) and item["options"].get("root") == root_str)
            )
        )
    ]
    filtered.append(entry)
    data["plugins"] = filtered
    _write_json(paths, config_path, data)
    return config_path


def _remove_opencode(paths: Paths, config_path: Path) -> bool:
    if not config_path.exists():
        return False
    data = _read_json(config_path)
    plugins = data.get("plugins")
    if not isinstance(plugins, list):
        return False
    root_str = str(paths.root)
    plugin_pkg = str(paths.root / "app" / "integrations" / "opencode")
    new_plugins = [
        item
        for item in plugins
        if not (
            isinstance(item, dict)
            and (
                item.get("package") == plugin_pkg
                or (isinstance(item.get("options"), dict) and item["options"].get("root") == root_str)
            )
        )
    ]
    if len(new_plugins) == len(plugins):
        return False
    data["plugins"] = new_plugins
    _write_json(paths, config_path, data)
    return True


def _upsert_json_mcp(
    paths: Paths,
    config_path: Path,
    *,
    json_key: str = "mcpServers",
    include_stdio_type: bool = False,
) -> Path:
    data = _read_json(config_path) if config_path.exists() else {}
    servers = data.get(json_key)
    if not isinstance(servers, dict):
        servers = {}
    if _is_legacy_server(paths, servers.get("vidskim")):
        del servers["vidskim"]
    servers["optogram"] = _mcp_server_entry(paths, include_stdio_type=include_stdio_type)
    data[json_key] = servers
    _write_json(paths, config_path, data)
    return config_path


def _remove_json_mcp(paths: Paths, config_path: Path, *, json_key: str = "mcpServers") -> bool:
    if not config_path.exists():
        return False
    data = _read_json(config_path)
    servers = data.get(json_key)
    if not isinstance(servers, dict) or "optogram" not in servers:
        return False
    del servers["optogram"]
    data[json_key] = servers
    _write_json(paths, config_path, data)
    return True


_CODEX_SECTION_RE = re.compile(
    r"(?ms)^\[mcp_servers\.optogram\]\r?\n(?:(?!^\[).*\r?\n?)*"
)
_LEGACY_CODEX_SECTION_RE = re.compile(
    r"(?ms)^\[mcp_servers\.vidskim\]\r?\n(?:(?!^\[).*\r?\n?)*"
)


def _toml_quote(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _upsert_codex_toml(paths: Paths, config_path: Path) -> Path:
    existing = config_path.read_text(encoding="utf-8-sig") if config_path.exists() else ""
    legacy = _LEGACY_CODEX_SECTION_RE.search(existing)
    if legacy:
        try:
            entry = tomllib.loads(legacy[0])["mcp_servers"]["vidskim"]
        except (tomllib.TOMLDecodeError, KeyError):
            entry = None
        if _is_legacy_server(paths, entry):
            existing = existing[:legacy.start()] + existing[legacy.end():]
    cleaned = _CODEX_SECTION_RE.sub("", existing).rstrip()
    section = (
        "[mcp_servers.optogram]\n"
        f"command = {_toml_quote(str(launcher_path(paths)))}\n"
        'args = ["serve"]\n'
    )
    updated = f"{cleaned}\n\n{section}" if cleaned else section
    _backup_file(paths, config_path)
    _atomic_write(config_path, updated)
    return config_path


def _remove_codex_toml(paths: Paths, config_path: Path) -> bool:
    if not config_path.exists():
        return False
    existing = config_path.read_text(encoding="utf-8-sig")
    if not _CODEX_SECTION_RE.search(existing):
        return False
    cleaned = _CODEX_SECTION_RE.sub("", existing).strip()
    _backup_file(paths, config_path)
    _atomic_write(config_path, (cleaned + "\n") if cleaned else "")
    return True


def _install_skill(paths: Paths, skill_dir: Path, mode: str) -> Path:
    skill_dir.mkdir(parents=True, exist_ok=True)
    skill_file = skill_dir / "SKILL.md"
    _atomic_write(skill_file, _render_skill_for_harness(paths, mode))
    return skill_file


def _remove_skill(skill_file: Path) -> bool:
    if not skill_file.exists():
        return False
    skill_file.unlink()
    parent = skill_file.parent
    try:
        if parent.exists() and not any(parent.iterdir()):
            parent.rmdir()
    except OSError:
        pass
    return True
