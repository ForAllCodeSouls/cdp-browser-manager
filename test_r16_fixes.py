"""第 16 轮导入导出与持久化恢复回归测试。

覆盖：备份版本严格校验、按键类型校验、部分写失败字节级回滚、导出失败清单、
录制超大数值与缺省 events 保留、保险库防覆盖与锁状态复核、前端备份序号隔离。
运行：python -m unittest test_r16_fixes -v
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
sys.path.insert(0, str(ROOT))

import app.main as m  # noqa: F401 —— 触发 core 绑定
from app import extras_core as ec
from app import features_core as fc
from app import store_core as sc
from fastapi import HTTPException


def _run(coro):
    return asyncio.run(coro)


class R16FeaturesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cdp-r16-data-")
        self.files = {k: os.path.join(self.tmp, k + ".json") for k in fc.BACKUP_KEYS}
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
        self.fail_save = set()
        self.patcher = mock.patch.object(fc, "_m", return_value=self.fake)
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()

    def _load(self, path, default=None):
        if path in self.fail_save or not os.path.exists(path):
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

    def test_version_rejects_bool_and_negative(self):
        for v in (True, False, -1, 0, 2, "1"):
            with self.assertRaises(HTTPException) as ctx:
                _run(fc.api_config_import(self._req({
                    "format": "cdp-manager-backup", "version": v, "data": {},
                })))
            self.assertEqual(ctx.exception.status_code, 400)

    def test_per_key_type_check(self):
        out = _run(fc.api_config_import(self._req({
            "format": "cdp-manager-backup", "version": 1,
            "data": {"tags": [1, 2], "recordings": {"a": 1}, "vault": {"salt": "x"}},
        })))
        self.assertEqual(out["restored"], ["vault"])
        self.assertEqual(set(out["skipped"]), {"tags", "recordings"})

    def test_partial_failure_restores_exact_bytes(self):
        raw = b'{\n  "keep": true\n}\n'
        Path(self.files["tags"]).write_bytes(raw)
        self.fail_save.add(self.files["audit"])
        with self.assertRaises(HTTPException) as ctx:
            _run(fc.api_config_import(self._req({
                "format": "cdp-manager-backup", "version": 1,
                "data": {"tags": {"x": 1}, "audit": [1, 2]},
            })))
        self.assertEqual(ctx.exception.status_code, 500)
        self.assertEqual(Path(self.files["tags"]).read_bytes(), raw)


class R16RecordingsTests(unittest.TestCase):
    def test_huge_numbers_do_not_overflow(self):
        huge = 10 ** 400
        ev = sc._clean_rec_events([{
            "t": "click", "x": huge, "y": -huge, "nx": huge, "ny": huge, "delay": huge,
        }])[0]
        # 超大整数触发 OverflowError 后按异常字段丢弃，而不是让整个保存 500。
        self.assertEqual(ev["x"], 0)
        self.assertEqual(ev["y"], 0)
        self.assertNotIn("nx", ev)
        self.assertNotIn("delay", ev)
        self.assertIsNone(sc._clean_delay(huge))

    def test_recordings_save_preserves_events_when_omitted(self):
        with mock.patch.object(sc, "_load_list", return_value=[
            {"id": "r1", "name": "old", "events": [{"t": "key", "key": "a"}]},
        ]), mock.patch.object(sc, "_save_or_500") as save:
            async def _parse(req):
                return {"id": "r1", "name": "renamed"}
            with mock.patch.object(m, "parse_json_body", _parse):
                _run(sc.api_recordings_save(SimpleNamespace()))
            item = save.call_args[0][1][0]
            self.assertEqual(item["name"], "renamed")
            self.assertEqual(item["events"], [{"t": "key", "key": "a"}])

            async def _bad(req):
                return {"id": "r1", "events": "not-a-list"}
            with mock.patch.object(m, "parse_json_body", _bad):
                with self.assertRaises(HTTPException) as ctx:
                    _run(sc.api_recordings_save(SimpleNamespace()))
            self.assertEqual(ctx.exception.status_code, 400)


class R16VaultTests(unittest.TestCase):
    def test_init_refuses_existing_nonempty_file(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "vault.json"
            p.write_text("{corrupt", encoding="utf-8")
            fake = SimpleNamespace(
                STORE_FILES={"vault": p},
                _STORE_LOCK=__import__("threading").Lock(),
                parse_json_body=lambda req: asyncio.sleep(0, result={"password": "longpassword"}),
                _save_json=lambda *a, **kw: self.fail("must not overwrite"),
            )
            with mock.patch.object(ec, "_m", return_value=fake):
                with self.assertRaises(HTTPException) as ctx:
                    _run(ec.api_vault_init(SimpleNamespace()))
            self.assertEqual(ctx.exception.status_code, 409)
            self.assertEqual(p.read_text(encoding="utf-8"), "{corrupt")

    def test_secret_put_fails_closed_if_locked_during_parse(self):
        old_key = ec._vault_key["key"]
        try:
            with mock.patch.object(ec, "vault_unlocked", return_value=True), \
                    mock.patch.object(m, "parse_json_body",
                                      lambda req: asyncio.sleep(0, result={"name": "a", "value": "b"})), \
                    mock.patch.object(m, "_STORE_LOCK", __import__("threading").Lock()):
                with mock.patch.dict(ec._vault_key, {"key": None}):
                    with self.assertRaises(HTTPException) as ctx:
                        _run(ec.api_vault_secrets_put(SimpleNamespace()))
                    self.assertEqual(ctx.exception.status_code, 423)
        finally:
            ec._vault_key["key"] = old_key

    def test_secret_name_overlong_rejected(self):
        old_key = ec._vault_key["key"]
        try:
            with mock.patch.object(ec, "vault_unlocked", return_value=True), \
                    mock.patch.object(m, "parse_json_body",
                                      lambda req: asyncio.sleep(0, result={"name": "x" * 101, "value": "v"})):
                with self.assertRaises(HTTPException) as ctx:
                    _run(ec.api_vault_secrets_put(SimpleNamespace()))
                self.assertEqual(ctx.exception.status_code, 400)
        finally:
            ec._vault_key["key"] = old_key


class R16BackupUiTests(unittest.TestCase):
    def test_backup_functions_have_seq_guard_and_abort(self):
        js = (ROOT / "app" / "static" / "js" / "06-boot.js").read_text(encoding="utf-8")
        start = js.index("// ---- 配置备份 / 恢复 ----")
        end = js.index("// ---- 异常主动通知配置 ----")
        seg = js[start:end]
        self.assertIn("let backupSeq = 0;", seg)
        self.assertIn("if (seq !== backupSeq) return;", seg)
        self.assertIn("reader.onabort =", seg)
        self.assertIn("请先选择备份文件", seg)


if __name__ == "__main__":
    unittest.main()
