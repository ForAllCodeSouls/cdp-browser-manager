"""第 8 轮日志、时间与提示友好度回归测试。

覆盖：日志时区后缀、取证正文脱敏、CDP 控制台时间折算与窗口过滤、删除失败可见性。
运行：python -m unittest test_r8_fixes -v
"""

import json
import logging
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="cdp-r8-test-"))
sys.path.insert(0, str(ROOT / "app"))

import forensics_core as fc


class R8LogFormatTests(unittest.TestCase):
    def test_tz_formatter_appends_offset(self):
        import importlib
        with mock.patch("docker.from_env", return_value=mock.MagicMock()), \
                mock.patch("threading.Thread.start", lambda self: None):
            import main as appmain
            importlib.reload(appmain)
        rec = logging.LogRecord("t", logging.INFO, __file__, 1, "hello", (), None)
        out = appmain._TzFormatter("%(asctime)s %(message)s").format(rec)
        offset = time.strftime("%z", time.localtime(rec.created))
        self.assertTrue(out.endswith(" " + offset + " hello"), out)
        # 日志抽屉读 docker logs（basicConfig 的 stderr 处理器），同样必须带时区
        stderr_fmt = [type(h.formatter).__name__ for h in logging.getLogger().handlers
                      if isinstance(h.formatter, logging.Formatter)
                      and getattr(h.formatter, "_fmt", "") == appmain._LOG_FMT]
        self.assertTrue(stderr_fmt and all(x == "_TzFormatter" for x in stderr_fmt), stderr_fmt)


class R8ForensicsTests(unittest.TestCase):
    def setUp(self):
        self.fake = SimpleNamespace(
            _mask_secrets_text=lambda x: str(x or "").replace("SECRET123", "***"),
            DATA_DIR=tempfile.mkdtemp(prefix="cdp-r8-data-"),
            audit=lambda *a, **kw: None,
        )
        self.patcher = mock.patch.object(fc, "_m", return_value=self.fake)
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()

    def test_inline_bodies_masks_secrets(self):
        cap = SimpleNamespace(_har_fetch_body=lambda raw, timeout=2.0: ("token=SECRET123", False))
        records = [{"seq": 1}]
        with mock.patch.object(fc, "_cap", return_value=cap):
            out = fc._inline_bodies(records, {1: "raw"})
        self.assertEqual(out["inlined"], 1)
        self.assertEqual(records[0]["_body"]["text"], "token=***")

    def test_collect_console_normalizes_monotonic_ts_and_window(self):
        mono_now = time.monotonic()
        now = time.time()
        window = 60.0
        recent = {
            "method": "Runtime.consoleAPICalled",
            "params": {"timestamp": mono_now - 5, "type": "log"},
        }
        old = {
            "method": "Runtime.consoleAPICalled",
            "params": {"timestamp": mono_now - 3600, "type": "log"},
        }
        fake_dt = SimpleNamespace(
            _dt_event_cache={("sid", "tid"): [json.dumps(recent), json.dumps(old)]},
            _dt_event_lock=threading.Lock(),
        )
        with mock.patch.object(fc, "_dt", return_value=fake_dt):
            out = fc._collect_console(now, window, [])
        self.assertEqual(len(out), 1, "窗口外旧事件应被过滤")
        # 折算后应接近 now - 5 秒，而非 1970 年
        self.assertAlmostEqual(out[0]["ts"], now - 5, delta=2)

    def test_delete_failure_returns_500(self):
        try:
            from fastapi import FastAPI
            from fastapi.testclient import TestClient
        except ImportError:
            self.skipTest("需要 fastapi / httpx")
        app = FastAPI()
        fc.register(app)
        with mock.patch.object(fc, "get_pack", return_value={"id": "f" + "0" * 20}), \
                mock.patch.object(fc, "delete_pack", return_value=False), \
                TestClient(app, raise_server_exceptions=False) as client:
            r = client.delete("/api/forensics/f" + "0" * 20)
        self.assertEqual(r.status_code, 500, r.text)
        self.assertIn("删除取证包失败", r.text)


if __name__ == "__main__":
    unittest.main()
