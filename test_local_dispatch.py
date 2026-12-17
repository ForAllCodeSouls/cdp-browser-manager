"""验证 main 的本地运行时分派：container_ip_for_sid 在 docker/local 两种模式下的行为。

不连 Docker：docker 模式用 mock 替掉 container_ip_by_id；local 模式用 mock 替掉 _lr()。
"""

import sys
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import app.main as main


class DispatchTests(unittest.TestCase):
    def setUp(self):
        main.INSTANCES.clear()

    def tearDown(self):
        main.INSTANCES.clear()

    def test_docker_mode_uses_container_ip(self):
        item = {"container_id": "cid-123", "sid": "sid-x"}
        main.INSTANCES["sid-x"] = item
        fake_lr = MagicMock()
        fake_lr.is_local.return_value = False
        with patch.object(main, "_lr", return_value=fake_lr), \
             patch.object(main, "container_ip_by_id", return_value="172.18.0.5") as cip:
            ip = main.container_ip_for_sid("sid-x", item)
            self.assertEqual(ip, "172.18.0.5")
            cip.assert_called_once_with("cid-123")

    def test_local_mode_uses_loopback_ip(self):
        item = {"sid": "sid-y", "local": True, "container_id": "", "local_ip": "127.0.0.2"}
        main.INSTANCES["sid-y"] = item
        fake_lr = MagicMock()
        fake_lr.is_local.return_value = True
        fake_lr.local_container_ip.return_value = "127.0.0.2"
        with patch.object(main, "_lr", return_value=fake_lr):
            ip = main.container_ip_for_sid("sid-y", item)
            self.assertEqual(ip, "127.0.0.2")
            fake_lr.local_container_ip.assert_called_once_with("", "sid-y")

    def test_local_mode_falls_back_to_instance_field(self):
        item = {"sid": "sid-z", "local": True, "local_ip": "127.0.0.7"}
        fake_lr = MagicMock()
        fake_lr.is_local.return_value = True
        fake_lr.local_container_ip.return_value = ""  # 状态文件里没有
        with patch.object(main, "_lr", return_value=fake_lr):
            ip = main.container_ip_for_sid("sid-z", item)
            self.assertEqual(ip, "127.0.0.7")

    def test_local_start_dispatch(self):
        """本地模式下 POST /instance/new 应调 start_local_instance 而非 Docker。"""
        from fastapi.testclient import TestClient
        fake_lr = MagicMock()
        fake_lr.is_local.return_value = True
        fake_lr.start_local_instance.return_value = {
            "sid": "s1", "local": True, "local_ip": "127.0.0.2", "status": "running"
        }
        # 直接调 start_browser_instance，验证分派（避免走 HTTP 鉴权/中间件）
        with patch.object(main, "_lr", return_value=fake_lr):
            info = main.start_browser_instance("s1", browser_mode="headless-new")
            self.assertTrue(info["local"])
            fake_lr.start_local_instance.assert_called_once()
            self.assertIn("s1", main.INSTANCES)

    def test_all_cdp_sites_use_dispatch(self):
        """源码契约：不应再有裸的 container_ip_by_id(item.get('container_id')) 访问点。"""
        src = (ROOT / "app" / "main.py").read_text(encoding="utf-8")
        # 除定义与 container_ip_for_sid 内部外，不应存在直接对 item 的裸调用
        self.assertNotIn(
            'ip = container_ip_by_id(item.get("container_id"))',
            src,
            "仍有未改造成 container_ip_for_sid 的 CDP 访问点",
        )
        self.assertIn("def container_ip_for_sid", src)
        # 至少 10 处已改造
        self.assertGreaterEqual(src.count("container_ip_for_sid("), 10)


if __name__ == "__main__":
    unittest.main(verbosity=2)
