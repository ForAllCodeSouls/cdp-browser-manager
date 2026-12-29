"""new_document 注入的常驻 CDP 会话语义测试（不依赖真实浏览器）。

真实 Chrome 实测结论：`Page.addScriptToEvaluateOnNewDocument` 的注册与
`identifier` 绑定在注册它的那条 WebSocket 连接上——连接一关，脚本随之失效，
换一条连接 remove 会报 `Script not found`（-32000）且脚本不再随导航执行。
这里用一个「按连接隔离脚本表」的 FakeWs 复刻该语义，验证：
1. 注入与撤销复用同一条连接（add 后连接保持打开，remove 能成功）；
2. 无效标签 ID 在建立连接前就被拒绝（契约测试，不 mock 掉校验）；
3. 连接断开重建后 remove 得到 `Script not found` 时，接口按「已失效」处理
   并清理残留记录，而不是 502；其他错误仍 502 且保留记录。

运行：python -m unittest test_inject_session -v
"""

import asyncio
import json
import sys
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

from fastapi import HTTPException
from starlette.concurrency import run_in_threadpool

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "app"))

import scripts_core  # noqa: E402


class FakeWs:
    """单条连接 = 一个 CDP 会话；脚本表随连接关闭一起丢失。"""

    def __init__(self, created):
        self.connected = True
        self.scripts = {}
        self.seq = 0
        self.queue = []
        self.methods = []
        self.force_remove_error = None
        self.url = ""
        created.append(self)

    def send(self, raw):
        if not self.connected:
            raise RuntimeError("Connection is already closed.")
        msg = json.loads(raw)
        reply = {"id": msg["id"]}
        method = msg["method"]
        self.methods.append(method)
        if method == "Page.addScriptToEvaluateOnNewDocument":
            self.seq += 1
            ident = str(self.seq)
            self.scripts[ident] = (msg.get("params") or {}).get("source", "")
            reply["result"] = {"identifier": ident}
        elif method == "Page.removeScriptToEvaluateOnNewDocument":
            ident = (msg.get("params") or {}).get("identifier")
            if self.force_remove_error is not None:
                reply["error"] = self.force_remove_error
            elif ident in self.scripts:
                self.scripts.pop(ident)
                reply["result"] = {}
            else:
                reply["error"] = {"code": -32000, "message": "Script not found"}
        else:
            reply["result"] = {}
        self.queue.append(json.dumps(reply))

    def recv(self):
        if not self.connected:
            raise RuntimeError("socket is already closed")
        return self.queue.pop(0)

    def close(self):
        self.connected = False
        # 真实 Chrome：连接关闭后该会话注册的脚本一并失效。
        self.scripts.clear()


class FakeMain:
    """只提供 scripts_core 在注入路径上用到的依赖。"""

    def __init__(self):
        self.INJECTIONS = {}
        self.LOCK = threading.Lock()
        self.audit_calls = []

    @staticmethod
    def valid_target_id(tid):
        return bool(tid) and tid.replace("_", "").replace("-", "").isalnum()

    @staticmethod
    def get_instance(sid):
        return {"sid": sid, "container_id": "cid-" + sid}

    @staticmethod
    def container_ip_for_sid(sid, item=None):
        return "172.17.0.2"

    @staticmethod
    def run_in_threadpool(fn, *args, **kwargs):
        return run_in_threadpool(fn, *args, **kwargs)

    def audit(self, *args, **kwargs):
        self.audit_calls.append((args, kwargs))


class InjectSessionTests(unittest.TestCase):
    def setUp(self):
        self.created = []
        created = self.created

        def create_connection(url, timeout=None, suppress_origin=False):
            ws = FakeWs(created)
            ws.url = url
            return ws

        self.fake_mod = types.SimpleNamespace(
            create_connection=create_connection,
            WebSocketTimeoutException=type("FakeTimeout", (Exception,), {}),
        )
        self.fake_main = FakeMain()
        self._patches = [
            mock.patch.dict(sys.modules, {"websocket": self.fake_mod}),
            mock.patch.object(scripts_core, "_m", new=lambda: self.fake_main),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        scripts_core.close_inject_sessions()
        scripts_core._INJECT_SESSIONS.clear()
        for p in reversed(self._patches):
            p.stop()

    # ---- 常驻会话本身 -------------------------------------------------
    def test_01_add_and_remove_share_one_connection(self):
        out = scripts_core.apply_inject_script(
            "sid1", "TID1", {"code": "window.__x=1;"}, "new_document")
        self.assertEqual(out["identifier"], "1")
        self.assertEqual(len(self.created), 1, "addScript 后连接必须保持常驻")
        self.assertTrue(self.created[0].connected)
        # 实测 Chrome：不开 Page 域时 addScript 会被接受但永不执行，必须先 Page.enable
        self.assertEqual(
            self.created[0].methods[:2],
            ["Page.enable", "Page.addScriptToEvaluateOnNewDocument"],
        )
        self.assertIn("1", self.created[0].scripts)

        res = scripts_core.inject_session_call(
            "sid1", "TID1", "Page.removeScriptToEvaluateOnNewDocument", {"identifier": "1"})
        self.assertEqual(res, {})
        self.assertEqual(len(self.created), 1, "撤销必须复用同一条连接")
        self.assertEqual(self.created[0].scripts, {})

    def test_01b_watcher_enables_page_domain_before_script(self):
        src = Path(scripts_core.__file__).read_text(encoding="utf-8")
        self.assertIn('send("Page.enable", {}, session_id=session)', src)
        block = src.split("def on_attach(result):")[1].split("for script_id in script_ids:")[0]
        self.assertIn("Page.enable", block)

    def test_02_multiple_scripts_get_distinct_identifiers(self):
        a = scripts_core.apply_inject_script("sid1", "TID1", {"code": "1;"}, "new_document")
        b = scripts_core.apply_inject_script("sid1", "TID1", {"code": "2;"}, "new_document")
        self.assertEqual({a["identifier"], b["identifier"]}, {"1", "2"})
        self.assertEqual(len(self.created), 1)
        scripts_core.inject_session_call(
            "sid1", "TID1", "Page.removeScriptToEvaluateOnNewDocument",
            {"identifier": a["identifier"]})
        self.assertEqual(list(self.created[0].scripts), [b["identifier"]])

    def test_03_invalid_target_rejected_before_connect(self):
        with self.assertRaises(ValueError) as ctx:
            scripts_core.apply_inject_script("sid1", "", {"code": "1;"}, "new_document")
        self.assertIn("非法的标签 ID", str(ctx.exception))
        with self.assertRaises(ValueError):
            scripts_core.apply_inject_script("sid1", "bad id!", {"code": "1;"}, "new_document")
        self.assertEqual(self.created, [], "非法目标不得建立任何连接")

    def test_04_dead_connection_triggers_fresh_session_then_script_not_found(self):
        scripts_core.apply_inject_script("sid1", "TID1", {"code": "1;"}, "new_document")
        self.created[0].connected = False  # 模拟服务端断开（脚本随连接失效）
        with self.assertRaises(RuntimeError) as ctx:
            scripts_core.inject_session_call(
                "sid1", "TID1", "Page.removeScriptToEvaluateOnNewDocument",
                {"identifier": "1"})
        self.assertIn("Script not found", str(ctx.exception))
        self.assertEqual(len(self.created), 2, "死连接应被丢弃并建立新连接")

    def test_05_close_inject_sessions_by_sid(self):
        scripts_core.apply_inject_script("sid1", "TID1", {"code": "1;"}, "new_document")
        scripts_core.apply_inject_script("sid2", "TID2", {"code": "1;"}, "new_document")
        self.assertEqual(len(scripts_core._INJECT_SESSIONS), 2)
        n = scripts_core.close_inject_sessions("sid1")
        self.assertEqual(n, 1)
        self.assertEqual(len(scripts_core._INJECT_SESSIONS), 1)
        self.assertFalse(self.created[0].connected)
        self.assertTrue(self.created[1].connected)

    # ---- 接口层：撤销注入 ---------------------------------------------
    def _async_delete(self, sid, injection_id):
        return asyncio.run(scripts_core.api_injections_delete(sid, injection_id))

    def test_06_delete_api_success_removes_record(self):
        out = scripts_core.apply_inject_script(
            "sid1", "TID1", {"code": "1;"}, "new_document")
        scripts_core._m().INJECTIONS["sid1"] = [{
            "id": "inj1", "tid": "TID1", "identifier": out["identifier"],
            "mode": "new_document",
        }]
        res = self._async_delete("sid1", "inj1")
        self.assertEqual(res, {"ok": True})
        self.assertEqual(scripts_core._m().INJECTIONS["sid1"], [])
        self.assertEqual(self.created[0].scripts, {})

    def test_07_delete_api_treats_script_not_found_as_already_gone(self):
        scripts_core._m().INJECTIONS["sid1"] = [{
            "id": "inj1", "tid": "TID9", "identifier": "1", "mode": "new_document",
        }]
        res = self._async_delete("sid1", "inj1")
        self.assertEqual(res, {"ok": True, "already_gone": True})
        self.assertEqual(scripts_core._m().INJECTIONS["sid1"], [])

    def test_08_delete_api_other_errors_still_502_and_keep_record(self):
        scripts_core.apply_inject_script("sid1", "TID1", {"code": "1;"}, "new_document")
        self.created[0].force_remove_error = {"code": -32601, "message": "Method not found"}
        scripts_core._m().INJECTIONS["sid1"] = [{
            "id": "inj1", "tid": "TID1", "identifier": "1", "mode": "new_document",
        }]
        with self.assertRaises(HTTPException) as ctx:
            self._async_delete("sid1", "inj1")
        self.assertEqual(ctx.exception.status_code, 502)
        self.assertIn("撤销注入失败", ctx.exception.detail)
        self.assertEqual(len(scripts_core._m().INJECTIONS["sid1"]), 1)

    def test_09_delete_api_immediate_record_needs_no_cdp(self):
        scripts_core._m().INJECTIONS["sid1"] = [{
            "id": "inj1", "tid": "TID1", "identifier": "", "mode": "immediate",
        }]
        res = self._async_delete("sid1", "inj1")
        self.assertEqual(res, {"ok": True})
        self.assertEqual(self.created, [], "immediate 记录没有 identifier，不应连 CDP")

    def test_10_delete_api_unknown_record_404(self):
        with self.assertRaises(HTTPException) as ctx:
            self._async_delete("sid1", "nope")
        self.assertEqual(ctx.exception.status_code, 404)


if __name__ == "__main__":
    unittest.main(verbosity=2)
