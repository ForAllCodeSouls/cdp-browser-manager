"""写操作统一审计中间件的 API 层测试。

验证审计全覆盖契约：
  - 所有 POST/PUT/DELETE 写路由自动落一条 http.<method> 审计（含路径与状态码）
  - 处理器已手动 audit() 的请求只留语义化记录，不重复
  - 高频同步路由（/api/monitor/sids、/api/prefs、/api/ticket、/api/audit）跳过
  - GET 请求不审计
  - /remote/<host>/ 代理写操作归属到对应远端主机
  - 审计写入失败不影响主操作（主路由仍返回正常响应）

运行：python -m unittest test_audit_middleware -v
"""

import importlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent
DATA_TMP = tempfile.mkdtemp(prefix="cdp-audit-mw-test-")
os.environ["DATA_DIR"] = DATA_TMP
os.environ.pop("API_KEY", None)
sys.path.insert(0, str(ROOT / "app"))

try:
    from fastapi.testclient import TestClient
except ImportError:  # pragma: no cover
    TestClient = None


def _import_main():
    with mock.patch("docker.from_env", return_value=mock.MagicMock()), \
            mock.patch("threading.Thread.start", lambda self: None):
        import main as appmain
        importlib.reload(appmain)
    return appmain


def _rows(appmain):
    return appmain.store_load("audit", [])


@unittest.skipUnless(TestClient is not None, "需要安装 fastapi / httpx")
class AuditMiddlewareTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.appmain = _import_main()
        cls.client = TestClient(cls.appmain.app)

    def setUp(self):
        self.appmain.store_save("audit", [])
        self.appmain.AUDIT_DONE.set(False)

    def _actions(self):
        return [r.get("action") for r in _rows(self.appmain)]

    def test_01_post_write_auto_audited(self):
        """无手动审计的写路由（vnc-refresh 档位切换）自动落 http.post 记录。"""
        r = self.client.post("/api/vnc-refresh", json={"refresh": "fast"})
        self.assertEqual(r.status_code, 200, r.text)
        acts = self._actions()
        self.assertIn("http.post", acts)
        row = next(x for x in _rows(self.appmain) if x["action"] == "http.post")
        self.assertEqual(row["host"], "local")
        self.assertIn("/api/vnc-refresh", row["detail"])
        self.assertIn("200", row["detail"])

    def test_02_manual_audit_no_duplicate(self):
        """处理器已手动 audit()（tag.set）的请求不再重复落 http.post。"""
        r = self.client.post("/api/tags/sid-a", json={"label": "测试"})
        self.assertEqual(r.status_code, 200, r.text)
        acts = self._actions()
        self.assertIn("tag.set", acts)
        self.assertNotIn("http.post", acts)

    def test_03_sync_paths_skipped(self):
        """高频同步路由不产生审计噪音。"""
        self.client.post("/api/monitor/sids", json={"sids": ["x"], "rev": 5})
        self.client.post("/api/prefs", json={"prefs": {"theme": "dark"}, "rev": 5})
        self.assertEqual(self._actions(), [])

    def test_04_get_not_audited(self):
        """GET 请求（含高频轮询 /api/list）不写审计。"""
        r = self.client.get("/api/prefs")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self._actions(), [])

    def test_05_remote_host_attribution(self):
        """/remote/<host>/ 代理写操作审计归属到对应主机（即使目标 404 也记录）。"""
        r = self.client.post("/remote/hostB/api/whatever")
        self.assertEqual(r.status_code, 404)
        acts = self._actions()
        self.assertIn("http.post", acts)
        row = next(x for x in _rows(self.appmain) if x["action"] == "http.post")
        self.assertEqual(row["host"], "hostB")
        self.assertIn("/remote/hostB/api/whatever", row["detail"])

    def test_06_audit_clear_skipped(self):
        """DELETE /api/audit 自身跳过（避免审计通道噪音）；默认需二次审批。"""
        r = self.client.delete("/api/audit")
        self.assertEqual(r.status_code, 428, r.text)
        self.assertEqual(self._actions(), [])
        req = self.client.post("/api/approval/request",
                               json={"action": "audit.clear", "target": "审计日志"})
        self.assertEqual(req.status_code, 200, req.text)
        code = req.json()
        self.assertTrue(code.get("required"), code)
        # 签发审批码本身要留审计；随后带审批码清空审计日志，自身仍不产生 http.delete 噪音。
        self.assertIn("approval.issue", self._actions())
        r = self.client.delete("/api/audit", headers={
            "X-Approval-Id": code["id"], "X-Approval-Code": code["code"]})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self._actions(), [])

    def test_07_failed_write_still_audited(self):
        """写失败（如缺 JSON body 导致 500）同样留痕，便于追溯尝试。"""
        with TestClient(self.appmain.app, raise_server_exceptions=False) as c:
            r = c.post("/api/tags/sid-x")
        self.assertGreaterEqual(r.status_code, 400)
        self.assertIn("http.post", self._actions())

    def test_08_middleware_registered_on_both_mains(self):
        """鉴权 + 审计 + 限流 + 请求体上限 + 安全头五个中间件都必须注册。

        这里按类名断言而不是只数个数——数量断言在增删中间件时只会报
        「5 != 4」，看不出少了谁。
        """
        names = {getattr(m, "cls", None).__name__
                 for m in self.appmain.app.user_middleware}
        for expected in ("ApiKeyGuardMiddleware", "AuditWriteMiddleware",
                         "RateLimitMiddleware", "RequestBodyLimitMiddleware",
                         "SecurityHeadersMiddleware"):
            self.assertIn(expected, names, f"缺少中间件 {expected}，实际 {sorted(names)}")

    @unittest.skipIf(TestClient is None, "缺少 fastapi/httpx")
    def test_09_security_headers_on_all_responses(self):
        """安全响应头覆盖正常页、404 与中间件直接生成的响应；HTML 注入点不受影响。"""
        with TestClient(self.appmain.app, raise_server_exceptions=False) as c:
            for resp in (c.get("/"), c.get("/nonexistent-xyz")):
                self.assertEqual(resp.headers.get("x-frame-options"), "SAMEORIGIN")
                self.assertEqual(resp.headers.get("x-content-type-options"), "nosniff")
                self.assertEqual(resp.headers.get("referrer-policy"),
                                 "strict-origin-when-cross-origin")
                self.assertEqual(resp.headers.get("permissions-policy"),
                                 "camera=(), microphone=(), geolocation=()")
                csp = resp.headers.get("content-security-policy", "")
                self.assertIn("default-src 'self'", csp)
                self.assertIn("script-src 'self' 'unsafe-inline'", csp)
                self.assertIn("frame-ancestors 'self'", csp)
                self.assertIn("object-src 'none'", csp)
        # DevTools 同屏页是面板自有页面，仍可正常返回（同源 iframe 不被
        # SAMEORIGIN 拦），且应下发与首页一致的 CSP；只有代理的原生 DevTools
        # frontend（/<port>/devtools/...）因依赖 inline/eval 才豁免 CSP。
        with TestClient(self.appmain.app, raise_server_exceptions=False) as c:
            resp = c.get("/devtools")
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.headers.get("x-frame-options"), "SAMEORIGIN")
            self.assertIn("default-src 'self'", resp.headers.get("content-security-policy", ""))
            # 端口/远端代理页面（noVNC / 原生 DevTools 透传容器页面）不注入 CSP。
            for p in ("/7901/vnc_lite.html", "/remote/h1/7901/vnc.html",
                      "/9222/devtools/inspector.html"):
                self.assertTrue(self.appmain.SecurityHeadersMiddleware._csp_exempt(p), p)
            for p in ("/", "/share", "/cast", "/api/list", "/static/panel.css"):
                self.assertFalse(self.appmain.SecurityHeadersMiddleware._csp_exempt(p), p)


if __name__ == "__main__":
    unittest.main()
