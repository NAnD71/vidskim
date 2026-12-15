import os
import sys
from types import SimpleNamespace

import pytest

from optogram.bilibili import CredentialError, CredentialStore
from optogram.bilibili.credentials import _system_keyring
from optogram.paths import Paths


def test_cookie_parser_requires_sessdata(tmp_path):
    store = CredentialStore(Paths.resolve(tmp_path))
    with pytest.raises(CredentialError):
        store.parse_cookie("foo=bar")


@pytest.mark.skipif(os.name != "nt", reason="DPAPI is Windows-only")
def test_dpapi_roundtrip_retains_only_minimal_read_cookies(tmp_path):
    store = CredentialStore(Paths.resolve(tmp_path))
    store.set_cookie("SESSDATA=secret; DedeUserID=7; bili_jct=do-not-retain; other=x")
    assert store.path.exists()
    assert store.path.read_bytes() != b"SESSDATA=secret"
    header = store.cookie_header("subtitle")
    assert "SESSDATA=secret" in header
    assert "DedeUserID=7" in header
    assert "bili_jct" not in header
    assert "other" not in header
    with pytest.raises(CredentialError):
        store.cookie_header("comments")
    assert store.clear() is True


@pytest.mark.skipif(os.name != "nt", reason="DPAPI is Windows-only")
def test_credential_scopes_per_scope_cooldown_and_burn_after_use_jar(tmp_path):
    store = CredentialStore(Paths.resolve(tmp_path))
    store.set_cookie("SESSDATA=secret_val; DedeUserID=42; bili_jct=write_token")

    # Opt-in scopes are disabled by default
    assert store.scope_enabled("media_hd") is False
    assert store.scope_enabled("member_media") is False
    with pytest.raises(CredentialError, match="disabled"):
        store.cookie_header("media_hd")

    # Enabling a scope unlocks it without exposing bili_jct
    st = store.set_scopes({"subtitle": True, "media_hd": True, "search_fallback": True})
    assert st["scopes"]["media_hd"] is True
    assert st["auto_subtitle"] is True
    assert "SESSDATA=secret_val" in store.cookie_header("media_hd")
    assert "bili_jct" not in store.cookie_header("media_hd")

    # Per-scope cooldown isolates search_fallback without cooling down subtitle
    store.mark_cooldown(1800, scope="search_fallback")
    assert store.health(scope="search_fallback")["cooldown_active"] is True
    assert store.health(scope="subtitle")["cooldown_active"] is False

    # A second concurrent scope cooldown escalates to global cooldown
    store.mark_cooldown(1800, scope="media_hd")
    assert store.health(scope="subtitle")["cooldown_active"] is True

    # Burn-after-use Netscape cookie file exists inside context and is shredded on exit
    jar_path = None
    with store.netscape_cookie_file(tmp_path / "tmp", "media_hd") as path:
        jar_path = path
        assert path.exists()
        content = path.read_text(encoding="utf-8")
        assert ".bilibili.com" in content
        assert "SESSDATA\tsecret_val" in content
        assert "bili_jct" not in content
    assert jar_path is not None and not jar_path.exists()


@pytest.mark.skipif(os.name == "nt", reason="DPAPI is tested separately on Windows")
def test_system_keyring_roundtrip_stores_only_a_reference_under_root(
    tmp_path, fake_system_keyring
):
    store = CredentialStore(Paths.resolve(tmp_path))
    store.set_cookie("SESSDATA=secret; DedeUserID=7; bili_jct=do-not-retain")

    reference = store.path.read_text(encoding="ascii")
    assert reference.startswith("v1:")
    assert "secret" not in reference
    assert len(fake_system_keyring) == 1
    assert "SESSDATA=secret" in store.cookie_header("subtitle")
    assert "bili_jct" not in store.cookie_header("subtitle")

    store.set_cookie("SESSDATA=replaced")
    assert len(fake_system_keyring) == 1
    assert "SESSDATA=replaced" in store.cookie_header("metadata")
    assert store.clear() is True
    assert fake_system_keyring == {}


@pytest.mark.skipif(os.name == "nt", reason="Windows uses DPAPI directly")
@pytest.mark.parametrize("module", ["keyring.backends.file", "keyring.backends.fail"])
def test_unsafe_keyring_backends_are_rejected(monkeypatch, module):
    backend_type = type("Keyring", (), {"__module__": module})
    fake = SimpleNamespace(get_keyring=lambda: backend_type())
    monkeypatch.setitem(sys.modules, "keyring", fake)
    with pytest.raises(CredentialError, match="unavailable"):
        _system_keyring()


@pytest.mark.skipif(os.name == "nt", reason="Windows uses DPAPI directly")
def test_chainer_selects_an_allowed_backend_without_writing_through_chainer(monkeypatch):
    module = "keyring.backends.macOS" if sys.platform == "darwin" else "keyring.backends.SecretService"
    allowed_type = type("Keyring", (), {"__module__": module})
    rejected_type = type("Keyring", (), {"__module__": "keyring.backends.file"})
    allowed = allowed_type()
    chainer_type = type("ChainerBackend", (), {"__module__": "keyring.backends.chainer"})
    chainer = chainer_type()
    chainer.backends = [rejected_type(), allowed]
    monkeypatch.setitem(sys.modules, "keyring", SimpleNamespace(get_keyring=lambda: chainer))
    assert _system_keyring() is allowed
