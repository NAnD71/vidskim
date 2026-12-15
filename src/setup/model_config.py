from __future__ import annotations

import json
import os
from urllib.parse import urlparse

from ..bilibili import CredentialError
from ..bilibili.credentials import delete_secret, read_secret, save_secret, secret_storage_name
from ..paths import Paths


class ModelConfig:
    """Portable OpenAI-compatible vision provider with an OS-protected key."""

    def __init__(self, paths: Paths):
        self.paths = paths
        self.paths.private.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _validate_base_url(value: str) -> str:
        parsed = urlparse(value.strip())
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise CredentialError("Model base URL must be an absolute http(s) URL")
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise CredentialError("Do not put credentials, queries, or fragments in the model base URL")
        return value.strip().rstrip("/")

    def configure(
        self,
        base_url: str,
        model: str,
        api_key: str,
        strong_model: str | None = None,
    ) -> None:
        if not model.strip():
            raise CredentialError("A vision model name is required")
        config = {
            "base_url": self._validate_base_url(base_url),
            "model": model.strip(),
            "strong_model": (strong_model or model).strip(),
            "wire_format": "openai-compatible",
        }
        save_secret(self.paths.vision_key_file, (api_key or "none").encode("utf-8"))
        config_tmp = self.paths.vision_config_file.with_name(
            self.paths.vision_config_file.name + ".tmp"
        )
        config_tmp.write_text(json.dumps(config, indent=2), encoding="utf-8")
        os.replace(config_tmp, self.paths.vision_config_file)

    def _config(self) -> dict[str, str]:
        if not self.paths.vision_config_file.exists():
            raise CredentialError("No vision model is configured")
        return json.loads(self.paths.vision_config_file.read_text(encoding="utf-8"))

    def status(self) -> dict[str, object]:
        if not self.paths.vision_config_file.exists():
            return {"configured": False, "cloud_frames_default": False}
        config = self._config()
        return {
            "configured": True,
            **config,
            "api_key": "protected (not displayed)",
            "key_storage": secret_storage_name(),
            "key_file_exists": self.paths.vision_key_file.exists(),
            "scene_descriptions_default": "off; only explicit evidence requests use the model",
        }

    def environment(self) -> dict[str, str]:
        config = self._config()
        key = read_secret(self.paths.vision_key_file).decode("utf-8")
        return {
            "OPTOGRAM_VISION_API_KEY": key,
            "OPTOGRAM_VISION_BASE_URL": config["base_url"],
            "OPTOGRAM_VISION_MODEL": config["model"],
            "OPTOGRAM_VISION_STRONG_MODEL": config["strong_model"],
        }

    def clear(self) -> bool:
        deleted = delete_secret(self.paths.vision_key_file)
        if self.paths.vision_config_file.exists():
            self.paths.vision_config_file.unlink()
            deleted = True
        return deleted
