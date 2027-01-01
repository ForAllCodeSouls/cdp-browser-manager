"""第十轮：自动化与脚本（清单 18–24）回归。

覆盖：cron 校验/下次执行、事件触发器（eval/stop/webhook、冷却、匹配、测试触发）、
组合动作模板（校验/执行/路由）、执行历史（有界/过滤/清空/批量与定时任务落账）、
片段分组与导入导出、录制事件入库规整、定时任务 cron 与立即执行。

运行：python -m unittest test_automation -v
"""

import json
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

import app.main as main
from app import automation_core as au
from app import schedules_core as sc
from app import store_core as store
from fastapi import HTTPException
from fastapi.testclient import TestClient


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cdp-automation-")
        self.dir = Path(self.tmp)
        self._patches = [
            mock.patch.object(main, "DATA_DIR", self.dir),
            mock.patch.dict(store.STORE_FILES, {
                "snippets": self.dir / "js_snippets.json",
                "schedules": self.dir / "schedules.json",
                "recordings": self.dir / "recordings.json",
            }),
        ]
        for p in self._patches:
            p.start()
        self.addCleanup(self._clean)

    def _clean(self):
        sc._running_ids.clear()
        sc._ACTIVE["count"] = 0
        for p in reversed(self._patches):
            p.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _approval_headers(self, client, action, target=""):
        """高危操作二次审批：申请一次性审批码并作为请求头携带。"""
        r = client.post("/api/approval/request", json={"action": action, "target": target})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertTrue(body.get("required"), body)
        return {"X-Approval-Id": body["id"], "X-Approval-Code": body["code"]}


class CronTests(unittest.TestCase):
    def test_01_validate(self):
        for expr in ("* * * * *", "*/5 * * * *", "0 9-18 * * 1-5", "15,45 3 * * *",
                     "0 0 1 1 *", "0 0 * * 7", "@daily", "@hourly", "5/10 * * * *"):
            self.assertEqual(au.cron_validate(expr), "", expr)
        for expr in ("", "* * *", "60 * * * *", "* 24 * * *", "*/0 * * * *", "a * * * *",
                     "* * * * 8", "* * 0 * *", "*/61 * * * *", "* * * * * *"):
            self.assertNotEqual(au.cron_validate(expr), "", expr)

    def test_02_next_daily_and_steps(self):
        base = datetime(2026, 1, 1, 10, 7, 0).timestamp()  # 周四
        self.assertEqual(au.cron_next("*/5 * * * *", base),
                         datetime(2026, 1, 1, 10, 10).timestamp())
        self.assertEqual(au.cron_next("0 * * * *", base),
                         datetime(2026, 1, 1, 11, 0).timestamp())
        self.assertEqual(au.cron_next("0 0 * * *", base),
                         datetime(2026, 1, 2, 0, 0).timestamp())
        # 恰好落在边界分钟：next 必须严格向后（下一个匹配时刻）
        exact = datetime(2026, 1, 1, 10, 10).timestamp()
        self.assertEqual(au.cron_next("*/5 * * * *", exact),
                         datetime(2026, 1, 1, 10, 15).timestamp())

    def test_03_next_weekday_and_month_rules(self):
        base = datetime(2026, 1, 1, 10, 7).timestamp()  # 周四
        self.assertEqual(au.cron_next("30 2 * * 1", base),
                         datetime(2026, 1, 5, 2, 30).timestamp())  # 下周一
        self.assertEqual(au.cron_next("0 0 1 3 *", base),
                         datetime(2026, 3, 1, 0, 0).timestamp())
        self.assertEqual(au.cron_next("@hourly", base),
                         datetime(2026, 1, 1, 11, 0).timestamp())
        with self.assertRaises(ValueError):
            au.cron_next("bad cron", base)


class TriggerTests(_Base):
    def _rule(self, **kw):
        body = {"name": "失败即停", "event": "schedule.fail", "action": "eval",
                "expression": "1+1", "sid": "s1", "tid": "t1", "cooldown_sec": 60}
        body.update(kw)
        return au.save_trigger(body)["item"]

    def test_10_validation(self):
        for bad in ({"name": "x", "event": "none", "action": "stop"},
                    {"name": "x", "event": "schedule.fail", "action": "nope"},
                    {"name": "x", "event": "schedule.fail", "action": "eval", "expression": " "},
                    {"name": "x", "event": "schedule.fail", "action": "webhook", "url": "ftp://a"}):
            with self.assertRaises(HTTPException) as cm:
                au.save_trigger(bad)
            self.assertEqual(cm.exception.status_code, 400)
        item = self._rule(cooldown_sec=999999)
        self.assertEqual(item["cooldown_sec"], 86400)
        self.assertTrue(item["enabled"])
        self.assertEqual(au.list_triggers()["events"][0]["key"], "instance.exited")

    def test_11_emit_eval_success_and_cooldown(self):
        rule = self._rule()
        with mock.patch.object(main, "cdp_command", return_value={"result": {}}) as cmd:
            n = au.emit_event("schedule.fail", {"job_id": "j1", "name": "任务", "error": "boom"}, sync=True)
            self.assertEqual(n, 1)
            self.assertEqual(cmd.call_count, 1)
            args = cmd.call_args[0]
            self.assertEqual(args[0:3], ("s1", "t1", "Runtime.evaluate"))
            self.assertEqual(args[3]["expression"], "1+1")
            # 冷却期内不重复触发
            self.assertEqual(au.emit_event("schedule.fail", {"job_id": "j1"}, sync=True), 0)
            self.assertEqual(cmd.call_count, 1)
        row = au.list_triggers()["triggers"][0]
        self.assertEqual(row["fire_count"], 1)
        self.assertEqual(row["last_status"], "ok")
        self.assertGreater(row["last_fired"], 0)
        hist = au.list_history("trigger")
        self.assertEqual(hist["total"], 1)
        self.assertEqual(hist["rows"][0]["status"], "ok")

    def test_12_match_filters_and_events(self):
        self._rule(name="仅 s9", match_sid="s9", cooldown_sec=0)
        self._rule(name="含 boom", match_keyword="boom", cooldown_sec=0)
        with mock.patch.object(main, "cdp_command", return_value={}) as cmd:
            self.assertEqual(au.emit_event("schedule.ok", {"sid": "s1"}, sync=True), 0)
            self.assertEqual(au.emit_event("schedule.fail", {"sid": "s1", "error": "x"}, sync=True), 0)
            self.assertEqual(cmd.call_count, 0)
            self.assertEqual(au.emit_event("schedule.fail", {"sid": "s1", "error": "BOOM!"}, sync=True), 1)
            self.assertEqual(cmd.call_count, 1)
            # 命中 match_sid=s9 的规则与按关键字命中的规则互不干扰
            self.assertEqual(au.emit_event("schedule.fail", {"sid": "s9", "error": "boom"}, sync=True), 2)
            self.assertEqual(cmd.call_count, 3)
            self.assertEqual(au.emit_event("schedule.all", {}, sync=True), 0)

    def test_13_stop_and_webhook_actions(self):
        self._rule(name="停止", action="stop", sid="s7", expression="")
        with mock.patch.object(main, "stop_instance", return_value=True) as stop:
            self.assertEqual(au.emit_event("schedule.fail", {}, sync=True), 1)
            stop.assert_called_once_with("s7")
        item = self._rule(name="回调", event="instance.exited", action="webhook", cooldown_sec=0,
                          url="https://hook.example/x", match_sid="s2", expression="")
        resp = mock.MagicMock()
        resp.__enter__.return_value.status = 204
        with mock.patch.object(au.urllib.request, "urlopen", return_value=resp) as uo:
            self.assertEqual(au.emit_event("instance.exited", {"sid": "s2"}, sync=True), 1)
            uo.assert_called_once()
            req = uo.call_args[0][0]
            self.assertEqual(req.full_url, "https://hook.example/x")
            body = json.loads(req.data.decode("utf-8"))
            self.assertEqual(body["event"], "instance.exited")
            self.assertEqual(body["data"]["sid"], "s2")
        with mock.patch.object(au.urllib.request, "urlopen", side_effect=OSError("refused")):
            self.assertEqual(au.emit_event("instance.exited", {"sid": "s2"}, sync=True), 1)
        rows = {r["name"]: r for r in au.list_triggers()["triggers"]}
        self.assertEqual(rows["回调"]["last_status"], "error")
        self.assertIn("refused", rows["回调"]["last_error"])
        self.assertEqual(rows["回调"]["id"], item["id"])

    def test_14_trigger_test_bypasses_event_and_cooldown(self):
        rule = self._rule(cooldown_sec=3600, fire_count=0)
        for _ in range(2):
            with mock.patch.object(main, "cdp_command", return_value={}):
                out = au.trigger_test(rule["id"], {"sid": "override"})
            self.assertTrue(out["ok"])
        row = au.list_triggers()["triggers"][0]
        self.assertEqual(row["fire_count"], 2)
        with self.assertRaises(HTTPException) as cm:
            au.trigger_test("missing")
        self.assertEqual(cm.exception.status_code, 404)

    def test_15_eval_without_target_reports_error(self):
        self._rule(name="无目标", sid="", tid="", expression="1")
        rule = au.list_triggers()["triggers"][0]
        out = au.trigger_test(rule["id"], {})
        self.assertFalse(out["ok"])
        self.assertIn("缺少目标", out["error"])

    def test_16_delete(self):
        rule = self._rule()
        self.assertTrue(au.delete_trigger(rule["id"])["removed"])
        self.assertFalse(au.delete_trigger(rule["id"])["removed"])
        self.assertEqual(au.list_triggers()["triggers"], [])


class ActionTemplateTests(_Base):
    def test_20_validate_steps(self):
        for steps in ([], "x", [{"type": "eval"}], [{"type": "navigate", "url": "ftp://a"}],
                      [{"type": "wait", "ms": "abc"}], [{"type": "click"}],
                      [{"type": "wait", "ms": 1}] * 21):
            with self.assertRaises(HTTPException) as cm:
                au.save_action_template({"name": "x", "steps": steps})
            self.assertEqual(cm.exception.status_code, 400)
        item = au.save_action_template({"name": "登录页检查", "steps": [
            {"type": "navigate", "url": "https://a.com/login"},
            {"type": "wait", "ms": 999999},
            {"type": "eval", "expression": "document.title"},
        ]})["item"]
        self.assertEqual(len(item["steps"]), 3)
        self.assertEqual(item["steps"][1]["ms"], 60000)
        # 更新（按 id）不新增条目
        upd = au.save_action_template({"id": item["id"], "name": "改名", "steps": [{"type": "wait", "ms": 1}]})["item"]
        self.assertEqual(upd["id"], item["id"])
        self.assertEqual(len(au.list_action_templates()["templates"]), 1)
        self.assertTrue(au.delete_action_template(item["id"])["removed"])

    def test_21_run_steps_success_and_failure_isolation(self):
        calls = []

        def fake_cdp(sid, tid, method, params):
            calls.append((sid, tid, method))
            if params.get("expression") == "boom":
                raise RuntimeError("cdp down")
            return {"result": {"result": {"value": 42}}}

        steps = [{"type": "eval", "expression": "1+1"}, {"type": "wait", "ms": 1},
                 {"type": "navigate", "url": "https://b.com/"}]
        with mock.patch.object(main, "cdp_command", side_effect=fake_cdp):
            out = au.run_action_steps([{"sid": "s1", "tid": "t1"}, {"sid": "s2", "tid": "t2"}], steps)
        self.assertEqual(out["ok"], 2)
        self.assertEqual(out["fail"], 0)
        self.assertEqual(len(calls), 4)
        self.assertEqual(calls[0], ("s1", "t1", "Runtime.evaluate"))
        self.assertEqual(calls[1], ("s1", "t1", "Page.navigate"))
        self.assertEqual(out["results"][0]["steps"][0]["value"], 42)

        with mock.patch.object(main, "cdp_command", side_effect=fake_cdp):
            bad = au.run_action_steps([{"sid": "s1", "tid": "t1"}], [{"type": "eval", "expression": "boom"},
                                                                   {"type": "wait", "ms": 1}])
        self.assertEqual(bad["ok"], 0)
        self.assertEqual(bad["fail"], 1)
        self.assertIn("cdp down", bad["results"][0]["error"])
        self.assertEqual(bad["results"][0]["steps"][-1]["ok"], False)
        hist = au.list_history("action")
        self.assertGreaterEqual(hist["total"], 2)

    def test_22_bad_targets(self):
        for targets in (None, [], "x", [{"sid": ""}], [{"sid": "s1", "tid": ""}]):
            with self.assertRaises(HTTPException) as cm:
                au.run_action_steps(targets, [{"type": "wait", "ms": 1}])
            self.assertEqual(cm.exception.status_code, 400)


class HistoryTests(_Base):
    def test_30_bounded_and_filtered(self):
        with mock.patch.object(au, "HISTORY_MAX", 3):
            for i in range(5):
                au.record_history("batch", name="b%d" % i, status="ok", ok_count=1)
        out = au.list_history("", 50)
        self.assertEqual(out["total"], 3)
        self.assertEqual([r["name"] for r in out["rows"]], ["b4", "b3", "b2"])
        au.record_history("schedule", name="定时 A", status="error", fail_count=1, error="boom")
        self.assertEqual(au.list_history("schedule")["total"], 1)
        self.assertEqual(au.list_history("", 50, "定时")["total"], 1)
        self.assertEqual(au.list_history("", 50, "不存在")["total"], 0)
        self.assertEqual(au.clear_history("batch")["removed"], 3)
        self.assertEqual(au.list_history("batch")["total"], 0)
        self.assertEqual(au.list_history("schedule")["total"], 1)
        self.assertEqual(au.clear_history()["removed"], 1)
        self.assertEqual(au.list_history("")["total"], 0)


class StoreExtTests(_Base):
    def test_40_recordings_events_normalized(self):
        from app import store_core as st
        span = st._clean_rec_events([
            {"t": "click", "x": "12.4", "y": -5, "nx": 1.5, "ny": 0.25, "delay": 50000},
            {"t": "key", "key": "Enter", "code": "Enter", "ctrlKey": 1, "bogus": "x", "delay": "abc"},
            {"t": "wheel", "delta": 1}, "junk", {"t": "key", "key": ""},
        ])
        self.assertEqual(len(span), 2)
        self.assertEqual(span[0]["x"], 12)
        self.assertEqual(span[0]["y"], 0)
        self.assertEqual(span[0]["nx"], 1.0)
        self.assertTrue(span[0]["ny"] == 0.25)
        self.assertEqual(span[0]["delay"], 50000)
        self.assertEqual(span[1]["key"], "Enter")
        self.assertTrue(span[1]["ctrlKey"])
        self.assertNotIn("bogus", span[1])
        self.assertNotIn("delay", span[1])
        self.assertEqual(st._clean_delay(-3), None)
        self.assertEqual(st._clean_delay(float("nan")), None)
        self.assertEqual(st._clean_delay(float("inf")), None)
        self.assertEqual(st._clean_delay(float("-inf")), None)
        self.assertEqual(st._clean_delay(999999), 60000)
        # 无穷值坐标不得让录制事件入库抛 OverflowError
        self.assertEqual(st._clean_rec_events([{"t": "click", "x": float("inf"), "delay": float("inf")}])[0]["x"], 0)

    def test_41_recordings_route_and_length_cap(self):
        from app import store_core as st
        self.assertEqual(len(st._clean_rec_events([{"t": "click"}] * 600)), 500)


class SchedulesCronTests(_Base):
    def setUp(self):
        super().setUp()
        self.client = TestClient(main.app)

    def test_50_save_cron_schedule_and_validation(self):
        r = self.client.post("/api/schedules", json={"name": "每 5 分钟巡检", "action": "eval",
                                                     "cron": "*/5 * * * *", "targets": [{"sid": "s1", "tid": "t1"}],
                                                     "expression": "document.title"})
        self.assertEqual(r.status_code, 200)
        item = r.json()["item"]
        self.assertEqual(item["cron"], "*/5 * * * *")
        self.assertEqual(int(item["next_run"]) % 60, 0)
        self.assertEqual(int(item["next_run"]) % 300, 0)
        self.assertGreater(item["next_run"], __import__("time").time())
        r = self.client.post("/api/schedules", json={"name": "坏表达式", "action": "eval", "cron": "61 * * * *",
                                                     "targets": [{"sid": "s1", "tid": "t1"}]})
        self.assertEqual(r.status_code, 400)
        self.assertIn("cron", r.json()["detail"])
        # 次要间隔任务不受影响
        r = self.client.post("/api/schedules", json={"name": "每 60 秒", "action": "stop", "sid": "s1",
                                                     "interval_sec": 60})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["item"]["cron"], "")
        self.assertEqual(r.json()["item"]["interval_sec"], 60)

    def test_51_tick_uses_cron_next_run(self):
        sc.store_save = None  # noqa: F841 - 仅确认模块可用
        main.store_save("schedules", [{
            "id": "j1", "name": "cron 任务", "action": "eval", "enabled": True, "interval_sec": 60,
            "cron": "*/10 * * * *", "targets": [{"sid": "s1", "tid": "t1"}], "expression": "1",
            "next_run": 0, "last_run": 0,
        }])
        with mock.patch.object(sc.threading, "Thread") as thr:
            sc.schedule_tick()
        self.assertEqual(thr.call_count, 1)
        job = main.store_load("schedules", [])[0]
        self.assertEqual(int(job["next_run"]) % 600, 0)
        self.assertGreater(job["next_run"], 0)
        self.assertGreater(job["last_run"], 0)

    def test_52_run_now_route(self):
        r = self.client.post("/api/schedules", json={"name": "立即", "action": "stop", "sid": "s1"})
        jid = r.json()["item"]["id"]
        with mock.patch.object(sc.threading, "Thread") as thr:
            r = self.client.post(f"/api/schedules/{jid}/run")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["started"])
        self.assertEqual(thr.call_count, 1)
        self.assertEqual(self.client.post("/api/schedules/nope/run").status_code, 404)

    def test_53_schedule_run_records_history_and_event(self):
        main.store_save("schedules", [{
            "id": "j2", "name": "失败的 eval", "action": "eval", "enabled": True, "interval_sec": 60,
            "targets": [{"sid": "s1", "tid": "t1"}], "expression": "1",
        }])
        fired = []
        rule = au.save_trigger({"name": "任务失败通知", "event": "schedule.fail", "action": "stop",
                                "sid": "s-fail", "expression": ""})["item"]
        with mock.patch.object(main, "cdp_command", side_effect=RuntimeError("cdp boom")), \
                mock.patch.object(main, "stop_instance", side_effect=lambda sid: fired.append(sid)):
            sc.schedule_run(main.store_load("schedules", [])[0])
        hist = au.list_history("schedule")
        self.assertEqual(hist["total"], 1)
        self.assertEqual(hist["rows"][0]["status"], "error")
        self.assertIn("cdp boom", hist["rows"][0]["error"])
        self.assertEqual(fired, ["s-fail"])
        row = [r for r in au.list_triggers()["triggers"] if r["id"] == rule["id"]][0]
        self.assertEqual(row["fire_count"], 1)


class SnippetsImportExportTests(_Base):
    def setUp(self):
        super().setUp()
        self.client = TestClient(main.app)

    def test_60_group_saved_and_exported(self):
        r = self.client.post("/api/snippets", json={"name": "取标题", "code": "document.title", "group": "巡检"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["item"]["group"], "巡检")
        data = self.client.get("/api/snippets/export").json()
        self.assertEqual(data["format"], "cdp-snippets")
        self.assertEqual(data["snippets"][0]["group"], "巡检")
        self.assertEqual(data["snippets"][0]["code"], "document.title")

    def test_61_import_merge_skip_and_validation(self):
        self.client.post("/api/snippets", json={"name": "已有", "code": "old", "group": "G1"})
        payload = {"format": "cdp-snippets", "snippets": [
            {"name": "已有", "code": "new", "group": "G1"},
            {"name": "新增", "code": "1+1", "group": "G2"},
            {"name": "", "code": "x"},
            {"name": "无代码", "code": "  "},
        ]}
        out = self.client.post("/api/snippets/import", json=payload).json()
        self.assertEqual((out["added"], out["updated"], out["skipped"]), (1, 1, 2))
        rows = {x["name"]: x for x in self.client.get("/api/snippets").json()["snippets"]}
        self.assertEqual(rows["已有"]["code"], "new")
        self.assertEqual(rows["新增"]["group"], "G2")
        self.assertEqual(self.client.post("/api/snippets/import", json={"format": "other", "snippets": []}).status_code, 400)
        self.assertEqual(self.client.post("/api/snippets/import", json={"snippets": {}}).status_code, 400)
        self.assertEqual(self.client.post("/api/snippets/import", json={"snippets": [{"name": "a", "code": "b"}] * 201}).status_code, 400)


class AutomationApiTests(_Base):
    def setUp(self):
        super().setUp()
        self.client = TestClient(main.app)

    def test_70_trigger_routes(self):
        r = self.client.post("/api/triggers", json={"name": "退出停", "event": "instance.exited",
                                                    "action": "stop", "sid": "s1", "expression": ""})
        self.assertEqual(r.status_code, 200)
        tid = r.json()["item"]["id"]
        self.assertEqual(self.client.post("/api/triggers", json={"name": "x", "event": "bad", "action": "stop"}).status_code, 400)
        lst = self.client.get("/api/triggers").json()
        self.assertEqual(len(lst["triggers"]), 1)
        self.assertEqual(len(lst["events"]), 3)
        with mock.patch.object(main, "stop_instance", return_value=True):
            r = self.client.post(f"/api/triggers/{tid}/test", json={})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["ok"])
        self.assertTrue(self.client.delete(f"/api/triggers/{tid}").json()["removed"])

    def test_71_action_template_routes(self):
        r = self.client.post("/api/action-templates", json={"name": "打开并取标题", "steps": [
            {"type": "navigate", "url": "https://a.com/"}, {"type": "eval", "expression": "document.title"}]})
        self.assertEqual(r.status_code, 200)
        tid = r.json()["item"]["id"]
        self.assertEqual(len(self.client.get("/api/action-templates").json()["templates"]), 1)
        with mock.patch.object(main, "cdp_command", return_value={"result": {"result": {"value": "t"}}}) as cmd:
            r = self.client.post("/api/action-templates/run", json={"id": tid, "targets": [{"sid": "s1", "tid": "t1"}]})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["ok"], 1)
        self.assertEqual(cmd.call_count, 2)
        self.assertEqual(self.client.post("/api/action-templates/run", json={"id": "nope", "targets": [{"sid": "s1", "tid": "t1"}]}).status_code, 404)
        self.assertTrue(self.client.delete(f"/api/action-templates/{tid}").json()["removed"])

    def test_72_history_routes_and_batch_exec_records(self):
        with mock.patch.object(main, "cdp_command", return_value={"result": {"result": {"value": 1}}}):
            r = self.client.post("/api/batch/exec", json={"targets": [{"sid": "s1", "tid": "t1"}],
                                                          "method": "Runtime.evaluate",
                                                          "params": {"expression": "1"}})
        self.assertEqual(r.status_code, 200)
        r = self.client.get("/api/exec-history?kind=batch")
        self.assertEqual(r.status_code, 200)
        rows = r.json()["rows"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["kind"], "batch")
        self.assertEqual(rows[0]["ok"], 1)
        self.assertEqual(rows[0]["fail"], 0)
        self.assertIn("Runtime.evaluate", rows[0]["detail"])
        # 清空执行历史属于默认高危审批操作：先确认不带审批码会被 428 拦截
        blocked = self.client.delete("/api/exec-history")
        self.assertEqual(blocked.status_code, 428, blocked.text)
        self.assertTrue(blocked.json().get("approval_required"))
        hdr = self._approval_headers(self.client, "exec_history.clear", "执行历史")
        self.assertEqual(self.client.delete("/api/exec-history", headers=hdr).json()["removed"], 1)
        self.assertEqual(self.client.get("/api/exec-history").json()["total"], 0)


if __name__ == "__main__":
    unittest.main()
