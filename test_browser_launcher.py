"""启动器（chrome / pydoll）契约测试。

`BROWSER_LAUNCHER` 只决定容器内「谁把 chrome 二进制拉起来」：CDP 端口、启动参数、
协议完全一致。本测试盯住三件事——默认行为一字不变、pydoll 选项真的接通、缺依赖不炸。

覆盖五层：
  1. 后端：默认值、归一化、环境变量/label 透传、restore 还原、/instance/new 校验与远端转发
  2. start.sh：默认分支不变、pydoll 分支剔除端口参数（真跑一遍生成逻辑）、缺依赖回退
  3. pydoll_start.py：参数清单过滤/补初始页、不加 --enable-automation、先关连接再等信号、
     看门狗、localhost→IPv4 兼容层（防 ::1 解析导致 pydoll 握手失败）
  4. Dockerfile：两份 browser 镜像都装 python3 + pydoll 并 COPY 启动器，版本与 CI 一致
  5. 前端：新建弹窗下拉、提交字段、模板读写、徽章、i18n 词条

运行：python -m unittest test_browser_launcher -v
"""

import asyncio
import importlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent
DATA_TMP = tempfile.mkdtemp(prefix="cdp-launcher-test-")
os.environ["DATA_DIR"] = DATA_TMP
os.environ.pop("API_KEY", None)
sys.path.insert(0, str(ROOT / "app"))
sys.path.insert(0, str(ROOT))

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


def _read(*parts):
    return (ROOT.joinpath(*parts)).read_text(encoding="utf-8")


# --------------------------------------------------------------- 后端：常量与归一化
class LauncherConstantTests(unittest.TestCase):
    def test_valid_launchers(self):
        self.assertEqual(APPMain.VALID_BROWSER_LAUNCHERS, ("chrome", "pydoll"))
        self.assertEqual(APPMain.DEFAULT_BROWSER_LAUNCHER, "chrome")

    def test_normalize(self):
        norm = APPMain.normalize_browser_launcher
        self.assertEqual(norm("pydoll"), "pydoll")
        self.assertEqual(norm(" PYDOLL "), "pydoll")
        self.assertEqual(norm(""), "chrome")
        self.assertEqual(norm(None), "chrome")
        self.assertEqual(norm("selenium"), "chrome")
        self.assertEqual(norm(123), "chrome")

    def test_label_name(self):
        self.assertEqual(APPMain.BROWSER_LAUNCHER_LABEL, "cdp.browser.launcher")


# --------------------------------------------------------------- 后端：创建实例透传
class StartInstanceLauncherTests(unittest.TestCase):
    def _capture(self, **kwargs):
        captured = {}

        def fake_run(image, **kw):
            captured["image"] = image
            captured["env"] = kw.get("environment")
            captured["labels"] = kw.get("labels")
            c = mock.MagicMock()
            c.id = "cid-launcher"
            c.name = "cdpb-launcher"
            c.status = "created"
            return c

        with mock.patch.object(APPMain, "ensure_image_available"), \
                mock.patch.object(APPMain, "collect_used_ports",
                                  return_value={"debug": set(), "vnc": set(), "novnc": set()}), \
                mock.patch.object(APPMain, "manager_network", return_value=""), \
                mock.patch.object(APPMain.client.containers, "run", side_effect=fake_run):
            info = APPMain.start_browser_instance("sid-launcher-test", **kwargs)
        APPMain.INSTANCES.pop("sid-launcher-test", None)
        return captured, info

    def test_default_is_chrome_everywhere(self):
        captured, info = self._capture(browser_mode="headless")
        self.assertEqual(captured["env"]["BROWSER_LAUNCHER"], "chrome")
        self.assertEqual(captured["labels"][APPMain.BROWSER_LAUNCHER_LABEL], "chrome")
        self.assertEqual(info["browser_launcher"], "chrome")

    def test_pydoll_passed_through(self):
        captured, info = self._capture(browser_mode="headless", browser_launcher="pydoll")
        self.assertEqual(captured["env"]["BROWSER_LAUNCHER"], "pydoll")
        self.assertEqual(captured["labels"][APPMain.BROWSER_LAUNCHER_LABEL], "pydoll")
        self.assertEqual(info["browser_launcher"], "pydoll")

    def test_invalid_launcher_falls_back(self):
        captured, info = self._capture(browser_mode="headless", browser_launcher="nonsense")
        self.assertEqual(captured["env"]["BROWSER_LAUNCHER"], "chrome")
        self.assertEqual(info["browser_launcher"], "chrome")

    def test_existing_env_and_labels_untouched(self):
        """加启动器不能动内核、目录、VNC 档位这些既有字段。"""
        captured, _ = self._capture(
            profile_mode="ephemeral", browser_mode="full", vnc_refresh="fast",
            proxy="http://1.2.3.4:8080", browser_launcher="pydoll",
        )
        env = captured["env"]
        self.assertEqual(env["BROWSER_MODE"], "full")
        self.assertEqual(env["PROFILE_DIR"], "/tmp/cdp-profile")
        self.assertEqual(env["BROWSER_PROXY"], "http://1.2.3.4:8080")
        self.assertEqual(env["VNC_WAIT"], "10")
        self.assertEqual(captured["labels"][APPMain.BROWSER_MODE_LABEL], "full")
        self.assertEqual(captured["labels"][APPMain.VNC_REFRESH_LABEL], "fast")


# --------------------------------------------------------------- 后端：伪装开关
class StealthParseTests(unittest.TestCase):
    def test_parse_accepted_truthy(self):
        parse = APPMain.parse_browser_stealth
        for v in (True, "1", "true", "TRUE", " yes ", "on"):
            self.assertTrue(parse(v), repr(v))

    def test_parse_falsy(self):
        parse = APPMain.parse_browser_stealth
        for v in (False, None, "", "0", "off", "no", 0, "随便"):
            self.assertFalse(parse(v), repr(v))

    def test_label_name(self):
        self.assertEqual(APPMain.BROWSER_STEALTH_LABEL, "cdp.browser.stealth")


class StartInstanceStealthTests(unittest.TestCase):
    """伪装开关：默认关、只在 pydoll 下真的开、chrome 下强制关。"""

    def _capture(self, **kwargs):
        captured = {}

        def fake_run(image, **kw):
            captured["env"] = kw.get("environment")
            captured["labels"] = kw.get("labels")
            c = mock.MagicMock()
            c.id, c.name, c.status = "cid-stealth", "cdpb-stealth", "created"
            return c

        with mock.patch.object(APPMain, "ensure_image_available"), \
                mock.patch.object(APPMain, "collect_used_ports",
                                  return_value={"debug": set(), "vnc": set(), "novnc": set()}), \
                mock.patch.object(APPMain, "manager_network", return_value=""), \
                mock.patch.object(APPMain.client.containers, "run", side_effect=fake_run):
            info = APPMain.start_browser_instance("sid-stealth-test", **kwargs)
        APPMain.INSTANCES.pop("sid-stealth-test", None)
        return captured, info

    def test_default_off(self):
        cap, info = self._capture(browser_mode="headless")
        self.assertEqual(cap["env"]["BROWSER_STEALTH"], "0")
        self.assertEqual(cap["labels"][APPMain.BROWSER_STEALTH_LABEL], "0")
        self.assertFalse(info["browser_stealth"])

    def test_pydoll_with_stealth_on(self):
        cap, info = self._capture(browser_mode="headless", browser_launcher="pydoll",
                                  browser_stealth=True)
        self.assertEqual(cap["env"]["BROWSER_STEALTH"], "1")
        self.assertEqual(cap["labels"][APPMain.BROWSER_STEALTH_LABEL], "1")
        self.assertTrue(info["browser_stealth"])
        # 不能顺手改掉启动器本身
        self.assertEqual(cap["env"]["BROWSER_LAUNCHER"], "pydoll")

    def test_chrome_can_enable_stealth(self):
        """chrome 直接启动路径同样支持伪装：参数由 start.sh 加、偏好由 chrome_stealth.py 写。"""
        cap, info = self._capture(browser_mode="full", browser_launcher="chrome",
                                  browser_stealth=True)
        self.assertEqual(cap["env"]["BROWSER_STEALTH"], "1")
        self.assertEqual(cap["labels"][APPMain.BROWSER_STEALTH_LABEL], "1")
        self.assertTrue(info["browser_stealth"])
        self.assertEqual(cap["env"]["BROWSER_LAUNCHER"], "chrome")

    def test_invalid_launcher_keeps_stealth(self):
        """非法启动器落回 chrome，但伪装开关本身不丢（chrome 已支持）。"""
        cap, info = self._capture(browser_mode="headless", browser_launcher="nonsense",
                                  browser_stealth=True)
        self.assertEqual(cap["env"]["BROWSER_LAUNCHER"], "chrome")
        self.assertEqual(cap["env"]["BROWSER_STEALTH"], "1")
        self.assertTrue(info["browser_stealth"])


# --------------------------------------------------------------- 后端：重启还原
class RestoreLauncherTests(unittest.TestCase):
    def _restore_with(self, labels):
        c = mock.MagicMock()
        c.labels = labels
        c.id = "cid-restore"
        c.name = "cdpb-restore"
        c.status = "running"
        c.attrs = {"NetworkSettings": {"Ports": {}}}
        ports = {"debug_port": 9222, "vnc_port": 5900, "novnc_port": 6080}
        with mock.patch.object(APPMain.client.containers, "list", return_value=[c]), \
                mock.patch.object(APPMain, "parse_ports", return_value=ports), \
                mock.patch.object(APPMain, "container_created_at", return_value=1.0), \
                mock.patch.object(APPMain, "get_global_vnc_refresh", return_value="standard"):
            APPMain.restore_instances()
        item = APPMain.INSTANCES.pop("sid-restore", None)
        return item

    def test_restores_pydoll_from_label(self):
        item = self._restore_with({
            "cdp.sid": "sid-restore",
            APPMain.BROWSER_MODE_LABEL: "full",
            APPMain.BROWSER_LAUNCHER_LABEL: "pydoll",
        })
        self.assertEqual(item["browser_launcher"], "pydoll")

    def test_old_container_without_label_defaults_to_chrome(self):
        item = self._restore_with({"cdp.sid": "sid-restore", APPMain.BROWSER_MODE_LABEL: "full"})
        self.assertEqual(item["browser_launcher"], "chrome")

    def test_restores_stealth_from_label(self):
        item = self._restore_with({
            "cdp.sid": "sid-restore",
            APPMain.BROWSER_MODE_LABEL: "headless",
            APPMain.BROWSER_LAUNCHER_LABEL: "pydoll",
            APPMain.BROWSER_STEALTH_LABEL: "1",
        })
        self.assertTrue(item["browser_stealth"])

    def test_old_container_stealth_is_off(self):
        item = self._restore_with({
            "cdp.sid": "sid-restore",
            APPMain.BROWSER_MODE_LABEL: "headless",
            APPMain.BROWSER_LAUNCHER_LABEL: "pydoll",
        })
        self.assertFalse(item["browser_stealth"])

    def test_stealth_label_honored_on_chrome(self):
        """chrome 直接启动的实例也能开着伪装，重启后必须按 label 还原。"""
        item = self._restore_with({
            "cdp.sid": "sid-restore",
            APPMain.BROWSER_MODE_LABEL: "full",
            APPMain.BROWSER_LAUNCHER_LABEL: "chrome",
            APPMain.BROWSER_STEALTH_LABEL: "1",
        })
        self.assertTrue(item["browser_stealth"])


# --------------------------------------------------------------- 后端：/instance/new
@unittest.skipUnless(TestClient is not None, "需要安装 fastapi / httpx")
class NewInstanceApiTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(APPMain.app)

    def test_rejects_unknown_launcher(self):
        r = self.client.post("/instance/new", json={"browser_launcher": "selenium"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("browser_launcher", r.text)

    def _post_and_capture(self, payload):
        captured = {}

        def fake_start(*args, **kwargs):
            captured["args"] = args
            captured["kwargs"] = kwargs
            return {"sid": "sid-api", "debug_port": 9222, "browser_mode": "headless",
                    "browser_launcher": "pydoll", "cdp_ready": False}

        with mock.patch.object(APPMain, "start_browser_instance", side_effect=fake_start):
            r = self.client.post("/instance/new", json=payload)
        return r, captured

    def test_default_launcher_is_chrome(self):
        r, captured = self._post_and_capture({"browser_mode": "headless"})
        self.assertEqual(r.status_code, 200, r.text)
        # 位置参数顺序：(sid, profile_mode, profile_name, browser_mode, vnc_refresh, proxy, launcher)
        self.assertEqual(captured["args"][6], "chrome")

    def test_pydoll_launcher_passed_positionally(self):
        r, captured = self._post_and_capture(
            {"browser_mode": "headless", "browser_launcher": "pydoll"}
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(captured["args"][6], "pydoll")

    def test_remote_forwards_launcher(self):
        sent = {}

        def fake_remote(host, path, method="GET", payload=None, timeout=30.0):
            sent["payload"] = payload
            return 200, b'{"sid": "remote-sid"}', "application/json"

        host = {"id": "h1", "name": "H1", "base": "http://10.0.0.9:8000", "key": ""}
        with mock.patch.object(APPMain, "get_remote", return_value=host), \
                mock.patch.object(APPMain, "remote_request", side_effect=fake_remote), \
                mock.patch.object(APPMain, "remote_view", return_value={"sid": "remote-sid"}):
            r = self.client.post(
                "/instance/new", json={"host": "h1", "browser_launcher": "pydoll"}
            )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(sent["payload"]["browser_launcher"], "pydoll")

    def test_accepts_stealth_on_chrome(self):
        """chrome 直接启动也能开伪装（start.sh 落地），不再 400。"""
        r, captured = self._post_and_capture(
            {"browser_mode": "full", "browser_launcher": "chrome", "browser_stealth": True}
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(captured["kwargs"]["browser_stealth"])
        self.assertEqual(captured["args"][6], "chrome")

    def test_stealth_passed_as_keyword(self):
        r, captured = self._post_and_capture(
            {"browser_mode": "headless", "browser_launcher": "pydoll", "browser_stealth": True}
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(captured["args"][6], "pydoll", "启动器仍是第 7 个位置参数")
        self.assertIn("browser_stealth", captured["kwargs"], "伪装按关键字传，不动既有位置参数")
        self.assertTrue(captured["kwargs"]["browser_stealth"])

    def test_stealth_defaults_off(self):
        r, captured = self._post_and_capture({"browser_mode": "headless", "browser_launcher": "pydoll"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(captured["kwargs"]["browser_stealth"])

    def test_remote_forwards_stealth(self):
        sent = {}

        def fake_remote(host, path, method="GET", payload=None, timeout=30.0):
            sent["payload"] = payload
            return 200, b'{"sid": "remote-sid"}', "application/json"

        host = {"id": "h1", "name": "H1", "base": "http://10.0.0.9:8000", "key": ""}
        with mock.patch.object(APPMain, "get_remote", return_value=host), \
                mock.patch.object(APPMain, "remote_request", side_effect=fake_remote), \
                mock.patch.object(APPMain, "remote_view", return_value={"sid": "remote-sid"}):
            r = self.client.post(
                "/instance/new",
                json={"host": "h1", "browser_launcher": "pydoll", "browser_stealth": True},
            )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(sent["payload"]["browser_stealth"], "远端转发要把伪装开关一起带过去")


# --------------------------------------------------------------- 后端：时区一致化
class TimezoneTests(unittest.TestCase):
    """启动层 TZ：白名单归一化、环境变量/label 下发、重启还原。"""

    def test_normalize_valid(self):
        norm = APPMain.normalize_timezone
        for tz in ("Asia/Shanghai", "UTC", "Etc/GMT+8", "America/Argentina/Buenos_Aires"):
            self.assertEqual(norm(tz), tz)
        self.assertEqual(norm("  Asia/Tokyo  "), "Asia/Tokyo")

    def test_normalize_rejects_unsafe(self):
        norm = APPMain.normalize_timezone
        for bad in ("", None, "../etc/passwd", "/etc/passwd", "Asia//Shanghai",
                    "Asia/Shang hai", "Asia/Shang\nhai", "a" * 49, "Asia/Shanghai;ls",
                    "Asia/Shanghai\x00", "$(id)"):
            self.assertEqual(norm(bad), "", repr(bad))

    def _capture(self, **kwargs):
        captured = {}

        def fake_run(image, **kw):
            captured["env"] = kw.get("environment")
            captured["labels"] = kw.get("labels")
            c = mock.MagicMock()
            c.id, c.name, c.status = "cid-tz", "cdpb-tz", "created"
            return c

        with mock.patch.object(APPMain, "ensure_image_available"), \
                mock.patch.object(APPMain, "collect_used_ports",
                                  return_value={"debug": set(), "vnc": set(), "novnc": set()}), \
                mock.patch.object(APPMain, "manager_network", return_value=""), \
                mock.patch.object(APPMain.client.containers, "run", side_effect=fake_run):
            info = APPMain.start_browser_instance("sid-tz-test", **kwargs)
        APPMain.INSTANCES.pop("sid-tz-test", None)
        return captured, info

    def test_timezone_injected_env_label_info(self):
        captured, info = self._capture(browser_mode="headless", timezone="Asia/Shanghai")
        self.assertEqual(captured["env"]["TZ"], "Asia/Shanghai")
        self.assertEqual(captured["labels"][APPMain.BROWSER_TIMEZONE_LABEL], "Asia/Shanghai")
        self.assertEqual(info["timezone"], "Asia/Shanghai")

    def test_timezone_default_omits_env(self):
        captured, info = self._capture(browser_mode="headless")
        self.assertNotIn("TZ", captured["env"], "留空时不注入 TZ，沿用容器默认（UTC）")
        self.assertEqual(captured["labels"][APPMain.BROWSER_TIMEZONE_LABEL], "")
        self.assertEqual(info["timezone"], "")

    def test_timezone_invalid_dropped(self):
        captured, info = self._capture(browser_mode="headless", timezone="../bad")
        self.assertNotIn("TZ", captured["env"])
        self.assertEqual(info["timezone"], "")

    def _restore_with(self, labels):
        c = mock.MagicMock()
        c.labels = labels
        c.id, c.name, c.status = "cid-restore-tz", "cdpb-restore-tz", "running"
        c.attrs = {"NetworkSettings": {"Ports": {}}}
        ports = {"debug_port": 9222, "vnc_port": 5900, "novnc_port": 6080}
        with mock.patch.object(APPMain.client.containers, "list", return_value=[c]), \
                mock.patch.object(APPMain, "parse_ports", return_value=ports), \
                mock.patch.object(APPMain, "container_created_at", return_value=1.0), \
                mock.patch.object(APPMain, "get_global_vnc_refresh", return_value="standard"):
            APPMain.restore_instances()
        return APPMain.INSTANCES.pop("sid-restore", None)

    def test_restores_timezone_from_label(self):
        item = self._restore_with({
            "cdp.sid": "sid-restore",
            APPMain.BROWSER_MODE_LABEL: "headless",
            APPMain.BROWSER_TIMEZONE_LABEL: "Europe/Berlin",
        })
        self.assertEqual(item["timezone"], "Europe/Berlin")

    def test_old_container_timezone_empty(self):
        item = self._restore_with({"cdp.sid": "sid-restore", APPMain.BROWSER_MODE_LABEL: "full"})
        self.assertEqual(item["timezone"], "")

    def test_new_instance_api_forwards_timezone(self):
        captured = {}

        def fake_start(*args, **kwargs):
            captured["kwargs"] = kwargs
            return {"sid": "sid-tz-api", "debug_port": 9222, "browser_mode": "headless",
                    "cdp_ready": False, "timezone": kwargs.get("timezone", "")}

        client = TestClient(APPMain.app)
        with mock.patch.object(APPMain, "start_browser_instance", side_effect=fake_start):
            r = client.post("/instance/new", json={
                "browser_mode": "headless", "timezone": "Asia/Shanghai"})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(captured["kwargs"]["timezone"], "Asia/Shanghai")
            # 非法时区不报错，静默落回「跟随容器默认」
            r = client.post("/instance/new", json={
                "browser_mode": "headless", "timezone": "/etc/passwd"})
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(captured["kwargs"]["timezone"], "")

    def test_remote_forwards_timezone(self):
        sent = {}

        def fake_remote(host, path, method="GET", payload=None, timeout=30.0):
            sent["payload"] = payload
            return 200, b'{"sid": "remote-sid"}', "application/json"

        host = {"id": "h1", "name": "H1", "base": "http://10.0.0.9:8000", "key": ""}
        client = TestClient(APPMain.app)
        with mock.patch.object(APPMain, "get_remote", return_value=host), \
                mock.patch.object(APPMain, "remote_request", side_effect=fake_remote), \
                mock.patch.object(APPMain, "remote_view", return_value={"sid": "remote-sid"}):
            r = client.post("/instance/new", json={"host": "h1", "timezone": "Asia/Tokyo"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(sent["payload"]["timezone"], "Asia/Tokyo")

    def test_start_sh_validates_timezone_against_zoneinfo(self):
        src = _read("start.sh")
        self.assertIn("/usr/share/zoneinfo/$TZ", src)
        self.assertIn("export TZ", src)

    def test_browser_dockerfiles_install_tzdata(self):
        for name in ("Dockerfile.browser", "Dockerfile.browser-headless"):
            self.assertIn("tzdata", _read(name), name + " 需要 tzdata 才能识别 TZ")


# --------------------------------------------------------------- start.sh
class StartScriptLauncherTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.src = _read("start.sh")

    def test_default_launcher_is_chrome(self):
        self.assertIn('BROWSER_LAUNCHER="${BROWSER_LAUNCHER:-chrome}"', self.src)

    def test_chrome_branch_kept_verbatim(self):
        """默认分支必须还是原来那一行：参数数组 + about:blank，一个字都不改。"""
        self.assertIn('"$CHROME_BIN" "${CHROME_ARGS[@]}" about:blank &', self.src)

    def test_pydoll_branch_wiring(self):
        self.assertIn('/tmp/pydoll_chrome_args.txt', self.src)
        self.assertIn('PYDOLL_SCRIPT=/app/pydoll_start.py', self.src)
        self.assertIn('export PYDOLL_PORT="$CDP_LISTEN_PORT"', self.src)
        self.assertIn('python3 "$PYDOLL_SCRIPT" &', self.src)

    def test_missing_deps_fall_back_to_chrome(self):
        # 三条回退分支：无 python3 / 无启动器脚本 / 装不上 pydoll，都要告警并回退。
        # 按具体文案断言而不是数「WARN:」个数——后来加的其它告警（如伪装开关
        # 只对 pydoll 生效）不该让这条测试变红。
        self.assertIn("但镜像内没有 python3，回退为 chrome 直接启动", self.src)
        self.assertIn("找不到 $PYDOLL_SCRIPT，回退为 chrome 直接启动", self.src)
        self.assertIn("无法 import pydoll（镜像未装 pydoll-python），回退为 chrome 直接启动", self.src)
        self.assertEqual(self.src.count("回退为 chrome 直接启动"), 3)
        self.assertGreaterEqual(self.src.count('echo "WARN:'), 3)
        self.assertIn("command -v python3", self.src)
        self.assertIn("import pydoll.browser.chromium", self.src)

    def test_cleanup_kills_launcher(self):
        self.assertIn('pkill -f "pydoll_start.py"', self.src)

    def test_stealth_applies_to_both_launchers(self):
        """伪装对两种启动器都生效，落地方式按启动器分流。"""
        self.assertIn('BROWSER_STEALTH="${BROWSER_STEALTH:-0}"', self.src)
        # 不再有「只对 pydoll 生效」的降级告警
        self.assertNotIn("只对 pydoll 启动器生效", self.src)
        # pydoll：开关 + 语言传给启动器脚本
        idx_pydoll = self.src.index('if [ "$BROWSER_LAUNCHER" = "pydoll" ]; then\n    # pydoll 自己注入')
        idx_stealth = self.src.index("export PYDOLL_STEALTH=1")
        self.assertGreater(idx_stealth, idx_pydoll, "PYDOLL_STEALTH 必须在 pydoll 分支内")
        # chrome：WebRTC 参数 + 偏好写入脚本
        self.assertIn("--force-webrtc-ip-handling-policy=disable_non_proxied_udp", self.src)
        self.assertIn('STEALTH_SCRIPT="${STEALTH_SCRIPT:-/app/chrome_stealth.py}"', self.src)
        self.assertIn('python3 "$STEALTH_SCRIPT" "$PROFILE_DIR"', self.src)

    @unittest.skipUnless(shutil.which("bash"), "需要 bash 才能实测伪装开关分支")
    def test_stealth_env_parsing(self):
        """真跑 start.sh 的伪装开关归一化：不会再按启动器把开关压成 0。"""
        src = self.src.replace("\r\n", "\n")
        start = src.index('BROWSER_STEALTH="${BROWSER_STEALTH:-0}"')
        end = src.index("# 启动自检：直接打到 stdout")
        block = src[start:end]

        def run(launcher, stealth):
            script = (
                "#!/bin/bash\n"
                'BROWSER_LAUNCHER="%s"\n'
                'BROWSER_STEALTH="%s"\n' % (launcher, stealth)
                + block + "\n"
                'printf "RESULT=%s\\n" "$BROWSER_STEALTH"\n'
            )
            return subprocess.run(["bash", "-c", script], capture_output=True,
                                  text=True, timeout=20)

        for launcher in ("pydoll", "chrome"):
            p = run(launcher, "1")
            self.assertIn("RESULT=1", p.stdout, launcher)
            self.assertNotIn("WARN:", p.stderr, launcher)
            for truthy in ("true", "on", "yes"):
                self.assertIn("RESULT=1", run(launcher, truthy).stdout, (launcher, truthy))
            for falsy in ("", "0", "off", "随便"):
                self.assertIn("RESULT=0", run(launcher, falsy).stdout, (launcher, falsy))

    def test_socat_forward_and_wait_kept(self):
        self.assertIn('socat TCP-LISTEN:"$CDP_PUBLIC_PORT"', self.src)
        self.assertIn("wait -n", self.src)

    @unittest.skipUnless(shutil.which("bash"), "需要 bash 才能真跑 start.sh 启动器分支")
    def test_full_launcher_branch_with_mocks(self):
        """真跑从脚本开头到启动浏览器为止的完整分支，mock 掉外部命令。

        只做源码断言证明不了「选 pydoll 后真的调了 python3、参数文件真的写对了、
        缺依赖真的回退了」。这里把 start.sh 截到 socat 之前，注入假的
        python3 / chrome / socat / ldd / pkill，观察每一步的实际行为。
        """
        import subprocess

        tmp = Path(tempfile.mkdtemp(prefix="cdp-launch-harness-"))
        bindir = tmp / "bin"
        appdir = tmp / "app"
        bindir.mkdir()
        appdir.mkdir()

        # mock python3：-c（依赖自检）可单独配成失败；正常调用记录环境
        (bindir / "python3").write_text(
            "#!/bin/bash\n"
            "case \"$1\" in\n"
            "  -c) if [ \"$PYDOLL_MOCK_IMPORT_FAIL\" = \"1\" ]; then exit 1; fi; exit 0 ;;  \n"
            "esac\n"
            "{\n"
            "  echo \"BIN=$PYDOLL_BIN\"\n"
            "  echo \"PORT=$PYDOLL_PORT\"\n"
            "  echo \"STEALTH=${PYDOLL_STEALTH:-}\"\n"
            "  echo \"CALL=$*\"\n"
            "} > \"$PYDOLL_MOCK_REC\"\n",
            encoding="utf-8",
        )
        for name, body in (
            ("socat", "exit 0\n"),
            ("ldd", "exit 0\n"),
        ):
            f = bindir / name
            f.write_text("#!/bin/bash\n" + body, encoding="utf-8")
            f.chmod(0o755)
        (bindir / "python3").chmod(0o755)

        fake_chrome = tmp / "fake-chrome"
        fake_chrome.write_text("#!/bin/bash\necho \"CHROME-LAUNCHED $*\"\n", encoding="utf-8")
        fake_chrome.chmod(0o755)

        launcher = appdir / "pydoll_start.py"
        launcher.write_text("# mock launcher\n", encoding="utf-8")

        # chrome 直接启动路径的偏好写入脚本：mock python3 只记录调用，不真执行它，
        # 所以这里只要有个存在的文件即可（start.sh 会先判 -f）。
        stealth_script = appdir / "chrome_stealth.py"
        stealth_script.write_text("# mock stealth writer\n", encoding="utf-8")

        src = self.src.replace("\r\n", "\n")
        end = src.index("# 5) CDP 端口转发")
        code = src[:end]
        code = code.replace(
            "CHROME_BIN=/usr/bin/chrome-headless-shell",
            'CHROME_BIN="%s"' % fake_chrome.as_posix(),
        )
        code = code.replace(
            "PYDOLL_SCRIPT=/app/pydoll_start.py",
            'PYDOLL_SCRIPT="%s"' % launcher.as_posix(),
        )
        # cleanup 里的 pkill 绝不能真跑（会误杀宿主机进程）
        code = code.replace("pkill -f", "mock_pkill -f")
        code = "mock_pkill() { :; }\n" + code
        harness = tmp / "harness.sh"
        harness.write_text("#!/bin/bash\n" + code, encoding="utf-8")

        env_base = dict(os.environ)
        env_base["PATH"] = bindir.as_posix() + os.pathsep + env_base.get("PATH", "")
        env_base.update({
            "BROWSER_MODE": "headless",
            "PROFILE_DIR": str(tmp / "profile"),
            "PYDOLL_MOCK_REC": str(tmp / "called.txt"),
            "STEALTH_SCRIPT": stealth_script.as_posix(),
        })

        def run(extra=None, remove_launcher=False):
            rec = tmp / "called.txt"
            if rec.exists():
                rec.unlink()
            env = dict(env_base)
            env.update(extra or {})
            if remove_launcher:
                launcher.rename(launcher.with_suffix(".py.bak"))
            try:
                p = subprocess.run(
                    ["bash", harness.as_posix()], env=env,
                    capture_output=True, text=True, timeout=30,
                )
            finally:
                if remove_launcher and launcher.with_suffix(".py.bak").exists():
                    launcher.with_suffix(".py.bak").rename(launcher)
            return p.stdout + p.stderr, (rec.read_text() if rec.exists() else "")

        # 1) pydoll 正常路径
        out, rec = run({"BROWSER_LAUNCHER": "pydoll", "PYDOLL_MOCK_IMPORT_FAIL": "0"})
        self.assertIn("launcher=pydoll", out)
        self.assertIn("pydoll launch:", out)
        self.assertNotIn("CHROME-LAUNCHED", out, "pydoll 路径不应再直接启动 chrome")
        self.assertIn("PORT=9223", rec)
        self.assertIn(launcher.as_posix(), rec)
        args_file = Path("/tmp/pydoll_chrome_args.txt")
        if not args_file.exists():
            args_file = Path(tempfile.gettempdir()) / "pydoll_chrome_args.txt"
        lines = args_file.read_text(encoding="utf-8").splitlines()
        self.assertFalse([x for x in lines if x.startswith("--remote-debugging-port=")])
        self.assertIn("--user-data-dir=" + str(tmp / "profile"), lines)

        # 2) 缺启动器脚本 → 回退
        out, rec = run({"BROWSER_LAUNCHER": "pydoll"}, remove_launcher=True)
        self.assertIn("回退为 chrome 直接启动", out)
        self.assertIn("launcher=chrome", out)
        self.assertIn("CHROME-LAUNCHED", out)
        self.assertEqual(rec, "", "回退后不应调用 python3")

        # 3) import pydoll 失败 → 回退
        out, rec = run({"BROWSER_LAUNCHER": "pydoll", "PYDOLL_MOCK_IMPORT_FAIL": "1"})
        self.assertIn("无法 import pydoll", out)
        self.assertIn("launcher=chrome", out)
        self.assertIn("CHROME-LAUNCHED", out)
        self.assertEqual(rec, "")

        # 4) 不设启动器 → 默认 chrome，原样带全部参数与 about:blank
        out, rec = run()
        self.assertIn("launcher=chrome", out)
        self.assertIn("--remote-debugging-port=9223", out)
        self.assertIn("about:blank", out)
        self.assertEqual(rec, "")

        # 5) pydoll + 伪装 → PYDOLL_STEALTH 真的传到启动器进程
        out, rec = run({"BROWSER_LAUNCHER": "pydoll", "BROWSER_STEALTH": "1"})
        self.assertIn("stealth=1", out)
        self.assertIn("pydoll stealth: webrtc=disable_non_proxied_udp", out)
        self.assertIn("STEALTH=1", rec)

        # 6) pydoll 不勾伪装 → 不传这个变量，行为与之前完全一致
        out, rec = run({"BROWSER_LAUNCHER": "pydoll"})
        self.assertIn("stealth=0", out)
        self.assertNotIn("pydoll stealth:", out)
        self.assertIn("STEALTH=\n", rec + "\n")

        # 7) chrome + 伪装 → 真的加 WebRTC 参数，并真的调偏好写入脚本
        out, rec = run({"BROWSER_LAUNCHER": "chrome", "BROWSER_STEALTH": "1"})
        self.assertIn("stealth=1", out)
        self.assertIn("browser stealth: webrtc=disable_non_proxied_udp", out)
        self.assertIn("CHROME-LAUNCHED", out)
        self.assertIn("--force-webrtc-ip-handling-policy=disable_non_proxied_udp", out,
                      "chrome 命令行必须带上 WebRTC 防泄漏参数")
        self.assertIn(stealth_script.as_posix(), rec, "必须调用偏好写入脚本")
        self.assertIn(str(tmp / "profile"), rec, "偏好写入脚本要收到 PROFILE_DIR")
        self.assertNotIn("PYDOLL_STEALTH", rec, "chrome 路径不该设 pydoll 的变量")

        # 8) chrome 不勾伪装 → 参数与调用都不出现，行为与历史完全一致
        out, rec = run({"BROWSER_LAUNCHER": "chrome"})
        self.assertIn("stealth=0", out)
        self.assertNotIn("force-webrtc-ip-handling-policy", out)
        self.assertNotIn("browser stealth:", out)
        self.assertIn("CHROME-LAUNCHED", out)
        self.assertEqual(rec, "", "没勾伪装就不该调 python3")
        # pydoll 分支也不该被这段影响
        out, rec = run({"BROWSER_LAUNCHER": "pydoll", "BROWSER_STEALTH": "1"})
        self.assertNotIn(stealth_script.as_posix(), rec,
                         "pydoll 路径的偏好由 pydoll 自己写，不调 chrome 那个脚本")

    @unittest.skipUnless(shutil.which("bash"), "需要 bash 才能实测参数清单生成")
    def test_arg_file_excludes_debug_port(self):
        """把 start.sh 里真实的 CHROME_ARGS 定义和写文件循环原样跑一遍。"""
        src = self.src
        arr_start = src.index("CHROME_ARGS=(")
        arr_end = src.index("\n)\n", arr_start) + 3
        gen_start = src.index(": > /tmp/pydoll_chrome_args.txt")
        gen_end = src.index("done", gen_start) + len("done")

        out = Path(tempfile.mkdtemp(prefix="cdp-args-")) / "args.txt"
        block = src[arr_start:arr_end]
        gen = src[gen_start:gen_end].replace("/tmp/pydoll_chrome_args.txt", out.as_posix())
        script = (
            "#!/bin/bash\n"
            "set -e\n"
            "CDP_LISTEN_PORT=9223\n"
            "PROFILE_DIR=/cdp-profile\n"
            + block + "\n" + gen + "\n"
        )
        subprocess.run(["bash", "-c", script], check=True, capture_output=True, text=True)
        lines = [ln for ln in out.read_text(encoding="utf-8").splitlines() if ln]

        self.assertFalse([ln for ln in lines if ln.startswith("--remote-debugging-port=")],
                         "pydoll 会自己注入调试端口，清单里不能再留一份")
        self.assertIn("--user-data-dir=/cdp-profile", lines)
        self.assertIn("--remote-allow-origins=*", lines, "单引号应被 bash 剥掉")
        self.assertIn("--disable-blink-features=AutomationControlled", lines)
        self.assertGreaterEqual(len(lines), 15)


# --------------------------------------------------------------- pydoll_start.py
class LauncherProcessTests(unittest.TestCase):
    """pydoll_start.py 的可执行逻辑（不启动真实浏览器）。"""

    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp(prefix="cdp-pydoll-"))

    def _load(self, args_path, port=9223):
        os.environ["PYDOLL_ARGS_FILE"] = str(args_path)
        os.environ["PYDOLL_PORT"] = str(port)
        os.environ["PYDOLL_PROBE_INTERVAL"] = "0.1"
        os.environ["PYDOLL_PROBE_MAX_MISS"] = "2"
        os.environ["PYDOLL_PROBE_TIMEOUT"] = "1"
        self.assertNotIn("pydoll", sys.modules, "测试环境不应安装 pydoll，否则测不到懒加载")
        if "pydoll_start" in sys.modules:
            return importlib.reload(sys.modules["pydoll_start"])
        import pydoll_start
        return pydoll_start

    def test_import_works_without_pydoll_installed(self):
        """pydoll 必须在 run() 内才 import，否则容器里换启动器会先炸在导入阶段。"""
        mod = self._load(self.tmpdir / "missing.txt")
        self.assertTrue(callable(mod.read_args))
        src = _read("pydoll_start.py")
        self.assertIn("    from pydoll.browser.chromium import Chrome", src)
        self.assertNotIn("\nfrom pydoll", src)

    def test_read_args_filters_and_appends_blank(self):
        f = self.tmpdir / "args.txt"
        f.write_text(
            "--user-data-dir=/cdp-profile\n"
            "--remote-debugging-port=9223\n"
            "--no-sandbox\n"
            "--no-first-run\n"
            "--no-default-browser-check\n"
            "\n"
            "--disable-gpu\n",
            encoding="utf-8",
        )
        mod = self._load(f)
        args = mod.read_args()
        self.assertNotIn("--remote-debugging-port=9223", args)
        # pydoll 会自己补这两个；留着会被它的 add_argument 判成致命错误（实测踩过）
        self.assertNotIn("--no-first-run", args)
        self.assertNotIn("--no-default-browser-check", args)
        self.assertEqual(args[-1], "about:blank", "没有起始页会打开 newtab，与直接启动不一致")
        self.assertIn("--user-data-dir=/cdp-profile", args)
        self.assertNotIn("", args)
        # 多次调用不得重复追加 about:blank
        self.assertEqual(mod.read_args().count("about:blank"), 1)

    def test_read_args_missing_file_is_safe(self):
        mod = self._load(self.tmpdir / "nope.txt")
        self.assertEqual(mod.read_args(), ["about:blank"])

    def test_stealth_env_parsing(self):
        """PYDOLL_STEALTH 归一化：默认关，1/true/on 开，其余关。"""
        args = self.tmpdir / "missing.txt"
        orig = os.environ.pop("PYDOLL_STEALTH", None)
        try:
            mod = self._load(args)
            self.assertFalse(mod.STEALTH, "不设变量默认关")
            for val, expect in (("1", True), ("true", True), ("ON", True),
                                ("0", False), ("false", False), ("", False), ("x", False)):
                os.environ["PYDOLL_STEALTH"] = val
                self.assertEqual(self._load(args).STEALTH, expect, repr(val))
        finally:
            os.environ.pop("PYDOLL_STEALTH", None)
            if orig is not None:
                os.environ["PYDOLL_STEALTH"] = orig
            self._load(args)

    def test_stealth_prefs_avoid_whole_profile_block(self):
        """伪装偏好只能写叶子型顶层键。

        pydoll 落盘是 ``preferences.update()``（顶层浅合并），写 ``profile`` 会把持久
        目录里密码管理、内容设置等整块抹掉。这条测试钉住这个边界，防止后人「顺手」加。
        """
        mod = self._load(self.tmpdir / "missing.txt")
        self.assertNotIn("profile", mod.STEALTH_PREFERENCES)
        self.assertNotIn("intl", mod.STEALTH_PREFERENCES,
                         "语言统一走 set_accept_languages，别在偏好里再写一份")
        self.assertEqual(mod.STEALTH_PREFERENCES["webrtc"]["ip_handling_policy"],
                         mod.WEBRTC_POLICY)
        self.assertIs(mod.STEALTH_PREFERENCES["enable_do_not_track"], True)

    def test_no_automation_or_runtime_flags(self):
        """注释里提到这些参数没关系，但**可执行代码**里不许出现。"""
        import ast

        tree = ast.parse(_read("pydoll_start.py"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef)):
                body = node.body
                if body and isinstance(body[0], ast.Expr) and \
                        isinstance(getattr(body[0], "value", None), ast.Constant) and \
                        isinstance(body[0].value.value, str):
                    body.pop(0)  # 去掉 docstring，只留可执行代码
        code = ast.unparse(tree)
        for bad in ("--enable-automation", "--remote-debugging-pipe", "Runtime.enable",
                    "Runtime.evaluate"):
            self.assertNotIn(bad, code, bad + " 会重新引入自动化特征")
        # 参数来源 start.sh 里也不能有
        self.assertNotIn("--enable-automation", _read("start.sh"))

    def test_closes_connection_before_waiting(self):
        """先 close() 让出页面端点，再等信号；反过来 manager 的 DevTools 会连不上。"""
        src = _read("pydoll_start.py")
        self.assertLess(src.index("await browser.close()"),
                        src.index("await stop.wait()"))

    def test_localhost_ipv4_filter_applied_before_pydoll_import(self):
        """兼容层必须在 pydoll 建立 CDP 连接前装好（源码顺序断言）。"""
        src = _read("pydoll_start.py")
        self.assertLess(src.index("force_localhost_ipv4()\n"),
                        src.index("from pydoll.browser.chromium import Chrome"))

    def test_force_localhost_ipv4_filters_only_localhost_v6(self):
        """localhost 去掉 IPv6、其他主机不动、纯 IPv6 主机兜底、重复调用幂等。"""
        import socket

        mod = self._load(self.tmpdir / "missing.txt")
        orig = socket.getaddrinfo
        try:
            def fake(host, port, *a, **kw):
                if host == "localhost":
                    return [
                        (socket.AF_INET6, 1, 6, "", ("::1", port, 0, 0)),
                        (socket.AF_INET, 1, 6, "", ("127.0.0.1", port)),
                    ]
                if host == "v6only":
                    return [(socket.AF_INET6, 1, 6, "", ("::1", port, 0, 0))]
                return [(socket.AF_INET, 1, 6, "", ("93.184.216.34", port))]

            socket.getaddrinfo = fake
            mod.force_localhost_ipv4()

            r = socket.getaddrinfo("localhost", 9223)
            self.assertEqual(len(r), 1)
            self.assertEqual(r[0][0], socket.AF_INET, "localhost 必须只剩 IPv4")
            self.assertEqual(r[0][4][0], "127.0.0.1")

            r2 = socket.getaddrinfo("example.com", 80)
            self.assertEqual(r2[0][0], socket.AF_INET, "其他主机不受影响")

            r3 = socket.getaddrinfo("v6only", 443)
            self.assertEqual(r3[0][0], socket.AF_INET6, "只有 IPv6 时应兜底保留")

            # 幂等：重复安装不叠加，也不改变结果
            mod.force_localhost_ipv4()
            mod.force_localhost_ipv4()
            self.assertEqual(len(socket.getaddrinfo("localhost", 9223)), 1)
        finally:
            socket.getaddrinfo = orig

    def test_watchdog_marks_dead_after_repeated_failures(self):
        class H(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                body = b'{"Browser": "Chrome/158"}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        srv = HTTPServer(("127.0.0.1", 0), H)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            mod = self._load(self.tmpdir / "missing.txt", port=port)
            self.assertTrue(asyncio.run(mod._probe_once()), "端点活着时应探测成功")
            srv.shutdown()
            self.assertFalse(asyncio.run(mod._probe_once()), "端点停了应探测失败")

            async def scenario():
                stop, dead = asyncio.Event(), asyncio.Event()
                await asyncio.wait_for(mod.watch_endpoint(stop, dead), timeout=10)
                return dead.is_set(), stop.is_set()

            dead, stop = asyncio.run(scenario())
            self.assertTrue(dead, "连续失败必须标记 dead，让容器重建")
            self.assertTrue(stop, "标记 dead 的同时要放行主流程退出")
        finally:
            srv.server_close()


# --------------------------------------------------------------- chrome_stealth.py
class ChromeStealthWriterTests(unittest.TestCase):
    """chrome 直接启动路径的偏好写入器（不依赖 pydoll，CI 里必跑）。"""

    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp(prefix="cdp-stealth-"))
        sys.path.insert(0, str(ROOT))
        import chrome_stealth as mod
        self.mod = mod
        self.prefs = self.tmpdir / "Default" / "Preferences"

    def _write_existing(self, data):
        self.prefs.parent.mkdir(parents=True, exist_ok=True)
        self.prefs.write_text(json.dumps(data), encoding="utf-8")

    def _read(self):
        return json.loads(self.prefs.read_text(encoding="utf-8"))

    def test_creates_preferences_when_missing(self):
        self.mod.apply(str(self.tmpdir))
        out = self._read()
        self.assertIs(out["enable_do_not_track"], True)
        self.assertEqual(out["webrtc"]["ip_handling_policy"], "disable_non_proxied_udp")
        self.assertEqual(out["intl"]["accept_languages"], "zh-CN,zh")

    def test_deep_merge_keeps_siblings(self):
        """与 pydoll 的顶层浅合并不同，这里必须逐叶子合并，不能冲掉同块兄弟键。"""
        self._write_existing({
            "profile": {"password_manager_enabled": True,
                        "content_settings": {"exceptions": {"https://a.com,*": {"x": 1}}}},
            "intl": {"accept_languages": "en-US,en", "charset_default": "ISO-8859-1"},
            "webrtc": {"multiple_routes_enabled": True},
            "custom_key": 42,
        })
        self.mod.apply(str(self.tmpdir))
        out = self._read()
        self.assertEqual(out["profile"]["content_settings"]["exceptions"],
                         {"https://a.com,*": {"x": 1}})
        self.assertEqual(out["intl"]["charset_default"], "ISO-8859-1", "同块兄弟键必须保留")
        self.assertEqual(out["intl"]["accept_languages"], "zh-CN,zh")
        self.assertEqual(out["webrtc"]["multiple_routes_enabled"], True, "同块兄弟键必须保留")
        self.assertEqual(out["webrtc"]["ip_handling_policy"], "disable_non_proxied_udp")
        self.assertEqual(out["custom_key"], 42)

    def test_language_overridable(self):
        os.environ["BROWSER_STEALTH_LANGUAGES"] = "en-US,en"
        try:
            self.mod.apply(str(self.tmpdir))
            self.assertEqual(self._read()["intl"]["accept_languages"], "en-US,en")
        finally:
            os.environ.pop("BROWSER_STEALTH_LANGUAGES", None)

    def test_broken_json_backed_up_not_lost_silently(self):
        self.prefs.parent.mkdir(parents=True, exist_ok=True)
        self.prefs.write_text("{ 坏掉的 json", encoding="utf-8")
        self.mod.apply(str(self.tmpdir))
        self.assertTrue((self.tmpdir / "Default" / "Preferences.bad").exists(),
                        "坏文件要留现场，不能悄悄覆盖")
        self.assertIs(self._read()["enable_do_not_track"], True)

    def test_idempotent(self):
        self.mod.apply(str(self.tmpdir))
        first = self._read()
        self.mod.apply(str(self.tmpdir))
        self.assertEqual(self._read(), first)

    def test_main_rejects_missing_dir_arg(self):
        argv = sys.argv
        sys.argv = ["chrome_stealth.py"]
        old = os.environ.pop("PROFILE_DIR", None)
        try:
            self.assertEqual(self.mod.main(), 1)
        finally:
            sys.argv = argv
            if old is not None:
                os.environ["PROFILE_DIR"] = old

    def test_main_writes_and_reports(self):
        argv = sys.argv
        sys.argv = ["chrome_stealth.py", str(self.tmpdir)]
        try:
            self.assertEqual(self.mod.main(), 0)
        finally:
            sys.argv = argv
        self.assertIs(self._read()["enable_do_not_track"], True)


# --------------------------------------------------------------- 镜像
class DockerfileLauncherTests(unittest.TestCase):
    FILES = ("Dockerfile.browser", "Dockerfile.browser-headless")

    def test_both_images_install_pydoll(self):
        for name in self.FILES:
            src = _read(name)
            self.assertIn("ARG PYDOLL_VERSION=3.0.1", src, name)
            self.assertIn("python3 python3-pip", src, name)
            self.assertIn('"pydoll-python==${PYDOLL_VERSION}"', src, name)
            self.assertIn('python3 -c "import pydoll.browser.chromium"', src, name)

    def test_import_check_survives_autoremove(self):
        """purge pip + autoremove 可能误删依赖；必须在那之后再 import 一次。

        否则镜像会「构建成功、运行时 ImportError」——这个坑只有真在容器里
        跑才发现，所以把顺序钉死在构建期自检里。
        """
        for name in self.FILES:
            src = _read(name)
            purge = src.index("apt purge -y python3-pip")
            auto = src.index("apt autoremove -y", purge)
            check = src.index('python3 -c "import pydoll.browser.chromium"', auto)
            self.assertLess(purge, auto, name)
            self.assertLess(auto, check, name)

    def test_both_images_copy_launcher(self):
        for name in self.FILES:
            src = _read(name)
            self.assertIn("COPY pydoll_start.py /app/pydoll_start.py", src, name)
            self.assertIn("chmod +x /app/start.sh /app/pydoll_start.py", src, name)
            # chrome 直接启动路径的伪装偏好写入器也要进镜像，否则 stealth 只在 pydoll 下有效
            self.assertIn("COPY chrome_stealth.py /app/chrome_stealth.py", src, name)
            chmod_line = [ln for ln in src.splitlines() if ln.strip().startswith("&& chmod +x")
                          or ln.strip().startswith("RUN chmod +x")]
            self.assertTrue(chmod_line, name)
            self.assertIn("/app/chrome_stealth.py", " ".join(chmod_line), name)
            self.assertTrue(src.rstrip().endswith('CMD ["/app/start.sh"]'), name)

    def test_version_matches_ci_pin(self):
        """镜像里装的 pydoll 与 CI 用的必须同版本，否则「CI 绿、容器红」。"""
        ci = _read(".github", "workflows", "docker-build.yml")
        self.assertIn("pydoll-python==3.0.1", ci)
        for name in self.FILES:
            self.assertIn("ARG PYDOLL_VERSION=3.0.1", _read(name), name)

    def test_ci_rebuild_filter_watches_launcher(self):
        """只改 pydoll_start.py 时也必须重打两份浏览器镜像，否则 GHCR 上是旧脚本。"""
        ci = _read(".github", "workflows", "docker-build.yml")
        self.assertEqual(ci.count(r"pydoll_start\.py$"), 2)

    def test_ci_smoke_and_contract_jobs(self):
        """镜像里的 pydoll 路径只能在容器里验：CI 必须有冒烟 job，本测试也要进门禁。"""
        ci = _read(".github", "workflows", "docker-build.yml")
        self.assertIn("pydoll-launcher-smoke:", ci)
        self.assertIn("-e BROWSER_LAUNCHER=pydoll", ci)
        self.assertIn("回退为 chrome 直接启动", ci)
        self.assertIn("python test_browser_launcher.py", ci)

    @unittest.skipUnless(shutil.which("bash"), "需要 bash 才能跑 CI 断言脚本")
    def test_ci_assert_script_catches_fallback_and_missing_startup(self):
        """把 CI 冒烟 job 的断言脚本原样抽出来，用 mock docker logs 跑三种场景。

        这是「测测试」：冒烟 job 本身写错了，CI 就成了假绿灯。
        sleep 被换成 no-op，失败路径也能秒级反馈（真脚本里已把回退检测提前到循环内）。
        """
        import subprocess

        ci = _read(".github", "workflows", "docker-build.yml")
        start = ci.index("      - name: Assert launcher really used (no silent fallback)")
        end = ci.index("      - name: Wait for CDP behind socat", start)
        block = ci[start:end]
        lines = []
        for line in block.splitlines():
            if line.startswith("        ") and not line.strip().startswith(("- name:", "run: |")):
                lines.append(line[8:])
        # 真脚本失败时要等 60×1s；测试里把等待换成空操作、轮数从 60 降到 3。
        # 只动等待，不动断言逻辑。Windows Git Bash 每轮 echo|grep 管道开销大，
        # 60 轮能跑过 30s，与脚本正确性无关。
        script = "\n".join(lines).replace("sleep 1", ":").replace("seq 1 60", "seq 1 3")

        tmp = Path(tempfile.mkdtemp(prefix="cdp-ci-assert-"))
        bindir = tmp / "bin"
        bindir.mkdir()
        logfile = tmp / "docker.log"

        cases = (
            (
                "正常：pydoll 真起来了",
                "=== browser start: mode=full bin=/usr/bin/chrome launcher=pydoll ===\n"
                "pydoll launcher: browser up on 127.0.0.1:9223 tab=ABC\n",
                0,
            ),
            (
                "回退：缺依赖降级到 chrome",
                "=== browser start: mode=full bin=/usr/bin/chrome launcher=chrome ===\n"
                "WARN: python3 无法 import pydoll（镜像未装 pydoll-python），回退为 chrome 直接启动\n",
                1,
            ),
            (
                "卡住：launcher 对但没起来",
                "=== browser start: mode=full bin=/usr/bin/chrome launcher=pydoll ===\n"
                "pydoll launch: bin=/opt/chrome-linux64/chrome port=9223 args=20\n",
                1,
            ),
        )
        for name, log, expect in cases:
            logfile.write_text(log, encoding="utf-8")
            (bindir / "docker").write_text(
                '#!/bin/bash\nif [ "$1" = "logs" ]; then cat "%s"; fi\nexit 0\n'
                % logfile.as_posix(),
                encoding="utf-8",
            )
            (bindir / "docker").chmod(0o755)
            env = dict(os.environ)
            env["PATH"] = bindir.as_posix() + os.pathsep + env.get("PATH", "")
            p = subprocess.run(
                ["bash", "-c", script], env=env, capture_output=True, text=True, timeout=30,
            )
            got = 0 if p.returncode == 0 else 1
            self.assertEqual(got, expect, "%s：期望退出 %d，实际 %d\n%s" %
                             (name, expect, got, p.stdout + p.stderr))


# --------------------------------------------------------------- 前端
class FrontendLauncherTests(unittest.TestCase):
    def test_create_modal_has_launcher_select(self):
        html = _read("app", "templates", "index.html")
        self.assertIn('for="createLauncher"', html)
        self.assertIn('<select id="createLauncher"', html)
        self.assertIn('<option value="chrome">', html)
        self.assertIn('<option value="pydoll">', html)
        # 内核下拉必须保持原样
        self.assertIn('<select id="createBrowser">', html)
        self.assertIn('<option value="headless-new">', html)

    def test_create_modal_has_stealth_checkbox(self):
        html = _read("app", "templates", "index.html")
        self.assertIn('<input type="checkbox" id="createStealth"', html)
        self.assertIn('for="createStealth"', html)
        # 默认不勾：老用户升级后行为不变
        self.assertNotIn('id="createStealth" checked', html)
        # 复选框与启动器无关：两种启动器都支持伪装，不该有禁用联动
        self.assertNotIn("syncStealthRow", html)
        self.assertNotIn('id="createStealth" disabled', html)

    def test_stealth_css_not_fullwidth(self):
        """`.row input` 是满宽样式，复选框套上去会被拉成大方块，必须有专门覆盖。"""
        css = _read("app", "static", "panel.css")
        self.assertIn("label.sw-check", css)
        self.assertIn('input[type="checkbox"]', css)
        self.assertIn(".badge.stealth", css)

    def test_create_payload_sends_launcher(self):
        js = _read("app", "static", "js", "03-instances.js")
        self.assertIn('const browserLauncher = $("createLauncher")', js)
        self.assertIn("browser_launcher: browserLauncher,", js)

    def test_template_saves_and_restores_launcher(self):
        js = _read("app", "static", "js", "06-boot.js")
        self.assertIn('browser_launcher: $("createLauncher")', js)
        self.assertIn('$("createLauncher").value = c.browser_launcher', js)

    def test_pydoll_badge_only_for_pydoll(self):
        js = _read("app", "static", "js", "03-instances.js")
        self.assertIn('i.browser_launcher === "pydoll"', js)
        self.assertIn('class="badge pydoll"', js)
        css = _read("app", "static", "panel.css")
        self.assertIn(".badge.pydoll", css)

    def test_create_payload_sends_stealth(self):
        js = _read("app", "static", "js", "03-instances.js")
        self.assertIn("browser_stealth: wantStealth,", js)
        # 伪装与启动器解耦：不再按 launcher 过滤（chrome 直接启动也支持）
        self.assertNotIn('browserLauncher === "pydoll" &&', js)
        self.assertIn('const wantStealth = !!($("createStealth")', js)

    def test_stealth_state_persisted_to_localstorage(self):
        js = _read("app", "static", "js", "03-instances.js")
        shared = _read("app", "static", "js", "00-shared.js")
        self.assertIn('launcherStealth: "cdpManagerLauncherStealth"', shared)
        self.assertIn("STORAGE.launcherStealth", js)
        self.assertIn("function writeStealthPref", js)
        self.assertIn("function readStealthPref", js)
        # 打开弹窗时必须回填上次的选择
        self.assertIn("stealthBox.checked = readStealthPref()", js)

    def test_template_saves_and_restores_stealth(self):
        js = _read("app", "static", "js", "06-boot.js")
        self.assertIn("browser_stealth: !!($(\"createStealth\")", js)
        self.assertIn('$("createStealth").checked = !!c.browser_stealth', js)

    def test_i18n_entries(self):
        js = _read("app", "static", "js", "01b-i18n-extra.js")
        self.assertIn('"浏览器启动器": {', js)
        self.assertIn('"Chrome 直接启动 — 默认，与之前完全一致": {', js)
        self.assertIn('"pydoll 启动 — 用容器内 pydoll 拉起同一个 Chrome": {', js)
        self.assertIn('"启动层伪装（WebRTC 防泄漏 + 隐私偏好 + 语言）": {', js)
        self.assertIn('"伪装": {', js)


if __name__ == "__main__":
    unittest.main(verbosity=2)
