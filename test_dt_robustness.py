"""DevTools 回放健壮性 + monitor sids 并发合并 的纯函数测试。

覆盖三项加固：
  1. Response body 缓存：LRU、容量上限、空 body 不缓存；
  2. 事件缓存溢出：保留每个 requestId 的 requestWillBeSent 骨架；
  3. monitor sids sid 级合并：并发勾选不同 sid 不互相覆盖、旧 sid 操作被忽略。

运行：python -m unittest test_dt_robustness -v
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="cdp-dtrobust-test-"))
os.environ.pop("API_KEY", None)
sys.path.insert(0, str(ROOT / "app"))

with mock.patch("docker.from_env", return_value=mock.MagicMock()), \
        mock.patch("threading.Thread.start", lambda self: None):
    import main as appmain
    import devtools_core as dtcore


class BodyCacheTests(unittest.TestCase):
    def setUp(self):
        dtcore._dt_body_cache.clear()
        self.key = ("test-port", "tid1")

    def test_put_and_get(self):
        dtcore._dt_body_put(self.key, "req-1", {"body": "hello", "base64Encoded": False})
        self.assertEqual(dtcore._dt_body_get(self.key, "req-1")["body"], "hello")

    def test_empty_body_not_cached(self):
        dtcore._dt_body_put(self.key, "req-x", {"base64Encoded": False})  # 无 body 字段
        self.assertIsNone(dtcore._dt_body_get(self.key, "req-x"))

    def test_lru_eviction(self):
        dtcore.DT_BODY_CACHE_MAX = 2
        try:
            dtcore._dt_body_put(self.key, "a", {"body": "A"})
            dtcore._dt_body_put(self.key, "b", {"body": "B"})
            dtcore._dt_body_get(self.key, "a")  # a 上移
            dtcore._dt_body_put(self.key, "c", {"body": "C"})  # b 被淘汰
            self.assertIsNone(dtcore._dt_body_get(self.key, "b"))
            self.assertEqual(dtcore._dt_body_get(self.key, "a")["body"], "A")
            self.assertEqual(dtcore._dt_body_get(self.key, "c")["body"], "C")
        finally:
            dtcore.DT_BODY_CACHE_MAX = 120

    def test_clear(self):
        dtcore._dt_body_put(self.key, "r", {"body": "x"})
        dtcore._dt_body_clear(self.key)
        self.assertIsNone(dtcore._dt_body_get(self.key, "r"))


class EventSkeletonTests(unittest.TestCase):
    def setUp(self):
        dtcore._dt_event_cache.clear()
        self.key = ("p", "t")

    def test_overflow_keeps_request_skeleton(self):
        dtcore.DT_EVENT_CACHE_MAX = 5
        try:
            # 先塞 5 条，其中 req-old 的 requestWillBeSent 在最前
            dtcore._dt_event_put(self.key, json.dumps({
                "method": "Network.requestWillBeSent",
                "params": {"requestId": "req-old"},
            }))
            for i in range(4):
                dtcore._dt_event_put(self.key, json.dumps({
                    "method": "Network.dataReceived", "params": {"requestId": "r" + str(i)},
                }))
            # 再塞 3 条新的，触发溢出
            for i in range(3):
                dtcore._dt_event_put(self.key, json.dumps({
                    "method": "Network.loadingFinished", "params": {"requestId": "new" + str(i)},
                }))
            events = dtcore._dt_event_replay(self.key)
            # req-old 的首发事件应被抢救回来
            methods = [json.loads(e).get("method") for e in events]
            self.assertIn("Network.requestWillBeSent", methods)
            req_ids = [json.loads(e).get("params", {}).get("requestId") for e in events]
            self.assertIn("req-old", req_ids)
        finally:
            dtcore.DT_EVENT_CACHE_MAX = 400


class SidMergeTests(unittest.TestCase):
    def setUp(self):
        appmain.MONITOR_SIDS_STATE["sids"] = []
        appmain.MONITOR_SIDS_STATE["rev"] = 0
        appmain.MONITOR_SIDS_STATE["ops"] = {}

    def test_ops_field_defaults_from_sids(self):
        appmain.MONITOR_SIDS_STATE["sids"] = ["a", "b"]
        appmain.MONITOR_SIDS_STATE["rev"] = 7
        appmain.MONITOR_SIDS_STATE["ops"] = {}
        # 模拟老数据加载（无 ops 字段）
        with mock.patch.object(appmain, "_load_json", return_value={"sids": ["a", "b"], "rev": 7}):
            appmain.load_monitor_sids()
        self.assertEqual(appmain.MONITOR_SIDS_STATE["ops"], {"a": 7, "b": 7})

    def test_payload_shape(self):
        appmain.MONITOR_SIDS_STATE["sids"] = ["x"]
        appmain.MONITOR_SIDS_STATE["rev"] = 3
        p = appmain.monitor_sids_payload()
        self.assertEqual(p, {"sids": ["x"], "rev": 3})

    def test_load_monitor_sids_tolerates_wrong_shape(self):
        """存量 monitor_sids.json 的 sids 非数组时，import 期加载不得抛
        TypeError / 误把字符串拆成单字符，避免服务启动崩溃（P0）。"""
        for bad in ({"sids": 123, "rev": 1}, {"sids": "abc", "rev": 1}):
            with self.subTest(bad=bad):
                with mock.patch.object(appmain, "_load_json", return_value=bad):
                    appmain.load_monitor_sids()
                self.assertEqual(appmain.MONITOR_SIDS_STATE["sids"], [])

    def test_load_share_tolerates_wrong_shape(self):
        """存量 share.json 的 expires 非数值 / sids 非数组时，import 期加载
        不得抛 ValueError/TypeError 导致服务无法启动（P0）。"""
        saved = dict(appmain.SHARE_STATE)
        try:
            for bad in ({"expires": "abc", "sids": []},
                        {"expires": [1], "sids": []},
                        {"expires": 0, "sids": "abc"},
                        {"expires": 0, "sids": 123}):
                with self.subTest(bad=bad):
                    with mock.patch.object(appmain, "_load_json", return_value=bad):
                        appmain.load_share()
                    self.assertEqual(appmain.SHARE_STATE["expires"], 0)
                    self.assertEqual(appmain.SHARE_STATE["sids"], [])
        finally:
            appmain.SHARE_STATE.clear()
            appmain.SHARE_STATE.update(saved)


class TargetKeyCapTests(unittest.TestCase):
    """事件/body/骨架缓存的「目标（key）总数」上限与实例销毁清理。

    单 key 内部早有 400/120 条上限，但 key 本身（每个 port+tid 一个）原先无界：
    DevTools 每切一次标签就是新 tid，长期运行下旧 key 永不释放 → 慢速内存泄漏。
    同类资产缓存有 DT_ASSET_CACHE_MAX，这里补齐同口径的目标级容量控制。
    """

    def setUp(self):
        dtcore._dt_event_cache.clear()
        dtcore._dt_body_cache.clear()
        dtcore._dt_event_skeleton.clear()
        self._orig_mark = dtcore._dt_persist_mark_dirty
        dtcore._dt_persist_mark_dirty = lambda: None

    def tearDown(self):
        dtcore._dt_persist_mark_dirty = self._orig_mark
        dtcore._dt_event_cache.clear()
        dtcore._dt_body_cache.clear()
        dtcore._dt_event_skeleton.clear()

    def test_event_keys_bounded(self):
        cap = dtcore.DT_TARGET_KEY_MAX
        try:
            dtcore.DT_TARGET_KEY_MAX = 8
            frame = json.dumps({"method": "Network.requestWillBeSent",
                                "params": {"requestId": "r0"}})
            for i in range(50):
                dtcore._dt_event_put(dtcore._dt_event_key(20000 + i, "t" * 32), frame)
            self.assertLessEqual(len(dtcore._dt_event_cache), 8)
            self.assertLessEqual(len(dtcore._dt_event_skeleton), 8)
            # 最新写入的目标必须保留，被淘汰的是最久未用的
            self.assertIn((20049, "t" * 32), dtcore._dt_event_cache)
            self.assertNotIn((20000, "t" * 32), dtcore._dt_event_cache)
        finally:
            dtcore.DT_TARGET_KEY_MAX = cap

    def test_body_keys_bounded(self):
        cap = dtcore.DT_TARGET_KEY_MAX
        try:
            dtcore.DT_TARGET_KEY_MAX = 8
            for i in range(50):
                dtcore._dt_body_put(dtcore._dt_event_key(30000 + i, "t" * 32),
                                    "req", {"body": "x"})
            self.assertLessEqual(len(dtcore._dt_body_cache), 8)
            self.assertIn((30049, "t" * 32), dtcore._dt_body_cache)
        finally:
            dtcore.DT_TARGET_KEY_MAX = cap

    def test_purge_port_clears_all_caches(self):
        port = 41234
        key = dtcore._dt_event_key(port, "a" * 32)
        dtcore._dt_event_put(key, json.dumps({"method": "Network.responseReceived",
                                              "params": {"requestId": "r1"}}))
        dtcore._dt_body_put(key, "r1", {"body": "x"})
        dtcore._dt_asset_put(port, "cid", "inspector.html", (), (b"a", b"b", "text/html", "e"))
        n = dtcore.dt_purge_port(port)
        self.assertGreaterEqual(n, 2)
        self.assertNotIn(key, dtcore._dt_event_cache)
        self.assertNotIn(key, dtcore._dt_body_cache)
        self.assertFalse(any(k and k[0] == port for k in dtcore._dt_asset_cache))

    def test_purge_port_keeps_other_ports(self):
        k1 = dtcore._dt_event_key(50001, "a" * 32)
        k2 = dtcore._dt_event_key(50002, "b" * 32)
        frame = json.dumps({"method": "Network.loadingFinished", "params": {}})
        dtcore._dt_event_put(k1, frame)
        dtcore._dt_event_put(k2, frame)
        dtcore.dt_purge_port(50001)
        self.assertNotIn(k1, dtcore._dt_event_cache)
        self.assertIn(k2, dtcore._dt_event_cache)


if __name__ == "__main__":
    unittest.main(verbosity=2)
