"""新增 DevTools 模式（A 低暴露抓包 + C 暴露度体检）的契约测试。

沿用既有隔离模式：导入 main 前 mock docker.from_env 与 Thread.start，
绝不触碰真实 Docker / 运行实例。测试只针对可观测行为，不依赖真实网络。

运行：python -m unittest test_quiet_mode -v
"""

import importlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent
DATA_TMP = tempfile.mkdtemp(prefix="cdp-quiet-test-")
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


APPMain = _import_main()


class QuietDomainContractTests(unittest.TestCase):
    """A-1：新增 network-quiet 域，原有四项一字不改。"""

    def test_network_quiet_only_enables_network(self):
        self.assertEqual(APPMain.INSPECT_DOMAINS["network-quiet"], ["Network.enable"])

    def test_original_domains_unchanged(self):
        d = APPMain.INSPECT_DOMAINS
        self.assertEqual(d["network"], ["Network.enable", "Runtime.enable"])
        self.assertEqual(d["console"], ["Runtime.enable", "Log.enable"])
        self.assertEqual(d["performance"], ["Performance.enable"])
        self.assertEqual(d["all"], [
            "Runtime.enable", "Log.enable", "Network.enable",
            "DOM.enable", "CSS.enable", "DOMDebugger.enable",
            "Debugger.enable", "Performance.enable", "HeapProfiler.enable",
            "DOMStorage.enable", "IndexedDB.enable", "ServiceWorker.enable",
            "Security.enable", "Page.enable",
        ])

    def test_quiet_domain_has_no_high_risk_enable(self):
        cmds = APPMain.INSPECT_DOMAINS["network-quiet"]
        for bad in ("Runtime.enable", "Log.enable", "Console.enable", "Debugger.enable"):
            self.assertNotIn(bad, cmds)

    def test_quiet_page_is_auth_exempt(self):
        self.assertTrue(APPMain.auth_exempt("/quiet", "GET"))


class ExposureRiskPureFunctionTests(unittest.TestCase):
    """C-1：风险判定纯函数的三档边界。"""

    def test_pure_network_is_low(self):
        self.assertEqual(APPMain.exposure_risk(["Network.enable"]), "low")

    def test_runtime_enable_is_high(self):
        self.assertEqual(APPMain.exposure_risk(["Network.enable", "Runtime.enable"]), "high")

    def test_log_enable_is_high(self):
        self.assertEqual(APPMain.exposure_risk(["Runtime.enable", "Log.enable"]), "high")

    def test_debugger_enable_is_high(self):
        self.assertEqual(APPMain.exposure_risk(["Debugger.enable"]), "high")

    def test_empty_is_medium(self):
        self.assertEqual(APPMain.exposure_risk([]), "medium")

    def test_mixed_unknown_is_medium(self):
        self.assertEqual(APPMain.exposure_risk(["Network.enable", "Page.enable"]), "medium")

    def test_signals_always_include_probe_disclaimer(self):
        sigs = APPMain.exposure_signals(["Network.enable"])
        self.assertTrue(any(s["name"] == "页面侧探针" and s["status"] == "info" for s in sigs))

    def test_signals_mark_runtime_as_warn(self):
        sigs = APPMain.exposure_signals(["Runtime.enable"])
        self.assertTrue(any(s["name"] == "Runtime.enable" and s["status"] == "warn" for s in sigs))

    def test_signals_mark_network_as_ok(self):
        sigs = APPMain.exposure_signals(["Network.enable"])
        self.assertTrue(any(s["name"] == "Network.enable" and s["status"] == "ok" for s in sigs))


@unittest.skipUnless(TestClient is not None, "需要 fastapi / httpx")
class ExposureEndpointTests(unittest.TestCase):
    """C-1：体检端点的返回契约与诚实约束。"""

    @classmethod
    def setUpClass(cls):
        cls.appmain = APPMain
        cls.client = TestClient(cls.appmain.app)

    def test_returns_all_modes(self):
        r = self.client.get("/api/devtools/exposure")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertIn("modes", body)
        self.assertIn("checked_at", body)
        self.assertIn("note", body)
        keys = [m["domain"] for m in body["modes"]]
        self.assertEqual(keys, list(self.appmain.INSPECT_DOMAINS.keys()))

    def test_quiet_mode_reported_low_and_no_runtime(self):
        body = self.client.get("/api/devtools/exposure").json()
        m = next(x for x in body["modes"] if x["domain"] == "network-quiet")
        self.assertEqual(m["risk"], "low")
        self.assertFalse(m["runtime_enabled"])
        self.assertTrue(m["network_enabled"])
        self.assertEqual(m["commands"], ["Network.enable"])

    def test_original_network_mode_reported_high(self):
        """原有 network 模式含 Runtime.enable，必须如实报 high，不许粉饰。"""
        body = self.client.get("/api/devtools/exposure").json()
        m = next(x for x in body["modes"] if x["domain"] == "network")
        self.assertEqual(m["risk"], "high")
        self.assertTrue(m["runtime_enabled"])

    def test_console_probe_is_n_a_and_disclaimer_present(self):
        body = self.client.get("/api/devtools/exposure").json()
        for m in body["modes"]:
            self.assertEqual(m["console_probe"], "n/a")
        self.assertTrue(any(s["name"] == "页面侧探针" for s in
                            next(x for x in body["modes"] if x["domain"] == "network-quiet")["signals"]))

    def test_domain_filter(self):
        body = self.client.get("/api/devtools/exposure?domain=network-quiet").json()
        self.assertEqual(len(body["modes"]), 1)
        self.assertEqual(body["modes"][0]["domain"], "network-quiet")

    def test_unknown_domain_is_400(self):
        r = self.client.get("/api/devtools/exposure?domain=nope")
        self.assertEqual(r.status_code, 400)

    def test_endpoint_is_read_only_no_audit_write(self):
        """体检是只读 GET，不应产生写操作审计。"""
        r = self.client.get("/api/devtools/exposure")
        self.assertEqual(r.status_code, 200)
        actions = [x.get("action") for x in self.appmain.store_load("audit", [])]
        self.assertNotIn("http.get", actions)

    def test_quiet_page_serves(self):
        r = self.client.get("/quiet")
        self.assertEqual(r.status_code, 200)
        self.assertIn("network-quiet", r.text)
        self.assertIn("/api/devtools/exposure", r.text)

    def test_original_devtools_page_unchanged_route(self):
        r = self.client.get("/devtools")
        self.assertEqual(r.status_code, 200)


class QuietPageStaticContractTests(unittest.TestCase):
    """新页面静态契约：只订阅 Network.* 事件、用共享层、不引入 Runtime 域。"""

    @classmethod
    def setUpClass(cls):
        cls.html = (ROOT / "app" / "templates" / "quiet.html").read_text(encoding="utf-8")

    def test_ws_uses_quiet_domain(self):
        self.assertIn("domain=network-quiet", self.html)

    def test_no_runtime_enable_in_page(self):
        self.assertNotIn("Runtime.enable", self.html)

    def test_uses_shared_layer(self):
        self.assertIn("/static/js/00-shared.js", self.html)
        # 页面用本地别名 `const SHARED = window.CDMP_SHARED;` 复用共享层，
        # 不自行重写鉴权/票据/请求/文案。断言匹配真实调用风格，逐方法核对。
        self.assertIn("window.CDMP_SHARED", self.html)
        for call in ("SHARED.keyQuery", "SHARED.authHeaders", "SHARED.esc",
                     "SHARED.requestJson", "SHARED.ticketValid", "SHARED.errText"):
            self.assertIn(call, self.html)
        # 不允许自己另起一套 fetch 鉴权：票据与 401 换票必须走共享层。
        self.assertNotIn("Authorization:", self.html)

    def test_handles_only_network_events(self):
        for m in ("Network.requestWillBeSent", "Network.responseReceived", "Network.loadingFailed"):
            self.assertIn(m, self.html)
        self.assertNotIn("Runtime.consoleAPICalled", self.html)

    def test_honest_disclaimer_present(self):
        self.assertIn("静态推断", self.html)
        self.assertIn("不是", self.html)

    def test_aria_live_on_status(self):
        self.assertIn('aria-live="polite"', self.html)

    def test_panel_entry_adds_quiet_without_touching_devtools(self):
        """主面板新增并列入口 openQuiet，原有 openDev 一字不动。"""
        tools = (ROOT / "app" / "static" / "js" / "05-tools.js").read_text(encoding="utf-8")
        boot = (ROOT / "app" / "static" / "js" / "06-boot.js").read_text(encoding="utf-8")
        self.assertIn('onclick="openQuiet()"', tools)
        self.assertIn('onclick="openDev()"', tools)
        self.assertIn("async function openQuiet()", boot)
        self.assertIn('"/quiet?sid="', boot)
        self.assertIn("async function openDev()", boot)
        self.assertIn('"/devtools?sid="', boot)
        # 新入口不复用 devResolveTid，避免改动 openDev 的全局状态语义。
        q = boot.split("async function openQuiet()")[1].split("function ")[0]
        self.assertNotIn("devResolveTid", q)


if __name__ == "__main__":
    unittest.main()
