"""全局抓包协调线程回归：并发枚举 + 枚举瞬时失败不误删现有订阅/连接。

本机无 Docker/真实 CDP，全部通过 mock cdp_http 验证。
"""
import time
import types
import unittest
from unittest import mock

import app.main
from app import global_capture_core as g


class ReconcileTests(unittest.TestCase):
    def setUp(self):
        self._shared = g._SHARED_ENABLED
        g._SHARED_ENABLED = False  # 强制回退 per-tab，避免测试里真建浏览器级 WS
        with g._SUBS_LOCK:
            g._SUBS.clear()
        with g._LINKS_LOCK:
            g._LINKS.clear()
        g._MODES.clear()
        with g._ENGINE_LOCK:
            g._ENGINE["errors"] = 0

    def tearDown(self):
        with g._SUBS_LOCK:
            g._SUBS.clear()
        with g._LINKS_LOCK:
            g._LINKS.clear()
        g._MODES.clear()
        g._SHARED_ENABLED = self._shared

    @staticmethod
    def _fake_sub(sid="s1", tid="t1"):
        return types.SimpleNamespace(
            sid=sid, tid=tid, alive=True, ws=None,
            stop=mock.Mock(),
        )

    def test_enum_failure_keeps_existing_subscription(self):
        """CDP 枚举超时不得停掉该实例已有的正常订阅（否则瞬时超时即丢包）。"""
        sub = self._fake_sub()
        with g._SUBS_LOCK:
            g._SUBS[("s1", "t1")] = sub
        items = {"s1": {"status": "running", "container_name": "c1"}}
        with mock.patch.object(app.main, "cdp_http", side_effect=RuntimeError("timeout")):
            g._reconcile_once(items)
        with g._SUBS_LOCK:
            self.assertIn(("s1", "t1"), g._SUBS)
        self.assertGreaterEqual(g._ENGINE["errors"], 1)

    def test_enum_failure_keeps_shared_link(self):
        """枚举瞬时失败不得关闭该实例共享连接。"""
        link = types.SimpleNamespace(alive=True, sid="s1", stop=mock.Mock())
        with g._LINKS_LOCK:
            g._LINKS["s1"] = link
        items = {"s1": {"status": "running", "container_name": "c1"}}
        with mock.patch.object(app.main, "cdp_http", side_effect=RuntimeError("timeout")):
            g._reconcile_once(items)
        with g._LINKS_LOCK:
            self.assertIn("s1", g._LINKS)
        link.stop.assert_not_called()

    def test_stopped_instance_cleans_link_and_subs(self):
        """实例已停止时必须清理共享连接与回退订阅，避免泄漏。"""
        link = types.SimpleNamespace(alive=True, sid="s1", stop=mock.Mock())
        with g._LINKS_LOCK:
            g._LINKS["s1"] = link
        with g._SUBS_LOCK:
            g._SUBS[("s1", "t1")] = self._fake_sub()
        with mock.patch.object(app.main, "cdp_http", side_effect=RuntimeError("not running")):
            g._reconcile_once({})
        with g._LINKS_LOCK:
            self.assertNotIn("s1", g._LINKS)
        with g._SUBS_LOCK:
            self.assertNotIn(("s1", "t1"), g._SUBS)

    def test_successful_enum_stops_vanished_tab(self):
        """枚举成功但标签已关闭时，旧订阅应被正常停止。"""
        sub = self._fake_sub()
        with g._SUBS_LOCK:
            g._SUBS[("s1", "t1")] = sub
        items = {"s1": {"status": "running", "container_name": "c1"}}
        with mock.patch.object(app.main, "cdp_http", return_value=[]), \
             mock.patch.object(app.main, "container_ip_for_sid", return_value="127.0.0.2"):
            g._reconcile_once(items)
        with g._SUBS_LOCK:
            self.assertNotIn(("s1", "t1"), g._SUBS)
        sub.stop.set.assert_called_once()

    def test_enum_runs_concurrently(self):
        """失联实例的 CDP 超时不应串行阻塞其它实例的枚举。"""
        def slow_http(sid, path):
            time.sleep(0.4)
            return []

        items = {"s%d" % i: {"status": "running", "container_name": "c%d" % i}
                 for i in range(3)}
        with mock.patch.object(app.main, "cdp_http", side_effect=slow_http), \
             mock.patch.object(app.main, "container_ip_for_sid", return_value="127.0.0.2"):
            t0 = time.monotonic()
            g._reconcile_once(items)
            elapsed = time.monotonic() - t0
        # 串行至少 1.2s；并发应接近 0.4s
        self.assertLess(elapsed, 1.05, "枚举仍存在串行阻塞: %.2fs" % elapsed)


if __name__ == "__main__":
    unittest.main()
