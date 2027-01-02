"""第 21 轮：自动化脚本与批处理执行回归。

覆盖：损坏数据文件不覆盖、webhook 禁重定向、冷却原子占用、动作预算裁剪、
脏规则容错、注入会话代次绑定撤销、all_targets 严格布尔、关闭后不重建会话、
CDP params 校验、recv 剩余超时。
"""

import asyncio
import json
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

from fastapi import HTTPException

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "app"))

import app.main as main  # noqa: E402,F401  —— 触发 core 绑定
from app import automation_core as au  # noqa: E402
import scripts_core  # noqa: E402


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cdp-r21-")
        self.dir = Path(self.tmp)
        self._p = mock.patch.object(main, "DATA_DIR", self.dir)
        self._p.start()
        self.addCleanup(self._p.stop)
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))


class AutomationStoreTests(_Base):
    def _write(self, name, content):
        (self.dir / name).write_text(content, encoding="utf-8")

    def test_corrupt_triggers_not_overwritten_by_save_or_delete(self):
        self._write("triggers.json", "{broken json")
        with self.assertRaises(HTTPException) as cm:
            au.save_trigger({"name": "x", "event": "schedule.fail", "action": "stop"})
        self.assertEqual(cm.exception.status_code, 500)
        self.assertEqual((self.dir / "triggers.json").read_text(encoding="utf-8"), "{broken json")
        with self.assertRaises(HTTPException) as cm:
            au.delete_trigger("any")
        self.assertEqual(cm.exception.status_code, 500)
        self.assertEqual((self.dir / "triggers.json").read_text(encoding="utf-8"), "{broken json")
        # 只读路径与事件派发不得覆盖坏文件
        self.assertEqual(au.list_triggers()["triggers"], [])
        self.assertEqual(au.emit_event("schedule.fail", {}, sync=True), 0)
        self.assertEqual((self.dir / "triggers.json").read_text(encoding="utf-8"), "{broken json")

    def test_non_list_triggers_file_treated_as_corrupt_for_write(self):
        self._write("triggers.json", '{"not": "a list"}')
        with self.assertRaises(HTTPException) as cm:
            au.save_trigger({"name": "x", "event": "schedule.fail", "action": "stop"})
        self.assertEqual(cm.exception.status_code, 500)
        self.assertEqual((self.dir / "triggers.json").read_text(encoding="utf-8"), '{"not": "a list"}')

    def test_corrupt_history_not_overwritten(self):
        self._write("exec_history.json", "not json")
        au.record_history("batch", name="x")  # 不抛，不覆盖
        self.assertEqual((self.dir / "exec_history.json").read_text(encoding="utf-8"), "not json")
        self.assertEqual(au.list_history()["total"], 0)
        with self.assertRaises(HTTPException) as cm:
            au.clear_history()
        self.assertEqual(cm.exception.status_code, 500)
        self.assertEqual((self.dir / "exec_history.json").read_text(encoding="utf-8"), "not json")

    def test_missing_file_still_works(self):
        item = au.save_trigger({"name": "a", "event": "schedule.fail", "action": "stop"})
        self.assertTrue(item["ok"])
        au.record_history("batch", name="b")
        self.assertEqual(au.list_history()["total"], 1)


class AutomationRuleTests(_Base):
    def _rule(self, **kw):
        body = {"name": "r", "event": "schedule.fail", "action": "eval",
                "expression": "1", "sid": "s1", "tid": "t1", "cooldown_sec": 600}
        body.update(kw)
        return au.save_trigger(body)["item"]

    def test_webhook_no_redirect_handler(self):
        h = au._NoRedirectHandler()
        self.assertIsNone(h.redirect_request(None, None, 302, "Found", {}, "http://127.0.0.1/"))

    def test_webhook_redirect_treated_as_failure(self):
        import urllib.error
        err = urllib.error.HTTPError("https://hook.example/x", 302, "Found", {}, None)
        rule = self._rule(action="webhook", url="https://hook.example/x", expression="")
        with mock.patch.object(au._WEBHOOK_OPENER, "open", side_effect=err):
            out = au.trigger_test(rule["id"])
        self.assertFalse(out["ok"])
        self.assertTrue(out["error"])
        rows = au.list_triggers()["triggers"]
        self.assertEqual(rows[0]["last_status"], "error")

    def test_cooldown_claimed_before_action_runs(self):
        rule = self._rule(cooldown_sec=600)
        gate = threading.Event()
        started = threading.Event()

        def slow_fire(r, data):
            started.set()
            gate.wait(2)
            return True, ""

        with mock.patch.object(au, "_fire_action", side_effect=slow_fire):
            self.assertEqual(au.emit_event("schedule.fail", {"x": 1}, sync=False), 1)
            self.assertTrue(started.wait(1))
            # 首次动作仍在执行（尚未回写统计），并发事件必须被冷却挡住
            self.assertEqual(au.emit_event("schedule.fail", {"x": 2}, sync=False), 0)
            gate.set()
            for _ in range(50):
                row = au.list_triggers()["triggers"][0]
                if row["fire_count"] == 1:
                    break
                time.sleep(0.02)
        row = au.list_triggers()["triggers"][0]
        self.assertEqual(row["fire_count"], 1)
        self.assertEqual(row["last_status"], "ok")

    def test_dirty_last_fired_does_not_break_list(self):
        (self.dir / "triggers.json").write_text(json.dumps([{
            "id": "t1", "name": "脏", "event": "schedule.fail", "action": "stop",
            "last_fired": "not-a-number", "cooldown_sec": "x",
        }]), encoding="utf-8")
        rows = au.list_triggers()["triggers"]
        self.assertEqual(rows[0]["cooldown_left"], 0)
        # 编辑脏规则也不应 500
        saved = au.save_trigger({"id": "t1", "name": "修好", "event": "schedule.fail",
                                 "action": "stop", "cooldown_sec": 60, "fire_count": "bad"})
        self.assertEqual(saved["item"]["fire_count"], 0)

    def test_action_budget_clamps_wait(self):
        rule = self._rule(cooldown_sec=0)
        with mock.patch.object(au, "ACTION_BUDGET", 0.2):
            t0 = time.monotonic()
            out = au.run_action_steps([{"sid": "s1", "tid": "t1"}], [{"type": "wait", "ms": 5000}])
            elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 0.9)
        self.assertEqual(out["ok"], 0)
        self.assertEqual(out["fail"], 1)
        self.assertIn("超出整体执行时限", out["results"][0]["error"])
        self.assertEqual(rule["id"], au.list_triggers()["triggers"][0]["id"])


class _FakeReq:
    def __init__(self, payload):
        self._payload = payload

    async def json(self):
        return self._payload


class _FakeWs:
    def __init__(self, created):
        self.created = created
        self.created.append(self)
        self.connected = True
        self.scripts = {}
        self.seq = 0
        self.queue = []
        self.timeouts = []
        self.fail_next = False

    def settimeout(self, value):
        self.timeouts.append(value)

    def send(self, raw):
        msg = json.loads(raw)
        method = msg["method"]
        reply = {"id": msg["id"]}
        if method == "Page.addScriptToEvaluateOnNewDocument":
            self.seq += 1
            ident = str(self.seq)
            self.scripts[ident] = (msg.get("params") or {}).get("source", "")
            reply["result"] = {"identifier": ident}
        elif method == "Page.removeScriptToEvaluateOnNewDocument":
            ident = (msg.get("params") or {}).get("identifier")
            if ident in self.scripts:
                self.scripts.pop(ident)
                reply["result"] = {}
            else:
                reply["error"] = {"code": -32000, "message": "Script not found"}
        else:
            reply["result"] = {}
        self.queue.append(json.dumps(reply))

    def recv(self):
        if not self.connected:
            raise RuntimeError("socket closed")
        return self.queue.pop(0)

    def close(self):
        self.connected = False
        self.scripts.clear()


class _FakeMain:
    ALLOWED_CDP_DOMAINS = {"Runtime", "Emulation", "Page", "Network"}
    ALLOWED_CDP_METHODS = {"Runtime.evaluate", "Emulation.setTimezoneOverride", "Page.enable"}

    def __init__(self):
        self.INJECTIONS = {}
        self.LOCK = threading.Lock()
        self.audit_calls = []
        self.WATCHERS = {}

    @staticmethod
    def valid_target_id(tid):
        return bool(tid) and tid.replace("_", "").replace("-", "").isalnum()

    @staticmethod
    def get_instance(sid):
        return {"sid": sid, "container_id": "c-" + sid}

    @staticmethod
    def container_ip_for_sid(sid, item=None):
        return "172.17.0.2"

    @staticmethod
    def container_ip_by_id(cid):
        return "172.17.0.2"

    def audit(self, *a, **kw):
        self.audit_calls.append((a, kw))

    @staticmethod
    async def run_in_threadpool(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    @staticmethod
    def log():
        return mock.MagicMock()


class ScriptsInjectTests(unittest.TestCase):
    def setUp(self):
        self.created = []
        created = self.created

        def create_connection(url, timeout=None, suppress_origin=False):
            return _FakeWs(created)

        self.fake_mod = types.SimpleNamespace(
            create_connection=create_connection,
            WebSocketTimeoutException=type("FakeTimeout", (Exception,), {}),
        )
        self.fm = _FakeMain()
        self._patches = [
            mock.patch.dict(sys.modules, {"websocket": self.fake_mod}),
            mock.patch.object(scripts_core, "_m", new=lambda: self.fm),
            mock.patch.object(scripts_core, "load_inject_scripts", return_value={}),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        scripts_core.close_inject_sessions()
        scripts_core._INJECT_SESSIONS.clear()
        scripts_core._INJECT_GEN.clear()
        for p in reversed(self._patches):
            p.stop()

    def test_params_must_be_object_on_save(self):
        req = _FakeReq({"id": "cdp_x", "name": "x", "kind": "cdp",
                        "method": "Emulation.setTimezoneOverride", "params": ["bad"]})
        with self.assertRaises(HTTPException) as cm:
            asyncio.run(scripts_core.api_inject_scripts_save(req))
        self.assertEqual(cm.exception.status_code, 400)

    def test_all_targets_strict_boolean_and_requires_target(self):
        # 字符串 "false" 不再被当成 true，也不再默默扩成全量
        with self.assertRaises(HTTPException) as cm:
            asyncio.run(scripts_core.api_inject("sid1", _FakeReq({
                "code": "1", "all_targets": "false"})))
        self.assertEqual(cm.exception.status_code, 400)
        with self.assertRaises(HTTPException) as cm:
            asyncio.run(scripts_core.api_inject("sid1", _FakeReq({
                "code": "1", "all_targets": False})))
        self.assertEqual(cm.exception.status_code, 400)
        self.assertEqual(self.created, [], "参数校验失败不得建立 CDP 连接")

    def test_inject_params_must_be_object(self):
        with self.assertRaises(HTTPException) as cm:
            asyncio.run(scripts_core.api_inject("sid1", _FakeReq({
                "kind": "cdp", "method": "Runtime.evaluate", "params": "str",
                "target_id": "TID1"})))
        self.assertEqual(cm.exception.status_code, 400)

    def test_delete_only_removes_on_original_session(self):
        out = scripts_core.apply_inject_script("sid1", "TID1", {"code": "1;"}, "new_document")
        uid_a = out["session_uid"]
        self.assertTrue(uid_a)
        # 模拟连接重建：当前会话换成新连接，并注册了同 identifier 的另一个脚本
        scripts_core._drop_inject_session("sid1", "TID1")
        out2 = scripts_core.apply_inject_script("sid1", "TID1", {"code": "NEW;"}, "new_document")
        uid_b = out2["session_uid"]
        self.assertNotEqual(uid_a, uid_b)
        sess_b = self.created[-1]
        self.assertIn("1", sess_b.scripts)
        self.fm.INJECTIONS["sid1"] = [{
            "id": "old", "tid": "TID1", "identifier": "1", "session_uid": uid_a,
            "mode": "new_document",
        }]
        res = asyncio.run(scripts_core.api_injections_delete("sid1", "old"))
        self.assertEqual(res, {"ok": True, "already_gone": True})
        self.assertEqual(sess_b.scripts, {"1": "NEW;"}, "旧记录不得误删新会话里同号脚本")
        # 同一会话上的记录仍可正常撤销
        self.fm.INJECTIONS["sid1"] = [{
            "id": "new", "tid": "TID1", "identifier": "1", "session_uid": uid_b,
            "mode": "new_document",
        }]
        res = asyncio.run(scripts_core.api_injections_delete("sid1", "new"))
        self.assertEqual(res, {"ok": True})
        self.assertEqual(sess_b.scripts, {})

    def test_closed_instance_does_not_recreate_session_on_retry(self):
        sess = scripts_core._get_inject_session("sid1", "TID1")
        self.assertEqual(len(self.created), 1)

        def dead_call(method, params=None, timeout=6):
            scripts_core.close_inject_sessions("sid1")
            raise RuntimeError("socket dead")

        sess.call = dead_call
        with self.assertRaises(RuntimeError) as cm:
            scripts_core.inject_session_call("sid1", "TID1", "Page.enable")
        self.assertIn("实例已关闭", str(cm.exception))
        self.assertEqual(len(self.created), 1, "关闭后不得再重建常驻会话")

    def test_recv_sets_remaining_timeout(self):
        scripts_core.apply_inject_script("sid1", "TID1", {"code": "1;"}, "new_document")
        ws = self.created[0]
        self.assertTrue(ws.timeouts)
        self.assertLessEqual(max(ws.timeouts), 6.0)
        self.assertGreater(max(ws.timeouts), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
