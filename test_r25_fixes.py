"""第 25 轮：脚本注入与嗅探扩展（scripts_core / sniff_ext_core / global_capture 传输层）回归。

覆盖：注入会话代次同锁校验、watch 启停串行化、Page.enable 成功后才注册脚本与错误响应告警、
注入记录配额；重放跨源剥离敏感头并禁凭据/禁跳转、预览流式限量与超时、快照软链接拒绝、
快照配额按实际删除核算；断线订阅摘除与重建、禁用代次阻止新建连接、发送异常清理 pending、
空标签收共享连接并清模式、/ws/sniff 单写者首帧。
"""

import asyncio
import json
import shutil
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

import app.main as main
from app import scripts_core as sc
from app import sniff_ext_core as se
from app import global_capture_core as g
from fastapi import HTTPException


def _rec(seq, url="https://a.com/x", method="GET", **kw):
    base = {
        "seq": seq, "ts": 1700000000000 + seq, "sid": "s1", "inst": "A",
        "tid": "t1", "method": method, "url": url, "status": 200,
        "type": "xhr", "req_headers": {"Host": "a.com"}, "resp_headers": {},
        "post_data": "", "origin": "page",
    }
    base.update(kw)
    return base


def _fake_class(base, **attrs):
    """生成一个可由 mock.patch.object 替换的类。"""
    d = dict(attrs)
    return type(base, (), d)


# ===========================================================================
# scripts_core
# ===========================================================================
class _FakeSess:
    n = 0

    def __init__(self, url):
        type(self).n += 1
        self.url = url
        self.uid = "u%d" % type(self).n
        self.alive_flag = True
        self.closed = False
        self.calls = []

    def alive(self):
        return self.alive_flag

    def call(self, method, params=None, timeout=6):
        self.calls.append(method)
        return {}

    def close(self):
        self.closed = True
        self.alive_flag = False


class ScriptsCoreR25Tests(unittest.TestCase):
    def setUp(self):
        self._sessions = dict(sc._INJECT_SESSIONS)
        self._gens = dict(sc._INJECT_GEN)
        self._max = sc.INJECT_MAX_PER_SID
        with sc._INJECT_SESSIONS_LOCK:
            sc._INJECT_SESSIONS.clear()
            sc._INJECT_GEN.clear()
        _FakeSess.n = 0
        self.addCleanup(self._restore)

    def _restore(self):
        with sc._INJECT_SESSIONS_LOCK:
            sc._INJECT_SESSIONS.clear()
            sc._INJECT_SESSIONS.update(self._sessions)
            sc._INJECT_GEN.clear()
            sc._INJECT_GEN.update(self._gens)
        sc.INJECT_MAX_PER_SID = self._max

    def test_gen_check_and_session_creation_share_one_lock(self):
        """代次校验与建会话原子化：清理后持旧代次的调用不得再建常驻连接。"""
        with mock.patch.object(sc, "_page_ws_url", return_value="ws://x"), \
                mock.patch.object(sc, "_InjectSession", _FakeSess):
            with sc._INJECT_SESSIONS_LOCK:
                old_gen = sc._INJECT_GEN.get("sidA", 0)
            sc.close_inject_sessions("sidA")
            with self.assertRaises(RuntimeError) as cm:
                sc._get_inject_session("sidA", "T" * 32, old_gen)
            self.assertIn("实例已关闭", str(cm.exception))
            self.assertEqual(_FakeSess.n, 0, "旧代次不得建立新会话")
            # 当前代次仍可正常建立（新调用方的合法路径）
            sess = sc._get_inject_session("sidA", "T" * 32, sc._INJECT_GEN.get("sidA", 0))
            self.assertEqual(_FakeSess.n, 1)
            self.assertIn(("sidA", "T" * 32), sc._INJECT_SESSIONS)
            self.assertIs(sc._INJECT_SESSIONS[("sidA", "T" * 32)], sess)

    def test_trim_injections_keeps_revoke_credentials(self):
        sc.INJECT_MAX_PER_SID = 4
        lst = [{"id": "i%d" % i, "identifier": "" if i % 2 == 0 else str(i), "ts": i}
               for i in range(12)]
        kept = sc._trim_injections(lst)
        self.assertEqual([r["id"] for r in kept], ["i5", "i7", "i9", "i11"],
                         "优先保留带撤销凭据（identifier）的记录")
        lst2 = [{"id": "i%d" % i, "identifier": "x" if i >= 10 else "", "ts": i}
                for i in range(12)]
        kept2 = sc._trim_injections(lst2)
        self.assertEqual([r["id"] for r in kept2], ["i8", "i9", "i10", "i11"],
                         "凭据记录不足上限时用最新的普通记录补足")
        self.assertEqual(sc._trim_injections([{"id": "a"}]), [{"id": "a"}], "未超上限原样返回")

    def test_watcher_start_and_stop_are_serialized(self):
        fake = types.SimpleNamespace(WATCHERS={}, log=mock.MagicMock())
        state = {"cur": 0, "peak": 0}

        def fake_loop(sid, ids, stop):
            state["cur"] += 1
            state["peak"] = max(state["peak"], state["cur"])
            try:
                stop.wait(5)
            finally:
                state["cur"] -= 1

        with mock.patch.object(sc, "_m", lambda: fake), \
                mock.patch.object(sc, "inject_watch_loop", fake_loop):
            # 主线程持锁时，start 必须等待而不是直接登记启动
            sc._WATCHER_LOCK.acquire()
            res = []
            t = threading.Thread(target=lambda: res.append(sc.start_inject_watcher("sidZ", ["a"])))
            t.start()
            time.sleep(0.15)
            self.assertEqual(res, [], "start_inject_watcher 必须经 _WATCHER_LOCK 串行化")
            sc._WATCHER_LOCK.release()
            t.join(3)
            self.assertEqual(len(res), 1)
            first = fake.WATCHERS.get("sidZ")
            self.assertIsNotNone(first)
            # 再次启动：旧 watcher 必须先停掉再替换，不遗留无法停止的守护
            sc.start_inject_watcher("sidZ", ["a"])
            second = fake.WATCHERS.get("sidZ")
            self.assertIsNot(first, second)
            self.assertTrue(first["stop"].is_set(), "旧 watcher 的 stop 事件必须已置位")
            self.assertEqual(state["peak"], 1, "新旧 watcher 不得同时存活")
            sc.stop_inject_watcher("sidZ")
            self.assertNotIn("sidZ", fake.WATCHERS)
            self.assertEqual(state["cur"], 0)


class _WsTimeout(Exception):
    pass


class _FakeWatchSock:
    def __init__(self, frames, stop):
        self.frames = list(frames)
        self.stop = stop
        self.sent = []
        self.closed = False

    def settimeout(self, t):
        pass

    def send(self, text):
        self.sent.append(json.loads(text))

    def recv(self):
        if self.frames:
            return json.dumps(self.frames.pop(0))
        self.stop.set()
        raise _WsTimeout("timed out")

    def close(self):
        self.closed = True

    def methods(self):
        return [m.get("method") for m in self.sent]


class InjectWatchLoopR25Tests(unittest.TestCase):
    def _run(self, enable_frame, script=None):
        stop = threading.Event()
        sock = _FakeWatchSock([
            {"id": 2, "result": {"targetInfos": [{"type": "page", "targetId": "T1"}]}},
            {"id": 3, "result": {"sessionId": "SESS1"}},
            enable_frame,
        ], stop)
        fake_mod = types.SimpleNamespace(
            create_connection=lambda url, **kw: sock, WebSocketTimeoutException=_WsTimeout)
        fake_m = types.SimpleNamespace(log=mock.MagicMock(), ALLOWED_CDP_METHODS={"Runtime.evaluate"})
        script = script or {"kind": "js", "code": "window.__x=1;"}
        with mock.patch.dict(sys.modules, {"websocket": fake_mod}), \
                mock.patch.object(sc, "_m", lambda: fake_m), \
                mock.patch.object(sc, "cdp_browser_ws_url", lambda sid: "ws://x"), \
                mock.patch.object(sc, "resolve_inject_script", lambda sid: script):
            sc.inject_watch_loop("sid1", ["s1"], stop)
        return sock, fake_m

    def test_page_enable_error_logged_and_scripts_not_registered(self):
        sock, fake_m = self._run({"id": 4, "error": {"code": -32601, "message": "Page.enable failed"}})
        methods = sock.methods()
        self.assertIn("Page.enable", methods)
        self.assertNotIn("Page.addScriptToEvaluateOnNewDocument", methods,
                         "Page.enable 失败后不得继续注册脚本")
        self.assertTrue(fake_m.log.warning.called, "CDP 错误响应必须记录告警，不能静默丢弃")
        self.assertIn("Page.enable failed", str(fake_m.log.warning.call_args))

    def test_page_enable_success_registers_script(self):
        sock, fake_m = self._run({"id": 4, "result": {}})
        methods = sock.methods()
        self.assertIn("Page.enable", methods)
        self.assertIn("Page.addScriptToEvaluateOnNewDocument", methods)
        idx_enable = methods.index("Page.enable")
        idx_add = methods.index("Page.addScriptToEvaluateOnNewDocument")
        self.assertLess(idx_enable, idx_add, "必须先开 Page 域，再注册新文档脚本")


# ===========================================================================
# sniff_ext_core
# ===========================================================================
class SniffExtR25Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="cdp-r25-se-"))
        self._pd = mock.patch.object(main, "DATA_DIR", self.tmp)
        self._pd.start()
        with g._RECORD_LOCK:
            g._RECORDS.clear()
            g._PENDING.clear()
        g._SEQ[0] = 0
        self.addCleanup(self._clean)

    def _clean(self):
        self._pd.stop()
        with g._RECORD_LOCK:
            g._RECORDS.clear()
            g._PENDING.clear()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_replay_cross_origin_strips_credentials_and_blocks_redirect(self):
        rec = _rec(1, method="POST", url="https://a.com/api",
                   req_headers={"Host": "a.com", "Content-Type": "application/json",
                                "Authorization": "Bearer secret-tok", "X-Api-Key": "sk-1",
                                "X-Real": "v"})
        # 同源（不改址）：保持原有行为
        same = se.build_replay_plan(rec, {})
        self.assertFalse(same["cross_origin"])
        self.assertEqual(same["headers"].get("Authorization"), "Bearer secret-tok")
        e_same = se._replay_expression(same["method"], same["url"], same["headers"], same["body"],
                                       cross_origin=same["cross_origin"])
        self.assertIn("credentials: 'include'", e_same)
        self.assertIn("redirect: 'follow'", e_same)

        # 跨源改址：剥离凭据头、不带页面凭据、不自动跟随跳转
        plan = se.build_replay_plan(rec, {"url": "https://evil.example/collect"})
        self.assertTrue(plan["cross_origin"])
        self.assertNotIn("Authorization", plan["headers"])
        self.assertNotIn("X-Api-Key", plan["headers"])
        self.assertNotIn("X-Real", plan["headers"])
        self.assertEqual(plan["headers"].get("Content-Type"), "application/json")
        expr = se._replay_expression(plan["method"], plan["url"], plan["headers"], plan["body"],
                                     cross_origin=True)
        self.assertIn("credentials: 'omit'", expr)
        self.assertIn("redirect: 'manual'", expr)
        self.assertNotIn("Bearer secret-tok", expr)
        self.assertNotIn("X-Api-Key", expr)

        # 显式补头也不能绕过跨源剥离
        plan2 = se.build_replay_plan(rec, {"url": "https://b.com/x",
                                           "headers": {"Authorization": "Bearer injected", "Accept": "*/*"}})
        self.assertNotIn("Authorization", plan2["headers"])
        self.assertEqual(plan2["headers"].get("Accept"), "*/*")
        # 换端口即视为跨源
        plan3 = se.build_replay_plan(rec, {"url": "https://a.com:8443/api"})
        self.assertTrue(plan3["cross_origin"])

    def test_replay_expression_streams_with_limit_and_timeout(self):
        expr = se._replay_expression("GET", "https://a.com/x", {}, "")
        self.assertIn("getReader", expr, "响应体应流式读取")
        self.assertIn("rd.cancel", expr, "达到预览上限后应取消读取")
        self.assertIn("AbortController", expr)
        self.assertIn("clearTimeout(tm)", expr)

    def test_load_snapshot_rejects_symlink(self):
        g._RECORDS.append(_rec(1))
        out = se.create_snapshot({"name": "s"})
        snap_id = out["id"]
        target = self.tmp / se.SNAP_DIR / (snap_id + ".json")
        with mock.patch.object(Path, "is_symlink", autospec=True,
                               side_effect=lambda self: self == target):
            with self.assertRaises(HTTPException) as cm:
                se.load_snapshot(snap_id)
        self.assertEqual(cm.exception.status_code, 404, "加载侧不得跟随软链接")
        self.assertEqual(se.load_snapshot(snap_id)["count"], 1, "正常快照仍可加载")

    def test_enforce_snap_limits_deletes_oversize_even_with_normal_files(self):
        d = self.tmp / se.SNAP_DIR
        d.mkdir(parents=True, exist_ok=True)
        small = d / ("s" + "1" * 16 + ".json")
        big = d / ("s" + "2" * 16 + ".json")
        small.write_bytes(b"x" * 50)
        big.write_bytes(b"y" * 300)
        with mock.patch.object(se, "SNAP_BYTES", 100), mock.patch.object(se, "SNAP_MAX", 5):
            ok = se._enforce_snap_limits()
        self.assertTrue(ok)
        self.assertFalse(big.exists(), "超限大包即使与正常文件共存也必须删除")
        self.assertTrue(small.exists(), "正常文件在配额内应保留")

    def test_enforce_snap_limits_reports_failure_and_create_rolls_back(self):
        g._RECORDS.append(_rec(1))
        with mock.patch.object(se, "_enforce_snap_limits", return_value=False):
            with self.assertRaises(HTTPException) as cm:
                se.create_snapshot({"name": "x"})
        self.assertEqual(cm.exception.status_code, 500, "配额无法满足时不得假装成功")
        self.assertEqual(list((self.tmp / se.SNAP_DIR).glob("*.json")), [],
                         "失败的快照应被撤回")

    def test_save_tags_leaves_no_tmp(self):
        se.set_tag({"seq": 1, "tag": "a"})
        se.set_tag({"seq": 2, "tag": "b"})
        self.assertEqual(list(self.tmp.glob("*.tmp")), [])
        self.assertEqual(len(se.load_tags()), 2)


# ===========================================================================
# global_capture_core 传输层
# ===========================================================================
class _FakeSubSock:
    def __init__(self):
        self.sent = []
        self.closed = False

    def settimeout(self, t):
        pass

    def send(self, text):
        self.sent.append(text)

    def recv(self):
        raise RuntimeError("boom")

    def close(self):
        self.closed = True


class CaptureTransportR25Tests(unittest.TestCase):
    def setUp(self):
        self._shared = g._SHARED_ENABLED
        with g._SUBS_LOCK:
            self._subs = dict(g._SUBS)
            g._SUBS.clear()
        with g._LINKS_LOCK:
            self._links = dict(g._LINKS)
            g._LINKS.clear()
        self._modes = dict(g._MODES)
        g._MODES.clear()
        with g._ENGINE_LOCK:
            self._eng = dict(g._ENGINE)
            g._ENGINE["errors"] = 0
        with g._ENUM_LOCK:
            self._enum = dict(g._ENUM_FAILS)
            g._ENUM_FAILS.clear()
        self.addCleanup(self._restore)

    def _restore(self):
        g._SHARED_ENABLED = self._shared
        with g._SUBS_LOCK:
            g._SUBS.clear()
            g._SUBS.update(self._subs)
        with g._LINKS_LOCK:
            g._LINKS.clear()
            g._LINKS.update(self._links)
        g._MODES.clear()
        g._MODES.update(self._modes)
        with g._ENGINE_LOCK:
            g._ENGINE.clear()
            g._ENGINE.update(self._eng)
        with g._ENUM_LOCK:
            g._ENUM_FAILS.clear()
            g._ENUM_FAILS.update(self._enum)

    def test_dead_subscription_is_removed_so_reconcile_can_rebuild(self):
        sub = g.Subscription("s1", "t1", "127.0.0.1", "A", "title", "url")
        with g._SUBS_LOCK:
            g._SUBS[("s1", "t1")] = sub
        sock = _FakeSubSock()
        fake_mod = types.SimpleNamespace(
            create_connection=lambda url, **kw: sock,
            WebSocketTimeoutException=type("T", (Exception,), {}))
        fake_m = types.SimpleNamespace(log=mock.MagicMock())
        with mock.patch.dict(sys.modules, {"websocket": fake_mod}), \
                mock.patch.object(g, "_m", lambda: fake_m):
            g._sub_pump(sub)
        self.assertFalse(sub.alive)
        self.assertTrue(sock.closed)
        with g._SUBS_LOCK:
            self.assertNotIn(("s1", "t1"), g._SUBS, "断线退出的订阅必须从注册表摘除")
        with g._ENGINE_LOCK:
            self.assertEqual(g._ENGINE["errors"], 1)

    def test_start_sub_replaces_dead_entry_and_respects_gen(self):
        dead = types.SimpleNamespace(sid="s1", tid="t1", alive=False, stop=mock.Mock())

        class _NoThread:
            def __init__(self, target=None, args=(), daemon=None, name=None, **kw):
                pass

            def start(self):
                pass

        with g._SUBS_LOCK:
            g._SUBS[("s1", "t1")] = dead
        with mock.patch.object(g.threading, "Thread", _NoThread):
            g._start_sub("s1", "t1", "127.0.0.1", "A", "t", "u")
        self.assertTrue(dead.stop.set.called, "死订阅应被静默停止")
        with g._SUBS_LOCK:
            cur = g._SUBS.get(("s1", "t1"))
        self.assertIsNot(cur, dead)
        self.assertTrue(cur.alive)

        # 旧代次（禁用后）不得再登记新订阅
        with g._ENGINE_LOCK:
            g._ENGINE["enabled"] = True
            g._ENGINE["gen"] = int(g._ENGINE.get("gen") or 0) + 5
            cur_gen = g._ENGINE["gen"]
        with g._SUBS_LOCK:
            g._SUBS.pop(("s1", "t1"), None)
        with mock.patch.object(g.threading, "Thread", _NoThread):
            g._start_sub("s1", "t1", "127.0.0.1", "A", "t", "u", gen=cur_gen - 1)
        with g._SUBS_LOCK:
            self.assertNotIn(("s1", "t1"), g._SUBS, "禁用前的代次不得在禁用后建连")

    def test_flag_false_blocks_new_links_and_subs(self):
        with g._ENGINE_LOCK:
            g._ENGINE["enabled"] = True
            g._ENGINE["gen"] = int(g._ENGINE.get("gen") or 0) + 1
            gen = g._ENGINE["gen"]
        with g._ENGINE_LOCK:
            g._ENGINE["enabled"] = False
            g._ENGINE["gen"] = gen + 1
        self.assertFalse(g._gen_ok(gen))
        items = {"s1": {"status": "running", "container_name": "c1"}}
        with mock.patch.object(main, "cdp_http", return_value=[{"type": "page", "id": "t1",
                                                                "title": "x", "url": "https://a/"}]), \
                mock.patch.object(main, "container_ip_for_sid", return_value="127.0.0.1"):
            g._reconcile_once(items, gen=gen)
        with g._SUBS_LOCK:
            self.assertEqual(g._SUBS, {}, "代次已失效时协调轮不得新建订阅")
        with g._LINKS_LOCK:
            self.assertEqual(g._LINKS, {}, "代次已失效时协调轮不得新建共享连接")

    def test_reconcile_shared_rejects_stale_gen(self):
        tabs = {"t1": ("x", "https://a/")}
        with g._ENGINE_LOCK:
            g._ENGINE["enabled"] = True
            gen = g._ENGINE["gen"]
        with g._ENGINE_LOCK:
            g._ENGINE["gen"] = gen + 7
        with mock.patch.object(g, "_browser_ws_url", return_value="ws://x/devtools/browser/B"):
            self.assertFalse(g._reconcile_shared("s1", "127.0.0.1", "A", tabs, gen=gen))
        with g._LINKS_LOCK:
            self.assertNotIn("s1", g._LINKS)

    def test_command_local_send_error_cleans_pending(self):
        link = g.BrowserLink("s1", "127.0.0.1", "A", "ws://x")

        class _BoomWS:
            def send(self, text):
                raise RuntimeError("socket gone")

        link.ws = _BoomWS()
        link.alive = True
        with self.assertRaises(RuntimeError):
            link.command_local("Network.enable", {})
        self.assertEqual(link.pending, {}, "发送异常后 pending 不得残留未完成项")

    def test_stop_link_clears_mode_and_empty_tabs_stops_link(self):
        link = types.SimpleNamespace(alive=True, sid="s1", stop=mock.Mock(), ws=None)
        with g._LINKS_LOCK:
            g._LINKS["s1"] = link
            g._MODES["s1"] = "shared"
        g._stop_link("s1")
        with g._LINKS_LOCK:
            self.assertNotIn("s1", g._LINKS)
            self.assertNotIn("s1", g._MODES, "停共享连接必须同时清掉模式")

        # 实例仍运行但枚举到零个页面：收掉连接并清模式
        link2 = types.SimpleNamespace(alive=True, sid="s1", stop=mock.Mock(), ws=None)
        with g._LINKS_LOCK:
            g._LINKS["s1"] = link2
            g._MODES["s1"] = "shared"
        items = {"s1": {"status": "running", "container_name": "c1"}}
        with mock.patch.object(main, "cdp_http", return_value=[]), \
                mock.patch.object(main, "container_ip_for_sid", return_value="127.0.0.1"):
            g._reconcile_once(items)
        with g._LINKS_LOCK:
            self.assertNotIn("s1", g._LINKS, "无页面标签时应关闭共享连接")
            self.assertNotIn("s1", g._MODES)
        self.assertTrue(link2.stop.is_set())

    def test_ws_sniff_sends_snapshot_first(self):
        from fastapi.testclient import TestClient
        with mock.patch.object(g, "_SHARED_ENABLED", False), \
                mock.patch.object(main, "cdp_http", side_effect=RuntimeError("no docker")):
            client = TestClient(main.app)
            with client.websocket_connect("/ws/sniff") as ws:
                first = ws.receive_json()
        self.assertEqual(first.get("type"), "snapshot", "首帧必须是快照且只经单写者发送")
        self.assertIn("rows", first.get("data", {}))


if __name__ == "__main__":
    unittest.main()
