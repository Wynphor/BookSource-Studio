"""P0-03: Dedicated Playwright persistent profile state, exclusive lock, and isolated cleanup."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

import local_engine.browser_profile as bp_mod
from local_engine.browser_profile import DedicatedProfileManager, ProfileLockedError
from tests.helpers import run_controlled_novel_site


@pytest.mark.asyncio
async def test_p0_03_dedicated_profile_persistence_locking_and_cleanup(tmp_path: Path) -> None:
    data_dir = tmp_path / "app-data"
    sentinel_db = data_dir / "db" / "sentinel.txt"
    sentinel_db.parent.mkdir(parents=True, exist_ok=True)
    sentinel_db.write_text("do-not-delete", encoding="utf-8")

    with run_controlled_novel_site() as (site_url, _port):
        token_value = "p0-03-persist-secret-token"
        mgr1 = DedicatedProfileManager(data_dir, browser_channel="chrome")

        # 1. Open profile A, write Cookie + LocalStorage + IndexedDB, verify concurrent lock rejection
        session1 = await mgr1.open_session("site_alpha", headless=True)
        try:
            # Verify profile directory lives strictly inside app data_dir/profiles
            assert session1.profile_dir == (data_dir / "profiles" / "site_alpha").resolve()

            # Concurrent lock on same profileId must fail immediately with ProfileLockedError (409)
            with pytest.raises(ProfileLockedError):
                await mgr1.open_session("site_alpha", headless=True)

            # Separate profile B can open concurrently without conflict
            session_other = await mgr1.open_session("site_beta", headless=True)
            await session_other.close()

            page = await session1.context.new_page()
            await page.goto(f"{site_url}/dynamic.html", wait_until="domcontentloaded")
            wrote = await page.evaluate("(t) => window.writePersistentState(t)", token_value)
            assert wrote is True
            written_state = await page.evaluate("() => window.readPersistentState()")
            assert written_state == {
                "cookie": token_value,
                "localStorage": token_value,
                "indexedDB": token_value,
            }
        finally:
            await session1.close()

        # 2. Simulate full engine restart by instantiating a fresh DedicatedProfileManager
        mgr2 = DedicatedProfileManager(data_dir, browser_channel="chrome")
        session2 = await mgr2.open_session("site_alpha", headless=True)
        try:
            page2 = await session2.context.new_page()
            await page2.goto(f"{site_url}/dynamic.html", wait_until="domcontentloaded")
            reloaded_state = await page2.evaluate("() => window.readPersistentState()")
            assert reloaded_state == {
                "cookie": token_value,
                "localStorage": token_value,
                "indexedDB": token_value,
            }
        finally:
            await session2.close()

        # 3. Clearing profile A removes only site_alpha, leaving site_beta and db/ sentinel intact
        assert (data_dir / "profiles" / "site_beta").exists()
        cleared = mgr2.clear_profile("site_alpha")
        assert cleared is True
        assert not (data_dir / "profiles" / "site_alpha").exists()
        assert (data_dir / "profiles" / "site_beta").exists()
        assert sentinel_db.read_text(encoding="utf-8") == "do-not-delete"


@pytest.mark.asyncio
async def test_p0_03_profile_lock_released_on_driver_failure_and_cancellation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "app-data-retry"
    mgr = DedicatedProfileManager(data_dir, browser_channel="chrome")

    # 1. Failure inside async_playwright().start() must release lock so retry succeeds
    class _FailingStart:
        async def start(self):
            raise RuntimeError("simulated playwright driver start failure")

    monkeypatch.setattr(bp_mod, "async_playwright", lambda: _FailingStart())
    with pytest.raises(RuntimeError, match="driver start failure"):
        await mgr.open_session("retry-prof", headless=True)

    # Restore real async_playwright and confirm retry succeeds immediately
    monkeypatch.undo()
    session = await mgr.open_session("retry-prof", headless=True)
    await session.close()

    # 2. Cancellation during async_playwright().start() must release lock so retry succeeds
    class _SlowStart:
        async def start(self):
            await asyncio.sleep(5.0)

    monkeypatch.setattr(bp_mod, "async_playwright", lambda: _SlowStart())
    task = asyncio.create_task(mgr.open_session("retry-prof", headless=True))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    monkeypatch.undo()
    session2 = await mgr.open_session("retry-prof", headless=True)
    await session2.close()

    # 3. Failure during launch_persistent_context() stops driver and releases lock
    stop_called = False

    class _FakeChromium:
        async def launch_persistent_context(self, **_kwargs):
            raise RuntimeError("simulated context launch failure")

    class _FakePw:
        chromium = _FakeChromium()

        async def stop(self):
            nonlocal stop_called
            stop_called = True

    class _FakeStarter:
        async def start(self):
            return _FakePw()

    monkeypatch.setattr(bp_mod, "async_playwright", lambda: _FakeStarter())
    with pytest.raises(RuntimeError, match="context launch failure"):
        await mgr.open_session("retry-prof", headless=True)
    assert stop_called is True

    monkeypatch.undo()
    session3 = await mgr.open_session("retry-prof", headless=True)
    await session3.close()
