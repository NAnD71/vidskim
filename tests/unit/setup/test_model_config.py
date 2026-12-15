import os

import pytest

from optogram.bilibili import CredentialError
from optogram.paths import Paths
from optogram.setup.model_config import ModelConfig


def test_model_base_url_rejects_embedded_secrets(tmp_path):
    models = ModelConfig(Paths.resolve(tmp_path))
    with pytest.raises(CredentialError):
        models._validate_base_url("https://user:secret@example.com/v1")
    with pytest.raises(CredentialError):
        models._validate_base_url("https://example.com/v1?api_key=secret")


@pytest.mark.skipif(os.name != "nt", reason="DPAPI is Windows-only")
def test_model_configuration_keeps_key_out_of_status_and_config(tmp_path):
    models = ModelConfig(Paths.resolve(tmp_path))
    models.configure("https://example.com/v1", "vision-cheap", "super-secret", "vision-strong")
    config_text = models.paths.vision_config_file.read_text(encoding="utf-8")
    assert "super-secret" not in config_text
    assert "super-secret" not in str(models.status())
    environment = models.environment()
    assert environment["OPTOGRAM_VISION_API_KEY"] == "super-secret"
    assert environment["OPTOGRAM_VISION_BASE_URL"] == "https://example.com/v1"
    assert environment["OPTOGRAM_VISION_MODEL"] == "vision-cheap"
    assert environment["OPTOGRAM_VISION_STRONG_MODEL"] == "vision-strong"
    assert models.clear() is True


@pytest.mark.skipif(os.name == "nt", reason="DPAPI is tested separately on Windows")
def test_model_configuration_uses_system_keyring(tmp_path, fake_system_keyring):
    models = ModelConfig(Paths.resolve(tmp_path))
    models.configure("https://example.com/v1", "vision-cheap", "super-secret")

    assert "super-secret" not in models.paths.vision_key_file.read_text(encoding="ascii")
    assert "super-secret" not in str(models.status())
    assert models.environment()["OPTOGRAM_VISION_API_KEY"] == "super-secret"
    assert len(fake_system_keyring) == 1
    assert models.clear() is True
    assert fake_system_keyring == {}
