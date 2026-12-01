"""DevTools 静态资源代理的真实 ASGI 集成测试。

与 test_dt_cache.py（源码契约）不同：这里用 FastAPI TestClient **真实执行**
cdp_devtools_http 路由，只 mock 掉 Docker 实例解析与容器回源网络，其余
（缓存读写、注入、预压缩、ETag/304、变体、activate）全部走真实代码路径。

覆盖用户报告的三种慢场景：首次打开 / 每次打开 / 切语言。
运行：python -m unittest test_dt_e2e -v
"""

import gzip
import os
import sys
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

ROOT = os.path.dirname(os.path.abspath(__file__))
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="dt-e2e-"))
os.environ.pop("API_KEY", None)
sys.path.insert(0, ROOT)
# 与 test_dt_cache 一致：顶层导入 app 目录，保证 main / devtools_core 只有一份实例。
sys.path.insert(0, os.path.join(ROOT, "app"))

try:
    from fastapi.testclient import TestClient
    HAS_CLIENT = True
except Exception:
    HAS_CLIENT = False

# 屏蔽 Docker 依赖与后台线程
_real_thread = threading.Thread
threading.Thread = lambda *a, **kw: SimpleNamespace(start=lambda: None)
try:
    with mock.patch("docker.from_env", return_value=mock.MagicMock()):
        import main
        import devtools_core as _dcore
finally:
    threading.Thread = _real_thread

# 一份带 CSP / title 的 inspector.html，模拟真实回源字节
HTML_RAW = (
    '<html><head><meta http-equiv="Content-Security-Policy" content="default-src ws://127.0.0.1">'
    "<title>DevTools</title></head><body>ok</body></html>"
).encode()
JS_RAW = (b'var sdk = "hello";\n' * 300)  # ~5KB，走 gzip


@unittest.skipUnless(HAS_CLIENT, "需要 fastapi.testclient + httpx")
class DevToolsE2ETests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(main.app)
        cls.port = 9223
        cls.cid = "cid-e2e"

    def setUp(self):
        with main._dt_asset_lock:
            main._dt_asset_cache.clear()
        # 真实路由依赖 instance_by_port / container_ip_by_id，mock 成固定实例
        self.item = {"sid": "sid-e2e", "container_id": self.cid, "debug_port": self.port}
        self.patches = [
            mock.patch.object(main, "instance_by_port", return_value=self.item),
            mock.patch.object(main, "container_ip_by_id", return_value="10.0.0.9"),
        ]
        for p in self.patches:
            p.start()
        # 回源字节表：key=rest
        self.origin = {
            "inspector.html": (HTML_RAW, "text/html; charset=utf-8"),
            "core/sdk/sdk.js": (JS_RAW, "text/javascript; charset=utf-8"),
        }

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()

    def mock_urlopen(self, counts=None):
        """mock urllib.request.urlopen 作为容器回源。"""
        def fake(req, timeout=None):
            url = req.full_url
            rest = url.split("/devtools/", 1)[1].split("?", 1)[0]
            if counts is not None:
                counts.append(rest)
            data, ctype = self.origin[rest]
            resp = mock.MagicMock()
            resp.__enter__ = mock.Mock(return_value=resp)
            resp.__exit__ = mock.Mock(return_value=False)
            resp.read = mock.Mock(return_value=data)
            resp.headers.get = mock.Mock(side_effect=lambda k, d=None: ctype if k == "Content-Type" else d)
            return resp
        return fake

    def url(self, rest, **params):
        q = "&".join(f"{k}={v}" for k, v in params.items())
        return f"/{self.port}/devtools/{rest}" + ("?" + q if q else "")

    # ---- 场景1：首次打开 → 回源 → 缓存写入 ----
    def test_first_load_fetches_origin_and_caches(self):
        counts = []
        with mock.patch("urllib.request.urlopen", side_effect=self.mock_urlopen(counts)), \
                mock.patch.object(main, "cdp_http", return_value=None):
            r = self.client.get(self.url("core/sdk/sdk.js"))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(counts, ["core/sdk/sdk.js"])  # 回源一次
        # 缓存已写入：预压缩 + etag
        entry = main._dt_asset_get(self.port, self.cid, "core/sdk/sdk.js", ())
        self.assertIsNotNone(entry)
        self.assertIsNotNone(entry[1], "首次回源时就应预压缩")
        self.assertEqual(gzip.decompress(entry[1]), entry[0])
        # 响应头齐全
        self.assertIn("etag", r.headers)
        self.assertIn("immutable", r.headers["cache-control"])

    # ---- 场景2：每次打开 → 缓存命中零回源、零CPU ----
    def test_second_load_no_origin_no_recompress(self):
        counts = []
        with mock.patch("urllib.request.urlopen", side_effect=self.mock_urlopen(counts)), \
                mock.patch.object(main, "cdp_http", return_value=None):
            self.client.get(self.url("core/sdk/sdk.js"))  # 首次填充
            counts.clear()
            with mock.patch.object(main.gzip, "compress", side_effect=AssertionError("命中路径不该压缩")):
                r2 = self.client.get(self.url("core/sdk/sdk.js"))
        self.assertEqual(counts, [], "命中缓存后不得回源")
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.content, JS_RAW)

    # ---- gzip 协商：带 accept-encoding 走压缩字节 ----
    def test_gzip_negotiation(self):
        with mock.patch("urllib.request.urlopen", side_effect=self.mock_urlopen()), \
                mock.patch.object(main, "cdp_http", return_value=None):
            r = self.client.get(self.url("core/sdk/sdk.js"), headers={"Accept-Encoding": "gzip"})
        self.assertEqual(r.headers.get("content-encoding"), "gzip")
        self.assertEqual(r.content, JS_RAW)  # TestClient 自动解压
        # 不支持 gzip 的客户端拿原始字节
        with mock.patch("urllib.request.urlopen", side_effect=self.mock_urlopen()):
            r2 = self.client.get(self.url("core/sdk/sdk.js"), headers={"Accept-Encoding": "identity"})
        self.assertNotIn("content-encoding", r2.headers)
        self.assertEqual(r2.content, JS_RAW)

    # ---- 304 协商缓存 ----
    def test_304_on_if_none_match(self):
        with mock.patch("urllib.request.urlopen", side_effect=self.mock_urlopen()), \
                mock.patch.object(main, "cdp_http", return_value=None):
            first = self.client.get(self.url("core/sdk/sdk.js"))
            etag = first.headers["etag"]
            second = self.client.get(self.url("core/sdk/sdk.js"), headers={"If-None-Match": etag})
        self.assertEqual(second.status_code, 304)
        self.assertEqual(second.content, b"")

    # ---- 场景3：切语言/变体 → HTML bare 注入不同且各走各的缓存 ----
    def test_html_bare_variants(self):
        counts = []
        with mock.patch("urllib.request.urlopen", side_effect=self.mock_urlopen(counts)), \
                mock.patch.object(main, "cdp_http", return_value=None):
            bare = self.client.get(self.url("inspector.html", cdmp_bare=1, cdmp_lang="zh"))
            full = self.client.get(self.url("inspector.html", cdmp_bare=0, cdmp_lang="en"))
        self.assertIn(b"__cdmpLang", bare.content)
        self.assertNotIn(b"__cdmpTabbar", bare.content)   # 同屏页纯净
        self.assertIn(b"__cdmpTabbar", full.content)      # 直链带标签栏
        self.assertNotIn("Content-Security-Policy", bare.content.decode())  # CSP 已移除
        self.assertEqual(counts, ["inspector.html", "inspector.html"])  # 两个变体各回源一次

    def test_header_scroll_css_in_real_route(self):
        # 标头横向滚动 CSS 经真实 ASGI 路由注入到 inspector.html（两种变体都有）
        counts = []
        with mock.patch("urllib.request.urlopen", side_effect=self.mock_urlopen(counts)), \
                mock.patch.object(main, "cdp_http", return_value=None):
            bare = self.client.get(self.url("inspector.html", cdmp_bare=1))
            full = self.client.get(self.url("inspector.html", cdmp_bare=0))
        for resp in (bare, full):
            self.assertEqual(resp.status_code, 200)
            self.assertIn(b"__cdmpHeaderScroll", resp.content)
            self.assertIn(b"white-space:nowrap!important", resp.content)
            self.assertIn(b"<style", resp.content)

    def test_ws_watch_in_real_route(self):
        # WS 状态上报脚本经真实 ASGI 路由注入（两种变体都有），供父页面自动重连
        counts = []
        with mock.patch("urllib.request.urlopen", side_effect=self.mock_urlopen(counts)), \
                mock.patch.object(main, "cdp_http", return_value=None):
            bare = self.client.get(self.url("inspector.html", cdmp_bare=1))
            full = self.client.get(self.url("inspector.html", cdmp_bare=0))
        for resp in (bare, full):
            self.assertEqual(resp.status_code, 200)
            self.assertIn(b"__cdmpWsWatch", resp.content)
            self.assertIn(b"visibilitychange", resp.content)

    def test_lang_swap_reuses_same_html_variant(self):
        # cdmp_lang 变化不改注入字节，仍命中同一个 (bare,) 缓存，零回源
        counts = []
        with mock.patch("urllib.request.urlopen", side_effect=self.mock_urlopen(counts)), \
                mock.patch.object(main, "cdp_http", return_value=None):
            self.client.get(self.url("inspector.html", cdmp_bare=1, cdmp_lang="zh"))
            counts.clear()
            self.client.get(self.url("inspector.html", cdmp_bare=1, cdmp_lang="en"))
        self.assertEqual(counts, [], "切语言应命中同一 HTML 变体缓存")

    # ---- activate 副作用：缓存命中也执行（防后台冻结标签）----
    def test_activate_runs_even_on_cache_hit(self):
        tid = "F70B1D494EC44B54ED3D923605E8D771"
        ws = f"10.0.0.9/9223/devtools/page/{tid}"
        with mock.patch("urllib.request.urlopen", side_effect=self.mock_urlopen()), \
                mock.patch.object(main, "cdp_http", return_value=None) as act:
            self.client.get(self.url("inspector.html", cdmp_bare=1, ws=ws))  # 首次
            self.client.get(self.url("inspector.html", cdmp_bare=1, ws=ws))  # 命中
        self.assertEqual(act.call_count, 2, "activate 必须在首次和命中时都执行")

    # ---- 并发：真实事件循环不退化串行 ----
    def test_concurrent_hits_no_blocking(self):
        import time
        # 先填充缓存
        with mock.patch("urllib.request.urlopen", side_effect=self.mock_urlopen()), \
                mock.patch.object(main, "cdp_http", return_value=None):
            self.client.get(self.url("core/sdk/sdk.js"))
        # 并发命中（gzip 已被预压缩，事件循环不该被 CPU 阻塞）
        t0 = time.perf_counter()
        with mock.patch.object(main.gzip, "compress", side_effect=AssertionError("并发命中不该压缩")):
            for _ in range(50):
                self.client.get(self.url("core/sdk/sdk.js"))
        elapsed = time.perf_counter() - t0
        self.assertLess(elapsed, 3.0, f"50 次命中耗时 {elapsed:.2f}s，疑似阻塞")

    # ---- 预热整棵依赖树：真实 BFS 发现 + 全缓存 ----
    def test_prewarm_discovers_full_tree(self):
        # 构造 4 层依赖：entry -> a -> b -> c，验证传递发现
        graph = {
            "entrypoints/inspector/inspector.js": b'import"../app/devtools_app.js";',
            "entrypoints/app/devtools_app.js": b'import"../../core/sdk/sdk.js";import"../../ui/legacy.js";',
            "core/sdk/sdk.js": b'import"../deep/x.js";',
            "ui/legacy.js": b"var u=1;",
            "core/deep/x.js": b"var x=1;",
        }
        def fetch(ip, rest):
            if rest in graph:
                return graph[rest], "text/javascript"
            return None
        with mock.patch.object(_dcore, "DT_PRECORE", ("entrypoints/inspector/inspector.js",)), \
                mock.patch.object(_dcore, "_dt_fetch", side_effect=fetch):
            n = main._dt_discover(self.port, self.cid, "10.0.0.9", bare=True)
        self.assertEqual(n, len(graph))
        for rest in graph:
            self.assertIsNotNone(main._dt_asset_get(self.port, self.cid, rest, ()), rest)

    # ---- 404/502 边界 ----
    def test_missing_instance_404(self):
        with mock.patch.object(main, "instance_by_port", return_value=None):
            r = self.client.get(self.url("core/sdk/sdk.js"))
        self.assertEqual(r.status_code, 404)


if __name__ == "__main__":
    unittest.main(verbosity=2)
