"""DevTools 静态资源缓存 / 预压缩 / ETag / 依赖图预热 的契约测试。

运行：python -m unittest test_dt_cache -v
这些测试只读 main.py 源码 + 直接调用纯函数，不连 Docker、不连真实浏览器，
因此在任何环境都能稳定跑；行为正确性由源码契约 + 函数级断言共同锁定。

v2 重构要点（本测试锁定）：
  - 缓存 value = (final, gz, ctype, etag)，命中直接返回预压缩字节，零 CPU。
  - HTML 按 (bare,) 变体缓存；静态资源 variant=()。
  - gzip / 注入 / sha256 全部在 _dt_prepare（工作线程）完成，不在请求路径。
  - 预热改 BFS 递归发现整棵依赖树（_IMPORT_RE + posixpath 归一）。
"""

import os
import gzip
import sys
import tempfile
import unittest
from test_support import read_main_source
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
        import devtools_core
        cls._core = devtools_core
        cls.src = read_main_source()

    def setUp(self):
        with self._core._dt_asset_lock:
            self._core._dt_asset_cache.clear()

    # ---- 1. 缓存键：容器隔离 + 变体隔离 ----
    def test_cache_key_binds_container_id(self):
        self.assertNotEqual(
            self._core._dt_asset_key(9223, "cid-A", "shell.js", ()),
            self._core._dt_asset_key(9223, "cid-B", "shell.js", ()),
            "实例重建后同端口不同容器必须视为不同缓存，避免旧内核资源串味",
        )

    def test_cache_key_binds_variant(self):
        # HTML 的 cdmp_bare 0/1 注入字节不同，必须分键存储。
        self.assertNotEqual(
            self._core._dt_asset_key(9223, "c", "inspector.html", (True,)),
            self._core._dt_asset_key(9223, "c", "inspector.html", (False,)),
        )

    def test_cache_get_put(self):
        self.assertIsNone(self._core._dt_asset_get(9223, "cid-A", "shell.js", ()))
        entry = (b"final", b"gz", "text/javascript", '"etag1"')
        self._core._dt_asset_put(9223, "cid-A", "shell.js", (), entry)
        self.assertEqual(self._core._dt_asset_get(9223, "cid-A", "shell.js", ()), entry)

    def test_cache_lru_evicts_oldest(self):
        old_max = self._core.DT_ASSET_CACHE_MAX
        self._core.DT_ASSET_CACHE_MAX = 2
        try:
            self._core._dt_asset_put(9223, "c", "a.js", (), (b"a", None, "t", "e1"))
            self._core._dt_asset_put(9223, "c", "b.js", (), (b"b", None, "t", "e2"))
            self._core._dt_asset_get(9223, "c", "a.js", ())  # a 变最近使用
            self._core._dt_asset_put(9223, "c", "c.js", (), (b"c", None, "t", "e3"))  # 淘汰 b
            self.assertIsNone(self._core._dt_asset_get(9223, "c", "b.js", ()))
            self.assertIsNotNone(self._core._dt_asset_get(9223, "c", "a.js", ()))
            self.assertIsNotNone(self._core._dt_asset_get(9223, "c", "c.js", ()))
        finally:
            self._core.DT_ASSET_CACHE_MAX = old_max

    def test_etag_is_stable_and_quoted(self):
        e1 = self._core._dt_asset_etag(b"hello")
        e2 = self._core._dt_asset_etag(b"hello")
        self.assertEqual(e1, e2)
        self.assertTrue(e1.startswith('"') and e1.endswith('"'))
        self.assertNotEqual(e1, self._core._dt_asset_etag(b"world"))

    # ---- 2. _dt_prepare：注入 + 预压缩 + ETag 一次完成 ----
    def test_prepare_precompresses_large_js(self):
        raw = b"var x = 1;\n" * 200  # > 512 字节
        final, gz, ctype, etag = self._core._dt_prepare(raw, "text/javascript", "app.js", False)
        self.assertEqual(final, raw)
        self.assertIsNotNone(gz, "大 JS 必须在prepare阶段就预压缩")
        self.assertEqual(gzip.decompress(gz), raw)
        self.assertEqual(etag, self._core._dt_asset_etag(final))

    def test_prepare_skips_gzip_for_small(self):
        final, gz, _, _ = self._core._dt_prepare(b"x", "text/javascript", "a.js", False)
        self.assertIsNone(gz, "小文件不值得压缩")

    def test_prepare_html_injects_lang_and_bare_variant(self):
        raw = b"<html><head><title>T</title></head><body>x</body></html>"
        bare_final, _, _, _ = self._core._dt_prepare(raw, "text/html", "inspector.html", True)
        full_final, _, _, _ = self._core._dt_prepare(raw, "text/html", "inspector.html", False)
        self.assertIn(b"__cdmpLang", bare_final)      # 语言脚本两种变体都注入
        self.assertIn(b"__cdmpTabbar", full_final)    # 非 bare 注入标签栏
        self.assertNotIn(b"__cdmpTabbar", bare_final) # bare 不注入标签栏
        self.assertNotEqual(bare_final, full_final)

    def test_prepare_html_etag_matches_final(self):
        raw = b"<html><title>T</title></html>"
        final, _, ctype, etag = self._core._dt_prepare(raw, "text/html", "inspector.html", True)
        self.assertEqual(etag, self._core._dt_asset_etag(final))
        self.assertIn("html", ctype)

    # ---- 2b. 标头页长值横向滚动注入 ----
    def test_header_scroll_injected_into_inspector(self):
        raw = b"<html><head><title>T</title></head><body>x</body></html>"
        final, _, _, _ = self._core._dt_prepare(raw, "text/html", "inspector.html", True)
        self.assertIn(b"__cdmpHeaderScroll", final)
        self.assertIn(b"white-space:nowrap!important", final)
        self.assertIn(b"<style", final)

    def test_header_scroll_not_injected_into_non_inspector_html(self):
        raw = b"<html><title>T</title></html>"
        final, _, _, _ = self._core._dt_prepare(raw, "text/html", "other.html", True)
        self.assertNotIn(b"__cdmpHeaderScroll", final)

    def test_header_scroll_is_idempotent(self):
        h = "<html><title>T</title></html>"
        once = self.m.inject_devtools_headers_scroll(h)
        twice = self.m.inject_devtools_headers_scroll(once)
        self.assertEqual(once, twice)
        self.assertEqual(once.count("__cdmpHeaderScroll\">"), 1)

    def test_header_scroll_targets_header_value_not_payload(self):
        css = self.m.DEVTOOLS_HEADER_SCROLL_CSS
        self.assertIn(".header-value", css)
        self.assertIn(".header-name", css)
        self.assertIn(".row", css)
        self.assertNotIn(".payload-value", css)  # 不改载荷页，避免误伤

    def test_header_scroll_can_be_disabled(self):
        h = "<html><title>T</title></html>"
        # 注入函数已拆到 devtools_core，开关要从函数所在模块读取。
        import devtools_core
        old = devtools_core.DT_HEADER_SCROLL_ENABLED
        try:
            devtools_core.DT_HEADER_SCROLL_ENABLED = False
            self.assertEqual(self.m.inject_devtools_headers_scroll(h), h)
        finally:
            devtools_core.DT_HEADER_SCROLL_ENABLED = old

    # ---- 2c. CDP 事件回放缓存 + WS 状态上报 ----
    def test_event_replay_method_whitelist(self):
        import json as _json
        m = self.m
        import devtools_core as _core
        import devtools_core as _core
        self.assertTrue(_core._dt_event_is_replayable(_json.dumps({"method": "Network.requestWillBeSent"})))
        self.assertTrue(_core._dt_event_is_replayable(_json.dumps({"method": "Runtime.consoleAPICalled"})))
        self.assertTrue(_core._dt_event_is_replayable(_json.dumps({"method": "Log.entryAdded"})))
        self.assertFalse(_core._dt_event_is_replayable(_json.dumps({"method": "Page.frameNavigated"})))
        self.assertFalse(_core._dt_event_is_replayable(_json.dumps({"id": 5, "result": {}})))
        self.assertFalse(_core._dt_event_is_replayable("not json"))

    def test_event_cache_put_replay_clear(self):
        import json as _json
        m = self.m
        import devtools_core as _core
        import devtools_core as _core
        k = _core._dt_event_key(9223, "A" * 32)
        _core._dt_event_clear(k)
        for i in range(5):
            _core._dt_event_put(k, _json.dumps({"method": "Network.requestWillBeSent", "params": {"n": i}}))
        self.assertEqual(len(_core._dt_event_replay(k)), 5)
        _core._dt_event_clear(k)
        self.assertEqual(len(_core._dt_event_replay(k)), 0)

    def test_event_cache_bounded(self):
        import json as _json
        m = self.m
        import devtools_core as _core
        import devtools_core as _core
        k = _core._dt_event_key(9224, "B" * 32)
        _core._dt_event_clear(k)
        old_max = _core.DT_EVENT_CACHE_MAX
        try:
            _core.DT_EVENT_CACHE_MAX = 3
            for i in range(10):
                _core._dt_event_put(k, _json.dumps({"method": "Network.responseReceived", "params": {"n": i}}))
            replay = _core._dt_event_replay(k)
            self.assertEqual(len(replay), 3)
            self.assertIn('"n": 9', replay[-1])  # 保留最新的
        finally:
            _core.DT_EVENT_CACHE_MAX = old_max
            _core._dt_event_clear(k)

    def test_ws_watch_injected_into_inspector(self):
        raw = b"<html><head><title>T</title></head><body>x</body></html>"
        final, _, _, _ = self._core._dt_prepare(raw, "text/html", "inspector.html", True)
        self.assertIn(b"__cdmpWsWatch", final)
        self.assertIn(b"visibilitychange", final)
        self.assertIn(b"readyState", final)

    def test_heartbeat_and_replay_hooks_in_source(self):
        src = self.src
        self.assertIn("websocket.ping", src)              # 心跳帧
        self.assertIn("DT_WS_HEARTBEAT_ENABLED", src)     # 心跳开关
        self.assertIn("replay_cached", src)               # 补发逻辑
        self.assertIn('cmd.get("method") == "Network.enable"', src)  # 补发触发点

    def test_header_scroll_is_pure_css_no_dom_hook(self):
        # 纯样式覆盖：不注入 <script>、不 hook DOM，与废弃的自研增强面板划界
        h = "<html><title>T</title></html>"
        snippet = self.m.DEVTOOLS_HEADER_SCROLL_SNIPPET
        self.assertIn("<style", snippet)
        self.assertNotIn("<script", snippet)
        self.assertNotIn("attachShadow", snippet)

    # ---- 3. 依赖图递归发现与预热 ----
    def test_import_regex_matches_es_modules(self):
        pat = self._core._IMPORT_RE
        self.assertEqual(pat.search('import"../devtools_app/devtools_app.js"').group(1),
                         "../devtools_app/devtools_app.js")
        self.assertIsNotNone(pat.search('import*as t from"../../core/root/root.js"'))
        self.assertIsNotNone(pat.search('import("../../panels/elements/elements.js")'))

    def test_prewarm_bfs_discovers_transitive_deps(self):
        # 构造一个三级依赖链：a.js -> b.js -> c.css，验证 BFS 递归入队。
        modules = {
            "entry.js": (b'import"./sub/b.js";', "text/javascript"),
            "sub/b.js": (b'import"../c.css";', "text/javascript"),
            "c.css": (b"body{}", "text/css"),
        }
        def fake_fetch(ip, rest):
            return modules.get(rest)
        with mock.patch.object(self._core, "DT_PRECORE", ("entry.js",)), \
                mock.patch.object(self._core, "_dt_fetch", side_effect=fake_fetch):
            n = self._core._dt_discover(9223, "cid-A", "127.0.0.1", bare=True)
        for rest in ("entry.js", "sub/b.js", "c.css"):
            self.assertIsNotNone(self._core._dt_asset_get(9223, "cid-A", rest, ()), rest)
        self.assertEqual(n, 3)

    def test_prewarm_swallows_fetch_errors(self):
        with mock.patch.object(self._core, "DT_PRECORE", ("bad.js",)), \
                mock.patch.object(self._core, "_dt_fetch", return_value=None):
            n = self._core._dt_discover(9223, "c", "127.0.0.1", bare=True)
        self.assertEqual(n, 0)
        self.assertIsNone(self._core._dt_asset_get(9223, "c", "bad.js", ()))

    def test_prewarm_writes_precompressed_entry(self):
        modules = {"inspector.html": (b"<html><title>T</title></html>", "text/html")}
        with mock.patch.object(self._core, "DT_PRECORE", ("inspector.html",)), \
                mock.patch.object(self._core, "_dt_fetch", side_effect=lambda ip, r: modules.get(r)):
            self._core._dt_discover(9223, "cid-A", "127.0.0.1", bare=True)
        entry = self._core._dt_asset_get(9223, "cid-A", "inspector.html", (True,))
        self.assertIsNotNone(entry)
        self.assertIn(b"__cdmpLang", entry[0])

    # ---- 4. 代理层契约：命中零 CPU / 预压缩直返 / 304 ----
    def test_proxy_checks_cache_before_fetch(self):
        self.assertIn("cached = _dt_asset_get(port, cid, rest, variant)", self.src)
        self.assertIn("if cached is None:", self.src)

    def test_proxy_returns_precompressed_bytes_on_hit(self):
        # 命中路径只允许选择字节，不得出现 gzip.compress / sha256 调用。
        proxy = self.src.split("async def cdp_devtools_http", 1)[1].split("@app.websocket", 1)[0]
        self.assertIn("final, gz, ctype, etag = cached", proxy)
        self.assertIn("body = gz if (gz and \"gzip\" in accept) else final", proxy)
        self.assertNotIn("gzip.compress(", proxy, "命中路径不得再压缩")
        self.assertNotIn("hashlib.sha256(", proxy, "命中路径不得再算 ETag")

    def test_proxy_adds_cache_headers(self):
        self.assertIn('"Cache-Control": "public, max-age=86400, immutable"', self.src)
        self.assertIn('"Vary": "Accept-Encoding"', self.src)

    def test_proxy_returns_304_on_etag_match(self):
        proxy = self.src.split("async def cdp_devtools_http", 1)[1].split("@app.websocket", 1)[0]
        self.assertIn('request.headers.get("if-none-match") == etag', proxy)
        self.assertIn("status_code=304", proxy)

    def test_html_not_browser_cached_but_served_from_memory(self):
        proxy = self.src.split("async def cdp_devtools_http", 1)[1].split("@app.websocket", 1)[0]
        # HTML no-store（activate 副作用每次触达后端），但字节来自缓存。
        self.assertIn('"Cache-Control": "no-store"', proxy)
        self.assertIn("content=final", proxy)

    def test_injection_and_gzip_off_event_loop(self):
        proxy = self.src.split("async def cdp_devtools_http", 1)[1].split("@app.websocket", 1)[0]
        self.assertIn("entry = await run_in_threadpool(_dt_prepare, raw, ctype, rest, bare)", proxy)

    def test_activate_side_effect_not_cached(self):
        proxy = self.src.split("async def cdp_devtools_http", 1)[1].split("@app.websocket", 1)[0]
        # activate 在缓存查找之前，保证命中缓存时也执行。
        act_pos = proxy.find("/json/activate/")
        cache_pos = proxy.find("cached = _dt_asset_get")
        self.assertGreater(cache_pos, act_pos, "activate 必须在缓存查找前，避免被缓存跳过")

    # ---- 5. devtools_page 打开时触发预热 ----
    def test_devtools_page_triggers_prewarm(self):
        devtools_route = self.src.split("async def devtools_page", 1)[1].split("@app.", 1)[0]
        self.assertIn("INSTANCES.get(sid)", devtools_route)
        # 本地运行时加入后，CDP IP 统一经 container_ip_for_sid 分派（docker 走容器、
        # local 走回环 IP），它内部仍会调用 container_ip_by_id(cid)，行为对 Docker 不变。
        self.assertIn("container_ip_for_sid(sid, item)", devtools_route)
        # 预热任务必须保存强引用：asyncio 只持弱引用，任务跑完前被 GC 回收会让
        # 预热静默失效（并偶发 "Task was destroyed but it is pending"）。
        self.assertIn("asyncio.create_task(_prewarm_quiet(port, cid, ip))", devtools_route)
        self.assertIn("_PREWARM_TASKS.add(task)", devtools_route)
        prewarm_fn = self.src.split("async def _prewarm_quiet", 1)[1].split("@app.", 1)[0]
        self.assertIn("run_in_threadpool(_dt_prewarm, port, cid, ip)", prewarm_fn)


if __name__ == "__main__":
    unittest.main(verbosity=2)
