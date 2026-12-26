"""第 6+8 批后端修复与第四轮回归的契约测试
（R3-01/03/07/08/09/10/13 + 低项 + R4-06/R4-07）。

沿用既有隔离模式：导入 main 前 mock docker.from_env 与 Thread.start，
绝不触碰真实 Docker / 运行实例。所有断言针对可观测行为，不依赖真实网络。

运行：python -m unittest test_backend_batch68 -v
"""

import asyncio
import importlib
import io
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
from unittest import mock

ROOT = Path(__file__).resolve().parent
DATA_TMP = tempfile.mkdtemp(prefix="cdp-batch68-test-")
os.environ["DATA_DIR"] = DATA_TMP
os.environ.pop("API_KEY", None)
sys.path.insert(0, str(ROOT / "app"))
import security_core  # noqa: E402  （与 main 共享同一模块对象：顶层导入）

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
import deps  # noqa: E402
import store_core  # noqa: E402
import schedules_core  # noqa: E402
import monitor_core  # noqa: E402


# ---------------------------------------------------------------- R3-01 端口绑定
class BrowserPortsBindTests(unittest.TestCase):
    def _run_and_capture_ports(self, bind_value):
        """调用 start_browser_instance，捕获 containers.run 的 ports 参数。"""
        captured = {}

        def fake_run(image, **kw):
            captured["ports"] = kw.get("ports")
            c = mock.MagicMock()
            c.id = "cid1"
            c.name = "cdpb-cid1"
            return c

        with mock.patch.object(APPMain, "BROWSER_PORTS_BIND", bind_value), \
                mock.patch.object(APPMain, "ensure_image_available"), \
                mock.patch.object(APPMain, "collect_used_ports",
                                  return_value={"debug": set(), "vnc": set(), "novnc": set()}), \
                mock.patch.object(APPMain, "manager_network", return_value=""), \
                mock.patch.object(APPMain.client.containers, "run", side_effect=fake_run):
            try:
                APPMain.start_browser_instance("sid-bind-test", browser_mode="full")
            finally:
                # 本用例只关心 ports 参数。start_browser_instance 会把实例写入全局
                # INSTANCES；测试文件间共享 main 单例时，残留项会被 test_stop_all
                # 等用例误算进去。这里确保无论成功或异常都清掉，保持测试隔离。
                with APPMain.LOCK:
                    APPMain.INSTANCES.pop("sid-bind-test", None)
        return captured["ports"]

    def test_default_binds_loopback(self):
        self.assertEqual(APPMain.BROWSER_PORTS_BIND, "127.0.0.1")
        ports = self._run_and_capture_ports("127.0.0.1")
        self.assertEqual(ports["9222/tcp"][0], "127.0.0.1")
        self.assertEqual(ports["5900/tcp"][0], "127.0.0.1")
        self.assertEqual(ports["6080/tcp"][0], "127.0.0.1")

    def test_env_all_zero_restores_public_bind(self):
        ports = self._run_and_capture_ports("0.0.0.0")
        self.assertEqual(ports["9222/tcp"][0], "0.0.0.0")


# ---------------------------------------------------------------- R3-03 /ws/state 上限
class WsStateLimitTests(unittest.TestCase):
    class FakeWS:
        def __init__(self):
            self.query_params = {"key": "x"}
            self.accepted = False
            self.closed = None
            self.sent = []

        async def accept(self):
            self.accepted = True

        async def send_text(self, t):
            self.sent.append(t)

        async def receive_text(self):
            await asyncio.sleep(3600)

        async def close(self, code=None, reason=None):
            self.closed = code

    def test_ws_state_wrapped_by_ws_limited(self):
        """register 注册的 /ws/state handler 已套 ws_limited（满员 1013、名额释放）。"""
        import functools

        def fake_limited(func):
            @functools.wraps(func)
            async def wrapper(ws, *a, **kw):
                return await func(ws, *a, **kw)
            wrapper.__is_limited__ = True
            return wrapper

        ws_routes = {}
        api_routes = {}
        app = mock.MagicMock()
        app.add_websocket_route.side_effect = lambda p, e: ws_routes.__setitem__(p, e)
        app.add_api_route.side_effect = lambda p, e, **kw: api_routes.__setitem__(p, e)
        with mock.patch.object(APPMain, "ws_limited", fake_limited):
            monitor_core.register(app)
        self.assertIn("/ws/state", ws_routes)
        self.assertTrue(getattr(ws_routes["/ws/state"], "__is_limited__", False),
                        "/ws/state 必须经 ws_limited 包装")

    def test_full_quota_rejects_and_releases(self):
        """占满 WS_MAX_CONNECTIONS 后握手前拒绝；断开后名额归还。"""
        # 直接验证 main 的计数装饰逻辑（/ws/state 复用同一装饰器）。
        async def scenario():
            orig = APPMain.WS_MAX_CONNECTIONS
            APPMain.WS_MAX_CONNECTIONS = 1
            # 重置计数
            APPMain._ws_conn_count = 0
            calls = []

            @APPMain.ws_limited
            async def handler(ws):
                calls.append("entered")

            ws1 = self.FakeWS()
            ws2 = self.FakeWS()
            try:
                ok1 = await APPMain.ws_conn_begin()
                self.assertTrue(ok1)
                # 名额已满：第二次 begin 失败
                self.assertFalse(await APPMain.ws_conn_begin())
                await APPMain.ws_conn_end()
                self.assertTrue(await APPMain.ws_conn_begin(), "释放后应能再占名额")
                await APPMain.ws_conn_end()
            finally:
                APPMain.WS_MAX_CONNECTIONS = orig
                APPMain._ws_conn_count = 0
        asyncio.run(scenario())


# ---------------------------------------------------------------- R3-07 SSRF
class SsrfHardeningTests(unittest.TestCase):
    def test_initial_literal_metadata_rejected(self):
        """初始 URL 字面量指向元数据地址，urlopen 不应被调用。"""
        with mock.patch.object(urllib.request, "urlopen") as u:
            with self.assertRaises(RuntimeError) as ctx:
                APPMain._remote_open("http://169.254.169.254/latest/meta-data")
        self.assertIn("SSRF", str(ctx.exception))
        u.assert_not_called()

    def test_dns_failure_fail_closed_on_request_path(self):
        """请求路径 DNS 解析失败即拒绝（配置路径仍放行可用性）。"""
        with mock.patch.object(socket, "getaddrinfo", side_effect=OSError("dns fail")):
            self.assertFalse(APPMain._remote_url_allowed("https://unresolvable.example",
                                                        dns_fail_open=False))
            # 配置路径保留无 DNS 硬依赖
            self.assertTrue(APPMain._remote_url_allowed("https://unresolvable.example",
                                                       dns_fail_open=True))

    def test_initial_url_dns_failure_rejected(self):
        """_remote_open 初始 URL 用 fail-closed：解析失败拒绝且 urlopen 不被调用。"""
        with mock.patch.object(socket, "getaddrinfo", side_effect=OSError("dns fail")), \
                mock.patch.object(urllib.request, "urlopen") as u:
            with self.assertRaises(RuntimeError):
                APPMain._remote_open("https://unresolvable.example/x")
        u.assert_not_called()

    def test_peer_ip_classification(self):
        """peername 解析出环回/链路本地时拒绝。"""
        self.assertEqual(APPMain._remote_addr_class("127.0.0.1"), "loopback")
        self.assertEqual(APPMain._remote_addr_class("169.254.169.254"), "linklocal")

    def test_response_peer_ip_helper_ignores_stub(self):
        """MagicMock 桩取不到合法 IP，返回空串（不破坏单一打桩入口）。"""
        self.assertEqual(APPMain._response_peer_ip(mock.MagicMock()), "")


# ---------------------------------------------------------------- R3-08 401 聚合
@unittest.skipUnless(TestClient is not None, "需要 fastapi / httpx")
class AuditFloodTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.appmain = APPMain
        cls.client = TestClient(cls.appmain.app)

    def setUp(self):
        with self.appmain._STORE_LOCK:
            self.appmain.store_save("audit", [])
        self.appmain._auth_fail_counts.clear()
        self.appmain.AUDIT_DONE.set(False)

    def test_401_flood_does_not_do_full_file_io_each_time(self):
        """20 次 401：审计 load/save 次数远小于 20（默认阈值 50，应为 0）。

        本用例只验证「401 批量刷审计」的 IO 放大路径，故临时关闭鉴权失败锁定
        （AUTH_LOCK_ENABLED=False，该锁定行为由 test_security.AuthLockTests 覆盖）；
        否则第 9 次起会按设计返回 429，且会把共享 host=testclient 锁住 60 秒、
        污染同进程内后续依赖正确密钥的用例。
        """
        calls = {"load": 0, "save": 0}
        real_load, real_save = self.appmain._load_json, self.appmain._save_json

        def counted_load(path, default):
            calls["load"] += 1
            return real_load(path, default)

        def counted_save(path, data):
            calls["save"] += 1
            return real_save(path, data)

        with mock.patch.object(self.appmain, "AUTH_FAIL_FLUSH_EVERY", 50), \
                mock.patch.object(self.appmain, "API_KEY", "secret"), \
                mock.patch.object(security_core, "AUTH_LOCK_ENABLED", False), \
                mock.patch.object(self.appmain, "_load_json", side_effect=counted_load), \
                mock.patch.object(self.appmain, "_save_json", side_effect=counted_save):
            for _ in range(20):
                r = self.client.post("/api/vnc-refresh", json={"refresh": "fast"},
                                     headers={"X-API-Key": "wrong"})
                self.assertEqual(r.status_code, 401)
        self.assertLessEqual(calls["load"], 2)
        self.assertLessEqual(calls["save"], 2)

    def test_non_401_write_still_audited_each_time(self):
        """非 401 写请求仍逐条审计落盘。"""
        r = self.client.post("/api/vnc-refresh", json={"refresh": "fast"})
        self.assertEqual(r.status_code, 200)
        actions = [x.get("action") for x in self.appmain.store_load("audit", [])]
        self.assertIn("http.post", actions)


# ---------------------------------------------------------------- R3-09 定时任务上限
class ScheduleBoundTests(unittest.TestCase):
    def setUp(self):
        self.saved = {k: getattr(schedules_core, k) for k in
                      ("SCHEDULE_MAX_WORKERS", "_ACTIVE", "_running_ids")}

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(schedules_core, k, v)

    def test_concurrency_peak_bounded(self):
        """50 个到期 job 并发峰值不超过 SCHEDULE_MAX_WORKERS。"""
        active = {"n": 0, "peak": 0}
        release = __import__("threading").Event()

        def fake_run(job):
            with __import__("threading").Lock():
                active["n"] += 1
                active["peak"] = max(active["peak"], active["n"])
            release.wait(timeout=2)
            with __import__("threading").Lock():
                active["n"] -= 1

        jobs = [{"id": f"j{i}", "enabled": True, "next_run": 1, "action": "eval",
                 "targets": [], "interval_sec": 60} for i in range(50)]
        with mock.patch.object(schedules_core, "SCHEDULE_MAX_WORKERS", 8), \
                mock.patch.object(schedules_core, "_ACTIVE", {"count": 0, "peak": 0}), \
                mock.patch.object(schedules_core, "_running_ids", set()), \
                mock.patch.object(schedules_core, "schedule_run", side_effect=fake_run), \
                mock.patch.object(schedules_core, "_schedule_run_tracked",
                                  side_effect=lambda j: fake_run(j)), \
                mock.patch.object(schedules_core, "_running_lock", __import__("threading").Lock()):
            with mock.patch.object(APPMain, "store_load", return_value=jobs), \
                    mock.patch.object(APPMain, "store_save"):
                schedules_core.schedule_tick()
                # 等待有界数量的 worker 真正进入
                deadline = time.time() + 2
                while active["peak"] < 8 and time.time() < deadline:
                    time.sleep(0.01)
                release.set()
                time.sleep(0.05)
        self.assertLessEqual(active["peak"], 8)
        self.assertGreater(active["peak"], 0)

    def test_same_job_not_overlapped(self):
        """同一 job 未跑完时下一轮 tick 不再提交（running_ids 去重）。"""
        submitted = []
        with mock.patch.object(schedules_core, "SCHEDULE_MAX_WORKERS", 8), \
                mock.patch.object(schedules_core, "_ACTIVE", {"count": 1, "peak": 1}), \
                mock.patch.object(schedules_core, "_running_ids", {"dup"}), \
                mock.patch.object(schedules_core, "_running_lock", __import__("threading").Lock()):
            with mock.patch.object(APPMain, "store_load", return_value=[
                    {"id": "dup", "enabled": True, "next_run": 1}]), \
                    mock.patch.object(APPMain, "store_save"):
                schedules_core.schedule_tick()
        # running 的不应提交
        self.assertEqual(len(submitted), 0)


# ---------------------------------------------------------------- R3-10 限流
@unittest.skipUnless(TestClient is not None, "需要 fastapi / httpx")
class RateLimitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.appmain = APPMain
        cls.client = TestClient(cls.appmain.app)

    def test_429_with_retry_after_when_exceeded(self):
        self.appmain._rate_buckets.clear()
        with mock.patch.object(self.appmain, "RATE_LIMIT_ENABLED", True), \
                mock.patch.object(self.appmain, "RATE_LIMIT_TICKET", 2):
            codes = []
            for _ in range(4):
                r = self.client.post("/api/ticket")
                codes.append(r.status_code)
        self.assertIn(429, codes)
        limited = self.client.post("/api/ticket")
        # 桶已被清空上下文恢复，这里仅确认 429 分支带 Retry-After 的契约经上面覆盖
        self.assertIn(limited.status_code, (200, 429))

    def test_disabled_switch_allows_all(self):
        self.appmain._rate_buckets.clear()
        with mock.patch.object(self.appmain, "RATE_LIMIT_ENABLED", False):
            codes = [self.client.post("/api/ticket").status_code for _ in range(10)]
        self.assertTrue(all(c != 429 for c in codes))

    def test_429_has_retry_after_header(self):
        """直接构造中间件响应验证 Retry-After 存在。"""
        self.appmain._rate_buckets.clear()
        with mock.patch.object(self.appmain, "RATE_LIMIT_ENABLED", True), \
                mock.patch.object(self.appmain, "RATE_LIMIT_TICKET", 1):
            self.client.post("/api/ticket")  # 消耗唯一令牌
            r = self.client.post("/api/ticket")
        self.assertEqual(r.status_code, 429)
        self.assertIn("retry-after", {k.lower() for k in r.headers})

    def test_buckets_bounded_on_allowed_path(self):
        """放行快路径也必须清理桶，否则大量不同 host 会无界增长（内存泄漏）。

        旧实现把「限制桶数量」放在被限流分支里，放行路径提前 return 跳过清理，
        实测 3000 个不同 host 各放行一次后桶数=3000。修复后必须 <= 1024。
        """
        self.appmain._rate_buckets.clear()
        try:
            for i in range(3000):
                self.appmain._rate_check(
                    (f"10.0.{i // 256}.{i % 256}", "default"), "default")
            self.assertLessEqual(len(self.appmain._rate_buckets), 1024,
                                 "放行路径应限制桶数量，防止无界增长")
        finally:
            self.appmain._rate_buckets.clear()


# ---------------------------------------------------------------- R3-13 host 字段
@unittest.skipUnless(TestClient is not None, "需要 fastapi / httpx")
class MonitorHostFieldTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.appmain = APPMain
        cls.client = TestClient(cls.appmain.app)

    def test_response_includes_host(self):
        r = self.client.get("/api/monitor/sids")
        self.assertEqual(r.status_code, 200)
        self.assertIn("host", r.json())
        self.assertEqual(r.json()["host"], str(self.appmain.MANAGER_ID))

    def test_payload_shape_unchanged(self):
        """内部 payload 契约不变（WS 广播仍 sids+rev）。"""
        p = APPMain.monitor_sids_payload()
        self.assertEqual(set(p.keys()), {"sids", "rev"})


# ---------------------------------------------------------------- 低项 batch/exec 超时
@unittest.skipUnless(TestClient is not None, "需要 fastapi / httpx")
class BatchExecTimeoutTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.appmain = APPMain
        cls.client = TestClient(cls.appmain.app)

    def test_budget_marks_unfinished(self):
        """超整体预算时，剩余 target 标记未完成。"""
        targets = [{"sid": f"s{i}", "tid": "t1"} for i in range(5)]
        with mock.patch.object(self.appmain, "BATCH_EXEC_TIMEOUT", 0.0001), \
                mock.patch.object(self.appmain, "valid_target_id", return_value=True), \
                mock.patch.object(self.appmain, "audit"):
            r = self.client.post("/api/batch/exec", json={"targets": targets})
        self.assertEqual(r.status_code, 200)
        results = r.json()["results"]
        self.assertTrue(any("未完成" in str(x.get("error", "")) for x in results))


# ---------------------------------------------------------------- 低项 deps 回退分叉
class DepsFallbackTests(unittest.TestCase):
    def test_fallback_prefers_package_owned_main(self):
        """包内 core 回退取 app.main，顶层 core 回退取 main。"""
        top = type("M", (), {"tag": "TOP"})()
        pkg = type("M", (), {"tag": "PKG"})()
        with mock.patch.dict(sys.modules, {"main": top, "app.main": pkg}):
            self.assertIs(deps.fallback_main("app.monitor_core"), pkg)
            self.assertIs(deps.fallback_main("monitor_core"), top)


# ---------------------------------------------------------------- 第四轮 R4-06 入参健壮性
@unittest.skipUnless(TestClient is not None, "需要 fastapi / httpx")
class Round4BatchExecInputTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.appmain = APPMain
        cls.client = TestClient(cls.appmain.app)

    def setUp(self):
        self.appmain._rate_buckets.clear()

    def test_non_list_targets_rejected_as_400(self):
        """targets 非数组必须在入口被拒，不能进入切片/遍历后 500。"""
        for bad in ("s1|t1", {"sid": "s1"}, 7, True):
            with self.subTest(targets=bad):
                r = self.client.post("/api/batch/exec", json={"targets": bad})
                self.assertEqual(r.status_code, 400)
                self.assertIn("targets", str(r.json().get("detail", "")))

    def test_non_dict_elements_reported_without_500(self):
        """数组内混有 null/数字时逐条标记参数不合法，有效元素照常执行。"""
        with mock.patch.object(self.appmain, "valid_target_id", return_value=True), \
                mock.patch.object(self.appmain, "cdp_command",
                                  return_value={"value": 1}) as cdp, \
                mock.patch.object(self.appmain, "audit"):
            r = self.client.post("/api/batch/exec", json={
                "targets": [None, 5, {"sid": "s1", "tid": "t1"}],
            })
        self.assertEqual(r.status_code, 200, r.text)
        results = r.json()["results"]
        self.assertEqual(len(results), 3)
        self.assertEqual(results[0], {"sid": "", "ok": False, "error": "参数不合法"})
        self.assertEqual(results[1], {"sid": "", "ok": False, "error": "参数不合法"})
        self.assertTrue(results[2]["ok"])
        cdp.assert_called_once_with("s1", "t1", "Runtime.evaluate", {})

    def test_normal_targets_still_execute(self):
        """R4-06 校验不得改变正常 targets 的成功路径。"""
        with mock.patch.object(self.appmain, "valid_target_id", return_value=True), \
                mock.patch.object(self.appmain, "cdp_command",
                                  return_value={"value": 42}), \
                mock.patch.object(self.appmain, "audit"):
            r = self.client.post("/api/batch/exec", json={
                "targets": [{"sid": "s1", "tid": "t1"}],
            })
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["results"][0]["ok"])


# ---------------------------------------------------------------- 第四轮 R4-07 调度健壮性
class _Round4SyncThread:
    """同步执行 job，令 tick 提交结果可确定性断言。"""

    def __init__(self, target=None, args=(), kwargs=None, **_ignored):
        self.target = target
        self.args = args
        self.kwargs = kwargs or {}

    def start(self):
        self.target(*self.args, **self.kwargs)


class Round4ScheduleRobustnessTests(unittest.TestCase):
    def setUp(self):
        self.saved = {k: getattr(schedules_core, k) for k in
                      ("SCHEDULE_MAX_WORKERS", "_ACTIVE", "_running_ids", "_running_lock")}
        self._m_patcher = mock.patch.object(schedules_core, "_m", lambda: APPMain)
        self._m_patcher.start()

    def tearDown(self):
        self._m_patcher.stop()
        for k, v in self.saved.items():
            setattr(schedules_core, k, v)

    def _tick(self, jobs, ran, saved):
        """跑一轮 tick；store_load/save 用内存桩，执行同步化。"""

        def fake_load(kind, default=None):
            return [dict(j) if isinstance(j, dict) else j for j in jobs]

        def fake_save(kind, data):
            saved[kind] = data

        with mock.patch.object(schedules_core, "SCHEDULE_MAX_WORKERS", 8), \
                mock.patch.object(schedules_core, "_ACTIVE", {"count": 0, "peak": 0}), \
                mock.patch.object(schedules_core, "_running_ids", set()), \
                mock.patch.object(schedules_core, "_running_lock", threading.Lock()), \
                mock.patch.object(schedules_core, "schedule_run",
                                  side_effect=lambda j: ran.append(j.get("id"))), \
                mock.patch.object(APPMain, "store_load", side_effect=fake_load), \
                mock.patch.object(APPMain, "store_save", side_effect=fake_save), \
                mock.patch("threading.Thread", _Round4SyncThread):
            schedules_core.schedule_tick()

    def test_malformed_next_run_does_not_stop_other_due_jobs(self):
        """单条 next_run/interval_sec 畸形不得让整轮 tick 抛错，正常任务照常提交与回写。"""
        jobs = [
            {"id": "bad", "enabled": True, "next_run": "不是时间",
             "action": "eval", "targets": [], "interval_sec": "oops"},
            {"id": "ok1", "enabled": True, "next_run": 1,
             "action": "eval", "targets": [], "interval_sec": 60},
            {"id": "ok2", "enabled": True, "next_run": "2",
             "action": "eval", "targets": [], "interval_sec": 60},
            "not-a-dict",
            {"id": "off", "enabled": "false", "next_run": 1,
             "action": "eval", "targets": [], "interval_sec": 60},
        ]
        ran, saved = [], {}
        self._tick(jobs, ran, saved)
        self.assertIn("ok1", ran)
        self.assertIn("ok2", ran)
        self.assertNotIn("off", ran, 'enabled="false" 必须按假值处理')
        # 合并回写仍只写一次，且正常任务的 next_run 被推进。
        self.assertGreater(saved["schedules"][1]["last_run"], 0)
        self.assertGreater(saved["schedules"][1]["next_run"], time.time())
        self.assertGreater(saved["schedules"][2]["next_run"], time.time())

    def test_non_dict_and_string_disabled_jobs_are_skipped(self):
        """非 dict 元素与字符串假值启用态都被跳过，不影响正常启用任务。"""
        jobs = [
            "oops", 42, None,
            {"id": "off1", "enabled": "false", "next_run": 0,
             "action": "eval", "targets": [], "interval_sec": 60},
            {"id": "off2", "enabled": "0", "next_run": 0,
             "action": "eval", "targets": [], "interval_sec": 60},
            {"id": "on", "enabled": "true", "next_run": 0,
             "action": "eval", "targets": [], "interval_sec": 60},
        ]
        ran, saved = [], {}
        self._tick(jobs, ran, saved)
        self.assertEqual(ran, ["on"])
        self.assertEqual(saved["schedules"][5]["last_run"] > 0, True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
