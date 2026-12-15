"""第 5 批测试：M-46/48 模块边界、M-38 临时容器清理、M-39 守护停止、
M-45 环境变量覆盖、M-47 异常计数。

运行：python -m unittest test_backend_batch5 -v
"""

import importlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent
APP_DIR = ROOT / "app"
DATA_TMP = tempfile.mkdtemp(prefix="cdp-batch5-test-")
os.environ["DATA_DIR"] = DATA_TMP
os.environ.pop("API_KEY", None)
sys.path.insert(0, str(APP_DIR))

with mock.patch("docker.from_env", return_value=mock.MagicMock()), \
        mock.patch("threading.Thread.start", lambda self: None):
    import main as appmain
    importlib.reload(appmain)
import monitor_core  # noqa: E402
import devtools_core  # noqa: E402
import selftest  # noqa: E402
import stealth  # noqa: E402


class MonitorSplitTests(unittest.TestCase):
    def test_monitor_domain_moved_and_routes_registered(self):
        """M-48：监控域函数在 monitor_core，路由仍挂在 app 上。"""
        main_src = Path(appmain.__file__).read_text(encoding="utf-8")
        core_src = Path(monitor_core.__file__).read_text(encoding="utf-8")
        for fn in ("ws_state", "api_ui_prefs_set", "api_monitor_sids_set",
                   "broadcast_state_event", "_monitor_sids_commit_sync"):
            self.assertIn("def " + fn, core_src)
            self.assertNotIn("def " + fn, main_src)
        paths = {getattr(r, "path", "") for r in appmain.app.router.routes}
        for path in ("/api/prefs", "/api/monitor/sids", "/ws/state"):
            self.assertIn(path, paths, path)

    def test_monitor_state_shared_with_main_namespace(self):
        """重导出必须是同一对象，测试对 main 状态的原地修改仍生效。"""
        self.assertIs(appmain.MONITOR_SIDS_STATE, monitor_core.MONITOR_SIDS_STATE)
        self.assertIs(appmain.UI_PREFS_STATE, monitor_core.UI_PREFS_STATE)
        self.assertIs(appmain.STATE_WS_CLIENTS, monitor_core.STATE_WS_CLIENTS)


class TempProfileCleanupTests(unittest.TestCase):
    class _C:
        def __init__(self, labels):
            self.labels = labels
            self.removed = False

        def remove(self, force=False):
            self.removed = True

    class _Containers:
        def __init__(self, items):
            self.items = items
            self.filters = None

        def list(self, all=False, filters=None):
            self.filters = filters
            return self.items

    class _Client:
        def __init__(self, items):
            self.containers = TempProfileCleanupTests._Containers(items)

    def test_cleanup_respects_ttl_and_owner(self):
        """M-38：只删本 manager 超 TTL 的临时容器，新容器/他人容器不动。"""
        old = self._C({"cdp.manager.temp-profile": "1", "cdp.manager.id": appmain.MANAGER_ID,
                       "cdp.temp.created": "1000"})
        fresh = self._C({"cdp.manager.temp-profile": "1", "cdp.manager.id": appmain.MANAGER_ID,
                         "cdp.temp.created": "9950"})
        other = self._C({"cdp.manager.temp-profile": "1", "cdp.manager.id": "other",
                         "cdp.temp.created": "1000"})
        cli = self._Client([old, fresh, other])
        removed = appmain.cleanup_temp_profile_containers(now=10000, docker_client=cli)
        self.assertEqual(removed, 1)
        self.assertTrue(old.removed)
        self.assertFalse(fresh.removed)
        self.assertFalse(other.removed)
        self.assertEqual(cli.containers.filters,
                         {"label": f"{appmain.TEMP_PROFILE_LABEL}=1"})

    def test_temp_container_create_has_label(self):
        """导出/导入临时容器创建时必须带专属 label 与时间戳。"""
        src = Path(appmain.__file__).read_text(encoding="utf-8")
        self.assertEqual(src.count("TEMP_PROFILE_LABEL: \"1\""), 2)
        self.assertEqual(src.count('"cdp.temp.created": str(int(time.time()))'), 2)


class StealthStopTests(unittest.TestCase):
    def test_stop_closes_active_ws(self):
        """M-39：stop() 主动关闭当前 CDP WS，立即打断阻塞 recv。"""
        guard = stealth.StealthGuard("sid-1", "http://127.0.0.1:9222", mock.MagicMock())
        ws = mock.MagicMock()
        guard._ws = ws
        guard.stop()
        self.assertTrue(guard._stop.is_set())
        ws.close.assert_called_once()

    def test_stop_without_ws_is_safe(self):
        guard = stealth.StealthGuard("sid-2", "http://127.0.0.1:9222", mock.MagicMock())
        guard.stop()  # 不应抛错


class EnvOverrideTests(unittest.TestCase):
    def test_constants_honor_env(self):
        """M-45：画质/票据上限/持久化预算可用环境变量覆盖且默认值不变。"""
        for name, env, expect in (
            (appmain.CAST_PROFILES["low"]["quality"], "CAST_LOW_QUALITY", 11),
            (appmain.CAST_PROFILES["low"]["max_width"], "CAST_LOW_MAX_WIDTH", 111),
            (appmain.UI_TICKET_MAX, "UI_TICKET_MAX", 7),
            (devtools_core.DT_PERSIST_META_BUDGET, "DT_PERSIST_META_BUDGET", 10),
        ):
            self.assertNotEqual(name, expect)
        code = (
            "import sys, json\n"
            "from unittest import mock\n"
            f"sys.path.insert(0, {str(APP_DIR)!r})\n"
            "with mock.patch('docker.from_env', return_value=mock.MagicMock()), \\\n"
            "        mock.patch('threading.Thread.start', lambda self: None):\n"
            "    import main\n"
            "    import devtools_core\n"
            "out = {'quality': main.CAST_PROFILES['low']['quality'],\n"
            "       'width': main.CAST_PROFILES['low']['max_width'],\n"
            "       'ticket': main.UI_TICKET_MAX,\n"
            "       'meta': devtools_core.DT_PERSIST_META_BUDGET}\n"
            "print('ENV_JSON=' + json.dumps(out))\n"
        )
        env = dict(os.environ)
        env.update({"DATA_DIR": tempfile.mkdtemp(prefix="cdp-env-"),
                    "CAST_LOW_QUALITY": "11", "CAST_LOW_MAX_WIDTH": "111",
                    "UI_TICKET_MAX": "7", "DT_PERSIST_META_BUDGET": "10"})
        r = subprocess.run([sys.executable, "-c", code], capture_output=True,
                           text=True, env=env, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        line = next(x for x in r.stdout.splitlines() if x.startswith("ENV_JSON="))
        out = json.loads(line.split("=", 1)[1])
        self.assertEqual(out, {"quality": 11, "width": 111, "ticket": 7, "meta": 10})

    def test_self_base_url_env_mechanism_present(self):
        """M-45：定时任务自调用地址沿用 SCHEDULE_SELF_BASE_URL。"""
        src = (ROOT / "app" / "schedules_core.py").read_text(encoding="utf-8")
        self.assertIn('os.environ.get("SCHEDULE_SELF_BASE_URL"', src)
        self.assertEqual(src.count("http://127.0.0.1:8000"), 1)


class SwallowedCounterTests(unittest.TestCase):
    def test_counters_increment_without_control_flow_change(self):
        """M-47：静默异常点统一计数可查。"""
        for mod in (appmain, devtools_core, monitor_core, selftest):
            before = mod.SWALLOWED_ERRORS.get("test.scope", 0)
            mod._note_swallowed("test.scope", ValueError("demo"))
            self.assertEqual(mod.SWALLOWED_ERRORS.get("test.scope"), before + 1)

    def test_http_aggregation_dedupes_shared_dict(self):
        """GET /api/logs/global 的 swallowed 汇总：同一 dict 被多模块引用只算一次。

        deps.bind_core_deps 把 main 的 SWALLOWED_ERRORS 绑进 core 命名空间，
        sys.modules 里同一对象有多个名字；不去重会把一个异常记成 N 次。
        这里只写 appmain 一份，断言快照里恰好是 1。
        """
        marker = "test.http_aggregation_dedupe"
        appmain.SWALLOWED_ERRORS.pop(marker, None)
        appmain._note_swallowed(marker, ValueError("demo"))
        try:
            snap = appmain._swallowed_errors_snapshot()
            self.assertEqual(snap.get(marker), 1,
                             f"同一计数器被重复汇总: {snap.get(marker)}")
        finally:
            appmain.SWALLOWED_ERRORS.pop(marker, None)

    def test_known_silent_spots_now_counted(self):
        """审计点名的静默 except 已不再裸 pass。"""
        main_src = Path(appmain.__file__).read_text(encoding="utf-8")
        dt_src = Path(devtools_core.__file__).read_text(encoding="utf-8")
        # 实例清理已收拢到 _forget_instance_runtime(where=...)，标记由 where 拼成
        # （stop_instance.* / sync_instances.*），这里校验后缀仍在。
        for marker in ("stop_inject_watcher", "dt_purge_port", "container_ip_by_id",
                       "cdp_command.close_ws"):
            self.assertIn(marker, main_src)
        for marker in ("dt_persist.skeleton_parse", "dt_persist.body_serialize"):
            self.assertIn(marker, dt_src)


if __name__ == "__main__":
    unittest.main()
