"""M-46 模块边界测试：独立 import + 关键签名 + 显式依赖注入。

所有检查在干净子进程里完成，不污染主测试进程的 main / DATA_DIR 全局。
运行：python -m unittest test_module_boundaries -v
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import TestCase

ROOT = Path(__file__).resolve().parent
APP_DIR = ROOT / "app"
CORE_NAMES = ("hosts_core", "share_core", "store_core", "schedules_core",
              "scripts_core", "devtools_core", "monitor_core", "forensics_core",
              "resilience_core", "sniff_ext_core", "automation_core", "access_core",
              "security_core")


def _run(code):
    env = dict(os.environ)
    env["DATA_DIR"] = tempfile.mkdtemp(prefix="cdp-boundary-sub-")
    env.pop("API_KEY", None)
    r = subprocess.run([sys.executable, "-c", code], capture_output=True,
                       text=True, env=env, timeout=60)
    return r, next((x for x in r.stdout.splitlines() if x.startswith("BOUNDARY_JSON=")), None)


class ModuleBoundaryTests(TestCase):
    def test_01_independent_import_in_clean_process(self):
        """每个 core 都能在没有 main 的干净进程里独立 import。"""
        code = (
            "import sys, json\n"
            f"sys.path.insert(0, {str(APP_DIR)!r})\n"
            "out = {}\n"
            f"for name in {list(CORE_NAMES)!r}:\n"
            "    m = __import__(name)\n"
            "    out[name] = {\n"
            "        'deps': len(getattr(m, 'REQUIRED_DEPS', ())),\n"
            "        'register': callable(getattr(m, 'register', None)),\n"
            "        '_m': callable(getattr(m, '_m', None)),\n"
            "        'main_loaded': 'main' in sys.modules or 'app.main' in sys.modules,\n"
            "    }\n"
            "print('BOUNDARY_JSON=' + json.dumps(out))\n"
        )
        r, line = _run(code)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIsNotNone(line, r.stdout)
        out = json.loads(line.split("=", 1)[1])
        for name in CORE_NAMES:
            with self.subTest(module=name):
                self.assertGreater(out[name]["deps"], 0, "必须显式声明 REQUIRED_DEPS")
                # devtools_core 是纯工具模块（无独立路由），其余 core 必须提供 register(app)
                if name != "devtools_core":
                    self.assertTrue(out[name]["register"], "register(app) 必须存在")
                self.assertTrue(out[name]["_m"], "_m() 兼容层必须存在")
                self.assertFalse(out[name]["main_loaded"], "独立 import 不应拉入 main")

    def test_02_bindings_and_compat_layer(self):
        """main 显式绑定、依赖可解析、patch 透过兼容层生效、reload 后仍生效。"""
        code = (
            "import sys, os, json, importlib, inspect\n"
            "from unittest import mock\n"
            f"sys.path.insert(0, {str(APP_DIR)!r})\n"
            "with mock.patch('docker.from_env', return_value=mock.MagicMock()), \\\n"
            "        mock.patch('threading.Thread.start', lambda self: None):\n"
            "    import main\n"
            "import deps\n"
            f"names = {list(CORE_NAMES)!r}\n"
            "out = {}\n"
            "for name in names:\n"
            "    mod = sys.modules.get(name) or sys.modules.get('app.' + name)\n"
            "    proxy = deps.get_deps(mod)\n"
            "    out[name] = {\n"
            "        'bound': proxy is not None,\n"
            "        'match': proxy.required == frozenset(mod.REQUIRED_DEPS) if proxy else False,\n"
            "        'resolve': all(hasattr(main, d) for d in mod.REQUIRED_DEPS),\n"
            "    }\n"
            "store = sys.modules.get('store_core')\n"
            "sentinel = object()\n"
            "with mock.patch.object(main, 'log', sentinel):\n"
            "    out['patch_visible'] = store._m().log is sentinel\n"
            "importlib.reload(main)\n"
            "sentinel2 = object()\n"
            "with mock.patch.object(main, 'log', sentinel2):\n"
            "    out['patch_after_reload'] = store._m().log is sentinel2\n"
            "cases = [\n"
            "    ('store_core', 'audit', ['action','sid','host','detail']),\n"
            "    ('store_core', 'api_snippets_save', ['request']),\n"
            "    ('schedules_core', 'api_schedules_save', ['request']),\n"
            "    ('hosts_core', 'api_link_token_revoke', ['request','token']),\n"
            "    ('share_core', 'share_payload', ['request']),\n"
            "    ('scripts_core', 'apply_inject_script', ['sid','script']),\n"
            "    ('devtools_core', '_dt_event_put', ['key','raw']),\n"
            "    ('resilience_core', 'update_config', ['patch']),\n"
            "    ('sniff_ext_core', 'diff_records', ['a','b']),\n"
            "    ('automation_core', 'cron_validate', ['expr']),\n"
            "    ('automation_core', 'run_action_steps', ['targets','steps']),\n"
            "    ('access_core', 'role_denies', ['role','method','path']),\n"
            "    ('access_core', 'require_approval', ['request','action','target']),\n"
            "    ('access_core', 'search_all', ['q','limit','types','request']),\n"
            "    ('security_core', 'intercept_match', ['policy','url','method']),\n"
            "    ('security_core', 'scan_leaks', ['capture_limit','audit_limit']),\n"
            "    ('security_core', 'redact_text', ['text']),\n"
            "    ('security_core', 'tls_inspect', ['target','port','timeout']),\n"
            "]\n"
            "sig = {}\n"
            "for name, fn, params in cases:\n"
            "    mod = sys.modules.get(name) or sys.modules.get('app.' + name)\n"
            "    sig[name + '.' + fn] = set(params) <= set(inspect.signature(getattr(mod, fn)).parameters)\n"
            "out['signatures'] = sig\n"
            "print('BOUNDARY_JSON=' + json.dumps(out))\n"
        )
        r, line = _run(code)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIsNotNone(line, r.stdout)
        out = json.loads(line.split("=", 1)[1])
        for name in CORE_NAMES:
            with self.subTest(module=name):
                self.assertTrue(out[name]["bound"], "main 导入后必须已绑定")
                self.assertTrue(out[name]["match"], "代理必须只暴露 REQUIRED_DEPS")
                self.assertTrue(out[name]["resolve"], "依赖名必须在 main 上存在")
        self.assertTrue(out["patch_visible"], "patch main.X 必须透过兼容层生效")
        self.assertTrue(out["patch_after_reload"], "reload main 后 patch 仍须生效")
        for fn, ok in out["signatures"].items():
            with self.subTest(function=fn):
                self.assertTrue(ok, "对外函数签名不得变化")

    def test_03_proxy_rejects_undeclared_dependency(self):
        """未声明的依赖立刻报错，防止模块边界继续腐化。"""
        code = (
            "import sys, json\n"
            f"sys.path.insert(0, {str(APP_DIR)!r})\n"
            "from deps import DepsProxy\n"
            "provider = type('Provider', (), {'allowed': 42})()\n"
            "sys.modules['fake_main'] = provider\n"
            "proxy = DepsProxy('demo_core', ['fake_main'], ['allowed'])\n"
            "res = {'allowed': proxy.allowed}\n"
            "try:\n"
            "    proxy.secret_global\n"
            "    res['rejected'] = False\n"
            "except AttributeError as e:\n"
            "    res['rejected'] = '未声明' in str(e)\n"
            "print('BOUNDARY_JSON=' + json.dumps(res))\n"
        )
        r, line = _run(code)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIsNotNone(line, r.stdout)
        out = json.loads(line.split("=", 1)[1])
        self.assertEqual(out["allowed"], 42)
        self.assertTrue(out["rejected"])


if __name__ == "__main__":
    unittest.main()
