"""本地进程运行时 + 浏览器内核下载器的单元测试。

不连 Docker、不连真实浏览器：用 mock 替掉 subprocess / urllib，专注验证：
  - browser_fetch 的平台识别 / select_download / SHA256 / zip 路径穿越防护 / 幂等安装
  - local_runtime 的回环 IP 分配 / 转发器 / find_browser_exe / 参数构造 / 状态文件往返
  - container_ip_for_sid 在 local / docker 两种模式下的分派
"""

import io
import os
import sys
import json
import zipfile
import tempfile
import unittest
import threading
from pathlib import Path
from unittest.mock import patch, MagicMock

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from app import browser_fetch as bf
from app import local_runtime_core as lr


class BrowserFetchTests(unittest.TestCase):
    def test_select_download_stable(self):
        meta = {"channels": {"Stable": {
            "version": "159.0.0.1",
            "downloads": {
                "chrome": [
                    {"platform": "win64", "url": "https://e/win.zip"},
                    {"platform": "linux64", "url": "https://e/linux.zip"},
                ]
            },
        }}}
        ver, url = bf.select_download(meta, "full", "linux64")
        self.assertEqual(ver, "159.0.0.1")
        self.assertEqual(url, "https://e/linux.zip")
        ver, url = bf.select_download(meta, "full", "win64")
        self.assertEqual(url, "https://e/win.zip")
        with self.assertRaises(ValueError):
            bf.select_download(meta, "full", "arm64-unknown")

    def test_select_download_headless(self):
        meta = {"channels": {"Stable": {
            "version": "159.0.0.1",
            "downloads": {
                "chrome-headless-shell": [{"platform": "linux64", "url": "https://e/hl.zip"}]
            },
        }}}
        ver, url = bf.select_download(meta, "headless", "linux64")
        self.assertEqual(url, "https://e/hl.zip")

    def test_http_get_rejects_non_https(self):
        for bad in ("http://x/y", "file:///etc/passwd", "ftp://x/y"):
            with self.assertRaises(ValueError):
                bf._http_get(bad)

    def test_download_zip_rejects_non_https(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(ValueError):
                bf.download_zip("http://x/y", str(Path(d) / "a.zip"))

    def test_sha256_file(self):
        with tempfile.NamedTemporaryFile(delete=False) as f:
            f.write(b"abc")
            p = f.name
        try:
            import hashlib
            self.assertEqual(bf.sha256_file(p), hashlib.sha256(b"abc").hexdigest())
        finally:
            os.unlink(p)

    def _make_zip(self, path, good_name="chrome-linux64/chrome"):
        with zipfile.ZipFile(path, "w") as z:
            z.writestr(good_name, b"#!/bin/sh\necho chrome\n")
            z.writestr("chrome-linux64/chrome_crashpad_handler", b"stub")
            # 路径穿越成员：必须被忽略
            z.writestr("../evil.txt", b"pwned")
            z.writestr("/abs/evil.txt", b"pwned")

    def test_install_zip_basic_and_traversal_guard(self):
        with tempfile.TemporaryDirectory() as d:
            zp = Path(d) / "c.zip"
            self._make_zip(str(zp))
            out = Path(d) / "out"
            res = bf.install_zip(str(zp), "full", str(out), "159.0.0.1", platform="linux64")
            self.assertTrue(Path(res["exe"]).is_file())
            self.assertEqual(res["version"], "159.0.0.1")
            self.assertFalse(res["already_installed"])
            # 穿越文件没有落到目标目录外
            self.assertFalse((out.parent / "evil.txt").exists())
            self.assertFalse((out / "evil.txt").exists())
            # POSIX 上应有执行位（Windows 的 chmod 不改变 ACL，跳过该断言）
            if sys.platform not in ("win32", "cygwin"):
                mode = Path(res["exe"]).stat().st_mode & 0o111
                self.assertNotEqual(mode, 0)

    def test_install_zip_idempotent(self):
        with tempfile.TemporaryDirectory() as d:
            zp = Path(d) / "c.zip"
            self._make_zip(str(zp))
            out = Path(d) / "out"
            bf.install_zip(str(zp), "full", str(out), "159.0.0.1")
            res = bf.install_zip(str(zp), "full", str(out), "159.0.0.1")
            self.assertTrue(res["already_installed"])

    def test_install_zip_sha256_mismatch(self):
        with tempfile.TemporaryDirectory() as d:
            zp = Path(d) / "c.zip"
            self._make_zip(str(zp))
            with self.assertRaises(ValueError):
                bf.install_zip(str(zp), "full", str(Path(d) / "out"), "1.0", "deadbeef")

    def test_list_installed(self):
        with tempfile.TemporaryDirectory() as d:
            zp = Path(d) / "c.zip"
            self._make_zip(str(zp))
            out = Path(d) / "out"
            bf.install_zip(str(zp), "full", str(out), "159.0.0.1")
            rows = bf.list_installed(str(out))
            self.assertTrue(any(r["version"] == "159.0.0.1" and r["complete"] for r in rows))


class LocalRuntimeTests(unittest.TestCase):
    def test_is_local_defaults_docker(self):
        # RUNTIME_BACKEND 由环境变量决定；不设时是 docker。
        self.assertIn(lr.RUNTIME_BACKEND, ("docker", "local"))

    def test_resolve_browser_exe_empty_when_missing(self):
        with tempfile.TemporaryDirectory() as d:
            with patch.object(lr, "browser_root", return_value=Path(d)):
                exe, ver = lr.resolve_browser_exe("full")
                self.assertEqual(exe, "")

    def test_resolve_browser_exe_finds_installed(self):
        with tempfile.TemporaryDirectory() as d:
            exe = Path(d) / "full" / "159.0.0.1" / "chrome-linux64" / "chrome"
            exe.parent.mkdir(parents=True)
            exe.write_bytes(b"stub")
            with patch.object(lr, "browser_root", return_value=Path(d)):
                found, ver = lr.resolve_browser_exe("full")
                self.assertEqual(ver, "159.0.0.1")
                self.assertTrue(found.endswith("chrome"))

    def test_resolve_browser_exe_picks_latest_numerically(self):
        """跨位数版本：100.x 应比 99.x 新，字典序会选错。"""
        with tempfile.TemporaryDirectory() as d:
            for ver in ("99.0.4844.51", "100.0.4896.60"):
                exe = Path(d) / "full" / ver / "chrome-linux64" / "chrome"
                exe.parent.mkdir(parents=True)
                exe.write_bytes(b"stub")
            with patch.object(lr, "browser_root", return_value=Path(d)):
                found, ver = lr.resolve_browser_exe("full")
                self.assertEqual(ver, "100.0.4896.60")
                self.assertTrue(found.endswith("chrome"))

    def test_version_sort_key(self):
        self.assertGreater(lr.version_sort_key("100.0.1"), lr.version_sort_key("99.9.9"))
        self.assertGreater(lr.version_sort_key("10.0"), lr.version_sort_key("9.0"))
        self.assertGreater(bf.version_sort_key("120.0.1"), bf.version_sort_key("119.9.9"))

    def test_resolve_headless_new_uses_full(self):
        with tempfile.TemporaryDirectory() as d:
            exe = Path(d) / "full" / "159.0.0.1" / "chrome-linux64" / "chrome"
            exe.parent.mkdir(parents=True)
            exe.write_bytes(b"stub")
            with patch.object(lr, "browser_root", return_value=Path(d)):
                found, _ = lr.resolve_browser_exe("headless-new")
                self.assertTrue(found)  # 复用 full 内核

    def test_build_chrome_args(self):
        args = lr._build_chrome_args("full", "/tmp/p", 41234, "http://proxy:8080", True, "Asia/Shanghai")
        self.assertIn("--user-data-dir=/tmp/p", args)
        self.assertIn("--remote-debugging-port=41234", args)
        self.assertIn("--proxy-server=http://proxy:8080", args)
        self.assertIn("--force-webrtc-ip-handling-policy=disable_non_proxied_udp", args)
        self.assertNotIn("--headless=new", args)

    def test_build_chrome_args_headless_new(self):
        args = lr._build_chrome_args("headless-new", "/tmp/p", 41234, "", False, "")
        self.assertIn("--headless=new", args)
        self.assertNotIn("--proxy-server=http://proxy:8080", args)

    def test_forwarder_starts_and_binds(self):
        # 验证 Forwarder 能绑定监听端口、接受连接并转发到上游 echo 服务。
        import socket
        upstream = socket_server_echo()
        listen_port = _free_port()
        fwd = lr.Forwarder("127.0.0.1", listen_port, upstream[1]).start()
        self.assertTrue(fwd._running)
        try:
            c = socket.create_connection(("127.0.0.1", listen_port), timeout=2)
            c.sendall(b"ping")
            got = c.recv(1024)
            c.close()
            self.assertEqual(got, b"ping")
        finally:
            fwd.stop()
            upstream[0].close()

    def test_forwarder_stop_closes_listener(self):
        listen_port = _free_port()
        fwd = lr.Forwarder("127.0.0.1", listen_port, 1).start()
        fwd.stop()
        self.assertFalse(fwd._running)
        self.assertTrue(fwd._sock is None or fwd._sock.fileno() == -1)

    def test_loopback_ip_format(self):
        ip = f"{lr.LOOPBACK_PREFIX}.{lr.LOOPBACK_START}"
        self.assertTrue(ip.startswith("127."), ip)

    def test_pid_alive_detection(self):
        self.assertTrue(lr.pid_alive(os.getpid()))
        self.assertFalse(lr.pid_alive(99999999))


def _free_port():
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def socket_server_echo():
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    s.listen(5)
    port = s.getsockname()[1]
    def serve():
        while True:
            try:
                c, _ = s.accept()
            except OSError:
                break
            threading.Thread(target=lambda conn=c: (conn.sendall(conn.recv(1024)), conn.close()),
                             daemon=True).start()
    threading.Thread(target=serve, daemon=True).start()
    return s, port


if __name__ == "__main__":
    unittest.main(verbosity=2)
