"""静态文件服务路径穿越防护测试。

验证 /static/{fname:path} 用 is_relative_to 判定边界：
- 正常文件可访问；
- ../ 穿越到 static 之外的兄弟目录（含 static* 前缀目录）必须 404，
  杜绝旧版 str.startswith 前缀判断被 static_evil 之类目录绕过。

沿用既有隔离模式：导入 main 前 mock docker.from_env 与 Thread.start。
运行：python -m unittest test_static_traversal -v
"""

import importlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent
DATA_TMP = tempfile.mkdtemp(prefix="cdp-static-test-")
os.environ["DATA_DIR"] = DATA_TMP
os.environ.pop("API_KEY", None)
sys.path.insert(0, str(ROOT / "app"))

try:
    from fastapi.testclient import TestClient
except ImportError:  # pragma: no cover
    TestClient = None


def _import_main():
    with mock.patch("docker.from_env", return_value=mock.MagicMock()), \
         mock.patch("threading.Thread.start", return_value=None):
        return importlib.import_module("main")


@unittest.skipIf(TestClient is None, "fastapi.testclient 不可用")
class StaticTraversalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.main = _import_main()
        cls.client = TestClient(cls.main.app)

    def test_normal_static_file_ok(self):
        r = self.client.get("/static/js/00-shared.js")
        self.assertEqual(r.status_code, 200)

    def test_dotdot_traversal_rejected(self):
        # 用临时目录构造 static 兄弟目录，避免依赖真实部署布局。
        base = Path(tempfile.mkdtemp(prefix="cdp-static-root-"))
        static = base / "static"
        static.mkdir()
        (static / "ok.txt").write_text("ok", encoding="utf-8")
        evil = base / "static_evil"   # 关键：前缀与 static 相同，旧实现会误判为内部
        evil.mkdir()
        (evil / "secret.txt").write_text("SECRET", encoding="utf-8")

        orig = self.main.STATIC_DIR
        try:
            self.main.STATIC_DIR = static
            # 正常文件仍可访问
            self.assertEqual(self.client.get("/static/ok.txt").status_code, 200)
            # 穿越到 static_evil：旧 startswith 会放行，新 is_relative_to 必须拒绝
            for path in ("/static/../static_evil/secret.txt",
                         "/static/%2e%2e/static_evil/secret.txt"):
                r = self.client.get(path)
                self.assertEqual(r.status_code, 404, f"穿越未被拒绝: {path} -> {r.status_code}")
        finally:
            self.main.STATIC_DIR = orig

    def test_absolute_path_rejected(self):
        r = self.client.get("/static//etc/passwd")
        self.assertEqual(r.status_code, 404)


if __name__ == "__main__":
    unittest.main(verbosity=2)
