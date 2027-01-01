"""第 13 轮全局抓包与订阅健壮性回归测试。

覆盖：脏过滤配置、非法分页参数、正则缓存、命令发送失败清理、共享连接对象校验。
运行：python -m unittest test_r13_fixes -v
"""

import json
import sys
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import app.main  # noqa: F401
from app import global_capture_core as g


class R13FiltersTests(unittest.TestCase):
    def setUp(self):
        g._FILTERS = None

    def tearDown(self):
        g._FILTERS = None
        g._save_filters(g.default_filters())

    def test_load_filters_normalizes_dirty_data(self):
        dirty = {
            "redact_headers": 0,
            "hide_keywords": [None, 42, {"a": 1}, "  ad  "],
            "hide_status": ["4xx", 404],
            "hide_regex": 12345,
        }
        path = Path(g._filter_path())
        old = path.read_text(encoding="utf-8") if path.exists() else None
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(dirty), encoding="utf-8")
        try:
            out = g._load_filters()
        finally:
            if old is None:
                path.unlink(missing_ok=True)
            else:
                path.write_text(old, encoding="utf-8")
        self.assertIs(out["redact_headers"], True)
        self.assertEqual(out["hide_keywords"], ["ad"])
        self.assertEqual(out["hide_status"], ["4xx", "404"])
        self.assertEqual(out["hide_regex"], "")

    def test_compile_regex_bounds_and_caches(self):
        self.assertIsNone(g._compile_regex("x" * 501))
        self.assertIsNone(g._compile_regex("[unclosed"))
        self.assertIs(g._compile_regex("abc"), g._compile_regex("abc"))

    def test_query_rows_tolerates_bad_pagination(self):
        with g._RECORD_LOCK:
            g._RECORDS.clear()
            g._RECORDS.append({"seq": 1, "type": "other", "status": 200,
                               "inst": "a", "method": "GET", "url": "http://a/",
                               "rid": "r1", "sid": "s1", "tid": "t1"})
        try:
            r = g.query_rows({"limit": "abc", "offset": {}})
            self.assertEqual(r["returned"], 1)
            r2 = g.query_rows({"limit": 0})
            self.assertEqual(r2["returned"], 1)
        finally:
            with g._RECORD_LOCK:
                g._RECORDS.clear()


class R13SubTests(unittest.TestCase):
    def test_command_cleans_pending_on_send_failure(self):
        sub = g.Subscription("s1", "t1", "127.0.0.1", "A", "T", "http://a/")
        sub.alive = True
        sub.ws = SimpleNamespace(send=mock.Mock(side_effect=OSError("broken")))
        with self.assertRaises(OSError):
            sub.command("Network.getResponseBody", {"requestId": "r1"})
        self.assertEqual(sub.pending, {})

    def test_stop_link_with_expected_keeps_winner(self):
        winner = SimpleNamespace(stop=threading.Event(), ws=None)
        loser = SimpleNamespace(stop=threading.Event(), ws=None)
        with g._LINKS_LOCK:
            g._LINKS["s1"] = winner
            g._MODES["s1"] = "shared"
        try:
            g._stop_link("s1", expected=loser)
            self.assertFalse(winner.stop.is_set())
            self.assertFalse(loser.stop.is_set())
            with g._LINKS_LOCK:
                self.assertIs(g._LINKS.get("s1"), winner)
            g._stop_link("s1", expected=winner)
            self.assertTrue(winner.stop.is_set())
            with g._LINKS_LOCK:
                self.assertNotIn("s1", g._LINKS)
        finally:
            with g._LINKS_LOCK:
                g._LINKS.pop("s1", None)
                g._MODES.pop("s1", None)


if __name__ == "__main__":
    unittest.main()
