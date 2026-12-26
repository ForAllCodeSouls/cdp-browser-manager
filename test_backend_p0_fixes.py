"""第 1 批 P0 止血的真实执行路径回归测试（M-01 / M-02 / M-03 / M-12）。

不使用「源码里有没有这段字符串」的断言，而是真的跑：
  - schedules：POST /api/schedules 保存 -> schedule_tick 到期 -> 实际执行 stop/eval
  - share：POST /api/share 首次生成 -> POST /api/share/renew 续期 -> 200 且 token 非空
  - ticket：短票据不能换票、不能列/建/吊销长期令牌；但仍可访问普通 API 与 WS
  - 吊销令牌日志只记 sha256 前缀，不记可关联的令牌前缀

沿用现有 test_tickets_api.py / test_state_ws_heartbeat.py 的隔离模式：
导入 main 前 mock docker.from_env 与 Thread.start，绝不触碰真实 Docker / 运行实例。

运行：python -m unittest test_backend_p0_fixes -v
"""

import asyncio
import copy
import hashlib
import importlib
import json
import os
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent
DATA_TMP = tempfile.mkdtemp(prefix="cdp-backend-p0-test-")
os.environ["DATA_DIR"] = DATA_TMP
os.environ.pop("API_KEY", None)
sys.path.insert(0, str(ROOT / "app"))

try:
    from fastapi.testclient import TestClient
except ImportError:  # pragma: no cover
    TestClient = None


def _import_main():
    with mock.patch("docker.from_env", return_value=mock.MagicMock()), \
            mock.patch("threading.Thread.start", lambda self: None):
        import main as appmain
        importlib.reload(appmain)
    return appmain


APPMain = _import_main()
import hosts_core  # noqa: E402  （必须在 main 之后导入）
import schedules_core  # noqa: E402
import share_core  # noqa: E402
import store_core  # noqa: E402


class _PatchedMainTest(unittest.TestCase):
    """统一 patch 生命周期；core 模块的 _m() 固定指向本测试的 main 实例。"""

    def setUp(self):
        self._patches = []

    def patch(self, obj, name, value):
        p = mock.patch.object(obj, name, value)
        p.start()
        self._patches.append(p)
        return value

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()

    def _bind_core_modules(self):
        # 测试套件里同时存在 main 与 app.main 两个模块实例；把 core 模块反射固定
        # 到 APPMain，避免断言打到另一个实例的全局状态上。
        for mod in (hosts_core, schedules_core, share_core, store_core):
            self.patch(mod, "_m", lambda: APPMain)
        if TestClient is not None:
            self.client = TestClient(APPMain.app)

    def _approval_headers(self, action, target=""):
        """高危操作二次审批：申请一次性审批码并作为请求头携带。"""
        r = self.client.post("/api/approval/request", json={"action": action, "target": target})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertTrue(body.get("required"), body)
        return {"X-Approval-Id": body["id"], "X-Approval-Code": body["code"]}


class _SyncThread:
    """把后台执行改成同步，令「到期执行」可确定性断言。"""

    def __init__(self, target=None, args=(), kwargs=None, **_ignored):
        self.target = target
        self.args = args
        self.kwargs = kwargs or {}

    def start(self):
        self.target(*self.args, **self.kwargs)


@unittest.skipUnless(TestClient is not None, "需要安装 fastapi / httpx")
class ScheduleExecutionTests(_PatchedMainTest):
    """M-01：保存 -> tick -> 执行，含未导入名与 targets 类型残留的回归。"""

    def setUp(self):
        super().setUp()
        self._bind_core_modules()
        self.patch(APPMain, "API_KEY", "")
        self.store = {"schedules": []}

        def fake_load(kind, default=None):
            return copy.deepcopy(self.store.get(kind, default if default is not None else []))

        def fake_save(kind, data):
            self.store[kind] = copy.deepcopy(data)
            return True

        self.patch(APPMain, "store_load", fake_load)
        self.patch(APPMain, "store_save", fake_save)
        self.patch(APPMain, "audit", lambda *a, **kw: None)
        self.patch(schedules_core, "SELF_BASE_URL", "http://127.0.0.1:8000")

    def _due(self):
        """把刚保存的任务拨到到期，模拟后台 tick 命中。"""
        jobs = self.store["schedules"]
        jobs[0]["next_run"] = time.time() - 1
        self.store["schedules"] = jobs

    def test_01_save_then_tick_executes_eval_and_skips_bad_target(self):
        calls = []
        self.patch(APPMain, "cdp_command", lambda *a, **kw: calls.append((a, kw)))
        payload = {
            "name": "eval-job", "action": "eval", "enabled": True,
            "targets": ["not-a-dict", {"sid": "s1", "tid": "t1"}],
            "expression": "1+1", "interval_sec": 60,
        }
        r = self.client.post("/api/schedules", json=payload)
        self.assertEqual(r.status_code, 200, r.text)
        item = r.json()["item"]
        self.assertTrue(item["id"])
        self.assertGreater(item["next_run"], time.time())
        self._due()

        with mock.patch("threading.Thread", _SyncThread):
            schedules_core.schedule_tick()

        self.assertEqual(len(calls), 1, "非 dict 的 targets 元素应被跳过，有效元素应执行")
        self.assertEqual(calls[0][0], ("s1", "t1", "Runtime.evaluate",
                                       {"expression": "1+1", "returnByValue": True}))
        self.assertEqual(calls[0][1], {})
        after = self.store["schedules"][0]
        self.assertGreater(after["last_run"], 0)
        self.assertGreater(after["next_run"], time.time(), "执行后应推进下次运行时间")

    def test_02_stop_job_posts_to_self_base_with_api_key_header(self):
        self.patch(APPMain, "API_KEY", "secret-k")
        urlopen = mock.MagicMock()
        self.patch(schedules_core.urllib.request, "urlopen", urlopen)

        payload = {"name": "stop-job", "action": "stop", "sid": "a/b", "interval_sec": 60}
        r = self.client.post("/api/schedules", json=payload,
                             headers={"X-API-Key": "secret-k"})
        self.assertEqual(r.status_code, 200, r.text)
        self._due()

        with mock.patch("threading.Thread", _SyncThread):
            schedules_core.schedule_tick()

        urlopen.assert_called_once()
        req = urlopen.call_args.args[0]
        self.assertEqual(req.full_url, "http://127.0.0.1:8000/instance/a%2Fb/stop")
        headers = {k.lower(): v for k, v in req.header_items()}
        self.assertEqual(headers.get("x-api-key"), "secret-k")
        self.assertEqual(urlopen.call_args.kwargs.get("timeout"), 10)

    def test_03_self_base_url_env_override(self):
        urlopen = mock.MagicMock()
        self.patch(schedules_core.urllib.request, "urlopen", urlopen)
        r = self.client.post("/api/schedules", json={"action": "stop", "sid": "s1"})
        self.assertEqual(r.status_code, 200, r.text)
        self._due()

        with mock.patch.object(schedules_core, "SELF_BASE_URL", "http://manager.local:9000"), \
                mock.patch("threading.Thread", _SyncThread):
            schedules_core.schedule_tick()

        req = urlopen.call_args.args[0]
        self.assertEqual(req.full_url, "http://manager.local:9000/instance/s1/stop")

    def test_04_tick_without_due_jobs_does_nothing(self):
        started = []

        class CountingThread(_SyncThread):
            def start(self):
                started.append(1)
                super().start()

        with mock.patch("threading.Thread", CountingThread):
            schedules_core.schedule_tick()
        self.assertEqual(started, [])


@unittest.skipUnless(TestClient is not None, "需要安装 fastapi / httpx")
class ShareTokenTests(_PatchedMainTest):
    """M-02：首次生成与 renew 走真实路由，返回 200 且 token 非空。"""

    def setUp(self):
        super().setUp()
        self._bind_core_modules()
        self.patch(APPMain, "API_KEY", "")
        self.state = {"token": "", "expires": 0, "sids": [], "ttl": 86400}
        self.patch(APPMain, "SHARE_STATE", self.state)
        self.patch(APPMain, "save_share", lambda: True)

    def test_01_first_generate_then_renew(self):
        r = self.client.post("/api/share", json={"sids": ["sid-1"], "ttl": 3600})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        first = body.get("token") or ""
        self.assertRegex(first, r"^[0-9a-f]{48}$")
        self.assertTrue(body.get("active"))
        self.assertIn("token=" + first, body.get("url", ""))

        r2 = self.client.post("/api/share/renew")
        self.assertEqual(r2.status_code, 200, r2.text)
        second = r2.json().get("token") or ""
        self.assertRegex(second, r"^[0-9a-f]{48}$")
        self.assertNotEqual(second, first, "renew 必须换发新令牌")

    def test_02_expired_link_reports_inactive(self):
        r = self.client.post("/api/share", json={"sids": ["sid-1"], "ttl": 3600})
        self.assertEqual(r.status_code, 200, r.text)
        self.state["expires"] = time.time() - 1
        body = self.client.get("/api/share").json()
        self.assertFalse(body.get("active"))


@unittest.skipUnless(TestClient is not None, "需要安装 fastapi / httpx")
class TicketPrivilegeTests(_PatchedMainTest):
    """M-03：60 秒票据不能换票、不能管理长期令牌；但 WS/普通 API 仍认票据。"""

    API_KEY_VALUE = "long-api-key"

    def setUp(self):
        super().setUp()
        self._bind_core_modules()
        self.patch(APPMain, "API_KEY", self.API_KEY_VALUE)
        self.patch(APPMain, "LINK_TOKENS", {})
        self.patch(APPMain, "save_link_tokens", lambda: True)
        with APPMain._TICKETS_LOCK:
            APPMain._TICKETS.clear()

    def tearDown(self):
        with APPMain._TICKETS_LOCK:
            APPMain._TICKETS.clear()
        super().tearDown()

    def _ticket(self):
        r = self.client.post("/api/ticket", headers={"X-API-Key": self.API_KEY_VALUE})
        self.assertEqual(r.status_code, 200, r.text)
        tk = r.json().get("ticket") or ""
        self.assertTrue(tk)
        return tk

    def test_01_ticket_cannot_mint_another_ticket(self):
        tk = self._ticket()
        attempts = (
            dict(headers={"X-API-Key": tk}),
            dict(params={"key": tk}),
            dict(params={"ticket": tk}),
        )
        for kw in attempts:
            r = self.client.post("/api/ticket", **kw)
            self.assertIn(r.status_code, (401, 403), (kw, r.text))

    def test_02_ticket_cannot_manage_link_tokens(self):
        tk = self._ticket()
        attempts = (
            ("get", "/api/link/token", dict(headers={"X-API-Key": tk})),
            ("get", "/api/link/token", dict(params={"key": tk})),
            ("get", "/api/link/token", dict(params={"ticket": tk})),
            ("post", "/api/link/token", dict(headers={"X-API-Key": tk})),
            ("delete", "/api/link/token?token=anything", dict(headers={"X-API-Key": tk})),
            ("delete", "/api/link/token?token=anything&ticket=" + tk, {}),
        )
        for method, path, kw in attempts:
            r = getattr(self.client, method)(path, **kw)
            self.assertEqual(r.status_code, 401, (method, path, r.text))
        self.assertEqual(APPMain.LINK_TOKENS, {}, "提权失败时不得产生任何长期令牌")

    def test_03_long_lived_credentials_still_work(self):
        self.assertEqual(
            self.client.post("/api/ticket", headers={"X-API-Key": self.API_KEY_VALUE}).status_code, 200
        )
        self.assertEqual(
            self.client.get("/api/link/token", headers={"X-API-Key": self.API_KEY_VALUE}).status_code, 200
        )
        APPMain.LINK_TOKENS["tok-long"] = {"created": int(time.time())}
        for method, path in (("post", "/api/ticket"), ("get", "/api/link/token")):
            r = getattr(self.client, method)(path, headers={"X-API-Key": "tok-long"})
            self.assertEqual(r.status_code, 200, (method, r.text))

    def test_04_ticket_still_works_on_http_and_ws(self):
        tk = self._ticket()
        r = self.client.get("/api/monitor/sids?ticket=" + tk)
        self.assertEqual(r.status_code, 200, r.text)
        # WS 端点继续用 key_ok（接受票据）：一刀切禁用会打断断线重连。
        with self.client.websocket_connect("/ws/state?ticket=" + tk) as ws:
            payload = json.loads(ws.receive_text())
            self.assertIn("type", payload)

    def test_05_no_api_key_keeps_legacy_open_behavior(self):
        with mock.patch.object(APPMain, "API_KEY", ""):
            self.assertEqual(self.client.post("/api/ticket").status_code, 200)
            self.assertEqual(self.client.get("/api/link/token").status_code, 200)

    def test_06_revoke_log_uses_sha256_prefix_not_token_prefix(self):
        token = "abcdef1234567890longtokenvalue"
        APPMain.LINK_TOKENS[token] = {"created": int(time.time())}
        with mock.patch.object(APPMain.log, "info") as info:
            r = self.client.delete(
                "/api/link/token?token=" + token,
                headers={"X-API-Key": self.API_KEY_VALUE},
            )
        self.assertEqual(r.status_code, 200, r.text)
        logged = " ".join(str(a) for a in info.call_args.args)
        self.assertNotIn(token[:10], logged)
        self.assertIn(hashlib.sha256(token.encode("utf-8")).hexdigest()[:8], logged)


class HumanizedFailureTests(_PatchedMainTest):
    """「失败却报成功」类缺口的真实执行路径回归。"""

    def setUp(self):
        super().setUp()
        self._bind_core_modules()
        self.store = {"schedules": []}

        def fake_load(kind, default=None):
            return copy.deepcopy(self.store.get(kind, default if default is not None else []))

        def fake_save(kind, data):
            self.store[kind] = copy.deepcopy(data)
            return True

        self.patch(APPMain, "store_load", fake_load)
        self.patch(APPMain, "store_save", fake_save)
        self.patch(APPMain, "audit", lambda *a, **kw: None)
        self.patch(schedules_core, "SELF_BASE_URL", "http://127.0.0.1:8000")

    def test_schedule_failure_is_persisted_and_exposed(self):
        def boom(*a, **kw):
            raise RuntimeError("cdp down")

        self.patch(APPMain, "cdp_command", boom)
        payload = {"action": "eval", "targets": [{"sid": "s1", "tid": "t1"}],
                   "expression": "1+1"}
        r = self.client.post("/api/schedules", json=payload)
        self.assertEqual(r.status_code, 200, r.text)
        self.store["schedules"][0]["next_run"] = time.time() - 1
        with mock.patch("threading.Thread", _SyncThread):
            schedules_core.schedule_tick()
        job = self.store["schedules"][0]
        self.assertEqual(job["last_status"], "error")
        self.assertIn("cdp down", job["last_error"])
        self.assertEqual(job["fail_count"], 1)
        got = self.client.get("/api/schedules").json()
        self.assertEqual(got["schedules"][0]["last_status"], "error")

    def test_schedule_bad_params_are_400(self):
        cases = [
            {"action": "eval", "targets": []},
            {"action": "bogus", "targets": [{"sid": "s", "tid": "t"}]},
            {"action": "stop", "sid": "s", "interval_sec": "abc"},
            {"action": "stop", "sid": "s", "interval_sec": 10},
        ]
        for payload in cases:
            with self.subTest(payload=payload):
                self.assertEqual(self.client.post("/api/schedules", json=payload).status_code, 400)
        r = self.client.post("/api/schedules", json={"action": "stop", "sid": "s",
                                                     "enabled": "false"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIs(r.json()["item"]["enabled"], False)

    def test_save_failure_returns_500(self):
        self.patch(APPMain, "_save_json", lambda *a, **kw: False)
        r = self.client.post("/api/templates", json={"name": "tpl", "config": {}})
        self.assertEqual(r.status_code, 500, r.text)
        self.assertIn("DATA_DIR", r.json()["detail"])

    def test_stop_failure_keeps_instance_and_returns_502(self):
        import docker

        sid = "stopfail001"
        try:
            with APPMain.LOCK:
                APPMain.INSTANCES[sid] = {"sid": sid, "container_id": "cid-x", "status": "running"}
            self.patch(APPMain, "stop_stealth_guard", lambda *a, **kw: None)
            self.patch(APPMain, "stop_inject_watcher", lambda *a, **kw: None)
            self.patch(APPMain.client.containers, "get",
                       mock.MagicMock(side_effect=docker.errors.APIError("boom")))
            r = self.client.post("/api/instance/" + sid + "/stop")
            self.assertEqual(r.status_code, 502, r.text)
            self.assertIn("端口", r.json()["detail"])
            with APPMain.LOCK:
                item = APPMain.INSTANCES[sid]
            self.assertEqual(item["status"], "stop_failed")
            self.assertIn("boom", item["stop_error"])
        finally:
            with APPMain.LOCK:
                APPMain.INSTANCES.pop(sid, None)

    def test_stop_all_reports_failures(self):
        import docker

        sid = "stopallfail"
        try:
            with APPMain.LOCK:
                APPMain.INSTANCES[sid] = {"sid": sid, "container_id": "cid-y", "status": "running"}
            self.patch(APPMain, "stop_stealth_guard", lambda *a, **kw: None)
            self.patch(APPMain, "stop_inject_watcher", lambda *a, **kw: None)
            self.patch(APPMain.client.containers, "get",
                       mock.MagicMock(side_effect=docker.errors.APIError("boom")))
            r = self.client.post("/api/instance/stop-all",
                                 headers=self._approval_headers("instances.stop_all", "本机全部实例"))
            self.assertEqual(r.status_code, 200, r.text)
            body = r.json()
            self.assertIs(body["ok"], False)
            self.assertEqual(len(body["failed"]), 1)
        finally:
            with APPMain.LOCK:
                APPMain.INSTANCES.pop(sid, None)

    def test_health_reports_unwritable_data_dir(self):
        self.patch(APPMain, "_DATA_DIR_PROBE_ERROR", "PermissionError: read-only")
        r = self.client.get("/api/health")
        self.assertEqual(r.status_code, 503, r.text)
        self.assertIn("DATA_DIR", r.json()["detail"])

    def test_list_reports_profiles_error(self):
        import docker

        self.patch(APPMain, "_DATA_DIR_PROBE_ERROR", "")
        self.patch(APPMain, "sync_instances", lambda: None)
        self.patch(APPMain, "REMOTE_HOSTS", [])
        self.patch(APPMain.client.volumes, "list",
                   mock.MagicMock(side_effect=docker.errors.APIError("docker down")))
        r = self.client.get("/api/list")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("docker down", r.json().get("profiles_error", ""))

    def test_broken_schedules_json_is_reported_not_empty(self):
        path = APPMain.STORE_FILES["schedules"]
        try:
            path.write_text("{not valid json", encoding="utf-8")
            # setUp 把 store_load 换成了内存 fake，这里直接跑真实 loader 造出错误状态。
            APPMain._load_json(path, [])
            r = self.client.get("/api/schedules")
            self.assertEqual(r.status_code, 200, r.text)
            self.assertIn("load_error", r.json())
        finally:
            path.unlink(missing_ok=True)


class InvalidJsonShapeTests(_PatchedMainTest):
    """写接口收到非 JSON 对象（数组/标量/字符串）时必须 400，不能 AttributeError 500。

    这些端点直接 `payload.get(...)`，若请求体是 `[]` 或 `"x"`，顶层类型不对会
    抛 `AttributeError: 'list' object has no attribute 'get'` → 500。统一在解析后
    校验 isinstance(dict)。覆盖本轮冒烟实测发现的全部漏网点。
    """

    def setUp(self):
        super().setUp()
        self._bind_core_modules()
        self.patch(APPMain, "API_KEY", "")

    def _assert_400_not_500(self, method, url, payload):
        r = getattr(self.client, method)(url, json=payload)
        self.assertNotEqual(r.status_code, 500, f"{url} 不得因请求体类型 500: {r.text}")
        self.assertEqual(r.status_code, 400, f"{url} 应明确 400: {r.text}")

    def test_profile_import_rejects_array(self):
        self._assert_400_not_500("post", "/profile/import", [])

    def test_profile_import_rejects_string(self):
        self._assert_400_not_500("post", "/profile/import", "x")

    def test_script_save_rejects_array(self):
        # 脚本库端点挂在 app 上（main 注册），无 API_KEY 时放行鉴权
        self._assert_400_not_500("post", "/api/scripts", [])

    def test_inject_rejects_array(self):
        # body 解析在 sid 查找之前，传数组应先被 400 拦下
        self._assert_400_not_500("post", "/api/instance/fakesid/inject", [])

    def test_inject_watch_rejects_array(self):
        self._assert_400_not_500("post", "/api/instance/fakesid/watch", [])

    def test_share_update_rejects_array(self):
        self._assert_400_not_500("post", "/api/share", [])

    def test_new_target_rejects_array_and_scalar(self):
        # api_new_target 曾漏检：非对象 body 触发 AttributeError 500
        for bad in ([], "x", 123):
            self._assert_400_not_500("post", "/api/instance/fakesid/targets", bad)

    def test_cdp_cmd_rejects_array_and_scalar(self):
        # api_cdp_cmd 曾漏检：非对象 body 触发 AttributeError 500
        for bad in ([], "x", 123):
            self._assert_400_not_500("post", "/api/instance/fakesid/cmd", bad)

    def test_cdp_cmd_rejects_non_dict_params(self):
        # params 非 dict 时旧实现会一路透传给 CDP，返回 502 而非明确的 400
        for bad in ([], "junk", 5, True):
            r = self.client.post("/api/instance/fakesid/cmd", json={
                "target_id": "a" * 32, "method": "Page.reload", "params": bad,
            })
            self.assertEqual(r.status_code, 400, f"params={bad!r} -> {r.status_code}")

    def test_cdp_command_rejects_invalid_target_id(self):
        # 内部调用方（如定时任务）可能传入持久化文件里的畸形 tid，
        # 必须在拼 ws://.../devtools/page/{tid} 之前拦下
        for bad in ("", "../browser", "a" * 32 + "/x", "a?b", "a#b"):
            with self.assertRaises(ValueError):
                APPMain.cdp_command("fakesid", bad, "Page.reload", {})

    def test_new_instance_rejects_non_dict_body(self):
        # new_instance 的 proxy 读取在 try 之外，[] body 曾触发 AttributeError 500。
        # mock 掉创建函数抛标记异常：能进入创建逻辑即证明 body 校验已通过。
        def marker(*a, **k):
            raise ValueError("BODY_CHECK_PASSED")

        self.patch(APPMain, "start_browser_instance", marker)
        self.patch(APPMain, "run_in_threadpool", lambda f, *a, **k: f(*a, **k))
        for bad in ([], "x", 123):
            r = self.client.post("/instance/new", json=bad)
            self.assertNotEqual(r.status_code, 500,
                                f"/instance/new 不得因请求体类型 500: {r.text}")
            self.assertIn("BODY_CHECK_PASSED", r.text,
                          "非法 body 应回退默认值并进入创建逻辑")

    def test_bad_json_still_400(self):
        # 非法 JSON 本体（非对象也非合法值）同样 400，不 500
        r = self.client.post("/profile/import", content=b"not json",
                             headers={"Content-Type": "application/json"})
        self.assertNotEqual(r.status_code, 500, r.text)
        self.assertEqual(r.status_code, 400, r.text)


if __name__ == "__main__":
    unittest.main()
