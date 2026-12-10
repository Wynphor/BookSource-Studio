"""OS-backed system credential storage (Windows Credential Manager) with explicit session-memory fallback."""

from __future__ import annotations

from contextlib import contextmanager
import ctypes
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
from ctypes import POINTER, Structure, byref, c_ubyte, c_void_p, cast, create_string_buffer, string_at
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, Literal

if sys.platform == "win32":
    import msvcrt
else:  # pragma: no cover - non-Windows fallback
    import fcntl

from pydantic import BaseModel, ConfigDict

from .contracts import CredentialStore, InMemoryCredentialStore

CredentialBackendPreference = Literal["auto", "windows_credential_manager", "session_memory"]
CredentialStoreMode = Literal["windows_credential_manager", "session_memory", "unavailable"]

_CRED_TYPE_GENERIC = 1
_CRED_PERSIST_LOCAL_MACHINE = 2
_ERROR_NOT_FOUND = 1168
_MAX_CREDENTIAL_BLOB_BYTES = 2560


class CredentialStoreError(RuntimeError):
    """Sanitized failure raised when OS credential operations fail or backend is unavailable."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class CredentialStoreStatus(BaseModel):
    """Runtime status of the local credential store exposed safely to clients."""

    model_config = ConfigDict(extra="forbid")

    mode: CredentialStoreMode
    osBackendName: Literal["windows_credential_manager", "none"]
    osBackendAvailable: bool
    fallbackActive: bool
    warning: str | None = None
    errorCode: str | None = None


class _FILETIME(Structure):
    _fields_ = [
        ("dwLowDateTime", wintypes.DWORD),
        ("dwHighDateTime", wintypes.DWORD),
    ]


class _CREDENTIALW(Structure):
    _fields_ = [
        ("Flags", wintypes.DWORD),
        ("Type", wintypes.DWORD),
        ("TargetName", wintypes.LPWSTR),
        ("Comment", wintypes.LPWSTR),
        ("LastWritten", _FILETIME),
        ("CredentialBlobSize", wintypes.DWORD),
        ("CredentialBlob", POINTER(c_ubyte)),
        ("Persist", wintypes.DWORD),
        ("AttributeCount", wintypes.DWORD),
        ("Attributes", c_void_p),
        ("TargetAlias", wintypes.LPWSTR),
        ("UserName", wintypes.LPWSTR),
    ]


_PCREDENTIALW = POINTER(_CREDENTIALW)
_PPCREDENTIALW = POINTER(_PCREDENTIALW)


def _load_win32_advapi() -> Any:
    if sys.platform != "win32":
        raise CredentialStoreError(
            "CREDENTIAL_STORE_UNAVAILABLE",
            f"Windows Credential Manager is unavailable on platform '{sys.platform}'.",
        )
    try:
        advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    except OSError as exc:
        raise CredentialStoreError(
            "CREDENTIAL_STORE_UNAVAILABLE",
            f"Unable to load advapi32.dll: {type(exc).__name__}.",
        ) from exc

    advapi.CredWriteW.argtypes = [_PCREDENTIALW, wintypes.DWORD]
    advapi.CredWriteW.restype = wintypes.BOOL

    advapi.CredReadW.argtypes = [wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD, POINTER(_PCREDENTIALW)]
    advapi.CredReadW.restype = wintypes.BOOL

    advapi.CredDeleteW.argtypes = [wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    advapi.CredDeleteW.restype = wintypes.BOOL

    advapi.CredFree.argtypes = [c_void_p]
    advapi.CredFree.restype = None

    advapi.CredEnumerateW.argtypes = [wintypes.LPWSTR, wintypes.DWORD, POINTER(wintypes.DWORD), POINTER(_PPCREDENTIALW)]
    advapi.CredEnumerateW.restype = wintypes.BOOL
    return advapi


class WindowsCredentialManagerStore:
    """CredentialStore backed by Windows Credential Manager (advapi32 CredWriteW/CredReadW/CredDeleteW)."""

    def __init__(self, *, namespace: str = "BookSourceStudio:default") -> None:
        self._namespace = namespace.strip() or "BookSourceStudio:default"
        self._lock = threading.Lock()
        self._seen_secrets: set[str] = set()

    @property
    def namespace(self) -> str:
        return self._namespace

    def _target_name(self, credential_ref: str) -> str:
        return f"{self._namespace}:{credential_ref}"

    def register_secret_for_redaction(self, secret: str) -> None:
        if secret:
            with self._lock:
                self._seen_secrets.add(secret)

    def registered_secrets(self) -> list[str]:
        with self._lock:
            return [s for s in self._seen_secrets if s]

    @staticmethod
    def probe_available() -> tuple[bool, str | None]:
        """Check non-destructively whether Windows Credential Manager APIs work in this session."""
        if sys.platform != "win32":
            return False, f"Platform '{sys.platform}' does not support Windows Credential Manager."
        try:
            advapi = _load_win32_advapi()
        except CredentialStoreError as exc:
            return False, exc.message

        p_cred = _PCREDENTIALW()
        probe_target = "BookSourceStudio:__probe_nonexistent__"
        ok = bool(advapi.CredReadW(probe_target, _CRED_TYPE_GENERIC, 0, byref(p_cred)))
        err = ctypes.get_last_error()
        if ok and p_cred:
            advapi.CredFree(p_cred)
            return True, None
        if err == _ERROR_NOT_FOUND:
            return True, None
        return False, f"Windows Credential Manager probe failed with Win32 error {err}."

    def put_secret(self, credential_ref: str, secret: str) -> None:
        self.register_secret_for_redaction(secret)
        raw_bytes = secret.encode("utf-8")
        if len(raw_bytes) > _MAX_CREDENTIAL_BLOB_BYTES:
            raise CredentialStoreError(
                "CREDENTIAL_STORE_WRITE_FAILED",
                f"Credential exceeds Windows Credential Manager {_MAX_CREDENTIAL_BLOB_BYTES}-byte limit.",
            )
        advapi = _load_win32_advapi()
        target = self._target_name(credential_ref)
        blob_buf = create_string_buffer(raw_bytes, len(raw_bytes)) if raw_bytes else None
        blob_ptr = cast(blob_buf, POINTER(c_ubyte)) if blob_buf is not None else POINTER(c_ubyte)()

        cred = _CREDENTIALW()
        cred.Flags = 0
        cred.Type = _CRED_TYPE_GENERIC
        cred.TargetName = target
        cred.Comment = f"BookSource Studio ({self._namespace})"
        cred.CredentialBlobSize = len(raw_bytes)
        cred.CredentialBlob = blob_ptr
        cred.Persist = _CRED_PERSIST_LOCAL_MACHINE
        cred.AttributeCount = 0
        cred.Attributes = None
        cred.TargetAlias = None
        cred.UserName = "booksource-studio"

        with self._lock:
            ok = bool(advapi.CredWriteW(byref(cred), 0))
            err = ctypes.get_last_error() if not ok else 0
        if not ok:
            raise CredentialStoreError(
                "CREDENTIAL_STORE_WRITE_FAILED",
                f"Failed to persist credential '{credential_ref}' in Windows Credential Manager (winerror={err}).",
            )

    def get_secret(self, credential_ref: str) -> str | None:
        advapi = _load_win32_advapi()
        target = self._target_name(credential_ref)
        p_cred = _PCREDENTIALW()
        with self._lock:
            ok = bool(advapi.CredReadW(target, _CRED_TYPE_GENERIC, 0, byref(p_cred)))
            err = ctypes.get_last_error() if not ok else 0
            try:
                if not ok:
                    if err == _ERROR_NOT_FOUND:
                        return None
                    raise CredentialStoreError(
                        "CREDENTIAL_STORE_READ_FAILED",
                        f"Failed to read credential '{credential_ref}' from Windows Credential Manager (winerror={err}).",
                    )
                cred = p_cred.contents
                size = int(cred.CredentialBlobSize)
                if size <= 0 or not cred.CredentialBlob:
                    return ""
                secret = string_at(cred.CredentialBlob, size).decode("utf-8")
                if secret:
                    self._seen_secrets.add(secret)
                return secret
            finally:
                if p_cred:
                    advapi.CredFree(p_cred)

    def delete_secret(self, credential_ref: str) -> None:
        advapi = _load_win32_advapi()
        target = self._target_name(credential_ref)
        with self._lock:
            ok = bool(advapi.CredDeleteW(target, _CRED_TYPE_GENERIC, 0))
            err = ctypes.get_last_error() if not ok else 0
        if not ok and err != _ERROR_NOT_FOUND:
            raise CredentialStoreError(
                "CREDENTIAL_STORE_DELETE_FAILED",
                f"Failed to delete credential '{credential_ref}' from Windows Credential Manager (winerror={err}).",
            )

    @staticmethod
    def list_targets(namespace: str) -> list[str]:
        """List stored TargetNames under a given namespace prefix."""
        advapi = _load_win32_advapi()
        prefix = f"{namespace}:*"
        count = wintypes.DWORD(0)
        creds = _PPCREDENTIALW()
        ok = bool(advapi.CredEnumerateW(prefix, 0, byref(count), byref(creds)))
        err = ctypes.get_last_error()
        if not ok:
            if err == _ERROR_NOT_FOUND:
                return []
            raise CredentialStoreError(
                "CREDENTIAL_STORE_READ_FAILED",
                f"Failed to enumerate credentials (winerror={err}).",
            )
        try:
            targets: list[str] = []
            for idx in range(int(count.value)):
                item = creds[idx].contents
                if int(item.Type) == _CRED_TYPE_GENERIC and item.TargetName:
                    targets.append(str(item.TargetName))
            return targets
        finally:
            if creds:
                advapi.CredFree(creds)

    @staticmethod
    def delete_namespace(namespace: str) -> int:
        """Delete all stored generic credentials belonging to the exact namespace."""
        targets = WindowsCredentialManagerStore.list_targets(namespace)
        if not targets:
            return 0
        advapi = _load_win32_advapi()
        deleted = 0
        for target in targets:
            if target.startswith(f"{namespace}:"):
                if advapi.CredDeleteW(target, _CRED_TYPE_GENERIC, 0):
                    deleted += 1
        return deleted


@dataclass(slots=True)
class CredentialSnapshot:
    """Point-in-time non-destructive snapshot of credential values and metadata for rollback."""

    memory_secret: str | None
    os_secret: str | None
    os_read_failed: bool = False
    os_read_error_code: str | None = None
    os_quarantine_before: dict[str, str] | None = None
    os_binding_before: dict[str, str] | None = None
    memory_binding_before: dict[str, str] | None = None


class ManagedCredentialStore:
    """CredentialStore orchestrator preferring Windows Credential Manager with explicit memory opt-in."""

    def __init__(
        self,
        *,
        backend_preference: CredentialBackendPreference = "auto",
        namespace: str = "BookSourceStudio:default",
        os_store: CredentialStore | None = None,
        os_probe: Callable[[], tuple[bool, str | None]] | None = None,
        state_path: Path | None = None,
    ) -> None:
        self._namespace = namespace
        self._preference = backend_preference
        self._memory_store = InMemoryCredentialStore()
        self._os_probe = os_probe or WindowsCredentialManagerStore.probe_available
        self._os_probe_injected = os_probe is not None
        self._os_store: CredentialStore | None = os_store
        self._os_store_injected = os_store is not None
        self._state_path: Path | None = state_path
        self._lock_path: Path | None = state_path.with_suffix(".lock") if state_path is not None else None
        self._mutation_lock_path = state_path.with_suffix(".mutation.lock") if state_path is not None else None
        self._journal_path: Path | None = state_path.with_suffix(".db") if state_path is not None else None
        self._lock = threading.RLock()
        self._mutation_lock = threading.Lock()
        self._lock_depth: int = 0
        self._seen_secrets: set[str] = set()
        self._quarantined_os: dict[str, dict[str, str]] = {}
        self._volatile_os_quarantine: dict[str, tuple[dict[str, str], str | None]] = {}
        self._quarantined_memory: dict[str, dict[str, str]] = {}
        self._bindings_os: dict[str, dict[str, str]] = {}
        self._bindings_memory: dict[str, dict[str, str]] = {}
        self._os_state_corrupted: bool = False
        self._os_state_error: str | None = None
        with self._state_guard():
            self._reload_state_locked()

        if backend_preference == "session_memory":
            self._os_available, self._os_reason = self._probe_safe()
            self._mode: CredentialStoreMode = "session_memory"
        elif backend_preference == "windows_credential_manager":
            ok, reason = self._probe_safe() if (os_store is None or os_probe is not None) else (True, None)
            self._os_available = ok
            self._os_reason = reason
            if ok:
                if self._os_store is None:
                    self._os_store = WindowsCredentialManagerStore(namespace=namespace)
                self._mode = "windows_credential_manager"
            else:
                self._mode = "unavailable"
        else:  # auto: prefer OS store, never silently drop to volatile memory without user choice
            ok, reason = self._probe_safe() if (os_store is None or os_probe is not None) else (True, None)
            self._os_available = ok
            self._os_reason = reason
            if ok:
                if self._os_store is None:
                    self._os_store = WindowsCredentialManagerStore(namespace=namespace)
                self._mode = "windows_credential_manager"
            else:
                self._mode = "unavailable"

    @staticmethod
    @contextmanager
    def _file_guard(path: Path) -> Iterator[None]:
        lock_fd: int | None = None
        acquired = False
        try:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                lock_fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_BINARY", 0), 0o600)
                if os.fstat(lock_fd).st_size < 1:
                    os.write(lock_fd, b"\0")
                deadline = time.monotonic() + 10.0
                while True:
                    try:
                        if sys.platform == "win32":
                            os.lseek(lock_fd, 0, os.SEEK_SET)
                            msvcrt.locking(lock_fd, msvcrt.LK_NBLCK, 1)
                        else:  # pragma: no cover
                            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        acquired = True
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise
                        time.sleep(0.01)
            except OSError as exc:
                raise CredentialStoreError(
                    "CREDENTIAL_STATE_LOCK_UNAVAILABLE",
                    "Could not acquire the shared credential lock. Please retry.",
                ) from exc
            yield
        finally:
            if lock_fd is not None:
                if acquired:
                    try:
                        if sys.platform == "win32":
                            os.lseek(lock_fd, 0, os.SEEK_SET)
                            msvcrt.locking(lock_fd, msvcrt.LK_UNLCK, 1)
                        else:  # pragma: no cover
                            fcntl.flock(lock_fd, fcntl.LOCK_UN)
                    except OSError:
                        pass
                try:
                    os.close(lock_fd)
                except OSError:
                    pass

    @contextmanager
    def _state_guard(self) -> Iterator[None]:
        with self._lock:
            if self._lock_depth or self._lock_path is None:
                yield
                return
            with self._file_guard(self._lock_path):
                self._lock_depth += 1
                try:
                    yield
                finally:
                    self._lock_depth -= 1

    @contextmanager
    def mutation_guard(self) -> Iterator[None]:
        """Serialize Provider mutations from the database read through credential finalization."""
        with self._mutation_lock:
            if self._mutation_lock_path is None:
                yield
                return
            # Readers still use the short state lock to observe durable in-progress intents.
            with self._file_guard(self._mutation_lock_path):
                yield

    @staticmethod
    def _quarantine_rank(state: str) -> int:
        if state == "pending_delete":
            return 3
        if state == "inconsistent":
            return 2
        if state == "pending_write":
            return 1
        return 0

    def _journal_connect_locked(self) -> sqlite3.Connection:
        assert self._journal_path is not None
        self._journal_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self._journal_path), timeout=5.0)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS os_quarantine ("
            "credential_ref TEXT PRIMARY KEY, "
            "state TEXT NOT NULL, "
            "reason TEXT NOT NULL, "
            "updated_at TEXT NOT NULL)"
        )
        return conn

    def _journal_read_all_locked(self) -> dict[str, dict[str, str]]:
        if self._journal_path is None:
            return {}
        if not self._journal_path.exists() and not self._journal_path.is_symlink():
            return {}
        if not self._journal_path.is_file():
            raise ValueError("Credential state journal path is not a regular file.")
        conn = sqlite3.connect(str(self._journal_path), timeout=5.0)
        try:
            conn.execute("PRAGMA busy_timeout=5000")
            tbl = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='os_quarantine'"
            ).fetchone()
            if tbl is None:
                return {}
            rows = conn.execute(
                "SELECT credential_ref, state, reason, updated_at FROM os_quarantine"
            ).fetchall()
            out: dict[str, dict[str, str]] = {}
            for ref, st, reason, updated_at in rows:
                if not isinstance(ref, str) or st not in ("pending_delete", "inconsistent", "pending_write"):
                    raise ValueError("Credential state journal contains invalid entry.")
                out[ref] = {
                    "state": st,
                    "reason": str(reason or ""),
                    "updatedAt": str(updated_at or ""),
                }
            return out
        finally:
            conn.close()

    def _journal_upsert_locked(
        self, credential_ref: str, state: str, reason: str, updated_at: str
    ) -> None:
        if self._journal_path is None:
            return
        try:
            conn = self._journal_connect_locked()
            try:
                conn.execute(
                    "INSERT INTO os_quarantine (credential_ref, state, reason, updated_at) "
                    "VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(credential_ref) DO UPDATE SET "
                    "state=excluded.state, reason=excluded.reason, updated_at=excluded.updated_at",
                    (credential_ref, state, reason, updated_at),
                )
                conn.commit()
            finally:
                conn.close()
        except Exception as exc:
            raise CredentialStoreError(
                "CREDENTIAL_STATE_PERSISTENCE_FAILED",
                f"Failed to persist backup credential journal ({type(exc).__name__}).",
            ) from exc

    def _journal_delete_locked(self, credential_ref: str) -> None:
        if self._journal_path is None:
            return
        if not self._journal_path.exists() and not self._journal_path.is_symlink():
            return
        try:
            conn = self._journal_connect_locked()
            try:
                conn.execute("DELETE FROM os_quarantine WHERE credential_ref = ?", (credential_ref,))
                conn.commit()
            finally:
                conn.close()
        except Exception as exc:
            raise CredentialStoreError(
                "CREDENTIAL_STATE_PERSISTENCE_FAILED",
                f"Failed to clear backup credential journal ({type(exc).__name__}).",
            ) from exc

    def _reload_state_locked(self) -> None:
        self._os_state_corrupted = False
        self._os_state_error = None
        cleaned: dict[str, dict[str, str]] = {}
        cleaned_bindings: dict[str, dict[str, str]] = {}

        if self._state_path is not None and (self._state_path.exists() or self._state_path.is_symlink()):
            try:
                if not self._state_path.is_file():
                    raise ValueError("Credential state path is not a regular file.")
                raw = json.loads(self._state_path.read_text(encoding="utf-8"))
            except Exception as exc:
                self._os_state_corrupted = True
                self._os_state_error = f"Credential state file unreadable or corrupted ({type(exc).__name__})."
                return
            if not isinstance(raw, dict) or raw.get("version") != 1:
                self._os_state_corrupted = True
                self._os_state_error = "Credential state file has invalid header or version."
                return
            os_entries = raw.get("os")
            if not isinstance(os_entries, dict):
                self._os_state_corrupted = True
                self._os_state_error = "Credential state file has invalid 'os' map."
                return
            for ref, entry in os_entries.items():
                if not isinstance(ref, str) or not isinstance(entry, dict):
                    self._os_state_corrupted = True
                    self._os_state_error = "Credential state file contains malformed quarantine entry."
                    return
                st = entry.get("state")
                if st not in ("pending_delete", "inconsistent", "pending_write"):
                    self._os_state_corrupted = True
                    self._os_state_error = "Credential state file contains unknown quarantine state."
                    return
                cleaned[ref] = {
                    "state": st,
                    "reason": str(entry.get("reason") or ""),
                    "updatedAt": str(entry.get("updatedAt") or ""),
                }
            bindings_raw = raw.get("bindings")
            if bindings_raw is not None:
                if not isinstance(bindings_raw, dict):
                    self._os_state_corrupted = True
                    self._os_state_error = "Credential state file contains invalid 'bindings' section."
                    return
                os_b = bindings_raw.get("os")
                if os_b is not None:
                    if not isinstance(os_b, dict):
                        self._os_state_corrupted = True
                        self._os_state_error = "Credential state file contains invalid 'bindings.os' map."
                        return
                    for ref, item in os_b.items():
                        if not isinstance(ref, str) or not isinstance(item, dict):
                            self._os_state_corrupted = True
                            self._os_state_error = "Credential state file contains malformed binding entry."
                            return
                        cleaned_bindings[ref] = {
                            "endpoint": str(item.get("endpoint") or ""),
                            "kind": str(item.get("kind") or ""),
                            "credentialVersion": str(item.get("credentialVersion") or ""),
                        }

        try:
            journal_entries = self._journal_read_all_locked()
        except Exception as exc:
            self._os_state_corrupted = True
            self._os_state_error = f"Credential state journal unreadable or corrupted ({type(exc).__name__})."
            return

        for ref, j_entry in journal_entries.items():
            existing = cleaned.get(ref)
            if existing is None or self._quarantine_rank(j_entry["state"]) >= self._quarantine_rank(existing["state"]):
                cleaned[ref] = dict(j_entry)

        for ref, (entry, previous_version) in list(self._volatile_os_quarantine.items()):
            existing = cleaned.get(ref)
            version = cleaned_bindings.get(ref, {}).get("credentialVersion")
            # A new committed binding with no pending record supersedes an undurable local failure.
            if existing is None and version and version != previous_version:
                del self._volatile_os_quarantine[ref]
            elif existing is None or self._quarantine_rank(entry["state"]) >= self._quarantine_rank(existing["state"]):
                cleaned[ref] = dict(entry)

        self._quarantined_os = cleaned
        self._bindings_os = cleaned_bindings

    def _save_quarantine_state_locked(self) -> None:
        if self._state_path is None:
            return
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps(
                {"version": 1, "os": self._quarantined_os, "bindings": {"os": self._bindings_os}},
                ensure_ascii=False,
                sort_keys=True,
            )
            fd, tmp_name = tempfile.mkstemp(prefix=".cred_state_", suffix=".tmp", dir=str(self._state_path.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(payload)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp_name, self._state_path)
            finally:
                if os.path.exists(tmp_name):
                    try:
                        os.unlink(tmp_name)
                    except OSError:
                        pass
        except Exception as exc:
            raise CredentialStoreError(
                "CREDENTIAL_STATE_PERSISTENCE_FAILED",
                f"Failed to persist credential state file ({type(exc).__name__}).",
            ) from exc

    @property
    def state_path(self) -> Path | None:
        return self._state_path

    def _probe_safe(self) -> tuple[bool, str | None]:
        try:
            return self._os_probe()
        except Exception as exc:
            return False, f"Credential store probe failed: {type(exc).__name__}"

    @property
    def namespace(self) -> str:
        return self._namespace

    def status(self) -> CredentialStoreStatus:
        with self._state_guard():
            if self._state_path is not None:
                self._reload_state_locked()
            os_avail = self._os_available
            mode = self._mode
            reason = self._os_reason
            corrupted = self._os_state_corrupted
            corrupt_err = self._os_state_error
        if mode == "windows_credential_manager":
            return CredentialStoreStatus(
                mode="windows_credential_manager",
                osBackendName="windows_credential_manager" if os_avail else "none",
                osBackendAvailable=os_avail and not corrupted,
                fallbackActive=False,
                warning=(corrupt_err or "凭据状态文件损坏或不可读，已锁定系统凭据以防使用过期/待清理密钥。") if corrupted else None,
                errorCode="CREDENTIAL_STATE_CORRUPTED" if corrupted else None,
            )
        if mode == "session_memory":
            warn = (
                "已启用会话内存凭据模式：API Key 仅保留在当前引擎进程内存中，完全退出引擎后将清除，需重新录入。"
                if os_avail
                else "系统凭据存储不可用，已按用户选择启用会话内存模式（仅当前会话有效，重启需重录）。"
            )
            return CredentialStoreStatus(
                mode="session_memory",
                osBackendName="windows_credential_manager" if os_avail else "none",
                osBackendAvailable=os_avail and not corrupted,
                fallbackActive=True,
                warning=warn,
                errorCode="CREDENTIAL_STATE_CORRUPTED" if corrupted else None,
            )
        return CredentialStoreStatus(
            mode="unavailable",
            osBackendName="windows_credential_manager" if sys.platform == "win32" else "none",
            osBackendAvailable=False,
            fallbackActive=False,
            warning=corrupt_err if corrupted else (reason or "Windows 系统凭据存储不可用，请选择切换为会话内存模式后再写入 API Key。"),
            errorCode="CREDENTIAL_STATE_CORRUPTED" if corrupted else "CREDENTIAL_STORE_UNAVAILABLE",
        )

    def set_mode(self, mode: Literal["windows_credential_manager", "session_memory"]) -> CredentialStoreStatus:
        need_probe = self._os_store is None or self._os_probe_injected
        if mode == "session_memory":
            ok, reason = self._probe_safe() if need_probe else (True, None)
            with self._lock:
                self._os_available = ok
                self._os_reason = reason
                self._mode = "session_memory"
            return self.status()

        ok, reason = self._probe_safe() if need_probe else (True, None)
        with self._lock:
            self._os_available = ok
            self._os_reason = reason
            if not ok:
                self._mode = "unavailable"
                raise CredentialStoreError(
                    "CREDENTIAL_STORE_UNAVAILABLE",
                    reason or "Windows Credential Manager is unavailable; select session_memory mode instead.",
                )
            if self._os_store is None:
                self._os_store = WindowsCredentialManagerStore(namespace=self._namespace)
            self._mode = "windows_credential_manager"
        return self.status()

    def register_secret_for_redaction(self, secret: str) -> None:
        if secret:
            with self._lock:
                self._seen_secrets.add(secret)

    def registered_secrets(self) -> list[str]:
        secrets: set[str] = set()
        with self._lock:
            secrets.update(self._seen_secrets)
            os_store = self._os_store
        secrets.update(self._memory_store.registered_secrets())
        if os_store is not None and hasattr(os_store, "registered_secrets"):
            secrets.update(os_store.registered_secrets())  # type: ignore[attr-defined]
        return [s for s in secrets if s]

    def get_quarantine_state(
        self, credential_ref: str, *, mode: CredentialStoreMode | None = None
    ) -> Literal["pending_delete", "inconsistent", "state_corrupted"] | None:
        with self._state_guard():
            if self._state_path is not None:
                self._reload_state_locked()
            eff_mode = mode or self._mode
            corrupted = self._os_state_corrupted
            if eff_mode == "session_memory":
                entry = self._quarantined_memory.get(credential_ref)
                if entry is not None:
                    st = entry.get("state")
                    return "inconsistent" if st == "pending_write" else st  # type: ignore[return-value]
                if self._memory_store.get_secret(credential_ref) is None:
                    if corrupted:
                        return "state_corrupted"
                    os_entry = self._quarantined_os.get(credential_ref)
                    if os_entry is not None:
                        st = os_entry.get("state")
                        return "inconsistent" if st == "pending_write" else st  # type: ignore[return-value]
                return None
            if corrupted:
                return "state_corrupted"
            os_entry = self._quarantined_os.get(credential_ref)
            if os_entry is not None:
                st = os_entry.get("state")
                return "inconsistent" if st == "pending_write" else st  # type: ignore[return-value]
            return None

    def mark_quarantined(
        self,
        credential_ref: str,
        state: Literal["pending_delete", "inconsistent"],
        reason: str = "",
        *,
        backend: Literal["windows_credential_manager", "session_memory", "all"] | None = None,
    ) -> None:
        record = {"state": state, "reason": reason, "updatedAt": str(int(time.time()))}
        with self._state_guard():
            if self._state_path is not None:
                self._reload_state_locked()
            target = backend or ("session_memory" if self._mode == "session_memory" else "windows_credential_manager")
            if target in ("session_memory", "all"):
                self._quarantined_memory[credential_ref] = dict(record)
            if target in ("windows_credential_manager", "all"):
                self._quarantined_os[credential_ref] = dict(record)
                journal_saved = False
                try:
                    self._journal_upsert_locked(credential_ref, state, reason, record["updatedAt"])
                    journal_saved = self._journal_path is not None
                except CredentialStoreError:
                    pass
                try:
                    self._save_quarantine_state_locked()
                except CredentialStoreError:
                    if journal_saved:
                        self._volatile_os_quarantine.pop(credential_ref, None)
                    else:
                        version = self._bindings_os.get(credential_ref, {}).get("credentialVersion")
                        self._volatile_os_quarantine[credential_ref] = (dict(record), version)
                    raise
                self._volatile_os_quarantine.pop(credential_ref, None)

    def clear_quarantine(
        self,
        credential_ref: str,
        *,
        backend: Literal["windows_credential_manager", "session_memory", "all"] | None = None,
    ) -> None:
        with self._state_guard():
            if self._state_path is not None:
                self._reload_state_locked()
            target = backend or ("session_memory" if self._mode == "session_memory" else "windows_credential_manager")
            if target in ("session_memory", "all"):
                self._quarantined_memory.pop(credential_ref, None)
            if target in ("windows_credential_manager", "all"):
                removed = self._quarantined_os.pop(credential_ref, None)
                if removed is not None:
                    self._save_quarantine_state_locked()
                self._journal_delete_locked(credential_ref)
                self._volatile_os_quarantine.pop(credential_ref, None)

    def begin_os_write_intent(
        self, credential_ref: str, reason: str = "PROVIDER_UPDATE_IN_PROGRESS"
    ) -> dict[str, str] | None:
        """Persist a fail-closed write-ahead intent before mutating OS credential storage."""
        with self._state_guard():
            if self._mode != "windows_credential_manager":
                return None
            if self._state_path is not None:
                self._reload_state_locked()
            if self._os_state_corrupted:
                raise CredentialStoreError(
                    "CREDENTIAL_STATE_CORRUPTED",
                    self._os_state_error or "Credential state file is corrupted; refusing OS credential write.",
                )
            prev_entry = dict(self._quarantined_os[credential_ref]) if credential_ref in self._quarantined_os else None
            intent_entry = {
                "state": "pending_write",
                "reason": reason,
                "updatedAt": str(int(time.time())),
            }
            self._quarantined_os[credential_ref] = dict(intent_entry)
            try:
                self._save_quarantine_state_locked()
                self._journal_upsert_locked(
                    credential_ref,
                    "pending_write",
                    reason,
                    intent_entry["updatedAt"],
                )
            except CredentialStoreError:
                if prev_entry is not None:
                    self._quarantined_os[credential_ref] = prev_entry
                    try:
                        self._save_quarantine_state_locked()
                    except CredentialStoreError:
                        pass
                else:
                    self._quarantined_os.pop(credential_ref, None)
                    try:
                        self._save_quarantine_state_locked()
                    except CredentialStoreError:
                        pass
                raise
            return prev_entry

    def abort_os_write_intent(self, credential_ref: str, previous_quarantine: dict[str, str] | None) -> None:
        """Clear or restore prior OS quarantine state after a successfully rolled back DB commit failure."""
        with self._state_guard():
            if self._mode != "windows_credential_manager":
                return
            if self._state_path is not None:
                self._reload_state_locked()
            if previous_quarantine is not None:
                self._quarantined_os[credential_ref] = dict(previous_quarantine)
            else:
                self._quarantined_os.pop(credential_ref, None)
            self._save_quarantine_state_locked()
            if previous_quarantine is not None:
                self._journal_upsert_locked(
                    credential_ref,
                    previous_quarantine.get("state", "inconsistent"),
                    previous_quarantine.get("reason", ""),
                    previous_quarantine.get("updatedAt", str(int(time.time()))),
                )
            else:
                self._journal_delete_locked(credential_ref)
            self._volatile_os_quarantine.pop(credential_ref, None)

    def get_credential_binding(
        self, credential_ref: str, *, mode: CredentialStoreMode | None = None
    ) -> dict[str, str] | None:
        with self._state_guard():
            if self._state_path is not None:
                self._reload_state_locked()
            eff_mode = mode or self._mode
            if eff_mode == "session_memory":
                b = self._bindings_memory.get(credential_ref)
                return dict(b) if b is not None else None
            if eff_mode == "windows_credential_manager":
                b = self._bindings_os.get(credential_ref)
                return dict(b) if b is not None else None
            return None

    def get_credential_version(
        self, credential_ref: str, *, mode: CredentialStoreMode | None = None
    ) -> str | None:
        with self._state_guard():
            if self._state_path is not None:
                self._reload_state_locked()
            eff_mode = mode or self._mode
            if eff_mode == "session_memory":
                b = self._bindings_memory.get(credential_ref)
                if b and b.get("credentialVersion"):
                    return b["credentialVersion"]
            elif eff_mode == "windows_credential_manager":
                b = self._bindings_os.get(credential_ref)
                if b and b.get("credentialVersion"):
                    return b["credentialVersion"]
        try:
            secret = self.get_secret(credential_ref)
        except CredentialStoreError:
            return None
        if not secret:
            return None
        return hashlib.sha256(secret.encode("utf-8")).hexdigest()[:16]

    def anchor_credential_binding(
        self,
        credential_ref: str,
        *,
        endpoint: str,
        kind: str,
        backend: Literal["windows_credential_manager", "session_memory", "all"] = "all",
        only_if_os_secret_exists: bool = False,
    ) -> None:
        """Anchor an un-bound credential to its historical (or sentinel) target before editing metadata."""
        with self._state_guard():
            if self._state_path is not None:
                self._reload_state_locked()
            if backend in ("session_memory", "all"):
                if credential_ref not in self._bindings_memory:
                    mem_sec = self._memory_store.get_secret(credential_ref)
                    if mem_sec is not None:
                        ver = hashlib.sha256(mem_sec.encode("utf-8")).hexdigest()[:16]
                        self._bindings_memory[credential_ref] = {
                            "endpoint": endpoint,
                            "kind": kind,
                            "credentialVersion": ver,
                        }
            if backend in ("windows_credential_manager", "all"):
                if self._os_state_corrupted:
                    raise CredentialStoreError(
                        "CREDENTIAL_STATE_CORRUPTED",
                        self._os_state_error or "Credential state file is corrupted.",
                    )
                if credential_ref not in self._bindings_os:
                    should_anchor = True
                    ver = ""
                    if only_if_os_secret_exists:
                        should_anchor = False
                        os_store = self._os_store
                        if sys.platform == "win32" or os_store is not None:
                            ok = True
                            if os_store is None or not self._os_store_injected or self._os_probe_injected:
                                ok, _ = self._probe_safe()
                                if ok and os_store is None:
                                    os_store = WindowsCredentialManagerStore(namespace=self._namespace)
                                    self._os_store = os_store
                            if not ok or os_store is None:
                                should_anchor = True
                            else:
                                try:
                                    sec = os_store.get_secret(credential_ref)
                                    if sec:
                                        should_anchor = True
                                        self._seen_secrets.add(sec)
                                        ver = hashlib.sha256(sec.encode("utf-8")).hexdigest()[:16]
                                except CredentialStoreError:
                                    should_anchor = True
                    if should_anchor:
                        self._bindings_os[credential_ref] = {
                            "endpoint": endpoint,
                            "kind": kind,
                            "credentialVersion": ver,
                        }
                        try:
                            self._save_quarantine_state_locked()
                        except CredentialStoreError:
                            self._bindings_os.pop(credential_ref, None)
                            raise

    def commit_credential_binding(
        self,
        credential_ref: str,
        *,
        endpoint: str,
        kind: str,
        clear_quarantine: bool = True,
        rotate_version: bool = True,
    ) -> str:
        """Bind the active backend's credential to a committed provider endpoint/kind and optional new version."""
        with self._state_guard():
            if self._state_path is not None:
                self._reload_state_locked()
            mode = self._mode
            if mode == "session_memory":
                prev = self._bindings_memory.get(credential_ref) or {}
                ver = (
                    hashlib.sha256(f"{credential_ref}:{time.time_ns()}:{len(self._seen_secrets)}".encode("utf-8")).hexdigest()[:16]
                    if (rotate_version or not prev.get("credentialVersion"))
                    else prev["credentialVersion"]
                )
                self._bindings_memory[credential_ref] = {
                    "endpoint": endpoint,
                    "kind": kind,
                    "credentialVersion": ver,
                }
                if clear_quarantine:
                    self._quarantined_memory.pop(credential_ref, None)
                return ver

            if self._os_state_corrupted:
                raise CredentialStoreError(
                    "CREDENTIAL_STATE_CORRUPTED",
                    self._os_state_error or "Credential state file is corrupted.",
                )
            prev_os = self._bindings_os.get(credential_ref) or {}
            ver = (
                hashlib.sha256(f"{credential_ref}:{time.time_ns()}:{len(self._seen_secrets)}".encode("utf-8")).hexdigest()[:16]
                if (rotate_version or not prev_os.get("credentialVersion"))
                else prev_os["credentialVersion"]
            )
            self._bindings_os[credential_ref] = {
                "endpoint": endpoint,
                "kind": kind,
                "credentialVersion": ver,
            }
            if clear_quarantine:
                self._quarantined_os.pop(credential_ref, None)
            persisted_version = prev_os.get("credentialVersion")
            try:
                self._save_quarantine_state_locked()
                persisted_version = ver
                if clear_quarantine:
                    self._journal_delete_locked(credential_ref)
            except CredentialStoreError as exc:
                inc = {
                    "state": "inconsistent",
                    "reason": exc.code,
                    "updatedAt": str(int(time.time())),
                }
                self._quarantined_os[credential_ref] = dict(inc)
                try:
                    self._journal_upsert_locked(credential_ref, "inconsistent", exc.code, inc["updatedAt"])
                except CredentialStoreError:
                    self._volatile_os_quarantine[credential_ref] = (dict(inc), persisted_version)
                else:
                    self._volatile_os_quarantine.pop(credential_ref, None)
                raise
            if clear_quarantine:
                self._volatile_os_quarantine.pop(credential_ref, None)
            return ver

    def prime_redaction_secrets(self, credential_refs: list[str] | None = None) -> None:
        """Load readable persistent OS secrets (and memory secrets) for redaction only, regardless of active mode."""
        for s in self._memory_store.registered_secrets():
            if s:
                with self._lock:
                    self._seen_secrets.add(s)

        with self._lock:
            os_store = self._os_store
            os_store_injected = self._os_store_injected
            os_probe_injected = self._os_probe_injected

        if os_store is None and sys.platform == "win32":
            ok, _ = self._probe_safe()
            if ok:
                os_store = WindowsCredentialManagerStore(namespace=self._namespace)
                with self._lock:
                    if self._os_store is None:
                        self._os_store = os_store
        elif os_store is not None and not os_store_injected and os_probe_injected:
            ok, _ = self._probe_safe()
            if not ok:
                os_store = None

        if os_store is None:
            return

        refs_to_check: set[str] = set(credential_refs or [])
        if isinstance(os_store, WindowsCredentialManagerStore):
            try:
                prefix = f"{self._namespace}:"
                for target in WindowsCredentialManagerStore.list_targets(self._namespace):
                    if target.startswith(prefix):
                        refs_to_check.add(target[len(prefix) :])
            except CredentialStoreError:
                pass

        for ref in refs_to_check:
            try:
                secret = os_store.get_secret(ref)
            except CredentialStoreError:
                secret = None
            if secret:
                with self._lock:
                    self._seen_secrets.add(secret)

    def put_secret(self, credential_ref: str, secret: str, *, clear_quarantine: bool = True) -> None:
        if secret:
            with self._lock:
                self._seen_secrets.add(secret)
        with self._state_guard():
            if self._state_path is not None:
                self._reload_state_locked()
            mode = self._mode
            os_store = self._os_store
            reason = self._os_reason
            corrupted = self._os_state_corrupted
            corrupt_err = self._os_state_error
            if mode == "unavailable":
                raise CredentialStoreError(
                    "CREDENTIAL_STATE_CORRUPTED" if corrupted else "CREDENTIAL_STORE_UNAVAILABLE",
                    (corrupt_err or "Credential state file is corrupted.")
                    if corrupted
                    else (reason or "System credential store is unavailable. Enable session_memory mode explicitly to store keys."),
                )
            if mode == "session_memory":
                self._memory_store.put_secret(credential_ref, secret)
                if clear_quarantine:
                    self._quarantined_memory.pop(credential_ref, None)
                return
            if corrupted:
                raise CredentialStoreError(
                    "CREDENTIAL_STATE_CORRUPTED",
                    corrupt_err or "Credential state file is corrupted; refusing OS credential write.",
                )
            if os_store is None:
                raise CredentialStoreError("CREDENTIAL_STORE_UNAVAILABLE", "System credential store backend is not initialized.")
            os_store.put_secret(credential_ref, secret)
            if clear_quarantine:
                self.clear_quarantine(credential_ref, backend="windows_credential_manager")

    def get_secret(self, credential_ref: str) -> str | None:
        with self._state_guard():
            mode = self._mode
            if mode == "unavailable":
                return None
            if mode == "session_memory":
                if credential_ref in self._quarantined_memory:
                    return None
                val = self._memory_store.get_secret(credential_ref)
            else:
                if self._state_path is not None:
                    self._reload_state_locked()
                if self._os_state_corrupted or credential_ref in self._quarantined_os:
                    return None
                os_store = self._os_store
                if os_store is None:
                    return None
                val = os_store.get_secret(credential_ref)
            if val:
                self._seen_secrets.add(val)
            return val

    def rollback_put_secret(self, credential_ref: str, previous_secret: str | None) -> None:
        """Compensate active backend after an external commit failure following put_secret."""
        with self._state_guard():
            mode = self._mode
            os_store = self._os_store
            if mode == "session_memory":
                if previous_secret is not None:
                    self._memory_store.put_secret(credential_ref, previous_secret)
                else:
                    self._memory_store.delete_secret(credential_ref)
                return
            if os_store is None:
                raise CredentialStoreError("CREDENTIAL_STORE_UNAVAILABLE", "System credential store backend is not initialized.")
            if previous_secret is not None:
                os_store.put_secret(credential_ref, previous_secret)
            else:
                os_store.delete_secret(credential_ref)

    def snapshot_all_secrets(self, credential_ref: str) -> CredentialSnapshot:
        """Read current memory and OS copies & bindings non-destructively (even cold-started in session_memory)."""
        with self._state_guard():
            if self._state_path is not None:
                self._reload_state_locked()
            mem_val = self._memory_store.get_secret(credential_ref)
            mem_binding = dict(self._bindings_memory[credential_ref]) if credential_ref in self._bindings_memory else None
            os_store = self._os_store
            os_store_injected = self._os_store_injected
            os_probe_injected = self._os_probe_injected
            corrupted = self._os_state_corrupted
            os_quarantine_before = (
                dict(self._quarantined_os[credential_ref]) if credential_ref in self._quarantined_os else None
            )
            os_binding_before = (
                dict(self._bindings_os[credential_ref]) if credential_ref in self._bindings_os else None
            )

            os_val: str | None = None
            os_read_failed = False
            os_read_error_code: str | None = None

            if corrupted:
                os_read_failed = True
                os_read_error_code = "CREDENTIAL_STATE_CORRUPTED"
            elif sys.platform == "win32" or os_store is not None:
                if os_store is None or not os_store_injected or os_probe_injected:
                    ok, _ = self._probe_safe()
                    if not ok:
                        os_read_failed = True
                        os_read_error_code = "CREDENTIAL_STORE_UNAVAILABLE"
                    elif os_store is None:
                        os_store = WindowsCredentialManagerStore(namespace=self._namespace)
                        self._os_store = os_store
                if not os_read_failed and os_store is not None:
                    try:
                        os_val = os_store.get_secret(credential_ref)
                    except CredentialStoreError as exc:
                        os_val = None
                        os_read_failed = True
                        os_read_error_code = exc.code

            for val in (mem_val, os_val):
                if val:
                    self._seen_secrets.add(val)

            return CredentialSnapshot(
                memory_secret=mem_val,
                os_secret=os_val,
                os_read_failed=os_read_failed,
                os_read_error_code=os_read_error_code,
                os_quarantine_before=os_quarantine_before,
                os_binding_before=os_binding_before,
                memory_binding_before=mem_binding,
            )

    def restore_all_secrets(self, credential_ref: str, snapshot: CredentialSnapshot) -> None:
        """Restore captured memory and OS copies & bindings after a failed DB delete commit."""
        if snapshot.os_read_failed:
            raise CredentialStoreError(
                snapshot.os_read_error_code or "CREDENTIAL_RESTORE_UNAVAILABLE",
                f"Cannot safely restore OS credential '{credential_ref}': initial read failed ({snapshot.os_read_error_code}).",
            )
        with self._state_guard():
            if self._state_path is not None:
                self._reload_state_locked()
            if snapshot.memory_secret is not None:
                self._memory_store.put_secret(credential_ref, snapshot.memory_secret)
                self._quarantined_memory.pop(credential_ref, None)
                if snapshot.memory_binding_before is not None:
                    self._bindings_memory[credential_ref] = dict(snapshot.memory_binding_before)

            os_store = self._os_store
            if snapshot.os_secret is not None:
                if os_store is None:
                    raise CredentialStoreError("CREDENTIAL_STORE_UNAVAILABLE", "System credential store backend is not initialized.")
                os_store.put_secret(credential_ref, snapshot.os_secret)
                if snapshot.os_quarantine_before is not None:
                    self._quarantined_os[credential_ref] = dict(snapshot.os_quarantine_before)
                else:
                    self._quarantined_os.pop(credential_ref, None)
                if snapshot.os_binding_before is not None:
                    self._bindings_os[credential_ref] = dict(snapshot.os_binding_before)
                self._save_quarantine_state_locked()
                if snapshot.os_quarantine_before is not None:
                    self._journal_upsert_locked(
                        credential_ref,
                        snapshot.os_quarantine_before.get("state", "inconsistent"),
                        snapshot.os_quarantine_before.get("reason", ""),
                        snapshot.os_quarantine_before.get("updatedAt", str(int(time.time()))),
                    )
                else:
                    self._journal_delete_locked(credential_ref)
                self._volatile_os_quarantine.pop(credential_ref, None)

    def delete_secret(self, credential_ref: str) -> None:
        """Delete credential copies across BOTH session memory and OS credential store with WAL pending_delete."""
        with self._state_guard():
            if self._state_path is not None:
                self._reload_state_locked()

            has_os = sys.platform == "win32" or self._os_store is not None
            if has_os and self._os_state_corrupted:
                raise CredentialStoreError(
                    "CREDENTIAL_STATE_CORRUPTED",
                    self._os_state_error or "Credential state file is corrupted; refusing OS credential delete.",
                )

            now_ts = str(int(time.time()))
            prev_os_q = dict(self._quarantined_os[credential_ref]) if credential_ref in self._quarantined_os else None
            pending_entry = {
                "state": "pending_delete",
                "reason": "DELETE_IN_PROGRESS",
                "updatedAt": now_ts,
            }
            journal_ok = True
            json_ok = True
            state_write_exc: CredentialStoreError | None = None

            if has_os:
                self._quarantined_os[credential_ref] = dict(pending_entry)
                if self._journal_path is not None:
                    try:
                        self._journal_upsert_locked(credential_ref, "pending_delete", "DELETE_IN_PROGRESS", now_ts)
                    except CredentialStoreError:
                        journal_ok = False
                if self._state_path is not None:
                    try:
                        self._save_quarantine_state_locked()
                    except CredentialStoreError as exc:
                        json_ok = False
                        state_write_exc = exc
                if self._state_path is not None and not journal_ok and not json_ok:
                    if prev_os_q is not None:
                        self._quarantined_os[credential_ref] = prev_os_q
                    else:
                        self._quarantined_os.pop(credential_ref, None)
                    raise CredentialStoreError(
                        "CREDENTIAL_STATE_PERSISTENCE_FAILED",
                        "Failed to persist durable pending-delete state before deleting OS credential; OS credential was NOT modified.",
                    )
                self._volatile_os_quarantine.pop(credential_ref, None)

            mem_val = self._memory_store.get_secret(credential_ref)
            if mem_val:
                self._seen_secrets.add(mem_val)
            self._memory_store.delete_secret(credential_ref)
            self._quarantined_memory.pop(credential_ref, None)
            self._bindings_memory.pop(credential_ref, None)

            if not has_os:
                return

            os_store = self._os_store
            os_store_injected = self._os_store_injected
            os_probe_injected = self._os_probe_injected
            os_fail_exc: CredentialStoreError | None = None

            if os_store is None or not os_store_injected or os_probe_injected:
                ok, reason = self._probe_safe()
                self._os_available = ok
                self._os_reason = reason
                if not ok:
                    os_fail_exc = CredentialStoreError(
                        "CREDENTIAL_STORE_UNAVAILABLE",
                        reason or "System credential store is unavailable; cannot remove OS credential copy.",
                    )
                elif os_store is None:
                    os_store = WindowsCredentialManagerStore(namespace=self._namespace)
                    self._os_store = os_store

            if os_fail_exc is None and os_store is not None:
                try:
                    os_val = os_store.get_secret(credential_ref)
                except CredentialStoreError:
                    os_val = None
                if os_val:
                    self._seen_secrets.add(os_val)
                try:
                    os_store.delete_secret(credential_ref)
                except CredentialStoreError as exc:
                    os_fail_exc = exc

            if os_fail_exc is not None:
                updated_pending = {
                    "state": "pending_delete",
                    "reason": os_fail_exc.code,
                    "updatedAt": now_ts,
                }
                self._quarantined_os[credential_ref] = dict(updated_pending)
                if self._journal_path is not None:
                    try:
                        self._journal_upsert_locked(credential_ref, "pending_delete", os_fail_exc.code, now_ts)
                    except CredentialStoreError:
                        pass
                if self._state_path is not None:
                    try:
                        self._save_quarantine_state_locked()
                    except CredentialStoreError as save_exc:
                        if state_write_exc is None:
                            state_write_exc = save_exc
                if state_write_exc is not None:
                    raise CredentialStoreError(
                        os_fail_exc.code,
                        f"{os_fail_exc.message} Credential state file persistence also failed ({state_write_exc.code}); "
                        "durable pending_delete quarantine was persisted to the backup state journal before deletion "
                        "and blocks reuse across restarts until storage recovers.",
                    ) from os_fail_exc
                raise os_fail_exc

            self._quarantined_os.pop(credential_ref, None)
            self._bindings_os.pop(credential_ref, None)
            if self._state_path is not None:
                try:
                    self._save_quarantine_state_locked()
                except CredentialStoreError as save_exc:
                    retained = {
                        "state": "pending_delete",
                        "reason": save_exc.code,
                        "updatedAt": str(int(time.time())),
                    }
                    self._quarantined_os[credential_ref] = dict(retained)
                    if self._journal_path is not None:
                        try:
                            self._journal_upsert_locked(credential_ref, "pending_delete", save_exc.code, retained["updatedAt"])
                        except CredentialStoreError:
                            pass
                    raise CredentialStoreError(
                        "CREDENTIAL_STATE_PERSISTENCE_FAILED",
                        "OS credential copy was deleted, but credential state file persistence failed; "
                        "durable pending_delete quarantine remains active in the backup state journal until storage recovers and deletion is retried.",
                    ) from save_exc

            try:
                self._journal_delete_locked(credential_ref)
            except CredentialStoreError:
                pass
