"""第 23 轮：取证、事件时间线与抓包分析回归。

覆盖：审计/调用窗口上下界与乱序容错、坏 created 不拖垮列表、id 不符的包拒绝读取、
删除区分不存在、超大单包不落盘、include_bodies 严格布尔、窗口非有限值拒绝、
TTFB 用 receiveHeadersStart、WS 载荷先脱敏后截断、状态闭环、过滤保存失败内存不变、
HAR 与查询筛选口径一致、HAR 截止时间按单调时钟逐次重算、响应体瞬时失败不缓存、
base64 文本还原与字节数不解码估算。
"""

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import app.main as main  # noqa: E402,F401
import app.store_core as store  # noqa: E402
from app import forensics_core as fc  # noqa: E402
from app import global_capture_core as g  # noqa: E402


def _capture_rec(seq, url, **kw):
    rec = {
        "seq": seq, "ts": 1700000000000 + seq, "sid": "s1", "inst": "A", "mode": "full",
        "tid": "t1", "tab_title": "页", "tab_url": "http://tab/", "rid": "r%d" % seq,
        "method": "GET", "url": url, "status": 200, "status_text": "", "type": "xhr",
        "mime": "application/json", "size": 100, "duration_ms": 50,
        "req_headers": {"Host": "a.com"}, "resp_headers": {}, "failed": "",
        "from_cache": False, "wall_time": "", "origin": "page", "frame_url": "",
        "post_data": "", "timings": {},
    }
    rec.update(kw)
    return rec


class _CapBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="cdp-r23-"))
        self._pd = mock.patch.object(main, "DATA_DIR", self.tmp)
        self._pd.start()
        self.addCleanup(self._pd.stop)
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self._old_filters = g._save_filters(g.default_filters())
        self.addCleanup(lambda: g._save_filters(g.default_filters()))
        with g._RECORD_LOCK:
            g._RECORDS.clear()
            g._PENDING.clear()
        with g._BODY_CACHE_LOCK:
            g._BODY_CACHE.clear()
        with g._WS_FRAMES_LOCK:
            g._WS_FRAMES.clear()
            g._WS_CONN.clear()
        g._SEQ[0] = 0

    def _add(self, url, **kw):
        with g._RECORD_LOCK:
            g._SEQ[0] += 1
            rec = _capture_rec(g._SEQ[0], url, **kw)
            g._RECORDS.append(rec)
            return rec


class ForensicsR23Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="cdp-r23-f-"))
        self._pd = mock.patch.object(main, "DATA_DIR", self.tmp)
        self._pd.start()
        self._ps = mock.patch.dict(store.STORE_FILES, {"audit": self.tmp / "audit_log.json"})
        self._ps.start()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.addCleanup(self._ps.stop)
        self.addCleanup(self._pd.stop)
        with g._RECORD_LOCK:
            g._RECORDS.clear()
        with fc._CALLS_LOCK:
            fc.CDP_CALLS.clear()
        self._fdir = self.tmp / fc.DIR_NAME
        self._fdir.mkdir(parents=True, exist_ok=True)

    def _pack(self, fid, created=1000.0, **extra):
        d = {"id": fid, "created": created, "level": "incident", "requests": []}
        d.update(extra)
        (self._fdir / (fid + ".json")).write_text(json.dumps(d), encoding="utf-8")

    def test_bad_created_does_not_break_list(self):
        fid1, fid2 = "f" + "%020x" % 1, "f" + "%020x" % 2
        self._pack(fid1, created="bad")
        self._pack(fid2, created=2000.0)
        packs = fc.list_packs()
        self.assertEqual(len(packs), 2)
        self.assertEqual(packs[0]["id"], fid2)

    def test_get_pack_rejects_id_mismatch_and_delete_reports_missing(self):
        fid1, fid2 = "f" + "%020x" % 1, "f" + "%020x" % 2
        self._pack(fid1)
        self._pack(fid2, created=5.0)
        # 文件内容 id 与文件名不一致（串号/伪造）
        (self._fdir / (fid2 + ".json")).write_text(
            json.dumps({"id": fid1, "created": 1}), encoding="utf-8")
        self.assertIsNone(fc.get_pack(fid2))
        self.assertIsNotNone(fc.get_pack(fid1))
        self.assertTrue(fc.delete_pack(fid1))
        self.assertFalse(fc.delete_pack(fid1), "重复删除应返回 False 而不是双成功")

    def test_capture_skips_pack_larger_than_total_budget(self):
        with mock.patch.object(fc, "MAX_BYTES", 10):
            out = fc.capture(reason="big", created=time.time())
        self.assertIsNone(out)
        self.assertEqual(list(self._fdir.glob("*.json")), [], "超限单包不应留下文件")

    def test_audit_window_skips_old_out_of_order_and_future(self):
        now = 1_700_000_000.0
        rows = [
            {"ts": now - 10, "action": "new", "sid": "s1"},
            {"ts": now - 5000, "action": "stale", "sid": "s1"},
            {"ts": now - 20, "action": "mid", "sid": "s1"},
            {"ts": now + 999, "action": "future", "sid": "s1"},
        ]
        (self.tmp / "audit_log.json").write_text(json.dumps(rows), encoding="utf-8")
        got = fc._collect_audit(now, 60, [])
        actions = {r["action"] for r in got}
        self.assertEqual(actions, {"new", "mid"}, "窗口内记录不得因乱序漏采，未来/过期记录不得混入")

    def test_cdp_calls_excludes_future_timestamp(self):
        with fc._CALLS_LOCK:
            fc.CDP_CALLS.append({"ts": time.time() + 999, "sid": "s1", "method": "X"})
            fc.CDP_CALLS.append({"ts": time.time() - 1, "sid": "s1", "method": "Y"})
        now = time.time()
        got = fc._collect_cdp_calls(now, 60, [])
        self.assertEqual([x["method"] for x in got], ["Y"])

    def test_collect_route_strict_types(self):
        client = TestClient(main.app)
        r = client.post("/api/forensics/collect", json={"include_bodies": "false"})
        self.assertEqual(r.status_code, 400, "字符串 false 不得被当成开启正文内联")
        r = client.post("/api/forensics/collect", json={"include_bodies": "yes"})
        self.assertEqual(r.status_code, 400)
        r = client.post("/api/forensics/collect", json={"window_sec": "inf"})
        self.assertEqual(r.status_code, 400)
        r = client.post("/api/forensics/collect", json={"window_sec": "nan"})
        self.assertEqual(r.status_code, 400)


class CaptureR23Tests(_CapBase):
    def test_ttfb_uses_receive_headers_start(self):
        t = g._compute_timings({
            "requestTime": 1.0, "sendStart": 16.0, "sendEnd": 18.0,
            "receiveHeadersStart": 30.0, "receiveHeadersEnd": 58.0,
        })
        self.assertEqual(t["ttfb"], 30.0)
        self.assertEqual(t["wait"], 12.0)
        self.assertEqual(t["total"], 58.0)
        # 老数据缺 receiveHeadersStart 时退回 receiveHeadersEnd
        t2 = g._compute_timings({"requestTime": 1.0, "sendEnd": 18.0, "receiveHeadersEnd": 58.0})
        self.assertEqual(t2["ttfb"], 58.0)

    def test_ws_payload_masked_before_truncation(self):
        payload = '{"token":"SUPERSECRETVALUE1234567890","x":"' + ("a" * 100) + '"}'
        with mock.patch.object(g, "WS_PAYLOAD_MAX", 30):
            frame = g._ws_append("s1", "t1", "r1", "sent", payload)
        self.assertTrue(frame["truncated"])
        self.assertNotIn("SUPER", frame["payload"], "截断点落在密钥中间时不得泄漏密钥前缀")
        self.assertNotIn("SUPERSECRET", frame["payload"])
        self.assertTrue(frame["payload"].startswith('{"token":"***"') or "***" in frame["payload"])

    def test_finalize_once(self):
        key = ("s1", "t1", "r9")
        with mock.patch.object(g, "ws_frames", wraps=g.ws_frames):
            pass
        with g._RECORD_LOCK:
            g._SEQ[0] += 1
            rec = _capture_rec(g._SEQ[0], "https://a/x", rid="r9")
            g._RECORDS.append(rec)
            g._PENDING[key] = rec
        self.assertIsNotNone(g._on_finished("s1", "t1", {"requestId": "r9"}))
        self.assertIsNone(g._on_failed("s1", "t1", {"requestId": "r9", "errorText": "x"}),
                          "已完成的请求再收到失败事件应按不存在处理")
        self.assertEqual(rec.get("failed"), "")

    def test_ws_conn_put_respects_closed_false(self):
        g._ws_conn_put("s1", "t1", "r1", url="wss://a/")
        self.assertFalse(g._WS_CONN[("s1", "t1", "r1")]["closed"])
        g._ws_conn_put("s1", "t1", "r1", closed=False)
        self.assertFalse(g._WS_CONN[("s1", "t1", "r1")]["closed"])
        g._ws_conn_put("s1", "t1", "r1", closed=True)
        self.assertTrue(g._WS_CONN[("s1", "t1", "r1")]["closed"])

    def test_save_filters_failure_keeps_memory_unchanged(self):
        class _Fake:
            STORE_FILES = {}
            DATA_DIR = self.tmp

            def _save_json(self, *a, **k):
                raise OSError("disk full")

        with mock.patch.object(g, "_m", return_value=_Fake()):
            with self.assertRaises(OSError):
                g._save_filters({"hide_keywords": ["should-not-stick"]})
        self.assertEqual(g._load_filters().get("hide_keywords"), [],
                         "写盘失败时内存中的过滤规则必须保持不变")

    def test_har_matches_query_filters_for_origin_and_min_ms(self):
        self._add("https://a/page", origin="page", duration_ms=10)
        self._add("https://a/frame", origin="iframe", duration_ms=500)
        self._add("https://a/worker", origin="worker", duration_ms=50)
        q = g.query_rows({"origin": "iframe"})
        h = g.build_har({"origin": "iframe"})
        self.assertEqual([r["url"] for r in q["rows"]], ["https://a/frame"])
        self.assertEqual([e["request"]["url"] for e in h["log"]["entries"]],
                         [r["url"] for r in q["rows"]])
        q2 = g.query_rows({"min_ms": 100})
        h2 = g.build_har({"min_ms": "100"})
        self.assertEqual([e["request"]["url"] for e in h2["log"]["entries"]],
                         [r["url"] for r in q2["rows"]])

    def test_har_time_budget_recomputes_remaining_per_call(self):
        for i in range(3):
            self._add("https://a/r%d" % i)
        calls = []

        def fake_cmd(sid, tid, method, params, timeout=5):
            calls.append(timeout)
            if method == "Network.getResponseBody":
                time.sleep(0.15)
                return {"result": {"body": "ok", "base64Encoded": False}}
            raise AssertionError("unexpected " + method)

        with mock.patch.object(g, "_send_command", side_effect=fake_cmd), \
                mock.patch.object(g, "HAR_BODY_TIME", 0.2):
            t0 = time.monotonic()
            har = g.build_har({"bodies": "1"})
            elapsed = time.monotonic() - t0
        bodies = [e["_body"] for e in har["log"]["entries"]]
        self.assertEqual(len(calls), 2, "剩余时间耗尽后不应继续发起抓取")
        self.assertEqual(bodies.count("timeout"), 1)
        self.assertLess(elapsed, 0.6, "超出预算后不应继续阻塞")

    def test_get_body_error_not_cached_then_success_cached(self):
        rec = self._add("https://a/body")
        with mock.patch.object(g, "_send_command", side_effect=RuntimeError("timeout")):
            r1 = g.get_body(rec["seq"])
        self.assertTrue(r1["error"])
        self.assertNotIn(rec["seq"], g._BODY_CACHE, "瞬时失败不应写入缓存")
        ok = {"result": {"body": "hello", "base64Encoded": False}}
        with mock.patch.object(g, "_send_command", return_value=ok):
            r2 = g.get_body(rec["seq"])
        self.assertEqual(r2["response"], "hello")
        self.assertIn(rec["seq"], g._BODY_CACHE)

    def test_extract_body_base64_text_and_binary_size(self):
        import base64
        txt = base64.b64encode("你好 text".encode("utf-8")).decode("ascii")
        self.assertEqual(g._extract_body({"body": txt, "base64Encoded": True}), "你好 text")
        raw = bytes([0, 1, 2, 3, 4])
        binb = base64.b64encode(raw).decode("ascii")
        self.assertEqual(g._extract_body({"body": binb, "base64Encoded": True}), "<binary 5 bytes>")


if __name__ == "__main__":
    unittest.main()
