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
        with g._ENUM_LOCK:
            g._ENUM_FAILS.clear()

    def tearDown(self):
        with g._SUBS_LOCK:
            g._SUBS.clear()
        with g._LINKS_LOCK:
            g._LINKS.clear()
        g._MODES.clear()
        with g._ENUM_LOCK:
            g._ENUM_FAILS.clear()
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


    def test_enum_uses_short_timeout(self):
        """枚举应把 ENUM_TIMEOUT（默认 2s）传给 cdp_http，而不是 5s 默认超时。"""
        seen = []

        def fake(sid, path, timeout=None):
            seen.append((sid, path, timeout))
            return []

        items = {"s1": {"status": "running", "container_name": "c1"}}
        with mock.patch.object(app.main, "cdp_http", side_effect=fake), \
             mock.patch.object(app.main, "container_ip_for_sid", return_value="127.0.0.2"):
            g._reconcile_once(items)
        self.assertTrue(seen)
        self.assertEqual(seen[0][1], "/json/list")
        self.assertEqual(seen[0][2], g.ENUM_TIMEOUT)
        self.assertLessEqual(g.ENUM_TIMEOUT, 2.0)

    def test_enum_accepts_legacy_two_arg_fake(self):
        """兼容只接收 (sid, path) 的旧打桩函数：TypeError 时回退无超时参数调用。"""
        items = {"s1": {"status": "running", "container_name": "c1"}}
        with mock.patch.object(app.main, "cdp_http", new=lambda sid, path: []), \
             mock.patch.object(app.main, "container_ip_for_sid", return_value="127.0.0.2"):
            g._reconcile_once(items)
        self.assertEqual(g._ENGINE["errors"], 0)
        with g._ENUM_LOCK:
            self.assertNotIn("s1", g._ENUM_FAILS)

    def test_enum_backoff_skips_after_threshold_and_resets_on_success(self):
        """连续失败达到阈值后进入退避（本轮跳过、保留订阅），到期重试成功后清零。"""
        sub = self._fake_sub(sid="s9", tid="t9")
        with g._SUBS_LOCK:
            g._SUBS[("s9", "t9")] = sub
        items = {"s9": {"status": "running", "container_name": "c9"}}
        calls = {"n": 0}

        def fail(sid, path, timeout=None):
            calls["n"] += 1
            raise RuntimeError("down")

        with mock.patch.object(app.main, "cdp_http", side_effect=fail), \
             mock.patch.object(app.main, "container_ip_for_sid", return_value="127.0.0.2"):
            for _ in range(g.ENUM_BACKOFF_FAILS):
                g._reconcile_once(items)
            self.assertEqual(calls["n"], g.ENUM_BACKOFF_FAILS)
            with g._ENUM_LOCK:
                st = g._ENUM_FAILS.get("s9") or {}
                self.assertEqual(st.get("fails"), g.ENUM_BACKOFF_FAILS)
                self.assertGreater(st.get("next", 0), time.time())
            # 退避期内：不再调用 cdp_http，也不停掉已有订阅
            g._reconcile_once(items)
            self.assertEqual(calls["n"], g.ENUM_BACKOFF_FAILS)
            with g._SUBS_LOCK:
                self.assertIn(("s9", "t9"), g._SUBS)
        # 到期后重试成功：退避状态清零，标签消失时订阅正常回收
        with g._ENUM_LOCK:
            g._ENUM_FAILS["s9"]["next"] = 0
        with mock.patch.object(app.main, "cdp_http", return_value=[]), \
             mock.patch.object(app.main, "container_ip_for_sid", return_value="127.0.0.2"):
            g._reconcile_once(items)
        with g._ENUM_LOCK:
            self.assertNotIn("s9", g._ENUM_FAILS)
        with g._SUBS_LOCK:
            self.assertNotIn(("s9", "t9"), g._SUBS)
        sub.stop.set.assert_called_once()

    def test_stopped_instance_prunes_backoff_state(self):
        """实例停止后清理其退避记录，避免 _ENUM_FAILS 无限增长。"""
        items = {"sx": {"status": "running", "container_name": "cx"}}
        with mock.patch.object(app.main, "cdp_http", side_effect=RuntimeError("down")):
            g._reconcile_once(items)
        with g._ENUM_LOCK:
            self.assertIn("sx", g._ENUM_FAILS)
        g._reconcile_once({})
        with g._ENUM_LOCK:
            self.assertNotIn("sx", g._ENUM_FAILS)


class CdpHttpTimeoutTests(unittest.TestCase):
    def test_timeout_is_passed_and_clamped(self):
        """cdp_http 的 timeout 参数透传给 urlopen 并夹到 [0.2, 30]。"""
        import urllib.request as ur
        m = app.main
        for given, expect in ((1.5, 1.5), (0.01, 0.2), (99, 30.0), (None, 5.0)):
            with mock.patch.object(m, "get_instance", return_value={"sid": "s1"}), \
                 mock.patch.object(m, "container_ip_for_sid", return_value="10.0.0.2"), \
                 mock.patch.object(m, "auth_exempt", create=True, return_value=True), \
                 mock.patch.object(ur, "urlopen") as up:
                up.return_value.__enter__.return_value.read.return_value = b"[]"
                m.cdp_http("s1", "/json/list", timeout=given)
                used = up.call_args.kwargs.get("timeout")
                self.assertAlmostEqual(used, expect, places=2)


if __name__ == "__main__":
    unittest.main()
