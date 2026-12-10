"""后端第 2 批（M-21 / M-22 / M-23 / M-24）的最小契约测试。

验证的是「真实执行路径」契约，不是源码字符串（除明确标注的防回归断言）：
  - M-21：Docker 指标采集与诊断收集在池线程执行；audit_async 的 ContextVar
    去重语义不变、IO 在池线程完成；同步 audit() 写完即返回
  - M-22：远端聚合并发执行、限流生效、单台失败不影响其余主机
  - M-23：put 热路径零磁盘 IO、节流落盘、DT_CACHE_DISK_MAX 预算截断
  - M-24：ws_pump_cleanup 先关上游再限时 join，泵线程在超时内退出

沿用既有隔离模式：导入 main 前 mock docker.from_env 与 Thread.start，
绝不触碰真实 Docker / 运行实例。

运行：python -m unittest test_backend_batch2 -v
"""

import asyncio
import importlib
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent
DATA_TMP = tempfile.mkdtemp(prefix="cdp-batch2-test-")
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
import devtools_core  # noqa: E402  （必须在 main 之后导入）
import store_core  # noqa: E402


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
        for mod in (devtools_core, store_core):
            self.patch(mod, "_m", lambda: APPMain)


@unittest.skipUnless(TestClient is not None, "需要安装 fastapi / httpx")
class MetricsOffLoopTests(_PatchedMainTest):
    """M-21：/api/metrics 的 Docker 调用必须发生在事件循环线程之外。"""

    def _stats_payload(self):
        return {
            "cpu_stats": {"cpu_usage": {"total_usage": 200, "percpu_usage": [1, 2]},
                          "system_cpu_usage": 1000},
            "precpu_stats": {"cpu_usage": {"total_usage": 100}, "system_cpu_usage": 900},
            "memory_stats": {"usage": 500, "limit": 1000},
        }

    def test_01_docker_calls_run_off_event_loop(self):
        threads = []

        def fake_stats(stream=False):
            threads.append(threading.current_thread() is threading.main_thread())
            return self._stats_payload()

        container = mock.MagicMock()
        container.stats.side_effect = fake_stats
        client = mock.MagicMock()
        client.containers.get.return_value = container
        self.patch(APPMain, "client", client)
        self.patch(APPMain, "INSTANCES", {"s1": {"sid": "s1", "container_id": "cid-1"}})

        result = asyncio.run(APPMain.api_metrics())

        self.assertEqual(len(threads), 1, "每个实例恰好采集一次")
        self.assertFalse(threads[0], "Docker stats 必须在非事件循环线程执行")
        entry = result["metrics"][0]
        self.assertEqual(entry["sid"], "s1")
        self.assertEqual(entry["mem_pct"], 50.0)

    def test_02_instance_diag_collects_off_event_loop(self):
        threads = []

        def fake_diag(container_id):
            threads.append(threading.current_thread() is threading.main_thread())
            return {"files": {}}

        self.patch(APPMain, "container_diag_files", fake_diag)
        self.patch(APPMain, "manager_network", lambda: "cdp-net")
        client = mock.MagicMock()
        client.containers.get.return_value.attrs = {
            "NetworkSettings": {"Networks": {"cdp-net": {}}}
        }
        self.patch(APPMain, "client", client)
        self.patch(APPMain, "get_instance", lambda sid: {"container_id": "cid-1"})
        # docker.errors.NotFound 的 except 分支需要真实 docker 模块存在
        result = asyncio.run(APPMain.api_instance_diag("s1"))

        self.assertEqual(len(threads), 1)
        self.assertFalse(threads[0], "诊断的容器查询必须离开事件循环线程")
        self.assertEqual(result["manager_network"], "cdp-net")
        self.assertEqual(result["container_networks"], ["cdp-net"])

    def test_03_audit_async_writes_off_loop_and_dedup_flag_works(self):
        threads = []
        real_save = APPMain._save_json

        def spy_save(path, data):
            threads.append(threading.current_thread() is threading.main_thread())
            return real_save(path, data)

        self._bind_core_modules()
        self.patch(APPMain, "_save_json", spy_save)

        async def _call():
            self.assertFalse(APPMain.AUDIT_DONE.get())
            await APPMain.audit_async("t.x", sid="s1")
            self.assertTrue(APPMain.AUDIT_DONE.get(), "AUDIT_DONE 必须在协程上下文置位")
            APPMain.AUDIT_DONE.set(False)

        asyncio.run(_call())

        self.assertEqual(len(threads), 1)
        self.assertFalse(threads[0], "审计的 JSON 落盘必须离开事件循环线程")
        rows = APPMain.store_load("audit", [])
        self.assertIn("t.x", [r.get("action") for r in rows])

    def test_04_sync_audit_still_writes_before_return(self):
        self._bind_core_modules()
        APPMain.store_save("audit", [])
        APPMain.audit("t.sync", sid="s2")
        rows = APPMain.store_load("audit", [])
        self.assertIn("t.sync", [r.get("action") for r in rows], "同步版本返回时必须已写盘")


@unittest.skipUnless(TestClient is not None, "需要安装 fastapi / httpx")
class RemoteAggregateTests(_PatchedMainTest):
    """M-22：聚合并发 + 限流 + 单台失败降级。"""

    def setUp(self):
        super().setUp()
        self._bind_core_modules()
        self.patch(APPMain, "sync_instances", lambda: None)
        self.patch(APPMain, "list_profiles", lambda: [])
        self.patch(APPMain, "to_view", lambda item, request: {"sid": item["sid"]})
        self.patch(APPMain, "remote_view",
                   lambda host, view, request: {"sid": view["sid"], "host": host["id"]})
        self.patch(APPMain, "INSTANCES", {})
        self.hosts = [
            {"id": "a", "name": "A", "base": "http://a", "key": ""},
            {"id": "b", "name": "B", "base": "http://b", "key": ""},
            {"id": "c", "name": "C", "base": "http://c", "key": ""},
        ]
        self._active = 0
        self._active_lock = threading.Lock()
        self._max_active = 0

    def _make_remote_request(self, ok_ids, delay):
        def remote_request(host, path, method="GET", payload=None, timeout=30.0):
            with self._active_lock:
                self._active += 1
                self._max_active = max(self._max_active, self._active)
            try:
                time.sleep(delay)
                if host["id"] not in ok_ids:
                    raise RuntimeError("boom-" + host["id"])
                body = json.dumps({"instances": {host["id"] + "1": {"sid": host["id"] + "1"}}})
                return 200, body.encode("utf-8"), {}
            finally:
                with self._active_lock:
                    self._active -= 1
        return remote_request

    def test_01_concurrent_fetch_failures_isolated(self):
        self.patch(APPMain, "REMOTE_HOSTS", list(self.hosts))
        self.patch(APPMain, "remote_request", self._make_remote_request({"a", "c"}, 0.3))

        started = time.monotonic()
        payload = asyncio.run(APPMain.build_list_payload(SimpleNamespace()))
        elapsed = time.monotonic() - started

        self.assertEqual(sorted(payload["instances"]), ["a1", "c1"],
                         "失败的主机不应影响其余主机返回")
        self.assertEqual([e["host"] for e in payload["host_errors"]], ["b"])
        self.assertIn("boom-b", payload["host_errors"][0]["error"])
        self.assertGreaterEqual(self._max_active, 2, "三台主机应并发拉取")
        self.assertLess(elapsed, 1.0, f"并发后耗时约等于最慢单台，实测 {elapsed:.2f}s（串行为 0.9s+）")

    def test_02_semaphore_limits_concurrency(self):
        self.patch(APPMain, "REMOTE_HOSTS", list(self.hosts))
        self.patch(APPMain, "remote_fetch_semaphore", asyncio.Semaphore(1))
        self.patch(APPMain, "remote_request", self._make_remote_request({"a", "b", "c"}, 0.15))

        payload = asyncio.run(APPMain.build_list_payload(SimpleNamespace()))

        self.assertEqual(self._max_active, 1, "信号量为 1 时不得出现并发拉取")
        self.assertEqual(sorted(payload["instances"]), ["a1", "b1", "c1"])


class DtPersistFlushTests(_PatchedMainTest):
    """M-23：put 热路径零 IO、节流落盘、磁盘预算截断。"""

    def setUp(self):
        super().setUp()
        self._bind_core_modules()
        f = devtools_core._dt_persist_path()
        if f.exists():
            f.unlink()
        devtools_core._dt_event_cache.clear()
        devtools_core._dt_body_cache.clear()
        with devtools_core._dt_persist_lock:
            devtools_core._dt_persist_dirty[0] = False
            devtools_core._dt_persist_last[0] = 0.0

    def test_01_put_is_zero_io_hot_path(self):
        devtools_core._dt_event_put(
            (9401, "T"),
            json.dumps({"method": "Network.requestWillBeSent", "params": {"requestId": "r1"}}),
        )
        self.assertFalse(devtools_core._dt_persist_path().exists(),
                         "put 热路径不得写盘（磁盘 IO 必须移出事件泵线程）")
        self.assertTrue(devtools_core._dt_persist_dirty[0])

    def test_02_flush_if_due_writes_and_clears_dirty(self):
        devtools_core._dt_event_put((9402, "T"), "{}")
        devtools_core._dt_persist_last[0] = devtools_core._time.monotonic() - 120
        self.assertTrue(devtools_core._dt_persist_flush_if_due())
        self.assertTrue(devtools_core._dt_persist_path().exists())
        self.assertFalse(devtools_core._dt_persist_dirty[0], "落盘后应清脏标记")
        self.assertFalse(devtools_core._dt_persist_flush_if_due(), "不脏且间隔未到不得重复落盘")

    def test_03_disk_budget_truncates_oldest_target(self):
        budget = 2000
        old, new = (9403, "T-OLD"), (9404, "T-NEW")
        devtools_core._dt_body_put(old, "rid-old", {"body": "x" * 3000, "base64Encoded": False})
        devtools_core._dt_body_put(new, "rid-new", {"body": "y" * 500, "base64Encoded": False})
        devtools_core._dt_event_put(old, "{}")
        devtools_core._dt_event_put(new, "{}")
        with mock.patch.object(devtools_core, "DT_CACHE_DISK_MAX", budget):
            self.assertTrue(devtools_core._dt_persist_flush_now())
        path = devtools_core._dt_persist_path()
        self.assertLessEqual(path.stat().st_size, budget + 512, "缓存文件必须受预算硬约束")
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertNotIn("9403:T-OLD", data["bodies"], "超预算时最旧 target 的 body 先丢")
        self.assertIn("9404:T-NEW", data["bodies"], "最新 target 的 body 必须保留")
        self.assertEqual(data["bodies"]["9404:T-NEW"]["rid-new"]["body"], "y" * 500)

    def test_04_budget_default_is_32mb(self):
        self.assertEqual(devtools_core.DT_CACHE_DISK_MAX, 32 * 1024 * 1024)


class WsPumpCleanupTests(_PatchedMainTest):
    """M-24：先关上游让阻塞 recv 返回，泵线程在 join 超时内退出。"""

    class FakeUpstream:
        def __init__(self):
            self._rx, self._tx = socket.socketpair()
            self.closed = False

        def recv(self):
            data = self._rx.recv(1024)
            if not data:
                return None  # 对端已关闭，模拟真实 recv 行为
            return data

        def close(self):
            self.closed = True
            for s in (self._rx, self._tx):
                try:
                    s.close()
                except Exception:
                    pass

    def test_01_cleanup_joins_pump_within_timeout(self):
        upstream = self.FakeUpstream()
        stop = threading.Event()

        def pump():
            while not stop.is_set():
                try:
                    raw = upstream.recv()
                except Exception:
                    break
                if raw is None:
                    break

        t = threading.Thread(target=pump, daemon=True)
        t.start()
        started = time.monotonic()
        asyncio.run(APPMain.ws_pump_cleanup(stop, t, upstream))
        elapsed = time.monotonic() - started

        self.assertTrue(upstream.closed, "收尾必须关闭上游，让阻塞的 recv 立即返回")
        self.assertFalse(t.is_alive(), "泵线程必须在 join(1s) 超时内退出")
        self.assertLess(elapsed, 2.0, f"收尾不得长时间卡事件循环，实测 {elapsed:.2f}s")

    def test_02_cleanup_tolerates_missing_thread_and_upstream(self):
        stop = threading.Event()
        # 线程 / 上游缺失（建连失败路径）不得抛异常
        asyncio.run(APPMain.ws_pump_cleanup(stop, None, None))
        done = threading.Event()
        t = threading.Thread(target=done.set, daemon=True)
        t.start()
        done.wait(1)
        asyncio.run(APPMain.ws_pump_cleanup(stop, t, None))

    def test_03_all_ws_routes_use_cleanup(self):
        """防回归：5 条 WS 透传路由的收尾都必须走 ws_pump_cleanup。"""
        src = (ROOT / "app" / "main.py").read_text(encoding="utf-8")
        for route in ("ws_cast", "remote_ws_proxy", "cdp_devtools_ws",
                      "novnc_ws_proxy", "ws_inspect"):
            start = src.index("async def " + route + "(")
            end = src.find("\n@app.", start + 10)
            if end < 0:
                end = len(src)
            block = src[start:end]
            self.assertIn("ws_pump_cleanup", block, route)


if __name__ == "__main__":
    # 此前缺这一段：直接 `python test_backend_batch2.py` 会零输出、退出码 0，
    # 批量跑测试时极易被当成「跑过了」。与其它套件统一用 unittest.main()。
    unittest.main()
