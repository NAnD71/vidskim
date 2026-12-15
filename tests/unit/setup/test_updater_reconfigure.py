"""Unit tests for install-state v2, stateful reconfigure, harness sync, and real update flow."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from optogram import cli
from optogram.paths import Paths
from optogram.setup import (
    check_for_update,
    configure_agents,
    configured_agents,
    effective_profile,
    effective_whisper_model,
    load_state,
    perform_update,
    reconfigure_installation,
    save_state,
    sync_configured_agents,
)
from optogram.setup.updater import format_upgrade_command, resolve_update_source


def _seed_portable(root: Path) -> Paths:
    paths = Paths.resolve(root)
    paths.ensure_base()
    skill_dir = paths.app / "skills" / "optogram"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text("---\nname: optogram\n---\n# Skill v1\n", encoding="utf-8")
    return paths


def _seed_fake_checkout(repo_dir: Path) -> Path:
    (repo_dir / "src").mkdir(parents=True, exist_ok=True)
    (repo_dir / "scripts").mkdir(parents=True, exist_ok=True)
    (repo_dir / "pyproject.toml").write_text('[project]\nname = "optogram"\n', encoding="utf-8")
    (repo_dir / "src" / "cli.py").write_text("# stub\n", encoding="utf-8")
    (repo_dir / "scripts" / "install.ps1").write_text("Write-Output 'ok'\n", encoding="utf-8")
    (repo_dir / "scripts" / "install.sh").write_text("#!/usr/bin/env bash\necho ok\n", encoding="utf-8")
    return repo_dir


def test_state_v1_compat_and_effective_defaults(tmp_path: Path):
    paths = _seed_portable(tmp_path / "portable")
    (paths.root / "install-state.json").write_text(
        json.dumps(
            {
                "version": 1,
                "root": str(paths.root),
                "profile": "core",
                "openCodeConfigs": [str(tmp_path / "opencode.json")],
            }
        ),
        encoding="utf-8",
    )

    state = load_state(paths)
    assert effective_profile(state) == "core"
    assert effective_whisper_model(state) == "none"
    assert configured_agents(state) == ["opencode"]

    save_state(paths, state)
    saved = load_state(paths)
    assert saved["version"] == 2
    assert "updatedAt" in saved
    assert saved["appVersion"]


def test_sync_configured_agents_refreshes_skills_and_configs(tmp_path: Path):
    paths = _seed_portable(tmp_path / "portable")
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    project_dir = tmp_path / "proj"
    project_dir.mkdir()

    res = configure_agents(paths, ["opencode", "pi"], home=fake_home, opencode_project=project_dir)
    assert res["errors"] == {}

    # Update SKILL.md inside app/ to simulate an upgrade
    (paths.app / "skills" / "optogram" / "SKILL.md").write_text(
        "---\nname: optogram\n---\n# Skill v2\n", encoding="utf-8"
    )
    synced = sync_configured_agents(paths, home=fake_home)
    assert synced["errors"] == {}
    assert "opencode" in synced["synced"]
    assert "pi" in synced["synced"]
    pi_skill = (fake_home / ".pi" / "agent" / "skills" / "optogram" / "SKILL.md").read_text(encoding="utf-8")
    assert "# Skill v2" in pi_skill
    assert (project_dir / "opencode.json").exists()


def test_reconfigure_installation_updates_state_and_syncs_harnesses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    paths = _seed_portable(tmp_path / "portable")
    fake_home = tmp_path / "home"
    fake_home.mkdir()

    configure_agents(paths, ["claude"], home=fake_home)
    calls: list[tuple[str, bool]] = []

    def fake_sync_runtime(p: Paths, profile: str, *, rebuild: bool = False):
        calls.append((profile, rebuild))
        return {"status": "updated", "profile": profile, "rebuilt_venv": rebuild}

    monkeypatch.setattr("optogram.setup.sync_runtime_profile", fake_sync_runtime)

    out = reconfigure_installation(
        paths,
        profile="core",
        home=fake_home,
        skip_doctor=True,
    )
    assert out["profile"] == "core"
    assert out["whisper_model"] == "none"
    assert out["errors"] == {}
    assert "claude" in out["synced"]
    assert calls == [("core", False)]

    state = load_state(paths)
    assert state["profile"] == "core"
    assert state["whisperModel"] == "none"


def test_resolve_update_source_and_format_upgrade_command(tmp_path: Path):
    paths = _seed_portable(tmp_path / "portable")
    checkout = _seed_fake_checkout(tmp_path / "repo")

    state = load_state(paths)
    state["profile"] = "core"
    state["whisperModel"] = "none"
    state["source"] = {
        "type": "local",
        "localPath": str(checkout),
        "repo": "NAnD71/optogram-dev",
        "ref": "main",
        "commit": "abc1234",
    }
    save_state(paths, state)

    resolved = resolve_update_source(paths)
    assert resolved["type"] == "local"
    assert Path(resolved["localPath"]) == checkout.resolve()

    cmd = format_upgrade_command(paths, resolved, profile="core", whisper_model="none")
    assert str(paths.root) in cmd
    assert "core" in cmd

    # Explicit GitHub repo override
    gh_src = resolve_update_source(paths, from_source="NAnD71/optogram-dev", version="v0.2.0")
    assert gh_src["type"] == "github"
    assert gh_src["repo"] == "NAnD71/optogram-dev"
    assert gh_src["ref"] == "v0.2.0"

    gh_cmd = format_upgrade_command(paths, gh_src, profile="full", whisper_model="large-v3", version="v0.2.0")
    assert "NAnD71/optogram-dev" in gh_cmd
    assert "large-v3" in gh_cmd
    assert str(paths.root) in gh_cmd


def test_check_for_update_local_checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    paths = _seed_portable(tmp_path / "portable")
    checkout = _seed_fake_checkout(tmp_path / "repo")
    state = load_state(paths)
    state["source"] = {
        "type": "local",
        "localPath": str(checkout),
        "repo": "NAnD71/optogram-dev",
        "ref": "main",
        "commit": "old1111",
    }
    save_state(paths, state)

    monkeypatch.setattr(
        "optogram.setup.updater.detect_local_git_info",
        lambda _dir: {"commit": "new2222", "branch": "main", "repo": "NAnD71/optogram-dev"},
    )
    info = check_for_update(paths)
    assert info["update_available"] is True
    assert info["installed_commit"] == "old1111"
    assert info["local_commit"] == "new2222"


def test_perform_update_dry_run_and_windows_launcher_handoff(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    paths = _seed_portable(tmp_path / "portable")
    checkout = _seed_fake_checkout(tmp_path / "repo")
    state = load_state(paths)
    state["profile"] = "full"
    state["whisperModel"] = "small"
    state["source"] = {
        "type": "local",
        "localPath": str(checkout),
        "repo": "NAnD71/optogram-dev",
        "ref": "main",
        "commit": "abc1234",
    }
    save_state(paths, state)

    dry = perform_update(paths, dry_run=True, skip_doctor=True)
    assert dry["dry_run"] is True
    assert dry["profile"] == "full"
    assert dry["whisper_model"] == "small"
    assert dry["source"]["type"] == "local"

    if sys.platform == "win32":
        monkeypatch.setenv("OPTOGRAM_LAUNCHER", "1")
        handoff_res = perform_update(paths, skip_doctor=True)
        assert handoff_res["status"] == "handoff"
        handoff_path = Path(handoff_res["handoff_script"])
        assert handoff_path.exists()
        content = handoff_path.read_text(encoding="utf-8")
        assert "install.ps1" in content
        assert " -Root '" in content
        assert "'-Root'" not in content
        assert str(paths.root) in content
        assert " -SkipDoctor" in content
        assert "'-SkipDoctor'" not in content


def test_cli_update_reconfigure_and_setup_sync(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys):
    paths = _seed_portable(tmp_path / "portable")
    checkout = _seed_fake_checkout(tmp_path / "repo")
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    configure_agents(paths, ["pi"], home=fake_home)

    # CLI: setup --sync
    monkeypatch.setattr(
        sys, "argv", ["optogram", "--root", str(paths.root), "setup", "--sync", "--home", str(fake_home)]
    )
    cli.main()
    sync_out = json.loads(capsys.readouterr().out)
    assert "pi" in sync_out["synced"]

    # CLI: reconfigure --profile core --skip-doctor
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "optogram",
            "--root",
            str(paths.root),
            "reconfigure",
            "--profile",
            "core",
            "--skip-doctor",
            "--home",
            str(fake_home),
        ],
    )
    cli.main()
    reconf_out = json.loads(capsys.readouterr().out)
    assert reconf_out["profile"] == "core"
    assert reconf_out["whisper_model"] == "none"

    # CLI: update --from <checkout> --dry-run
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "optogram",
            "--root",
            str(paths.root),
            "update",
            "--from",
            str(checkout),
            "--dry-run",
        ],
    )
    cli.main()
    upd_out = json.loads(capsys.readouterr().out)
    assert upd_out["dry_run"] is True
    assert upd_out["profile"] == "core"
    assert upd_out["whisper_model"] == "none"
    assert upd_out["source"]["type"] == "local"

    # CLI: setup --whisper none infers profile=core directly
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "optogram",
            "--root",
            str(paths.root),
            "setup",
            "--whisper",
            "none",
            "--skip-doctor",
            "--home",
            str(fake_home),
        ],
    )
    cli.main()
    setup_w_out = json.loads(capsys.readouterr().out)
    assert setup_w_out["profile"] == "core"
    assert setup_w_out["whisper_model"] == "none"

    # CLI: uninstall --dry-run & Windows external-temp handoff
    ext = "ps1" if sys.platform == "win32" else "sh"
    (paths.root / f"uninstall.{ext}").write_text("# stub uninstaller\n", encoding="utf-8")
    monkeypatch.setattr(
        sys,
        "argv",
        ["optogram", "--root", str(paths.root), "uninstall", "--yes", "--dry-run"],
    )
    cli.main()
    uninst_dry = json.loads(capsys.readouterr().out)
    assert uninst_dry["dry_run"] is True
    assert uninst_dry["uninstaller"].endswith(f"uninstall.{ext}")

    if sys.platform == "win32":
        monkeypatch.setenv("OPTOGRAM_LAUNCHER", "1")
        monkeypatch.setattr(
            sys,
            "argv",
            ["optogram", "--root", str(paths.root), "uninstall", "--yes"],
        )
        cli.main()
        uninst_handoff = json.loads(capsys.readouterr().out)
        assert uninst_handoff["status"] == "handoff"
        handoff_file = Path(uninst_handoff["handoff_script"])
        assert handoff_file.exists()
        # Must live outside portable root so uninstall.ps1 can delete root cleanly
        assert not str(handoff_file).startswith(str(paths.root))
        handoff_file.unlink(missing_ok=True)
