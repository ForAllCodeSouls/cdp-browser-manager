"""第 12 轮本地运行时与离线内核回归测试。

覆盖：进程组限时回收、停止状态锁与 PID 身份核验、下载缓存路径白名单、IP/端口预留。
运行：python -m unittest test_r12_fixes -v
"""

import asyncio
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from app import local_runtime_core as lr


class _FakeProc:
    pid = 9999

    def __init__(self):
        self.terminated = False
        self.killed = False

    def poll(self):
        return 0

    def wait(self, timeout=None):
        return 0

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True


class R12LifecycleTests(unittest.TestCase):
    def test_kill_process_group_escalates_to_sigkill(self):
        proc = _FakeProc()
        with mock.patch("signal.SIGKILL", 9, create=True), \
                mock.patch.object(lr.os, "getpgid", return_value=99999, create=True), \
                mock.patch.object(lr.os, "getpgrp", return_value=1, create=True), \
                mock.patch.object(lr.os, "killpg", create=True) as killpg, \
                mock.patch.object(lr.time, "sleep", lambda s: None):
            lr._kill_process_group(proc)
        signals = {c.args[1] for c in killpg.call_args_list}
        self.assertIn(15, signals)
        self.assertIn(9, signals)

    def test_kill_process_group_refuses_self_group(self):
        proc = _FakeProc()
        with mock.patch.object(lr.os, "getpgid", return_value=1, create=True), \
                mock.patch.object(lr.os, "getpgrp", return_value=1, create=True), \
                mock.patch.object(lr.os, "killpg", create=True) as killpg:
            lr._kill_process_group(proc)
        killpg.assert_not_called()
        self.assertTrue(proc.terminated)

    def test_pending_reservations_exist(self):
        self.assertIsInstance(lr._PENDING_IPS, set)
        self.assertIsInstance(lr._PENDING_PORTS, set)


class R12StopTests(unittest.TestCase):
    def setUp(self):
        self.fake = SimpleNamespace(log=SimpleNamespace(info=lambda *a, **kw: None))

    def test_fallback_kill_verifies_cmdline(self):
        state = {"s1": {"pid": 9999, "real_debug_port": 9333}}
        cmdline = b"/opt/chrome\x00--remote-debugging-port=9333\x00about:blank\x00"
        with mock.patch.object(lr, "_m", return_value=self.fake), \
                mock.patch.object(lr, "_load_state", return_value=dict(state)), \
                mock.patch.object(lr, "_save_state") as save, \
                mock.patch.object(lr, "_RUNTIME", {}), \
                mock.patch("builtins.open", mock.mock_open(read_data=cmdline)), \
                mock.patch.object(lr.os, "kill") as kill:
            lr.stop_local_instance("s1")
        kill.assert_called_once_with(9999, 15)
        saved = save.call_args.args[0]
        self.assertNotIn("s1", saved)

    def test_fallback_kill_skips_reused_pid(self):
        state = {"s1": {"pid": 9999, "real_debug_port": 9333}}
        cmdline = b"/bin/sshd\x00"
        with mock.patch.object(lr, "_m", return_value=self.fake), \
                mock.patch.object(lr, "_load_state", return_value=dict(state)), \
                mock.patch.object(lr, "_save_state"), \
                mock.patch.object(lr, "_RUNTIME", {}), \
                mock.patch("builtins.open", mock.mock_open(read_data=cmdline)), \
                mock.patch.object(lr.os, "kill") as kill:
            lr.stop_local_instance("s1")
        kill.assert_not_called()


class R12InstallTests(unittest.TestCase):
    def _req(self, payload):
        async def _json():
            return payload
        return SimpleNamespace(json=_json)

    def test_download_rejects_path_traversal_version_and_platform(self):
        from fastapi import HTTPException
        tmp = tempfile.mkdtemp(prefix="cdp-r12-cache-")
        bf = SimpleNamespace(
            fetch_cftt_meta=lambda *a: {},
            select_download=lambda *a: ("", ""),
            download_zip=lambda *a: None,
            install_zip=lambda *a: {},
            sha256_file=lambda *a: "",
            CFTT_VERSIONS=(),
        )
        with mock.patch.object(lr, "_sibling", return_value=bf), \
                mock.patch.object(lr, "browser_root", return_value=tmp):
            for payload in (
                {"action": "download", "url": "https://e/a.zip", "version": "../evil"},
                {"action": "download", "url": "https://e/a.zip", "version": "1.0", "platform": "../../tmp"},
            ):
                with self.assertRaises(HTTPException) as ctx:
                    asyncio.run(lr.api_browser_install(self._req(payload)))
                self.assertEqual(ctx.exception.status_code, 400)
                self.assertIn("含非法字符", str(ctx.exception.detail))


if __name__ == "__main__":
    unittest.main()
