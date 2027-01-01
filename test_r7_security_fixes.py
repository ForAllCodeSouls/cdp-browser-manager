"""第 7 轮安全与代理边界修复回归测试。

覆盖已核实的 7 项真实缺陷：
  1. install_zip 的 version 路径穿越与越界删除
  2. download_zip 禁止 HTTPS -> HTTP 重定向降级
  3. 非 ASCII 凭据触发 compare_digest TypeError(500)
  4. chunked 请求体超限且前缀为合法 JSON 时仍返回 413
  5. 面板自有 /devtools 页被错误豁免 CSP
  6. 高危审批码未绑定申请者角色/凭据类型，且空目标跳过比较
  7. 鉴权失败锁定表淘汰时误删仍在生效的锁定记录

运行：python -m unittest test_r7_security_fixes -v
"""

import asyncio
import importlib
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="cdp-r7-test-"))
sys.path.insert(0, str(ROOT / "app"))

import browser_fetch
import security_core


def _import_main():
    with mock.patch("docker.from_env", return_value=mock.MagicMock()), \
            mock.patch("threading.Thread.start", lambda self: None):
        import main as appmain
        importlib.reload(appmain)
    return appmain


class _DummyRequest:
    def __init__(self, cred="", headers=None, query_params=None, proof=None):
        h = {"x-api-key": cred} if cred else {}
        if proof:
            h["x-approval-id"] = proof["id"]
            h["x-approval-code"] = proof["code"]
        if headers:
            h.update(headers)
        self.headers = h
        self.query_params = query_params or {}


class R7BrowserFetchTests(unittest.TestCase):
    def test_install_zip_rejects_version_traversal(self):
        """version 含绝对路径或父目录段时拒绝，不碰已有目录。"""
        out = Path(tempfile.mkdtemp(prefix="cdp-r7-out-"))
        victim = out.parent / "r7-victim-dir"
        victim.mkdir(exist_ok=True)
        marker = victim / "keep.txt"
        marker.write_text("safe", encoding="utf-8")
        zpath = out / "dummy.zip"
        zpath.write_bytes(b"not a zip")
        for bad in ("../../r7-victim-dir", str(victim), "..", ".", "bad/name", ""):
            with self.assertRaises(ValueError, msg="未拦截 version=" + str(bad)):
                browser_fetch.install_zip(zpath, "full", out, bad)
        self.assertTrue(marker.is_file(), "越界目录被删除")
        # 合法版本应通过路径段校验（zip 无效会在后续解压阶段报错，而非路径校验）
        with self.assertRaises(Exception) as cm:
            browser_fetch.install_zip(zpath, "full", out, "131.0.6778.204")
        self.assertNotIn("版本号不合法", str(cm.exception))

    def test_https_only_redirect(self):
        """HTTPS 源重定向到 http:// 被拒绝，https:// 目标放行。"""
        import urllib.request
        handler = browser_fetch._HttpsOnlyRedirect()
        req = urllib.request.Request("https://example.com/orig.zip")
        with self.assertRaises(ValueError):
            handler.redirect_request(req, None, 302, "Found", {}, "http://example.com/a.zip")
        redirected = handler.redirect_request(req, None, 302, "Found", {}, "https://example.com/a.zip")
        self.assertEqual(redirected.full_url, "https://example.com/a.zip")


class R7MainGuardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.appmain = _import_main()

    def test_non_ascii_key_no_500(self):
        """非 ASCII 凭据返回 False 而非 TypeError(500)。"""
        m = self.appmain
        old_key = m.API_KEY
        try:
            m.API_KEY = "ascii-secret"
            self.assertTrue(m._const_eq("ascii-secret", "ascii-secret"))
            self.assertFalse(m._const_eq("中文凭据", "ascii-secret"))
            self.assertFalse(m.long_lived_key_ok("中文凭据"))
            self.assertFalse(m.key_ok("中文凭据"))
        finally:
            m.API_KEY = old_key

    def test_chunked_overflow_with_valid_json_prefix_returns_413(self):
        """chunked 超限即使前缀是合法 JSON 也返回 413，不执行写操作。"""
        m = self.appmain
        limit = 64

        class _EchoApp:
            def __init__(self):
                self.executed = False

            async def __call__(self, scope, receive, send):
                while True:
                    msg = await receive()
                    if not msg.get("more_body"):
                        break
                self.executed = True
                await send({"type": "http.response.start", "status": 200, "headers": []})
                await send({"type": "http.response.body", "body": b'{"ok":true}'})

        echo = _EchoApp()
        mw = m.RequestBodyLimitMiddleware(echo)
        chunks = [
            {"type": "http.request", "body": b"{}", "more_body": True},
            {"type": "http.request", "body": b"x" * (limit + 10), "more_body": False},
        ]
        sent = []

        async def receive():
            return chunks.pop(0) if chunks else {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            sent.append(message)

        scope = {"type": "http", "headers": [], "method": "POST", "path": "/api/test"}
        with mock.patch.object(m, "MAX_REQUEST_BODY_BYTES", limit):
            asyncio.run(mw(scope, receive, send))
        start = next(x for x in sent if x["type"] == "http.response.start")
        self.assertEqual(start["status"], 413)
        self.assertFalse(echo.executed)
        import json
        body = b"".join(x.get("body", b"") for x in sent if x["type"] == "http.response.body")
        self.assertIn("请求体过大（上限 64 字节）", json.loads(body.decode("utf-8"))["detail"])

    def test_chunked_overflow_downstream_400_still_413(self):
        """下游把超限异常转成 400 时中间件仍统一返回 413。"""
        m = self.appmain
        limit = 32

        class _SwallowApp:
            async def __call__(self, scope, receive, send):
                try:
                    while True:
                        msg = await receive()
                        if not msg.get("more_body"):
                            break
                except m._BodyTooLarge:
                    await send({"type": "http.response.start", "status": 400, "headers": []})
                    await send({"type": "http.response.body", "body": b'{"detail":"bad"}'})
                    return
                await send({"type": "http.response.start", "status": 200, "headers": []})
                await send({"type": "http.response.body", "body": b"{}"})

        mw = m.RequestBodyLimitMiddleware(_SwallowApp())
        chunks = [
            {"type": "http.request", "body": b"{}", "more_body": True},
            {"type": "http.request", "body": b"x" * (limit + 10), "more_body": False},
        ]
        sent = []

        async def receive():
            return chunks.pop(0) if chunks else {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            sent.append(message)

        scope = {"type": "http", "headers": [], "method": "POST", "path": "/api/test"}
        with mock.patch.object(m, "MAX_REQUEST_BODY_BYTES", limit):
            asyncio.run(mw(scope, receive, send))
        self.assertEqual(sent[0]["status"], 413)

    def test_csp_exempt_only_for_proxied_paths(self):
        """面板 /devtools 有 CSP；/<port>/devtools 与 /remote/... 豁免。"""
        fn = self.appmain.SecurityHeadersMiddleware._csp_exempt
        self.assertFalse(fn("/devtools"))
        self.assertFalse(fn("/"))
        self.assertTrue(fn("/9222/devtools/inspector.html"))
        self.assertTrue(fn("/remote/h1/9222/devtools/inspector.html"))
        self.assertTrue(fn("/6080/vnc.html"))


class R7AccessApprovalTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.mkdtemp(prefix="cdp-r7-access-")
        self.fake = SimpleNamespace(
            API_KEY="admin-key",
            OPERATOR_KEYS=("op-key",),
            VIEWER_KEYS=("viewer-key",),
            LINK_TOKENS={},
            _STORE_LOCK=threading.Lock(),
            ticket_role=lambda supplied: "",
            DATA_DIR=self.directory,
            audit=lambda *a, **kw: None,
            log=SimpleNamespace(info=lambda *a, **kw: None),
        )
        import access_core
        self.ac = access_core
        self.patcher = mock.patch.object(access_core, "_m", return_value=self.fake)
        self.patcher.start()
        self.ac._APPROVALS.clear()

    def tearDown(self):
        self.patcher.stop()
        self.ac._APPROVALS.clear()

    def test_non_ascii_role_key_no_typeerror(self):
        role, kind = self.ac._role_from_key("中文密钥")
        self.assertIsNone(role)
        self.assertEqual(kind, "")
        self.assertEqual(self.ac._role_from_key("admin-key"), ("admin", "api_key"))

    def test_approval_binds_requester_and_target(self):
        proof = self.ac.create_approval("audit.clear", "审计日志", "admin", "api_key")
        self.assertTrue(proof["required"])
        # 正常同角色同目标消费成功
        self.ac.require_approval(_DummyRequest("admin-key", proof=proof), "audit.clear", "审计日志")
        # 不同凭据类型 / 不同角色不可消费
        proof = self.ac.create_approval("audit.clear", "审计日志", "admin", "api_key")
        with self.assertRaises(self.ac.ApprovalRequired):
            self.ac.require_approval(_DummyRequest("op-key", proof=proof), "audit.clear", "审计日志")
        # 空目标不可绕过目标绑定
        proof = self.ac.create_approval("audit.clear", "审计日志", "admin", "api_key")
        with self.assertRaises(self.ac.ApprovalRequired):
            self.ac.require_approval(_DummyRequest("admin-key", proof=proof), "audit.clear", "")
        # 申请时空目标，消费时也不能凭空指定目标
        proof = self.ac.create_approval("instances.stop_all", "", "admin", "api_key")
        with self.assertRaises(self.ac.ApprovalRequired):
            self.ac.require_approval(_DummyRequest("admin-key", proof=proof), "instances.stop_all", "任意目标")


class R7AuthLockPruneTests(unittest.TestCase):
    def test_prune_keeps_active_locks(self):
        now = __import__("time").time()
        old = dict(security_core._AUTH_FAILS)
        try:
            # 造出 1024 个空闲 host + 1 个仍锁定的 host
            security_core._AUTH_FAILS.clear()
            for i in range(security_core.AUTH_LOCK_MAX + 1):
                security_core._AUTH_FAILS["idle-%d" % i] = {
                    "fails": [], "locked_until": 0.0}
            security_core._AUTH_FAILS["active-locked"] = {
                "fails": [now], "locked_until": now + 600}
            fake = SimpleNamespace(audit=lambda *a, **kw: None)
            with mock.patch.object(security_core, "_m", return_value=fake):
                security_core.auth_fail("brand-new-host")
            self.assertGreater(
                float(security_core._AUTH_FAILS.get("active-locked", {}).get("locked_until") or 0),
                now, "生效中的锁定被淘汰")
            self.assertLessEqual(len(security_core._AUTH_FAILS), security_core.AUTH_LOCK_MAX + 2)
        finally:
            security_core._AUTH_FAILS.clear()
            security_core._AUTH_FAILS.update(old)


if __name__ == "__main__":
    unittest.main()
