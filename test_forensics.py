"""P1-3 会话取证包与失败分级保留回归。

运行：python -m unittest test_forensics -v
"""

import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import app.main as main
import app.store_core as store
from app import forensics_core as fc
from app import global_capture_core as cap
from app import schedules_core as sc
from fastapi.testclient import TestClient


def _make_rec(seq, ts, sid="s1", tid="t1", url="https://a.com/api"):
    return {
        "seq": seq, "ts": ts, "sid": sid, "inst": "浏览器A", "tid": tid,
        "tab_title": "首页", "tab_url": "http://a/", "method": "GET",
        "url": url, "status": 200, "type": "xhr", "mime": "application/json",
        "size": 100, "duration_ms": 12,
        "req_headers": {"Host": "a.com", "Authorization": "Bearer secret-token",
                        "Cookie": "sid=abc"},
        "resp_headers": {"Content-Type": "application/json", "Set-Cookie": "sid=xyz"},
        "failed": "",
    }


class ForensicsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cdp-forensics-")
        self.dir = Path(self.tmp)
        self.p_dir = mock.patch.object(main, "DATA_DIR", self.dir)
        self.p_dir.start()
        # store_core.STORE_FILES 在 import 期按 DATA_DIR 计算，测试需一并指向临时目录
        self.p_store = mock.patch.dict(store.STORE_FILES, {"audit": self.dir / "audit_log.json"})
        self.p_store.start()
        self._orig = {
            "MAX_PACKS": fc.MAX_PACKS, "MAX_BYTES": fc.MAX_BYTES,
            "MAX_RECORDS": fc.MAX_RECORDS, "MAX_AUDIT": fc.MAX_AUDIT,
            "RETENTION_DAYS": fc.RETENTION_DAYS, "SAMPLE_RATE": fc.SAMPLE_RATE,
            "BODY_MAX_ENTRIES": fc.BODY_MAX_ENTRIES,
        }
        with cap._RECORD_LOCK:
            cap._RECORDS.clear()
        cap._SEQ[0] = 0
        with fc._CALLS_LOCK:
            fc.CDP_CALLS.clear()
        self.addCleanup(self._clean)

    def _clean(self):
        self.p_store.stop()
        self.p_dir.stop()
        for k, v in self._orig.items():
            setattr(fc, k, v)
        with cap._RECORD_LOCK:
            cap._RECORDS.clear()
        with fc._CALLS_LOCK:
            fc.CDP_CALLS.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _add(self, rec):
        with cap._RECORD_LOCK:
            cap._RECORDS.append(rec)

    def test_capture_redacts_even_if_ui_disables_redaction(self):
        """取证包落盘强制脱敏，不受页面脱敏开关影响。"""
        f = dict(cap.default_filters())
        f["redact_headers"] = False
        cap._save_filters(f)
        now = time.time()
        self._add(_make_rec(1, now * 1000, url="https://a.com/api?token=abc"))
        summary = fc.capture(reason="manual", title="脱敏验证", created=now)
        self.assertIsNotNone(summary)
        pack = fc.get_pack(summary["id"])
        req = pack["requests"][0]
        self.assertEqual(req["req_headers"]["Authorization"], "***")
        self.assertEqual(req["req_headers"]["Cookie"], "***")
        self.assertEqual(req["resp_headers"]["Set-Cookie"], "***")
        self.assertEqual(pack["counts"]["requests"], 1)
        self.assertIn("强制脱敏", pack["limitations"][0])
        cap._save_filters(cap.default_filters())

    def test_window_and_sid_tid_filter(self):
        now = time.time()
        self._add(_make_rec(1, (now - 120) * 1000, sid="s1", tid="t1", url="https://a.com/old"))
        self._add(_make_rec(2, (now - 10) * 1000, sid="s1", tid="t1", url="https://a.com/new"))
        self._add(_make_rec(3, (now - 10) * 1000, sid="s2", tid="t2", url="https://b.com/new"))
        pack = fc.get_pack(fc.capture(sids=["s1"], tids=["t1"], window_sec=60, created=now)["id"])
        self.assertEqual(pack["counts"]["requests"], 1)
        self.assertEqual(pack["requests"][0]["url"], "https://a.com/new")
        self.assertEqual(pack["sids"], ["s1"])
        self.assertEqual(pack["tids"], ["t1"])

    def test_max_records_cap(self):
        fc.MAX_RECORDS = 3
        now = time.time()
        for i in range(10):
            self._add(_make_rec(i + 1, (now - 1) * 1000))
        pack = fc.get_pack(fc.capture(created=now)["id"])
        self.assertEqual(pack["counts"]["requests"], 3)

    def test_cdp_calls_and_audit_are_included_and_masked(self):
        now = time.time()
        fc.record_cdp_call("s1", "t1", "Runtime.evaluate", False,
                           "Bearer secret-token denied", started=now - 1, duration_ms=55)
        main.audit("schedule.fail", sid="s1", detail="Bearer secret-token boom")
        pack = fc.get_pack(fc.capture(sids=["s1"], created=now)["id"])
        self.assertEqual(len(pack["cdp_calls"]), 1)
        self.assertEqual(pack["cdp_calls"][0]["method"], "Runtime.evaluate")
        self.assertFalse(pack["cdp_calls"][0]["ok"])
        self.assertNotIn("secret-token", pack["cdp_calls"][0]["error"])
        self.assertTrue(any(r["action"] == "schedule.fail" for r in pack["audit"]))
        self.assertNotIn("secret-token", json.dumps(pack, ensure_ascii=False))

    def test_schedule_run_failure_creates_incident_pack(self):
        now = time.time()
        self._add(_make_rec(1, now * 1000))
        job = {"id": "j1", "name": "巡检", "action": "eval", "sid": "s1",
               "targets": [{"sid": "s1", "tid": "t1"}], "expression": "1+1"}
        with mock.patch.object(sc, "_set_job_status"), \
             mock.patch.object(main, "cdp_command", side_effect=RuntimeError("目标不可达")):
            sc.schedule_run(job)
        packs = fc.list_packs()
        self.assertEqual(len(packs), 1)
        self.assertEqual(packs[0]["level"], "incident")
        self.assertEqual(packs[0]["reason"], "schedule.fail")
        self.assertEqual(packs[0]["job_id"], "j1")
        self.assertIn("目标不可达", packs[0]["error"])
        self.assertEqual(packs[0]["counts"]["requests"], 1)

    def test_sample_rate_allows_success_sampling(self):
        fc.SAMPLE_RATE = 1.0
        now = time.time()
        self._add(_make_rec(1, now * 1000))
        pack = fc.capture(level="sample", reason="schedule.ok", created=now)
        self.assertEqual(pack["level"], "sample")
        fc.SAMPLE_RATE = 0.0
        self.assertIsNone(fc.capture(level="sample", reason="schedule.ok", created=now))

    def test_retention_by_pack_count_and_bytes(self):
        fc.MAX_PACKS = 2
        now = time.time()
        for i in range(4):
            fc.capture(reason="r%d" % i, created=now - (4 - i) * 10)
        packs = fc.list_packs()
        self.assertEqual(len(packs), 2)
        self.assertEqual([p["reason"] for p in packs], ["r3", "r2"])
        # 总字节上限收紧后立刻淘汰旧包
        fc.MAX_BYTES = 64 * 1024
        fc.capture(reason="big", created=now + 1)
        packs = fc.list_packs()
        self.assertEqual(packs[0]["reason"], "big")
        self.assertLessEqual(len(packs), 2)

    def test_retention_deletes_expired_packs(self):
        fc.RETENTION_DAYS = 1
        now = time.time()
        fc.capture(reason="old", created=now - 3 * 86400)
        fc.capture(reason="fresh", created=now)
        packs = fc.list_packs()
        self.assertEqual([p["reason"] for p in packs], ["fresh"])

    def test_optional_body_inlining_bounded(self):
        now = time.time()
        rec = _make_rec(1, now * 1000)
        self._add(rec)
        with mock.patch.object(cap, "_har_fetch_body", return_value=("hello body", False)):
            pack = fc.get_pack(fc.capture(include_bodies=True, created=now)["id"])
        self.assertEqual(pack["requests"][0]["_body"]["text"], "hello body")
        self.assertEqual(pack["bodies"]["inlined"], 1)

    def test_api_routes(self):
        now = time.time()
        self._add(_make_rec(1, now * 1000))
        c = TestClient(main.app)
        r = c.get("/api/forensics")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["enabled"])
        self.assertIn("max_packs", r.json()["limits"])
        self.assertEqual(c.post("/api/forensics/collect", json={"level": "bad"}).status_code, 400)
        p = c.post("/api/forensics/collect", json={"reason": "api", "window_sec": "bad"})
        self.assertEqual(p.status_code, 400)
        p = c.post("/api/forensics/collect", json={"reason": "api"})
        self.assertEqual(p.status_code, 200)
        fid = p.json()["pack"]["id"]
        self.assertEqual(c.get("/api/forensics/" + fid).status_code, 200)
        dl = c.get("/api/forensics/" + fid + "/download")
        self.assertEqual(dl.status_code, 200)
        self.assertIn(fid + ".json", dl.headers.get("content-disposition", ""))
        self.assertEqual(c.delete("/api/forensics/" + fid).status_code, 200)
        self.assertEqual(c.get("/api/forensics/" + fid).status_code, 404)
        self.assertEqual(c.get("/api/forensics/..%2F..%2Fetc").status_code, 404)


if __name__ == "__main__":
    unittest.main(verbosity=2)
