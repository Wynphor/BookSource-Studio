"""Dedicated Playwright persistent browser profile manager with exclusive OS locks."""

from __future__ import annotations

import os
import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path

from playwright.async_api import BrowserContext, Playwright, async_playwright

from .security import EngineAppError

if os.name == "nt":
    import msvcrt
else:
    import fcntl

_PROFILE_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")


class ProfileLockedError(EngineAppError):
    """Raised when a dedicated browser profile is already locked by an active session."""

    def __init__(self, profile_id: str) -> None:
        super().__init__(
            409,
            "PROFILE_LOCKED",
            f"Browser profile '{profile_id}' is currently locked by another session.",
            field_path="profileId",
        )


@dataclass
class ProfileSession:
    """Handle for an open dedicated Playwright persistent context."""

    profile_id: str
    profile_dir: Path
    lock_path: Path
    lock_fd: int
    playwright: Playwright
    context: BrowserContext
    _manager: DedicatedProfileManager
    _closed: bool = False

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            try:
                await self.context.close()
            finally:
                try:
                    await self.playwright.stop()
                except BaseException:
                    pass
        finally:
            self._manager._release_lock(self.profile_id, self.lock_fd)


class DedicatedProfileManager:
    """Manages isolated Playwright persistent browser profiles under data_dir/profiles."""

    def __init__(self, data_dir: Path, browser_channel: str = "chrome") -> None:
        self.data_dir = data_dir.resolve()
        self.profiles_root = self.data_dir / "profiles"
        self.profiles_root.mkdir(parents=True, exist_ok=True)
        self.browser_channel = browser_channel
        self._active_ids: set[str] = set()

    @staticmethod
    def validate_profile_id(profile_id: str) -> str:
        if not _PROFILE_ID_RE.match(profile_id):
            raise EngineAppError(
                422,
                "INVALID_PROFILE_ID",
                "profileId must match ^[a-zA-Z0-9_-]{1,64}$.",
                field_path="profileId",
            )
        return profile_id

    def profile_dir(self, profile_id: str) -> Path:
        valid_id = self.validate_profile_id(profile_id)
        target = (self.profiles_root / valid_id).resolve()
        if target.parent != self.profiles_root:
            raise EngineAppError(403, "INVALID_PROFILE_PATH", "Profile path escaped dedicated directory.")
        return target

    def lock_file_path(self, profile_id: str) -> Path:
        valid_id = self.validate_profile_id(profile_id)
        return self.profiles_root / f"{valid_id}.lock"

    def _acquire_lock(self, profile_id: str) -> int:
        if profile_id in self._active_ids:
            raise ProfileLockedError(profile_id)
        lock_path = self.lock_file_path(profile_id)
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if os.name == "nt":
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.ftruncate(fd, 0)
            os.write(fd, f"pid={os.getpid()} ts={time.time():.3f}\n".encode("ascii"))
            self._active_ids.add(profile_id)
            return fd
        except OSError as exc:
            os.close(fd)
            raise ProfileLockedError(profile_id) from exc

    def _release_lock(self, profile_id: str, fd: int) -> None:
        try:
            if os.name == "nt":
                os.lseek(fd, 0, os.SEEK_SET)
                try:
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            else:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
        finally:
            try:
                os.close(fd)
            finally:
                self._active_ids.discard(profile_id)

    async def open_session(
        self,
        profile_id: str,
        *,
        headless: bool = True,
        channel: str | None = None,
        ignore_https_errors: bool = False,
    ) -> ProfileSession:
        valid_id = self.validate_profile_id(profile_id)
        prof_dir = self.profile_dir(valid_id)
        prof_dir.mkdir(parents=True, exist_ok=True)
        lock_fd = self._acquire_lock(valid_id)

        pw: Playwright | None = None
        context: BrowserContext | None = None
        try:
            pw = await async_playwright().start()
            use_channel = channel if channel is not None else self.browser_channel
            launch_kwargs: dict[str, object] = {
                "user_data_dir": str(prof_dir),
                "headless": headless,
                "ignore_https_errors": ignore_https_errors,
            }
            if use_channel in ("chrome", "msedge"):
                launch_kwargs["channel"] = use_channel
                context = await pw.chromium.launch_persistent_context(**launch_kwargs)
            elif use_channel == "firefox":
                context = await pw.firefox.launch_persistent_context(**launch_kwargs)
            else:
                context = await pw.chromium.launch_persistent_context(**launch_kwargs)
        except BaseException:
            try:
                if context is not None:
                    try:
                        await context.close()
                    except BaseException:
                        pass
                if pw is not None:
                    try:
                        await pw.stop()
                    except BaseException:
                        pass
            finally:
                self._release_lock(valid_id, lock_fd)
            raise

        return ProfileSession(
            profile_id=valid_id,
            profile_dir=prof_dir,
            lock_path=self.lock_file_path(valid_id),
            lock_fd=lock_fd,
            playwright=pw,
            context=context,
            _manager=self,
        )

    def clear_profile(self, profile_id: str) -> bool:
        """Delete only the target dedicated profile directory when unlocked."""
        valid_id = self.validate_profile_id(profile_id)
        prof_dir = self.profile_dir(valid_id)
        lock_fd = self._acquire_lock(valid_id)
        try:
            existed = prof_dir.exists()
            if existed:
                shutil.rmtree(prof_dir)
            return existed
        finally:
            self._release_lock(valid_id, lock_fd)
