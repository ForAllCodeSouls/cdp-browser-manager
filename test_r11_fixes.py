"""第 11 轮产品化功能链路回归测试。

覆盖：Webhook 禁重定向、配置备份读取失败可见、配置恢复类型预检与失败明细、
批量执行超 100 项显式标记截断。
运行：python -m unittest test_r11_fixes -v
"""

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="cdp-r11-test-"))
sys.path.insert(0, str(ROOT / "app"))

import features_core as fc


def _run(coro):
    return asyncio.run(coro)


class R11FeaturesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cdp-r11-data-")
        self.files = {}
        for k in fc.BACKUP_KEYS:
            self.files[k] = os.path.join(self.tmp, k + ".json")
        self.audits = []

        async def _parse(req):
            return await req.json()

        self.fake = SimpleNamespace(
            STORE_FILES=self.files,
            _STORE_LOCK=__import__("threading").Lock(),
            log=SimpleNamespace(warning=lambda *a, **kw: None),
            audit=lambda action, target="", detail="": self.audits.append((action, detail)),
            require_approval=lambda *a, **kw: None,
            parse_json_body=_parse,
            _load_json=lambda path, default=None: self._load(path, default),
            _save_json=lambda path, value: self._save(path, value),
        )
        self.data = {}
        self.fail_save = set()
        self.patcher = mock.patch.object(fc, "_m", return_value=self.fake)
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()

    def _load(self, path, default=None):
        if path in self.fail_save:
            return default
        if not os.path.exists(path):
            return default
        with open(path, encoding="utf-8") as f:
            return json.load(f)

    def _save(self, path, value):
        if path in self.fail_save:
            return False
        with open(path, "w", encoding="utf-8") as f:
            json.dump(value, f, ensure_ascii=False)
        return True

    def _req(self, payload):
        async def _json():
            return payload
        return SimpleNamespace(json=_json)

    def test_webhook_disables_redirect(self):
        self.assertIsNone(fc._NoRedirectHandler().redirect_request(
            None, None, 302, "Found", {}, "http://evil.example/hook"))

    def test_export_marks_unreadable_keys(self):
        self.fail_save.add(self.files["audit"])
        with open(self.files["tags"], "w", encoding="utf-8") as f:
            json.dump({"a": 1}, f)
        resp = _run(fc.api_config_export())
        body = json.loads(resp.body)
        self.assertEqual(body["format"], "cdp-manager-backup")
        self.assertNotIn("audit", body["data"])
        self.assertIn("audit", body["failed"])
        self.assertEqual(body["data"]["tags"], {"a": 1})
        self.assertIn("读取失败 audit", self.audits[-1][1])

    def test_import_reports_skipped_invalid_types(self):
        out = _run(fc.api_config_import(self._req({
            "format": "cdp-manager-backup",
            "version": fc.BACKUP_VERSION,
            "data": {"tags": "not-an-object"},
        })))
        self.assertEqual(out["restored"], [])
        self.assertEqual(out["skipped"], ["tags"])
        self.assertIn("跳过 tags", self.audits[-1][1])

    def test_import_reports_partial_write_failure(self):
        self.fail_save.add(self.files["audit"])
        with self.assertRaises(Exception) as ctx:
            _run(fc.api_config_import(self._req({
                "format": "cdp-manager-backup",
                "version": fc.BACKUP_VERSION,
                "data": {"tags": {"x": 1}, "audit": [1, 2]},
            })))
        self.assertEqual(ctx.exception.status_code, 500)
        # R16：部分失败整批回滚，不再留下「报 500 却已恢复部分文件」的不一致状态。
        self.assertIn("已回滚", ctx.exception.detail)
        self.assertIn("audit", ctx.exception.detail)
        self.assertIsNone(self._load(self.files["tags"]))


class R11BatchTruncationTests(unittest.TestCase):
    def test_batch_exec_exposes_truncation_flag(self):
        import inspect
        import importlib
        with mock.patch("docker.from_env", return_value=mock.MagicMock()), \
                mock.patch("threading.Thread.start", lambda self: None):
            import main as appmain
            importlib.reload(appmain)
        src = inspect.getsource(appmain.api_batch_exec)
        self.assertIn("truncated = len(targets) > 100", src)
        self.assertIn('"truncated": truncated', src)


if __name__ == "__main__":
    unittest.main()
