from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from optogram.paths import Paths
from optogram.service import OptogramService
from optogram.store import Store

# Ensure `from fakes import ...` works regardless of pytest rootdir invocation
TESTS_DIR = str(Path(__file__).resolve().parent)
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)


@pytest.fixture
def paths(tmp_path: Path) -> Paths:
    return Paths.resolve(tmp_path)


@pytest.fixture
def store(paths: Paths) -> Store:
    return Store(paths)


@pytest.fixture
def service(paths: Paths) -> OptogramService:
    return OptogramService(paths)


@pytest.fixture(autouse=True)
def fake_system_keyring(monkeypatch):
    """In-memory keyring API; never touches a developer's real OS keychain."""
    if os.name == "nt":
        return None
    records = {}
    module = "keyring.backends.OS_X" if sys.platform == "darwin" else "keyring.backends.SecretService"
    backend_type = type("Keyring", (), {"__module__": module})

    class PasswordDeleteError(Exception):
        pass

    def delete_password(service, account):
        key = (service, account)
        if key not in records:
            raise PasswordDeleteError
        del records[key]

    fake = SimpleNamespace(
        get_keyring=lambda: backend_type(),
        set_password=lambda service, account, value: records.__setitem__(
            (service, account), value
        ),
        get_password=lambda service, account: records.get((service, account)),
        delete_password=delete_password,
    )
    monkeypatch.setitem(sys.modules, "keyring", fake)
    return records
