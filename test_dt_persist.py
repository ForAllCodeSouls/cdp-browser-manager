"""DevTools 事件 / body 缓存落盘的契约测试。

验证重启不丢数据的完整闭环：
  - 事件 / body put 后强制落盘 → 文件生成、内容正确、无 .tmp 残留（原子替换）
  - 清空内存缓存后 _dt_persist_restore() 能原样恢复（事件顺序 / body LRU）
  - 超大 body 不落盘（防止单条响应体撑爆文件）
  - 目标数超过 DT_PERSIST_MAX_TARGETS 只保留最新的
  - DT_PERSIST=0 时 put 不触发任何写盘
  - 节流：间隔内的重复 put 只落一次盘
  - clear 后落盘不再恢复已清目标

运行：python -m unittest test_dt_persist -v
"""

import os
import sys
import tempfile
import unittest
import json
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent
DATA_TMP = Path(tempfile.mkdtemp(prefix="cdp-dtpersist-test-"))
os.environ["DATA_DIR"] = str(DATA_TMP)
os.environ["DT_PERSIST_INTERVAL"] = "0"  # 测试里每次 put 都立即落盘，方便断言
os.environ.pop("API_KEY", None)
sys.path.insert(0, str(ROOT / "app"))


class DtPersistTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with mock.patch("docker.from_env", return_value=mock.MagicMock()), \
                mock.patch("threading.Thread.start", lambda self: None):
            import main as appmain
        cls.m = appmain
        import devtools_core
        cls.core = devtools_core

    def setUp(self):
        self.core._dt_event_cache.clear()
        self.core._dt_body_cache.clear()
        self.core._dt_persist_dirty[0] = False
        self.core._dt_persist_last[0] = 0.0
        f = self.core._dt_persist_path()
        if f.exists():
            f.unlink()

    def _flush(self):
        self.assertTrue(self.core._dt_persist_flush_now())

    # ---- 1. 事件落盘 + 恢复闭环 ----
    def test_01_events_roundtrip(self):
        key = (9223, "TID-EV")
        for i in range(3):
            self.core._dt_event_put(key, json.dumps({"method": "Network.loadingFinished",
                                                     "params": {"requestId": f"r{i}"}}))
        self._flush()
        f = self.core._dt_persist_path()
        self.assertTrue(f.exists())
        self.assertFalse(f.with_suffix(".json.tmp").exists(), "原子替换后不应残留 .tmp")
        # 清空内存后恢复：帧顺序与内容一致
        self.core._dt_event_cache.clear()
        n = self.core._dt_persist_restore()
        self.assertGreaterEqual(n, 1)
        frames = self.core._dt_event_replay(key)
        self.assertEqual(len(frames), 3)
        self.assertIn("r2", frames[-1])

    # ---- 2. body 落盘 + 恢复闭环 ----
    def test_02_bodies_roundtrip(self):
        key = (9223, "TID-BD")
        self.core._dt_body_put(key, "rid-1", {"body": "<html>hi</html>", "base64Encoded": False})
        self.core._dt_body_put(key, "rid-2", {"body": "{}", "base64Encoded": False})
        self._flush()
        self.core._dt_body_cache.clear()
        self.core._dt_persist_restore()
        self.assertEqual(self.core._dt_body_get(key, "rid-1")["body"], "<html>hi</html>")
        self.assertEqual(self.core._dt_body_get(key, "rid-2")["body"], "{}")

    # ---- 3. 超大 body 不落盘 ----
    def test_03_oversized_body_skipped(self):
        key = (9223, "TID-BIG")
        big = {"body": "x" * (self.core.DT_PERSIST_MAX_BODY_BYTES + 10), "base64Encoded": False}
        self.core._dt_body_put(key, "rid-big", big)
        self._flush()
        data = json.loads(self.core._dt_persist_path().read_text(encoding="utf-8"))
        self.assertEqual(data["bodies"].get("9223:TID-BIG"), {})

    # ---- 4. 目标数上限：只保留最新的 ----
    def test_04_target_cap(self):
        for i in range(self.core.DT_PERSIST_MAX_TARGETS + 5):
            self.core._dt_event_put((9000 + i, "T"), "{}")
        self._flush()
        data = json.loads(self.core._dt_persist_path().read_text(encoding="utf-8"))
        self.assertLessEqual(len(data["events"]), self.core.DT_PERSIST_MAX_TARGETS)
        # 最新的在后面（dict 保序，截取尾部），最老的被丢弃
        self.assertNotIn(f"9000:T", data["events"])
        self.assertIn(f"{9000 + self.core.DT_PERSIST_MAX_TARGETS + 4}:T", data["events"])

    # ---- 5. DT_PERSIST=0 时不写盘 ----
    def test_05_disabled_no_write(self):
        self.core.DT_PERSIST_ENABLED = False
        try:
            self.core._dt_event_put((9300, "T-OFF"), "{}")
        finally:
            self.core.DT_PERSIST_ENABLED = True
        self.assertFalse(self.core._dt_persist_path().exists())

    # ---- 6. 节流：间隔内只置脏，多次 put 合并为一次落盘 ----
    def test_06_throttle(self):
        self.core.DT_PERSIST_INTERVAL = 60  # 60 秒内只落一次
        try:
            calls = []
            with mock.patch.object(self.core, "_dt_persist_flush_now",
                                   side_effect=lambda: (calls.append(1) or True)):
                self.core._dt_event_put((9301, "T-TH"), "{}")
                self.core._dt_event_put((9301, "T-TH"), "{}")
                self.core._dt_event_put((9301, "T-TH"), "{}")
                # B-15：put 热路径只置脏标记，不再同步落盘（磁盘 IO 移出事件泵线程）。
                self.assertEqual(calls, [], "put 热路径不得直接落盘")
                self.assertTrue(self.core._dt_persist_dirty[0])
                # 把上次落盘时刻拨回 120 秒前，确保「到间隔」判定稳定成立。
                self.core._dt_persist_last[0] = self.core._time.monotonic() - 120
                self.assertTrue(self.core._dt_persist_flush_if_due())
                self.assertEqual(len(calls), 1, "60 秒间隔内三次 put 只应合并为一次落盘")
                # 刚落盘后脏标记已清、间隔未到，不应再次落盘。
                self.assertFalse(self.core._dt_persist_flush_if_due())
                self.assertEqual(len(calls), 1)
        finally:
            self.core.DT_PERSIST_INTERVAL = 0

    # ---- 7. clear 后不再恢复已清目标 ----
    def test_07_clear_persisted(self):
        key = (9302, "T-CLR")
        self.core._dt_event_put(key, "{}")
        self._flush()
        self.core._dt_event_clear(key)
        self._flush()
        self.core._dt_event_cache.clear()
        self.core._dt_persist_restore()
        self.assertEqual(self.core._dt_event_replay(key), [])

    # ---- 8. restore 对损坏文件安全（返回 0，不抛异常）----
    def test_08_restore_tolerates_corrupt_file(self):
        f = self.core._dt_persist_path()
        f.write_text("{not json", encoding="utf-8")
        self.assertEqual(self.core._dt_persist_restore(), 0)

    # ---- 9. restore 对结构畸形文件安全（不得抛 AttributeError 致启动崩溃）----
    def test_09_restore_tolerates_wrong_shape(self):
        """存量 dt_cache.json 顶层或 events/bodies 容器非 dict 时，
        _dt_persist_restore 在模块 import 期被无条件调用，任何异常都会导致
        服务无法启动。必须全部安全跳过（P0 启动健壮性）。"""
        f = self.core._dt_persist_path()
        bad_payloads = [
            "[]",                                            # 顶层 list
            "123",                                           # 顶层 number
            '"a string"',                                    # 顶层 string
            json.dumps({"v": 1, "events": [1, 2], "bodies": {}}),   # events 非 dict
            json.dumps({"v": 1, "events": {}, "bodies": [1, 2]}),   # bodies 非 dict
            json.dumps({"v": 1, "events": "x", "bodies": "y"}),     # 双非 dict
        ]
        for payload in bad_payloads:
            with self.subTest(payload=payload[:40]):
                f.write_text(payload, encoding="utf-8")
                try:
                    self.core._dt_persist_restore()
                except AttributeError as e:
                    self.fail(f"结构畸形不应抛 AttributeError: {e}")


if __name__ == "__main__":
    unittest.main()
