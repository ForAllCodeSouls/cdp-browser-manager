"""第 10 轮线上日志发现的真实 BUG：VNC 画质热改调用 exec_run 传入无效 timeout。

运行：python -m unittest test_r10_vnc_refresh -v
"""

import importlib
import unittest
from unittest import mock

import test_r7_security_fixes as _r7  # 复用 _import_main（带 docker 桩）


class R10VncRefreshTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.appmain = _r7._import_main()

    def test_exec_run_has_no_timeout_kwarg(self):
        m = self.appmain
        calls = []

        class _Container:
            def exec_run(self, cmd, **kwargs):
                calls.append((cmd, kwargs))
                return 0, b""

        fake_client = mock.MagicMock()
        fake_client.containers.get.return_value = _Container()
        with mock.patch.object(m, "LOCK", __import__("threading").Lock()), \
                mock.patch.object(m, "INSTANCES", {
                    "sid1": {"status": "running", "browser_mode": "full", "container_id": "cid1"},
                    "sid2": {"status": "running", "browser_mode": "headless", "container_id": "cid2"},
                }), \
                mock.patch.object(m, "client", fake_client):
            res = m.apply_vnc_refresh_to_running("fast")
        self.assertEqual(res["applied"], ["sid1"])
        self.assertEqual(res["failed"], [])
        self.assertEqual(len(calls), 1)
        self.assertNotIn("timeout", calls[0][1])
        self.assertIn("x11vnc -R wait:", calls[0][0][2])


if __name__ == "__main__":
    unittest.main()
