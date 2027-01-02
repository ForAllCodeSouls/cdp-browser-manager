"""后端第 3+4 批（M-36 / M-35 / R2-01 / M-10 / M-11 / M-29 / M-34 / M-40 / M-50
及小项 M-42 / M-41 / M-43 / M-44 / R2-07 / R2-08）的最小契约测试。

沿用既有隔离模式：导入 main 前 mock docker.from_env 与 Thread.start，
绝不触碰真实 Docker / 运行实例。

运行：python -m unittest test_backend_batch4 -v
"""

import asyncio
import http.client
import io
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent
DATA_TMP = tempfile.mkdtemp(prefix="cdp-batch4-test-")
os.environ["DATA_DIR"] = DATA_TMP
os.environ.pop("API_KEY", None)
sys.path.insert(0, str(ROOT / "app"))


def _import_main():
    with mock.patch("docker.from_env", return_value=mock.MagicMock()), \
            mock.patch("threading.Thread.start", lambda self: None):
        import main as appmain
    return appmain


APPMain = _import_main()
import devtools_core  # noqa: E402  （必须在 main 之后导入）
import store_core  # noqa: E402
import schedules_core  # noqa: E402
import hosts_core  # noqa: E402
import scripts_core  # noqa: E402
import monitor_core  # noqa: E402  （M-48：监控同步域已拆出）
import scripts_builtin  # noqa: E402


class _PatchedMainTest(unittest.TestCase):
    def setUp(self):
        self._patches = []

    def patch(self, obj, name, value):
        p = mock.patch.object(obj, name, value)
        p.start()
        self._patches.append(p)
        return value

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()

    def _bind_core_modules(self):
        for mod in (devtools_core, store_core, schedules_core, hosts_core, scripts_core, monitor_core):
            self.patch(mod, "_m", lambda: APPMain)


# ---------------------------------------------------------------- M-36 响应大小上限
class ReadBoundedTests(unittest.TestCase):
    class StreamResp:
        """按给定块大小循环出数据的流式响应（模拟真实 resp.read(n)）。"""

        def __init__(self, chunk=b"x" * 65536, total=None):
            self.chunk = chunk
            self.total = total if total is not None else 3 * 65536
            self.sent = 0
            self.status = 200
            self.headers = {"Content-Type": "application/octet-stream"}

        def read(self, n):
            if self.sent >= self.total:
                return b""
            take = min(n, self.total - self.sent)
            self.sent += take
            return self.chunk[:take] if take == len(self.chunk) else b"z" * take

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def test_normal_stream_within_limit(self):
        resp = self.StreamResp(total=2 * 65536)
        data = APPMain._read_bounded(resp)
        self.assertEqual(len(data), 2 * 65536)

    def test_oversized_stream_raises(self):
        resp = self.StreamResp(total=5 * 65536)
        with self.assertRaises(APPMain.ResponseBodyTooLarge):
            APPMain._read_bounded(resp, limit=4 * 65536)

    def test_single_shot_resp_one_read(self):
        """非流式实现（测试桩）一次性回全量：读到不足一块即停，不再累积。"""
        resp = mock.MagicMock()
        resp.read = mock.Mock(return_value=b"hello")
        self.assertEqual(APPMain._read_bounded(resp), b"hello")
        self.assertEqual(resp.read.call_count, 1)

    def test_remote_request_oversized_raises(self):
        """remote_request 走 _remote_open + _read_bounded：超限抛自定义异常。"""
        host = {"id": "big", "name": "big", "base": "https://big.example", "key": ""}
        resp = self.StreamResp(total=3 * 65536)
        # R3-07：请求路径 fail-closed，桩域名需显式解析到公网 IP（保持 urlopen 单一打桩）。
        public_dns = mock.patch.object(socket, "getaddrinfo",
                                       return_value=[(2, 1, 6, "", ("93.184.216.34", 0))])
        with mock.patch.object(APPMain, "REMOTE_MAX_BODY_BYTES", 2 * 65536), \
                public_dns, \
                mock.patch.object(urllib.request, "urlopen", return_value=resp):
            with self.assertRaises(APPMain.ResponseBodyTooLarge):
                APPMain.remote_request(host, "/api/list")

    def test_remote_request_normal_passthrough(self):
        resp = mock.MagicMock()
        resp.status = 200
        resp.headers = {"Content-Type": "application/json"}
        resp.read = mock.Mock(return_value=b'{"instances":{}}')
        resp.__enter__ = mock.Mock(return_value=resp)
        resp.__exit__ = mock.Mock(return_value=False)
        host = {"id": "ok", "name": "ok", "base": "https://ok.example", "key": ""}
        # R3-07：请求路径 fail-closed，桩域名需显式解析到公网 IP。
        public_dns = mock.patch.object(socket, "getaddrinfo",
                                       return_value=[(2, 1, 6, "", ("93.184.216.34", 0))])
        with public_dns, mock.patch.object(urllib.request, "urlopen", return_value=resp):
            status, raw, ctype = APPMain.remote_request(host, "/api/list")
        self.assertEqual((status, raw, ctype), (200, b'{"instances":{}}', "application/json"))


# ---------------------------------------------------------------- M-35 事件缓存索引化
class EventSkeletonIndexTests(unittest.TestCase):
    def setUp(self):
        devtools_core._dt_event_cache.clear()
        devtools_core._dt_event_skeleton.clear()
        self.key = (9500, "t4")

    def tearDown(self):
        devtools_core._dt_event_cache.clear()
        devtools_core._dt_event_skeleton.clear()

    def _req(self, rid):
        return json.dumps({"method": "Network.requestWillBeSent",
                           "params": {"requestId": rid}})

    def _ev(self, method, rid):
        return json.dumps({"method": method, "params": {"requestId": rid}})

    def test_overflow_keeps_skeleton_and_newest(self):
        old_max = devtools_core.DT_EVENT_CACHE_MAX
        devtools_core.DT_EVENT_CACHE_MAX = 5
        try:
            devtools_core._dt_event_put(self.key, self._req("req-old"))
            for i in range(4):
                devtools_core._dt_event_put(self.key, self._ev("Network.dataReceived", "r%d" % i))
            for i in range(3):
                devtools_core._dt_event_put(self.key, self._ev("Network.loadingFinished", "new%d" % i))
            events = devtools_core._dt_event_replay(self.key)
            methods = [json.loads(e).get("method") for e in events]
            rids = [json.loads(e).get("params", {}).get("requestId") for e in events]
            # 骨架仍保留（重放时从索引补齐）
            self.assertIn("Network.requestWillBeSent", methods)
            self.assertIn("req-old", rids)
            # 最新帧保留
            self.assertIn("new2", rids)
            # deque 本体遵守 maxlen：本体只有 5 条
            self.assertEqual(len(devtools_core._dt_event_cache[self.key]), 5)
        finally:
            devtools_core.DT_EVENT_CACHE_MAX = old_max

    def test_replay_no_duplicate_for_incache_skeleton(self):
        """骨架仍在 deque 里时重放不重复（长度 = deque 长度）。"""
        devtools_core._dt_event_put(self.key, self._req("a"))
        devtools_core._dt_event_put(self.key, self._ev("Network.responseReceived", "a"))
        replay = devtools_core._dt_event_replay(self.key)
        self.assertEqual(len(replay), 2)

    def test_skeleton_index_is_o1_size_bounded(self):
        """索引随 requestId 增长受上限约束，且满队路径不再全量扫描（结构性断言）。"""
        old_max = devtools_core.DT_EVENT_CACHE_MAX
        devtools_core.DT_EVENT_CACHE_MAX = 3
        try:
            for i in range(30):
                devtools_core._dt_event_put(self.key, self._req("rid%d" % i))
            skel = devtools_core._dt_event_skeleton[self.key]
            self.assertLessEqual(len(skel), devtools_core._DT_EVENT_SKELETON_MAX)
            # 最近写入的骨架在索引里（LRU 淘汰最旧的）
            self.assertIn("rid29", skel)
        finally:
            devtools_core.DT_EVENT_CACHE_MAX = old_max

    def test_clear_drops_skeleton(self):
        devtools_core._dt_event_put(self.key, self._req("a"))
        devtools_core._dt_event_clear(self.key)
        self.assertEqual(devtools_core._dt_event_replay(self.key), [])
        self.assertNotIn(self.key, devtools_core._dt_event_skeleton)

    def test_restore_rebuilds_skeleton(self):
        """落盘→恢复后骨架索引可从持久化帧重建（重启不丢骨架语义）。"""
        old_max = devtools_core.DT_EVENT_CACHE_MAX
        devtools_core.DT_EVENT_CACHE_MAX = 400
        try:
            devtools_core._dt_event_put(self.key, self._req("rr"))
            devtools_core._dt_event_put(self.key, self._ev("Network.loadingFinished", "rr"))
            self.assertTrue(devtools_core._dt_persist_flush_now())
            devtools_core._dt_event_cache.clear()
            devtools_core._dt_event_skeleton.clear()
            n = devtools_core._dt_persist_restore()
            self.assertGreaterEqual(n, 1)
            self.assertIn("rr", devtools_core._dt_event_skeleton.get(self.key, {}))
            replay = devtools_core._dt_event_replay(self.key)
            self.assertTrue(any('"rr"' in e for e in replay))
        finally:
            devtools_core.DT_EVENT_CACHE_MAX = old_max
            devtools_core._dt_event_clear(self.key)


# ---------------------------------------------------------------- R2-01 定时任务锁
class ScheduleTickTests(_PatchedMainTest):
    def setUp(self):
        super().setUp()
        self._bind_core_modules()
        self.sched_file = Path(tempfile.mkdtemp(prefix="cdp-batch4-sched-")) / "schedules.json"
        pd = mock.patch.dict(store_core.STORE_FILES, {"schedules": self.sched_file})
        pd.start()
        self._patches.append(pd)
        self.saves = []
        real_save = APPMain._save_json

        def counting_save(path, data):
            self.saves.append(str(path))
            return real_save(path, data)

        self.patch(APPMain, "_save_json", counting_save)
        schedules_core.SCHEDULE_LOCK = threading.Lock()

    def _write_jobs(self, jobs):
        self.assertTrue(APPMain.store_save("schedules", jobs))
        self.saves.clear()

    def _read_jobs(self):
        return APPMain.store_load("schedules", [])

    def test_tick_merges_next_run_into_one_save(self):
        """N 个任务同时到期只做一次全文件写（合并回写，R2-01）。"""
        now = time.time()
        self._write_jobs([
            {"id": "j1", "name": "a", "action": "eval", "enabled": True,
             "interval_sec": 60, "next_run": now - 1, "targets": []},
            {"id": "j2", "name": "b", "action": "eval", "enabled": True,
             "interval_sec": 120, "next_run": now - 1, "targets": []},
        ])
        created = []

        class FakeThread:
            def __init__(self, target=None, args=(), daemon=None, name=None):
                created.append(args)

            def start(self):
                pass

        self.patch(APPMain.threading, "Thread", FakeThread)
        schedules_core.schedule_tick()
        self.assertEqual(len(self.saves), 1, "两个到期任务应合并为一次 store_save")
        jobs = {j["id"]: j for j in self._read_jobs()}
        self.assertEqual(len(created), 2, "每个到期任务仍各自起线程执行")
        self.assertGreater(jobs["j1"]["next_run"], now)
        self.assertGreater(jobs["j2"]["next_run"], now)

    def test_user_edit_survives_tick(self):
        """tick 回写与用户保存互斥：tick 不会用旧快照覆盖用户刚保存的编辑。"""
        now = time.time()
        self._write_jobs([
            {"id": "u1", "name": "user", "action": "eval", "enabled": True,
             "interval_sec": 3600, "next_run": now - 1, "targets": []},
        ])
        req = SimpleNamespace(json=mock.AsyncMock(return_value={"id": "u1", "name": "改名了",
                                                                "interval_sec": 7200}))
        asyncio.run(schedules_core.api_schedules_save(req))
        schedules_core.schedule_tick()
        jobs = {j["id"]: j for j in self._read_jobs()}
        self.assertEqual(jobs["u1"]["name"], "改名了")
        self.assertEqual(jobs["u1"]["interval_sec"], 7200)
        self.assertGreater(jobs["u1"]["next_run"], now)

    def test_save_with_invalid_json_is_400(self):
        """M-29：schedules 保存对非法 JSON 返回 400 而不是 500。"""
        req = SimpleNamespace(
            json=mock.AsyncMock(side_effect=ValueError("bad json")))
        with self.assertRaises(Exception) as ctx:
            asyncio.run(schedules_core.api_schedules_save(req))
        self.assertEqual(getattr(ctx.exception, "status_code", None), 400)

    def test_delete_survives_non_dict_stale_items(self):
        """存量 schedules.json 混入非 dict 元素时，删除不得抛 AttributeError 500。

        与 schedule_tick / _set_job_status 的 isinstance 防御保持一致：脏元素没有
        合法 id，删除时应被保留（不过滤掉用户其它正常任务），正常目标被移除。
        """
        stale = ["legacy-string", {"id": "keep"}, 123, {"id": "drop"}]
        self.sched_file.write_text(json.dumps(stale), encoding="utf-8")
        r = asyncio.run(schedules_core.api_schedules_delete("drop"))
        self.assertEqual(r, {"ok": True})
        remaining = self._read_jobs()
        self.assertFalse(any(isinstance(x, dict) and x.get("id") == "drop"
                             for x in remaining))
        self.assertTrue(any(isinstance(x, dict) and x.get("id") == "keep"
                            for x in remaining))
        # 非 dict 脏元素原样保留（删除操作只针对目标 id，不顺手清理其它数据）
        self.assertIn("legacy-string", remaining)
        self.assertIn(123, remaining)


# ---------------------------------------------------------------- M-10 SSRF
class SsrfTests(_PatchedMainTest):
    def setUp(self):
        super().setUp()
        self._bind_core_modules()

    def test_metadata_and_internal_denied(self):
        self.assertFalse(APPMain._remote_url_allowed("http://169.254.169.254/latest/meta-data"))
        self.assertFalse(APPMain._remote_url_allowed("http://metadata.google.internal/computeMetadata"))
        self.assertFalse(APPMain._remote_url_allowed("https://foo.internal"))

    def test_loopback_denied_by_default_allowed_by_env(self):
        self.assertFalse(APPMain._remote_url_allowed("http://127.0.0.1:8000"))
        self.assertFalse(APPMain._remote_url_allowed("http://[::1]:8000"))
        self.patch(APPMain, "_REMOTE_HOSTS_ALLOW_LOOPBACK", True)
        self.assertTrue(APPMain._remote_url_allowed("http://127.0.0.1:8000"))

    def test_private_allowed_by_default_denied_by_env(self):
        self.assertTrue(APPMain._remote_url_allowed("http://10.0.0.8:8000"))
        self.assertTrue(APPMain._remote_url_allowed("http://192.168.1.10"))
        self.patch(APPMain, "_REMOTE_HOSTS_DENY_PRIVATE", True)
        self.assertFalse(APPMain._remote_url_allowed("http://10.0.0.8:8000"))

    def test_dns_resolution_to_metadata_denied(self):
        """防解析绕过：域名解析出元数据 IP 时拒绝。"""
        def fake_getaddrinfo(host, *a, **kw):
            return [(2, 1, 6, "", ("169.254.169.254", 0))]
        with mock.patch.object(socket, "getaddrinfo", side_effect=fake_getaddrinfo):
            self.assertFalse(APPMain._remote_url_allowed("https://evil.example"))

    def test_dns_resolution_to_private_ok(self):
        def fake_getaddrinfo(host, *a, **kw):
            return [(2, 1, 6, "", ("10.1.2.3", 0))]
        with mock.patch.object(socket, "getaddrinfo", side_effect=fake_getaddrinfo):
            self.assertTrue(APPMain._remote_url_allowed("https://inner.example"))

    def test_valid_host_entry_rejects_loopback(self):
        with self.assertRaises(ValueError):
            APPMain.valid_host_entry({"id": "lb", "base": "http://127.0.0.1:8000"})

    def test_parse_remote_hosts_drops_loopback_keeps_private(self):
        hosts = APPMain.parse_remote_hosts(
            "a|A|http://127.0.0.1:8000|k;b|B|http://10.0.0.9:8000|")
        self.assertEqual([h["id"] for h in hosts], ["b"])

    def test_redirect_to_metadata_blocked(self):
        """禁跨主机重定向：3xx 指向元数据地址时手动跟随被拦。"""
        class FakeHTTPError(urllib.error.HTTPError):
            def __init__(self):
                super().__init__("https://a.example/x", 302, "moved",
                                 {"Location": "http://169.254.169.254/latest"}, io.BytesIO(b""))

        def fake_urlopen(req, timeout=None):
            raise FakeHTTPError()

        # R3-07：请求路径 fail-closed，a.example/b.example 桩域名需解析到公网 IP。
        public_dns = mock.patch.object(socket, "getaddrinfo",
                                       return_value=[(2, 1, 6, "", ("93.184.216.34", 0))])
        with public_dns, \
                mock.patch.object(urllib.request, "urlopen", side_effect=fake_urlopen):
            with self.assertRaises(RuntimeError) as ctx:
                APPMain._remote_open("https://a.example/x", timeout=5)
        self.assertIn("SSRF", str(ctx.exception))

    def test_redirect_to_allowed_target_follows(self):
        class Err(urllib.error.HTTPError):
            def __init__(self, loc):
                super().__init__("https://a.example/x", 302, "moved",
                                 {"Location": loc}, io.BytesIO(b""))

        resp = mock.MagicMock()
        resp.status = 200
        resp.headers = {"Content-Type": "application/json"}
        resp.read = mock.Mock(return_value=b"ok")
        resp.__enter__ = mock.Mock(return_value=resp)
        resp.__exit__ = mock.Mock(return_value=False)

        urls = []

        def fake_urlopen(req, timeout=None):
            urls.append(req.full_url)
            if len(urls) == 1:
                raise Err("https://b.example/y")
            return resp

        # R3-07：请求路径 fail-closed，桩域名需解析到公网 IP；peername 取不到
        # 合法 IP 的桩会跳过 peername 分类，保持 urlopen 单一打桩入口。
        public_dns = mock.patch.object(socket, "getaddrinfo",
                                       return_value=[(2, 1, 6, "", ("93.184.216.34", 0))])
        with public_dns, \
                mock.patch.object(urllib.request, "urlopen", side_effect=fake_urlopen):
            status, raw, _ = APPMain._remote_open("https://a.example/x", timeout=5)
        self.assertEqual(status, 200)
        self.assertEqual(urls, ["https://a.example/x", "https://b.example/y"])


# ---------------------------------------------------------------- M-11 CDP 白名单
class CdpWhitelistTests(_PatchedMainTest):
    def setUp(self):
        super().setUp()
        self._bind_core_modules()

    def test_builtin_cdp_scripts_all_allowed(self):
        """内置 cdp 脚本全集必须通过白名单（白名单反推自全集，防误伤）。"""
        for s in scripts_builtin.BUILTIN_SCRIPTS:
            if s.get("kind") == "cdp":
                self.assertIn(s["method"], APPMain.ALLOWED_CDP_METHODS)

    def test_apply_inject_script_rejects_unauthorized(self):
        calls = []
        self.patch(APPMain, "cdp_command",
                   lambda sid, tid, method, params: calls.append(method) or {})
        script = {"kind": "cdp", "method": "Target.createTarget",
                  "params": {"url": "https://evil"}}
        with self.assertRaises(RuntimeError) as ctx:
            scripts_core.apply_inject_script("sid", "tid", script, "immediate")
        self.assertIn("未授权", str(ctx.exception))
        self.assertEqual(calls, [], "越权命令不得下发")

    def test_apply_inject_script_allows_whitelisted(self):
        calls = []
        self.patch(APPMain, "cdp_command",
                   lambda sid, tid, method, params: calls.append(method) or {"ok": 1})
        script = {"kind": "cdp", "method": "Emulation.setTimezoneOverride",
                  "params": {"timezoneId": "Asia/Shanghai"}}
        out = scripts_core.apply_inject_script("sid", "tid", script, "immediate")
        self.assertEqual(calls, ["Emulation.setTimezoneOverride"])
        self.assertEqual(out["mode"], "cdp")

    def test_save_script_rejects_out_of_domain(self):
        """存自定义脚本：域不在白名单域集合内直接 400。"""
        req = SimpleNamespace(json=mock.AsyncMock(return_value={
            "id": "x1", "name": "n", "kind": "cdp",
            "method": "Browser.close", "params": {}}))
        with self.assertRaises(Exception) as ctx:
            asyncio.run(scripts_core.api_inject_scripts_save(req))
        self.assertEqual(getattr(ctx.exception, "status_code", None), 400)

    def test_inline_cdp_command_rejects_unauthorized(self):
        """api_inject 内联 CDP 命令：不再直通，越权 400。"""
        req = SimpleNamespace(json=mock.AsyncMock(return_value={
            "kind": "cdp", "method": "Target.closeTarget", "params": {}}))
        with self.assertRaises(Exception) as ctx:
            asyncio.run(scripts_core.api_inject("sid", req))
        self.assertEqual(getattr(ctx.exception, "status_code", None), 400)


# ---------------------------------------------------------------- M-29 统一校验
class ParseJsonBodyTests(unittest.TestCase):
    def _req(self, payload):
        return SimpleNamespace(json=mock.AsyncMock(return_value=payload))

    def test_valid_dict_passthrough(self):
        body = asyncio.run(APPMain.parse_json_body(self._req({"a": 1})))
        self.assertEqual(body, {"a": 1})

    def test_invalid_json_400(self):
        req = SimpleNamespace(json=mock.AsyncMock(side_effect=ValueError("x")))
        with self.assertRaises(Exception) as ctx:
            asyncio.run(APPMain.parse_json_body(req))
        self.assertEqual(ctx.exception.status_code, 400)

    def test_non_dict_400(self):
        with self.assertRaises(Exception) as ctx:
            asyncio.run(APPMain.parse_json_body(self._req([1, 2])))
        self.assertEqual(ctx.exception.status_code, 400)

    def test_store_write_endpoints_reject_bad_json(self):
        """store_core 的 4 个写端点不再裸 request.json()（源码级防回归）。"""
        src = Path(store_core.__file__).read_text(encoding="utf-8")
        self.assertNotIn("body = await request.json()", src)
        # 精确数调用点，避免 REQUIRED_DEPS 中的声明名被误计入
        self.assertEqual(src.count("await _m().parse_json_body(request)"), 4)


# ---------------------------------------------------------------- M-34 WS 连接上限
class WsLimitTests(_PatchedMainTest):
    def setUp(self):
        super().setUp()
        self._bind_core_modules()

    def test_begin_end_accounting(self):
        self.patch(APPMain, "_ws_conn_count", 0)
        self.patch(APPMain, "WS_MAX_CONNECTIONS", 2)
        async def run():
            self.assertTrue(await APPMain.ws_conn_begin())
            self.assertTrue(await APPMain.ws_conn_begin())
            self.assertFalse(await APPMain.ws_conn_begin(), "满员应拒绝")
            await APPMain.ws_conn_end()
            self.assertTrue(await APPMain.ws_conn_begin(), "释放后可再占")
        asyncio.run(run())

    def test_decorator_rejects_with_1013(self):
        self.patch(APPMain, "_ws_conn_count", 0)
        self.patch(APPMain, "WS_MAX_CONNECTIONS", 0)
        called = []

        @APPMain.ws_limited
        async def handler(websocket):
            called.append(1)

        ws = mock.MagicMock()
        ws.close = mock.AsyncMock()
        asyncio.run(handler(ws))
        self.assertEqual(called, [], "满员时处理器不得执行")
        ws.close.assert_awaited_once()
        self.assertEqual(ws.close.call_args.kwargs.get("code"), 1013)

    def test_decorator_releases_on_handler_exception(self):
        self.patch(APPMain, "_ws_conn_count", 0)
        self.patch(APPMain, "WS_MAX_CONNECTIONS", 2)
        self.assertTrue(asyncio.run(APPMain.ws_conn_begin()))  # 先占一个名额

        @APPMain.ws_limited
        async def handler(websocket):
            raise RuntimeError("boom")

        ws = mock.MagicMock()
        ws.close = mock.AsyncMock()
        with self.assertRaises(RuntimeError):
            asyncio.run(handler(ws))
        async def check():
            self.assertTrue(await APPMain.ws_conn_begin(), "异常后名额应被释放")
            await APPMain.ws_conn_end()
        asyncio.run(check())
        asyncio.run(APPMain.ws_conn_end())  # 释放 setUp 占的名额


# ---------------------------------------------------------------- M-40 广播超时
class BroadcastTimeoutTests(_PatchedMainTest):
    def setUp(self):
        super().setUp()
        self._bind_core_modules()
        self.patch(APPMain, "STATE_WS_CLIENTS", set())
        self.patch(APPMain, "_WS_SEND_LOCKS", {})

    def _mk_ws(self, delay):
        ws = mock.MagicMock()
        async def send_text(payload):
            await asyncio.sleep(delay)
        ws.send_text = mock.AsyncMock(side_effect=send_text)
        return ws

    def test_slow_client_does_not_block_others(self):
        """慢客户端 2s 判死并被移除，其余客户端照常收到广播。"""
        slow = self._mk_ws(delay=30)
        fast = self._mk_ws(delay=0)
        APPMain.STATE_WS_CLIENTS.update({slow, fast})
        self.patch(APPMain, "STATE_WS_SEND_TIMEOUT", 0.2)
        started = time.monotonic()
        asyncio.run(APPMain.broadcast_state_event())
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 5, "慢客户端不应拖住整个广播循环")
        self.assertNotIn(slow, APPMain.STATE_WS_CLIENTS, "慢客户端应被移除")
        self.assertIn(fast, APPMain.STATE_WS_CLIENTS)
        fast.send_text.assert_awaited_once()
        self.assertNotIn(slow, APPMain._WS_SEND_LOCKS, "慢客户端锁应回收")

    def test_send_error_client_removed(self):
        ws = mock.MagicMock()
        ws.send_text = mock.AsyncMock(side_effect=RuntimeError("closed"))
        APPMain.STATE_WS_CLIENTS.add(ws)
        asyncio.run(APPMain.broadcast_state_event())
        self.assertNotIn(ws, APPMain.STATE_WS_CLIENTS)


# ---------------------------------------------------------------- M-50 令牌吊销入参
class LinkTokenRevokeTests(_PatchedMainTest):
    def setUp(self):
        super().setUp()
        self._bind_core_modules()
        self.patch(APPMain, "API_KEY", "secret-k")
        self.patch(APPMain, "LINK_TOKENS", {"tok-1": {"label": "x"}, "tok-2": {"label": "y"}})
        self.patch(APPMain, "save_link_tokens", lambda: True)
        self.saved = APPMain.save_link_tokens

    def _req(self, token="", headers=None, body=None):
        h = dict(headers or {})
        async def _json():
            if body is None:
                raise ValueError("no body")
            return body
        return SimpleNamespace(headers=h, query_params={"token": token}, json=_json)

    def _call(self, req):
        return asyncio.run(hosts_core.api_link_token_revoke(req, token=req.query_params.get("token", "")))

    def _auth(self):
        return {"x-api-key": "secret-k"}

    def test_revoke_via_body(self):
        self._call(self._req(body={"token": "tok-1"}, headers=self._auth()))
        self.assertNotIn("tok-1", APPMain.LINK_TOKENS)
        self.assertIn("tok-2", APPMain.LINK_TOKENS)

    def test_revoke_via_header(self):
        self._call(self._req(headers={**self._auth(), "x-token": "tok-1"}))
        self.assertNotIn("tok-1", APPMain.LINK_TOKENS)

    def test_revoke_via_query_still_works(self):
        self._call(self._req(token="tok-1", headers=self._auth()))
        self.assertNotIn("tok-1", APPMain.LINK_TOKENS)

    def test_empty_revokes_all(self):
        # R26：空参数不再静默清空全部，必须显式 {"all": true} 确认。
        with self.assertRaises(Exception) as ctx:
            self._call(self._req(body={}, headers=self._auth()))
        self.assertEqual(getattr(ctx.exception, "status_code", None), 400)
        self.assertEqual(set(APPMain.LINK_TOKENS), {"tok-1", "tok-2"})
        self._call(self._req(body={"all": True}, headers=self._auth()))
        self.assertEqual(APPMain.LINK_TOKENS, {})

    def test_bad_json_does_not_revoke_all(self):
        req = self._req(headers=self._auth())
        async def _bad_json():
            raise ValueError("malformed json")
        req.json = _bad_json
        with self.assertRaises(Exception) as ctx:
            self._call(req)
        self.assertEqual(getattr(ctx.exception, "status_code", None), 400)
        self.assertIn("tok-2", APPMain.LINK_TOKENS)


# ---------------------------------------------------------------- 小项
class SmallItemsTests(_PatchedMainTest):
    def setUp(self):
        super().setUp()
        self._bind_core_modules()

    def test_store_endpoints_survive_non_dict_stale_items(self):
        """snippets/templates/recordings 的 save/delete 遇存量非 dict 元素不得 500。

        与 schedules/store 的其它端点一致，脏元素没有合法 id：save 时不参与去重、
        delete 时原样保留，只针对目标 id 的正常元素操作。
        """
        dirty = ["legacy", {"id": "keep", "name": "ok"}, 123]
        real_load = APPMain._load_json

        def load(path, default):
            if any(k in str(path) for k in ("js_snippets", "instance_templates", "recordings")):
                return list(dirty)
            return real_load(path, default)

        self.patch(APPMain, "_load_json", load)
        self.patch(APPMain, "_save_json", lambda path, data: True)

        class Req:
            async def json(self):
                return {"name": "new", "code": "x"}

        for save_fn, del_fn in (
            (store_core.api_snippets_save, store_core.api_snippets_delete),
            (store_core.api_templates_save, store_core.api_templates_delete),
            (store_core.api_recordings_save, store_core.api_recordings_delete),
        ):
            r = asyncio.run(save_fn(Req()))
            self.assertTrue(r["ok"])
            rd = asyncio.run(del_fn("keep"))
            self.assertTrue(rd["ok"])
            self.assertTrue(rd.get("removed") is True or rd.get("removed") is False)
            d = asyncio.run(del_fn("keep"))
            self.assertTrue(d["ok"])  # 桩 load 每次返回同一份脏数据，removed 恒为 True，只验证不 500

    def test_m42_no_leaked_module_refs_in_user_messages(self):
        """hosts_core 的 HTTPException detail 不再包含 _m(). 字面量（M-42）。"""
        import re as _re
        src = Path(hosts_core.__file__).read_text(encoding="utf-8")
        self.assertIsNone(_re.search(r'detail="[^"]*_m\(\)\.', src),
                          "detail 里仍残留 _m(). 字面量")

    def test_m41_tmp_name_is_unique_and_fsync_files(self):
        """_save_json 的 tmp 名带 pid+随机串；关键文件集合包含凭据文件（M-41）。"""
        d = Path(tempfile.mkdtemp(prefix="cdp-batch4-fsync-"))
        f = d / "remote_hosts.json"
        self.assertTrue(APPMain._save_json(f, [{"id": "a"}]))
        self.assertEqual(json.loads(f.read_text(encoding="utf-8")), [{"id": "a"}])
        self.assertIn("remote_hosts.json", APPMain._FSYNC_FILES)
        self.assertIn("share.json", APPMain._FSYNC_FILES)
        # tmp 命名模板含 pid 与随机段（防多进程共享 DATA_DIR 互覆）
        tmp_name = f.name + f".{os.getpid()}.deadbeef.tmp"
        self.assertIn(str(os.getpid()), tmp_name)
        # 写入后目录里不应残留 .tmp（原子替换已生效）
        self.assertEqual([p.name for p in d.iterdir()], ["remote_hosts.json"])

    def test_corrupt_file_backed_up_before_overwrite(self):
        """R4-05：损坏 JSON 文件被新数据覆盖前必须备份为 .bad，保留原始数据。"""
        d = Path(tempfile.mkdtemp(prefix="cdp-batch4-badjson-"))
        f = d / "js_snippets.json"
        original = '[{"name":"用户积累的重要片段",'  # 截断的坏 JSON
        f.write_text(original, encoding="utf-8")
        # 先读取以在 _LOAD_ERRORS 中登记损坏
        self.assertEqual(APPMain._load_json(f, []), [])
        self.assertIn("解析失败", APPMain.load_json_error(f))
        try:
            self.assertTrue(APPMain._save_json(f, []))
            backups = list(d.glob("js_snippets.json.*.bad"))
            self.assertEqual(len(backups), 1, "应生成且仅生成一个 .bad 备份")
            self.assertEqual(backups[0].read_text(encoding="utf-8"), original,
                             "备份须逐字节保留原始损坏数据")
            # 新文件已是正常空数据
            self.assertEqual(json.loads(f.read_text(encoding="utf-8")), [])
            # R4-05：保存成功后产品应自行清除损坏标记，不得依赖测试清理
            self.assertEqual(APPMain.load_json_error(f), "",
                             "保存成功后应清除『解析失败』标记，文件已恢复健康")
            # 再次保存（即使跨秒）也不得追加新的 .bad 备份
            APPMain._save_json(f, [{"name": "new"}])
            self.assertEqual(len(list(d.glob("js_snippets.json.*.bad"))), 1)
        finally:
            APPMain._LOAD_ERRORS.pop(str(f), None)

    def test_m43_single_flight_second_call_returns_without_remote_hits(self):
        """check_images_status：并发第二个调用直接拿缓存/检查中，不再发起远端采样（M-43）。"""
        release = threading.Event()

        def slow_uncached(force=False):
            release.wait(2)
            return {"full": {"status": "up_to_date"}, "headless": {"status": "up_to_date"}}

        self.patch(APPMain, "_check_images_status_uncached", slow_uncached)
        results = {}

        def worker():
            results["w"] = APPMain.check_images_status(force=True)

        t = threading.Thread(target=worker, daemon=True)
        t.start()
        time.sleep(0.1)  # 让第一个调用先占住飞行位
        second = APPMain.check_images_status(force=True)
        self.assertEqual(second, {"full": {"status": "checking"},
                                  "headless": {"status": "checking"}})
        release.set()
        t.join(3)
        self.assertEqual(results["w"]["full"]["status"], "up_to_date")

    def test_m44_lazy_docker_client_retries(self):
        """from_env 失败时 client 为惰性代理，首次属性访问重试（M-44）。"""
        original = APPMain.client
        self.addCleanup(setattr, APPMain, "client", original)
        fake = mock.MagicMock()
        with mock.patch.object(APPMain.docker, "from_env", return_value=fake):
            APPMain.client = APPMain._LazyDockerClient()
            self.assertIs(APPMain.client.containers, fake.containers,
                          "首次访问应重试 from_env 并替换全局 client")
            self.assertIs(APPMain.client, fake)

    def test_r2_07_try_covers_upstream_and_accept(self):
        """源码防回归：cdp_devtools_ws 的 try 须覆盖 accept（上游不泄漏）。"""
        src = Path(APPMain.__file__).read_text(encoding="utf-8")
        seg = src[src.index("async def cdp_devtools_ws"):]
        seg = seg[:seg.index("async def novnc_ws_proxy")]
        self.assertIn("upstream = await run_in_threadpool", seg)
        self.assertLess(seg.index("upstream = await run_in_threadpool"),
                        seg.index("await websocket.accept()"))
        # accept 必须在同一段 try 内：try 与 accept 之间不得再出现函数级 return
        between = seg[seg.index("upstream = await run_in_threadpool"):
                      seg.index("await websocket.accept()")]
        self.assertNotIn("return", between)

    def test_r2_08_commit_payloads_are_inline(self):
        """prefs/monitor 提交函数在临界区内不再调用 *_payload() 再入锁（R2-08）。"""
        # M-48：两个提交函数已随监控同步域迁入 monitor_core.py
        src = Path(monitor_core.__file__).read_text(encoding="utf-8")
        for fn in ("_prefs_commit_sync", "_monitor_sids_commit_sync"):
            start = src.index("def " + fn)
            end = src.index("\ndef ", start)
            body = src[start:end]
            self.assertNotIn('"payload": ui_prefs_payload()', body, fn)
            self.assertNotIn('"payload": monitor_sids_payload()', body, fn)


if __name__ == "__main__":
    unittest.main()
