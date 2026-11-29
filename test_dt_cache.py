"""DevTools 静态资源缓存 / gzip / ETag / 预热 的契约测试。

运行：python -m unittest test_dt_cache -v
这些测试只读 main.py 源码 + 直接调用纯函数，不连 Docker、不连真实浏览器，
因此在任何环境都能稳定跑；行为正确性由源码契约 + 函数级断言共同锁定。
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="cdp-dtcache-test-"))
os.environ.pop("API_KEY", None)
sys.path.insert(0, str(ROOT / "app"))


class DevToolsCacheContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with mock.patch("docker.from_env", return_value=mock.MagicMock()), \
                mock.patch("threading.Thread.start", lambda self: None):
            import main as appmain
        cls.m = appmain
        cls.src = (ROOT / "app" / "main.py").read_text(encoding="utf-8")

    def setUp(self):
        with self.m._dt_asset_lock:
            self.m._dt_asset_cache.clear()

    # ---- 1. 缓存键必须带容器 ID ----
    def test_cache_key_binds_container_id(self):
        self.assertNotEqual(
            self.m._dt_asset_key(9223, "cid-A", "shell.js"),
            self.m._dt_asset_key(9223, "cid-B", "shell.js"),
            "实例重建后同端口不同容器必须视为不同缓存，避免旧内核资源串味",
        )

    def test_cache_get_put(self):
        self.assertIsNone(self.m._dt_asset_get(9223, "cid-A", "shell.js"))
        self.m._dt_asset_put(9223, "cid-A", "shell.js", b"abc", "text/javascript", '"etag1"')
        got = self.m._dt_asset_get(9223, "cid-A", "shell.js")
        self.assertEqual(got[0], b"abc")
        self.assertEqual(got[1], "text/javascript")
        self.assertEqual(got[2], '"etag1"')

    def test_cache_lru_evicts_oldest(self):
        old_max = self.m.DT_ASSET_CACHE_MAX
        self.m.DT_ASSET_CACHE_MAX = 2
        try:
            self.m._dt_asset_put(9223, "c", "a.js", b"a", "t", "e1")
            self.m._dt_asset_put(9223, "c", "b.js", b"b", "t", "e2")
            self.m._dt_asset_get(9223, "c", "a.js")  # a 变最近使用
            self.m._dt_asset_put(9223, "c", "c.js", b"c", "t", "e3")  # 淘汰 b
            self.assertIsNone(self.m._dt_asset_get(9223, "c", "b.js"))
            self.assertIsNotNone(self.m._dt_asset_get(9223, "c", "a.js"))
            self.assertIsNotNone(self.m._dt_asset_get(9223, "c", "c.js"))
        finally:
            self.m.DT_ASSET_CACHE_MAX = old_max

    def test_etag_is_stable_and_quoted(self):
        e1 = self.m._dt_asset_etag(b"hello")
        e2 = self.m._dt_asset_etag(b"hello")
        self.assertEqual(e1, e2)
        self.assertTrue(e1.startswith('"') and e1.endswith('"'))
        self.assertNotEqual(e1, self.m._dt_asset_etag(b"world"))

    # ---- 2. 预热清单覆盖入口链与高频大模块 ----
    def test_prewarm_covers_entry_chain(self):
        core = set(self.m.DT_PRECORE)
        self.assertIn("inspector.html", core)
        self.assertIn("entrypoints/inspector/inspector.js", core)
        self.assertIn("entrypoints/devtools_app/devtools_app.js", core)
        self.assertIn("core/sdk/sdk.js", core)
        self.assertIn("panels/elements/elements.js", core)

    def test_prewarm_writes_cache_and_swallows_errors(self):
        def fake_fetch(ip, rest):
            if rest == "bad.js":
                return None
            return (b"data-" + rest.encode(), "text/javascript")
        with mock.patch.object(self.m, "_dt_fetch_one", side_effect=fake_fetch):
            self.m._dt_prewarm(9223, "cid-A", "127.0.0.1")
        for rest in self.m.DT_PRECORE:
            self.assertIsNotNone(self.m._dt_asset_get(9223, "cid-A", rest), rest)

    # ---- 3. 代理层契约：缓存 / gzip / ETag / 304 ----
    def test_proxy_checks_cache_before_fetch(self):
        self.assertIn("cached = _dt_asset_get(port, cid, rest)", self.src)
        self.assertIn("if cached is None:", self.src)
        self.assertIn("_dt_asset_put(port, cid, rest, raw, ctype, _dt_asset_etag(raw))", self.src)

    def test_proxy_adds_cache_headers(self):
        self.assertIn('"Cache-Control": "public, max-age=86400, immutable"', self.src)
        self.assertIn('"ETag": raw_etag', self.src)
        self.assertIn('"Vary": "Accept-Encoding"', self.src)

    def test_proxy_returns_304_on_etag_match(self):
        self.assertIn('request.headers.get("if-none-match") == raw_etag', self.src)
        self.assertIn("status_code=304", self.src)

    def test_proxy_gzips_large_text(self):
        self.assertIn("gzip.compress(raw, compresslevel=6)", self.src)
        self.assertIn('resp_headers["Content-Encoding"] = "gzip"', self.src)
        self.assertIn('"gzip" in accept', self.src)

    def test_html_not_browser_cached(self):
        # HTML 注入随 query 变化，必须 no-store，避免不同 cdmp_lang/cdmp_bare 串味。
        self.assertIn('"Cache-Control": "no-store"', self.src)

    def test_injection_uses_original_raw_from_cache(self):
        # 缓存命中后 raw 是注入前字节，注入仍每次现做。
        self.assertIn("raw, ctype, _ = cached", self.src)
        self.assertIn("text = relax_devtools_csp(text)", self.src)
        self.assertIn("text = inject_devtools_lang(text)", self.src)

    # ---- 4. devtools_page 打开时触发预热 ----
    def test_devtools_page_triggers_prewarm(self):
        devtools_route = self.src.split("async def devtools_page", 1)[1].split("@app.", 1)[0]
        self.assertIn("INSTANCES.get(sid)", devtools_route)
        self.assertIn("container_ip_by_id(cid)", devtools_route)
        self.assertIn("run_in_threadpool(_dt_prewarm, port, cid, ip)", devtools_route)
        self.assertIn("asyncio.create_task", devtools_route)


if __name__ == "__main__":
    unittest.main(verbosity=2)
