"""监控主面板预览勾选跨主机同步的 API 层测试。

验证服务端 monitor sids 清单的读写契约：
  - 首次为空、GET 结构
  - POST 写入后 rev 单调递增、清单被持久化
  - 旧 rev 的写入被拒绝（last-write-wins），不会回退新状态
  - 相同 rev 视为重复推送，不产生抖动
  - 数据目录持久化：重新加载模块后可恢复
  - 鉴权：设置 API_KEY 时无密钥被拒

运行：python -m unittest test_monitor_sync_api -v
"""

import importlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent
DATA_TMP = tempfile.mkdtemp(prefix="cdp-monitor-sync-test-")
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
class MonitorSyncApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.appmain = _import_main()
        cls.client = TestClient(cls.appmain.app)

    def setUp(self):
        # 每个用例重置服务端清单，避免顺序依赖。
        with self.appmain._STORE_LOCK:
            self.appmain.MONITOR_SIDS_STATE["sids"] = []
            self.appmain.MONITOR_SIDS_STATE["rev"] = 0
            self.appmain.save_monitor_sids()

    def _get(self):
        r = self.client.get("/api/monitor/sids")
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def _post(self, sids, rev):
        return self.client.post("/api/monitor/sids", json={"sids": sids, "rev": rev})

    def test_01_get_empty(self):
        data = self._get()
        self.assertEqual(data["sids"], [])
        self.assertEqual(data["rev"], 0)

    def test_02_post_writes_and_bumps_rev(self):
        r = self._post(["sid-a", "sid-b"], 1)
        self.assertEqual(r.status_code, 200, r.text)
        data = r.json()
        self.assertEqual(data["sids"], ["sid-a", "sid-b"])
        self.assertEqual(data["rev"], 2)
        # 再写一次，rev 继续递增
        r2 = self._post(["sid-a"], data["rev"])
        self.assertEqual(r2.json()["rev"], 3)
        self.assertEqual(r2.json()["sids"], ["sid-a"])

    def test_03_stale_rev_rejected(self):
        self._post(["new"], 5)
        # 传入更旧的 rev，应返回当前状态而非回退
        r = self._post(["old"], 1)
        data = r.json()
        self.assertEqual(data["sids"], ["new"])
        self.assertGreaterEqual(data["rev"], 6)

    def test_04_equal_rev_accepts_and_advances(self):
        first = self._post(["x"], 1).json()
        again = self._post(["y"], first["rev"]).json()
        # rev 相等视为本轮有效写入：清单被更新，rev 单调递增。
        # 前端用 push/pull 的 maxRev 回写本地时钟，不会反复构造相等 rev。
        self.assertEqual(again["rev"], first["rev"] + 1)
        self.assertEqual(again["sids"], ["y"])

    def test_05_persisted_to_disk(self):
        self._post(["p1", "p2"], 1)
        raw = self.appmain._load_json(self.appmain.MONITOR_SIDS_FILE, {})
        self.assertEqual(raw.get("sids"), ["p1", "p2"])
        self.assertEqual(raw.get("rev"), 2)

    def test_06_sids_sanitized(self):
        r = self._post(["ok", "", None, 123], 1)
        self.assertEqual(r.json()["sids"], ["ok", "123"])

    def test_07_invalid_body(self):
        r = self.client.post("/api/monitor/sids", json={"sids": "not-a-list", "rev": 1})
        self.assertEqual(r.status_code, 400)

    def test_08_requires_key_when_api_key_set(self):
        # 单独起一个带 API_KEY 的模块实例验证鉴权
        os.environ["API_KEY"] = "secret-key"
        try:
            am = _import_main()
            c = TestClient(am.app)
            r = c.get("/api/monitor/sids")
            self.assertEqual(r.status_code, 401)
            r2 = c.get("/api/monitor/sids", headers={"X-API-Key": "secret-key"})
            self.assertEqual(r2.status_code, 200)
        finally:
            os.environ.pop("API_KEY", None)
            # 恢复主测试模块的鉴权状态
            self.appmain.API_KEY = ""

    def test_09_remote_proxy_forwards_with_host_key(self):
        """远端同步走 /remote/<id>/api/monitor/sids：代理须带服务端配置的远端 key。"""
        import urllib.request
        captured = {}

        class FakeResp:
            status = 200
            # remote_http_proxy 用 resp.headers.get("Content-Type", "")
            headers = {"Content-Type": "application/json"}
            def read(self, amt=None):
                return b'{"sids":["remote-sid"],"rev":7}'
            def __enter__(self): return self
            def __exit__(self, *a): return False

        def fake_urlopen(req, timeout=None):
            captured["url"] = req.full_url
            captured["key"] = req.headers.get("X-api-key")
            captured["method"] = req.get_method()
            return FakeResp()

        import socket
        host = {"id": "remoteB", "name": "B", "base": "https://b.example", "key": "remote-secret"}
        # R3-07：请求路径 fail-closed，桩域名需显式解析到公网 IP。
        public_dns = mock.patch.object(socket, "getaddrinfo",
                                       return_value=[(2, 1, 6, "", ("93.184.216.34", 0))])
        with mock.patch.object(self.appmain, "get_remote", return_value=host), \
                public_dns, \
                mock.patch.object(urllib.request, "urlopen", side_effect=fake_urlopen):
            r = self.client.get("/remote/remoteB/api/monitor/sids")
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["sids"], ["remote-sid"])
            self.assertEqual(captured["url"], "https://b.example/api/monitor/sids")
            self.assertEqual(captured["key"], "remote-secret")
            self.assertEqual(captured["method"], "GET")

    def test_10_ws_state_broadcast_on_write(self):
        """POST 有效写入后，/ws/state 上的面板应立即收到新清单。"""
        with self.client.websocket_connect("/ws/state") as ws:
            initial = ws.receive_json()
            self.assertEqual(initial["type"], "monitor_sids")
            self.assertEqual(initial["sids"], [])
            r = self._post(["live-sid"], 1)
            self.assertEqual(r.status_code, 200)
            event = ws.receive_json()
            self.assertEqual(event["type"], "monitor_sids")
            self.assertEqual(event["sids"], ["live-sid"])
            self.assertEqual(event["rev"], r.json()["rev"])

    def test_11_ws_state_no_broadcast_on_stale_write(self):
        """旧 rev 的迟到写入被拒绝，不应触发广播调用。"""
        self._post(["current"], 5)
        with mock.patch.object(self.appmain, "broadcast_state_event", new_callable=mock.AsyncMock) as bc:
            # 旧 rev 被拒绝，handler 提前返回，不调用广播
            r = self._post(["stale"], 1)
            self.assertEqual(r.json()["sids"], ["current"])
            bc.assert_not_called()
            # 有效 rev 才触发广播
            self._post(["fresh"], 99)
            bc.assert_called_once()

    def test_13_concurrent_add_different_sids_merge(self):
        """两端以相同 rev 同时勾选不同 sid：sid 级合并保留两者，不互相覆盖。"""
        self._post(["base"], 1)  # rev=2
        # 两端都基于 rev=2 操作，各加一个 sid
        r1 = self.client.post("/api/monitor/sids", json={
            "op": "add", "sid": "from-A", "rev": 2})
        r2 = self.client.post("/api/monitor/sids", json={
            "op": "add", "sid": "from-B", "rev": 2})
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 200)
        final = self._get()
        self.assertIn("base", final["sids"])
        self.assertIn("from-A", final["sids"])
        self.assertIn("from-B", final["sids"])

    def test_14_stale_sid_remove_ignored(self):
        """迟到的取消操作不能复活/删除已被更新操作覆盖的 sid 状态。"""
        self.client.post("/api/monitor/sids", json={"op": "add", "sid": "s", "rev": 5})
        # 用很旧的 rev 取消，应被 sid 级时钟拒绝
        self.client.post("/api/monitor/sids", json={"op": "remove", "sid": "s", "rev": 1})
        self.assertIn("s", self._get()["sids"])

    def test_12_ws_state_requires_key(self):
        os.environ["API_KEY"] = "ws-secret"
        try:
            am = _import_main()
            c = TestClient(am.app)
            with self.assertRaises(Exception):
                with c.websocket_connect("/ws/state"):
                    pass
            with c.websocket_connect("/ws/state?key=ws-secret") as ws:
                self.assertEqual(ws.receive_json()["type"], "monitor_sids")
        finally:
            os.environ.pop("API_KEY", None)
            self.appmain.API_KEY = ""


if __name__ == "__main__":
    unittest.main()
