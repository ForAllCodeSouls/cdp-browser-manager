"""第 22 轮：DevTools 与远程调试代理回归。

覆盖：持久化按 UTF-8 字节预算、独立临时文件与串行写盘、落盘失败回置脏标记、
请求骨架首帧跨重启恢复、恢复大小上限、预热依赖截断、远端 DevTools 免鉴权收紧、
远端代理剥离本机 key/ticket、WS 地址改写兼容转义斜杠、WS 收尾不阻塞事件循环、
WS 状态上报携带导航代次。
"""

import asyncio
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from starlette.requests import Request

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "app"))

import app.main as main  # noqa: E402
from app import devtools_core as core  # noqa: E402


def _req(query: str = "", path: str = "/remote/h1/api/list", host: str = "mgr.example.com"):
    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    scope = {
        "type": "http", "http_version": "1.1", "method": "GET",
        "scheme": "http", "path": path, "raw_path": path.encode(), "root_path": "",
        "query_string": query.encode(), "headers": [(b"host", host.encode())],
        "client": ("127.0.0.1", 1234), "server": ("127.0.0.1", 8000),
    }
    return Request(scope, receive)


class _PersistBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="cdp-r22-"))
        self._data = mock.patch.object(main, "DATA_DIR", self.tmp)
        self._data.start()
        self.addCleanup(self._data.stop)
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self._old_path = core._DT_PERSIST_PATH
        core._DT_PERSIST_PATH = None
        self.addCleanup(self._restore_path)
        core._dt_event_cache.clear()
        core._dt_body_cache.clear()
        core._dt_event_skeleton.clear()
        core._dt_persist_dirty[0] = False
        core._dt_persist_last[0] = 0.0
        f = core._dt_persist_path()
        if f.exists():
            f.unlink()

    def _restore_path(self):
        core._DT_PERSIST_PATH = self._old_path


class PersistBudgetTests(_PersistBase):
    def test_byte_budget_holds_for_multibyte_content(self):
        # 每帧中文为主：字符数远小于 UTF-8 字节数，按字符估算会撑破预算。
        key = (9223, "TID-CJK")
        for i in range(20):
            core._dt_event_put(key, json.dumps(
                {"method": "Network.dataReceived", "params": {"i": i, "t": "中文数据" * 12}},
                ensure_ascii=False))
        budget = 1500
        with mock.patch.object(core, "DT_CACHE_DISK_MAX", budget), \
                mock.patch.object(core, "DT_PERSIST_META_BUDGET", 0):
            self.assertTrue(core._dt_persist_flush_now())
        f = core._dt_persist_path()
        self.assertTrue(f.exists())
        self.assertLessEqual(f.stat().st_size, budget, "落盘文件字节数不得超过预算")

    def test_failed_flush_keeps_dirty_and_retries(self):
        key = (9223, "TID-RETRY")
        core._dt_event_put(key, json.dumps({"method": "Network.loadingFinished",
                                            "params": {"requestId": "r1"}}))
        self.assertTrue(core._dt_persist_dirty[0])
        with mock.patch.object(core, "DT_PERSIST_INTERVAL", 0), \
                mock.patch.object(core, "_dt_persist_flush_now", return_value=False):
            self.assertFalse(core._dt_persist_flush_if_due())
        self.assertTrue(core._dt_persist_dirty[0], "落盘失败后脏标记必须保留，等待下次重试")
        # 下一次轮询真实落盘成功，脏标记清零
        with mock.patch.object(core, "DT_PERSIST_INTERVAL", 0):
            self.assertTrue(core._dt_persist_flush_if_due())
        self.assertFalse(core._dt_persist_dirty[0])

    def test_concurrent_flush_uses_unique_tmp_and_leaves_none(self):
        key = (9223, "TID-CONC")
        for i in range(10):
            core._dt_event_put(key, json.dumps({"method": "Network.responseReceived",
                                                "params": {"requestId": f"r{i}"}}))
        seen_tmp = []
        real_replace = __import__("os").replace

        def rec_replace(src, dst):
            seen_tmp.append(Path(src).name)
            time.sleep(0.05)
            return real_replace(src, dst)

        barrier = threading.Barrier(2)
        errors = []

        def worker():
            try:
                barrier.wait(5)
                self.assertTrue(core._dt_persist_flush_now())
            except Exception as e:  # noqa: BLE001
                errors.append(e)

        with mock.patch.object(core.os, "replace", rec_replace):
            ts = [threading.Thread(target=worker) for _ in range(2)]
            for t in ts:
                t.start()
            for t in ts:
                t.join(10)
        self.assertEqual(errors, [])
        self.assertEqual(len(seen_tmp), 2)
        self.assertNotEqual(seen_tmp[0], seen_tmp[1], "并发刷盘必须使用互不相同的临时文件名")
        leftovers = list(self.tmp.glob("*.tmp"))
        self.assertEqual(leftovers, [], "落盘后不得残留 .tmp 文件")
        data = json.loads(core._dt_persist_path().read_text(encoding="utf-8"))
        self.assertIn("9223:TID-CONC", data.get("events", {}))


class PersistSkeletonTests(_PersistBase):
    def test_evicted_skeleton_restored_after_restart(self):
        key = (9223, "TID-SKEL")
        rw = lambda rid: json.dumps({  # noqa: E731
            "method": "Network.requestWillBeSent", "params": {"requestId": rid}})
        fin = lambda rid: json.dumps({  # noqa: E731
            "method": "Network.loadingFinished", "params": {"requestId": rid}})
        # 队列容量设为 2：rid-old 的首帧会被后续帧挤出队列，只剩骨架索引。
        with mock.patch.object(core, "DT_EVENT_CACHE_MAX", 2):
            core._dt_event_put(key, rw("rid-old"))
            core._dt_event_put(key, rw("rid-new"))
            core._dt_event_put(key, fin("rid-new"))
        self.assertNotIn(rw("rid-old"), list(core._dt_event_cache[key]))
        self.assertTrue(core._dt_persist_flush_now())
        raw = json.loads(core._dt_persist_path().read_text(encoding="utf-8"))
        skel_saved = raw.get("skeletons", {}).get(core._dt_persist_key(key), {})
        self.assertIn("rid-old", skel_saved, "已被挤出队列的请求骨架需要落盘")
        self.assertNotIn("rid-new", skel_saved, "仍在队列里的骨架不重复落盘")
        # 模拟重启
        core._dt_event_cache.clear()
        core._dt_event_skeleton.clear()
        self.assertGreaterEqual(core._dt_persist_restore(), 1)
        replay = core._dt_event_replay(key)
        self.assertIn(rw("rid-old"), replay, "重启后重连仍能看到旧请求的 requestWillBeSent")

    def test_restore_skips_oversized_file(self):
        key = (9223, "TID-BIG")
        core._dt_event_put(key, json.dumps({"method": "Network.loadingFinished",
                                            "params": {"requestId": "r1"}}))
        self.assertTrue(core._dt_persist_flush_now())
        core._dt_event_cache.clear()
        with mock.patch.object(core, "DT_RESTORE_MAX_BYTES", 8):
            self.assertEqual(core._dt_persist_restore(), 0)
        self.assertEqual(len(core._dt_event_cache), 0)

    def test_bad_skeletons_field_ignored(self):
        f = core._dt_persist_path()
        f.write_text(json.dumps({"v": 1, "events": {}, "bodies": {}, "skeletons": ["bad"]}),
                     encoding="utf-8")
        self.assertEqual(core._dt_persist_restore(), 0)

    def test_prewarm_truncates_batch_to_limit(self):
        calls = []

        def fake_fetch(ip, rest):
            calls.append(rest)
            return b"/* js */", "application/javascript"

        with mock.patch.object(core, "DT_PRECORE", [f"m{i}.js" for i in range(10)]), \
                mock.patch.object(core, "DT_PRECORE_MAX", 3), \
                mock.patch.object(core, "_dt_fetch", fake_fetch), \
                mock.patch.object(core, "_dt_asset_put", lambda *a, **k: None), \
                mock.patch.object(core, "_dt_prepare", lambda raw, ctype, rest, bare: raw):
            core._dt_discover(9223, "cid-x", "127.0.0.1", True)
        self.assertLessEqual(len(calls), 3, "单批预热不得超过 DT_PRECORE_MAX")
        self.assertEqual(len(calls), 3)


class ProxyHardeningTests(unittest.TestCase):
    def test_auth_exempt_remote_devtools_only_entry_and_static(self):
        allow = [
            "/remote/h1/9222/devtools/inspector.html",
            "/remote/h1/9222/devtools/entrypoints/inspector_main.js",
            "/remote/h1/9222/devtools/panels/network/network.css",
            "/remote/h1/9222/devtools/Images/foo.svg",
            "/remote/h1/9222/devtools/foo.json",
        ]
        deny = [
            "/remote/h1/9222/devtools/devtools_app.html",
            "/remote/h1/9222/devtools/injected.html",
            "/remote/h1/9222/devtools/inspector.html/../../api/list",
            "/remote/h1/9222/devtools/panel.html.js/../x.html",
            "/remote/h1/9222/json/version",
            "/remote/h1/9222/devtools/",
        ]
        for p in allow:
            self.assertTrue(main.auth_exempt(p, "GET"), p)
        for p in deny:
            self.assertFalse(main.auth_exempt(p, "GET"), p)
        self.assertFalse(main.auth_exempt("/remote/h1/9222/devtools/inspector.html", "POST"),
                         "免鉴权仅限 GET")

    def test_remote_proxy_strips_local_credentials(self):
        captured = {}

        def fake_open(url, headers=None, data=None, method=None, timeout=None):
            captured["url"] = url
            captured["headers"] = headers
            return 200, b"{}", "application/json"

        async def inline(fn, *a, **k):
            return fn(*a, **k)

        with mock.patch.object(main, "get_remote", return_value={
                "base": "http://10.0.0.9:8000", "key": "remote-secret"}), \
                mock.patch.object(main, "_remote_open", fake_open), \
                mock.patch.object(main, "run_in_threadpool", inline):
            req = _req("ticket=tk123&key=mykey&x=1&y=a%20b&ticket=dup")
            resp = asyncio.run(main.remote_http_proxy("h1", "api/list", req))
        self.assertEqual(resp.status_code, 200)
        url = captured["url"]
        self.assertIn("x=1", url)
        self.assertIn("y=a+b", url)
        self.assertNotIn("key=", url)
        self.assertNotIn("ticket=", url)
        self.assertNotIn("mykey", url)
        self.assertNotIn("tk123", url)
        self.assertEqual(captured["headers"].get("X-API-Key"), "remote-secret")

    def test_rewrite_ws_urls_handles_escaped_slashes(self):
        req = _req(host="mgr.example.com")
        plain = '{"webSocketDebuggerUrl":"ws://127.0.0.1:9222/devtools/browser/abc"}'
        out = main.rewrite_cdp_ws_urls(plain, req, 9222)
        self.assertIn('"webSocketDebuggerUrl":"wss://mgr.example.com/9222/devtools/browser/abc"', out)
        escaped = '{"webSocketDebuggerUrl":"ws:\\/\\/127.0.0.1:9222\\/devtools\\/browser\\/abc"}'
        out2 = main.rewrite_cdp_ws_urls(escaped, req, 9222)
        self.assertIn('"webSocketDebuggerUrl":"wss://mgr.example.com/9222/devtools/browser/abc"', out2)
        self.assertNotIn("\\/", out2)
        rem = main.rewrite_cdp_ws_urls(escaped, req, 9222, prefix="/remote/h1")
        self.assertIn('"webSocketDebuggerUrl":"wss://mgr.example.com/remote/h1/9222/devtools/browser/abc"',
                      rem)

    def test_ws_pump_cleanup_does_not_block_on_slow_upstream_close(self):
        class SlowUpstream:
            def close(self):
                time.sleep(3.0)

        stop = threading.Event()
        t0 = time.monotonic()
        asyncio.run(main.ws_pump_cleanup(stop, None, SlowUpstream()))
        elapsed = time.monotonic() - t0
        self.assertTrue(stop.is_set())
        self.assertLess(elapsed, 1.8, f"上游 close 阻塞不应拖住收尾，实际耗时 {elapsed:.2f}s")

    def test_ws_watch_snippet_carries_nav_token(self):
        html = "<html><head><title>x</title></head><body></body></html>"
        out = core.inject_devtools_ws_watch(html)
        self.assertIn("__cdmpWsWatch", out)
        self.assertIn("__cdmpNav:navTok", out)
        self.assertIn("cdmp_nav", out)
        # 幂等
        self.assertEqual(core.inject_devtools_ws_watch(out), out)


if __name__ == "__main__":
    unittest.main()
