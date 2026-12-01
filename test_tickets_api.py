"""密钥票据（URL 不再携带长期密钥）的 API 层测试。

验证 /api/ticket 契约：
  - 带 key 换票据，返回 ticket + ttl
  - key_ok 接受 TTL 内票据（HTTP guard 与 WS 校验点因此零改动支持）
  - 无 key / 错 key / 错票据被拒
  - 票据 TTL 内可重用（WS 重连场景）
  - 过期票据失效并被清理
  - 票据只在内存，重启即失效（新 _TICKETS 不含旧票据）
  - 未过期票据数量上限（防御性兜底）

运行：python -m unittest test_tickets_api -v
"""

import importlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent
DATA_TMP = tempfile.mkdtemp(prefix="cdp-ticket-test-")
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


@unittest.skipUnless(TestClient is not None, "需要安装 fastapi / httpx")
class TicketApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.appmain = _import_main()
        cls.client = TestClient(cls.appmain.app)
        cls.appmain.API_KEY = "secret-key"

    @classmethod
    def tearDownClass(cls):
        cls.appmain.API_KEY = ""

    def setUp(self):
        with self.appmain._TICKETS_LOCK:
            self.appmain._TICKETS.clear()

    def _ticket(self):
        r = self.client.post("/api/ticket", headers={"X-API-Key": "secret-key"})
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertTrue(body.get("ticket"))
        self.assertGreater(body.get("ttl", 0), 0)
        return body["ticket"]

    def test_01_create_with_key(self):
        self._ticket()

    def test_02_create_rejected_without_key(self):
        r = self.client.post("/api/ticket")
        self.assertEqual(r.status_code, 401)
        r = self.client.post("/api/ticket", headers={"X-API-Key": "wrong"})
        self.assertEqual(r.status_code, 401)

    def test_03_guarded_endpoint_accepts_ticket_query(self):
        tok = self._ticket()
        r = self.client.get(f"/api/monitor/sids?ticket={tok}")
        self.assertEqual(r.status_code, 200, r.text)
        # header 形式同样接受（key_ok 统一入口）
        r = self.client.get("/api/monitor/sids", headers={"X-API-Key": tok})
        self.assertEqual(r.status_code, 200, r.text)

    def test_04_guarded_endpoint_rejects_bad_ticket(self):
        r = self.client.get("/api/monitor/sids?ticket=not-a-ticket")
        self.assertEqual(r.status_code, 401)

    def test_05_ticket_reusable_within_ttl(self):
        tok = self._ticket()
        for _ in range(3):
            r = self.client.get(f"/api/monitor/sids?ticket={tok}")
            self.assertEqual(r.status_code, 200)
            self.assertTrue(self.appmain.ticket_ok(tok))

    def test_06_expired_ticket_rejected_and_cleaned(self):
        tok = self._ticket()
        # 人为把过期时刻拨回过去
        with self.appmain._TICKETS_LOCK:
            self.appmain._TICKETS[tok] = 0.0
        self.assertFalse(self.appmain.ticket_ok(tok))
        with self.appmain._TICKETS_LOCK:
            self.assertNotIn(tok, self.appmain._TICKETS, "过期票据应被顺手清理")

    def test_07_key_still_works_alongside_tickets(self):
        r = self.client.get("/api/monitor/sids", headers={"X-API-Key": "secret-key"})
        self.assertEqual(r.status_code, 200)

    def test_08_ticket_cap(self):
        for _ in range(self.appmain.UI_TICKET_MAX + 20):
            self.appmain.ticket_create()
        with self.appmain._TICKETS_LOCK:
            self.assertLessEqual(len(self.appmain._TICKETS), self.appmain.UI_TICKET_MAX)

    def test_09_tickets_memory_only(self):
        """票据不落盘：DATA_DIR 下不应出现 tickets 相关文件。"""
        self._ticket()
        names = [p.name for p in self.appmain.DATA_DIR.iterdir()]
        self.assertFalse(any("ticket" in n for n in names), names)


if __name__ == "__main__":
    unittest.main()
