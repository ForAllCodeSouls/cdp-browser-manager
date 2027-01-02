# -*- coding: utf-8 -*-
"""R29 修复回归：ws_pump_cleanup 线程池排队超时后的 socket.shutdown 兜底。"""
import asyncio
import threading
import time
import unittest
from unittest import mock

import app.main as m


class _SlowCloseUpstream:
    """close() 阻塞超过清理预算的上游桩；sock.shutdown 被调用时记录。"""

    def __init__(self, shutdown_calls):
        self.sock = SimpleSock(shutdown_calls)

    def close(self):
        time.sleep(1.5)


class _FastCloseUpstream:
    def __init__(self):
        self.closed = False
        self.sock = SimpleSock([])

    def close(self):
        self.closed = True


class SimpleSock:
    def __init__(self, calls):
        self.calls = calls

    def shutdown(self, how):
        self.calls.append(how)


class WsPumpCleanupTests(unittest.TestCase):
    def test_close_hang_falls_back_to_socket_shutdown(self):
        """线程池排队/对端迟滞导致 close 超时：必须用底层 shutdown 唤醒泵线程。"""
        calls = []
        up = _SlowCloseUpstream(calls)
        t0 = time.monotonic()
        asyncio.run(m.ws_pump_cleanup(threading.Event(), None, up))
        elapsed = time.monotonic() - t0
        self.assertEqual(calls, [m.socket.SHUT_RDWR], "超时后必须对底层 socket 发 shutdown")
        self.assertLess(elapsed, 3.0, "兜底路径不得显著拖长清理时间")

    def test_fast_close_no_shutdown(self):
        calls = []
        up = _FastCloseUpstream()
        asyncio.run(m.ws_pump_cleanup(threading.Event(), None, up))
        self.assertTrue(up.closed)
        self.assertEqual(up.sock.calls, [], "正常关闭成功时无需 shutdown 兜底")

    def test_cleanup_without_upstream(self):
        asyncio.run(m.ws_pump_cleanup(threading.Event(), None, None))


if __name__ == "__main__":
    unittest.main()
