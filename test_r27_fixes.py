# -*- coding: utf-8 -*-
"""R27 修复回归：审批容量淘汰与过期校验、原子写并发、拦截命令 id、
runner 生命周期串行与代次统计、快照统计深拷贝。"""
import json
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from app import access_core as ac
from app import security_core as sc


class _FakeWS:
    def __init__(self):
        self.sent = []

    def send(self, s):
        self.sent.append(json.loads(s))


class _DummyRequest:
    def __init__(self, key, proof=None):
        self.headers = {"x-api-key": key}
        if proof:
            self.headers["x-approval-id"] = proof["id"]
            self.headers["x-approval-code"] = str(proof["code"])


class ApprovalR27Tests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.mkdtemp(prefix="cdp-r27-access-")
        self.fake = SimpleNamespace(
            API_KEY="admin-key",
            OPERATOR_KEYS=(),
            VIEWER_KEYS=(),
            LINK_TOKENS={},
            _STORE_LOCK=threading.Lock(),
            ticket_role=lambda supplied: "",
            DATA_DIR=self.directory,
            audit=lambda *a, **kw: None,
            log=SimpleNamespace(info=lambda *a, **kw: None),
        )
        self.patcher = mock.patch.object(ac, "_m", return_value=self.fake)
        self.patcher.start()
        self._old = dict(ac._APPROVALS)
        ac._APPROVALS.clear()

    def tearDown(self):
        self.patcher.stop()
        ac._APPROVALS.clear()
        ac._APPROVALS.update(self._old)
        shutil.rmtree(self.directory, ignore_errors=True)

    def test_capacity_eviction_not_during_verify(self):
        """表满时核验不得腾位：最早的仍有效审批码必须能被消费。"""
        proofs = []
        with mock.patch.object(ac, "APPROVAL_MAX", 3):
            for _ in range(3):
                proofs.append(ac.create_approval("audit.clear", "", "admin", "api_key"))
            self.assertEqual(len(ac._APPROVALS), 3)
            # 旧实现：核验时 prune 会把最早的有效审批误删 → 428
            req = _DummyRequest("admin-key", proofs[0])
            ac.require_approval(req, "audit.clear", "")  # 不抛即通过

    def test_expired_approval_rejected_in_lock(self):
        """锁内过期校验：跨过到期点的审批码必须被拒绝并摘除。"""
        proof = ac.create_approval("audit.clear", "", "admin", "api_key")
        with ac._approval_lock:
            rec = ac._APPROVALS.get(proof["id"])
            self.assertIsNotNone(rec)
            rec["expires"] = time.time() - 0.001
        with self.assertRaises(ac.ApprovalRequired) as ctx:
            ac.require_approval(_DummyRequest("admin-key", proof), "audit.clear", "")
        self.assertIn("过期", str(ctx.exception.detail))
        self.assertNotIn(proof["id"], ac._APPROVALS)

    def test_create_keeps_capacity_prune(self):
        """签发路径保留容量淘汰，不会无限增长。"""
        with mock.patch.object(ac, "APPROVAL_MAX", 2):
            for _ in range(5):
                ac.create_approval("audit.clear", "", "admin", "api_key")
            self.assertLessEqual(len(ac._APPROVALS), 2)


class WriteObjR27Tests(unittest.TestCase):
    def test_concurrent_writers_never_corrupt(self):
        """并发写者使用唯一 tmp：结束后发布文件必为某一方的完整 JSON，无 tmp 残留。"""
        tmpdir = Path(tempfile.mkdtemp(prefix="cdp-r27-write-"))
        self.addCleanup(shutil.rmtree, tmpdir, ignore_errors=True)
        target = tmpdir / "state.json"
        payloads = [{"a": "long" + "x" * 200, "pad": "x" * 200}, {"a": "short"}]
        valid = [json.dumps(p, ensure_ascii=False) for p in payloads]
        errors = []

        def writer(payload):
            for _ in range(60):
                if not sc._write_obj(target, payload):
                    errors.append("write returned False")

        ts = [threading.Thread(target=writer, args=(p,)) for p in payloads for _ in range(4)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(errors, [])
        # 全部写完后：发布文件必须是某一方的完整内容（共享 tmp 会留下交错损坏）
        self.assertIn(target.read_text(encoding="utf-8"), valid)
        residue = [p.name for p in tmpdir.iterdir() if p.name != "state.json"]
        self.assertEqual(residue, [])


class InterceptR27Tests(unittest.TestCase):
    def setUp(self):
        with sc._INTERCEPT_LOCK:
            sc._INTERCEPT_RUNNERS.clear()
            sc._INTERCEPT_STATS.clear()

    def tearDown(self):
        sc.stop_all_intercept()
        with sc._INTERCEPT_LOCK:
            sc._INTERCEPT_RUNNERS.clear()
            sc._INTERCEPT_STATS.clear()

    def test_paused_commands_carry_ids(self):
        """暂停事件回的命令必须带唯一 id（无 id 会被 CDP 当事件丢弃）。"""
        policy = {"rules": [{"url_pattern": "*://a.test/mock", "action": "mock",
                             "status": 200, "body": "ok"}]}
        evt = {"requestId": "r1", "request": {"url": "https://a.test/mock", "method": "GET"}}
        ws1 = _FakeWS()
        sc.handle_paused_event(ws1, policy, evt, "")
        ws2 = _FakeWS()
        sc.handle_paused_event(ws2, {"rules": []}, {
            "requestId": "r2", "request": {"url": "https://b.test/", "method": "GET"}}, "")
        ids = [c["id"] for c in ws1.sent + ws2.sent]
        self.assertTrue(ids, "至少发出一条命令")
        self.assertTrue(all(isinstance(i, int) for i in ids))
        self.assertEqual(len(ids), len(set(ids)), "命令 id 必须唯一")

    def test_stale_runner_exit_keeps_new_gen_stats(self):
        """被顶替的旧 runner 退出时不得清零新一代统计。"""
        with sc._INTERCEPT_LOCK:
            sc._INTERCEPT_STATS["s1"] = {"hits": 3, "by_action": {"mock": 3},
                                         "targets": 2, "last_ts": 1, "errors": 0}
        old = sc._SessionRunner("s1", "p")
        new = sc._SessionRunner("s1", "p")
        with sc._INTERCEPT_LOCK:
            sc._INTERCEPT_RUNNERS["s1"] = new  # 新代已顶替
        old._cleanup_on_exit()
        self.assertEqual(sc._INTERCEPT_STATS["s1"]["targets"], 2, "旧代退出不得清零新代统计")
        # 自己仍是注册表 runner 时正常清零
        with sc._INTERCEPT_LOCK:
            sc._INTERCEPT_RUNNERS["s1"] = new
        new._cleanup_on_exit()
        self.assertEqual(sc._INTERCEPT_STATS["s1"]["targets"], 0)

    def test_start_runner_serialized_no_orphan(self):
        """并发 _start_runner 同一 sid：注册表恰好一条，其余全部收到停止信号。"""
        created = []
        real_runner = sc._SessionRunner

        class _StubRunner(real_runner):
            def run(self):
                time.sleep(0.35)

        barrier = threading.Barrier(2, timeout=5)

        def starter():
            barrier.wait()
            sc._start_runner("sx", "p1")

        with mock.patch.object(sc, "_SessionRunner", _StubRunner):
            r1 = None
            orig_init = _StubRunner.__init__

            def spy_init(self, sid, pid):
                orig_init(self, sid, pid)
                created.append(self)

            _StubRunner.__init__ = spy_init
            try:
                ts = [threading.Thread(target=starter) for _ in range(2)]
                for t in ts:
                    t.start()
                for t in ts:
                    t.join()
            finally:
                _StubRunner.__init__ = orig_init
        self.assertEqual(len(created), 2)
        with sc._INTERCEPT_LOCK:
            registered = sc._INTERCEPT_RUNNERS.get("sx")
            self.assertIsNotNone(registered)
            orphans = [r for r in created if r is not registered]
        for r in orphans:
            self.assertTrue(r.stop_event.is_set(), "被顶替的 runner 必须收到停止信号")

    def test_session_payload_snapshot_isolation(self):
        """_session_payload 返回的 by_action 是快照，不受后续命中影响。"""
        with sc._INTERCEPT_LOCK:
            sc._INTERCEPT_STATS["s2"] = {"hits": 1, "by_action": {"mock": 1},
                                         "targets": 0, "last_ts": 0, "errors": 0}
        payload = sc._session_payload("s2", "p1", {"p1": {"name": "P1"}})
        self.assertEqual(payload["by_action"], {"mock": 1})
        sc._stat_add("s2", "mock")
        self.assertEqual(payload["by_action"], {"mock": 1}, "深拷贝后不受后续命中影响")


if __name__ == "__main__":
    unittest.main()
