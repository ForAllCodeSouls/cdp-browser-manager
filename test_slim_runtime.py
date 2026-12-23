"""体积/内存极简回归：Docker SDK 惰性加载、本地后端导入期不加载 docker、打包裁减清单。"""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import app.main as m

ROOT = Path(__file__).resolve().parent


class LazyDockerTests(unittest.TestCase):
    def test_proxy_loads_real_module(self):
        """访问属性时才导入 docker，并缓存真实模块对象。"""
        p = m._LazyDockerModule()
        self.assertIsNone(object.__getattribute__(p, "_real"))
        errors = p.errors
        import docker
        self.assertIs(errors, docker.errors)
        self.assertIs(object.__getattribute__(p, "_real"), docker)

    def test_patch_object_on_proxy(self):
        """patch.object(main.docker, ...) 落到代理实例属性，不触发 __getattr__。"""
        p = m._LazyDockerModule()
        fake = mock.MagicMock()
        with mock.patch.object(p, "from_env", return_value=fake):
            self.assertIs(p.from_env(), fake)

    def test_local_backend_skips_docker_import(self):
        """RUNTIME_BACKEND=local 时导入 app.main 不加载 docker SDK。"""
        env = dict(os.environ)
        env["RUNTIME_BACKEND"] = "local"
        env["DATA_DIR"] = tempfile.mkdtemp(prefix="slim-")
        code = (
            "import sys; import app.main as m; "
            "assert 'docker' not in sys.modules, 'local mode must not import docker'; "
            "assert type(m.client).__name__ == '_LazyDockerClient'; "
            "print('OK')"
        )
        out = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT), env=env,
                             capture_output=True, text=True, timeout=120)
        self.assertIn("OK", out.stdout, out.stderr[-500:])

    def test_spec_excludes_heavy_optional_packages(self):
        """打包 spec 明确排除运行期用不到的重型可选依赖，且不误伤 docker 需要的 pywin32 核心。"""
        import ast
        src = (ROOT / "cdp-manager.spec").read_text(encoding="utf-8")
        tree = ast.parse(src)
        excludes = None
        for node in tree.body:
            if isinstance(node, ast.Assign) and any(
                    isinstance(t, ast.Name) and t.id == "EXCLUDES" for t in node.targets):
                excludes = ast.literal_eval(node.value)
        self.assertIsInstance(excludes, list)
        for name in ("numpy", "PIL", "cryptography", "Cython", "rich", "pygments", "tzdata"):
            self.assertIn(name, excludes)
        self.assertNotIn("win32", excludes)


if __name__ == "__main__":
    unittest.main()
