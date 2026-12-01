"""状态通道心跳与增量 pull 的契约测试。

验证：
  - /ws/state 心跳常量合理（服务端发 ping、超时计数清理僵尸连接）
  - 收到 pong 重置超时计数
  - 心跳超时后连接被清理、WS 被关闭
  - /api/monitor/sids?rev=N 与 /api/prefs?rev=N 无变化时返回 unchanged
  - rev 前进后返回完整数据

运行：python -m unittest test_state_ws_heartbeat -v
"""

import asyncio
import importlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent
DATA_TMP = tempfile.mkdtemp(prefix="cdp-state-hb-test-")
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


class FakeWebSocket:
    """模拟 WebSocket：receive 序列可控，记录 send_text / close。"""

    def __init__(self, messages):
        self.query_params = {}
        self._messages = list(messages)
        self.sent = []
        self.closed = False

    async def accept(self):
        pass

    async def send_text(self, text):
        self.sent.append(text)

    async def receive_text(self):
        if self._messages:
            return self._messages.pop(0)
        # 模拟客户端静默：永久阻塞，由 wait_for 超时打断。
        await asyncio.sleep(3600)

    async def close(self, code=None):
        self.closed = True


class HeartbeatUnitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.appmain = _import_main()

    def test_01_heartbeat_constants(self):
        self.assertGreaterEqual(self.appmain.STATE_WS_HEARTBEAT_SEC, 5)
        self.assertGreaterEqual(self.appmain.STATE_WS_MISSED_MAX, 2)
        ping = self.appmain.STATE_WS_PING
        self.assertIn('"ping"', ping)

    def test_02_receive_pong_keeps_alive_then_disconnect(self):
        # 收到若干 pong 后客户端主动断开（WebSocketDisconnect），循环正常退出。
        from fastapi import WebSocketDisconnect
        ws = FakeWebSocket([json_pong(), json_pong()])
        ws.receive_text = _sequence_then_raise(ws, WebSocketDisconnect())
        asyncio.run(self.appmain.ws_state(ws))
        self.assertTrue(ws.sent)
        self.assertTrue(ws.closed)
        self.assertNotIn(self.appmain.STATE_WS_PING, ws.sent)

    def test_03_timeout_sends_pings_then_cleans_up(self):
        # 缩短超时以便测试快速完成；客户端永不回消息。
        ws = FakeWebSocket([])
        with mock.patch.object(self.appmain, "STATE_WS_HEARTBEAT_SEC", 0.01), \
                mock.patch.object(self.appmain, "STATE_WS_MISSED_MAX", 3):
            asyncio.run(self.appmain.ws_state(ws))
        pings = [s for s in ws.sent if s == self.appmain.STATE_WS_PING]
        # 第一次超时发 ping，第二次超时发 ping，第三次超时清理（不再发）。
        self.assertEqual(len(pings), self.appmain.STATE_WS_MISSED_MAX - 1)
        self.assertTrue(ws.closed)
        self.assertNotIn(ws, self.appmain.STATE_WS_CLIENTS)

    def test_04_broadcast_payload_still_has_ping_compatible_shape(self):
        p = self.appmain.state_event_payload()
        self.assertEqual(p["type"], "monitor_sids")
        self.assertIn("prefs", p)
        self.assertIn("monitor_sids", json.dumps(p))


def json_pong():
    import json
    return json.dumps({"type": "pong"})


def _sequence_then_raise(ws, exc):
    calls = {"n": 0}

    async def receive():
        if calls["n"] < 2:
            calls["n"] += 1
            return '{"type": "pong"}'
        raise exc
    return receive


@unittest.skipUnless(TestClient is not None, "需要安装 fastapi / httpx")
class IncrementalPullApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.appmain = _import_main()
        cls.client = TestClient(cls.appmain.app)

    def setUp(self):
        with self.appmain._STORE_LOCK:
            self.appmain.MONITOR_SIDS_STATE["sids"] = []
            self.appmain.MONITOR_SIDS_STATE["rev"] = 0
            self.appmain.UI_PREFS_STATE["prefs"] = {}
            self.appmain.UI_PREFS_STATE["rev"] = 0

    def test_10_monitor_sids_incremental(self):
        self.appmain.MONITOR_SIDS_STATE["sids"] = ["a"]
        self.appmain.MONITOR_SIDS_STATE["rev"] = 5
        r = self.client.get("/api/monitor/sids?rev=5").json()
        self.assertTrue(r.get("unchanged"))
        self.assertEqual(r["rev"], 5)
        self.assertNotIn("sids", r)
        r2 = self.client.get("/api/monitor/sids?rev=4").json()
        self.assertFalse(r2.get("unchanged"))
        self.assertEqual(r2["sids"], ["a"])

    def test_11_prefs_incremental(self):
        self.appmain.UI_PREFS_STATE["prefs"] = {"theme": "light"}
        self.appmain.UI_PREFS_STATE["rev"] = 7
        r = self.client.get("/api/prefs?rev=7").json()
        self.assertTrue(r.get("unchanged"))
        self.assertEqual(r["rev"], 7)
        self.assertNotIn("prefs", r)
        r2 = self.client.get("/api/prefs?rev=6").json()
        self.assertFalse(r2.get("unchanged"))
        self.assertEqual(r2["prefs"]["theme"], "light")

    def test_12_rev_zero_always_full(self):
        r = self.client.get("/api/monitor/sids?rev=0").json()
        self.assertIn("sids", r)
        self.assertFalse(r.get("unchanged"))


if __name__ == "__main__":
    unittest.main()
