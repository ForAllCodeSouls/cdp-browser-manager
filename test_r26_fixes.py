"""第 26 轮多主机 / 分享 / 远端代理回归测试。

覆盖：连接期对端 IP 校验（发密钥前拦截）、代理请求体上限与原始路径编码、
WS 子协议先与上游协商、上游断开唤醒主循环、主机校验先于探测、
增删/令牌落盘失败回滚、批量吊销需显式确认、分享白名单扩大轮换令牌。
运行：python -m unittest test_r26_fixes -v
"""

import asyncio
import sys
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import app.main  # noqa: F401 —— 触发 core 绑定
from app import main as m
from app import hosts_core as hc
from app import share_core as sc
from fastapi import HTTPException, Response


class _FakeSock:
    def __init__(self, peer):
        self.peer = peer
        self.closed = False

    def getpeername(self):
        if callable(self.peer):
            raise self.peer
        return self.peer

    def close(self):
        self.closed = True


class SsrfConnectTimeTests(unittest.TestCase):
    def _ctx(self, **policy):
        ctx = m._RemoteSSRF()
        ctx.on = True
        ctx.mod = mock.MagicMock(
            _remote_addr_class=m._remote_addr_class,
            _REMOTE_HOSTS_ALLOW_LOOPBACK=policy.get("allow_loopback", False),
            _REMOTE_HOSTS_DENY_PRIVATE=policy.get("deny_private", False),
        )
        return ctx

    def test_private_ip_blocked_before_request_sent(self):
        with mock.patch.object(urllib.request, "_cdmp_remote_ssrf", self._ctx(deny_private=True), create=True):
            sock = _FakeSock(("10.0.0.5", 80))
            with self.assertRaises(RuntimeError) as ctx:
                m._assert_peer_ip_ok(sock)
        self.assertIn("SSRF", str(ctx.exception))
        self.assertTrue(sock.closed, "命中禁区必须先断开连接")

    def test_public_ip_allowed(self):
        with mock.patch.object(urllib.request, "_cdmp_remote_ssrf", self._ctx(), create=True):
            m._assert_peer_ip_ok(_FakeSock(("93.184.216.34", 443)))

    def test_stub_socket_skipped(self):
        with mock.patch.object(urllib.request, "_cdmp_remote_ssrf", self._ctx(), create=True):
            m._assert_peer_ip_ok(_FakeSock(RuntimeError("not a socket")))

    def test_loopback_blocked_by_default(self):
        with mock.patch.object(urllib.request, "_cdmp_remote_ssrf", self._ctx(), create=True):
            with self.assertRaises(RuntimeError):
                m._assert_peer_ip_ok(_FakeSock(("127.0.0.1", 80)))

    def test_non_remote_urlopen_not_enforced(self):
        # watchdog / 本机健康探测等非 _remote_open 调用不受连接期校验影响
        m._assert_peer_ip_ok(_FakeSock(("127.0.0.1", 80)))

    def test_scope_follows_requesting_module(self):
        # 请求由本实例的 _remote_open 发起时才启用校验
        ctx = m._RemoteSSRF()
        ctx.on, ctx.mod = False, m
        with mock.patch.object(urllib.request, "_cdmp_remote_ssrf", ctx, create=True):
            m._assert_peer_ip_ok(_FakeSock(("127.0.0.1", 80)))  # 未置 on：不拦截


class _FakeHeaders(dict):
    def get(self, k, default=None):
        return dict.get(self, k, default)


class _FakeQP(dict):
    def multi_items(self):
        return list(dict.items(self))


class _FakeRequest:
    def __init__(self, scope=None, query="", chunks=(), headers=None, body=None):
        self.scope = scope or {}
        self.url = type("U", (), {"query": query, "scheme": "https"})()
        self.method = "GET"
        self.headers = headers or _FakeHeaders()
        self._chunks = chunks

    @property
    def base_url(self):
        return "https://panel.example.com/"

    async def stream(self):
        for c in self._chunks:
            yield c

    async def json(self):
        return self._body if hasattr(self, "_body") else {}


class RemoteHttpProxyTests(unittest.TestCase):
    def test_body_limit_returns_413(self):
        req = _FakeRequest(chunks=[b"x" * 10, b"y" * 10])
        with mock.patch.object(m, "get_remote", return_value={"id": "B", "base": "https://b.example", "key": ""}), \
                mock.patch.object(m, "_REMOTE_PROXY_BODY_MAX", 8):
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(m.remote_http_proxy("B", "9222/json", req))
        self.assertEqual(ctx.exception.status_code, 413)

    def test_raw_path_encoding_preserved_and_key_filtered(self):
        seen = {}

        def fake_open(url, headers=None, data=None, method="GET", timeout=30, max_bytes=None):
            seen["url"] = url
            return 200, b"{}", "application/json"

        req = _FakeRequest(
            scope={"raw_path": b"/remote/B/9222/json%3Flist"},
            query="a=1&key=secret",
        )
        with mock.patch.object(m, "get_remote", return_value={"id": "B", "base": "https://b.example", "key": "hk"}), \
                mock.patch.object(m, "_remote_open", side_effect=fake_open):
            resp = asyncio.run(m.remote_http_proxy("B", "9222/json?list", req))
        self.assertEqual(resp.status_code, 200)
        # 编码的 ?3F 不被解码成查询分隔符；本机 key 被剥掉，远端密钥走服务端头
        self.assertEqual(seen["url"], "https://b.example/9222/json%3Flist?a=1")


class _FakeWS:
    def __init__(self):
        self.query_params = _FakeQP()
        self.headers = _FakeHeaders()
        self.accepted = "not-called"
        self.closed = False

    async def accept(self, subprotocol=None):
        self.accepted = subprotocol

    async def receive(self):
        # 长阻塞但可被 cancel 唤醒：主循环只能靠「上游已死」退出（R26 行为验证点）
        await asyncio.sleep(3600)

    async def close(self, code=None):
        self.closed = True

    async def send_text(self, t):
        pass

    async def send_bytes(self, b):
        pass

    async def send_json(self, d):
        pass


class RemoteWsProxyTests(unittest.TestCase):
    def _run(self, fake_ws, upstream_factory):
        import websocket as wsmod

        async def fake_ritp(fn, *a, **k):
            if asyncio.iscoroutinefunction(fn):
                return await fn(*a, **k)
            return fn(*a, **k)

        async def noop_cleanup(*a, **k):
            pass

        with mock.patch.object(m, "share_active", return_value=False), \
                mock.patch.object(m, "query_key_ok", return_value=True), \
                mock.patch.object(m, "get_remote", return_value={"id": "B", "base": "https://b.example", "key": "hk"}), \
                mock.patch.object(m, "ws_requested_subprotocols", return_value=["binary", "other"]), \
                mock.patch.object(m, "run_in_threadpool", side_effect=fake_ritp), \
                mock.patch.object(m, "ws_pump_cleanup", side_effect=noop_cleanup), \
                mock.patch.object(wsmod, "create_connection", side_effect=upstream_factory):
            coro = m.remote_ws_proxy.__wrapped__(fake_ws, "B", "ws/cast/s1/t1")
            return asyncio.run(asyncio.wait_for(coro, timeout=8))

    def test_negotiated_subprotocol_echoed_after_upstream_handshake(self):
        order = []

        class Up:
            subprotocol = "other"  # 上游实际选了第二个候选

            def settimeout(self, t):
                pass

            def recv(self):
                # 立刻断开：验证主循环被唤醒而非卡死在 receive
                raise RuntimeError("upstream gone")

        def cc(url, **opts):
            order.append("connect")
            self.assertEqual(opts.get("subprotocols"), ["binary", "other"],
                             "完整候选列表交给上游协商")
            return Up()

        ws = _FakeWS()
        orig_accept = ws.accept

        async def accept(subprotocol=None):
            order.append("accept")
            await orig_accept(subprotocol)

        ws.accept = accept
        self._run(ws, cc)
        self.assertEqual(order, ["connect", "accept"], "必须先与上游握手再回显")
        self.assertEqual(ws.accepted, "other", "回显上游实际协商结果")
        self.assertTrue(ws.closed, "上游已死时会话必须关闭")

    def test_upstream_death_wakes_silent_browser(self):
        class Up:
            subprotocol = None

            def settimeout(self, t):
                pass

            def recv(self):
                raise RuntimeError("upstream gone")

        ws = _FakeWS()
        self._run(ws, lambda url, **opts: Up())  # receive 长阻塞，跑完即证明被上游死亡唤醒
        self.assertTrue(ws.closed)


class _FakeHostReq(_FakeRequest):
    def __init__(self, body=None):
        super().__init__()
        self._body = body if body is not None else {}

    async def json(self):
        return self._body


class HostsCoreTests(unittest.TestCase):
    def setUp(self):
        self._hosts = list(m.UI_REMOTE_HOSTS)
        self._tokens = dict(m.LINK_TOKENS)
        m.UI_REMOTE_HOSTS.clear()
        m.LINK_TOKENS.clear()

    def tearDown(self):
        m.UI_REMOTE_HOSTS[:] = self._hosts
        m.LINK_TOKENS.clear()
        m.LINK_TOKENS.update(self._tokens)

    def test_validate_before_probe(self):
        calls = []

        async def fake_probe(*a, **k):
            calls.append(1)

        def bad_validator(entry):
            raise ValueError("主机标识不合法")

        async def fake_ritp(fn, *a, **k):
            return fn(*a, **k)

        with mock.patch.object(m, "valid_host_entry", side_effect=bad_validator), \
                mock.patch.object(m, "run_in_threadpool", side_effect=fake_ritp), \
                mock.patch.object(hc, "_probe_remote", side_effect=fake_probe):
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(hc.api_hosts_add(_FakeHostReq({"base": "https://b.example"})))
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual(calls, [], "字段校验不通过时不得向远端发起探测")

    def test_add_rolls_back_memory_on_save_failure(self):
        def ok_validator(entry):
            return dict(entry)

        async def fake_ritp(fn, *a, **k):
            return fn(*a, **k)

        m.UI_REMOTE_HOSTS.append({"id": "dup", "name": "旧", "base": "https://old.example", "key": ""})
        with mock.patch.object(m, "valid_host_entry", side_effect=ok_validator), \
                mock.patch.object(m, "run_in_threadpool", side_effect=fake_ritp), \
                mock.patch.object(hc, "_probe_remote", lambda *a, **k: None), \
                mock.patch.object(m, "save_ui_hosts", return_value=False), \
                mock.patch.object(m, "reload_hosts", lambda: None):
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(hc.api_hosts_add(_FakeHostReq(
                    {"base": "https://new.example", "id": "dup"})))
        self.assertEqual(ctx.exception.status_code, 500)
        self.assertEqual([h["id"] for h in m.UI_REMOTE_HOSTS], ["dup"])
        self.assertEqual(m.UI_REMOTE_HOSTS[0]["base"], "https://old.example",
                         "落盘失败须恢复被覆盖的旧条目")

    def test_add_auto_id_unique_under_lock(self):
        def ok_validator(entry):
            return dict(entry)

        async def fake_ritp(fn, *a, **k):
            return fn(*a, **k)

        m.UI_REMOTE_HOSTS.append({"id": "b-example-com", "name": "占位", "base": "https://x.example", "key": ""})
        with mock.patch.object(m, "valid_host_entry", side_effect=ok_validator), \
                mock.patch.object(m, "run_in_threadpool", side_effect=fake_ritp), \
                mock.patch.object(m, "save_ui_hosts", return_value=True), \
                mock.patch.object(m, "reload_hosts", lambda: None), \
                mock.patch.object(hc, "_probe_remote", lambda *a, **k: None):
            out = asyncio.run(hc.api_hosts_add(_FakeHostReq({"base": "https://b.example.com"})))
        self.assertNotEqual(out["host"]["id"], "b-example-com")
        self.assertEqual(len([h for h in m.UI_REMOTE_HOSTS if h["id"] == out["host"]["id"]]), 1)

    def test_delete_rolls_back_on_save_failure(self):
        m.UI_REMOTE_HOSTS.append({"id": "h1", "name": "n", "base": "https://h1.example", "key": ""})
        with mock.patch.object(m, "save_ui_hosts", return_value=False), \
                mock.patch.object(m, "reload_hosts", lambda: None):
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(hc.api_hosts_delete("h1", _FakeHostReq()))
        self.assertEqual(ctx.exception.status_code, 500)
        self.assertEqual(m.UI_REMOTE_HOSTS[0]["id"], "h1", "落盘失败须回滚删除")

    def test_token_create_rolls_back_on_save_failure(self):
        with mock.patch.object(m, "long_lived_key_ok", return_value=True), \
                mock.patch.object(m, "request_credential", return_value="k"), \
                mock.patch.object(m, "save_link_tokens", return_value=False):
            with self.assertRaises(HTTPException):
                asyncio.run(hc.api_link_token_create(_FakeHostReq({})))
        self.assertEqual(m.LINK_TOKENS, {}, "保存失败的令牌不得留在内存")

    def test_revoke_all_requires_explicit_confirm(self):
        m.LINK_TOKENS["t1"] = {"created": 1, "role": "admin", "name": ""}
        with mock.patch.object(m, "long_lived_key_ok", return_value=True), \
                mock.patch.object(m, "request_credential", return_value="k"):
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(hc.api_link_token_revoke(_FakeHostReq({}), ""))
            self.assertEqual(ctx.exception.status_code, 400)
            self.assertEqual(list(m.LINK_TOKENS), ["t1"], "空参数不得静默清空全部")
            # 显式 all:true 才允许全量吊销
            out = asyncio.run(hc.api_link_token_revoke(_FakeHostReq({"all": True}), ""))
            self.assertTrue(out["ok"])
            self.assertEqual(m.LINK_TOKENS, {})

    def test_revoke_rolls_back_on_save_failure(self):
        m.LINK_TOKENS["keep"] = {"created": 1, "role": "viewer", "name": ""}
        m.LINK_TOKENS["gone"] = {"created": 2, "role": "admin", "name": ""}
        with mock.patch.object(m, "long_lived_key_ok", return_value=True), \
                mock.patch.object(m, "request_credential", return_value="k"), \
                mock.patch.object(m, "save_link_tokens", return_value=False):
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(hc.api_link_token_revoke(_FakeHostReq({"all": True}), ""))
        self.assertEqual(ctx.exception.status_code, 500)
        self.assertEqual(set(m.LINK_TOKENS), {"keep", "gone"}, "落盘失败须回滚吊销")

    def test_revoke_single_by_query_still_works(self):
        m.LINK_TOKENS["t1"] = {"created": 1, "role": "admin", "name": ""}
        with mock.patch.object(m, "long_lived_key_ok", return_value=True), \
                mock.patch.object(m, "request_credential", return_value="k"), \
                mock.patch.object(m, "save_link_tokens", return_value=True):
            out = asyncio.run(hc.api_link_token_revoke(_FakeHostReq(), "t1"))
        self.assertTrue(out["ok"])
        self.assertEqual(m.LINK_TOKENS, {})


class ShareExpansionTests(unittest.TestCase):
    def setUp(self):
        self._state = dict(m.SHARE_STATE)
        self._state["sids"] = list(m.SHARE_STATE["sids"])

    def tearDown(self):
        m.SHARE_STATE.clear()
        m.SHARE_STATE.update(self._state)

    def _call(self, coro):
        with mock.patch.object(sc, "require_manager_key", return_value=None), \
                mock.patch.object(sc, "share_payload", side_effect=lambda req: dict(m.SHARE_STATE)):
            return asyncio.run(coro)

    def test_expansion_rotates_token(self):
        m.SHARE_STATE.update({"token": "tk-old", "expires": time.time() + 3600,
                              "sids": ["a"], "ttl": 3600})
        with mock.patch.object(m, "save_share", return_value=True):
            self._call(self._fake_json_req({"sids": ["a", "b"], "ttl": 3600}))
        self.assertNotEqual(m.SHARE_STATE["token"], "tk-old",
                            "白名单扩大必须轮换令牌，旧链接不自动获得新实例权限")
        self.assertEqual(m.SHARE_STATE["sids"], ["a", "b"])

    def test_ttl_only_update_keeps_token(self):
        m.SHARE_STATE.update({"token": "tk-keep", "expires": time.time() + 3600,
                              "sids": ["a"], "ttl": 3600})
        with mock.patch.object(m, "save_share", return_value=True):
            self._call(self._fake_json_req({"ttl": 3600}))
        self.assertEqual(m.SHARE_STATE["token"], "tk-keep")

    def _fake_json_req(self, body):
        req = _FakeHostReq(body)
        return sc.api_share_update(req)


class RemoteViewStripTests(unittest.TestCase):
    def test_credential_fields_stripped(self):
        host = {"id": "B", "name": "主机B", "base": "https://b.example.com"}
        item = {
            "sid": "sid1", "debug_port": 9222, "vnc_port": 5901, "novnc_port": 7901,
            "key": "leak-me", "token": "leak-too", "password": "p", "secret": "s",
            "cdp_http": "http://b.example.com:9222",
        }
        view = m.remote_view(host, item, _FakeRequest())
        self.assertEqual(view["cdp_http"], "http://b.example.com:9222", "旧直连字段按兼容保留")
        for k in ("key", "token", "password", "secret"):
            self.assertNotIn(k, view, "凭据类字段必须剥掉: " + k)


if __name__ == "__main__":
    unittest.main()
