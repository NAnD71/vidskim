from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1]


def executable_name(name: str) -> str:
    return f"{name}.exe" if os.name == "nt" else name


def _root_from_environment() -> Path:
    configured = os.environ.get("OPTOGRAM_HOME")
    if configured:
        return Path(configured).expanduser().resolve()
    return (APP_DIR / ".optogram-dev").resolve()


def normalize_session_id(session_id: str | None) -> str:
    raw = session_id if (session_id is not None and session_id.strip()) else os.environ.get("OPTOGRAM_SESSION_ID")
    return (raw or "default").strip() or "default"


def session_key(session_id: str) -> str:
    """Map arbitrary harness IDs to a stable, path-safe, non-identifying name."""
    normalized = normalize_session_id(session_id)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:24]


@dataclass(frozen=True)
class Paths:
    root: Path

    @classmethod
    def resolve(cls, root: str | Path | None = None) -> Paths:
        value = Path(root).expanduser().resolve() if root else _root_from_environment()
        return cls(value)

    @property
    def app(self) -> Path:
        return self.root / "app"

    @property
    def runtime(self) -> Path:
        return self.root / "runtime"

    @property
    def venv_python(self) -> Path:
        if os.name == "nt":
            return self.runtime / "venv" / "Scripts" / "python.exe"
        return self.runtime / "venv" / "bin" / "python"

    @property
    def data(self) -> Path:
        return self.root / "data"

    @property
    def database(self) -> Path:
        # Keep the old database and its SQLite sidecars together during in-place upgrades.
        legacy = self.data / "vidskim.db"
        if legacy.is_file() and not (self.data / "optogram.db").exists():
            return legacy
        return self.data / "optogram.db"

    @property
    def sessions(self) -> Path:
        return self.data / "sessions"

    @property
    def private(self) -> Path:
        return self.data / "private"

    @property
    def credential_file(self) -> Path:
        extension = "dpapi" if os.name == "nt" else "keyring"
        return self.private / f"bilibili.{extension}"

    @property
    def vision_key_file(self) -> Path:
        extension = "dpapi" if os.name == "nt" else "keyring"
        return self.private / f"vision.{extension}"

    @property
    def vision_config_file(self) -> Path:
        return self.private / "vision.json"

    @property
    def cache(self) -> Path:
        return self.root / "cache"

    @property
    def temp(self) -> Path:
        return self.cache / "temp"

    @property
    def models(self) -> Path:
        return self.cache / "models"

    @property
    def public_media(self) -> Path:
        return self.cache / "media"

    @property
    def logs(self) -> Path:
        return self.root / "logs"

    @property
    def run(self) -> Path:
        return self.root / "run"

    def session(self, session_id: str) -> Path:
        return self.sessions / session_key(session_id)

    def ensure_base(self) -> None:
        for path in (
            self.root,
            self.data,
            self.sessions,
            self.private,
            self.cache,
            self.temp,
            self.models,
            self.public_media,
            self.logs,
            self.run,
        ):
            path.mkdir(parents=True, exist_ok=True)

    def ensure_session(self, session_id: str) -> Path:
        self.ensure_base()
        base = self.session(session_id)
        for path in (
            base,
            base / "tmp",
            base / "artifacts",
            base / "media",
        ):
            path.mkdir(parents=True, exist_ok=True)
        return base

    def whisper_model_cached(self, model_name: str) -> bool:
        if not model_name or model_name == "none":
            return False
        repo_dir = self.models / "hf" / "hub" / f"models--Systran--faster-whisper-{model_name}"
        return any(repo_dir.glob("snapshots/*/model.bin"))

    def default_whisper_model(self) -> str:
        configured = os.environ.get("OPTOGRAM_WHISPER_MODEL")
        if configured and configured != "none":
            return configured
        state_file = self.root / "install-state.json"
        if state_file.exists():
            try:
                state = json.loads(state_file.read_text(encoding="utf-8-sig"))
                saved = state.get("whisperModel")
                if saved in {"small", "large-v3"}:
                    return saved
            except Exception:
                pass
        if self.whisper_model_cached("large-v3"):
            return "large-v3"
        return "small"

    def environment(self, session_id: str | None = None) -> dict[str, str]:
        """Child-process environment that keeps every writable cache under root."""
        self.ensure_base()
        session = self.ensure_session(session_id) if session_id else None
        temp = session / "tmp" if session else self.temp
        env = dict(os.environ)
        env.update(
            {
                "OPTOGRAM_HOME": str(self.root),
                "OPTOGRAM_WHISPER_MODEL": self.default_whisper_model(),
                "PYTHONUTF8": "1",
                "PYTHONIOENCODING": "utf-8",
                "PYTHONPYCACHEPREFIX": str(self.cache / "pyc"),
                "PIP_CACHE_DIR": str(self.cache / "pip"),
                "UV_CACHE_DIR": str(self.cache / "uv"),
                "TEMP": str(temp),
                "TMP": str(temp),
                "TMPDIR": str(temp),
                "HF_HOME": str(self.models / "hf"),
                "HF_HUB_CACHE": str(self.models / "hf" / "hub"),
                "HUGGINGFACE_HUB_CACHE": str(self.models / "hf" / "hub"),
                "XDG_CACHE_HOME": str(self.cache / "xdg"),
                "TORCH_HOME": str(self.models / "torch"),
            }
        )
        env["PATH"] = str(self.root / "bin") + os.pathsep + env.get("PATH", "")
        return env

    def manifest(self) -> dict[str, str]:
        self.ensure_base()
        values = {
            "root": self.root,
            "database": self.database,
            "sessions": self.sessions,
            "cache": self.cache,
            "models": self.models,
            "private": self.private,
            "logs": self.logs,
        }
        return {key: str(value) for key, value in values.items()}

    def write_manifest(self) -> None:
        self.ensure_base()
        (self.root / "paths.json").write_text(
            json.dumps(self.manifest(), ensure_ascii=False, indent=2), encoding="utf-8"
        )
