"""第 4 批追加项测试：M-32 审计凭据脱敏 + M-37 flock 端口预占。

运行：python -m unittest test_backend_extra -v
"""

import importlib
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent
DATA_TMP = tempfile.mkdtemp(prefix="cdp-backend-extra-test-")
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
SECRET = "sk_live_ABCDEFGH1234567890xyz"


class AuditMaskTests(unittest.TestCase):
    def setUp(self):
        APPMain.store_save("audit", [])
        APPMain.AUDIT_DONE.set(False)

    def _rows(self):
        return APPMain.store_load("audit", [])

    def test_mask_secret_style(self):
        """短值全掩，长值保留现有 前10…后6 风格。"""
        self.assertEqual(APPMain._mask_secret("abc"), "***")
        self.assertEqual(APPMain._mask_secret(SECRET), SECRET[:10] + "…" + SECRET[-6:])
        self.assertNotIn(SECRET, APPMain._mask_secret(SECRET))

    def test_audit_masks_token_key_bearer(self):
        """审计主体字段里 key=/token=/Bearer 凭据统一掩码，且不影响普通字段。"""
        APPMain.audit(
            "test.mask", sid="sid-a", host="local",
            detail=(f"token={SECRET} api_key={SECRET} ticket={SECRET} "
                    f"Authorization: Bearer {SECRET} path=/api/list -> 200"),
        )
        rows = self._rows()
        self.assertEqual(len(rows), 1)
        blob = json.dumps(rows, ensure_ascii=False)
        self.assertNotIn(SECRET, blob)
        self.assertIn(SECRET[:10] + "…", blob)
        self.assertIn("/api/list", rows[0]["detail"])

    @unittest.skipUnless(TestClient is not None, "需要 fastapi / httpx")
    def test_request_with_token_in_body_audits_masked(self):
        """真实请求：label 里带 token=... 写入审计后无明文。"""
        client = TestClient(APPMain.app)
        r = client.post("/api/tags/sid-mask", json={"label": "告警 token=" + SECRET})
        self.assertEqual(r.status_code, 200, r.text)
        rows = self._rows()
        self.assertTrue(rows, "请求应产生审计条目")
        blob = json.dumps(rows, ensure_ascii=False)
        self.assertNotIn(SECRET, blob)
        self.assertIn("告警", rows[0]["detail"])

    def test_hosts_masked_display_uses_helper(self):
        """令牌列表的 masked 展示与审计共用同一格式。"""
        APPMain.LINK_TOKENS[SECRET] = {"created": 1}
        try:
            src = (ROOT / "app" / "hosts_core.py").read_text(encoding="utf-8")
            self.assertIn("_m()._mask_secret(t)", src)
        finally:
            APPMain.LINK_TOKENS.pop(SECRET, None)


class PortLockTests(unittest.TestCase):
    def test_manager_port_precedence(self):
        with mock.patch.object(APPMain.sys, "argv", ["uvicorn", "main:app", "--port", "9123"]), \
                mock.patch.dict(os.environ, {"PORT": "8000"}):
            self.assertEqual(APPMain._manager_port(), 9123)
        with mock.patch.object(APPMain.sys, "argv", ["uvicorn", "main:app"]), \
                mock.patch.dict(os.environ, {"PORT": "9001"}):
            self.assertEqual(APPMain._manager_port(), 9001)

    def test_port_lock_exclusive_and_released(self):
        """同一目录二次抢锁被拒；释放后可再次占用。"""
        with tempfile.TemporaryDirectory(prefix="cdp-port-lock-") as d:
            fd = APPMain._acquire_port_lock(port=8123, lock_dir=d)
            self.assertIsNotNone(fd)
            self.assertTrue((Path(d) / "port_8123.lock").exists())
            with self.assertRaises(RuntimeError) as ctx:
                APPMain._acquire_port_lock(port=8123, lock_dir=d)
            self.assertEqual(str(ctx.exception), APPMain.PORT_LOCK_MESSAGE)
            APPMain._release_port_lock(fd)
            fd2 = APPMain._acquire_port_lock(port=8123, lock_dir=d)
            self.assertIsNotNone(fd2)
            APPMain._release_port_lock(fd2)

    def test_import_guard_skips_unittest(self):
        """普通 import（测试/TestClient）不抢锁；显式环境变量才强制抢锁。"""
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MANAGER_PORT_LOCK", None)
            with mock.patch.object(APPMain.sys, "argv", ["python", "-m", "unittest"]), \
                    mock.patch.dict(APPMain.sys.modules, {}, clear=False):
                APPMain.sys.modules.pop("uvicorn", None)
                self.assertFalse(APPMain._should_lock_port_at_import())
        with mock.patch.dict(os.environ, {"MANAGER_PORT_LOCK": "1"}):
            self.assertTrue(APPMain._should_lock_port_at_import())


if __name__ == "__main__":
    unittest.main()
