# -*- coding: utf-8 -*-
"""R28 修复回归：审计落盘失败不更新锚点、清空与锚点同临界区、删除未命中不写盘、
库容量上限、模板配置限长、快照配额清理失败即停与新快照存活性检查、prune 串行与统计。"""
import asyncio
import json
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from app import store_core as sto
from app import sniff_ext_core as se
from app import resilience_core as rc
import app.main as main


class _FakeWS:
    pass


class AuditR28Tests(unittest.TestCase):
    def setUp(self):
        self.saved = []
        self.anchor_calls = []
        self.fake = SimpleNamespace(
            _STORE_LOCK=threading.RLock(),
            _save_json=lambda path, data: self.save_ok,
            _load_json=lambda path, default: [],
            _mask_secrets_text=lambda s: s,
            audit=lambda *a, **k: None,
            log=SimpleNamespace(warning=lambda *a, **k: self.log_warnings.append(a[0] % (a[1:] or ("",)))),
            DATA_DIR=tempfile.mkdtemp(prefix="r28-audit-"),
        )
        self.log_warnings = []
        self.save_ok = True
        self.patcher = mock.patch.object(sto, "_m", return_value=self.fake)
        self.patcher.start()
        self.sec_patcher = mock.patch.object(sto, "_security", return_value=SimpleNamespace(
            audit_anchor_after_write=lambda rows: self.anchor_calls.append(list(rows)),
            audit_anchor_reset=lambda: self.anchor_calls.append("reset"),
        ))
        self.sec_patcher.start()
        self.audit_done_patcher = mock.patch.object(sto, "AUDIT_DONE",
                                                    SimpleNamespace(set=lambda v: None))
        self.audit_done_patcher.start()

    def tearDown(self):
        self.patcher.stop()
        self.sec_patcher.stop()
        self.audit_done_patcher.stop()
        shutil.rmtree(self.fake.DATA_DIR, ignore_errors=True)

    def test_save_failure_skips_anchor(self):
        """落盘失败时锚点绝不更新，且静默告警不抛异常。"""
        self.save_ok = False
        sto.audit("test.action", detail="x")  # 不应抛
        self.assertEqual(self.anchor_calls, [], "未持久化的记录不得送锚点")
        self.assertTrue(self.log_warnings)

    def test_save_success_updates_anchor_in_lock(self):
        self.save_ok = True
        sto.audit("test.ok", detail="y")
        self.assertEqual(len(self.anchor_calls), 1)
        self.assertEqual(len(self.anchor_calls[0]), 1)

    def test_clear_saves_empty_then_resets_anchor(self):
        """清空审计：先保存空列表再重置锚点，且保存失败时报 500 不重置。"""
        order = []
        self.fake._save_json = lambda path, data: (
            order.append("save") or True)

        class Req:
            headers = {}

        with mock.patch.object(sto, "_m", return_value=SimpleNamespace(
                require_approval=lambda *a, **k: None,
                _STORE_LOCK=self.fake._STORE_LOCK,
                _save_json=self.fake._save_json)):
            out = asyncio.run(sto.api_audit_clear(Req()))
        self.assertTrue(out["ok"])
        self.assertEqual(order, ["save"])
        self.assertIn("reset", self.anchor_calls)

        order.clear()
        self.anchor_calls.clear()
        self.save_ok = False
        self.fake._save_json = lambda path, data: False
        with mock.patch.object(sto, "_m", return_value=SimpleNamespace(
                require_approval=lambda *a, **k: None,
                _STORE_LOCK=self.fake._STORE_LOCK,
                _save_json=self.fake._save_json)):
            with self.assertRaises(Exception) as ctx:
                asyncio.run(sto.api_audit_clear(Req()))
        self.assertEqual(getattr(ctx.exception, "status_code", None), 500)
        self.assertNotIn("reset", self.anchor_calls, "保存失败不得重置锚点")


class DeleteMissR28Tests(unittest.TestCase):
    def setUp(self):
        self.store = {"instance_tags": {"s1": {"label": "x", "tags": []}},
                      "js_snippets": [{"id": "a", "name": "A"}],
                      "instance_templates": [{"id": "t1", "config": {}}],
                      "recordings": [{"id": "r1", "events": []}]}
        self.saves = []
        self.p = mock.patch.object(sto, "_m", return_value=SimpleNamespace(
            _STORE_LOCK=threading.RLock(),
            _load_json=lambda path, default: self.store.get(Path(path).stem, default if default is not None else []),
            _save_json=lambda path, data: self.saves.append((Path(path).stem, data)) or True,
            parse_json_body=None,
            audit=lambda *a, **k: None,
            log=SimpleNamespace(warning=lambda *a, **k: None),
            DATA_DIR=".",
        ))
        self.p.start()
        self.done_p = mock.patch.object(sto, "AUDIT_DONE", SimpleNamespace(set=lambda v: None))
        self.done_p.start()

    def tearDown(self):
        self.p.stop()
        self.done_p.stop()

    def test_miss_does_not_write(self):
        self.saves.clear()
        out = asyncio.run(sto.api_tags_delete("nope"))
        self.assertTrue(out["ok"] and out["removed"] is False)
        self.assertEqual(self.saves, [], "未命中删除不得写盘")

        out = asyncio.run(sto.api_snippets_delete("nope"))
        self.assertTrue(out["removed"] is False)
        out = asyncio.run(sto.api_templates_delete("nope"))
        self.assertTrue(out["removed"] is False)
        out = asyncio.run(sto.api_recordings_delete("nope"))
        self.assertTrue(out["removed"] is False)
        self.assertEqual(self.saves, [])

    def test_hit_writes_once(self):
        self.saves.clear()
        out = asyncio.run(sto.api_snippets_delete("a"))
        self.assertTrue(out["removed"] is True)
        self.assertEqual(len(self.saves), 1)


class CapsR28Tests(unittest.TestCase):
    def _store(self, kind, n, tmpl_cfg=None):
        return [{("id" if i else "id"): "k%d" % i, "name": "n%d" % i,
                 **({"config": tmpl_cfg or {}} if kind == "templates" else {})}
                for i in range(n)]

    def setUp(self):
        self.fake_store = {}
        async def _parse(req):
            return getattr(req, "body_obj", None)

        self.p = mock.patch.object(sto, "_m", return_value=SimpleNamespace(
            _STORE_LOCK=threading.RLock(),
            _load_json=lambda path, default: self.fake_store.get(Path(path).stem, []),
            _save_json=lambda path, data: self.fake_store.__setitem__(Path(path).stem, data) or True,
            parse_json_body=_parse,
            audit=lambda *a, **k: None,
            log=SimpleNamespace(warning=lambda *a, **k: None),
            DATA_DIR=".",
        ))
        self.p.start()
        self.done_p = mock.patch.object(sto, "AUDIT_DONE", SimpleNamespace(set=lambda v: None))
        self.done_p.start()

    def tearDown(self):
        self.p.stop()
        self.done_p.stop()

    def _req(self, obj):
        class Req:
            body_obj = obj
            async def json(self):
                return obj
        return Req()

    def test_snippets_cap(self):
        self.fake_store["js_snippets.json" if False else "js_snippets"] = [
            {"id": "k%d" % i} for i in range(sto.SNIPPETS_MAX)]
        with self.assertRaises(Exception) as ctx:
            asyncio.run(sto.api_snippets_save(self._req({"name": "new", "code": "x"})))
        self.assertEqual(getattr(ctx.exception, "status_code", None), 400)
        # 更新已有条目不受上限约束
        out = asyncio.run(sto.api_snippets_save(self._req({"id": "k0", "name": "upd", "code": "x"})))
        self.assertTrue(out["ok"])

    def test_templates_cap_and_config_size(self):
        self.fake_store["instance_templates"] = [
            {"id": "k%d" % i, "config": {}} for i in range(sto.TEMPLATES_MAX)]
        with self.assertRaises(Exception) as ctx:
            asyncio.run(sto.api_templates_save(self._req({"name": "n", "config": {}})))
        self.assertEqual(getattr(ctx.exception, "status_code", None), 400)
        big = {"blob": "x" * (sto.TEMPLATE_CONFIG_MAX_BYTES + 100)}
        with self.assertRaises(Exception) as ctx2:
            asyncio.run(sto.api_templates_save(self._req({"id": "k0", "name": "n", "config": big})))
        self.assertEqual(getattr(ctx2.exception, "status_code", None), 413)
        # config 非对象拒绝
        with self.assertRaises(Exception) as ctx3:
            asyncio.run(sto.api_templates_save(self._req({"id": "k0", "name": "n", "config": [1]})))
        self.assertEqual(getattr(ctx3.exception, "status_code", None), 400)

    def test_recordings_and_tags_cap(self):
        self.fake_store["recordings"] = [{"id": "k%d" % i, "events": []} for i in range(sto.RECORDINGS_MAX)]
        with self.assertRaises(Exception) as ctx:
            asyncio.run(sto.api_recordings_save(self._req({"name": "n", "events": []})))
        self.assertEqual(getattr(ctx.exception, "status_code", None), 400)
        self.fake_store["instance_tags"] = {"s%d" % i: {} for i in range(sto.TAGS_MAX)}

        class TagReq:
            body_obj = {"label": "x", "tags": []}
            async def json(self):
                return self.body_obj

        with self.assertRaises(Exception) as ctx2:
            asyncio.run(sto.api_tags_set("newsid", TagReq()))
        self.assertEqual(getattr(ctx2.exception, "status_code", None), 400)


class SnapR28Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="r28-snap-"))
        self.p = mock.patch.object(se, "_snap_dir", return_value=self.tmp / "snaps")
        self.p.start()

    def tearDown(self):
        self.p.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _fake_snap_files(self, d, first):
        real_stat = Path.stat

        def fn():
            out = []
            for p in sorted(d.glob("*.json")):
                try:
                    st = real_stat(p)
                    mt = st.st_mtime - 1000 if p == first else st.st_mtime
                    out.append((mt, st.st_size, p))
                except OSError:
                    continue
            out.sort(key=lambda x: x[0])
            return out
        return fn

    def test_enforce_stops_on_undeletable_oldest(self):
        """最旧文件删不掉时立即停止清理：其余旧快照不得被连带删除。"""
        d = self.tmp / "snaps"
        d.mkdir(parents=True)
        older = d / ("s" + "a" * 16 + ".json")
        newer = d / ("s" + "b" * 16 + ".json")
        older.write_text("{}", encoding="utf-8"); newer.write_text("{}", encoding="utf-8")
        real_unlink = Path.unlink

        def fake_unlink(self_, *a, **k):
            if self_ == older:
                raise OSError(13, "denied")
            return real_unlink(self_, *a, **k)

        with mock.patch.object(se, "SNAP_MAX", 1), \
                mock.patch.object(se, "_snap_files", side_effect=self._fake_snap_files(d, older)), \
                mock.patch.object(Path, "unlink", autospec=True, side_effect=fake_unlink):
            ok = se._enforce_snap_limits()
        self.assertFalse(ok, "超额且最旧删不掉必须返回 False")
        self.assertTrue(older.exists() and newer.exists(), "一个都删不掉时不得连带删除")

    def test_quota_over_undeletable_returns_false(self):
        d = self.tmp / "snaps"
        d.mkdir(parents=True, exist_ok=True)
        paths = []
        for i in range(se.SNAP_MAX + 1):
            f = d / ("s%016x.json" % (i + 1))
            f.write_text("{}", encoding="utf-8")
            paths.append(f)
        first = paths[0]
        real_unlink = Path.unlink

        def fake_unlink(self_, *a, **k):
            if self_ == first:
                raise OSError(13, "denied")
            return real_unlink(self_, *a, **k)

        with mock.patch.object(se, "_snap_files", side_effect=self._fake_snap_files(d, first)), \
                mock.patch.object(Path, "unlink", autospec=True, side_effect=fake_unlink):
            ok = se._enforce_snap_limits()
        self.assertFalse(ok, "超额且最旧删不掉必须返回 False（触发创建回滚）")
        for f in paths[1:]:
            self.assertTrue(f.exists(), "最旧删不掉时其余文件不得被连带删除")

    def test_create_snapshot_rejects_if_new_file_evicted(self):
        """时钟回拨导致新快照被配额清理误删时，必须显式 500 而非返回 404 id。"""
        snap_id_holder = {}

        def fake_enforce():
            # 模拟配额清理把刚写的新文件删掉（如 mtime 回拨场景）
            f = self.tmp / "snaps" / (snap_id_holder["id"] + ".json")
            if f.exists():
                f.unlink()
            return True

        class FakeCap:
            def query_rows(self, q):
                return {"rows": [{"seq": 1}], "total": 1}

        captured = {}

        def fake_replace(tmp, dst):
            captured["id"] = Path(dst).stem
            snap_id_holder["id"] = captured["id"]
            (self.tmp / "snaps").mkdir(parents=True, exist_ok=True)
            Path(dst).write_bytes(Path(tmp).read_bytes())
            Path(tmp).unlink()

        with mock.patch.object(se, "_cap", return_value=FakeCap()), \
                mock.patch.object(se, "load_tags", return_value={}), \
                mock.patch.object(se.secrets, "token_hex", return_value="ab" * 8), \
                mock.patch.object(se, "_enforce_snap_limits", side_effect=fake_enforce), \
                mock.patch.object(se.os, "replace", side_effect=fake_replace), \
                mock.patch.object(main, "audit", lambda *a, **k: None):
            with self.assertRaises(Exception) as ctx:
                se.create_snapshot({"name": "t"})
        self.assertEqual(getattr(ctx.exception, "status_code", None), 500)


class PruneR28Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="r28-prune-"))
        self.fake = SimpleNamespace(DATA_DIR=str(self.tmp),
                                    log=SimpleNamespace(warning=lambda *a, **k: None),
                                    audit=lambda *a, **k: None)
        self.p = mock.patch.object(rc, "_m", return_value=self.fake)
        self.p.start()

    def tearDown(self):
        self.p.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_file_not_found_not_counted_failed(self):
        d = self.tmp / rc.DISPOSABLE_DIRS.keys().__iter__().__next__() if False else None
        name = list(rc.DISPOSABLE_DIRS)[0]
        sub = self.tmp / name
        sub.mkdir(parents=True)
        f1 = sub / "a.bin"; f2 = sub / "b.bin"
        f1.write_bytes(b"x" * 100); f2.write_bytes(b"y" * 100)
        real_unlink = Path.unlink

        def fake_unlink(self_, *a, **k):
            if self_ == f1:
                raise FileNotFoundError(2, "gone")
            return real_unlink(self_, *a, **k)

        with mock.patch.object(Path, "unlink", autospec=True, side_effect=fake_unlink):
            out = rc.prune_disposable(target_bytes=50)
        self.assertEqual(out["failed_count"], 0, "并发已删不算失败")
        self.assertNotIn("a.bin", out["removed"], "FileNotFoundError 的文件不得计入已清理")
        self.assertIn("b.bin", out["removed"])
        self.assertFalse(f2.exists(), "b.bin 正常删除")

    def test_permission_error_counted_failed(self):
        name = list(rc.DISPOSABLE_DIRS)[0]
        sub = self.tmp / name
        sub.mkdir(parents=True)
        f1 = sub / "a.bin"
        f1.write_bytes(b"x" * 100)
        with mock.patch.object(Path, "unlink", autospec=True,
                               side_effect=PermissionError(13, "denied")):
            out = rc.prune_disposable(target_bytes=1)
        self.assertEqual(out["failed_count"], 1)
        self.assertTrue(f1.exists(), "删除失败不得误报已清理")

    def test_concurrent_prunes_serialized(self):
        """两把并发 prune 不得越过目标多删（同一锁串行）。"""
        name = list(rc.DISPOSABLE_DIRS)[0]
        sub = self.tmp / name
        sub.mkdir(parents=True)
        files = []
        for i in range(6):
            f = sub / ("f%d.bin" % i)
            f.write_bytes(b"z" * 100)
            files.append(f)
        results = []
        ts = [threading.Thread(target=lambda: results.append(
            rc.prune_disposable(target_bytes=150))) for _ in range(2)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        removed_all = [f for r in results for f in r["removed"]]
        # 目标 150：首个 prune 删 5 个（600→100 ≤ 150）；第二个进来用量已达标不再删
        self.assertEqual(len(removed_all), 5, "串行化后恰好删到目标为止")
        self.assertGreaterEqual(len([f for f in files if f.exists()]), 1)


if __name__ == "__main__":
    unittest.main()
