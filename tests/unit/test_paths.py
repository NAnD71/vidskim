import os
import tomllib
from pathlib import Path

from optogram import paths as paths_module
from optogram.paths import APP_DIR, Paths, session_key


def test_app_dir_resolves_to_repo_root_in_dev_checkout():
    if Path(paths_module.__file__).resolve().parent.name == "src":
        assert (APP_DIR / "pyproject.toml").exists()


def test_pyproject_declares_every_src_subpackage():
    repo_root = Path(__file__).resolve().parents[2]
    pyproject = repo_root / "pyproject.toml"
    src_dir = repo_root / "src"
    assert pyproject.exists() and src_dir.is_dir()
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    declared = set(data["tool"]["setuptools"]["packages"])
    discovered = {"optogram"}
    for init_file in src_dir.rglob("__init__.py"):
        rel_parts = init_file.parent.relative_to(src_dir).parts
        if rel_parts:
            discovered.add(".".join(("optogram", *rel_parts)))
    assert declared == discovered


def test_session_paths_are_hashed_and_contained(tmp_path):
    paths = Paths.resolve(tmp_path)
    session_id = "ses_private/name?with:characters"
    path = paths.session(session_id)
    assert path.parent == paths.sessions
    assert session_id not in str(path)
    assert path.name == session_key(session_id)
    environment = paths.environment(session_id)
    assert environment["TEMP"].startswith(str(path))
    assert environment["TMPDIR"].startswith(str(path))
    assert environment["PATH"].startswith(str(tmp_path / "bin"))
    if os.name == "nt":
        assert paths.venv_python.name == "python.exe"
        assert paths.venv_python.parent.name == "Scripts"
    else:
        assert paths.venv_python.name == "python"
        assert paths.venv_python.parent.name == "bin"
    assert environment["OPTOGRAM_WHISPER_MODEL"] == "small"
    assert "WATCHSKILL_DATA_DIR" not in environment
    assert "FASTEMBED_CACHE_PATH" not in environment


def test_existing_large_whisper_model_is_reused(tmp_path, monkeypatch):
    monkeypatch.delenv("OPTOGRAM_WHISPER_MODEL", raising=False)
    paths = Paths.resolve(tmp_path)
    model = paths.models / "hf" / "hub" / "models--Systran--faster-whisper-large-v3" / "snapshots" / "main"
    model.mkdir(parents=True)
    (model / "model.bin").write_bytes(b"cached")
    assert paths.default_whisper_model() == "large-v3"


def test_manifest_keeps_every_writable_path_under_root(tmp_path):
    paths = Paths.resolve(tmp_path)
    manifest = paths.manifest()
    for value in manifest.values():
        assert value.startswith(str(tmp_path))


def test_database_reuses_legacy_file_without_renaming_sqlite_sidecars(tmp_path):
    paths = Paths.resolve(tmp_path)
    assert paths.database == paths.data / "optogram.db"
    paths.ensure_base()
    legacy = paths.data / "vidskim.db"
    wal = paths.data / "vidskim.db-wal"
    legacy.touch()
    wal.touch()
    assert paths.database == legacy
    assert paths.manifest()["database"] == str(legacy)
    assert wal.exists()


def test_normalize_session_id_respects_env_and_explicit_override(monkeypatch):
    monkeypatch.delenv("OPTOGRAM_SESSION_ID", raising=False)
    assert paths_module.normalize_session_id(None) == "default"
    monkeypatch.setenv("OPTOGRAM_SESSION_ID", "workspace_a")
    assert paths_module.normalize_session_id(None) == "workspace_a"
    assert paths_module.normalize_session_id("") == "workspace_a"
    assert paths_module.normalize_session_id("explicit_ses") == "explicit_ses"
