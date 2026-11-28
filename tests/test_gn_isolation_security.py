# SPDX-License-Identifier: Apache-2.0 OR Commercial-License
"""Regression tests: external-app holds, RAM guard scope, failure classification,
browser-origin guard, local reference path policy, and mandatory update checksum."""

from __future__ import annotations

import asyncio
import base64
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient

from amv_gn_bridge import engine, gateway, updater
from amv_gn_bridge.telemetry_db import TelemetryDB


class _IsolatedPoolCase(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self._patches = [
            patch.object(engine, "CONFIG_DIR", str(self.tmp)),
            patch.object(engine, "CONFIG_PATH", str(self.tmp / "accounts.json")),
            patch.object(engine, "LOGIN_STATE_PATH", str(self.tmp / "account_state.json")),
            patch.object(engine, "ACCOUNT_META_PATH", str(self.tmp / "account_meta.json")),
            patch.object(engine, "LEGACY_GEMINI_ACCOUNTS_PATH", str(self.tmp / "nonexistent_legacy.json")),
        ]
        for p in self._patches:
            p.start()
        self.db = TelemetryDB(db_path=self.tmp / "telemetry.db")
        self._dbp = [patch.object(engine, "telemetry_db", self.db), patch.object(gateway, "telemetry_db", self.db)]
        for p in self._dbp:
            p.start()
        self.pool = engine.GeminiPool(mode="hot")
        for i, port in enumerate((9601, 9602)):
            self.pool.add_account(name=f"acct{i}", port=port, profile_dir=str(self.tmp / f"prof{i}"))
        # The pool seeds a default account when none exist; keep only the two test accounts.
        self.pool.workers = [w for w in self.pool.workers if w.port in (9601, 9602)]

    def tearDown(self) -> None:
        for p in reversed(self._dbp):
            p.stop()
        for p in reversed(self._patches):
            p.stop()
        self._td.cleanup()


class TestHoldAndRamGuard(_IsolatedPoolCase):
    def test_held_worker_is_excluded_from_scheduling(self) -> None:
        self.pool.hold_account(9601, "beatcut-veed", 600)
        cands, _ = self.pool._ordered_candidates()
        self.assertEqual([w.port for w in cands], [9602])
        self.pool.release_account(9601, "beatcut-veed")
        cands, _ = self.pool._ordered_candidates()
        self.assertEqual(sorted(w.port for w in cands), [9601, 9602])

    def test_hold_expires(self) -> None:
        w = self.pool.get_worker(9601)
        self.pool.hold_account(9601, "x", 600)
        w.held_until = 1.0
        self.assertFalse(w.is_held())
        self.assertEqual(w.held_by, "")

    def test_hold_conflicts(self) -> None:
        self.pool.hold_account(9601, "a", 600)
        with self.assertRaises(RuntimeError):
            self.pool.hold_account(9601, "b", 600)
        with self.assertRaises(RuntimeError):
            self.pool.release_account(9601, "b")
        w2 = self.pool.get_worker(9602)
        w2._pending_count = 1
        with self.assertRaises(RuntimeError):
            self.pool.hold_account(9602, "a", 600)

    def test_ram_guard_skips_held_and_foreign_browsers(self) -> None:
        w1, w2 = self.pool.get_worker(9601), self.pool.get_worker(9602)
        closed = []
        for w in (w1, w2):
            w.is_alive = MagicMock(return_value=True)  # type: ignore[method-assign]
            w.close = AsyncMock(side_effect=lambda force=False, _w=w: closed.append(_w.port))  # type: ignore[method-assign]
        w1._launched_by_bridge = False  # browser opened by another app (e.g. VEED window)
        w2._launched_by_bridge = True
        self.pool.hold_account(9602, "beatcut-veed", 600)
        asyncio.run(self.pool._enforce_max_active_browsers(keep_port=9999))
        self.assertEqual(closed, [])
        self.pool.release_account(9602)
        asyncio.run(self.pool._enforce_max_active_browsers(keep_port=9999))
        self.assertEqual(closed, [9602])

    def test_purge_skips_held(self) -> None:
        closed = []
        for w in self.pool.workers:
            w.close = AsyncMock(side_effect=lambda force=False, _w=w: closed.append(_w.port))  # type: ignore[method-assign]
        self.pool.hold_account(9601, "beatcut-veed", 600)
        n = asyncio.run(self.pool.purge_all())
        self.assertEqual((n, closed), (1, [9602]))


class TestFailureClassification(_IsolatedPoolCase):
    def test_generic_failures_are_not_reported_as_quota(self) -> None:
        for w in self.pool.workers:
            w.generate_image = AsyncMock(side_effect=RuntimeError("selector not found"))  # type: ignore[method-assign]
        with patch.object(self.pool, "_enforce_max_active_browsers", AsyncMock()):
            with self.assertRaises(engine.GeminiPoolFailure):
                asyncio.run(self.pool.generate_image("p"))

    def test_quota_failures_remain_quota(self) -> None:
        for w in self.pool.workers:
            async def _q(*a, _w=w, **k):
                _w.mark_quota("한도 도달", reset_wait_sec=600)
                raise engine.GeminiQuotaError("한도 도달")
            w.generate_image = _q  # type: ignore[method-assign]
        with patch.object(self.pool, "_enforce_max_active_browsers", AsyncMock()):
            with self.assertRaises(engine.GeminiAllQuotaExhausted):
                asyncio.run(self.pool.generate_image("p"))


class TestWorkerWatchdog(_IsolatedPoolCase):
    def test_hung_generation_is_aborted_and_browser_reset(self) -> None:
        w = self.pool.get_worker(9601)

        async def _hang(*a, **k):
            await asyncio.sleep(3600)

        w._generate_image_impl = _hang  # type: ignore[method-assign]
        w._teardown_browser = AsyncMock()  # type: ignore[method-assign]
        with patch.object(engine, "WORKER_OVERHEAD_SEC", 0.0):
            t0 = asyncio.get_event_loop_policy().new_event_loop()
            try:
                with self.assertRaises(engine.GeminiWorkerHang):
                    t0.run_until_complete(w.generate_image("p", timeout_sec=0.0))
            finally:
                t0.close()
        w._teardown_browser.assert_awaited()
        self.assertTrue(w._needs_tab_recycle)
        self.assertFalse(w._lock.locked())


class TestBrowserUiPages(unittest.TestCase):
    """Edge opens edge://downloads-hub/ after a download; closing it via Playwright never resolves."""

    def _page(self, url, close_coro):
        pg = MagicMock()
        pg.url = url
        pg.is_closed.return_value = False
        pg.close = close_coro
        return pg

    def test_browser_ui_pages_are_never_closed(self) -> None:
        hub = self._page("edge://downloads-hub/", AsyncMock())
        self.assertFalse(asyncio.run(engine._close_page_bounded(hub)))
        hub.close.assert_not_called()

    def test_hanging_close_is_bounded(self) -> None:
        async def _hang():
            await asyncio.sleep(3600)

        pg = self._page("https://example.com/", _hang)
        self.assertFalse(asyncio.run(engine._close_page_bounded(pg, timeout=0.2)))

    def test_connect_skips_browser_ui_and_keeps_gemini_tab(self) -> None:
        w = engine.GeminiWorker(port=9701, name="t", profile_dir=tempfile.gettempdir())
        gem = self._page("https://gemini.google.com/app/x", AsyncMock())
        hub = self._page("edge://downloads-hub/", AsyncMock())
        ctx = MagicMock()
        ctx.pages = [hub, gem]
        browser = MagicMock()
        browser.is_connected.return_value = True
        w.playwright, w.browser, w.context = MagicMock(), browser, ctx
        w.ensure_running = AsyncMock(return_value=True)  # type: ignore[method-assign]
        page = asyncio.run(w.connect())
        self.assertIs(page, gem)
        hub.close.assert_not_called()


class TestGatewayGuards(_IsolatedPoolCase):
    def setUp(self) -> None:
        super().setUp()
        self._gp = patch.object(gateway, "engine", self.pool)
        self._gp.start()
        self.client = TestClient(gateway.app)

    def tearDown(self) -> None:
        self._gp.stop()
        super().tearDown()

    def test_foreign_origin_rejected(self) -> None:
        r = self.client.post("/api/purge", headers={"Origin": "https://evil.example"})
        self.assertEqual(r.status_code, 403)
        r = self.client.get("/api/status", headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(r.status_code, 403)

    def test_rebinding_host_rejected(self) -> None:
        r = self.client.get("/health", headers={"Host": "attacker.example:11501"})
        self.assertEqual(r.status_code, 403)

    def test_own_dashboard_and_extension_origins_allowed(self) -> None:
        r = self.client.get("/health", headers={"Origin": "http://127.0.0.1:11501", "Host": "127.0.0.1:11501"})
        self.assertEqual(r.status_code, 200)
        r = self.client.get("/health", headers={"Origin": "chrome-extension://abcdef"})
        self.assertEqual(r.status_code, 200)

    def test_browser_cannot_attach_local_paths(self) -> None:
        secret = self.tmp / "secret.png"
        secret.write_bytes(b"x" * 10)
        body = {"prompt": "p", "reference_images": [str(secret)]}
        r = self.client.post(
            "/v1/images/generations", json=body,
            headers={"Origin": "http://127.0.0.1:11501", "Host": "127.0.0.1:11501"},
        )
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["error"]["type"], "invalid_reference")

    def test_local_client_non_image_path_rejected(self) -> None:
        env = self.tmp / "creds.env"
        env.write_text("KEY=1", encoding="utf-8")
        r = self.client.post("/v1/images/generations", json={"prompt": "p", "reference_images": [str(env)]})
        self.assertEqual(r.status_code, 400)

    def test_bad_data_uri_rejected(self) -> None:
        r = self.client.post("/v1/images/generations", json={"prompt": "p", "reference_images": ["data:image/png;base64,@@@"]})
        self.assertEqual(r.status_code, 400)

    def test_hold_endpoints(self) -> None:
        r = self.client.post("/api/accounts/9601/hold", json={"holder": "beatcut-veed", "ttl_sec": 600})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["account"]["held"])
        r = self.client.post("/api/accounts/9601/verify")
        self.assertEqual(r.status_code, 409)
        r = self.client.delete("/api/accounts/9601/hold", params={"holder": "beatcut-veed"})
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.json()["account"]["held"])


class TestUpdaterChecksum(unittest.TestCase):
    def test_missing_checksum_aborts_update(self) -> None:
        rel = updater.ReleaseInfo(
            version="9.9.9", notes="", url="",
            exe_url="https://example.com/amv-gn-bridge.exe", asset_size=0, sha256_url="",
        )
        fake = MagicMock()
        fake.__enter__.return_value = fake
        fake.headers = {}
        fake.read.side_effect = [b"a" * 200_000, b""]
        with tempfile.TemporaryDirectory() as td, patch.object(updater.urllib.request, "urlopen", return_value=fake):
            with self.assertRaises(updater.UpdateError):
                updater.download_release_exe(rel, Path(td) / "new.exe")
            self.assertFalse((Path(td) / "new.exe").exists())


if __name__ == "__main__":
    unittest.main()
