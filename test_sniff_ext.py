"""第九轮：抓包与 DevTools 增强回归（清单 8-17）。

覆盖：
- 分阶段计时 timings 换算、请求体 post_data、来源 origin 与子会话事件路由
- 服务端筛选扩展（origin / min_ms / sort）与错误聚合、慢请求 Top N
- WebSocket 帧有界缓冲、截断、令牌脱敏与查询过滤
- BrowserLink.handle_message 子目标（iframe / worker）自动补挂与上限
- 标签备注、抓包快照、单条请求重放、请求差异对比（核心函数 + HTTP 路由）

运行：python -m unittest test_sniff_ext -v
"""

import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import app.main as main
from app import global_capture_core as g
from app import sniff_ext_core as se
from fastapi import HTTPException
from fastapi.testclient import TestClient


def _rec(seq, url="https://a.com/x", method="GET", status=200, **kw):
    base = {
        "seq": seq, "ts": 1700000000000 + seq, "sid": "s1", "inst": "浏览器A",
        "mode": "full", "tid": "t1", "tab_title": "页面一", "tab_url": "http://tab/",
        "rid": "r%d" % seq, "method": method, "url": url, "status": status,
        "status_text": "", "type": "xhr", "mime": "", "size": 100,
        "duration_ms": 12, "req_headers": {"Host": "a.com"},
        "resp_headers": {}, "failed": "", "from_cache": False, "wall_time": "",
        "origin": "page", "frame_url": "", "post_data": "", "timings": {},
    }
    base.update(kw)
    return base


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cdp-sniff-ext-")
        self.dir = Path(self.tmp)
        self._p_dir = mock.patch.object(main, "DATA_DIR", self.dir)
        self._p_dir.start()
        with g._RECORD_LOCK:
            g._RECORDS.clear()
            g._PENDING.clear()
        with g._BODY_CACHE_LOCK:
            g._BODY_CACHE.clear()
        g._SEQ[0] = 0
        g.clear_ws()
        g._save_filters(g.default_filters())
        self.addCleanup(self._clean)

    def _clean(self):
        self._p_dir.stop()
        with g._RECORD_LOCK:
            g._RECORDS.clear()
            g._PENDING.clear()
        g.clear_ws()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def seed(self, *records):
        with g._RECORD_LOCK:
            for r in records:
                g._RECORDS.append(r)
            g._SEQ[0] = max([g._SEQ[0]] + [int(r.get("seq") or 0) for r in records])


class CaptureRound9Tests(_Base):
    # ---- 分阶段计时 ----
    def test_01_compute_timings(self):
        timing = {"requestTime": 1000.0, "dnsStart": 1.0, "dnsEnd": 6.0,
                  "connectStart": 6.0, "connectEnd": 16.0, "sslStart": 10.0, "sslEnd": 16.0,
                  "sendStart": 16.0, "sendEnd": 18.0, "receiveHeadersEnd": 58.0}
        t = g._compute_timings(timing)
        self.assertEqual(t["dns"], 5.0)
        self.assertEqual(t["connect"], 10.0)
        self.assertEqual(t["ssl"], 6.0)
        self.assertEqual(t["send"], 2.0)
        self.assertEqual(t["wait"], 40.0)
        self.assertEqual(t["ttfb"], 58.0)
        self.assertEqual(t["total"], 58.0)
        self.assertEqual(t["receive"], 0.0)
        self.assertEqual(g._compute_timings(None), {})
        self.assertEqual(g._compute_timings("bad"), {})

    def test_02_timings_filled_on_response_and_finished(self):
        base = ("s1", "t1", "浏览器A", "页面一", "http://tab/")
        g._apply_event(*base, "Network.requestWillBeSent", {
            "requestId": "r1", "timestamp": 1000.0,
            "request": {"url": "https://a.com/api", "method": "POST",
                        "postData": '{"a":1}', "hasPostData": True},
            "type": "XHR"})
        rec = g.get_record(g._SEQ[0])
        self.assertEqual(rec["post_data"], '{"a":1}')
        self.assertEqual(rec["origin"], "page")
        g._apply_event(*base, "Network.responseReceived", {
            "requestId": "r1", "type": "XHR",
            "response": {"status": 200, "statusText": "OK", "mimeType": "application/json",
                         "headers": {}, "timing": {
                             "requestTime": 1000.0, "dnsStart": 1.0, "dnsEnd": 6.0,
                             "sendStart": 6.0, "sendEnd": 8.0, "receiveHeadersEnd": 40.0}}})
        g._apply_event(*base, "Network.loadingFinished", {"requestId": "r1", "timestamp": 1000.1,
                                                          "encodedDataLength": 321})
        self.assertEqual(rec["status"], 200)
        self.assertEqual(rec["size"], 321)
        self.assertEqual(rec["duration_ms"], 100)
        self.assertEqual(rec["timings"]["dns"], 5.0)
        self.assertEqual(rec["timings"]["receive"], 60.0)
        self.assertEqual(rec["timings"]["total"], 100.0)

    def test_03_origin_routed_and_query_filters(self):
        base = ("s1", "t1", "浏览器A", "页面一", "http://tab/")
        g._apply_event(*base, "Network.requestWillBeSent", {
            "requestId": "r1", "request": {"url": "https://a.com/page", "method": "GET"}}, origin="page")
        g._apply_event(*base, "Network.requestWillBeSent", {
            "requestId": "r2", "request": {"url": "https://frame/a", "method": "GET"}},
            origin="iframe", frame_url="https://frame/")
        g._apply_event(*base, "Network.requestWillBeSent", {
            "requestId": "r3", "request": {"url": "https://worker/a", "method": "GET"}}, origin="worker")
        rows = g.query_rows({})["rows"]
        self.assertEqual({r["origin"] for r in rows}, {"page", "iframe", "worker"})
        fr = g.query_rows({"origin": "iframe"})
        self.assertEqual(fr["matched"], 1)
        self.assertEqual(fr["rows"][0]["frame_url"], "https://frame/")

    def test_04_query_sort_and_min_ms(self):
        self.seed(_rec(1, duration_ms=50, size=900), _rec(2, duration_ms=500, size=100),
                  _rec(3, duration_ms=300, size=500))
        by_dur = g.query_rows({"sort": "duration"})["rows"]
        self.assertEqual([r["seq"] for r in by_dur], [2, 3, 1])
        by_size = g.query_rows({"sort": "size"})["rows"]
        self.assertEqual([r["seq"] for r in by_size], [1, 3, 2])
        by_seq = g.query_rows({"sort": "seq"})["rows"]
        self.assertEqual([r["seq"] for r in by_seq], [3, 2, 1])
        slow = g.query_rows({"min_ms": 300})
        self.assertEqual(slow["matched"], 2)

    # ---- 错误聚合与慢请求 ----
    def test_05_aggregate_errors(self):
        self.seed(
            _rec(1, status=404, url="https://a.com/1"), _rec(2, status=404, url="https://a.com/2"),
            _rec(3, status=500, url="https://a.com/3"),
            _rec(4, status=0, failed="net::ERR_TIMED_OUT", url="https://a.com/4"),
            _rec(5, status=200, url="https://a.com/5"),
        )
        out = g.aggregate_errors(10)
        self.assertEqual(out["total"], 4)
        self.assertEqual(out["groups"][0]["label"], "HTTP 404")
        self.assertEqual(out["groups"][0]["count"], 2)
        self.assertEqual(out["groups"][0]["sample"]["seq"], 2)
        labels = [x["label"] for x in out["groups"]]
        self.assertIn("HTTP 500", labels)
        self.assertIn("net::ERR_TIMED_OUT", labels)
        self.assertEqual(len(g.aggregate_errors(2)["groups"]), 2)

    def test_06_aggregate_slow(self):
        self.seed(_rec(1, duration_ms=50), _rec(2, duration_ms=500),
                  _rec(3, duration_ms=900), _rec(4, duration_ms=300))
        out = g.aggregate_slow(100, 2)
        self.assertEqual(out["total"], 3)
        self.assertEqual(out["threshold_ms"], 100)
        self.assertEqual([r["duration_ms"] for r in out["rows"]], [900, 500])
        self.assertEqual(g.aggregate_slow(1000, 10)["total"], 0)

    # ---- WebSocket 帧 ----
    def test_07_ws_frames_buffered_and_masked(self):
        base = ("s1", "t1", "浏览器A", "页面一", "http://tab/")
        g._apply_event(*base, "Network.webSocketCreated", {"requestId": "w1", "url": "wss://a.com/s"})
        g._apply_event(*base, "Network.webSocketHandshakeResponseReceived",
                       {"requestId": "w1", "response": {"status": 101}})
        g._apply_event(*base, "Network.webSocketFrameSent",
                       {"requestId": "w1", "response": {"opcode": 1, "payloadData": "hello Bearer abcdef123456"}})
        g._apply_event(*base, "Network.webSocketFrameReceived",
                       {"requestId": "w1", "response": {"opcode": 1,
                        "payloadData": '{"password":"secret123","a":1}'}})
        out = g.ws_frames({"sid": "s1"})
        self.assertEqual(out["matched"], 2)
        self.assertEqual(out["stats"]["sent"], 1)
        self.assertEqual(out["stats"]["recv"], 1)
        self.assertEqual(out["stats"]["connections"], 1)
        self.assertEqual(out["frames"][0]["dir"], "recv")  # 最新在前
        self.assertEqual(out["frames"][0]["payload"], '{"password":"***","a":1}')
        self.assertEqual(out["frames"][1]["payload"], "hello Bearer ***")
        self.assertEqual(len(g.ws_frames({"dir": "sent"})["frames"]), 1)
        self.assertEqual(len(g.ws_frames({"q": "hello"})["frames"]), 1)
        self.assertEqual(g.ws_frames({"q": "不存在的关键字"})["matched"], 0)
        self.assertEqual(g.clear_ws(), 2)
        self.assertEqual(g.ws_frames({})["total"], 0)

    def test_08_ws_payload_truncated_and_error_frame(self):
        with mock.patch.object(g, "WS_PAYLOAD_MAX", 8):
            f = g._ws_append("s1", "t1", "w1", "sent", "abcdefghijkl", "1")
        self.assertTrue(f["truncated"])
        self.assertEqual(f["len"], 12)
        self.assertEqual(f["payload"], "abcdefgh")
        err = g._ws_append("s1", "t1", "w1", "recv", "", "", "reset by peer")
        self.assertEqual(err["error"], "reset by peer")
        self.assertEqual(g._mask_ws_payload("token=1 password: Bearer zzzzzzzzzz"),
                         "token=1 password: Bearer ***")

    # ---- 子会话自动补挂 ----
    def _link(self):
        wall = mock.MagicMock()
        wall.send = mock.MagicMock()
        link = g.BrowserLink("s1", "10.0.0.2", "浏览器A", "ws://10.0.0.2:9222/devtools/browser/B1")
        link.ws = wall
        link.alive = True
        with link.meta_lock:
            link.tid_by_session = {"sess1": "t1"}
            link.meta = {"t1": ("页面一", "http://tab/")}
        return link, wall

    def test_09_handle_message_auto_attach_iframe(self):
        link, wall = self._link()
        ok = link.handle_message({"method": "Target.attachedToTarget", "sessionId": "sess1",
                                  "params": {"sessionId": "child1",
                                             "targetInfo": {"type": "iframe", "url": "https://frame/"}}})
        self.assertTrue(ok)
        self.assertIn("child1", link.child_sessions)
        self.assertEqual(link.child_sessions["child1"]["origin"], "iframe")
        self.assertEqual(link.child_sessions["child1"]["tid"], "t1")
        sent = [json.loads(c.args[0]) for c in wall.send.call_args_list]
        self.assertTrue(any(m.get("method") == "Network.enable" and m.get("sessionId") == "child1" for m in sent))

        link.handle_message({"method": "Network.requestWillBeSent", "sessionId": "child1",
                             "params": {"requestId": "r1", "request": {"url": "https://frame/api", "method": "GET"}}})
        rec = g.get_record(g._SEQ[0])
        self.assertEqual(rec["origin"], "iframe")
        self.assertEqual(rec["frame_url"], "https://frame/")
        self.assertEqual(rec["tid"], "t1")
        self.assertIsNotNone(rec)

        self.assertFalse(link.handle_message({"method": "Page.loadEventFired", "sessionId": "child1"}))
        link.handle_message({"method": "Target.detachedFromTarget", "params": {"sessionId": "child1"}})
        self.assertNotIn("child1", link.child_sessions)
        self.assertFalse(link.handle_message({"method": "Network.requestWillBeSent", "sessionId": "child1",
                                              "params": {"requestId": "r2",
                                                         "request": {"url": "https://x/", "method": "GET"}}}))

    def test_10_handle_message_worker_and_child_limit(self):
        link, _ = self._link()
        link.handle_message({"method": "Target.attachedToTarget", "sessionId": "sess1",
                             "params": {"sessionId": "cw", "targetInfo": {"type": "worker", "url": "https://w.js"}}})
        self.assertEqual(link.child_sessions["cw"]["origin"], "worker")
        with mock.patch.object(g, "MAX_CHILD_SESSIONS", 1):
            link.handle_message({"method": "Target.attachedToTarget", "sessionId": "sess1",
                                 "params": {"sessionId": "c2", "targetInfo": {"type": "iframe", "url": "https://f/"}}})
        self.assertNotIn("c2", link.child_sessions)
        # 非子目标类型与未知父会话一律忽略
        link.handle_message({"method": "Target.attachedToTarget", "sessionId": "sess1",
                             "params": {"sessionId": "c3", "targetInfo": {"type": "page", "url": "https://p/"}}})
        self.assertNotIn("c3", link.child_sessions)
        link.handle_message({"method": "Target.attachedToTarget", "sessionId": "unknown",
                             "params": {"sessionId": "c4", "targetInfo": {"type": "iframe", "url": "https://f/"}}})
        self.assertNotIn("c4", link.child_sessions)

    def test_11_handle_message_command_response(self):
        link, _ = self._link()
        ev = __import__("threading").Event()
        with link.pending_lock:
            link.pending[77] = {"msg": None, "event": ev}
        self.assertTrue(link.handle_message({"id": 77, "result": {"value": 1}}))
        self.assertTrue(ev.is_set())
        self.assertEqual(link.pending[77]["msg"]["result"]["value"], 1)
        self.assertTrue(link.handle_message({"id": 78, "result": {}}))  # 未知 id 静默消费
        self.assertFalse(link.handle_message("not a dict"))


class SniffExtCoreTests(_Base):
    # ---- 标签 ----
    def test_20_tags_crud_and_clear(self):
        out = se.set_tag({"seq": 5, "tag": "登录", "note": "验证码", "star": True})
        self.assertTrue(out["ok"])
        self.assertEqual(se.load_tags()["5"]["tag"], "登录")
        self.assertTrue(se.load_tags()["5"]["star"])
        se.set_tag({"seq": 5, "tag": "", "note": "", "star": False})
        self.assertNotIn("5", se.load_tags())
        se.set_tag({"seq": 6, "tag": "x\ny"})
        self.assertEqual(se.load_tags()["6"]["tag"], "x y")
        self.assertTrue(se.delete_tag(6)["removed"])
        self.assertFalse(se.delete_tag(6)["removed"])
        with self.assertRaises(HTTPException) as cm:
            se.set_tag({"seq": "abc"})
        self.assertEqual(cm.exception.status_code, 400)

    def test_21_tags_bounded_by_max(self):
        with mock.patch.object(se, "TAGS_MAX", 3):
            for i in range(1, 7):
                se.set_tag({"seq": i, "tag": "t%d" % i})
        items = se.load_tags()
        self.assertEqual(len(items), 3)

    # ---- 快照 ----
    def test_22_snapshot_create_list_load_delete(self):
        self.seed(_rec(1), _rec(2, url="https://a.com/y"))
        se.set_tag({"seq": 1, "tag": "首页", "note": "关键", "star": True})
        out = se.create_snapshot({"name": "故障现场", "q": {"type": "xhr"}})
        self.assertTrue(out["ok"])
        sid = out["id"]
        self.assertRegex(sid, r"^s[0-9a-f]{16}$")
        self.assertEqual(out["count"], 2)
        rows = se.list_snapshots()["snapshots"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "故障现场")
        pack = se.load_snapshot(sid)
        self.assertEqual(pack["count"], 2)
        self.assertEqual(pack["rows"][0]["tag"], "首页")
        self.assertTrue(pack["rows"][0]["star"])
        self.assertEqual(pack["query"].get("type"), "xhr")
        self.assertTrue(se.delete_snapshot(sid)["removed"])
        self.assertFalse(se.delete_snapshot(sid)["removed"])
        with self.assertRaises(HTTPException) as cm:
            se.load_snapshot(sid)
        self.assertEqual(cm.exception.status_code, 404)

    def test_23_snapshot_id_validation(self):
        for bad in ("../etc/passwd", "s123", "x" + "0" * 16, "S" + "a" * 16):
            with self.assertRaises(HTTPException) as cm:
                se.load_snapshot(bad)
            self.assertEqual(cm.exception.status_code, 400)
        with self.assertRaises(HTTPException) as cm:
            se.delete_snapshot("nope")
        self.assertEqual(cm.exception.status_code, 400)

    def test_24_snapshot_limits(self):
        self.seed(_rec(1), _rec(2), _rec(3))
        with mock.patch.object(se, "SNAP_MAX", 2):
            ids = [se.create_snapshot({"name": "n%d" % i})["id"] for i in range(3)]
        files = list((self.dir / se.SNAP_DIR).glob("*.json"))
        self.assertEqual(len(files), 2)
        self.assertNotIn(ids[0], [f.stem for f in files])
        with mock.patch.object(se, "SNAP_BYTES", 64):
            with self.assertRaises(HTTPException) as cm:
                se.create_snapshot({"name": "太大"})
            self.assertEqual(cm.exception.status_code, 413)

    # ---- 重放 ----
    def test_25_build_replay_plan_validation(self):
        rec = _rec(1, method="POST", url="https://a.com/api", post_data='{"a":1}',
                   req_headers={"Host": "a.com", "Content-Type": "application/json"})
        plan = se.build_replay_plan(rec, {"headers": {"X-Trace": "t1"}})
        self.assertEqual(plan["method"], "POST")
        self.assertEqual(plan["body"], '{"a":1}')
        self.assertEqual(plan["headers"]["X-Trace"], "t1")
        plan = se.build_replay_plan(rec, {"method": "get", "url": "https://b.com/x", "body": "override"})
        self.assertEqual(plan["method"], "GET")
        self.assertEqual(plan["url"], "https://b.com/x")
        self.assertEqual(plan["body"], "override")
        for patch_body, code in (({"url": "ftp://a/x"}, 400), ({"method": "TRACE"}, 400),
                                 ({"url": "/relative"}, 400)):
            with self.assertRaises(HTTPException) as cm:
                se.build_replay_plan(rec, patch_body)
            self.assertEqual(cm.exception.status_code, code)
        with mock.patch.object(se, "REPLAY_BODY_MAX", 4):
            with self.assertRaises(HTTPException) as cm:
                se.build_replay_plan(rec, {"body": "123456"})
            self.assertEqual(cm.exception.status_code, 413)

    def test_26_replay_expression_sanitized(self):
        expr = se._replay_expression("POST", "https://a.com/api",
                                     {"Host": "a.com", "Content-Length": "3", "Cookie": "sid=1",
                                      "Authorization": "Bearer tok", "X-Real": "v", ":authority": "a.com",
                                      "X-Masked": "***"}, "a=1")
        self.assertIn("credentials: 'include'", expr)
        self.assertIn('"Authorization": "Bearer tok"', expr)
        self.assertIn('"X-Real": "v"', expr)
        self.assertNotIn('"Host"', expr)
        self.assertNotIn('"Cookie"', expr)
        self.assertNotIn('"Content-Length"', expr)
        self.assertNotIn(":authority", expr)
        self.assertNotIn('"X-Masked"', expr)
        self.assertIn("m !== 'GET'", expr)

    def test_27_replay_record_success_and_missing(self):
        self.seed(_rec(1, method="POST", url="https://a.com/api", sid="s1", tid="t1", post_data="k=v"))
        fake = {"result": {"result": {"value": {
            "ok": True, "status": 201, "statusText": "Created", "url": "https://a.com/api",
            "headers": {"content-type": "application/json"}, "bytes": 2, "text": "{}",
            "truncated": False, "duration_ms": 8}}}}
        with mock.patch.object(main, "cdp_command", return_value=fake) as cmd:
            out = se.replay_record(1, {})
        self.assertTrue(out["ok"])
        self.assertEqual(out["method"], "POST")
        self.assertEqual(out["result"]["status"], 201)
        self.assertEqual(cmd.call_count, 1)
        args = cmd.call_args[0]
        self.assertEqual(args[0:2], ("s1", "t1"))
        self.assertEqual(args[2], "Runtime.evaluate")
        self.assertIn("awaitPromise", args[3])
        self.assertIn("https://a.com/api", args[3]["expression"])
        with self.assertRaises(HTTPException) as cm:
            se.replay_record(999, {})
        self.assertEqual(cm.exception.status_code, 404)
        self.seed(_rec(2, url="https://a.com/x", sid="", tid=""))
        with self.assertRaises(HTTPException) as cm:
            se.replay_record(2, {})
        self.assertEqual(cm.exception.status_code, 400)

    def test_28_replay_record_bad_page_result(self):
        self.seed(_rec(1, url="https://a.com/x"))
        with mock.patch.object(main, "cdp_command", return_value={"result": {}}):
            with self.assertRaises(HTTPException) as cm:
                se.replay_record(1, {})
        self.assertEqual(cm.exception.status_code, 502)

    # ---- 差异对比 ----
    def test_30_diff_records_scalars_headers_body(self):
        a = _rec(1, url="https://a.com/x", method="GET", status=200,
                 req_headers={"X-A": "1", "X-B": "1"}, body_text="hello\nworld")
        b = _rec(2, url="https://a.com/x", method="POST", status=500,
                 req_headers={"X-A": "2", "X-C": "3"}, body_text="hello\nthere")
        d = se.diff_records(a, b)
        self.assertFalse(d["same"])
        scal = {x["field"]: x for x in d["scalars"]}
        self.assertFalse(scal["method"]["same"])
        self.assertTrue(scal["url"]["same"])
        self.assertTrue(scal["status"]["same"] is False)
        h = d["headers"]
        self.assertEqual(h["only_a"], ["x-b"])
        self.assertEqual(h["only_b"], ["x-c"])
        self.assertEqual(h["changed"][0]["name"], "x-a")
        self.assertEqual(h["changed"][0]["a"], "1")
        self.assertEqual(h["changed"][0]["b"], "2")
        bd = d["body"]
        self.assertEqual(bd["a_source"], "body_text")
        self.assertFalse(bd["same"])
        self.assertTrue(any("-world" in l for l in bd["diff"]))
        self.assertTrue(any("+there" in l for l in bd["diff"]))
        same = se.diff_records(a, dict(a))
        self.assertTrue(same["same"])
        self.assertTrue(same["body"]["same"])
        self.assertEqual(same["body"]["diff"], [])

    def test_31_diff_records_without_body_and_headers(self):
        a = _rec(1, req_headers={"Host": "a.com"}, post_data="x")
        b = _rec(2, req_headers={"Host": "a.com"}, post_data="x")
        d = se.diff_records(a, b, with_body=False)
        self.assertNotIn("body", d)
        self.assertTrue(d["same"])
        self.assertTrue(d["headers"]["same"])

    def test_32_compare_records_and_errors(self):
        self.seed(_rec(1, body_text="one"), _rec(2, body_text="two"))
        out = se.compare_records({"a_seq": 1, "b_seq": 2})
        self.assertIn("#1", out["a_label"])
        self.assertIn("#2", out["b_label"])
        self.assertFalse(out["same"])
        self.assertTrue(out["body"]["same"] is False)
        for body, code in (({}, 400), ({"a_seq": 1}, 400), ({"a_seq": "x", "b_seq": 2}, 400)):
            with self.assertRaises(HTTPException) as cm:
                se.compare_records(body)
            self.assertEqual(cm.exception.status_code, code)
        with self.assertRaises(HTTPException) as cm:
            se.compare_records({"a_seq": 1, "b_seq": 999})
        self.assertEqual(cm.exception.status_code, 404)


class SniffExtApiTests(_Base):
    def setUp(self):
        super().setUp()
        self.client = TestClient(main.app)

    def test_40_tags_routes(self):
        r = self.client.post("/api/sniff/tags", json={"seq": 3, "tag": "订单", "note": "n", "star": True})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["item"]["tag"], "订单")
        r = self.client.get("/api/sniff/tags")
        self.assertIn("3", r.json()["items"])
        r = self.client.delete("/api/sniff/tags/3")
        self.assertTrue(r.json()["removed"])
        self.assertEqual(self.client.get("/api/sniff/tags").json()["items"], {})

    def test_41_snapshot_routes(self):
        self.seed(_rec(1), _rec(2))
        r = self.client.post("/api/sniff/snapshots", json={"name": "路由快照", "q": {}})
        self.assertEqual(r.status_code, 200)
        sid = r.json()["id"]
        lst = self.client.get("/api/sniff/snapshots").json()["snapshots"]
        self.assertEqual(lst[0]["id"], sid)
        got = self.client.get("/api/sniff/snapshots/" + sid)
        self.assertEqual(got.status_code, 200)
        self.assertEqual(got.json()["count"], 2)
        self.assertEqual(self.client.get("/api/sniff/snapshots/bad-id").status_code, 400)
        self.assertEqual(self.client.delete("/api/sniff/snapshots/" + sid).json()["removed"], True)
        self.assertEqual(self.client.get("/api/sniff/snapshots/" + sid).status_code, 404)

    def test_42_compare_and_replay_routes(self):
        self.seed(_rec(1, body_text="a"), _rec(2, body_text="b", url="https://a.com/y"))
        r = self.client.post("/api/sniff/compare", json={"a_seq": 1, "b_seq": 2, "with_body": True})
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.json()["same"])
        fake = {"result": {"result": {"value": {"ok": True, "status": 200, "text": "ok", "bytes": 2,
                                                 "headers": {}, "truncated": False, "duration_ms": 3}}}}
        with mock.patch.object(main, "cdp_command", return_value=fake):
            r = self.client.post("/api/sniff/replay", json={"seq": 1})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["ok"])
        self.assertEqual(self.client.post("/api/sniff/replay", json={"seq": 999}).status_code, 404)
        self.assertEqual(self.client.post("/api/sniff/replay", json={"seq": "x"}).status_code, 400)

    def test_43_ws_errors_slow_routes(self):
        base = ("s1", "t1", "浏览器A", "页面一", "http://tab/")
        g._apply_event(*base, "Network.webSocketFrameSent",
                       {"requestId": "w1", "response": {"opcode": 1, "payloadData": "ping Bearer abcdef123"}})
        r = self.client.get("/api/sniff/ws")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["matched"], 1)
        self.assertIn("***", r.json()["frames"][0]["payload"])
        self.assertEqual(self.client.post("/api/sniff/ws/clear").json()["cleared"], 1)

        self.seed(_rec(1, status=500), _rec(2, status=200, duration_ms=1500))
        errs = self.client.get("/api/sniff/errors").json()
        self.assertEqual(errs["total"], 1)
        self.assertEqual(errs["groups"][0]["label"], "HTTP 500")
        slow = self.client.get("/api/sniff/slow?ms=1000").json()
        self.assertEqual(slow["total"], 1)
        self.assertEqual(slow["rows"][0]["seq"], 2)

    def test_44_ws_status_fields(self):
        r = self.client.get("/api/sniff/status")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        for k in ("auto_attach", "child_sessions", "ws_frames", "ws_connections"):
            self.assertIn(k, body)


if __name__ == "__main__":
    unittest.main()
