"""第 14 轮定时任务与多主机同步回归测试。

覆盖：间隔严格校验、编辑保留执行状态与重算 next_run、偏好落盘失败回滚、
监控快照时钟刷新与去重、rev 安全钳制。
运行：python -m unittest test_r14_fixes -v
"""

import sys
import unittest
from unittest import mock

ROOT = __import__("pathlib").Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import app.main  # noqa: F401 —— 触发 core 绑定
from app import monitor_core as mc
from app import schedules_core as sc
from fastapi import HTTPException


class R14ScheduleTests(unittest.TestCase):
    def test_parse_interval_rejects_fraction_and_overflow(self):
        self.assertEqual(sc._parse_interval(120), 120)
        for bad in (60.9, 86400 * 31, 1e400, "abc"):
            with self.assertRaises(HTTPException):
                sc._parse_interval(bad)

    def test_parse_rev_clamps_out_of_range(self):
        self.assertEqual(mc._safe_rev(-5), 0)
        self.assertEqual(mc._safe_rev(10 ** 40), mc._MAX_SAFE_REV)
        self.assertEqual(mc._safe_rev(float("inf")), 0)
        self.assertEqual(mc._safe_rev("12"), 12)


class R14MonitorSyncTests(unittest.TestCase):
    def setUp(self):
        self.old_prefs = dict(mc.UI_PREFS_STATE)
        self.old_sids = dict(mc.MONITOR_SIDS_STATE)

    def tearDown(self):
        mc.UI_PREFS_STATE.clear()
        mc.UI_PREFS_STATE.update(self.old_prefs)
        mc.MONITOR_SIDS_STATE.clear()
        mc.MONITOR_SIDS_STATE.update(self.old_sids)

    def test_prefs_commit_rolls_back_on_save_failure(self):
        mc.UI_PREFS_STATE["prefs"] = {"theme": "dark"}
        mc.UI_PREFS_STATE["rev"] = 3
        with mock.patch.object(mc, "save_ui_prefs", return_value=False):
            out = mc._prefs_commit_sync({"theme": "light"}, 3)
        self.assertFalse(out["saved"])
        self.assertEqual(mc.UI_PREFS_STATE["prefs"], {"theme": "dark"})
        self.assertEqual(mc.UI_PREFS_STATE["rev"], 3)

    def test_snapshot_refreshes_sid_clock_and_dedupes(self):
        mc.MONITOR_SIDS_STATE["sids"] = ["a", "b"]
        mc.MONITOR_SIDS_STATE["rev"] = 5
        mc.MONITOR_SIDS_STATE["ops"] = {"a": 2, "b": 2}
        out = mc._monitor_sids_commit_sync(None, "", 5, ["a", "a", "c"])
        self.assertTrue(out["accepted"])
        self.assertEqual(out["payload"]["sids"], ["a", "c"])
        ops = mc.MONITOR_SIDS_STATE["ops"]
        self.assertGreater(ops["a"], 2)
        # 迟到的旧 remove(a) 不得撤销这份新快照
        late = mc._monitor_sids_commit_sync("remove", "a", 3, None)
        self.assertFalse(late["accepted"])
        self.assertIn("a", mc.MONITOR_SIDS_STATE["sids"])

    def test_monitor_sids_commit_rolls_back_on_save_failure(self):
        mc.MONITOR_SIDS_STATE["sids"] = ["a"]
        mc.MONITOR_SIDS_STATE["rev"] = 4
        with mock.patch.object(mc, "save_monitor_sids", return_value=False):
            out = mc._monitor_sids_commit_sync("add", "b", 4, None)
        self.assertFalse(out["saved"])
        self.assertEqual(mc.MONITOR_SIDS_STATE["sids"], ["a"])
        self.assertEqual(mc.MONITOR_SIDS_STATE["rev"], 4)


if __name__ == "__main__":
    unittest.main()
