"""Unit tests for canonical single-browser lease ownership and workaround policies in amv-gn-bridge."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from amv_gn_bridge import engine, gateway, settings as settings_mod
from amv_gn_bridge.telemetry_db import TelemetryDB


class TestBrowserLeaseOwnership(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.db = TelemetryDB(db_path=self.tmp / "telemetry.db")
        self._patches = [
            patch.object(engine, "CONFIG_DIR", str(self.tmp)),
            patch.object(engine, "CONFIG_PATH", str(self.tmp / "accounts.json")),
            patch.object(engine, "LOGIN_STATE_PATH", str(self.tmp / "account_state.json")),
            patch.object(engine, "ACCOUNT_META_PATH", str(self.tmp / "account_meta.json")),
            patch.object(engine, "LEGACY_GEMINI_ACCOUNTS_PATH", str(self.tmp / "nonexistent_legacy.json")),
            patch.object(settings_mod, "CONFIG_DIR", str(self.tmp)),
            patch.object(settings_mod, "SETTINGS_PATH", str(self.tmp / "settings.json")),
            patch.object(engine, "telemetry_db", self.db),
            patch.object(gateway, "telemetry_db", self.db),
        ]
        for p in self._patches:
            p.start()

        self.pool = engine.GeminiPool(mode="hot", standby_timeout_sec=120)
        for i, port in enumerate((9611, 9612)):
            self.pool.add_account(name=f"acct{i + 1}", port=port, profile_dir=str(self.tmp / f"p{i + 1}"))
        self.pool.workers = [w for w in self.pool.workers if w.port in (9611, 9612)]
        self.orig_gw_engine = gateway.engine
        gateway.engine = self.pool
        self.client = TestClient(gateway.app)

    def tearDown(self) -> None:
        gateway.engine = self.orig_gw_engine
        for p in reversed(self._patches):
            p.stop()
        self._td.cleanup()

    def test_shared_tabs_lease_reuses_same_browser_and_keeps_alive_until_last_release(self) -> None:
        w = self.pool.get_worker(9611)
        assert w is not None
        alive_state = {"up": False}
        launch_calls = []

        async def fake_ensure(visible: bool = True, start_url: str = engine.GEMINI_URL) -> bool:
            launch_calls.append((visible, start_url))
            alive_state["up"] = True
            return True

        tabs_state = []

        def fake_tab_sync(port: int, target_url: str):
            tabs_state.append((port, target_url))
            return {"opened_tab": True, "reused_tab": False}

        with patch.object(w, "is_alive", side_effect=lambda: alive_state["up"]), \
             patch.object(w, "ensure_running", side_effect=fake_ensure), \
             patch.object(w, "close", AsyncMock(side_effect=lambda force=True: alive_state.update(up=False))), \
             patch.object(self.pool, "_ensure_cdp_tab_sync", side_effect=fake_tab_sync):
            # 1) First tenant (VEED) opens canonical port 9611
            r1 = self.client.post("/api/accounts/9611/lease", json={
                "holder": "beatcut-veed", "target_url": "https://www.veed.io/ai-playground",
            })
            self.assertEqual(r1.status_code, 200, r1.text)
            d1 = r1.json()
            self.assertEqual(d1["port"], 9611)
            self.assertFalse(d1["reused_browser"])
            self.assertEqual(len(launch_calls), 1)

            # 2) Second tenant (Grok) on same account under shared_tabs reuses 9611 browser -> 2nd tab, NO new launch
            r2 = self.client.post("/api/accounts/9611/lease", json={
                "holder": "beatcut-grok", "target_url": "https://grok.com/",
            })
            self.assertEqual(r2.status_code, 200, r2.text)
            d2 = r2.json()
            self.assertEqual(d2["port"], 9611)
            self.assertTrue(d2["reused_browser"])
            self.assertTrue(d2["opened_tab"])
            self.assertEqual(len(launch_calls), 1)
            self.assertEqual({l["holder"] for l in d2["leases"]}, {"beatcut-veed", "beatcut-grok"})

            # 3) Closing only VEED keeps browser alive because Grok lease remains active
            rc1 = self.client.post("/api/accounts/9611/close?holder=beatcut-veed")
            self.assertEqual(rc1.status_code, 200)
            self.assertTrue(rc1.json()["account"]["kept_alive_for_other_leases"])
            self.assertTrue(alive_state["up"])

            # 4) Closing last tenant (Grok) closes the browser cleanly
            rc2 = self.client.post("/api/accounts/9611/close?holder=beatcut-grok")
            self.assertEqual(rc2.status_code, 200)
            self.assertFalse(alive_state["up"])

    def test_exclusive_policy_and_settings_toggle(self) -> None:
        r_bad = self.client.post("/api/settings", json={"lease_policy": "bogus"})
        self.assertEqual(r_bad.status_code, 400)

        r_ok = self.client.post("/api/settings", json={"lease_policy": "exclusive"})
        self.assertEqual(r_ok.status_code, 200)
        self.assertEqual(r_ok.json()["lease_policy"], "exclusive")

        w = self.pool.get_worker(9611)
        assert w is not None
        with patch.object(w, "is_alive", return_value=True), \
             patch.object(w, "ensure_running", AsyncMock(return_value=True)), \
             patch.object(self.pool, "_ensure_cdp_tab_sync", return_value={"opened_tab": True, "reused_tab": False}):
            r1 = self.client.post("/api/accounts/9611/lease", json={
                "holder": "beatcut-dola", "target_url": "https://www.dola.com/chat/",
            })
            self.assertEqual(r1.status_code, 200, r1.text)
            r2 = self.client.post("/api/accounts/9611/lease", json={
                "holder": "beatcut-grok", "target_url": "https://grok.com/",
            })
            self.assertEqual(r2.status_code, 409)
            self.pool.release_account(9611, "beatcut-dola")


if __name__ == "__main__":
    unittest.main()
