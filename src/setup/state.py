"""Single source of truth for portable install-state.json metadata."""

from __future__ import annotations

import datetime
import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

from .. import __version__
from ..paths import Paths
from .agents import GITHUB_REPO

STATE_VERSION = 2
_VALID_PROFILES = {"core", "full"}
_VALID_WHISPER = {"small", "large-v3", "none"}
_GITHUB_REMOTE_RE = re.compile(
    r"(?:github\.com[:/])([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$"
)


def now_iso() -> str:
    return datetime.datetime.now().astimezone().isoformat()


def state_path(paths: Paths) -> Path:
    return paths.root / "install-state.json"


def _atomic_write_json(target: Path, data: dict[str, Any]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f"{target.name}.optogram.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, target)


def default_state(paths: Paths) -> dict[str, Any]:
    return {
        "version": STATE_VERSION,
        "root": str(paths.root),
        "profile": "full",
        "whisperModel": "small",
        "appVersion": __version__,
        "openCodeConfigs": [],
        "harnessConfigs": {},
    }


def load_state(paths: Paths) -> dict[str, Any]:
    """Load install-state.json with backwards-compatible defaults for v1/v2."""
    path = state_path(paths)
    if not path.exists():
        return default_state(paths)
    try:
        raw = path.read_text(encoding="utf-8-sig").strip()
        data = json.loads(raw) if raw else {}
        if not isinstance(data, dict):
            return default_state(paths)
    except Exception:
        return default_state(paths)
    data.setdefault("version", STATE_VERSION)
    data.setdefault("root", str(paths.root))
    data.setdefault("openCodeConfigs", [])
    data.setdefault("harnessConfigs", {})
    return data


def has_state(paths: Paths) -> bool:
    return state_path(paths).exists()


def save_state(paths: Paths, state: dict[str, Any]) -> None:
    payload = dict(state)
    payload["version"] = max(int(payload.get("version") or 1), STATE_VERSION)
    payload["root"] = str(paths.root)
    payload.setdefault("openCodeConfigs", [])
    payload.setdefault("harnessConfigs", {})
    payload["appVersion"] = __version__
    payload["updatedAt"] = now_iso()
    _atomic_write_json(state_path(paths), payload)


def effective_profile(state: dict[str, Any], default: str = "full") -> str:
    raw = str(state.get("profile") or "").strip().lower()
    return raw if raw in _VALID_PROFILES else default


def effective_whisper_model(state: dict[str, Any], profile: str | None = None) -> str:
    prof = profile if profile in _VALID_PROFILES else effective_profile(state)
    if prof == "core":
        return "none"
    raw = str(state.get("whisperModel") or "").strip().lower()
    if raw in _VALID_WHISPER:
        return raw
    return "small"


def configured_agents(state: dict[str, Any]) -> list[str]:
    """Return all harness names currently recorded in install-state.json."""
    harness_configs = state.get("harnessConfigs")
    names: list[str] = []
    if isinstance(harness_configs, dict):
        for key in harness_configs:
            if isinstance(key, str) and key not in names:
                names.append(key)
    open_code_configs = state.get("openCodeConfigs")
    if isinstance(open_code_configs, list) and open_code_configs and "opencode" not in names:
        names.append("opencode")
    return names


def install_source(state: dict[str, Any], fallback_repo: str = GITHUB_REPO) -> dict[str, Any]:
    """Return normalized install source metadata from install-state.json."""
    raw = state.get("source")
    if isinstance(raw, dict):
        src_type = str(raw.get("type") or "").strip().lower()
        repo = str(raw.get("repo") or fallback_repo)
        renamed_repo = repo.casefold() == "nand71/vidskim"
        if renamed_repo:
            repo = GITHUB_REPO
        if src_type == "local" and raw.get("localPath"):
            return {
                "type": "local",
                "localPath": str(raw["localPath"]),
                "repo": repo,
                "ref": raw.get("ref"),
                "commit": raw.get("commit"),
            }
        if src_type == "github" or raw.get("repo"):
            return {
                "type": "github",
                "repo": repo,
                "ref": "main" if renamed_repo else (raw.get("ref") or "main"),
                "commit": raw.get("commit"),
            }
    return {
        "type": "github",
        "repo": fallback_repo,
        "ref": "main",
        "commit": None,
    }


def detect_local_git_info(source_dir: Path) -> dict[str, str | None]:
    """Best-effort git metadata (commit, branch, github repo) for a local checkout."""
    info: dict[str, str | None] = {"commit": None, "branch": None, "repo": None}
    if not (source_dir / ".git").exists():
        return info
    try:
        commit = subprocess.run(
            ["git", "-C", str(source_dir), "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if commit.returncode == 0 and commit.stdout.strip():
            info["commit"] = commit.stdout.strip()
        branch = subprocess.run(
            ["git", "-C", str(source_dir), "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if branch.returncode == 0 and branch.stdout.strip():
            info["branch"] = branch.stdout.strip()
        remote = subprocess.run(
            ["git", "-C", str(source_dir), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if remote.returncode == 0 and remote.stdout.strip():
            match = _GITHUB_REMOTE_RE.search(remote.stdout.strip())
            if match:
                info["repo"] = match.group(1)
    except Exception:
        pass
    return info
