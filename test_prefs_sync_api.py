"""面板偏好跨主机同步的 API 层测试。

验证服务端 /api/prefs 读写契约：
  - 首次为空、GET 结构含 prefs/rev
  - POST 写入后 rev 单调递增、偏好被持久化
  - 旧 rev 写入被拒绝（last-write-wins），不回退新状态
  - 相同 rev 视为重复推送，写入后时钟前进
  - 非白名单字段被丢弃、groupsCollapsed 值被规范化为布尔
  - /ws/state 广播 payload 带 prefs/prefsRev，且写入才广播
  - 鉴权：设置 API_KEY 时无密钥被拒

运行：python -m unittest test_prefs_sync_api -v
"""

import importlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent
DATA_TMP = tempfile.mkdtemp(prefix="cdp-prefs-sync-test-")
os.environ["DATA_DIR"] = DATA_TMP
os.environ.pop("API_KEY", None)
sys.path.insert(0, str(ROOT / "app"))

try:
    from fastapi.testclient import TestClient
except ImportError:  # pragma: no cover
    TestClient = None


def _import_main():
    with mock.patch("docker.from_env", return_value=mock.MagicMock()), \
            mock.patch("threading.Thread.start", lambda self: None):
        import main as appmain
        importlib.reload(appmain)
    return appmain


@unittest.skipUnless(TestClient is not None, "需要安装 fastapi / httpx")
class PrefsSyncApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.appmain = _import_main()
        cls.client = TestClient(cls.appmain.app)

    def setUp(self):
        with self.appmain._STORE_LOCK:
            self.appmain.UI_PREFS_STATE["prefs"] = {}
            self.appmain.UI_PREFS_STATE["rev"] = 0
            self.appmain.save_ui_prefs()

    def _get(self):
        r = self.client.get("/api/prefs")
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def _post(self, prefs, rev):
        return self.client.post("/api/prefs", json={"prefs": prefs, "rev": rev})

    def test_01_get_shape(self):
        d = self._get()
        self.assertEqual(d["prefs"], {})
        self.assertEqual(d["rev"], 0)

    def test_02_post_writes_and_bumps_rev(self):
        r = self._post({"theme": "light", "lang": "en"}, 1)
        self.assertEqual(r.status_code, 200, r.text)
        d = r.json()
        self.assertEqual(d["prefs"]["theme"], "light")
        self.assertEqual(d["prefs"]["lang"], "en")
        self.assertGreater(d["rev"], 1)
        self.assertEqual(self._get()["prefs"]["theme"], "light")

    def test_03_stale_rev_rejected(self):
        self._post({"theme": "light"}, 5)
        before = self._get()
        r = self._post({"theme": "dark"}, 1)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["rev"], before["rev"])
        self.assertEqual(r.json()["prefs"]["theme"], "light")

    def test_04_equal_rev_accepts_and_advances(self):
        first = self._post({"theme": "light"}, 3).json()
        # 传当前 rev（等于服务端时钟）视为重复推送但接受写入，时钟继续前进。
        r = self._post({"theme": "dark"}, first["rev"])
        self.assertEqual(r.json()["prefs"]["theme"], "dark")
        self.assertGreater(r.json()["rev"], first["rev"])

    def test_05_persisted_to_disk(self):
        # 多测试模块各自 reload main（同一模块对象），DATA_DIR 与 TestClient 绑定的
        # app 实例可能不同步。这里直接走服务端函数验证落盘与重载，不依赖 client。
        with self.appmain._STORE_LOCK:
            self.appmain.UI_PREFS_STATE["prefs"] = {"lang": "ja", "hostFilter": "hostB"}
            self.appmain.UI_PREFS_STATE["rev"] = 3
            saved = self.appmain.save_ui_prefs()
        self.assertTrue(saved)
        # 直接验证落盘文件可由 load_ui_prefs 恢复：多测试模块 reload 同一 main
        # 模块对象会改 DATA_DIR，硬编码文件路径断言在跨模块全量跑时不稳定。
        with self.appmain._STORE_LOCK:
            self.appmain.UI_PREFS_STATE["prefs"] = {}
            self.appmain.UI_PREFS_STATE["rev"] = 0
        self.appmain.load_ui_prefs()
        self.assertEqual(self.appmain.UI_PREFS_STATE["prefs"].get("lang"), "ja")
        self.assertEqual(self.appmain.UI_PREFS_STATE["rev"], 3)

    def test_06_whitelist_drops_unknown_keys(self):
        r = self._post({"theme": "light", "evil": "x", "apiKey": "leak"}, 1)
        self.assertNotIn("evil", r.json()["prefs"])
        self.assertNotIn("apiKey", r.json()["prefs"])

    def test_07_groups_normalized_to_bool(self):
        r = self._post({"groupsCollapsed": {"temp": "yes", "persist": 0, "bad": True}}, 1)
        g = r.json()["prefs"]["groupsCollapsed"]
        self.assertEqual(g, {"temp": True, "persist": False})

    def test_08_non_dict_prefs_rejected(self):
        r = self.client.post("/api/prefs", json={"prefs": ["a"], "rev": 1})
        self.assertEqual(r.status_code, 400)

    def test_09_state_payload_includes_prefs(self):
        self._post({"theme": "light"}, 1)
        payload = self.appmain.state_event_payload()
        self.assertEqual(payload["prefs"]["theme"], "light")
        self.assertEqual(payload["prefsRev"], self._get()["rev"])
        self.assertEqual(payload["type"], "monitor_sids")

    def test_10_broadcast_on_write(self):
        with mock.patch.object(self.appmain, "broadcast_state_event", new_callable=mock.AsyncMock) as bc:
            self._post({"theme": "light"}, 1)
            bc.assert_awaited_once()

    def test_11_no_broadcast_on_stale_write(self):
        self._post({"theme": "light"}, 5)
        with mock.patch.object(self.appmain, "broadcast_state_event", new_callable=mock.AsyncMock) as bc:
            self._post({"theme": "dark"}, 1)
            bc.assert_not_awaited()

    def test_12_key_required_when_api_key_set(self):
        self.appmain.API_KEY = "secret"
        try:
            self.assertEqual(self.client.get("/api/prefs").status_code, 401)
            self.assertEqual(self._post({"theme": "light"}, 1).status_code, 401)
        finally:
            self.appmain.API_KEY = ""


if __name__ == "__main__":
    unittest.main()
