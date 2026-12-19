"""全局抓包共享连接模式回归：每实例 1 条 CDP WS + flatten session 承载多标签。

用 mock 的 websocket 会话模拟 CDP 帧，不连真实浏览器：
* BrowserLink.attach 走 Target.attachToTarget(flatten=true) + Network.enable(sessionId)
* 事件按 sessionId 路由到正确标签（多标签互不串扰）
* command 带 sessionId（getResponseBody 复用同一会话）
* 共享失败时 _reconcile_shared 返回 False（由上层回退 per-tab）
* 连接数：N 个标签只建 1 条连接
"""
import json
import threading
import unittest

from app import global_capture_core as g


class FakeWS:
    """线程安全的假 CDP WebSocket：记录 send，支持注入 recv 帧。"""

    def __init__(self):
        self.sent = []
        self.lock = threading.Lock()
        self.inbox = []
        self.closed = False

    def send(self, text):
        with self.lock:
            self.sent.append(json.loads(text))

    def recv(self):
        with self.lock:
            if self.inbox:
                return self.inbox.pop(0)
        # 无帧时阻塞式等待，由 pump 的 timeout 循环跳过
        raise TimeoutError("timed out")

    def settimeout(self, v):
        pass

    def close(self):
        self.closed = True

    def feed(self, obj):
        with self.lock:
            self.inbox.append(json.dumps(obj) if isinstance(obj, dict) else obj)

    def commands(self):
        with self.lock:
            return list(self.sent)


class BrowserLinkTests(unittest.TestCase):
    def setUp(self):
        with g._RECORD_LOCK:
            g._RECORDS.clear()
            g._PENDING.clear()
        g._SEQ[0] = 0
        g._save_filters(g.default_filters())
        self.ws = FakeWS()
        self.link = g.BrowserLink("s1", "10.0.0.2", "浏览器A", "ws://10.0.0.2:9222/devtools/browser/B1")
        self.link.ws = self.ws
        self.link.alive = True

    def tearDown(self):
        self.link.stop.set()

    def _start_responder(self):
        """模拟 pump 的命令响应分发：把所有 pending 命令按 method 应答。"""
        def responder():
            import time
            deadline = time.time() + 4
            while time.time() < deadline and not self.link.stop.is_set():
                for c in self.ws.commands():
                    with self.link.pending_lock:
                        slot = self.link.pending.get(c["id"])
                    if slot is None or slot.get("msg") is not None:
                        continue
                    method = c.get("method")
                    if method == "Target.attachToTarget":
                        result = {"sessionId": "sess-" + c["params"]["targetId"]}
                    elif method == "Network.getResponseBody":
                        result = {"body": "hello"}
                    else:
                        result = {}
                    slot["msg"] = {"id": c["id"], "result": result}
                    slot["event"].set()
                threading.Event().wait(0.005)
        threading.Thread(target=responder, daemon=True).start()

    def test_attach_two_tabs_uses_one_connection(self):
        self._start_responder()
        self.link.attach("t1", "页面一", "http://a/")
        self.link.attach("t2", "页面二", "http://b/")

        cmds = self.ws.commands()
        attaches = [c for c in cmds if c.get("method") == "Target.attachToTarget"]
        enables = [c for c in cmds if c.get("method") == "Network.enable"]
        self.assertEqual(len(attaches), 2)
        self.assertTrue(all(c.get("params", {}).get("flatten") is True for c in attaches))
        self.assertEqual(len(enables), 2)
        self.assertTrue(all(c.get("sessionId") for c in enables))
        # 只有一条连接（一个 FakeWS），却被 2 个标签共用
        self.assertEqual(len(self.link.sessions), 2)
        self.assertEqual(self.link.sessions["t1"], "sess-t1")
        self.assertEqual(self.link.sessions["t2"], "sess-t2")
        self.assertEqual(self.link.tid_by_session["sess-t2"], "t2")

    def test_event_routes_by_session_id(self):
        # 手工建立 session 映射（跳过 attach 的 CDP 握手）
        with self.link.meta_lock:
            self.link.sessions = {"t1": "s1", "t2": "s2"}
            self.link.tid_by_session = {"s1": "t1", "s2": "t2"}
            self.link.meta = {"t1": ("页面一", "http://a/"), "t2": ("页面二", "http://b/")}

        # 直接模拟 pump 的路由片段：sessionId -> tid
        for sess, rid, url in [("s1", "r1", "http://a/1"), ("s2", "r2", "http://b/2")]:
            with self.link.meta_lock:
                tid = self.link.tid_by_session.get(sess)
                title, tab_url = self.link.meta.get(tid, ("", ""))
            self.assertIsNotNone(tid)
            g._apply_event(self.link.sid, tid, self.link.label, title, tab_url,
                           "Network.requestWillBeSent",
                           {"requestId": rid, "request": {"url": url, "method": "GET"}})

        rows = g.query_rows({})["rows"]
        self.assertEqual(len(rows), 2)
        by_url = {r["url"]: r for r in rows}
        self.assertEqual(by_url["http://a/1"]["tid"], "t1")
        self.assertEqual(by_url["http://b/2"]["tid"], "t2")
        self.assertEqual(by_url["http://a/1"]["tab_title"], "页面一")
        self.assertEqual(by_url["http://b/2"]["tab_title"], "页面二")

    def test_command_carries_session_id(self):
        self._start_responder()
        with self.link.meta_lock:
            self.link.sessions = {"t1": "sess-t1"}
        res = self.link.command("t1", "Network.getResponseBody", {"requestId": "r1"})
        self.assertEqual(res.get("body"), "hello")
        cmds = [c for c in self.ws.commands() if c.get("method") == "Network.getResponseBody"]
        self.assertEqual(len(cmds), 1)
        self.assertEqual(cmds[0]["sessionId"], "sess-t1")

    def test_detach_removes_session(self):
        with self.link.meta_lock:
            self.link.sessions = {"t1": "s1"}
            self.link.tid_by_session = {"s1": "t1"}
            self.link.meta = {"t1": ("x", "http://x/")}
        self.link.detach("t1")
        with self.link.meta_lock:
            self.assertNotIn("t1", self.link.sessions)
            self.assertNotIn("s1", self.link.tid_by_session)
            self.assertNotIn("t1", self.link.meta)


class SharedReconcileTests(unittest.TestCase):
    def setUp(self):
        with g._LINKS_LOCK:
            g._LINKS.clear()
        g._MODES.clear()

    def tearDown(self):
        with g._LINKS_LOCK:
            for l in g._LINKS.values():
                l.stop.set()
            g._LINKS.clear()
        g._MODES.clear()

    def test_browser_ws_url_replaces_host(self):
        fake = g.fallback_main  # noqa: F841 - 仅确认模块可导入
        import app.main as m
        orig = m.cdp_http
        m.cdp_http = lambda sid, path: {"webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/browser/ABC"}
        try:
            url = g._browser_ws_url("s1", "10.0.0.9")
            self.assertEqual(url, "ws://10.0.0.9:9222/devtools/browser/ABC")
        finally:
            m.cdp_http = orig

    def test_fallback_when_no_ws_url(self):
        import app.main as m
        orig = m.cdp_http
        m.cdp_http = lambda sid, path: {}
        try:
            ok = g._reconcile_shared("s1", "10.0.0.9", "浏览器A", {"t1": ("x", "http://x/")})
            self.assertFalse(ok)
            self.assertNotIn("s1", g._MODES)
        finally:
            m.cdp_http = orig


class ModeContractTests(unittest.TestCase):
    def test_env_switch_present(self):
        self.assertIn("_SHARED_ENABLED", dir(g))
        self.assertIn("_send_command", dir(g))
        self.assertTrue(hasattr(g.BrowserLink, "attach"))
        self.assertTrue(hasattr(g.BrowserLink, "pump"))

    def test_status_fields(self):
        from fastapi.testclient import TestClient
        import app.main as m
        with TestClient(m.app) as c:
            d = c.get("/api/sniff/status").json()
        for k in ("shared_links", "shared_sessions", "shared_enabled", "cdp_connections"):
            self.assertIn(k, d, "status 缺少字段 " + k)


if __name__ == "__main__":
    unittest.main(verbosity=2)
