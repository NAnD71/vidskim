from __future__ import annotations

import base64
import binascii
import ctypes
import hashlib
import json
import os
import sys
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path
from typing import Any

from ..paths import Paths

# This is a stable storage namespace, not the displayed application name.
# Changing it would orphan existing credentials on macOS and Linux.
KEYRING_SERVICE = "vidskim"


class CredentialError(RuntimeError):
    pass


if os.name == "nt":

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def secret_storage_name() -> str:
    if os.name == "nt":
        return "Windows DPAPI (current user)"
    if sys.platform == "darwin":
        return "macOS Keychain (current user)"
    return "Linux Secret Service (current user)"


def _keyring_reference(path: Path) -> str:
    digest = hashlib.sha256(str(path.resolve()).encode("utf-8")).hexdigest()
    return f"v1:{digest}"


def _system_keyring() -> Any:
    try:
        import keyring
    except ImportError as error:
        raise CredentialError(
            f"{secret_storage_name()} support requires the 'keyring' package"
        ) from error

    try:
        backend = keyring.get_keyring()
    except Exception as error:
        raise CredentialError(
            f"Unable to initialize {secret_storage_name()}; ensure the keychain is available"
        ) from error
    def supported(candidate: Any) -> bool:
        module = type(candidate).__module__
        if sys.platform == "darwin":
            return module in {"keyring.backends.OS_X", "keyring.backends.macOS"}
        if sys.platform.startswith("linux"):
            return module in {"keyring.backends.SecretService", "keyring.backends.libsecret"}
        return False

    if type(backend).__module__ == "keyring.backends.chainer":
        # Never write through the chainer itself: it could select a plaintext backend.
        for candidate in getattr(backend, "backends", []):
            if supported(candidate):
                return candidate
    elif supported(backend):
        return keyring

    if sys.platform == "darwin":
        message = "macOS Keychain is unavailable; unlock the login keychain and retry"
    else:
        message = (
            "Linux Secret Service is unavailable; start and unlock a Secret Service provider "
            "such as GNOME Keyring or KWallet. Anonymous features do not require it."
        )
    raise CredentialError(message)


def _keyring_set(reference: str, plaintext: bytes) -> None:
    keyring = _system_keyring()
    try:
        encoded = base64.b64encode(plaintext).decode("ascii")
        keyring.set_password(KEYRING_SERVICE, reference, encoded)
    except Exception as error:
        raise CredentialError(
            f"Unable to save to {secret_storage_name()}; ensure the keychain is unlocked"
        ) from error


def _keyring_get(reference: str) -> bytes:
    keyring = _system_keyring()
    try:
        encoded = keyring.get_password(KEYRING_SERVICE, reference)
    except Exception as error:
        raise CredentialError(
            f"Unable to read from {secret_storage_name()}; ensure the keychain is unlocked"
        ) from error
    if encoded is None:
        raise CredentialError("The system keychain entry is missing; configure the secret again")
    try:
        return base64.b64decode(encoded.encode("ascii"), validate=True)
    except (ValueError, binascii.Error) as error:
        raise CredentialError("The system keychain entry is invalid; configure it again") from error


def _keyring_delete(reference: str) -> None:
    keyring = _system_keyring()
    try:
        keyring.delete_password(KEYRING_SERVICE, reference)
    except Exception as error:
        if type(error).__name__ == "PasswordDeleteError":
            return
        raise CredentialError(
            f"Unable to delete from {secret_storage_name()}; ensure the keychain is unlocked"
        ) from error


def save_secret(path: Path, plaintext: bytes) -> None:
    """Store DPAPI ciphertext or write a keyring reference before its secret."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    if os.name == "nt":
        temporary.write_bytes(_crypt_protect(plaintext, True))
        os.replace(temporary, path)
        return

    # A filesystem failure must not create an unreferenced keychain secret. If the
    # backend write fails, the non-secret reference remains available for retry/delete.
    reference = _keyring_reference(path)
    temporary.write_bytes(reference.encode("ascii"))
    temporary.chmod(0o600)
    os.replace(temporary, path)
    _keyring_set(reference, plaintext)


def read_secret(path: Path) -> bytes:
    stored = path.read_bytes()
    if os.name == "nt":
        return _crypt_protect(stored, False)
    reference = stored.decode("ascii")
    if not reference.startswith("v1:"):
        raise CredentialError("Unsupported keyring reference; configure the secret again")
    return _keyring_get(reference)


def delete_secret(path: Path) -> bool:
    if not path.exists():
        return False
    if os.name != "nt":
        _keyring_delete(path.read_bytes().decode("ascii"))
    path.unlink()
    return True


class CredentialStore:
    """OS-protected cookie storage with capability scopes. Plaintext never enters harness context."""

    ALL_SCOPES = ("subtitle", "media_hd", "member_media", "search_fallback", "comments")
    OPT_IN_SCOPES = frozenset({"media_hd", "member_media", "search_fallback", "comments"})
    ALLOWED_PURPOSES = {
        "metadata",
        "subtitle",
        "video",
        "nav",
        "media_hd",
        "member_media",
        "search_fallback",
        "comments",
    }
    MINIMAL_COOKIE_NAMES = ("SESSDATA", "DedeUserID")

    def __init__(self, paths: Paths):
        self.path = paths.credential_file
        self.policy_path = paths.credential_file.with_name("credential-policy.json")
        self.path.parent.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def parse_cookie(value: str) -> dict[str, str]:
        cookies: dict[str, str] = {}
        for part in value.replace("\r", "").replace("\n", "").split(";"):
            name, separator, content = part.strip().partition("=")
            if separator and name:
                cookies[name.strip()] = content.strip()
        if not cookies.get("SESSDATA"):
            raise CredentialError("The cookie must contain SESSDATA")
        return cookies

    def set_cookie(self, value: str) -> None:
        cookies = self.parse_cookie(value)
        # Keep only fields needed by read-only GET requests. A CSRF token is
        # deliberately not retained because this service never performs writes.
        minimal = {
            name: cookies[name] for name in self.MINIMAL_COOKIE_NAMES if cookies.get(name)
        }
        plaintext = json.dumps(minimal, ensure_ascii=False).encode("utf-8")
        save_secret(self.path, plaintext)
        policy = self._read_policy()
        policy["expired"] = False
        policy["cooldown_until"] = 0.0
        policy["scope_cooldowns"] = {}
        self._write_policy(policy)

    def clear(self) -> bool:
        deleted = delete_secret(self.path)
        if self.policy_path.exists():
            self.policy_path.unlink()
        return deleted

    def has_cookie(self) -> bool:
        return self.path.exists()

    def _read_policy(self) -> dict[str, Any]:
        if not self.policy_path.exists():
            return {}
        try:
            data = json.loads(self.policy_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _write_policy(self, payload: dict[str, Any]) -> None:
        tmp = self.policy_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(tmp, self.policy_path)

    def scopes(self) -> dict[str, bool]:
        if not self.path.exists():
            return {name: False for name in self.ALL_SCOPES}
        policy = self._read_policy()
        raw_scopes = policy.get("scopes") if isinstance(policy.get("scopes"), dict) else {}
        subtitle_on = bool(raw_scopes.get("subtitle", policy.get("auto_subtitle", False)))
        result = {name: bool(raw_scopes.get(name, False)) for name in self.ALL_SCOPES}
        result["subtitle"] = subtitle_on
        return result

    def scope_enabled(self, scope: str) -> bool:
        if scope not in self.ALL_SCOPES:
            return False
        return self.scopes().get(scope, False)

    def set_scopes(self, updates: dict[str, bool]) -> dict[str, object]:
        unknown = [name for name in updates if name not in self.ALL_SCOPES]
        if unknown:
            raise CredentialError(
                f"Unknown credential scope(s): {', '.join(unknown)}. Allowed: {', '.join(self.ALL_SCOPES)}"
            )
        policy = self._read_policy()
        raw_scopes = dict(policy.get("scopes") or {}) if isinstance(policy.get("scopes"), dict) else {}
        for name, flag in updates.items():
            raw_scopes[name] = bool(flag)
            if name == "subtitle":
                policy["auto_subtitle"] = bool(flag)
        policy["scopes"] = raw_scopes
        self._write_policy(policy)
        return self.status()

    def set_scope(self, scope: str, enabled: bool) -> dict[str, object]:
        return self.set_scopes({scope: enabled})

    def auto_subtitle_enabled(self) -> bool:
        return self.scope_enabled("subtitle")

    def qr_prompt_disabled(self) -> bool:
        return bool(self._read_policy().get("qr_prompt_disabled", False))

    def set_qr_prompt_disabled(self, disabled: bool) -> dict[str, object]:
        policy = self._read_policy()
        policy["qr_prompt_disabled"] = bool(disabled)
        self._write_policy(policy)
        return self.status()

    def set_auto_subtitle(self, enabled: bool) -> dict[str, object]:
        return self.set_scope("subtitle", enabled)

    def mark_expired(self) -> None:
        policy = self._read_policy()
        policy["expired"] = True
        policy["cooldown_until"] = 0.0
        policy["scope_cooldowns"] = {}
        self._write_policy(policy)

    def mark_cooldown(self, seconds: int = 1800, *, scope: str | None = None) -> None:
        policy = self._read_policy()
        now = time.time()
        until = now + max(1, int(seconds))
        if scope and scope in self.ALL_SCOPES:
            raw = policy.get("scope_cooldowns")
            scope_cd = dict(raw) if isinstance(raw, dict) else {}
            scope_cd = {k: float(v) for k, v in scope_cd.items() if float(v) > now}
            scope_cd[scope] = until
            policy["scope_cooldowns"] = scope_cd
            if len(scope_cd) >= 2:
                policy["cooldown_until"] = max(float(policy.get("cooldown_until") or 0.0), until)
        else:
            policy["cooldown_until"] = until
        self._write_policy(policy)

    def health(self, scope: str | None = None) -> dict[str, Any]:
        if not self.path.exists():
            return {
                "expired": False,
                "cooldown_active": False,
                "cooldown_remaining_s": 0,
                "scope_cooldowns": {},
            }
        policy = self._read_policy()
        now = time.time()
        expired = bool(policy.get("expired", False))
        global_rem = max(0, int(float(policy.get("cooldown_until") or 0.0) - now))
        raw = policy.get("scope_cooldowns")
        active_scopes: dict[str, int] = {}
        if isinstance(raw, dict):
            for k, v in raw.items():
                rem = max(0, int(float(v) - now))
                if rem > 0:
                    active_scopes[str(k)] = rem
        eff_rem = global_rem
        if scope and scope in active_scopes:
            eff_rem = max(eff_rem, active_scopes[scope])
        return {
            "expired": expired,
            "cooldown_active": eff_rem > 0,
            "cooldown_remaining_s": eff_rem,
            "scope_cooldowns": active_scopes,
        }

    def status(self) -> dict[str, object]:
        health = self.health()
        scopes = self.scopes()
        scope_cds = health["scope_cooldowns"]
        max_rem = max([int(health["cooldown_remaining_s"]), *(int(v) for v in scope_cds.values())])
        return {
            "configured": self.path.exists(),
            "auto_subtitle": scopes["subtitle"],
            "scopes": scopes,
            "qr_prompt_disabled": self.qr_prompt_disabled(),
            "expired": health["expired"],
            "cooldown_active": max_rem > 0,
            "cooldown_remaining_s": max_rem,
            "scope_cooldowns": scope_cds,
            "storage": secret_storage_name(),
            "path": str(self.path),
            "retained_fields": list(self.MINIMAL_COOKIE_NAMES),
            "write_requests_allowed": False,
        }

    def _read_cookie_dict(self, purpose: str) -> dict[str, str]:
        if purpose not in self.ALLOWED_PURPOSES:
            raise CredentialError(f"Credentials are forbidden for purpose: {purpose}")
        if purpose in self.OPT_IN_SCOPES and not self.scope_enabled(purpose):
            raise CredentialError(f"Credential scope '{purpose}' is disabled")
        if not self.path.exists():
            raise CredentialError("No Bilibili credential is configured")
        try:
            plaintext = read_secret(self.path)
            cookies = json.loads(plaintext.decode("utf-8"))
        finally:
            if "plaintext" in locals():
                plaintext = b"\0" * len(plaintext)
        return {str(k): str(v) for k, v in cookies.items() if k in self.MINIMAL_COOKIE_NAMES and v}

    def cookie_header(self, purpose: str) -> str:
        cookies = self._read_cookie_dict(purpose)
        return "; ".join(f"{name}={value}" for name, value in cookies.items())

    @contextmanager
    def netscape_cookie_file(self, directory: Path, purpose: str) -> Iterator[Path]:
        """Write an ephemeral 0600 Netscape cookie jar for yt-dlp and shred it on exit."""
        cookies = self._read_cookie_dict(purpose)
        directory.mkdir(parents=True, exist_ok=True)
        cookie_path = directory / f".bili-cookies-{uuid.uuid4().hex[:12]}.txt"
        lines = ["# Netscape HTTP Cookie File"]
        for name, value in cookies.items():
            lines.append(f".bilibili.com\tTRUE\t/\tTRUE\t0\t{name}\t{value}")
        payload = ("\n".join(lines) + "\n").encode("utf-8")
        try:
            fd = os.open(cookie_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.write(fd, payload)
            finally:
                os.close(fd)
            yield cookie_path
        finally:
            if cookie_path.exists():
                try:
                    size = cookie_path.stat().st_size
                    if size > 0:
                        cookie_path.write_bytes(b"\0" * size)
                except OSError:
                    pass
                try:
                    cookie_path.unlink(missing_ok=True)
                except OSError:
                    pass


def _crypt_protect(data: bytes, protect: bool) -> bytes:
    if os.name != "nt":
        raise CredentialError("DPAPI credential storage is only supported on Windows")
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    function = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    function.argtypes = [
        ctypes.POINTER(DATA_BLOB),
        wintypes.LPCWSTR,
        ctypes.POINTER(DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(DATA_BLOB),
    ]
    function.restype = wintypes.BOOL
    input_buffer = ctypes.create_string_buffer(data, len(data))
    input_blob = DATA_BLOB(len(data), ctypes.cast(input_buffer, ctypes.POINTER(ctypes.c_char)))
    output_blob = DATA_BLOB()
    if protect:
        arguments = (ctypes.byref(input_blob), "optogram", None, None, None, 0, ctypes.byref(output_blob))
    else:
        arguments = (ctypes.byref(input_blob), None, None, None, None, 0, ctypes.byref(output_blob))
    if not function(*arguments):
        raise ctypes.WinError()
    try:
        return ctypes.string_at(output_blob.pbData, output_blob.cbData)
    finally:
        kernel32.LocalFree(output_blob.pbData)
