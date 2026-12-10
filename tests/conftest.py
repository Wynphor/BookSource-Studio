"""Pytest fixtures ensuring isolated Windows Credential Manager cleanup across all test suites."""

from __future__ import annotations

import threading
from typing import Iterator

import pytest

from local_engine.ai.credentials import WindowsCredentialManagerStore


@pytest.fixture(autouse=True)
def _cleanup_windows_test_credentials(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Automatically purge any Windows Credential Manager namespaces written during a test."""
    recorded_namespaces: set[str] = set()
    lock = threading.Lock()
    orig_put = WindowsCredentialManagerStore.put_secret

    def _tracked_put(self: WindowsCredentialManagerStore, credential_ref: str, secret: str) -> None:
        with lock:
            recorded_namespaces.add(self.namespace)
        return orig_put(self, credential_ref, secret)

    monkeypatch.setattr(WindowsCredentialManagerStore, "put_secret", _tracked_put)
    try:
        yield
    finally:
        with lock:
            namespaces = sorted(recorded_namespaces)
        for ns in namespaces:
            if ns.startswith("BookSourceStudio"):
                try:
                    WindowsCredentialManagerStore.delete_namespace(ns)
                except Exception:
                    pass
