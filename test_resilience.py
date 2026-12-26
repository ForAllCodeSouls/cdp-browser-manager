"""稳定性与资源治理回归（1-7：内存水位 / 崩溃自愈 / 探针 / 健康度 / 并发闸门 / 磁盘配额 / 优雅退出）。

运行：python -m unittest test_resilience -v
"""

import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import app.main as main
from app import resilience_core as rc
from fastapi.testclient import TestClient


class ResilienceCoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cdp-resilience-")
        self.dir = Path(self.tmp)
        self.p_dir = mock.patch.object(main, "DATA_DIR", self.dir)
        self.p_dir.start()
        self.p_inst = mock.patch.object(main, "INSTANCES", {})
        self.p_inst.start()
        self._cfg_before = dict(rc._cfg)
        self.addCleanup(self._clean)

    def _clean(self):
        rc._cfg.clear()
        rc._cfg.update(self._cfg_before)
        rc._batch_active = 0
        rc._shutdown_done = False
        rc._restart_stamps.clear()
        rc._restart_specs.clear()
        self.p_dir.stop()
        self.p_inst.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_01_memory_state_thresholds(self):
        for pct, want in ((40, "ok"), (85, "warn"), (95, "drain"), (99, "reject")):
            with mock.patch.object(rc, "read_memory", return_value={
                "used_bytes": pct * 100, "limit_bytes": 10000, "pct": float(pct), "source": "test"}):
                self.assertEqual(rc.memory_state()["level"], want)

    def test_02_can_create_rejects_on_high_memory(self):
        with mock.patch.object(rc, "memory_state", return_value={
            "pct": 99.0, "level": "reject", "used_bytes": 99, "limit_bytes": 100}):
            ok, reason = rc.can_create()
            self.assertFalse(ok)
            self.assertIn("99", reason)

    def test_03_disk_prune_oldest_first(self):
        d = self.dir / "forensics"
        d.mkdir(parents=True)
        for i, age in enumerate((300, 200, 100)):
            f = d / f"f{i}.json"
            f.write_text("x" * 100, encoding="utf-8")
            os.utime(f, (time.time() - age, time.time() - age))
        (self.dir / "instances.json").write_text("keep", encoding="utf-8")
        with mock.patch.dict(rc._cfg, {"disk_max_mb": 16}):
            res = rc.prune_disposable(target_bytes=250)
        self.assertGreaterEqual(res["removed_count"], 1)
        self.assertTrue((self.dir / "instances.json").exists())
        self.assertLessEqual(rc.disk_state()["used_bytes"], 16 * 1024 * 1024)

    def test_04_health_three_states(self):
        self.assertEqual(rc.health_of({"status": "running", "cdp_ready": True})["state"], "healthy")
        self.assertEqual(rc.health_of({"status": "running", "cdp_ready": False})["state"], "degraded")
        self.assertEqual(rc.health_of({"status": "exited", "stop_error": "OOM"})["state"], "unhealthy")
        self.assertIn("OOM", rc.health_of({"status": "exited", "stop_error": "OOM"})["reason"])

    def test_05_drain_idle_respects_ttl(self):
        now = time.time()
        with main.LOCK:
            main.INSTANCES["old"] = {"status": "running", "last_activity": now - 3600}
            main.INSTANCES["new"] = {"status": "running", "last_activity": now - 10}
        with mock.patch.dict(rc._cfg, {"idle_ttl_sec": 600}), \
                mock.patch.object(main, "stop_instance", return_value=True) as stop:
            res = rc.drain_idle()
        self.assertEqual(stop.call_count, 1)
        stop.assert_called_once_with("old")
        self.assertEqual(res["stopped"][0]["sid"], "old")

    def test_06_batch_gate_concurrency(self):
        with mock.patch.dict(rc._cfg, {"batch_concurrency": 1}):
            self.assertTrue(rc.acquire_batch_slot(timeout=0.1))
            self.assertFalse(rc.acquire_batch_slot(timeout=0.1))
            rc.release_batch_slot()
            self.assertTrue(rc.acquire_batch_slot(timeout=0.1))
            rc.release_batch_slot()

    def test_07_config_invariants_and_persistence(self):
        out = rc.update_config({"mem_warn_pct": 95, "mem_drain_pct": 40, "mem_reject_pct": 50})
        self.assertLessEqual(out["mem_warn_pct"], out["mem_drain_pct"])
        self.assertLessEqual(out["mem_drain_pct"], out["mem_reject_pct"])
        self.assertTrue((self.dir / "resilience_config.json").exists())
        self.assertEqual(rc.load_config()["mem_warn_pct"], 95)

    def test_08_auto_restart_rate_limited(self):
        with mock.patch.dict(rc._cfg, {"auto_restart": True, "auto_restart_max": 1}), \
                mock.patch.object(main, "_lr", return_value=type("LR", (), {"is_local": lambda self: False})()), \
                mock.patch.object(rc.threading, "Thread") as thr:
            item = {"profile_name": "p1", "profile_mode": "ephemeral", "browser_mode": "full"}
            self.assertTrue(rc.note_unexpected_exit("sid1", item))
            self.assertFalse(rc.note_unexpected_exit("sid2", item))
            thr.assert_called_once()

    def test_09_graceful_shutdown_idempotent(self):
        with mock.patch.object(rc, "prune_disposable", return_value={}) as prune, \
                mock.patch.object(main, "_lr", return_value=type("LR", (), {"is_local": lambda self: False})()):
            rc.graceful_shutdown()
            rc.graceful_shutdown()
        prune.assert_called_once()

    def test_10_probe_cdp_ready(self):
        with main.LOCK:
            main.INSTANCES["s1"] = {"status": "running"}
        with mock.patch.object(main, "container_ip_for_sid", return_value="127.0.0.1"), \
                mock.patch.object(rc.urllib.request, "urlopen") as uo:
            uo.return_value.__enter__.return_value.status = 200
            self.assertTrue(rc.probe_cdp_ready("s1", timeout=0.3))
        self.assertTrue(main.INSTANCES["s1"]["cdp_ready"])


class ResilienceApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cdp-resilience-api-")
        self.dir = Path(self.tmp)
        self.p_dir = mock.patch.object(main, "DATA_DIR", self.dir)
        self.p_dir.start()
        self.p_inst = mock.patch.object(main, "INSTANCES", {})
        self.p_inst.start()
        self._cfg_before = dict(rc._cfg)
        self.client = TestClient(main.app)
        self.addCleanup(self._clean)

    def _clean(self):
        rc._cfg.clear()
        rc._cfg.update(self._cfg_before)
        self.p_dir.stop()
        self.p_inst.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_11_status_config_and_routes(self):
        r = self.client.get("/api/resilience/status")
        self.assertEqual(r.status_code, 200)
        self.assertIn("memory", r.json())
        self.assertIn("health", r.json())
        r = self.client.post("/api/resilience/config", json={"batch_concurrency": 2})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["config"]["batch_concurrency"], 2)
        r = self.client.post("/api/resilience/prune")
        self.assertEqual(r.status_code, 200)
        r = self.client.post("/api/resilience/drain", json={"force": False})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["reason"], "空闲回收未开启")

    def test_12_health_and_probe_routes(self):
        with main.LOCK:
            main.INSTANCES["s1"] = {"status": "running", "cdp_ready": True}
        self.assertEqual(self.client.get("/api/instance/s1/health").json()["state"], "healthy")
        self.assertEqual(self.client.get("/api/instance/nope/health").status_code, 404)
        with mock.patch.object(main, "container_ip_for_sid", return_value="127.0.0.1"), \
                mock.patch.object(rc.urllib.request, "urlopen") as uo:
            uo.return_value.__enter__.return_value.status = 200
            r = self.client.post("/api/instance/s1/cdp-probe", json={"timeout": 1})
            self.assertTrue(r.json()["ok"])


if __name__ == "__main__":
    unittest.main()
