"""Encrypted secret storage + output redaction for plugin settings.

Plugin `settings_schema` fields of type "secret" never live in settings.json.
Their values are stored here, keyed `plugin.<plugin>.<field>`:

- Windows: DPAPI (`CryptProtectData`, current-user scope) via ctypes -- no extra
  dependencies, works in the desktop build, the browser UI and the CLI. Other
  Windows accounts (e.g. sandbox users) can read the file but not decrypt it.
- macOS / Linux: the system keychain through `keyring` when it is installed,
  otherwise a 0600 JSON file (reported as `storage="file"` so the UI can warn).

Threat model: this protects against other OS accounts and copied disks, not
against code running as the same user. To keep secrets out of the model's
context anyway, every secret a plugin declares is registered with `redact()`,
which the agent loop applies to tool outputs and notices.
"""
from __future__ import annotations

import base64
import contextlib
import json
import os
import re
import sys
import threading
import uuid
from pathlib import Path
from typing import Any

_ENTROPY = b"codelet-secrets-v1"
_MASK = "••••"


def secret_key(plugin: str, field: str) -> str:
    return f"plugin.{plugin}.{field}"


def mask(value: str | None) -> str:
    """Preview safe to show in the UI: bullets + last 4 chars (fewer for short values)."""
    if not value:
        return ""
    tail = value[-4:] if len(value) >= 12 else value[-2:] if len(value) >= 6 else ""
    return _MASK + tail


# ---------------------------------------------------------------- DPAPI (Windows)

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    class _Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    _crypt32 = ctypes.windll.crypt32
    _kernel32 = ctypes.windll.kernel32
    _CRYPTPROTECT_UI_FORBIDDEN = 0x01

    def _blob(data: bytes) -> tuple[_Blob, Any]:
        buf = ctypes.create_string_buffer(data, len(data))
        return _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf

    def _dpapi(data: bytes, *, protect: bool) -> bytes:
        inp, _keep = _blob(data)
        ent, _keep2 = _blob(_ENTROPY)
        out = _Blob()
        fn = _crypt32.CryptProtectData if protect else _crypt32.CryptUnprotectData
        args = (ctypes.byref(inp), "codelet" if protect else None, ctypes.byref(ent),
                None, None, _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out))
        if not fn(*args):
            raise OSError(f"DPAPI {'encrypt' if protect else 'decrypt'} failed (error {ctypes.GetLastError()})")
        try:
            return ctypes.string_at(out.pbData, out.cbData)
        finally:
            _kernel32.LocalFree(out.pbData)


# ---------------------------------------------------------------- store


class SecretStore:
    """Small thread-safe key/value store for secrets. `storage` reports the backend."""

    def __init__(self, base_dir: Path | None = None, *, backend: str | None = None) -> None:
        self.base_dir = Path(base_dir) if base_dir is not None else Path.home() / ".codelet"
        self._lock = threading.Lock()
        self.storage = backend or self._pick_backend()
        # File-mtime-validated in-memory cache avoids repeated disk reads & Win32 DPAPI decrypts.
        self._cache_sig: tuple[int, int] | None = None
        self._cache_entries: dict[str, str] = {}
        self._cache_plain: dict[str, str] = {}

    @staticmethod
    def _pick_backend() -> str:
        if sys.platform == "win32":
            return "dpapi"
        try:
            import keyring  # noqa: F401
            return "keyring"
        except Exception:
            return "file"

    @property
    def path(self) -> Path:
        name = "secrets.dpapi.json" if self.storage == "dpapi" else "secrets.json"
        return self.base_dir / name

    # file-backed (dpapi / file) -------------------------------------------
    def _stat_sig(self) -> tuple[int, int] | None:
        try:
            st = self.path.stat()
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return None

    def _read(self) -> dict[str, str]:
        sig = self._stat_sig()
        if sig is None:
            self._cache_sig = None
            self._cache_entries = {}
            self._cache_plain = {}
            return {}
        if sig == self._cache_sig:
            return dict(self._cache_entries)
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            entries = data.get("entries") if isinstance(data, dict) else None
            parsed = dict(entries) if isinstance(entries, dict) else {}
        except (OSError, ValueError):
            parsed = {}
        self._cache_sig = sig
        self._cache_entries = parsed
        self._cache_plain = {}
        return dict(parsed)

    def _write(self, entries: dict[str, str]) -> None:
        self.base_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(f".{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        payload = json.dumps({"version": 1, "storage": self.storage, "entries": entries}, indent=2)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            from .persistence.session import _replace_with_retry
            _replace_with_retry(str(tmp), self.path)
        except Exception:
            with contextlib.suppress(OSError):
                tmp.unlink()
            raise
        self._cache_sig = self._stat_sig()
        self._cache_entries = dict(entries)

    def _encode(self, value: str) -> str:
        raw = value.encode("utf-8")
        if self.storage == "dpapi":
            raw = _dpapi(raw, protect=True)
        return base64.b64encode(raw).decode("ascii")

    def _decode(self, token: str) -> str:
        raw = base64.b64decode(token)
        if self.storage == "dpapi":
            raw = _dpapi(raw, protect=False)
        return raw.decode("utf-8")

    # public API ------------------------------------------------------------
    def get(self, key: str) -> str | None:
        if self.storage == "keyring":
            import keyring
            return keyring.get_password("codelet", key)
        with self._lock:
            entries = self._read()
            token = entries.get(key)
            if token is None:
                return None
            if key in self._cache_plain:
                return self._cache_plain[key]
            try:
                plain = self._decode(token)
            except Exception:
                return None                      # undecryptable (other user / corrupted): treat as unset
            self._cache_plain[key] = plain
            return plain

    def set(self, key: str, value: str) -> None:
        if not value:
            self.delete(key)
            return
        if self.storage == "keyring":
            import keyring
            keyring.set_password("codelet", key, value)
            self._index_add(key)
            return
        with self._lock:
            entries = self._read()
            entries[key] = self._encode(value)
            self._write(entries)
            self._cache_plain[key] = value

    def delete(self, key: str) -> None:
        if self.storage == "keyring":
            import keyring
            try:
                keyring.delete_password("codelet", key)
            except Exception:
                pass
            self._index_remove(key)
            return
        with self._lock:
            entries = self._read()
            if entries.pop(key, None) is not None:
                self._write(entries)
            self._cache_plain.pop(key, None)

    def has(self, key: str) -> bool:
        return self.get(key) is not None

    # keyring can't enumerate: keep a non-secret index of names in the same file
    def _index_add(self, key: str) -> None:
        with self._lock:
            entries = self._read()
            entries[key] = ""
            self._write(entries)

    def _index_remove(self, key: str) -> None:
        with self._lock:
            entries = self._read()
            if entries.pop(key, None) is not None:
                self._write(entries)


_default_store: SecretStore | None = None


def default_store() -> SecretStore:
    global _default_store
    if _default_store is None:
        _default_store = SecretStore()
    return _default_store


def set_default_store(store: SecretStore | None) -> None:
    """Tests / embedding: swap the process-wide store."""
    global _default_store
    _default_store = store


# ---------------------------------------------------------------- redaction

_redact_lock = threading.Lock()
_redact_values: set[str] = set()
_redact_re: re.Pattern[str] | None = None
_MIN_REDACT_LEN = 6                          # shorter values would mangle ordinary text


def register_redaction(value: str | None) -> None:
    """Mask `value` wherever it appears in tool outputs / notices from now on."""
    global _redact_re
    if not value or len(value) < _MIN_REDACT_LEN:
        return
    with _redact_lock:
        if value in _redact_values:
            return
        _redact_values.add(value)
        ordered = sorted(_redact_values, key=len, reverse=True)
        _redact_re = re.compile("|".join(re.escape(v) for v in ordered))


def unregister_redaction(value: str | None) -> None:
    global _redact_re
    with _redact_lock:
        _redact_values.discard(value or "")
        ordered = sorted(_redact_values, key=len, reverse=True)
        _redact_re = re.compile("|".join(re.escape(v) for v in ordered)) if ordered else None


def resolve_secret(
    key: str,
    *,
    env_var: str | None = None,
    store: SecretStore | None = None,
    redact_value: bool = True,
) -> tuple[str | None, str]:
    """Unified secret lookup: check encrypted `SecretStore` first, fall back to
    `os.environ[env_var]`, and register resolved values for output redaction."""
    st = store or default_store()
    val = st.get(key)
    source = ""
    if val:
        source = st.storage
    elif env_var:
        env_val = (os.environ.get(env_var) or "").strip()
        if env_val:
            val = env_val
            source = "env"
    if val and redact_value:
        register_redaction(val)
    return val, source


def redact(text: str) -> str:
    pattern = _redact_re
    if pattern is None or not text:
        return text
    return pattern.sub("[REDACTED]", text)
