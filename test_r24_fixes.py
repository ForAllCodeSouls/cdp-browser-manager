"""第 24 轮：韧性、重试、熔断与离线兜底回归。

覆盖：元数据请求禁降级重定向与响应大小上限、下载总时限与体积上限、已安装版本降序、
水位自动排空尊重空闲 TTL、配置并发更新不丢字段且落盘失败显式报错。
"""

import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "app"))

import app.main as main  # noqa: E402,F401
from app import browser_fetch as bf  # noqa: E402
from app import resilience_core as rc  # noqa: E402


class _Resp:
    def __init__(self, chunks, headers=None):
        self._chunks = list(chunks)
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self, n=-1):
        if not self._chunks:
            return b""
        return self._chunks.pop(0)


class DownloadHardeningTests(unittest.TestCase):
    def test_http_get_uses_https_only_redirect_and_caps_size(self):
        seen = {}

        def fake_build(handler):
            seen["handler"] = handler
            return mock.MagicMock()

        with mock.patch.object(bf.urllib.request, "build_opener", fake_build):
            fake = mock.MagicMock()
            fake.open.return_value = _Resp([b"{}"], headers={})
            seen["handler"] = None
            with mock.patch.object(bf.urllib.request, "build_opener", lambda h: (seen.__setitem__("handler", h), fake)[1]):
                self.assertEqual(bf._http_get("https://x/meta.json"), b"{}")
        self.assertIsInstance(seen["handler"], bf._HttpsOnlyRedirect, "_http_get 必须使用禁降级 opener")

        class _FakeOpener:
            def open(self, req, timeout=None):
                return _Resp([b"x" * 50, b"y" * 50], headers={})

        with mock.patch.object(bf.urllib.request, "build_opener", lambda h: _FakeOpener()), \
                mock.patch.object(bf, "_META_MAX_BYTES", 10):
            with self.assertRaises(ValueError):
                bf._http_get("https://x/meta.json")

    def _run_download(self, resp_factory, max_bytes=8):
        tmp = Path(tempfile.mkdtemp(prefix="cdp-r24-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        calls = []

        class _Opener:
            def open(self, req, timeout=None):
                calls.append(timeout)
                return resp_factory()

        with mock.patch.object(bf.urllib.request, "build_opener", lambda h: _Opener()), \
                mock.patch.object(bf, "_ZIP_MAX_BYTES", max_bytes):
            try:
                bf.download_zip("https://x/a.zip", tmp / "a.zip", timeout=1)
            except Exception as e:  # noqa: BLE001
                return type(e), str(e), tmp
        return None, "", tmp

    def test_download_zip_rejects_oversize_stream_and_leaves_no_part(self):
        typ, msg, tmp = self._run_download(
            lambda: _Resp([b"abcd", b"efgh", b"ijkl"], headers={}), max_bytes=6)
        self.assertIs(typ, ValueError, msg)
        self.assertFalse((tmp / "a.zip.part").exists(), "超限中断后应清理 .part 临时文件")
        self.assertFalse((tmp / "a.zip").exists())

    def test_download_zip_rejects_declared_oversize_before_reading(self):
        typ, msg, tmp = self._run_download(
            lambda: _Resp([b"x"], headers={"Content-Length": "999999"}), max_bytes=6)
        self.assertIs(typ, ValueError, msg)

    def test_download_zip_total_deadline_aborts_slow_stream(self):
        tmp = Path(tempfile.mkdtemp(prefix="cdp-r24t-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        reads = []

        class _Opener:
            def open(self, req, timeout=None):
                return _Resp([b"a" * 4, b"b" * 4], headers={})

        orig_read = _Resp.read

        def tracked_read(self, n=-1):
            reads.append(n)
            return orig_read(self, n)

        # monotonic 每次调用前进 1000s：第一次算截止时间、第二次循环判断即超时
        real = time.monotonic
        state = {"n": 0}

        def fake_mono():
            state["n"] += 1
            return real() + state["n"] * 1000

        with mock.patch.object(bf.urllib.request, "build_opener", lambda h: _Opener()), \
                mock.patch.object(_Resp, "read", tracked_read), \
                mock.patch.object(bf.time, "monotonic", fake_mono):
            with self.assertRaises(TimeoutError):
                bf.download_zip("https://x/slow.zip", tmp / "s.zip", timeout=1)
        self.assertEqual(reads, [], "超过总时限后不应再继续读取响应体")
        self.assertFalse((tmp / "s.zip").exists())
        self.assertFalse((tmp / "s.zip.part").exists())

    def test_list_installed_descending(self):
        with tempfile.TemporaryDirectory() as d:
            for ver in ("99.0.0.1", "101.0.0.2", "100.0.0.3"):
                (Path(d) / "full" / ver).mkdir(parents=True)
            rows = bf.list_installed(d)
            vers = [r["version"] for r in rows]
            self.assertEqual(vers, ["101.0.0.2", "100.0.0.3", "99.0.0.1"], "最新版本应排在最前")


class _InlineThread:
    """测试用：start() 时同步执行 target，不真正起线程。"""

    def __init__(self, target=None, args=(), kwargs=None, daemon=None, name=None, **kw):
        self._t, self._a, self._k = target, args, kwargs or {}

    def start(self):
        self._t(*self._a, **self._k)


class ResilienceR24Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="cdp-r24r-"))
        self._pd = mock.patch.object(main, "DATA_DIR", self.tmp)
        self._pd.start()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.addCleanup(self._pd.stop)
        rc.load_config()

    def test_check_once_drain_respects_idle_ttl(self):
        calls = []

        def fake_drain(force=False, limit=None):
            calls.append(force)
            return {"stopped": []}

        with mock.patch.object(rc, "memory_state", return_value={"level": "reject", "pct": 99}), \
                mock.patch.object(rc, "disk_state", return_value={"level": "ok", "pct": 5}), \
                mock.patch.object(rc, "drain_idle", side_effect=fake_drain):
            rc.check_once()
        self.assertEqual(calls, [False], "水位排空不得用 force=True 跳过空闲判断")

    def test_concurrent_config_updates_do_not_lose_fields(self):
        real_path = rc._config_path

        def slow_path():
            p = real_path()
            time.sleep(0.02)
            return p

        errors = []

        def worker(patch):
            try:
                rc.update_config(patch)
            except Exception as e:  # noqa: BLE001
                errors.append(e)

        with mock.patch.object(rc, "_config_path", slow_path):
            t1 = threading.Thread(target=worker, args=({"batch_concurrency": 7},))
            t2 = threading.Thread(target=worker, args=({"disk_max_mb": 1024},))
            t1.start(); t2.start(); t1.join(5); t2.join(5)
        self.assertEqual(errors, [])
        saved = json.loads((self.tmp / rc.CONFIG_NAME).read_text(encoding="utf-8"))
        self.assertEqual(saved["batch_concurrency"], 7)
        self.assertEqual(saved["disk_max_mb"], 1024, "并发更新不得丢失另一方的字段")
        self.assertEqual(rc.load_config()["batch_concurrency"], 7)
        self.assertFalse(list(self.tmp.glob("*.tmp")))

    def test_update_config_persist_failure_is_explicit(self):
        with mock.patch.object(rc, "_config_path", return_value=self.tmp / "no_dir" / "x.json"):
            # 把父目录做成普通文件，mkdir 失败
            (self.tmp / "no_dir").write_text("x", encoding="utf-8")
            from fastapi import HTTPException
            with self.assertRaises(HTTPException) as cm:
                rc.update_config({"batch_concurrency": 5})
        self.assertEqual(cm.exception.status_code, 500, "落盘失败应显式返回错误而不是假装成功")

    def test_threshold_order_enforced(self):
        out = rc.update_config({"mem_warn_pct": 95, "mem_drain_pct": 40, "mem_reject_pct": 50})
        self.assertLessEqual(out["mem_warn_pct"], out["mem_drain_pct"])
        self.assertLessEqual(out["mem_drain_pct"], out["mem_reject_pct"])

    def test_batch_gate_waits_in_worker_thread(self):
        """满槽等待必须投到工作线程：写在 async 中间件里会阻塞事件循环（旧实现）。"""
        called = []

        async def fake_pool(func, *a, **kw):
            called.append(func)
            return False

        from fastapi.testclient import TestClient
        client = TestClient(main.app)
        with mock.patch.object(rc, "run_in_threadpool", side_effect=fake_pool):
            r = client.post("/api/batch/exec", json={})
        self.assertEqual(r.status_code, 429)
        self.assertEqual(r.json().get("detail"), "批量任务繁忙，请稍后重试")
        self.assertEqual(called, [rc.acquire_batch_slot], "获取槽位必须经 run_in_threadpool")

    def test_ephemeral_unnamed_restart_chain_shares_rate_limit(self):
        """无名 ephemeral 实例重建成新 sid 后，再次退出仍须计入同一限频桶。"""
        rc._restart_keys.clear(); rc._restart_handled.clear(); rc._restart_stamps.clear()
        self.addCleanup(rc._restart_keys.clear)
        self.addCleanup(rc._restart_handled.clear)
        patchers = [
            mock.patch.dict(rc._cfg, {"auto_restart": True, "auto_restart_max": 1}),
            mock.patch.object(main, "_lr", return_value=type("LR", (), {"is_local": lambda s: False})()),
            mock.patch.object(main, "audit", lambda *a, **k: None),
            mock.patch.object(main, "start_browser_instance"),
            mock.patch.object(rc.uuid, "uuid4", side_effect=lambda: "new-sid-1"),
            mock.patch.object(rc.threading, "Thread", _InlineThread),
        ]
        for p in patchers:
            p.start()
        try:
            start = main.start_browser_instance
            item = {"profile_mode": "ephemeral", "browser_mode": "full"}
            self.assertTrue(rc.note_unexpected_exit("sidA", item))
            self.assertEqual(start.call_count, 1)
            self.assertEqual(start.call_args[0][0], "new-sid-1")
            self.assertFalse(rc.note_unexpected_exit("new-sid-1", item),
                             "替代实例再退出必须沿用原限频桶，不能无限拉起")
            self.assertEqual(start.call_count, 1)
        finally:
            for p in reversed(patchers):
                p.stop()

    def test_duplicate_exit_report_is_deduped(self):
        """同一退出事件被重复上报时只拉起一次。"""
        rc._restart_keys.clear(); rc._restart_handled.clear(); rc._restart_stamps.clear()
        self.addCleanup(rc._restart_handled.clear)
        before = dict(rc._cfg)
        self.addCleanup(lambda: (rc._cfg.clear(), rc._cfg.update(before)))
        rc._cfg["auto_restart"] = True
        rc._cfg["auto_restart_max"] = 5
        lr = type("LR", (), {"is_local": lambda self: False})()
        with mock.patch.object(main, "_lr", return_value=lr), \
                mock.patch.object(main, "audit", lambda *a, **k: None), \
                mock.patch.object(rc.threading, "Thread") as thr:
            item = {"profile_mode": "ephemeral", "browser_mode": "full"}
            self.assertTrue(rc.note_unexpected_exit("sidDup", item))
            self.assertFalse(rc.note_unexpected_exit("sidDup", item), "同一 sid 短窗口重复上报应去重")
            self.assertEqual(thr.call_count, 1)

    def test_graceful_shutdown_does_not_block_on_cfg_lock(self):
        """信号/退出路径不得取 _cfg_lock：其它线程持锁时 graceful_shutdown 仍须立即返回。"""
        rc._shutdown_done = False
        self.addCleanup(lambda: setattr(rc, "_shutdown_done", False))
        holding = threading.Event()
        release = threading.Event()

        def holder():
            with rc._cfg_lock:
                holding.set()
                release.wait(3)

        t = threading.Thread(target=holder, daemon=True)
        t.start()
        self.assertTrue(holding.wait(2))
        lr = type("LR", (), {"is_local": lambda self: True, "cleanup_all_local": lambda self: None})()
        try:
            with mock.patch.object(rc, "prune_disposable", return_value={}), \
                    mock.patch.object(main, "_lr", return_value=lr), \
                    mock.patch.object(main, "audit", lambda *a, **k: None):
                done = []

                def run():
                    rc.graceful_shutdown()
                    done.append(1)

                g = threading.Thread(target=run, daemon=True)
                g.start()
                g.join(1.0)
                self.assertEqual(done, [1], "graceful_shutdown 不应等待 _cfg_lock")
        finally:
            release.set()
            t.join(2)


_mc = "a" * 32


class SchedulesR24Tests(unittest.TestCase):
    """调度器：持久化领取、逐条启动、审计隔离、eval 预算与 cron 失败可追溯。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="cdp-r24s-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self._pd = mock.patch.object(main, "DATA_DIR", self.tmp)
        self._pd.start()
        self.addCleanup(self._pd.stop)
        from app import schedules_core as sc
        self.sc = sc
        self._saved = {k: getattr(sc, k) for k in
                       ("SCHEDULE_MAX_WORKERS", "_ACTIVE", "_running_ids", "_running_lock")}
        self.addCleanup(self._restore)

    def _restore(self):
        for k, v in self._saved.items():
            setattr(self.sc, k, v)

    def _tick(self, store, ran, save_ok=True, start_fail_once=()):
        sc = self.sc
        fails = list(start_fail_once)

        class _Thread:
            def __init__(self, target=None, args=(), daemon=None, name=None, **kw):
                self._name = name or ""
                self._t = (target, args)

            def start(self):
                for f in list(fails):
                    if f in self._name:
                        fails.remove(f)
                        raise RuntimeError("can't start new thread")
                self._t[0](*self._t[1])

        def fake_load(kind, default=None):
            return [dict(j) if isinstance(j, dict) else j for j in store["schedules"]]

        def fake_save(kind, data):
            if not save_ok:
                return False
            store["schedules"] = [dict(j) if isinstance(j, dict) else j for j in data]
            return True

        with mock.patch.object(sc, "SCHEDULE_MAX_WORKERS", 8), \
                mock.patch.object(sc, "_ACTIVE", {"count": 0, "peak": 0}), \
                mock.patch.object(sc, "_running_ids", set()), \
                mock.patch.object(sc, "_running_lock", threading.Lock()), \
                mock.patch.object(sc, "_m", lambda: main), \
                mock.patch.object(sc, "schedule_run", side_effect=lambda j: ran.append(j.get("id"))), \
                mock.patch.object(main, "store_load", side_effect=fake_load), \
                mock.patch.object(main, "store_save", side_effect=fake_save), \
                mock.patch.object(sc.threading, "Thread", _Thread):
            sc.schedule_tick()

    def _job(self, jid):
        return {"id": jid, "enabled": True, "next_run": 1, "action": "eval",
                "targets": [], "interval_sec": 60}

    def test_store_save_failure_does_not_execute_and_releases_slot(self):
        store = {"schedules": [self._job("j1")]}
        ran = []
        self._tick(store, ran, save_ok=False)
        self.assertEqual(ran, [], "调度字段未成功落盘时不得执行（否则下轮 tick 重复触发）")
        self.assertEqual(self.sc._ACTIVE["count"], 0)
        self.assertEqual(store["schedules"][0]["next_run"], 1, "未执行则到期时间保持原值")

    def test_thread_start_failure_continues_other_jobs_and_rearms(self):
        store = {"schedules": [self._job("j1"), self._job("j2")]}
        ran = []
        # 只让第一个任务（j1）的线程启动失败一次
        self._tick(store, ran, start_fail_once=["sched-job-j1"])
        self.assertIn("j2", ran, "一条任务线程启动失败不得跳过其余任务")
        self.assertNotIn("j1", ran)
        by_id = {j["id"]: j for j in store["schedules"]}
        self.assertEqual(by_id["j1"]["next_run"], 1, "启动失败的任务到期时间应回退以便下轮重试")
        self.assertGreater(by_id["j2"]["next_run"], time.time())
        self.assertEqual(self.sc._ACTIVE["count"], 0)

    def test_failed_audit_does_not_block_error_status(self):
        sc = self.sc
        main.store_save("schedules", [{
            "id": "jad", "name": "审计抛错", "action": "eval", "enabled": True,
            "targets": [{"sid": "s1", "tid": "t1"}], "expression": "1", "interval_sec": 60,
        }])
        job = main.store_load("schedules", [])[0]
        with mock.patch.object(main, "cdp_command", side_effect=RuntimeError("cdp down")), \
                mock.patch.object(main, "audit", side_effect=OSError("audit disk full")):
            sc.schedule_run(job)  # 不得抛出
        saved = main.store_load("schedules", [])[0]
        self.assertEqual(saved.get("last_status"), "error", "审计失败不得阻断失败状态回写")
        self.assertIn("cdp down", saved.get("last_error", ""))

    def test_eval_budget_passed_to_cdp_and_checked_after(self):
        sc = self.sc
        main.store_save("schedules", [{
            "id": "jev", "name": "预算", "action": "eval", "enabled": True,
            "expression": "1", "interval_sec": 60,
            "targets": [{"sid": "s1", "tid": "t1"}, {"sid": "s2", "tid": "t2"}],
        }])
        job = main.store_load("schedules", [])[0]
        clock = {"t": 100.0}
        calls = []

        def fake_cdp(sid, tid, method, params, **kw):
            calls.append(kw)
            clock["t"] += 3.5  # 每次调用 3.5s：6s 预算下首条够用，末条跨过截止
            return {}

        with mock.patch.object(sc, "SCHEDULE_CMD_TIMEOUT", 6.0), \
                mock.patch.object(sc.time, "monotonic", side_effect=lambda: clock["t"]), \
                mock.patch.object(main, "cdp_command", side_effect=fake_cdp), \
                mock.patch.object(main, "audit", lambda *a, **k: None):
            sc.schedule_run(job)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], {}, "剩余预算 >= 6s 时保持原调用形态")
        self.assertEqual(calls[1], {"timeout": 2.5}, "剩余预算小于 6s 时应收紧并透传给 CDP")
        saved = main.store_load("schedules", [])[0]
        self.assertEqual(saved.get("last_status"), "error", "末条调用跨过总预算不得记成功")

    def test_cron_failure_logs_warning(self):
        sc = self.sc
        fake_ac = mock.MagicMock()
        fake_ac.cron_next.side_effect = ValueError("cron boom")
        logger = mock.MagicMock()
        with mock.patch.object(sc, "_auto", return_value=fake_ac), \
                mock.patch.object(sc, "_m", return_value=mock.MagicMock(log=logger)):
            nxt = sc._next_run_for({"id": "c1", "cron": "0 3 * * *", "interval_sec": 120}, 1000.0)
        self.assertEqual(nxt, 1120.0, "cron 计算失败仍按间隔兜底运行")
        self.assertTrue(logger.warning.called, "cron 失败不得静默切换规则，必须留告警")


class CdpCommandTimeoutTests(unittest.TestCase):
    def test_timeout_kwarg_tightens_and_clamps(self):
        import types
        captured = []

        class _FakeWS:
            def send(self, data):
                pass

            def recv(self):
                return json.dumps({"id": 1, "result": {"ok": 1}})

            def close(self):
                pass

        def _create(url, **kw):
            captured.append(kw)
            return _FakeWS()

        fake_mod = types.SimpleNamespace(create_connection=_create)
        with mock.patch.dict(sys.modules, {"websocket": fake_mod}), \
                mock.patch.object(main, "get_instance", return_value={"sid": "s1"}), \
                mock.patch.object(main, "container_ip_for_sid", return_value="127.0.0.1"), \
                mock.patch.object(main, "_record_cdp_call", lambda *a, **k: None):
            main.cdp_command("s1", _mc, "Runtime.evaluate", {})
            main.cdp_command("s1", _mc, "Runtime.evaluate", {}, timeout=2.5)
            main.cdp_command("s1", _mc, "Runtime.evaluate", {}, timeout=30)
            main.cdp_command("s1", _mc, "Runtime.evaluate", {}, timeout=0.01)
        self.assertEqual([c["timeout"] for c in captured], [6.0, 2.5, 6.0, 0.2])


if __name__ == "__main__":
    unittest.main()
