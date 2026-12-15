"""Unit tests for multi-harness setup, detection, removal, and CLI tool mirror."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from optogram import cli
from optogram.paths import Paths
from optogram.setup import (
    SUPPORTED_AGENTS,
    configure_agents,
    detect_agents,
    print_manual_snippets,
    remove_agents,
    save_state,
    sync_configured_agents,
)


def _seed_skill(root: Path) -> Paths:
    paths = Paths.resolve(root)
    paths.ensure_base()
    skill_dir = paths.root / "app" / "skills" / "optogram"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text("---\nname: optogram\n---\n# Test Skill\n", encoding="utf-8")
    return paths


def test_detect_agents_finds_existing_harness_directories(tmp_path: Path):
    fake_home = tmp_path / "home"
    (fake_home / ".config" / "opencode").mkdir(parents=True)
    (fake_home / ".claude").mkdir(parents=True)
    (fake_home / ".omp").mkdir(parents=True)
    (fake_home / ".pi").mkdir(parents=True)

    detected = detect_agents(home=fake_home)
    assert set(detected.keys()) == set(SUPPORTED_AGENTS)
    assert detected["opencode"]["detected"] is True
    assert detected["claude"]["detected"] is True
    assert detected["omp"]["detected"] is True
    assert detected["pi"]["detected"] is True


def test_sync_migrates_only_client_entries_owned_by_the_old_install(tmp_path: Path):
    paths = _seed_skill(tmp_path / "portable")
    home = tmp_path / "home"
    home.mkdir()
    old_launcher = paths.root / ("vidskim.cmd" if sys.platform == "win32" else "vidskim")
    old_skill = home / ".claude" / "skills" / "vidskim" / "SKILL.md"
    old_skill.parent.mkdir(parents=True)
    old_skill.write_text("old skill", encoding="utf-8")
    claude = home / ".claude.json"
    claude.write_text(json.dumps({"mcpServers": {
        "vidskim": {"command": str(old_launcher), "args": ["serve"]},
        "other": {"command": "echo"},
    }}), encoding="utf-8")
    codex = home / ".codex" / "config.toml"
    codex.parent.mkdir()
    codex.write_text('[mcp_servers.vidskim]\ncommand = "elsewhere"\n', encoding="utf-8")
    save_state(paths, {"harnessConfigs": {
        "claude": {"config": str(claude), "skill": str(old_skill)},
        "codex": {"config": str(codex)},
    }})

    result = sync_configured_agents(paths, home=home)
    assert not result["errors"]
    assert set(json.loads(claude.read_text(encoding="utf-8"))["mcpServers"]) == {"optogram", "other"}
    assert not old_skill.exists()
    assert old_skill.parent.with_name("optogram").joinpath("SKILL.md").exists()
    assert '[mcp_servers.vidskim]\ncommand = "elsewhere"' in codex.read_text(encoding="utf-8")
    assert "[mcp_servers.optogram]" in codex.read_text(encoding="utf-8")


def test_configure_and_remove_all_harnesses_cleanly(tmp_path: Path):
    paths = _seed_skill(tmp_path / "portable")
    fake_home = tmp_path / "home"
    fake_home.mkdir()

    # Pre-populate existing user configs to verify non-destructive merging and clean removal
    opencode_dir = fake_home / ".config" / "opencode"
    opencode_dir.mkdir(parents=True)
    (opencode_dir / "opencode.json").write_text(
        json.dumps({"plugins": [{"package": "other-plugin"}]}), encoding="utf-8"
    )
    (fake_home / ".claude.json").write_text(
        json.dumps({"mcpServers": {"keep-me": {"command": "echo"}}}), encoding="utf-8"
    )
    codex_dir = fake_home / ".codex"
    codex_dir.mkdir(parents=True)
    (codex_dir / "config.toml").write_text('model = "gpt-5"\n', encoding="utf-8")
    (fake_home / ".config" / "dsh").mkdir(parents=True)

    result = configure_agents(paths, list(SUPPORTED_AGENTS), home=fake_home)
    assert result["errors"] == {}
    assert set(result["configured"].keys()) == set(SUPPORTED_AGENTS)

    # OpenCode preserves other plugins and registers optogram
    oc = json.loads((opencode_dir / "opencode.json").read_text(encoding="utf-8"))
    assert len(oc["plugins"]) == 2
    assert any(p.get("options", {}).get("root") == str(paths.root) for p in oc["plugins"])

    # Claude Code & Cursor preserve existing servers and install SKILL.md
    claude_cfg = json.loads((fake_home / ".claude.json").read_text(encoding="utf-8"))
    assert "keep-me" in claude_cfg["mcpServers"]
    assert claude_cfg["mcpServers"]["optogram"]["args"] == ["serve"]
    assert (fake_home / ".claude" / "skills" / "optogram" / "SKILL.md").exists()
    assert (fake_home / ".cursor" / "mcp.json").exists()
    assert (fake_home / ".cursor" / "skills" / "optogram" / "SKILL.md").exists()

    # VS Code uses `servers` with `type: "stdio"`
    vscode_cfg = json.loads(Path(result["configured"]["vscode"]["config"]).read_text(encoding="utf-8"))
    assert vscode_cfg["servers"]["optogram"]["type"] == "stdio"
    assert vscode_cfg["servers"]["optogram"]["args"] == ["serve"]

    # Windsurf, Gemini, Cline, Copilot, Kimi, Junie, Trae, CodeBuddy, WorkBuddy, Claude Desktop
    for name in ("windsurf", "gemini", "cline", "copilot", "kimi", "junie", "trae", "codebuddy", "workbuddy", "claude-desktop"):
        cfg_file = Path(result["configured"][name]["config"])
        assert cfg_file.exists(), f"missing config for {name}"
        data = json.loads(cfg_file.read_text(encoding="utf-8"))
        assert "optogram" in data["mcpServers"]
    assert (fake_home / ".codeium" / "windsurf" / "skills" / "optogram" / "SKILL.md").exists()
    assert (fake_home / ".gemini" / "skills" / "optogram" / "SKILL.md").exists()

    # Codex preserves existing TOML keys and adds [mcp_servers.optogram]
    codex_toml = (codex_dir / "config.toml").read_text(encoding="utf-8")
    assert 'model = "gpt-5"' in codex_toml
    assert "[mcp_servers.optogram]" in codex_toml
    assert (codex_dir / "skills" / "optogram" / "SKILL.md").exists()

    # Oh My Pi (omp) uses ~/.omp/agent/mcp.json (type=stdio) + ~/.omp/agent/skills/optogram/SKILL.md
    omp_cfg = json.loads((fake_home / ".omp" / "agent" / "mcp.json").read_text(encoding="utf-8"))
    assert omp_cfg["mcpServers"]["optogram"]["type"] == "stdio"
    assert omp_cfg["mcpServers"]["optogram"]["args"] == ["serve"]
    assert (fake_home / ".omp" / "agent" / "skills" / "optogram" / "SKILL.md").exists()

    # Alias oh-my-pi resolves to omp
    alias_res = configure_agents(paths, ["oh-my-pi"], home=fake_home)
    assert alias_res["errors"] == {}
    assert "omp" in alias_res["configured"]

    # pi & dsh get CLI-augmented SKILL.md pointing to portable launcher
    pi_skill = (fake_home / ".pi" / "agent" / "skills" / "optogram" / "SKILL.md").read_text(encoding="utf-8")
    assert "Direct CLI usage" in pi_skill
    assert str(paths.root) in pi_skill
    assert (fake_home / ".agents" / "skills" / "optogram" / "SKILL.md").exists()
    assert (fake_home / ".config" / "dsh" / "skills" / "optogram" / "SKILL.md").exists()

    # Backups were created
    assert any((paths.root / "backups").iterdir())

    # Remove all harnesses cleanly
    removed = remove_agents(paths)
    assert removed["errors"] == {}
    assert set(removed["removed"].keys()) == set(SUPPORTED_AGENTS)

    oc_after = json.loads((opencode_dir / "opencode.json").read_text(encoding="utf-8"))
    assert oc_after["plugins"] == [{"package": "other-plugin"}]
    claude_after = json.loads((fake_home / ".claude.json").read_text(encoding="utf-8"))
    assert list(claude_after["mcpServers"].keys()) == ["keep-me"]
    codex_after = (codex_dir / "config.toml").read_text(encoding="utf-8")
    assert 'model = "gpt-5"' in codex_after
    assert "[mcp_servers.optogram]" not in codex_after
    assert not (fake_home / ".omp" / "agent" / "skills" / "optogram" / "SKILL.md").exists()
    assert not (fake_home / ".pi" / "agent" / "skills" / "optogram" / "SKILL.md").exists()
    assert not (fake_home / ".agents" / "skills" / "optogram" / "SKILL.md").exists()


def test_manual_snippets_and_cli_commands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys):
    paths = _seed_skill(tmp_path / "portable")
    snippets = print_manual_snippets(paths)
    assert "mcpServers" in snippets["mcp_servers_json"]
    assert "opencode_plugin" in snippets
    assert "[mcp_servers.optogram]" in snippets["codex_toml"]

    from optogram import __version__

    monkeypatch.setattr(sys, "argv", ["optogram", "--root", str(paths.root), "version"])
    cli.main()
    assert capsys.readouterr().out.strip() == __version__

    monkeypatch.setattr(sys, "argv", ["optogram", "--root", str(paths.root), "tools"])
    cli.main()
    tools_out = json.loads(capsys.readouterr().out)
    assert "search" in tools_out["tools"]
    assert "plan" in tools_out["tools"]

    monkeypatch.setattr(sys, "argv", ["optogram", "--root", str(paths.root), "setup", "--agent", "none"])
    cli.main()
    setup_out = json.loads(capsys.readouterr().out)
    assert "mcp_servers_json" in setup_out

    monkeypatch.setattr(sys, "argv", ["optogram", "--root", str(paths.root), "jobs", "--session", "ses_cli"])
    cli.main()
    jobs_out = json.loads(capsys.readouterr().out)
    assert jobs_out["jobs"] == []

    # Preview mode must report download manifest and modify zero files
    fake_home = tmp_path / "preview_home"
    (fake_home / ".config" / "opencode").mkdir(parents=True)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "optogram",
            "--root",
            str(paths.root),
            "setup",
            "--preview",
            "--profile",
            "full",
            "--home",
            str(fake_home),
        ],
    )
    cli.main()
    preview_out = json.loads(capsys.readouterr().out)
    assert preview_out["preview"] is True
    assert preview_out["files_modified"] == 0
    assert preview_out["downloads"]["total_upfront_mb"] > 0
    assert any("FFmpeg" in item["name"] for item in preview_out["downloads"]["items"])
    assert not (fake_home / ".config" / "opencode" / "opencode.json").exists()
