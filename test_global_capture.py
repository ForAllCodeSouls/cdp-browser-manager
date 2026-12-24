"""全局抓包后端核心回归：聚合、多维筛选、过滤计数、环形缓冲、事件规整。

依赖 app.main 已完成 core 绑定的事实；测试直接操作 global_capture_core 的
缓冲与函数，避免真实 CDP 连接（本机无 Docker）。
"""
import sys
import unittest
from unittest import mock

import app.main  # noqa: F401 —— 触发 core 注册与 bind_core_deps
from app import global_capture_core as g


def _make_rec(seq, url, sid="s1", tid="t1", typ="script", status=200,
              inst="浏览器A", method="GET", title="页面一"):
    return {
        "seq": seq, "ts": 1700000000000 + seq, "sid": sid, "inst": inst,
        "mode": "full", "tid": tid, "tab_title": title, "tab_url": "http://tab/",
        "rid": "r%d" % seq, "method": method, "url": url, "status": status,
        "status_text": "", "type": typ, "mime": "", "size": 100,
        "duration_ms": 12, "req_headers": {"Host": "a.com"},
        "resp_headers": {"Content-Type": "text/plain"}, "failed": "",
        "from_cache": False, "wall_time": "",
    }


class GlobalCaptureTests(unittest.TestCase):
    def setUp(self):
        with g._RECORD_LOCK:
            g._RECORDS.clear()
            g._PENDING.clear()
        with g._BODY_CACHE_LOCK:
            g._BODY_CACHE.clear()
        g._SEQ[0] = 0
        g._save_filters(g.default_filters())

    def tearDown(self):
        self.setUp()

    def _add(self, url, **kw):
        with g._RECORD_LOCK:
            g._SEQ[0] += 1
            rec = _make_rec(g._SEQ[0], url, **kw)
            g._RECORDS.append(rec)
            return rec

    # ---- 聚合与统计 ----
    def test_aggregate_and_stats(self):
        self._add("https://a.com/x.js", typ="script", status=200)
        self._add("https://a.com/logo.png", typ="image", status=200)
        self._add("https://b.com/api", sid="s2", tid="t2", typ="xhr",
                  status=404, inst="浏览器B", method="POST")
        r = g.query_rows({})
        self.assertEqual(r["total"], 3)
        self.assertEqual(r["stats"]["by_type"]["script"], 1)
        self.assertEqual(r["stats"]["by_type"]["image"], 1)
        self.assertEqual(r["stats"]["by_status"]["404"], 1)
        self.assertEqual(r["stats"]["by_instance"]["浏览器B"], 1)
        self.assertEqual(r["stats"]["by_method"]["POST"], 1)

    # ---- 多维筛选 ----
    def test_filter_by_sid(self):
        self._add("https://a.com/1", sid="s1")
        self._add("https://b.com/2", sid="s2")
        self.assertEqual(g.query_rows({"sid": "s1"})["matched"], 1)

    def test_filter_by_tid(self):
        self._add("https://a.com/1", tid="t1")
        self._add("https://a.com/2", tid="t2")
        self.assertEqual(g.query_rows({"tid": "t2"})["matched"], 1)

    def test_filter_by_type(self):
        self._add("https://a.com/1", typ="script")
        self._add("https://a.com/2", typ="image")
        self.assertEqual(g.query_rows({"type": "image"})["matched"], 1)

    def test_filter_by_status_class(self):
        self._add("https://a.com/1", status=200)
        self._add("https://a.com/2", status=404)
        self._add("https://a.com/3", status=500)
        self.assertEqual(g.query_rows({"status": "4xx"})["matched"], 1)
        self.assertEqual(g.query_rows({"status": "5xx"})["matched"], 1)
        self.assertEqual(g.query_rows({"status": "404"})["matched"], 1)

    def test_filter_by_method(self):
        self._add("https://a.com/1", method="GET")
        self._add("https://a.com/2", method="POST")
        self.assertEqual(g.query_rows({"method": "POST"})["matched"], 1)

    def test_filter_by_keyword(self):
        self._add("https://a.com/login")
        self._add("https://b.com/home")
        self.assertEqual(g.query_rows({"q": "login"})["matched"], 1)

    # ---- 过滤规则：隐藏但计数 ----
    def test_hide_type_counts_but_excludes(self):
        self._add("https://a.com/x.js", typ="script")
        self._add("https://a.com/logo.png", typ="image")
        f = g.default_filters()
        f["hide_types"] = ["image"]
        g._save_filters(f)
        r = g.query_rows({})
        self.assertEqual(r["total"], 2)             # 全量统计
        self.assertEqual(r["filtered"], 1)          # 被隐藏计数
        self.assertEqual(len(r["rows"]), 1)         # 仅显示未隐藏
        self.assertEqual(r["rows"][0]["type"], "script")
        self.assertEqual(r["stats"]["by_type"]["image"], 1)  # 统计仍含隐藏

    def test_hide_keyword_and_include_hidden(self):
        self._add("https://a.com/ga.js", typ="script")
        self._add("https://a.com/app.js", typ="script")
        f = g.default_filters()
        f["hide_keywords"] = ["ga.js"]
        g._save_filters(f)
        self.assertEqual(g.query_rows({})["filtered"], 1)
        self.assertEqual(len(g.query_rows({})["rows"]), 1)
        inc = g.query_rows({"include_hidden": 1})
        self.assertEqual(len(inc["rows"]), 2)

    def test_hide_status_class(self):
        self._add("https://a.com/1", status=200)
        self._add("https://a.com/2", status=500)
        f = g.default_filters()
        f["hide_status"] = ["5xx"]
        g._save_filters(f)
        self.assertEqual(g.query_rows({})["filtered"], 1)
        self.assertEqual(len(g.query_rows({})["rows"]), 1)

    def test_only_keywords(self):
        self._add("https://api.example.com/x", typ="xhr")
        self._add("https://other.com/y", typ="xhr")
        f = g.default_filters()
        f["only_keywords"] = ["api.example.com"]
        g._save_filters(f)
        self.assertEqual(len(g.query_rows({})["rows"]), 1)

    # ---- 环形缓冲 ----
    def test_ring_buffer_cap(self):
        original = g.RING_MAX
        try:
            g.RING_MAX = 10
            g._RECORDS = g.deque(maxlen=10)
            for i in range(25):
                self._add("https://a.com/%d" % i)
            r = g.query_rows({"limit": 100})
            self.assertEqual(r["total"], 10)
        finally:
            g.RING_MAX = original
            g._RECORDS = g.deque(maxlen=original)

    # ---- 事件规整 ----
    def test_event_aggregation(self):
        params = {"requestId": "rq1", "request": {
            "url": "https://a.com/page", "method": "GET", "headers": {"Host": "a.com"}},
            "type": "document", "fromDiskCache": False, "timestamp": 100.0}
        rec = g._apply_event("s1", "t1", "浏览器A", "标题", "http://tab/",
                             "Network.requestWillBeSent", params)
        self.assertEqual(rec["url"], "https://a.com/page")
        self.assertEqual(rec["type"], "document")
        g._apply_event("s1", "t1", "浏览器A", "标题", "http://tab/",
                       "Network.responseReceived",
                       {"requestId": "rq1", "type": "document", "response": {
                           "status": 200, "statusText": "OK", "mimeType": "text/html",
                           "encodedDataLength": 512, "headers": {"Content-Type": "text/html"}}})
        self.assertEqual(rec["status"], 200)
        self.assertEqual(rec["mime"], "text/html")
        self.assertEqual(rec["size"], 512)
        g._apply_event("s1", "t1", "浏览器A", "标题", "http://tab/",
                       "Network.loadingFinished",
                       {"requestId": "rq1", "encodedDataLength": 600, "timestamp": 100.5})
        self.assertEqual(rec["size"], 600)
        self.assertEqual(rec["duration_ms"], 500)

    def test_public_strips_internal(self):
        rec = self._add("https://a.com/x")
        rec["_req_ts"] = 100.0
        pub = g._public(rec)
        self.assertNotIn("_req_ts", pub)
        self.assertIn("url", pub)

    def test_broadcast_row_and_update_carry_hidden(self):
        """实时推送：骨架带 hidden 标记，完成时补 row_update 且状态已就绪。"""
        frames = []
        orig = g._broadcast
        try:
            g._broadcast = lambda kind, payload: frames.append((kind, payload))
            f = g.default_filters()
            f["hide_types"] = ["image"]
            g._save_filters(f)
            g._apply_event("s1", "t1", "浏览器A", "标题", "http://tab/",
                           "Network.requestWillBeSent",
                           {"requestId": "q1", "type": "image", "timestamp": 100.0,
                            "request": {"url": "https://a.com/logo.png", "method": "GET"}})
            g._apply_event("s1", "t1", "浏览器A", "标题", "http://tab/",
                           "Network.responseReceived",
                           {"requestId": "q1", "type": "image", "response": {
                               "status": 200, "mimeType": "image/png", "encodedDataLength": 100}})
            g._apply_event("s1", "t1", "浏览器A", "标题", "http://tab/",
                           "Network.loadingFinished",
                           {"requestId": "q1", "encodedDataLength": 150, "timestamp": 100.5})
        finally:
            g._broadcast = orig
        kinds = [k for k, _ in frames]
        self.assertIn("row", kinds)
        self.assertIn("row_update", kinds)
        self.assertTrue(frames[0][1]["hidden"])          # image 命中隐藏规则
        last = [p for k, p in frames if k == "row_update"][-1]
        self.assertEqual(last["status"], 200)            # 更新帧状态已就绪
        self.assertEqual(last["size"], 150)
        self.assertEqual(last["duration_ms"], 500)
        self.assertTrue(last["hidden"])

    def test_redirect_reuses_record(self):
        """同一 requestId 的重定向复用原记录，不留 status=0 的幽灵行。"""
        g._apply_event("s1", "t1", "浏览器A", "标题", "http://tab/",
                       "Network.requestWillBeSent",
                       {"requestId": "r1", "type": "document", "timestamp": 100.0,
                        "request": {"url": "http://a/old", "method": "GET"}})
        g._apply_event("s1", "t1", "浏览器A", "标题", "http://tab/",
                       "Network.requestWillBeSent",
                       {"requestId": "r1", "type": "document", "timestamp": 100.1,
                        "redirectResponse": {"status": 301},
                        "request": {"url": "http://a/new", "method": "GET"}})
        g._apply_event("s1", "t1", "浏览器A", "标题", "http://tab/",
                       "Network.responseReceived",
                       {"requestId": "r1", "type": "document",
                        "response": {"status": 200, "mimeType": "text/html"}})
        r = g.query_rows({})
        self.assertEqual(r["total"], 1)              # 去重后只有一条
        self.assertEqual(r["rows"][0]["url"], "http://a/new")
        self.assertEqual(r["rows"][0]["status"], 200)

    def test_broadcast_row_hidden_false_when_no_rule(self):
        frames = []
        orig = g._broadcast
        try:
            g._broadcast = lambda kind, payload: frames.append((kind, payload))
            g._apply_event("s1", "t1", "浏览器A", "标题", "http://tab/",
                           "Network.requestWillBeSent",
                           {"requestId": "q2", "type": "script",
                            "request": {"url": "https://a.com/app.js", "method": "GET"}})
        finally:
            g._broadcast = orig
        self.assertEqual(len(frames), 1)
        self.assertFalse(frames[0][1]["hidden"])

    def test_memory_guards(self):
        """极简内存守卫：环境变量夹取、响应体缓存字节预算、详情截断、头部合计上限。"""
        import os
        from unittest import mock

        # 环境变量非法/越界值都被夹到合法区间
        with mock.patch.dict(os.environ, {"X_SNIFF_T": "abc"}):
            self.assertEqual(g._env_int("X_SNIFF_T", 10, 1, 100), 10)
        with mock.patch.dict(os.environ, {"X_SNIFF_T": "999999"}):
            self.assertEqual(g._env_int("X_SNIFF_T", 10, 1, 100), 100)
        with mock.patch.dict(os.environ, {"X_SNIFF_T": "-5"}):
            self.assertEqual(g._env_int("X_SNIFF_T", 10, 1, 100), 1)

        # 环形缓冲上限由常量控制（默认已从 3000 下调到 1000）
        self.assertEqual(g._RECORDS.maxlen, g.RING_MAX)
        self.assertLessEqual(g.RING_MAX, 1000)

        # 响应体缓存总字节预算：超出时按 LRU 淘汰，总量不超预算
        with g._BODY_CACHE_LOCK:
            g._BODY_CACHE.clear()
        with mock.patch.object(g, "BODY_CACHE_BYTES_MAX", 1000), \
                mock.patch.object(g, "BODY_CACHE_MAX", 100):
            for i in range(6):
                g._cache_body(i, {"seq": i, "request": "", "response": "x" * 400, "error": ""})
            total = sum(len(v["response"]) for v in g._BODY_CACHE.values())
            self.assertLessEqual(total, 1000)
            self.assertIn(5, g._BODY_CACHE)       # 最新一条保留
            self.assertNotIn(0, g._BODY_CACHE)    # 最旧被淘汰
            # 单条就超总预算：不缓存
            g._cache_body(99, {"seq": 99, "request": "", "response": "y" * 2000, "error": ""})
            self.assertNotIn(99, g._BODY_CACHE)
        with g._BODY_CACHE_LOCK:
            g._BODY_CACHE.clear()

        # 详情截断：超长响应体截断并附标记
        with mock.patch.object(g, "BODY_MAX_CHARS", 100):
            body = g._extract_body({"body": "a" * 500})
            self.assertTrue(len(body) < 200)
            self.assertIn("已截断", body)

        # 单条记录头部合计上限
        raw = {("h%d" % i): ("v" * 4000) for i in range(50)}
        clipped = g._clip_headers(raw)
        self.assertLessEqual(sum(len(k) + len(v) for k, v in clipped.items()), g.MAX_HEADERS_BYTES)
        self.assertTrue(clipped)
        self.assertEqual(g._clip_headers(None), {})

    def test_clear(self):
        self._add("https://a.com/1")
        self._add("https://a.com/2")
        n = g.clear_records()
        self.assertEqual(n, 2)
        self.assertEqual(g.query_rows({})["total"], 0)


class GlobalCaptureContractTests(unittest.TestCase):
    """静态契约：路由注册、鉴权白名单、关闭开关、打包/文档。"""

    def setUp(self):
        import app.main as m
        self.m = m

    def test_routes_registered(self):
        paths = set(r.path for r in self.m.app.routes)
        for p in ("/sniff", "/api/sniff/rows", "/api/sniff/status",
                  "/api/sniff/filters", "/api/sniff/body/{seq}", "/ws/sniff"):
            self.assertIn(p, paths, "缺少路由 " + p)

    def test_sniff_page_auth_exempt(self):
        self.assertTrue(self.m.auth_exempt("/sniff", "GET"))

    def test_sniff_api_requires_auth(self):
        self.assertFalse(self.m.auth_exempt("/api/sniff/rows", "GET"))
        self.assertFalse(self.m.auth_exempt("/api/sniff/filters", "POST"))

    def test_sniff_enabled_default(self):
        self.assertTrue(getattr(self.m, "SNIFF_ENABLED", False))

    def test_source_contract(self):
        import os
        root = os.path.dirname(os.path.abspath(__file__))
        core = open(os.path.join(root, "app", "global_capture_core.py"), encoding="utf-8").read()
        self.assertIn("Network.enable", core)       # 低暴露：只启用 Network
        self.assertNotIn("Runtime.enable", core)    # 不启用 Runtime
        self.assertIn("RING_MAX", core)             # 环形缓冲
        self.assertIn("filtered", core)             # 过滤计数
        self.assertIn("register(app)", core)        # core 契约
        js = open(os.path.join(root, "app", "static", "js", "07-sniff.js"), encoding="utf-8").read()
        self.assertIn("/ws/sniff", js)
        self.assertIn("include_hidden", js)
        html = open(os.path.join(root, "app", "templates", "sniff.html"), encoding="utf-8").read()
        self.assertIn("theme-vars.css", html)       # 接入主题系统
        self.assertIn("theme-init.js", html)


class SniffPrivacyTests(unittest.TestCase):
    """敏感头脱敏：默认掩码、可关闭、不修改原始记录、筛选规则持久化布尔值。"""

    def setUp(self):
        with g._RECORD_LOCK:
            g._RECORDS.clear()
            g._PENDING.clear()
        g._SEQ[0] = 0
        g._save_filters(g.default_filters())

    def tearDown(self):
        self.setUp()

    def _rec_with_secrets(self):
        g._SEQ[0] += 1
        rec = _make_rec(g._SEQ[0], "https://a.com/api")
        rec["req_headers"] = {"Host": "a.com", "Authorization": "Bearer secret-token",
                              "COOKIE": "sid=abc", "X-Custom": "keep-me"}
        rec["resp_headers"] = {"Content-Type": "text/plain", "Set-Cookie": "sid=xyz",
                               "X-Api-Key": "k-123"}
        with g._RECORD_LOCK:
            g._RECORDS.append(rec)
        return rec

    def test_mask_headers_case_insensitive(self):
        h = g._mask_headers({"authorization": "Bearer x", "Cookie": "a=1", "Host": "a.com"})
        self.assertEqual(h["authorization"], "***")
        self.assertEqual(h["Cookie"], "***")
        self.assertEqual(h["Host"], "a.com")
        self.assertEqual(g._mask_headers(None), {})

    def test_public_masks_by_default_without_mutating_record(self):
        rec = self._rec_with_secrets()
        out = g._public(rec)
        self.assertEqual(out["req_headers"]["Authorization"], "***")
        self.assertEqual(out["req_headers"]["COOKIE"], "***")
        self.assertEqual(out["req_headers"]["X-Custom"], "keep-me")
        self.assertEqual(out["resp_headers"]["Set-Cookie"], "***")
        self.assertEqual(out["resp_headers"]["X-Api-Key"], "***")
        # 原记录不变（存储层保留原始值，仅对外输出脱敏）
        self.assertEqual(rec["req_headers"]["Authorization"], "Bearer secret-token")

    def test_public_can_disable_redaction(self):
        rec = self._rec_with_secrets()
        out = g._public(rec, redact=False)
        self.assertEqual(out["req_headers"]["Authorization"], "Bearer secret-token")
        self.assertEqual(out["resp_headers"]["Set-Cookie"], "sid=xyz")

    def test_query_rows_respects_toggle_and_saves_bool(self):
        self._rec_with_secrets()
        d = g.query_rows({})
        self.assertEqual(d["rows"][0]["req_headers"]["Authorization"], "***")
        self.assertIs(d["filters"]["redact_headers"], True)

        f = dict(g.default_filters())
        f["redact_headers"] = False
        saved = g._save_filters(f)
        self.assertIs(saved["redact_headers"], False)
        d = g.query_rows({})
        self.assertEqual(d["rows"][0]["req_headers"]["Authorization"], "Bearer secret-token")

        # 旧配置缺字段时回落默认开启
        saved = g._save_filters({"hide_types": ["image"]})
        self.assertIs(saved["redact_headers"], True)

    def test_ws_row_payload_masks_sensitive_headers(self):
        rec = self._rec_with_secrets()
        payload = g._row_payload(rec)
        self.assertEqual(payload["req_headers"]["Authorization"], "***")
        self.assertIn("hidden", payload)



class HarExportTests(unittest.TestCase):
    """HAR 1.2 导出：标准结构、脱敏、筛选与隐藏语义、截断上限、布尔参数解析。"""

    def setUp(self):
        with g._RECORD_LOCK:
            g._RECORDS.clear()
            g._PENDING.clear()
        g._SEQ[0] = 0
        g._save_filters(g.default_filters())

    def tearDown(self):
        self.setUp()

    def _add(self, url, **kw):
        with g._RECORD_LOCK:
            g._SEQ[0] += 1
            rec = _make_rec(g._SEQ[0], url, **kw)
            g._RECORDS.append(rec)
            return rec

    def test_empty_har_is_valid(self):
        har = g.build_har({})
        self.assertEqual(har["log"]["version"], "1.2")
        self.assertEqual(har["log"]["creator"]["name"], "CDP Browser Manager")
        self.assertEqual(har["log"]["entries"], [])
        self.assertEqual(har["log"]["pages"], [])
        self.assertEqual(har["log"]["_truncated"], 0)

    def test_basic_entry_structure(self):
        rec = self._add("https://a.com/api?x=1&y=", typ="xhr", method="POST", status=201,
                        sid="s1", tid="t1", title="首页")
        rec["mime"] = "application/json"
        rec["size"] = 321
        rec["duration_ms"] = 45
        rec["resp_headers"] = {"Content-Type": "application/json"}
        har = g.build_har({})
        log = har["log"]
        self.assertEqual(len(log["pages"]), 1)
        self.assertEqual(log["pages"][0]["id"], "s1:t1")
        self.assertEqual(log["pages"][0]["title"], "首页")
        self.assertEqual(len(log["entries"]), 1)
        e = log["entries"][0]
        self.assertEqual(e["pageref"], "s1:t1")
        self.assertTrue(e["startedDateTime"].endswith("Z"))
        self.assertEqual(e["time"], 45)
        self.assertEqual(e["request"]["method"], "POST")
        self.assertEqual(e["request"]["url"], "https://a.com/api?x=1&y=")
        self.assertIn({"name": "Host", "value": "a.com"}, e["request"]["headers"])
        self.assertEqual(e["request"]["queryString"],
                         [{"name": "x", "value": "1"}, {"name": "y", "value": ""}])
        self.assertEqual(e["response"]["status"], 201)
        self.assertEqual(e["response"]["content"]["size"], 321)
        self.assertEqual(e["response"]["content"]["mimeType"], "application/json")
        self.assertEqual(e["timings"]["wait"], 45)
        self.assertEqual(e["_resourceType"], "xhr")
        self.assertEqual(e["_sid"], "s1")
        self.assertEqual(e["_tid"], "t1")

    def test_pages_grouped_by_sid_tid(self):
        self._add("https://a.com/1", sid="s1", tid="t1")
        self._add("https://a.com/2", sid="s1", tid="t2")
        self._add("https://a.com/3", sid="s1", tid="t1")
        har = g.build_har({})
        self.assertEqual(len(har["log"]["pages"]), 2)
        self.assertEqual(len(har["log"]["entries"]), 3)

    def test_headers_redacted_by_default_and_toggleable(self):
        rec = self._add("https://a.com/secret")
        rec["req_headers"] = {"Host": "a.com", "Authorization": "Bearer tok-123"}
        rec["resp_headers"] = {"Set-Cookie": "sid=abc", "Content-Type": "text/plain"}
        har = g.build_har({})
        hdrs = {h["name"]: h["value"] for h in har["log"]["entries"][0]["request"]["headers"]}
        self.assertEqual(hdrs["Authorization"], "***")
        rh = {h["name"]: h["value"] for h in har["log"]["entries"][0]["response"]["headers"]}
        self.assertEqual(rh["Set-Cookie"], "***")
        self.assertEqual(hdrs["Host"], "a.com")
        # 关闭脱敏后导出原始值
        f = dict(g.default_filters())
        f["redact_headers"] = False
        g._save_filters(f)
        har = g.build_har({})
        hdrs = {h["name"]: h["value"] for h in har["log"]["entries"][0]["request"]["headers"]}
        self.assertEqual(hdrs["Authorization"], "Bearer tok-123")

    def test_hidden_rule_and_include_hidden(self):
        self._add("https://a.com/app.js", typ="script")
        self._add("https://a.com/logo.png", typ="image")
        f = dict(g.default_filters())
        f["hide_types"] = ["image"]
        g._save_filters(f)
        har = g.build_har({})
        self.assertEqual(len(har["log"]["entries"]), 1)
        self.assertEqual(har["log"]["entries"][0]["request"]["url"], "https://a.com/app.js")
        # include_hidden 字符串 "1" 才导出隐藏项；"0" / 空 均不导出
        har = g.build_har({"include_hidden": "1"})
        self.assertEqual(len(har["log"]["entries"]), 2)
        har = g.build_har({"include_hidden": "0"})
        self.assertEqual(len(har["log"]["entries"]), 1)

    def test_query_filters_apply(self):
        self._add("https://a.com/1.js", typ="script", method="GET", status=200)
        self._add("https://b.com/login", typ="xhr", method="POST", status=401)
        self.assertEqual(len(g.build_har({"type": "xhr"})["log"]["entries"]), 1)
        self.assertEqual(len(g.build_har({"method": "post"})["log"]["entries"]), 1)
        self.assertEqual(len(g.build_har({"status": "4xx"})["log"]["entries"]), 1)
        self.assertEqual(len(g.build_har({"q": "login"})["log"]["entries"]), 1)
        self.assertEqual(len(g.build_har({"sid": "zzz"})["log"]["entries"]), 0)

    def test_truncation_cap(self):
        for i in range(5):
            self._add("https://a.com/%d" % i)
        with mock.patch.object(g, "HAR_MAX_ENTRIES", 2):
            har = g.build_har({})
        self.assertEqual(len(har["log"]["entries"]), 2)
        self.assertEqual(har["log"]["_total"], 5)
        self.assertEqual(har["log"]["_truncated"], 3)

    def test_truthy_and_query_rows_include_hidden_string(self):
        self.assertFalse(g._truthy("0"))
        self.assertFalse(g._truthy("false"))
        self.assertFalse(g._truthy(None))
        self.assertTrue(g._truthy("1"))
        self.assertTrue(g._truthy(True))
        self.assertTrue(g._truthy(1))
        self._add("https://a.com/a.js", typ="script")
        self._add("https://a.com/b.png", typ="image")
        f = dict(g.default_filters())
        f["hide_types"] = ["image"]
        g._save_filters(f)
        # 修复：字符串 "0" 不再被 bool() 误判为显示隐藏项
        self.assertEqual(g.query_rows({"include_hidden": "0"})["returned"], 1)
        self.assertEqual(g.query_rows({"include_hidden": "1"})["returned"], 2)
        self.assertEqual(g.query_rows({"include_hidden": 0})["returned"], 1)
        self.assertEqual(g.query_rows({"include_hidden": True})["returned"], 2)


class HarBodyTests(unittest.TestCase):
    """HAR 第二阶段：按需内联响应体/请求体（bodies=1）。"""

    def setUp(self):
        with g._RECORD_LOCK:
            g._RECORDS.clear()
            g._PENDING.clear()
        with g._BODY_CACHE_LOCK:
            g._BODY_CACHE.clear()
        g._SEQ[0] = 0
        g._save_filters(g.default_filters())

    def tearDown(self):
        self.setUp()

    def _add(self, url, **kw):
        with g._RECORD_LOCK:
            g._SEQ[0] += 1
            rec = _make_rec(g._SEQ[0], url, **kw)
            g._RECORDS.append(rec)
            return rec

    def test_bodies_off_by_default_no_cdp_call(self):
        self._add("https://a.com/api", typ="xhr")
        with mock.patch.object(g, "_send_command", side_effect=AssertionError("不应调用 CDP")):
            har = g.build_har({})
        log = har["log"]
        self.assertIsNone(log["_bodies"])
        e = log["entries"][0]
        self.assertNotIn("_body", e)
        self.assertNotIn("text", e["response"]["content"])

    def test_inline_response_body_text(self):
        rec = self._add("https://a.com/api.js", typ="script")
        rec["mime"] = "application/javascript"
        fake = {"result": {"body": "console.log(1)", "base64Encoded": False}}
        with mock.patch.object(g, "_send_command", return_value=fake) as cmd:
            har = g.build_har({"bodies": "1"})
        log = har["log"]
        e = log["entries"][0]
        self.assertEqual(e["_body"], "inlined")
        self.assertEqual(e["response"]["content"]["text"], "console.log(1)")
        self.assertNotIn("_truncated", e["response"]["content"])
        b = log["_bodies"]
        self.assertEqual(b["requested"], 1)
        self.assertEqual(b["inlined"], 1)
        self.assertEqual(b["chars"], len("console.log(1)"))
        self.assertEqual(cmd.call_args[0][2], "Network.getResponseBody")

    def test_body_max_truncates_and_marks(self):
        self._add("https://a.com/big", typ="xhr")
        fake = {"result": {"body": "x" * 100, "base64Encoded": False}}
        with mock.patch.object(g, "_send_command", return_value=fake):
            har = g.build_har({"bodies": "1", "body_max": "10"})
        e = har["log"]["entries"][0]
        self.assertEqual(e["_body"], "truncated")
        self.assertEqual(len(e["response"]["content"]["text"]), 10)
        self.assertTrue(e["response"]["content"]["_truncated"])
        self.assertEqual(har["log"]["_bodies"]["truncated"], 1)

    def test_body_max_clamped_by_constant(self):
        self._add("https://a.com/big", typ="xhr")
        fake = {"result": {"body": "y" * 50, "base64Encoded": False}}
        with mock.patch.object(g, "_send_command", return_value=fake), \
             mock.patch.object(g, "HAR_BODY_MAX_CHARS", 8):
            har = g.build_har({"bodies": "1", "body_max": "99999"})
        e = har["log"]["entries"][0]
        self.assertEqual(len(e["response"]["content"]["text"]), 8)
        self.assertEqual(e["_body"], "truncated")
        self.assertEqual(har["log"]["_bodies"]["max_chars"], 8)

    def test_binary_resources_skipped_without_cdp(self):
        self._add("https://a.com/logo.png", typ="image")
        self._add("https://a.com/f.woff2", typ="font")
        rec3 = self._add("https://a.com/x.bin", typ="xhr")
        rec3["mime"] = "application/octet-stream"
        fake = {"result": {"body": "iVBORw0KGgo=", "base64Encoded": True}}  # 非 UTF-8 字节
        with mock.patch.object(g, "_send_command", return_value=fake) as cmd:
            har = g.build_har({"bodies": "1"})
        log = har["log"]
        self.assertEqual([e["_body"] for e in log["entries"]],
                         ["skipped-binary", "skipped-binary", "skipped-binary"])
        self.assertEqual(log["_bodies"]["skipped"], 3)
        # 图片/字体按类型直接跳过；xhr 调用了 getResponseBody 但按二进制丢弃
        self.assertEqual(cmd.call_count, 1)
        self.assertNotIn("text", log["entries"][2]["response"]["content"])

    def test_base64_text_is_decoded(self):
        rec = self._add("https://a.com/msg", typ="xhr")
        rec["mime"] = "application/json"
        import base64
        raw = "{\"msg\":\"你好\"}".encode("utf-8")
        fake = {"result": {"body": base64.b64encode(raw).decode("ascii"), "base64Encoded": True}}
        with mock.patch.object(g, "_send_command", return_value=fake):
            har = g.build_har({"bodies": "1"})
        e = har["log"]["entries"][0]
        self.assertEqual(e["_body"], "inlined")
        self.assertEqual(e["response"]["content"]["text"], "{\"msg\":\"你好\"}")

    def test_failed_request_skipped(self):
        rec = self._add("https://a.com/dead", typ="xhr")
        rec["failed"] = "net::ERR_FAILED"
        with mock.patch.object(g, "_send_command", side_effect=AssertionError("不应调用 CDP")):
            har = g.build_har({"bodies": "1"})
        self.assertEqual(har["log"]["entries"][0]["_body"], "skipped-failed")

    def test_unavailable_marks_and_continues(self):
        self._add("https://a.com/1", typ="xhr")
        self._add("https://a.com/2", typ="xhr")
        good = {"result": {"body": "ok-2", "base64Encoded": False}}
        with mock.patch.object(g, "_send_command", side_effect=[RuntimeError("no session"), good]):
            har = g.build_har({"bodies": "1"})
        es = har["log"]["entries"]
        self.assertEqual(es[0]["_body"], "unavailable")
        self.assertNotIn("text", es[0]["response"]["content"])
        self.assertEqual(es[1]["_body"], "inlined")
        self.assertEqual(es[1]["response"]["content"]["text"], "ok-2")
        self.assertEqual(har["log"]["_bodies"]["unavailable"], 1)

    def test_budget_exhausted_marks_budget(self):
        for i in range(3):
            self._add("https://a.com/%d" % i, typ="xhr")
        fake = {"result": {"body": "abcdefgh", "base64Encoded": False}}
        with mock.patch.object(g, "_send_command", return_value=fake), \
             mock.patch.object(g, "HAR_BODY_BUDGET", 10):
            har = g.build_har({"bodies": "1"})
        es = har["log"]["entries"]
        self.assertEqual(es[0]["_body"], "inlined")
        self.assertEqual(es[0]["response"]["content"]["text"], "abcdefgh")
        self.assertEqual(es[1]["_body"], "truncated")
        self.assertEqual(es[1]["response"]["content"]["text"], "ab")
        self.assertEqual(es[2]["_body"], "budget")
        self.assertNotIn("text", es[2]["response"]["content"])
        b = har["log"]["_bodies"]
        self.assertEqual(b["budget"], 1)
        self.assertEqual(b["chars"], 10)
        self.assertEqual(b["budget_chars"], 10)

    def test_entry_count_limit(self):
        for i in range(2):
            self._add("https://a.com/%d" % i, typ="xhr")
        fake = {"result": {"body": "ok", "base64Encoded": False}}
        with mock.patch.object(g, "_send_command", return_value=fake) as cmd, \
             mock.patch.object(g, "HAR_BODY_MAX_ENTRIES", 1):
            har = g.build_har({"bodies": "1"})
        es = har["log"]["entries"]
        self.assertEqual(es[0]["_body"], "inlined")
        self.assertEqual(es[1]["_body"], "limit")
        self.assertEqual(cmd.call_count, 1)
        self.assertEqual(har["log"]["_bodies"]["limit"], 1)

    def test_time_budget_stops_fetching(self):
        self._add("https://a.com/slow", typ="xhr")
        with mock.patch.object(g, "_send_command", side_effect=AssertionError("不应调用 CDP")), \
             mock.patch.object(g, "HAR_BODY_TIME", 0.0):
            har = g.build_har({"bodies": "1"})
        self.assertEqual(har["log"]["entries"][0]["_body"], "timeout")
        self.assertEqual(har["log"]["_bodies"]["timeout"], 1)

    def test_cached_detail_body_reused_and_marker_handled(self):
        rec = self._add("https://a.com/cached", typ="xhr")
        with g._BODY_CACHE_LOCK:
            g._BODY_CACHE[rec["seq"]] = {"seq": rec["seq"], "request": "",
                                         "response": "cached-text", "error": ""}
        with mock.patch.object(g, "_send_command", side_effect=AssertionError("应复用缓存")):
            har = g.build_har({"bodies": "1"})
        self.assertEqual(har["log"]["entries"][0]["_body"], "inlined")
        self.assertEqual(har["log"]["entries"][0]["response"]["content"]["text"], "cached-text")
        # 缓存里是详情页已截断的文本：按截断标记切掉尾巴并标 truncated
        with g._BODY_CACHE_LOCK:
            g._BODY_CACHE[rec["seq"]]["response"] = "head" + g._BODY_TRUNC_MARK + "999 字符]"
        with mock.patch.object(g, "_send_command", side_effect=AssertionError("应复用缓存")):
            har = g.build_har({"bodies": "1"})
        e = har["log"]["entries"][0]
        self.assertEqual(e["_body"], "truncated")
        self.assertEqual(e["response"]["content"]["text"], "head")
        self.assertTrue(e["response"]["content"]["_truncated"])

    def test_post_data_inlined_and_shared_budget(self):
        rec = self._add("https://a.com/submit", typ="xhr", method="POST")
        rec["req_headers"] = {"Host": "a.com", "Content-Type": "application/x-www-form-urlencoded"}

        def fake(sid, tid, method, params, timeout=5):
            if method == "Network.getRequestPostData":
                return {"result": {"postData": "a=1&b=2"}}
            return {"result": {"body": "ok", "base64Encoded": False}}

        with mock.patch.object(g, "_send_command", side_effect=fake) as cmd:
            har = g.build_har({"bodies": "1"})
        e = har["log"]["entries"][0]
        self.assertEqual(e["request"]["postData"]["text"], "a=1&b=2")
        self.assertEqual(e["request"]["postData"]["mimeType"],
                         "application/x-www-form-urlencoded")
        self.assertEqual(har["log"]["_bodies"]["chars"], len("ok") + len("a=1&b=2"))
        methods = [c[0][2] for c in cmd.call_args_list]
        self.assertIn("Network.getResponseBody", methods)
        self.assertIn("Network.getRequestPostData", methods)

    def test_get_request_skips_post_data_call(self):
        self._add("https://a.com/get", typ="xhr", method="GET")
        fake = {"result": {"body": "ok", "base64Encoded": False}}
        with mock.patch.object(g, "_send_command", return_value=fake) as cmd:
            g.build_har({"bodies": "1"})
        methods = [c[0][2] for c in cmd.call_args_list]
        self.assertEqual(methods, ["Network.getResponseBody"])

    def test_extract_body_supports_post_data(self):
        self.assertEqual(g._extract_body({"postData": "a=1"}), "a=1")
        self.assertEqual(g._extract_body({"result": {"postData": "b=2"}}), "b=2")
        self.assertEqual(g._extract_body({"body": "x"}), "x")

    def test_route_accepts_bodies_param(self):
        from fastapi.testclient import TestClient
        import app.main as m
        self._add("https://a.com/route", typ="xhr")
        fake = {"result": {"body": "route-body", "base64Encoded": False}}
        with mock.patch.object(g, "_send_command", return_value=fake):
            client = TestClient(m.app)
            r = client.get("/api/sniff/har", params={"bodies": "1"})
        self.assertEqual(r.status_code, 200)
        d = r.json()
        self.assertEqual(d["log"]["entries"][0]["response"]["content"]["text"], "route-body")
        self.assertEqual(d["log"]["_bodies"]["inlined"], 1)

if __name__ == "__main__":
    unittest.main(verbosity=2)
