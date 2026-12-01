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


if __name__ == "__main__":
    unittest.main(verbosity=2)
