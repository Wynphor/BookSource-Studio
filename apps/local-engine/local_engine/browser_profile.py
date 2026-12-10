"""Dedicated Playwright persistent browser profile manager with exclusive OS locks and interactive lifecycle."""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import stat
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urljoin

from playwright.async_api import BrowserContext, Page, Playwright, Response, Route, async_playwright

from .security import (
    EngineAppError,
    TargetUrlPolicy,
    extract_safe_net_error_code,
    sanitize_text_urls,
    sanitize_url_for_diagnostics,
)

if os.name == "nt":
    import msvcrt
else:
    import fcntl

_PROFILE_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")

_LOCK_OWNER_LABELS = {
    "interactive": "交互专用浏览器窗口",
    "dynamic_fetch": "动态采集任务",
    "clear": "Profile 清理操作",
    "external": "外部进程",
}


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _is_link_or_reparse_point(path: Path) -> bool:
    """Return True if path is a symlink or Windows junction/reparse point."""
    try:
        if path.is_symlink():
            return True
        if hasattr(os.path, "isjunction") and os.path.isjunction(path):
            return True
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode):
            return True
        file_attrs = getattr(st, "st_file_attributes", 0)
        if file_attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
            return True
        return False
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True


class ProfileLockedError(EngineAppError):
    """Raised when a dedicated browser profile is already locked by an active session."""

    def __init__(
        self,
        profile_id: str,
        *,
        lock_owner: str | None = None,
        step: str = "profile_lock_acquire",
    ) -> None:
        owner_key = lock_owner or "unknown"
        owner_label = _LOCK_OWNER_LABELS.get(owner_key, owner_key)
        super().__init__(
            409,
            "PROFILE_LOCKED",
            f"Browser profile '{profile_id}' is currently locked by {owner_key} ({owner_label}).",
            field_path="profileId",
            step=step,
            category="profile_locked",
            recovery_hint=(
                f"该站点专用浏览器 Profile 正在被「{owner_label}」占用。请先关闭已打开的浏览器窗口或等待当前动态采集任务结束。"
            ),
            details={"profileId": profile_id, "lockOwner": owner_key},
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
    owner: str = "dynamic_fetch"
    _closed: bool = False
    _context_closed_externally: bool = False
    _closing_task: asyncio.Task[None] | None = field(default=None, repr=False)

    async def _do_close(self) -> None:
        try:
            try:
                if not self._context_closed_externally:
                    await self.context.close()
            except BaseException:
                pass
            finally:
                try:
                    await self.playwright.stop()
                except BaseException:
                    pass
        finally:
            self._manager._release_lock(self.profile_id, self.lock_fd)

    async def close(self) -> None:
        if self._closed:
            if self._closing_task is not None:
                await asyncio.shield(self._closing_task)
            return
        self._closed = True
        task = asyncio.create_task(self._do_close())
        self._closing_task = task
        await task


class DedicatedProfileManager:
    """Manages isolated Playwright persistent browser profiles under data_dir/profiles."""

    def __init__(self, data_dir: Path, browser_channel: str = "chrome") -> None:
        self.data_dir = data_dir.resolve()
        self.profiles_root = self.data_dir / "profiles"
        if not os.path.lexists(self.profiles_root) and not _is_link_or_reparse_point(self.profiles_root):
            self.profiles_root.mkdir(parents=True, exist_ok=True)
        self.browser_channel = browser_channel
        self._active_ids: set[str] = set()
        self._active_owners: dict[str, str] = {}

    @staticmethod
    def validate_profile_id(profile_id: str) -> str:
        if not _PROFILE_ID_RE.match(profile_id):
            raise EngineAppError(
                422,
                "INVALID_PROFILE_ID",
                "profileId must match ^[a-zA-Z0-9_-]{1,64}$.",
                field_path="profileId",
                step="profile_id_validation",
                category="profile_validation_error",
            )
        return profile_id

    @classmethod
    def profile_id_for_website(cls, website_id: str) -> str:
        candidate = f"site-{website_id.strip()}"
        return cls.validate_profile_id(candidate)

    def _raise_invalid_profile_path(self, message: str) -> None:
        raise EngineAppError(
            403,
            "INVALID_PROFILE_PATH",
            message,
            field_path="profileId",
            step="profile_path_isolation",
            category="profile_validation_error",
            recovery_hint="检测到浏览器 Profile 路径指向根目录之外、其他站点目录或符号链接/目录联接，已拒绝访问或清理。",
        )

    def _assert_safe_profiles_root(self, *, create_if_missing: bool = False) -> Path:
        """Validate the configured <data_dir>/profiles root before any resolve() or filesystem access."""
        expected_root = self.data_dir / "profiles"
        if _is_link_or_reparse_point(expected_root):
            self._raise_invalid_profile_path(
                "Profiles root directory is a symlink, directory junction, or reparse point."
            )
        if os.path.lexists(expected_root):
            if not expected_root.is_dir():
                self._raise_invalid_profile_path("Profiles root path is not a directory.")
            resolved_root = expected_root.resolve()
            if resolved_root != expected_root or resolved_root.parent != self.data_dir:
                self._raise_invalid_profile_path(
                    "Profiles root directory resolved outside configured data_dir."
                )
        elif create_if_missing:
            expected_root.mkdir(parents=True, exist_ok=True)
            if _is_link_or_reparse_point(expected_root):
                self._raise_invalid_profile_path(
                    "Profiles root directory is a symlink, directory junction, or reparse point."
                )
            resolved_root = expected_root.resolve()
            if resolved_root != expected_root or resolved_root.parent != self.data_dir:
                self._raise_invalid_profile_path(
                    "Profiles root directory resolved outside configured data_dir."
                )
        return expected_root

    def profile_dir(self, profile_id: str) -> Path:
        root = self._assert_safe_profiles_root()
        valid_id = self.validate_profile_id(profile_id)
        expected = root / valid_id
        if _is_link_or_reparse_point(expected):
            self._raise_invalid_profile_path(
                f"Profile directory '{valid_id}' is a symlink or directory junction."
            )
        resolved = expected.resolve()
        if resolved != expected or resolved.parent != root:
            self._raise_invalid_profile_path(
                f"Profile directory '{valid_id}' resolved outside its dedicated target."
            )
        if expected.exists() and not expected.is_dir():
            self._raise_invalid_profile_path(f"Profile path '{valid_id}' is not a directory.")
        return expected

    def lock_file_path(self, profile_id: str) -> Path:
        root = self._assert_safe_profiles_root()
        valid_id = self.validate_profile_id(profile_id)
        expected_lock = root / f"{valid_id}.lock"
        if _is_link_or_reparse_point(expected_lock):
            self._raise_invalid_profile_path(
                f"Profile lock file for '{valid_id}' is a symlink or reparse point."
            )
        resolved = expected_lock.resolve()
        if resolved != expected_lock or resolved.parent != root:
            self._raise_invalid_profile_path(
                f"Profile lock file for '{valid_id}' resolved outside dedicated directory."
            )
        if expected_lock.exists() and expected_lock.is_dir():
            self._raise_invalid_profile_path(f"Profile lock path for '{valid_id}' is a directory.")
        return expected_lock

    def _assert_no_escaping_descendants(self, prof_dir: Path, valid_id: str) -> None:
        if not prof_dir.exists():
            return
        for root_str, dirnames, filenames in os.walk(prof_dir, topdown=True, followlinks=False):
            root_path = Path(root_str)
            for dname in list(dirnames):
                entry = root_path / dname
                if _is_link_or_reparse_point(entry):
                    self._raise_invalid_profile_path(
                        f"Profile '{valid_id}' contains disallowed nested symlink or junction '{dname}'."
                    )
            for fname in filenames:
                entry = root_path / fname
                if _is_link_or_reparse_point(entry):
                    if hasattr(os.path, "isjunction") and os.path.isjunction(entry):
                        self._raise_invalid_profile_path(
                            f"Profile '{valid_id}' contains disallowed junction '{fname}'."
                        )
                    # Allow Chromium POSIX SingletonLock dangling file symlinks, reject links pointing outside prof_dir
                    if entry.exists():
                        resolved_target = entry.resolve()
                        if resolved_target != prof_dir and prof_dir not in resolved_target.parents:
                            self._raise_invalid_profile_path(
                                f"Profile '{valid_id}' contains symlink '{fname}' pointing outside profile directory."
                            )

    def _acquire_lock(
        self,
        profile_id: str,
        *,
        owner: str = "dynamic_fetch",
        step: str = "profile_lock_acquire",
    ) -> int:
        valid_id = self.validate_profile_id(profile_id)
        self._assert_safe_profiles_root(create_if_missing=True)
        if valid_id in self._active_ids:
            raise ProfileLockedError(
                valid_id,
                lock_owner=self._active_owners.get(valid_id),
                step=step,
            )
        lock_path = self.lock_file_path(valid_id)
        open_flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(str(lock_path), open_flags, 0o600)
        except OSError as exc:
            self._assert_safe_profiles_root()
            if _is_link_or_reparse_point(lock_path):
                self._raise_invalid_profile_path(
                    f"Profile lock file for '{valid_id}' is a symlink or reparse point."
                )
            raise ProfileLockedError(valid_id, lock_owner="external", step=step) from exc

        try:
            self._assert_safe_profiles_root()
        except BaseException:
            os.close(fd)
            raise
        if _is_link_or_reparse_point(lock_path):
            os.close(fd)
            self._raise_invalid_profile_path(
                f"Profile lock file for '{valid_id}' is a symlink or reparse point."
            )

        try:
            if os.name == "nt":
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.ftruncate(fd, 0)
            os.write(fd, f"pid={os.getpid()} owner={owner} ts={time.time():.3f}\n".encode("ascii"))
            self._active_ids.add(valid_id)
            self._active_owners[valid_id] = owner
            return fd
        except OSError as exc:
            os.close(fd)
            raise ProfileLockedError(valid_id, lock_owner="external", step=step) from exc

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
            except OSError:
                pass
            finally:
                self._active_ids.discard(profile_id)
                self._active_owners.pop(profile_id, None)

    def probe_external_lock(self, profile_id: str) -> bool:
        """Return True if an external OS process holds the profile lock file."""
        valid_id = self.validate_profile_id(profile_id)
        lock_path = self.lock_file_path(valid_id)
        if valid_id in self._active_ids:
            return False
        if not lock_path.exists():
            return False
        open_flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(str(lock_path), open_flags, 0o600)
        except OSError:
            return True
        try:
            if os.name == "nt":
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fd, fcntl.LOCK_UN)
            return False
        except OSError:
            return True
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    def get_lock_owner(self, profile_id: str) -> str | None:
        valid_id = self.validate_profile_id(profile_id)
        self.lock_file_path(valid_id)
        if valid_id in self._active_ids:
            return self._active_owners.get(valid_id, "dynamic_fetch")
        if self.probe_external_lock(valid_id):
            return "external"
        return None

    def get_disk_stats(self, profile_id: str) -> tuple[bool, int, str | None]:
        """Return (exists, total_bytes, last_modified_iso) for the profile directory."""
        prof_dir = self.profile_dir(profile_id)
        if not prof_dir.exists():
            return False, 0, None
        total_bytes = 0
        latest_mtime = os.lstat(prof_dir).st_mtime
        for root, _dirs, files in os.walk(prof_dir, followlinks=False):
            for fname in files:
                fpath = Path(root) / fname
                try:
                    if _is_link_or_reparse_point(fpath):
                        continue
                    st = os.lstat(fpath)
                    total_bytes += st.st_size
                    if st.st_mtime > latest_mtime:
                        latest_mtime = st.st_mtime
                except OSError:
                    continue
        last_iso = datetime.fromtimestamp(latest_mtime, tz=timezone.utc).isoformat()
        return True, total_bytes, last_iso

    async def open_session(
        self,
        profile_id: str,
        *,
        headless: bool = True,
        channel: str | None = None,
        ignore_https_errors: bool = False,
        owner: str = "dynamic_fetch",
    ) -> ProfileSession:
        valid_id = self.validate_profile_id(profile_id)
        self.profile_dir(valid_id)
        lock_fd = self._acquire_lock(valid_id, owner=owner, step="profile_lock_acquire")

        pw: Playwright | None = None
        context: BrowserContext | None = None
        try:
            prof_dir = self.profile_dir(valid_id)
            prof_dir.mkdir(parents=True, exist_ok=True)
            prof_dir = self.profile_dir(valid_id)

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
            owner=owner,
        )

    def clear_profile(self, profile_id: str) -> bool:
        """Delete only the target dedicated profile directory when unlocked."""
        valid_id = self.validate_profile_id(profile_id)
        self.profile_dir(valid_id)
        lock_fd = self._acquire_lock(valid_id, owner="clear", step="profile_clear_lock_check")
        try:
            # Re-verify target directory & descendants strictly after acquiring exclusive lock.
            prof_dir = self.profile_dir(valid_id)
            existed = prof_dir.exists()
            if existed:
                self._assert_no_escaping_descendants(prof_dir, valid_id)
                last_err: OSError | None = None
                for attempt in range(8):
                    try:
                        shutil.rmtree(prof_dir)
                        last_err = None
                        break
                    except OSError as exc:
                        last_err = exc
                        if attempt < 7:
                            time.sleep(0.15)
                if last_err is not None and prof_dir.exists():
                    raise EngineAppError(
                        409,
                        "PROFILE_IN_USE",
                        f"Profile directory '{valid_id}' still has open file handles: {last_err}",
                        field_path="profileId",
                        step="profile_clear_delete",
                        category="profile_locked",
                        recovery_hint="浏览器进程尚未完全释放文件句柄，请稍候 1-2 秒后重试清理。",
                        details={"profileId": valid_id, "lockOwner": "external"},
                    ) from last_err
            return existed
        finally:
            self._release_lock(valid_id, lock_fd)


@dataclass
class _InteractiveRecord:
    session: ProfileSession | None = None
    page: Page | None = None
    started_at: str | None = None
    initial_url: str | None = None
    headless: bool | None = None
    last_closed_at: str | None = None
    last_close_reason: str | None = None
    last_error_code: str | None = None
    last_error_message: str | None = None
    blocked_subresources: list[str] = field(default_factory=list)
    observed_redirects: list[dict[str, Any]] = field(default_factory=list)
    closing_reason: str | None = None
    cleanup_task: asyncio.Task[None] | None = None
    route_handler: Any | None = None


class InteractiveBrowserManager:
    """Manages interactive visible Playwright sessions per site profile under controlled boundaries."""

    def __init__(
        self,
        profile_manager: DedicatedProfileManager,
        policy: TargetUrlPolicy,
        *,
        runtime_mode: Literal["production", "controlled_test"] = "production",
        controlled_test_only: bool = True,
        timeout_seconds: float = 10.0,
        ignore_https_errors: bool = False,
    ) -> None:
        self.profile_manager = profile_manager
        self.policy = policy
        self.runtime_mode = runtime_mode
        self.controlled_test_only = controlled_test_only
        self.timeout_seconds = timeout_seconds
        self.ignore_https_errors = ignore_https_errors
        self._records: dict[str, _InteractiveRecord] = {}

    def _validate_target(self, target_url: str, *, step: str = "url_policy_check") -> str:
        if self.controlled_test_only and not self.policy.is_explicitly_allowlisted(target_url):
            raise EngineAppError(
                403,
                "DYNAMIC_FETCH_TEST_ALLOWLIST_REQUIRED",
                "Interactive browser launch is restricted to controlled-test targets declared in allowed_fetch_hosts.",
                field_path="url",
                step="interactive_allowlist_check",
                category="address_policy_rejected",
                recovery_hint="交互专用浏览器仅在受控测试白名单模式下可用。生产环境请使用 HTTP 采集或人工粘贴/上传 HTML。",
            )
        return self.policy.validate_url(target_url, step=step)

    def _get_record(self, profile_id: str) -> _InteractiveRecord:
        rec = self._records.get(profile_id)
        if rec is None:
            rec = _InteractiveRecord()
            self._records[profile_id] = rec
        return rec

    async def _await_pending_cleanup(self, profile_id: str) -> None:
        rec = self._records.get(profile_id)
        if rec is None or rec.cleanup_task is None:
            return
        task = rec.cleanup_task
        if not task.done():
            await asyncio.shield(task)
        if rec.cleanup_task is task:
            rec.cleanup_task = None

    async def _handle_external_close(self, profile_id: str, session: ProfileSession) -> None:
        rec = self._get_record(profile_id)
        try:
            await asyncio.sleep(0.25)
            await session.close()
        finally:
            if rec.session is session:
                rec.session = None
                rec.page = None
                rec.route_handler = None
                rec.last_closed_at = _utc_iso()
                rec.last_close_reason = rec.closing_reason or "user_closed"
                rec.closing_reason = None

    async def launch(
        self,
        profile_id: str,
        url: str,
        *,
        headless: bool = False,
        channel: str | None = None,
    ) -> _InteractiveRecord:
        valid_id = self.profile_manager.validate_profile_id(profile_id)
        await self._await_pending_cleanup(valid_id)
        validated_url = self._validate_target(url, step="url_policy_check")
        sanitized_initial = sanitize_url_for_diagnostics(validated_url) or "[redacted-url]"

        rec = self._get_record(valid_id)
        try:
            session = await self.profile_manager.open_session(
                valid_id,
                headless=headless,
                channel=channel,
                ignore_https_errors=self.ignore_https_errors,
                owner="interactive",
            )
        except EngineAppError:
            raise
        except asyncio.CancelledError:
            rec.last_error_code = "BROWSER_LAUNCH_CANCELLED"
            rec.last_error_message = "Interactive browser launch was cancelled."
            rec.last_closed_at = _utc_iso()
            rec.last_close_reason = "launch_failed"
            raise
        except BaseException as exc:
            mapped_exc = EngineAppError(
                502,
                "BROWSER_LAUNCH_FAILED",
                f"Interactive browser launch failed at step 'browser_launch' for '{sanitized_initial}' ({type(exc).__name__}).",
                field_path="url",
                step="browser_launch",
                category="browser_launch_failed",
                recovery_hint="专用浏览器启动失败，已释放锁。请确认本机浏览器可用或改用人工导入 HTML。",
                details={"initialUrl": sanitized_initial, "exceptionType": type(exc).__name__},
            )
            rec.last_error_code = mapped_exc.code
            rec.last_error_message = mapped_exc.message
            rec.last_closed_at = _utc_iso()
            rec.last_close_reason = "launch_failed"
            raise mapped_exc from exc

        rec.session = session
        rec.page = None
        rec.started_at = _utc_iso()
        rec.initial_url = sanitize_url_for_diagnostics(validated_url)
        rec.headless = headless
        rec.last_error_code = None
        rec.last_error_message = None
        rec.blocked_subresources = []
        rec.observed_redirects = []
        rec.closing_reason = None

        async def _handle_route(route: Route) -> None:
            req_url = route.request.url
            if req_url.startswith(("data:", "about:", "blob:")):
                await route.continue_()
                return
            try:
                self._validate_target(req_url, step="subresource_policy_check")
            except EngineAppError:
                if len(rec.blocked_subresources) < 50:
                    rec.blocked_subresources.append(sanitize_url_for_diagnostics(req_url) or "[redacted-url]")
                await route.abort("blockedbyclient")
                return
            await route.continue_()

        def _on_response(response: Response) -> None:
            if 300 <= response.status < 400:
                location = response.headers.get("location")
                if location and len(rec.observed_redirects) < 50:
                    resolved_to = urljoin(response.url, location)
                    rec.observed_redirects.append(
                        {
                            "fromUrl": sanitize_url_for_diagnostics(response.url) or "[redacted-url]",
                            "toUrl": sanitize_url_for_diagnostics(resolved_to) or "[redacted-url]",
                            "status": response.status,
                        }
                    )

        def _on_context_closed(_ctx: Any) -> None:
            if rec.session is not session:
                return
            if rec.closing_reason is not None:
                return
            session._context_closed_externally = True
            rec.closing_reason = "user_closed"
            if rec.cleanup_task is None or rec.cleanup_task.done():
                rec.cleanup_task = asyncio.create_task(self._handle_external_close(valid_id, session))

        try:
            rec.route_handler = _handle_route
            await session.context.route("**/*", _handle_route)
            session.context.on("response", _on_response)
            session.context.on("close", _on_context_closed)

            existing_pages = list(session.context.pages)
            page = existing_pages[0] if existing_pages else await session.context.new_page()
            rec.page = page

            def _on_frame_navigated(frame: Any) -> None:
                if frame != page.main_frame:
                    return
                current_url = frame.url or ""
                if not current_url.startswith(("http://", "https://")):
                    return
                try:
                    self._validate_target(current_url, step="redirect_post_check")
                except EngineAppError:
                    if len(rec.blocked_subresources) < 50:
                        rec.blocked_subresources.append(
                            sanitize_url_for_diagnostics(current_url) or "[redacted-url]"
                        )
                    try:
                        asyncio.create_task(page.goto("about:blank"))
                    except BaseException:
                        pass

            page.on("framenavigated", _on_frame_navigated)

            timeout_ms = int(self.timeout_seconds * 1000)
            await page.goto(validated_url, wait_until="domcontentloaded", timeout=timeout_ms)
            if page.url.startswith(("http://", "https://")):
                try:
                    self._validate_target(page.url, step="redirect_post_check")
                except EngineAppError as exc:
                    sanitized_final = sanitize_url_for_diagnostics(page.url)
                    sanitized_initial = sanitize_url_for_diagnostics(validated_url)
                    raise EngineAppError(
                        403,
                        "DYNAMIC_REDIRECT_TARGET_DISALLOWED",
                        f"Interactive browser redirected to disallowed target '{sanitized_final}'.",
                        field_path="url",
                        step="redirect_post_check",
                        category="address_policy_rejected",
                        recovery_hint="交互浏览器跟随服务端重定向后到达未放行地址，已拒绝继续停留并自动释放窗口。",
                        details={"initialUrl": sanitized_initial, "finalUrl": sanitized_final},
                    ) from exc
            return rec
        except BaseException as exc:
            rec.closing_reason = "launch_failed"
            if isinstance(exc, EngineAppError):
                rec.last_error_code = exc.code
                rec.last_error_message = sanitize_text_urls(exc.message)
                mapped_exc: BaseException = exc
            elif isinstance(exc, asyncio.CancelledError):
                rec.last_error_code = "BROWSER_LAUNCH_CANCELLED"
                rec.last_error_message = "Interactive browser launch was cancelled."
                mapped_exc = exc
            else:
                raw_msg = str(exc)
                sanitized_current = (
                    sanitize_url_for_diagnostics(rec.page.url)
                    if (rec.page is not None and getattr(rec.page, "url", None))
                    else None
                )
                err_details: dict[str, Any] = {
                    "initialUrl": sanitized_initial,
                    "exceptionType": type(exc).__name__,
                }
                if sanitized_current:
                    err_details["currentUrl"] = sanitized_current
                if isinstance(exc, TimeoutError) or "Timeout" in raw_msg or "timeout" in raw_msg:
                    mapped_exc = EngineAppError(
                        504,
                        "FETCH_TIMEOUT",
                        (
                            f"Interactive browser navigation timed out at step 'browser_navigation' "
                            f"for '{sanitized_initial}' ({self.timeout_seconds}s)."
                        ),
                        field_path="url",
                        step="browser_navigation",
                        category="timeout",
                        recovery_hint="专用浏览器打开目标页超时，请检查站点响应速度或在下方改用人工粘贴/上传 HTML。",
                        details=err_details,
                    )
                else:
                    net_code = extract_safe_net_error_code(raw_msg)
                    if net_code:
                        err_details["netError"] = net_code
                    reason = net_code or type(exc).__name__
                    mapped_exc = EngineAppError(
                        502,
                        "BROWSER_LAUNCH_FAILED",
                        f"Interactive browser launch failed at step 'browser_launch' for '{sanitized_initial}' ({reason}).",
                        field_path="url",
                        step="browser_launch",
                        category="browser_launch_failed",
                        recovery_hint="专用浏览器启动或加载失败，已释放锁。请确认本机浏览器可用或改用人工导入 HTML。",
                        details=err_details,
                    )
                rec.last_error_code = mapped_exc.code
                rec.last_error_message = mapped_exc.message

            try:
                await session.context.unroute("**/*", _handle_route)
            except BaseException:
                pass
            rec.session = None
            rec.page = None
            rec.route_handler = None
            rec.last_closed_at = _utc_iso()
            rec.last_close_reason = "launch_failed"
            rec.closing_reason = None
            await session.close()
            raise mapped_exc

    async def close(self, profile_id: str, *, reason: str = "api_closed") -> tuple[bool, bool]:
        valid_id = self.profile_manager.validate_profile_id(profile_id)
        await self._await_pending_cleanup(valid_id)
        rec = self._get_record(valid_id)
        session = rec.session
        if session is None:
            lock_owner = self.profile_manager.get_lock_owner(valid_id)
            if lock_owner in ("dynamic_fetch", "external"):
                raise ProfileLockedError(valid_id, lock_owner=lock_owner, step="profile_close_lock_check")
            return False, True

        rec.closing_reason = reason
        rec.session = None
        rec.page = None
        route_handler = rec.route_handler
        rec.route_handler = None
        try:
            if route_handler is not None:
                try:
                    await session.context.unroute("**/*", route_handler)
                except BaseException:
                    pass
            await session.close()
        finally:
            rec.last_closed_at = _utc_iso()
            rec.last_close_reason = reason
            rec.closing_reason = None
        return True, False

    async def get_status_dict(
        self,
        website_id: str,
        project_id: str,
        base_url: str,
        profile_id: str,
    ) -> dict[str, Any]:
        valid_id = self.profile_manager.validate_profile_id(profile_id)
        rec = self._records.get(valid_id)
        if rec is not None and rec.cleanup_task is not None:
            task = rec.cleanup_task
            if task.done():
                await asyncio.shield(task)
                if rec.cleanup_task is task:
                    rec.cleanup_task = None
            else:
                try:
                    await asyncio.wait_for(asyncio.shield(task), timeout=2.0)
                    if rec.cleanup_task is task:
                        rec.cleanup_task = None
                except TimeoutError:
                    pass

        rec = self._records.get(valid_id)
        exists, disk_bytes, last_mod = self.profile_manager.get_disk_stats(valid_id)
        lock_owner = self.profile_manager.get_lock_owner(valid_id)
        active_session = rec.session if rec is not None else None
        active = active_session is not None and lock_owner == "interactive"

        current_url: str | None = None
        if active and active_session is not None:
            try:
                pages = list(active_session.context.pages)
                if pages:
                    current_url = pages[-1].url
                elif rec is not None and rec.page is not None:
                    current_url = rec.page.url
            except BaseException:
                current_url = rec.initial_url if rec is not None else None

        if active:
            state = "running_interactive"
        elif lock_owner == "dynamic_fetch":
            state = "busy_capture"
        elif lock_owner == "external":
            state = "locked_external"
        elif exists:
            state = "idle"
        else:
            state = "uninitialized"

        allowed_hosts = sorted(self.policy.allowed_fetch_hosts)
        interactive_allowed = not self.controlled_test_only or bool(allowed_hosts)
        if self.runtime_mode == "production":
            scope_summary = (
                "生产模式：专用交互浏览器与动态采集默认受控关闭；HTTP 采集强制执行公网 IP 校验、固定连接 IP、"
                "逐跳重定向复检与 TLS 校验。"
            )
        else:
            scope_summary = (
                "受控测试模式：交互浏览器与动态采集仅放行 allowed_fetch_hosts 白名单目标；主文档与 HTTP(S) 子资源由 "
                "context.route 拦截，且对跳转后的最终 URL 进行复检。"
            )

        return {
            "websiteId": website_id,
            "projectId": project_id,
            "baseUrl": base_url,
            "profileId": valid_id,
            "profilePathHint": f"profiles/{valid_id}",
            "state": state,
            "locked": lock_owner is not None,
            "lockOwner": lock_owner if lock_owner in ("interactive", "dynamic_fetch", "external") else None,
            "exists": exists,
            "diskSizeBytes": disk_bytes,
            "lastModifiedAt": last_mod,
            "session": {
                "active": active,
                "headless": rec.headless if (active and rec is not None) else None,
                "currentUrl": sanitize_url_for_diagnostics(current_url),
                "initialUrl": sanitize_url_for_diagnostics(rec.initial_url) if rec is not None else None,
                "startedAt": rec.started_at if (active and rec is not None) else None,
                "lastClosedAt": rec.last_closed_at if rec is not None else None,
                "lastCloseReason": rec.last_close_reason if rec is not None else None,
                "lastErrorCode": rec.last_error_code if rec is not None else None,
                "lastErrorMessage": sanitize_text_urls(rec.last_error_message)
                if (rec is not None and rec.last_error_message)
                else None,
                "blockedSubresourcesCount": len(rec.blocked_subresources) if rec is not None else 0,
                "blockedSubresourcesSample": [
                    sanitize_url_for_diagnostics(u) or "[redacted-url]"
                    for u in rec.blocked_subresources[:10]
                ]
                if rec is not None
                else [],
                "observedRedirects": [
                    {
                        "fromUrl": sanitize_url_for_diagnostics(str(item.get("fromUrl", ""))) or "[redacted-url]",
                        "toUrl": sanitize_url_for_diagnostics(str(item.get("toUrl", ""))) or "[redacted-url]",
                        "status": int(item.get("status", 0)),
                    }
                    for item in rec.observed_redirects[:10]
                ]
                if rec is not None
                else [],
            },
            "boundary": {
                "runtimeMode": self.runtime_mode,
                "interactiveAllowed": interactive_allowed,
                "dynamicFetchAllowed": interactive_allowed,
                "allowedHosts": allowed_hosts,
                "scopeSummary": scope_summary,
            },
        }

    async def clear(self, profile_id: str) -> bool:
        valid_id = self.profile_manager.validate_profile_id(profile_id)
        await self._await_pending_cleanup(valid_id)
        existed = self.profile_manager.clear_profile(valid_id)
        rec = self._records.get(valid_id)
        if rec is not None and rec.session is None:
            rec.last_error_code = None
            rec.last_error_message = None
            rec.blocked_subresources = []
            rec.observed_redirects = []
            rec.initial_url = None
            rec.last_close_reason = "profile_cleared"
            rec.last_closed_at = _utc_iso()
        return existed

    async def shutdown(self) -> None:
        active_ids = [pid for pid, rec in list(self._records.items()) if rec.session is not None]
        for pid in active_ids:
            try:
                await self.close(pid, reason="engine_shutdown")
            except BaseException:
                pass
        pending_tasks = [
            rec.cleanup_task
            for rec in list(self._records.values())
            if rec.cleanup_task is not None and not rec.cleanup_task.done()
        ]
        if pending_tasks:
            await asyncio.gather(*pending_tasks, return_exceptions=True)
