"""User-side update and runtime profile reconciliation for portable optogram."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from .. import __version__
from ..paths import Paths
from .agents import GITHUB_REPO
from .state import (
    detect_local_git_info,
    effective_profile,
    effective_whisper_model,
    install_source,
    load_state,
    save_state,
)

_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def find_uv(paths: Paths) -> Path | None:
    """Locate portable uv inside <root>/runtime/uv or fall back to PATH."""
    uv_name = "uv.exe" if os.name == "nt" else "uv"
    uv_root = paths.runtime / "uv"
    if uv_root.exists():
        for candidate in uv_root.rglob(uv_name):
            if candidate.is_file():
                return candidate
    system_uv = shutil.which("uv")
    return Path(system_uv) if system_uv else None


def sync_runtime_profile(
    paths: Paths,
    profile: str,
    *,
    rebuild: bool = False,
) -> dict[str, Any]:
    """Reconcile the portable venv packages with the requested profile ('core' | 'full')."""
    if profile not in {"core", "full"}:
        raise ValueError(f"Unsupported profile '{profile}'. Choose 'core' or 'full'.")

    state = load_state(paths)
    previous_profile = effective_profile(state, default="full")
    app_pyproject = paths.app / "pyproject.toml"
    if not app_pyproject.exists() or not paths.venv_python.exists():
        return {
            "status": "skipped",
            "reason": "portable_runtime_not_present",
            "previous_profile": previous_profile,
            "profile": profile,
        }

    uv = find_uv(paths)
    if uv is None:
        return {
            "status": "skipped",
            "reason": "uv_not_found",
            "previous_profile": previous_profile,
            "profile": profile,
        }

    if previous_profile == profile and not rebuild:
        return {
            "status": "unchanged",
            "previous_profile": previous_profile,
            "profile": profile,
        }

    env = os.environ.copy()
    env.setdefault("UV_CACHE_DIR", str(paths.cache / "uv"))
    env.setdefault("UV_PYTHON_INSTALL_DIR", str(paths.runtime / "python"))
    env.setdefault("UV_PYTHON_BIN_DIR", str(paths.runtime / "python-bin"))
    env.setdefault("PIP_CACHE_DIR", str(paths.cache / "pip"))
    env.setdefault("PYTHONPYCACHEPREFIX", str(paths.cache / "pyc"))

    venv_dir = paths.runtime / "venv"
    needs_clear = rebuild or (previous_profile == "full" and profile == "core")
    if needs_clear:
        # Clearing the venv removes faster-whisper when downgrading full -> core.
        cmd_venv = [str(uv), "venv", "--clear", "--python", "3.12", str(venv_dir)]
        res = subprocess.run(cmd_venv, env=env, capture_output=True, text=True, check=False)
        if res.returncode != 0:
            return {
                "status": "error",
                "step": "uv_venv",
                "previous_profile": previous_profile,
                "profile": profile,
                "stderr": (res.stderr or res.stdout).strip()[-1000:],
            }

    pkg_spec = f"{paths.app}[{profile}]"
    cmd_pip = [str(uv), "pip", "install", "--python", str(paths.venv_python), pkg_spec]
    res = subprocess.run(cmd_pip, env=env, capture_output=True, text=True, check=False)
    if res.returncode != 0:
        return {
            "status": "error",
            "step": "uv_pip_install",
            "previous_profile": previous_profile,
            "profile": profile,
            "stderr": (res.stderr or res.stdout).strip()[-1000:],
        }

    state["profile"] = profile
    if profile == "core":
        state["whisperModel"] = "none"
    save_state(paths, state)
    return {
        "status": "updated",
        "previous_profile": previous_profile,
        "profile": profile,
        "rebuilt_venv": needs_clear,
    }


def _is_local_source_dir(candidate: Path) -> bool:
    return (
        candidate.is_dir()
        and (candidate / "pyproject.toml").is_file()
        and (candidate / "src" / "cli.py").is_file()
    )


def resolve_update_source(
    paths: Paths,
    *,
    from_source: str | None = None,
    version: str | None = None,
) -> dict[str, Any]:
    """Resolve whether an update should pull from a local checkout or GitHub repo."""
    state = load_state(paths)
    recorded = install_source(state, fallback_repo=GITHUB_REPO)

    if from_source:
        raw = from_source.strip()
        candidate_path = Path(raw).expanduser()
        if candidate_path.exists():
            resolved = candidate_path.resolve()
            if not _is_local_source_dir(resolved):
                raise ValueError(f"Directory does not look like a optogram source checkout: {resolved}")
            git_info = detect_local_git_info(resolved)
            return {
                "type": "local",
                "localPath": str(resolved),
                "repo": git_info.get("repo") or recorded.get("repo") or GITHUB_REPO,
                "ref": git_info.get("branch"),
                "commit": git_info.get("commit"),
            }
        if _REPO_SLUG_RE.match(raw):
            return {
                "type": "github",
                "repo": raw,
                "ref": version or "main",
                "commit": None,
            }
        raise ValueError(
            f"Unsupported --from source '{raw}'. Provide a local optogram directory or GitHub 'owner/repo'."
        )

    if recorded["type"] == "local" and recorded.get("localPath"):
        local_dir = Path(recorded["localPath"])
        if _is_local_source_dir(local_dir):
            git_info = detect_local_git_info(local_dir)
            return {
                "type": "local",
                "localPath": str(local_dir.resolve()),
                "repo": git_info.get("repo") or recorded.get("repo") or GITHUB_REPO,
                "ref": git_info.get("branch") or recorded.get("ref"),
                "commit": git_info.get("commit") or recorded.get("commit"),
            }

    return {
        "type": "github",
        "repo": str(recorded.get("repo") or GITHUB_REPO),
        "ref": version or str(recorded.get("ref") or "main"),
        "commit": None,
    }


def format_upgrade_command(
    paths: Paths | None,
    source: dict[str, Any],
    *,
    profile: str = "full",
    whisper_model: str = "small",
    version: str | None = None,
) -> str:
    """Build a context-preserving upgrade command that keeps root, profile, whisper, and source."""
    root_str = str(paths.root) if paths is not None else ""
    if sys.platform == "win32":
        if source.get("type") == "local" and source.get("localPath"):
            installer = Path(source["localPath"]) / "scripts" / "install.ps1"
            parts = ["pwsh", "-NoProfile", "-File", _ps_quote(str(installer))]
            if root_str:
                parts += ["-Root", _ps_quote(root_str)]
            parts += ["-Profile", profile, "-WhisperModel", whisper_model]
            return " ".join(parts)
        repo = source.get("repo") or GITHUB_REPO
        env_prefix: list[str] = []
        if root_str:
            env_prefix.append(f"$env:OPTOGRAM_ROOT = {_ps_quote(root_str)}")
        env_prefix.append(f"$env:OPTOGRAM_PROFILE = {_ps_quote(profile)}")
        env_prefix.append(f"$env:OPTOGRAM_WHISPER_MODEL = {_ps_quote(whisper_model)}")
        if repo != GITHUB_REPO:
            env_prefix.append(f"$env:OPTOGRAM_REPO = {_ps_quote(repo)}")
        if version:
            env_prefix.append(f"$env:OPTOGRAM_VERSION = {_ps_quote(version)}")
        env_prefix.append(f"irm https://raw.githubusercontent.com/{repo}/main/scripts/install.ps1 | iex")
        return "; ".join(env_prefix)

    if source.get("type") == "local" and source.get("localPath"):
        installer = Path(source["localPath"]) / "scripts" / "install.sh"
        parts = ["bash", shlex.quote(str(installer))]
        if root_str:
            parts += ["--root", shlex.quote(root_str)]
        parts += ["--profile", shlex.quote(profile), "--whisper-model", shlex.quote(whisper_model)]
        return " ".join(parts)
    repo = source.get("repo") or GITHUB_REPO
    args = ["--profile", shlex.quote(profile), "--whisper-model", shlex.quote(whisper_model)]
    if root_str:
        args = ["--root", shlex.quote(root_str), *args]
    if version:
        args += ["--version", shlex.quote(version)]
    env_vars = f"OPTOGRAM_REPO={shlex.quote(repo)} " if repo != GITHUB_REPO else ""
    return f"{env_vars}curl -fsSL https://raw.githubusercontent.com/{repo}/main/scripts/install.sh | bash -s -- {' '.join(args)}"


def check_for_update(
    paths: Paths | None = None,
    *,
    repo: str | None = None,
    from_source: str | None = None,
) -> dict[str, Any]:
    """Check local checkout / GitHub Releases for a newer optogram version."""
    import httpx

    state = load_state(paths) if paths is not None else {}
    profile = effective_profile(state, default="full")
    whisper_model = effective_whisper_model(state, profile=profile)
    recorded_source = install_source(state, fallback_repo=repo or GITHUB_REPO)

    if from_source and paths is not None:
        source = resolve_update_source(paths, from_source=from_source)
    elif repo:
        source = {"type": "github", "repo": repo, "ref": "main", "commit": None}
    elif paths is not None:
        source = resolve_update_source(paths)
    else:
        source = recorded_source

    upgrade_cmd = format_upgrade_command(paths, source, profile=profile, whisper_model=whisper_model)
    result: dict[str, Any] = {
        "current": __version__,
        "installed_commit": recorded_source.get("commit"),
        "source": source,
        "profile": profile,
        "whisper_model": whisper_model,
        "latest": None,
        "update_available": False,
        "upgrade_command": upgrade_cmd,
    }

    if source.get("type") == "local" and source.get("localPath"):
        local_commit = source.get("commit")
        installed_commit = recorded_source.get("commit")
        result["local_commit"] = local_commit
        if local_commit and installed_commit and local_commit != installed_commit:
            result["update_available"] = True
            result["message"] = f"Local checkout is at {local_commit} (installed: {installed_commit}). Run `optogram update` to apply."
        elif local_commit and not installed_commit:
            result["message"] = f"Local checkout is at {local_commit}. Run `optogram update` to sync and record commit."
        else:
            result["message"] = "Local checkout matches the installed commit (run `optogram update --pull` to pull latest changes)."
        return result

    target_repo = str(source.get("repo") or GITHUB_REPO)
    url = f"https://api.github.com/repos/{target_repo}/releases/latest"
    try:
        with httpx.Client(timeout=10.0, follow_redirects=True) as client:
            resp = client.get(
                url,
                headers={
                    "Accept": "application/vnd.github+json",
                    "User-Agent": f"optogram/{__version__}",
                },
            )
        if resp.status_code == 404:
            result["message"] = "No GitHub Release published yet; run `optogram update` to install from main branch."
            return result
        resp.raise_for_status()
        payload = resp.json()
        tag = str(payload.get("tag_name") or "").strip()
        latest = tag.lstrip("v")
        result["latest"] = latest or None
        result["tag"] = tag or None
        result["update_available"] = bool(latest and latest != __version__)
        result["release_url"] = payload.get("html_url")
        result["upgrade_command"] = format_upgrade_command(
            paths,
            source,
            profile=profile,
            whisper_model=whisper_model,
            version=tag or None,
        )
        return result
    except Exception as exc:
        result["error"] = str(exc)
        return result


def _download_remote_installer(paths: Paths, repo: str, ref: str) -> Path:
    import httpx

    ext = "ps1" if sys.platform == "win32" else "sh"
    installer_name = f"install.{ext}"
    urls = [
        f"https://raw.githubusercontent.com/{repo}/{ref}/scripts/{installer_name}",
    ]
    if ref != "main":
        urls.append(f"https://raw.githubusercontent.com/{repo}/main/scripts/{installer_name}")

    dest = paths.temp / f"update-{installer_name}"
    paths.temp.mkdir(parents=True, exist_ok=True)
    last_error: Exception | None = None
    with httpx.Client(timeout=20.0, follow_redirects=True) as client:
        for url in urls:
            try:
                resp = client.get(url, headers={"User-Agent": f"optogram/{__version__}"})
                resp.raise_for_status()
                dest.write_bytes(resp.content)
                if os.name != "nt":
                    dest.chmod(0o755)
                return dest
            except Exception as exc:
                last_error = exc
    raise RuntimeError(f"Failed to download {installer_name} from GitHub ({repo}@{ref}): {last_error}")


def _build_installer_args(
    paths: Paths,
    source: dict[str, Any],
    *,
    profile: str,
    whisper_model: str,
    version: str | None,
    rebuild_runtime: bool,
    skip_doctor: bool,
) -> list[str]:
    if sys.platform == "win32":
        args = [
            "-Root",
            str(paths.root),
            "-Profile",
            profile,
            "-WhisperModel",
            whisper_model,
        ]
        if source.get("type") == "github" and source.get("repo"):
            args += ["-Repo", str(source["repo"])]
        if version:
            args += ["-Version", version]
        if rebuild_runtime:
            args.append("-RebuildRuntime")
        if skip_doctor:
            args.append("-SkipDoctor")
        return args

    args = [
        "--root",
        str(paths.root),
        "--profile",
        profile,
        "--whisper-model",
        whisper_model,
    ]
    if source.get("type") == "github" and source.get("repo"):
        args += ["--repo", str(source["repo"])]
    if version:
        args += ["--version", version]
    if rebuild_runtime:
        args.append("--rebuild-runtime")
    if skip_doctor:
        args.append("--skip-doctor")
    return args


def _stage_windows_handoff(paths: Paths, installer_path: Path, installer_args: list[str], source: dict[str, Any]) -> Path:
    """Write a one-shot PowerShell handoff script executed by optogram.cmd after Python exits."""
    handoff = paths.temp / "pending-update.ps1"
    paths.temp.mkdir(parents=True, exist_ok=True)
    # PowerShell parameter names (e.g. -Root, -SkipDoctor) must stay unquoted; only values are quoted.
    formatted_args = [
        arg if (arg.startswith("-") and arg[1:].isalnum()) else _ps_quote(arg)
        for arg in installer_args
    ]
    env_lines: list[str] = []
    if source.get("type") == "github" and source.get("repo"):
        env_lines.append(f"$env:OPTOGRAM_REPO = {_ps_quote(str(source['repo']))}")
    script_lines = [
        "$ErrorActionPreference = 'Stop'",
        *env_lines,
        f"& {_ps_quote(str(installer_path))} {' '.join(formatted_args)}",
        "exit $LASTEXITCODE",
    ]
    handoff.write_text("\r\n".join(script_lines) + "\r\n", encoding="utf-8")
    return handoff


def perform_update(
    paths: Paths,
    *,
    from_source: str | None = None,
    version: str | None = None,
    profile: str | None = None,
    whisper_model: str | None = None,
    rebuild_runtime: bool = False,
    skip_doctor: bool = False,
    pull: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Perform a real in-place update preserving root, profile, whisper model, and harnesses."""
    state = load_state(paths)
    target_profile = profile if profile in {"core", "full"} else effective_profile(state, default="full")
    target_whisper = (
        whisper_model
        if whisper_model in {"small", "large-v3", "none"}
        else effective_whisper_model(state, profile=target_profile)
    )
    if target_profile == "core":
        target_whisper = "none"

    source = resolve_update_source(paths, from_source=from_source, version=version)
    plan: dict[str, Any] = {
        "root": str(paths.root),
        "source": source,
        "profile": target_profile,
        "whisper_model": target_whisper,
        "version": version,
        "rebuild_runtime": rebuild_runtime,
        "skip_doctor": skip_doctor,
        "pull": pull,
    }

    if dry_run:
        plan["dry_run"] = True
        plan["installer_args"] = _build_installer_args(
            paths,
            source,
            profile=target_profile,
            whisper_model=target_whisper,
            version=version,
            rebuild_runtime=rebuild_runtime,
            skip_doctor=skip_doctor,
        )
        return plan

    if pull and source.get("type") == "local" and source.get("localPath"):
        local_dir = Path(source["localPath"])
        if (local_dir / ".git").exists():
            res = subprocess.run(
                ["git", "-C", str(local_dir), "pull", "--ff-only"],
                capture_output=True,
                text=True,
                check=False,
            )
            if res.returncode != 0:
                raise RuntimeError(f"git pull --ff-only failed in {local_dir}: {(res.stderr or res.stdout).strip()}")
            git_info = detect_local_git_info(local_dir)
            source["commit"] = git_info.get("commit")
            plan["git_pull"] = (res.stdout or "up-to-date").strip()

    if source.get("type") == "local" and source.get("localPath"):
        ext = "ps1" if sys.platform == "win32" else "sh"
        installer_path = Path(source["localPath"]) / "scripts" / f"install.{ext}"
        if not installer_path.is_file():
            raise FileNotFoundError(f"Installer script not found: {installer_path}")
    else:
        repo = str(source.get("repo") or GITHUB_REPO)
        ref = str(version or source.get("ref") or "main")
        installer_path = _download_remote_installer(paths, repo, ref)

    installer_args = _build_installer_args(
        paths,
        source,
        profile=target_profile,
        whisper_model=target_whisper,
        version=version,
        rebuild_runtime=rebuild_runtime,
        skip_doctor=skip_doctor,
    )

    if sys.platform == "win32":
        handoff = _stage_windows_handoff(paths, installer_path, installer_args, source)
        if os.environ.get("OPTOGRAM_LAUNCHER") == "1":
            # optogram.cmd will run pending-update.ps1 synchronously right after python.exe exits,
            # guaranteeing zero file locks on runtime/venv/Scripts/python.exe.
            plan["status"] = "handoff"
            plan["handoff_script"] = str(handoff)
            return plan
        shell_exe = shutil.which("pwsh") or shutil.which("powershell")
        if not shell_exe:
            raise RuntimeError("Neither pwsh nor powershell was found on PATH.")
        res = subprocess.run(
            [shell_exe, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(handoff)],
            check=False,
        )
        handoff.unlink(missing_ok=True)
        if res.returncode != 0:
            raise RuntimeError(f"Update installer exited with status {res.returncode}")
        plan["status"] = "updated"
        return plan

    # On Linux/macOS, exec replaces this Python process in-place cleanly with zero file lock issues.
    env = os.environ.copy()
    if source.get("type") == "github" and source.get("repo"):
        env["OPTOGRAM_REPO"] = str(source["repo"])
    os.execvpe("bash", ["bash", str(installer_path), *installer_args], env)
    return plan  # pragma: no cover - unreachable after execvpe


def perform_uninstall(
    paths: Paths,
    *,
    yes: bool = False,
    skip_keychain: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Run the portable uninstaller cleanly outside the portable root."""
    import tempfile

    ext = "ps1" if sys.platform == "win32" else "sh"
    uninstaller = paths.root / f"uninstall.{ext}"
    if not uninstaller.is_file():
        raise FileNotFoundError(f"Uninstaller not found in portable root: {uninstaller}")

    args: list[str] = []
    if sys.platform == "win32":
        if yes:
            args.append("-Yes")
    else:
        if yes:
            args.append("--yes")
        if skip_keychain:
            args.append("--skip-keychain")

    plan: dict[str, Any] = {
        "root": str(paths.root),
        "uninstaller": str(uninstaller),
        "args": args,
    }
    if dry_run:
        plan["dry_run"] = True
        return plan

    if sys.platform == "win32":
        # Stage the handoff script in the OS temp directory (outside portable root)
        # so uninstall.ps1 can delete the entire portable root without self-locking.
        os_temp = Path(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir())
        if (os_temp / "Temp").is_dir():
            os_temp = os_temp / "Temp"
        handoff = os_temp / f"optogram-uninstall-{os.getpid()}.ps1"
        formatted_args = " ".join(
            a if (a.startswith("-") and a[1:].isalnum()) else _ps_quote(a) for a in args
        )
        invoke = f"& {_ps_quote(str(uninstaller))}" + (f" {formatted_args}" if formatted_args else "")
        script_lines = [
            "$ErrorActionPreference = 'Stop'",
            f"Set-Location {_ps_quote(str(paths.root.parent))}",
            invoke,
            "exit $LASTEXITCODE",
        ]
        handoff.write_text("\r\n".join(script_lines) + "\r\n", encoding="utf-8")
        if os.environ.get("OPTOGRAM_LAUNCHER") == "1":
            pointer = paths.temp / "pending-handoff.txt"
            paths.temp.mkdir(parents=True, exist_ok=True)
            pointer.write_text(str(handoff), encoding="utf-8")
            plan["status"] = "handoff"
            plan["handoff_script"] = str(handoff)
            return plan
        shell_exe = shutil.which("pwsh") or shutil.which("powershell")
        if not shell_exe:
            raise RuntimeError("Neither pwsh nor powershell was found on PATH.")
        try:
            res = subprocess.run(
                [shell_exe, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(handoff)],
                check=False,
            )
        finally:
            handoff.unlink(missing_ok=True)
        if res.returncode != 0:
            raise RuntimeError(f"Uninstaller exited with status {res.returncode}")
        plan["status"] = "uninstalled"
        return plan

    os.execvpe("bash", ["bash", str(uninstaller), *args], os.environ.copy())
    return plan  # pragma: no cover - unreachable after execvpe
