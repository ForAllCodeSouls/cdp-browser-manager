"""多主机聚合代理与 API_KEY 鉴权的离线自测。

本地直接运行（无需 Docker、不操作任何浏览器实例）：
    python test_multihost.py

安装了 fastapi + httpx 的环境（CI）会自动追加集成测试：
    pip install -r requirements.txt httpx
    python test_multihost.py
"""
import asyncio
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest

from test_support import read_main_source, read_index_source
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)

# 是否在导入 main 前就判断测试客户端可用性：mock 注入后 fastapi 会变成假模块。
try:
    import fastapi  # noqa: F401
    import httpx  # noqa: F401
    from fastapi.testclient import TestClient
    HAS_TESTCLIENT = True
except Exception:
    HAS_TESTCLIENT = False

if not HAS_TESTCLIENT:
    # 纯逻辑测试：用假模块顶替第三方依赖，只为加载 main.py 里的函数定义。
    for name in ("docker", "fastapi", "starlette", "jinja2", "websockets", "websocket"):
        sys.modules.setdefault(name, MagicMock())
    sys.modules.setdefault(
        "fastapi.responses", MagicMock()
    )
    sys.modules.setdefault("fastapi.templating", MagicMock())
    sys.modules.setdefault("starlette.concurrency", MagicMock())

# 模块导入会启动两个后台线程并创建 Docker 客户端；测试里都屏蔽，
# 避免本机没装 Docker 时 from_env() 直接抛错（装了 fastapi 的环境同样适用）。
# 只把 Thread.start 换成空操作、不替换 Thread 本身：导入期定义的
# `class X(threading.Thread)` 子类（如安全拦截的 _TargetWorker）需要一个真类，
# 替换成函数会让单独运行本文件时 import 直接 TypeError。
_real_thread_start = threading.Thread.start
threading.Thread.start = lambda self: None
try:
    with patch("docker.from_env", return_value=MagicMock()):
        import app.main as main
finally:
    threading.Thread.start = _real_thread_start


class FakeRequest:
    """只提供 external_base() 需要的属性。"""
    headers = {"host": "panel.example.com", "x-forwarded-proto": "https"}
    url = SimpleNamespace(scheme="http")
    client = SimpleNamespace(host="127.0.0.1")


class ParseHostsTests(unittest.TestCase):
    def test_json_format(self):
        hosts = main.parse_remote_hosts(json.dumps([
            {"id": "b", "name": "主机B", "base": "https://b.example.com/", "key": "k"},
        ]))
        self.assertEqual(len(hosts), 1)
        self.assertEqual(hosts[0]["base"], "https://b.example.com")
        self.assertEqual(hosts[0]["key"], "k")

    def test_simple_format(self):
        hosts = main.parse_remote_hosts("b|主机B|https://b.example.com|k;c|C|http://10.0.0.8:8000")
        self.assertEqual([h["id"] for h in hosts], ["b", "c"])
        self.assertEqual(hosts[1]["key"], "")

    def test_rejects_unsafe_id_and_local(self):
        hosts = main.parse_remote_hosts(json.dumps([
            {"id": "../evil", "base": "https://x"},
            {"id": "local", "base": "https://x"},
            {"id": "ok", "base": "ftp://x"},
        ]))
        self.assertEqual(hosts, [])

    def test_empty(self):
        self.assertEqual(main.parse_remote_hosts(""), [])


class WebSocketSubprotocolTests(unittest.TestCase):
    def test_parse_binary(self):
        self.assertEqual(main.ws_requested_subprotocols({"sec-websocket-protocol": "binary"}), ["binary"])

    def test_parse_multiple(self):
        self.assertEqual(
            main.ws_requested_subprotocols({"sec-websocket-protocol": " binary , v1 "}),
            ["binary", "v1"],
        )

    def test_parse_missing(self):
        self.assertEqual(main.ws_requested_subprotocols({}), [])
        self.assertEqual(main.ws_requested_subprotocols(None), [])

    def test_novnc_selects_binary(self):
        # noVNC 请求 binary，代理必须回显它，否则 VNC 卡在 Connecting。
        requested = main.ws_requested_subprotocols({"sec-websocket-protocol": "binary"})
        subprotocol = "binary" if "binary" in requested else (requested[0] if requested else None)
        self.assertEqual(subprotocol, "binary")

    def test_cdp_selects_none(self):
        requested = main.ws_requested_subprotocols({})
        subprotocol = "binary" if "binary" in requested else (requested[0] if requested else None)
        self.assertIsNone(subprotocol)


class PortProxyRouteTests(unittest.TestCase):
    """端口代理必须用 {port:int}，否则 /instance/{sid}/stop 会被抢先匹配成 422。"""

    def test_all_port_proxy_routes_use_int_converter(self):
        with open(os.path.join(ROOT, "app", "main.py"), encoding="utf-8") as f:
            src = f.read()
        # 逐一检查四类端口代理路由声明，路径参数都应是 {port:int}。
        self.assertIn('"/{port:int}/json/{rest:path}"', src)
        self.assertIn('"/{port:int}/devtools/{rest:path}"', src)
        self.assertIn('"/{port:int}/{rest:path}"', src)
        self.assertIn('"/{port:int}/websockify"', src)
        # 不应再有旧的裸 {port} 路由声明（函数签名里的 port: int 不算）。
        self.assertNotIn('"/{port}/json/', src)
        self.assertNotIn('"/{port}/devtools/', src)
        self.assertNotIn('"/{port}/{rest:path}"', src)
        self.assertNotIn('"/{port}/websockify"', src)


class AddressBarJsTests(unittest.TestCase):
    """前端地址栏实时更新的关键 JS 片段必须存在，防回归。"""

    @classmethod
    def setUpClass(cls):
        cls.src = read_index_source()  # index.html + app/static/js/*.js 拼接视图

    def test_onmessage_handles_url(self):
        self.assertIn('msg.type === "url"', self.src)
        self.assertIn('box.value = msg.url', self.src)

    def test_focused_input_not_overwritten(self):
        self.assertIn('document.activeElement === box', self.src)

    def test_sig_includes_url(self):
        # castSig 里必须把 t.url 纳入签名，否则标题没变时地址栏不刷新。
        i = self.src.index("function castSig")
        seg = self.src[i:i + 500]
        self.assertIn("t.url", seg)

    def test_poll_interval_shortened(self):
        self.assertIn("pollCastTargets(); }, 2500)", self.src)


class QualityToggleJsTests(unittest.TestCase):
    """画质切换是详情栏的全局快捷按钮，不在设置弹窗里。"""

    @classmethod
    def setUpClass(cls):
        cls.src = read_index_source()  # index.html + app/static/js/*.js 拼接视图

    def test_no_quality_dropdown_in_settings(self):
        # 设置弹窗里不应再有画质下拉（id=setQuality）。
        self.assertNotIn('id="setQuality"', self.src)
        self.assertNotIn('$("setQuality")', self.src)

    def test_detail_has_global_quality_seg(self):
        self.assertIn("qseg", self.src)
        self.assertIn("QUALITY_LABELS", self.src)
        # 三档都渲染成按钮，点击调用全局 setQuality。
        self.assertIn("CDMP_CONST.QUALITY_VALUES.map", self.src)
        self.assertIn("setQuality(\\'' + k + '\\')", self.src)

    def test_set_quality_persists_and_reconnects(self):
        i = self.src.index("function setQuality")
        seg = self.src[i:i + 500]
        self.assertIn("localStorage.setItem(SETTINGS_KEY", seg)
        self.assertIn("resetFrameState()", seg)
        self.assertIn("render()", seg)

    def test_quality_hint_rendered_after_seg(self):
        # 详情栏在切换按钮后有按「模式+画质+抓屏方式」给出的建议文字。
        self.assertIn("qualityHint(mode, settings.quality, cm, settings.snapRate)", self.src)
        self.assertIn('class="qhint"', self.src)
        i = self.src.index("function qualityHint")
        # 窗口留足余量：函数体内常量名比字面量长，窗口过紧会截断断言目标。
        seg = self.src[i:i + 1000]
        for q in ("low", "medium", "high"):
            self.assertIn(q + ":", seg)
        self.assertIn("cast:", seg)
        self.assertIn("vnc:", seg)

    def test_reset_frame_state_keeps_tid_by_default(self):
        # 切画质/模式/保存设置重连时保留当前标签，只有新建/停止才显式清空。
        i = self.src.index("function resetFrameState")
        seg = self.src[i:i + 300]
        self.assertIn("clearTid = false", seg)
        self.assertIn("if (clearTid) castPreferredTid", seg)
        # 三处销毁实例的场景传 true
        self.assertEqual(self.src.count("resetFrameState(true)"), 3)


class NavigationUrlTests(unittest.TestCase):
    """CDP 导航事件提取主 frame URL，过滤 iframe 噪声。"""

    def test_frame_navigated_main(self):
        state = {}
        url = main.navigation_url_from_cdp({
            "method": "Page.frameNavigated",
            "params": {"frame": {"id": "F1", "url": "https://example.com/a"}},
        }, state)
        self.assertEqual(url, "https://example.com/a")
        self.assertEqual(state["id"], "F1")

    def test_frame_navigated_iframe_ignored(self):
        state = {"id": "F1"}
        url = main.navigation_url_from_cdp({
            "method": "Page.frameNavigated",
            "params": {"frame": {"id": "F2", "parentId": "F1", "url": "https://ads.com/x"}},
        }, state)
        self.assertEqual(url, "")
        self.assertEqual(state["id"], "F1")

    def test_within_document_main(self):
        state = {"id": "F1"}
        url = main.navigation_url_from_cdp({
            "method": "Page.navigatedWithinDocument",
            "params": {"frameId": "F1", "url": "https://example.com/a#hash"},
        }, state)
        self.assertEqual(url, "https://example.com/a#hash")

    def test_within_document_iframe_ignored(self):
        state = {"id": "F1"}
        url = main.navigation_url_from_cdp({
            "method": "Page.navigatedWithinDocument",
            "params": {"frameId": "F2", "url": "https://ads.com/x"},
        }, state)
        self.assertEqual(url, "")

    def test_unknown_event(self):
        self.assertEqual(main.navigation_url_from_cdp({"method": "Page.loadEventFired"}, {}), "")

    def test_empty_url(self):
        url = main.navigation_url_from_cdp({
            "method": "Page.frameNavigated", "params": {"frame": {"id": "F9", "url": ""}},
        }, {})
        self.assertEqual(url, "")


class BinaryFrameForwardingTests(unittest.TestCase):
    """RFB/二进制帧转发必须用 BINARY opcode，否则 websockify 拒绝并关闭连接。"""

    def test_novnc_proxy_uses_binary_opcode(self):
        with open(os.path.join(ROOT, "app", "main.py"), encoding="utf-8") as f:
            src = f.read()
        # 在 novnc_ws_proxy 函数体内断言二进制分支显式指定了 OPCODE_BINARY。
        i = src.index("async def novnc_ws_proxy")
        seg = src[i:i + 4200]
        self.assertIn("ws_client.ABNF.OPCODE_BINARY", seg)
        self.assertIn("if is_binary", seg)

    def test_remote_proxy_uses_binary_opcode(self):
        with open(os.path.join(ROOT, "app", "main.py"), encoding="utf-8") as f:
            src = f.read()
        i = src.index("async def remote_ws_proxy")
        # 注释扩展后函数变长，截取到下一个路由定义，避免 opcode 代码被截出窗口。
        seg = src[i:src.index("@app.api_route(\"/{port:int}/json/", i)]
        self.assertIn("ws_client.ABNF.OPCODE_BINARY", seg)

    def test_cdp_devtools_ws_forwards_by_frame_type(self):
        # CDP 透传的双向都必须按帧类型处理：上游二进制响应按 bytes 转发，
        # 客户端二进制命令用 BINARY opcode 上送，文本帧保持默认 TEXT。
        with open(os.path.join(ROOT, "app", "main.py"), encoding="utf-8") as f:
            src = f.read()
        i = src.index("async def cdp_devtools_ws")
        # 截到下一个顶层路由装饰器，而非固定长度（函数内新增心跳/回放代码会变长）
        j = src.find("\n@app.", i)
        seg = src[i:j if j > i else len(src)]
        self.assertIn("send_bytes", seg)
        self.assertIn("ws_client.ABNF.OPCODE_BINARY", seg)
        self.assertNotIn("receive_text()", seg)

    def test_remote_query_uses_imported_urlencode(self):
        # 防回归：不用 urllib.parse.xxx 的隐式属性访问（依赖父包已加载，脆弱）。
        with open(os.path.join(ROOT, "app", "main.py"), encoding="utf-8") as f:
            src = f.read()
        self.assertNotIn("urllib.parse.urlencode", src)

    def test_keepalive_caps_pending_shots(self):
        # 补帧在途请求设上限，页面卡死时不会无限堆积 captureScreenshot。
        with open(os.path.join(ROOT, "app", "main.py"), encoding="utf-8") as f:
            src = f.read()
        i = src.index("def request_shot()")
        seg = src[i:i + 900]
        self.assertIn("len(pending_shots) >= 2", seg)
        self.assertIn("return False", seg)
        # 只有真的发出才重置补帧计时
        self.assertIn("if request_shot():", src)


class VncRefreshTests(unittest.TestCase):
    """VNC 刷新档：全局持久化 + x11vnc -R 热改运行中实例，随时可切换。"""

    def test_normalize_falls_back_to_standard(self):
        self.assertEqual(main.normalize_vnc_refresh(""), "standard")
        self.assertEqual(main.normalize_vnc_refresh(None), "standard")
        self.assertEqual(main.normalize_vnc_refresh("bogus"), "standard")
        self.assertEqual(main.normalize_vnc_refresh("FAST"), "fast")

    def test_profiles_get_progressively_faster(self):
        std = main.VNC_REFRESH_PROFILES["standard"]
        fast = main.VNC_REFRESH_PROFILES["fast"]
        ultra = main.VNC_REFRESH_PROFILES["ultra"]
        # 标准保持 x11vnc 自带默认，旧实例行为不变
        self.assertEqual((std["wait"], std["defer"]), (20, 30))
        self.assertGreater(std["wait"], fast["wait"])
        self.assertGreater(fast["wait"], ultra["wait"])
        self.assertEqual((ultra["wait"], ultra["defer"]), (0, 0))

    def test_start_script_applies_throttle_flags(self):
        with open(os.path.join(ROOT, "start.sh"), encoding="utf-8") as f:
            src = f.read()
        self.assertIn('VNC_WAIT="${VNC_WAIT:-20}"', src)
        self.assertIn('VNC_DEFER="${VNC_DEFER:-30}"', src)
        self.assertIn('-wait "$VNC_WAIT" -defer "$VNC_DEFER"', src)
        # 非数字兜底：异常环境变量不能让 x11vnc 起不来
        self.assertIn("*[!0-9]*", src)

    def test_manager_passes_env_and_label(self):
        with open(os.path.join(ROOT, "app", "main.py"), encoding="utf-8") as f:
            src = f.read()
        self.assertIn('environment["VNC_WAIT"] = str(vp["wait"])', src)
        self.assertIn('environment["VNC_DEFER"] = str(vp["defer"])', src)
        self.assertIn("VNC_REFRESH_LABEL: vnc_key", src)
        self.assertIn('"vnc_refresh": vnc_refresh', src)  # 远端创建转发
        self.assertIn('"vnc_refresh": vnc_key', src)      # 实例信息回传

    def test_global_persist_and_hot_apply(self):
        self.assertTrue(hasattr(main, "VNC_REFRESH_FILE"))
        self.assertTrue(hasattr(main, "get_global_vnc_refresh"))
        self.assertTrue(hasattr(main, "apply_vnc_refresh_to_running"))
        with open(os.path.join(ROOT, "app", "main.py"), encoding="utf-8") as f:
            src = f.read()
        self.assertIn("x11vnc -R wait:", src)
        self.assertIn("x11vnc -R defer:", src)
        self.assertIn('@app.post("/api/vnc-refresh")', src)
        self.assertIn('@app.get("/api/vnc-refresh")', src)
        # 新建实例用全局档位（空值回落到持久化的档位）
        self.assertIn("vnc_refresh or get_global_vnc_refresh()", src)

    def test_js_global_dropdown_no_create_option(self):
        src = read_index_source()  # index.html + app/static/js/*.js 拼接视图
        self.assertIn('class="vnc-sel"', src)
        self.assertIn("onchange=\"setVncRefresh(this.value)\"", src)
        self.assertIn("async function setVncRefresh(key)", src)
        self.assertIn("/api/vnc-refresh", src)
        # 新建弹窗不再有 VNC 刷新选项
        self.assertNotIn('id="createVncRefresh"', src)
        self.assertNotIn("vnc_refresh: $(\"createVncRefresh\")", src)
        self.assertIn("VNC_REFRESH_LABELS", src)


class CastQualityProfileTests(unittest.TestCase):
    """抓屏画质三档：未知档位回落均衡，参数不越界。"""

    def test_three_profiles(self):
        low = main.cast_quality_profile("low")
        medium = main.cast_quality_profile("medium")
        high = main.cast_quality_profile("high")
        # 省流档分辨率/码率最小，靠缩图省带宽，不再隔帧
        self.assertLess(low["max_width"], medium["max_width"])
        self.assertLess(medium["max_width"], high["max_width"])
        self.assertLess(low["quality"], medium["quality"])
        self.assertLessEqual(medium["quality"], high["quality"])

    def test_no_profile_drops_frames(self):
        # 三档帧率必须一致：省流只降清晰度，不隔帧，避免画面慢半拍。
        for name in ("low", "medium", "high"):
            self.assertEqual(main.cast_quality_profile(name)["every_nth"], 1, name)

    def test_unknown_falls_back_to_medium(self):
        self.assertEqual(main.cast_quality_profile("bogus"), main.cast_quality_profile("medium"))
        self.assertEqual(main.cast_quality_profile(""), main.cast_quality_profile("medium"))
        self.assertEqual(main.cast_quality_profile(None), main.cast_quality_profile("medium"))

    def test_case_insensitive(self):
        self.assertEqual(main.cast_quality_profile("LOW"), main.cast_quality_profile("low"))

    def test_returns_copy_not_shared(self):
        a = main.cast_quality_profile("low")
        a["quality"] = 999
        self.assertNotEqual(main.cast_quality_profile("low")["quality"], 999)

    def test_monitor_profile_is_small_and_throttled(self):
        mon = main.cast_quality_profile("monitor")
        self.assertLessEqual(mon["max_width"], 640)
        self.assertLessEqual(mon["max_height"], 360)
        self.assertLess(mon["quality"], main.cast_quality_profile("low")["quality"])
        # 监控档限帧，避免多路同屏打满带宽
        self.assertGreaterEqual(mon["min_interval"], 1.0)

    def test_cast_pump_honors_min_interval(self):
        with open(os.path.join(ROOT, "app", "main.py"), encoding="utf-8") as f:
            src = f.read()
        self.assertIn('min_interval = float(profile.get("min_interval", 0) or 0)', src)
        self.assertIn("now_send - last_sent < min_interval", src)


class CaptureModeTests(unittest.TestCase):
    """抓屏方式：Cast 变化推帧 / Snap 定时截图，模式与间隔参数后端兜底。"""

    def setUp(self):
        with open(os.path.join(ROOT, "app", "main.py"), encoding="utf-8") as f:
            self.src = f.read()
        self.js = read_index_source()  # index.html + app/static/js/*.js 拼接视图

    def test_snap_interval_profiles(self):
        self.assertAlmostEqual(main.SNAP_INTERVALS["fast"], 0.2)
        self.assertAlmostEqual(main.SNAP_INTERVALS["normal"], 0.5)
        self.assertAlmostEqual(main.SNAP_INTERVALS["eco"], 1.0)

    def test_normalize_snap_interval_falls_back(self):
        self.assertEqual(main.normalize_snap_interval("FAST"), "fast")
        self.assertEqual(main.normalize_snap_interval("eco"), "eco")
        self.assertEqual(main.normalize_snap_interval(""), "normal")
        self.assertEqual(main.normalize_snap_interval("bogus"), "normal")
        self.assertEqual(main.normalize_snap_interval(None), "normal")

    def test_backend_accepts_mode_and_snap_params(self):
        self.assertIn('websocket.query_params.get("mode", "cast")', self.src)
        self.assertIn('websocket.query_params.get("snap", "")', self.src)
        self.assertIn('if capture_mode not in ("cast", "snap") or profile.get("min_interval"):', self.src)

    def test_snap_skips_screencast_and_polls(self):
        self.assertIn('if capture_mode == "cast":\n                upstream_send({\n                    "id": ack_id,\n                    "method": "Page.startScreencast"', self.src)
        self.assertIn('upstream.settimeout(max(0.05, min(snap_interval, 0.25)))', self.src)

    def test_both_modes_share_snap_interval_heartbeat(self):
        # Cast 与 Snap 共用 snap_interval 定时抓帧：Cast 作保底心跳，Snap 作主节奏。
        self.assertIn("if now - last_frame >= snap_interval:", self.src)
        self.assertNotIn("else CAST_KEEPALIVE_SEC", self.src)
        self.assertIn('if not str(websocket.query_params.get("snap", "") or "").strip():', self.src)
        self.assertIn("snap_interval = CAST_KEEPALIVE_SEC", self.src)

    def test_any_frame_resets_heartbeat(self):
        # screencast 帧与截图帧统一重置计时，避免截图在途时重复发请求。
        self.assertIn("last_frame = time.monotonic()  # 收到实帧，重置补帧计时", self.src)
        self.assertIn('pending_shots.discard(msg["id"])\n                    shot_times.pop(msg["id"], None)\n                    data = msg["result"].get("data", "")\n                    last_frame = time.monotonic()', self.src)

    def test_stop_screencast_only_in_cast(self):
        self.assertIn("if capture_mode == \"cast\":\n                try:\n                    upstream_send({\"id\": 999, \"method\": \"Page.stopScreencast\"", self.src)

    def test_js_mode_switch_persists_and_reconnects(self):
        self.assertIn("function setCaptureMode(m)", self.js)
        self.assertIn("function setSnapRate(r)", self.js)
        self.assertIn("captureMode: s.captureMode === CDMP_CONST.CAPTURE_SNAP ? CDMP_CONST.CAPTURE_SNAP : CDMP_CONST.CAPTURE_CAST", self.js)
        self.assertIn("snapRate: CDMP_CONST.SNAP_RATES.includes(s.snapRate)", self.js)
        # 切换模式/间隔都要重连画面
        i = self.js.index("function setCaptureMode(m)")
        seg = self.js[i:i + 500]
        self.assertIn("resetFrameState()", seg)
        self.assertIn("render()", seg)

    def test_js_ws_url_carries_mode_and_interval(self):
        i = self.js.index("function castWsUrl(i, tid)")
        seg = self.js[i:i + 1100]
        self.assertIn("&mode=", seg)
        self.assertIn('"&snap=" + encodeURIComponent(sr)', seg)

    def test_js_detail_has_mode_seg_and_hint(self):
        self.assertIn("const CAPTURE_LABELS = { cast: \"Cast\", snap: \"Snap\" }", self.js)
        self.assertIn("const SNAP_RATE_LABELS", self.js)
        self.assertIn("onclick=\"setCaptureMode(\\'' + k + '\\')\"", self.js)
        self.assertIn("onclick=\"setSnapRate(\\'' + k + '\\')\"", self.js)
        seg = self.js[self.js.index("function qualityHint"):self.js.index("function qualityHint") + 600]
        self.assertIn("定时抓图每", seg)
        self.assertIn("变化推帧 + 每", seg)  # Cast 也说明保底节奏

    def test_cast_mode_also_shows_interval_seg(self):
        # 三档间隔按钮不再只属于 Snap：Cast 也显示作为保底心跳。
        i = self.js.index("const capseg =")
        seg = self.js[i:i + 1400]
        self.assertNotIn('cm === "snap"', seg)
        self.assertIn("Snap 的抓图间隔 / Cast 的保底心跳", seg)

    def test_both_modes_send_snap_param(self):
        # 两种模式都要带 snap 参数，否则后端回落旧 1.5s 兜底。
        i = self.js.index("function castWsUrl(i, tid)")
        seg = self.js[i:i + 1100]
        self.assertNotIn("if (cm === \"snap\")", seg)
        self.assertIn('"&mode=" + cm + "&snap=" + encodeURIComponent(sr)', seg)

    def test_monitor_forces_cast(self):
        i = self.js.index("function monitorWsUrl(inst, tid)")
        seg = self.js[i:i + 400]
        self.assertIn("quality=monitor&mode=cast", seg)


class MonitorPanelJsTests(unittest.TestCase):
    """监控主面板：独立视图 + 实例列表预览按钮 + 抓屏监控档。"""

    def setUp(self):
        self.src = read_index_source()  # index.html + app/static/js/*.js 拼接视图

    def test_view_and_toggle_button(self):
        self.assertIn('id="monitorView"', self.src)
        self.assertIn('id="monitorGrid"', self.src)
        # 监控开关支持 forceOpen/skipLoad（刷新后恢复监控视图时避免重复拉数据）。
        self.assertIn("function toggleMonitorView(forceOpen, skipLoad)", self.src)
        self.assertIn("function toggleMonitorSid(sid, forceOn)", self.src)
        self.assertIn('id="btnMonitor"', self.src)
        # 按钮从顶栏移到实例列表标题行右侧（head-actions 里，紧凑图标）。
        i = self.src.index('id="btnMonitor"')
        self.assertIn('class="head-icon"', self.src[i:i + 200])
        self.assertIn('class="head-actions"', self.src[:i])

    def test_preview_switch_in_instance_list(self):
        # 「预览」由文字按钮改为滑动开关（label + checkbox + switch）。
        self.assertIn('class="mon-toggle switch-wrap"', self.src)
        self.assertIn('this.checked)', self.src)
        self.assertIn('<span class="switch"></span>', self.src)
        self.assertIn('const MONITOR_KEY = CDMP_CONST.STORAGE.monitorSids', self.src)

    def test_monitor_view_not_hidden_with_layout(self):
        # 回归：曾把整个 .layout display:none 导致监控面板（其子元素）一起被藏。
        # 现在监控模式只隐藏 .viewer，侧栏保留。
        self.assertIn('.layout.monitor-mode > .viewer', self.src)
        self.assertIn('classList.toggle("monitor-mode", monitorViewOpen)', self.src)
        self.assertNotIn('.layout").style.display = monitorViewOpen', self.src)
        self.assertNotIn('.layout.monitor-mode > aside', self.src)

    def test_sidebar_global_toggle_and_persistence(self):
        # 全局侧栏显隐：普通视图与监控面板都生效，状态持久化。
        for token in ('id="btnSidebar"', 'const SIDEBAR_KEY = CDMP_CONST.STORAGE.sidebarHidden',
                      'let sidebarHidden = false;', 'function toggleSidebar(force)',
                      'function loadSidebarHidden()', 'function applySidebar()',
                      '.layout.sidebar-hidden > aside { display: none; }',
                      'classList.toggle("sidebar-hidden", sidebarHidden)',
                      'sidebarHidden = loadSidebarHidden()', 'applySidebar();',
                      'id="i-sidebar"'):
            self.assertIn(token, self.src)

    def test_sidebar_handle_on_aside_edge_not_topbar(self):
        # 侧栏折叠按钮放在侧栏右边缘中部的把手上，顶栏不再放「侧栏」按钮。
        self.assertIn('class="sidebar-handle"', self.src)
        self.assertIn('.sidebar-handle {', self.src)
        # 细线 sash + hover 浮出三叠波浪纹（无蓝框方块/阴影）。
        self.assertIn('.sidebar-handle::before {', self.src)
        self.assertIn('width: 2px; background: var(--border);', self.src)
        self.assertIn('.sidebar-handle:hover::before, .sidebar-handle:focus-visible::before {', self.src)
        self.assertIn('background: var(--accent); width: 3px;', self.src)
        self.assertNotIn('box-shadow: 0 2px 10px', self.src)
        self.assertIn('width: 11px; height: 22px;', self.src)
        self.assertIn('opacity: 0; transform: scale(.8);', self.src)
        self.assertIn('.sidebar-handle:hover .ico, .sidebar-handle:focus-visible .ico { opacity: 1;', self.src)
        self.assertIn('rotate(90deg)', self.src)
        self.assertIn('.layout.sidebar-hidden .sidebar-handle { left: 0', self.src)
        # 收起态命中区加大到 32px + 波浪纹常态可见（不用先 hover 到 2px 细线上才显形）。
        self.assertIn('.layout.sidebar-hidden .sidebar-handle { left: 0; width: 32px; }', self.src)
        self.assertIn('.layout.sidebar-hidden .sidebar-handle .ico { opacity: .45; transform: scale(1); }', self.src)
        # 窄屏收起态横条命中高度加大到 26px，且波浪纹保持 90° 横向。
        self.assertIn('width: auto; height: 26px; }', self.src)
        self.assertIn('.layout.sidebar-hidden .sidebar-handle .ico { transform: rotate(90deg) scale(1); }', self.src)
        # 按钮在 layout 内、aside 之前，而非 header 的 toolbar 内。
        i = self.src.index('id="btnSidebar"')
        self.assertIn('<div class="layout">', self.src[max(0, i - 120):i])
        self.assertNotIn('class="btn-icon" title="隐藏/显示左侧实例列表', self.src)
        # 三叠波浪纹图标（无方向切换），隐藏侧栏后把手仍可见可点回来。
        self.assertIn('<use href="#i-wave"/>', self.src)
        self.assertIn('<symbol id="i-wave"', self.src)
        self.assertNotIn('setAttribute("href", sidebarHidden ? "#i-forward" : "#i-back")', self.src)

    def test_instances_local_first_then_created_at(self):
        self.assertIn("Object.values(instances).sort((a, b)", self.src)
        self.assertIn('const ha = (a.host && a.host !== CDMP_CONST.HOST_LOCAL) ? 1 : 0;', self.src)
        self.assertIn("if (ha !== hb) return ha - hb;", self.src)
        self.assertIn("(b.created_at || 0) - (a.created_at || 0)", self.src)

    def test_monitor_uses_screencast_monitor_quality(self):
        self.assertIn("quality=monitor", self.src)
        self.assertIn("function monitorWsUrl(inst, tid)", self.src)
        # 远端实例也走 /remote 前缀（复用 cast_ws）
        self.assertIn("inst.cast_ws", self.src)


class HostFilterJsTests(unittest.TestCase):
    """实例列表按主机筛选 + 远程面板跳转 + 令牌生成后立即刷新。"""

    def setUp(self):
        self.src = read_index_source()  # index.html + app/static/js/*.js 拼接视图

    def test_host_filter_ui_and_state(self):
        self.assertIn('id="hostFilter"', self.src)
        self.assertIn('const HOST_FILTER_KEY = CDMP_CONST.STORAGE.hostFilter', self.src)
        self.assertIn("function setHostFilter(id)", self.src)
        self.assertIn("function renderHostFilter(all)", self.src)
        self.assertIn("loadHostFilter();", self.src)
        # 筛选标签含「全部」「本机」与远端主机
        self.assertIn('{ id: "all", name: "全部"', self.src)
        self.assertIn('{ id: CDMP_CONST.HOST_LOCAL, name: "本机"', self.src)

    def test_filter_applies_to_list(self):
        seg = self.src[self.src.index("const list = all.filter"):self.src.index("const list = all.filter") + 220]
        self.assertIn('hostFilter === "all"', seg)
        self.assertIn('i.host === CDMP_CONST.HOST_LOCAL', seg)

    def test_remote_address_opens_host_panel(self):
        self.assertIn("function safeHostUrl(base)", self.src)
        self.assertIn("target=\"_blank\" rel=\"noopener\"", self.src)
        self.assertIn('title="在新标签页打开该主机面板"', self.src)

    def test_gen_token_refreshes_immediately(self):
        # 生成令牌后必须立即刷新列表，不能等重新打开弹窗/点刷新。
        i = self.src.index("async function genLinkToken()")
        seg = self.src[i:i + 900]
        self.assertIn("await refreshRemotePanel();", seg)


class CreatedAtTests(unittest.TestCase):
    """实例创建时间：重启恢复后按容器 Created 字段还原，供前端排序。"""

    def test_parse_docker_created(self):
        c = SimpleNamespace(attrs={"Created": "2026-11-27T06:12:33.123456789Z"})
        ts = main.container_created_at(c)
        self.assertGreater(ts, 0)
        # 与手工解析的 UTC 时间戳一致（纳秒被截到秒）
        from datetime import datetime, timezone
        expect = datetime(2026, 11, 27, 6, 12, 33, tzinfo=timezone.utc).timestamp()
        self.assertEqual(ts, expect)

    def test_bad_value_falls_back(self):
        ts = main.container_created_at(SimpleNamespace(attrs={}))
        self.assertGreater(ts, 0)

    def test_restore_writes_created_at(self):
        # 恢复路径必须写入 created_at，否则重启后前端排序失效。
        with open(os.path.join(ROOT, "app", "main.py"), encoding="utf-8") as f:
            src = f.read()
        seg = src[src.index("def restore_instances()"):src.index("def to_view(")]
        self.assertIn('"created_at": container_created_at(c)', seg)


class AuthExemptTests(unittest.TestCase):
    def test_exempt_paths(self):
        for path in ("/", "/api/health", "/7901/vnc_lite.html",
                     "/7901/app.js", "/7901/core/rfb.js"):
            self.assertTrue(main.auth_exempt(path, "GET"), path)

    def test_panel_static_assets_exempt(self):
        # 面板自身 JS/CSS 由 <script>/<link> 加载，无法带 X-API-Key 头。
        # 不放行会导致设置 API_KEY 后脚本 401 → 密钥输入 UI 无法初始化 → 白屏。
        for path in ("/static/js/00-shared.js", "/static/js/06-boot.js",
                     "/static/panel.css"):
            self.assertTrue(main.auth_exempt(path, "GET"), path)
        # 非 GET 不得借静态路径豁免写操作
        self.assertFalse(main.auth_exempt("/static/js/00-shared.js", "POST"))

    def test_hosts_list_get_exempt_but_writes_protected(self):
        # 面板添加/删除远程主机是写操作，设置 API_KEY 后绝不能免鉴权。
        self.assertTrue(main.auth_exempt("/api/hosts", "GET"))
        self.assertFalse(main.auth_exempt("/api/hosts", "POST"))
        self.assertFalse(main.auth_exempt("/api/hosts", "DELETE"))

    def test_protected_paths(self):
        for path, method in (("/api/list", "GET"), ("/instance/new", "POST"),
                             ("/9222/json/version", "GET"), ("/9222/json/list", "GET"),
                             ("/7901/websockify", "GET")):
            self.assertFalse(main.auth_exempt(path, method), path)

    def test_key_ok(self):
        with patch.object(main, "API_KEY", ""):
            self.assertTrue(main.key_ok(""))
        with patch.object(main, "API_KEY", "secret"):
            self.assertTrue(main.key_ok("secret"))
            self.assertFalse(main.key_ok(""))
            self.assertFalse(main.key_ok("wrong"))

    def test_devtools_assets_exempt_including_remote(self):
        # DevTools 前端静态资源无扩展名路径很多，页面本身不含数据；WS 单独鉴权。
        self.assertTrue(main.auth_exempt("/9222/devtools/inspector.html", "GET"))
        self.assertTrue(main.auth_exempt("/remote/B/9222/devtools/inspector.html", "GET"))
        self.assertTrue(main.auth_exempt("/remote/B/9222/devtools/front_end/sdk/SDK.js", "GET"))
        self.assertFalse(main.auth_exempt("/remote/B/9222/json/version", "GET"))


class WebSocketIdleTimeoutTests(unittest.TestCase):
    """透明代理不能把「暂时没数据」当断连，否则原生 DevTools 空闲即掉线。"""

    def test_idle_timeout_detection(self):
        class WebSocketTimeoutException(Exception):
            pass

        self.assertTrue(main.ws_is_idle_timeout(WebSocketTimeoutException("idle")))
        self.assertTrue(main.ws_is_idle_timeout(socket.timeout("idle")))
        self.assertTrue(main.ws_is_idle_timeout(TimeoutError("idle")))
        self.assertFalse(main.ws_is_idle_timeout(RuntimeError("closed")))

    def test_all_ws_pumps_ignore_idle_timeout(self):
        src = (Path(ROOT) / "app" / "main.py").read_text(encoding="utf-8")
        for route in ("cdp_devtools_ws", "remote_ws_proxy", "novnc_ws_proxy", "ws_inspect"):
            start = src.index("async def " + route + "(")
            end = src.find("\n@app.", start + 10)
            if end < 0:
                end = len(src)
            block = src[start:end]
            self.assertIn("ws_is_idle_timeout(e)", block, route)
            self.assertIn("upstream.settimeout(1)", block, route)


class LinkTokenKeyTests(unittest.TestCase):
    """面板生成的接入令牌必须能当 API_KEY 用（远端主机拿令牌调用本机）。"""

    def test_token_accepted(self):
        with patch.object(main, "API_KEY", "secret"), \
                patch.object(main, "LINK_TOKENS", {"tok-abc": {"created": 1}}):
            self.assertTrue(main.key_ok("secret"))
            self.assertTrue(main.key_ok("tok-abc"))
            self.assertFalse(main.key_ok("wrong"))
            self.assertFalse(main.key_ok(""))

    def test_open_when_no_api_key(self):
        with patch.object(main, "API_KEY", ""), \
                patch.object(main, "LINK_TOKENS", {"tok-abc": {"created": 1}}):
            self.assertTrue(main.key_ok(""))


class HostStoreTests(unittest.TestCase):
    """面板添加的远程主机 / 接入令牌的持久化与合并逻辑。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cdpmgr-test-")
        self.patches = [
            patch.object(main, "UI_HOSTS_FILE", Path(self.tmp) / "remote_hosts.json"),
            patch.object(main, "LINK_TOKENS_FILE", Path(self.tmp) / "link_tokens.json"),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()

    def test_valid_host_entry(self):
        entry = main.valid_host_entry({"id": "b", "name": "主机B", "base": "https://b.example.com/", "key": "k"})
        self.assertEqual(entry["base"], "https://b.example.com")
        self.assertEqual(entry["key"], "k")
        for bad in ({"id": "../evil", "base": "https://x"},
                    {"id": "local", "base": "https://x"},
                    {"id": "ok", "base": "ftp://x"}):
            with self.assertRaises(ValueError):
                main.valid_host_entry(bad)

    def test_derive_host_id_sanitizes_and_dedupes(self):
        with patch.object(main, "REMOTE_HOSTS", [{"id": "127-0-0-1", "name": "x", "base": "http://x"}]):
            self.assertEqual(main._derive_host_id("http://127.0.0.1:8000"), "127-0-0-1-2")
            self.assertEqual(main._derive_host_id("https://b.example.com"), "b-example-com")

    def test_ui_hosts_roundtrip(self):
        main.UI_REMOTE_HOSTS[:] = [main.valid_host_entry(
            {"id": "b", "name": "主机B", "base": "https://b.example.com", "key": "k"})]
        self.assertTrue(main.save_ui_hosts())
        main.UI_REMOTE_HOSTS[:] = []
        main.load_ui_hosts()
        self.assertEqual(len(main.UI_REMOTE_HOSTS), 1)
        self.assertEqual(main.UI_REMOTE_HOSTS[0]["id"], "b")
        main.UI_REMOTE_HOSTS[:] = []

    def test_reload_hosts_merges_ui_over_env(self):
        env = [{"id": "b", "name": "envB", "base": "https://env-b", "key": "k1"}]
        ui = [{"id": "b", "name": "uiB", "base": "https://ui-b", "key": "k2"},
              {"id": "c", "name": "C", "base": "https://c.example.com", "key": ""}]
        with patch.object(main, "REMOTE_HOSTS_ENV", env), \
                patch.object(main, "UI_REMOTE_HOSTS", ui), \
                patch.object(main, "REMOTE_HOSTS", []):
            main.reload_hosts()
            ids = {h["id"]: h for h in main.REMOTE_HOSTS}
            self.assertEqual(set(ids), {"b", "c"})
            # 同 id 时面板配置覆盖环境变量
            self.assertEqual(ids["b"]["base"], "https://ui-b")

    def test_link_tokens_roundtrip(self):
        main.LINK_TOKENS.clear()
        main.LINK_TOKENS["tok-1"] = {"created": 123}
        self.assertTrue(main.save_link_tokens())
        main.LINK_TOKENS.clear()
        main.load_link_tokens()
        self.assertIn("tok-1", main.LINK_TOKENS)
        self.assertEqual(main.LINK_TOKENS["tok-1"]["created"], 123)
        main.LINK_TOKENS.clear()


class AddressRewriteTests(unittest.TestCase):
    def test_remote_view_uses_local_proxy(self):
        host = {"id": "B", "name": "主机B", "base": "https://b.example.com"}
        item = {
            "sid": "sid1", "debug_port": 9222, "vnc_port": 5901, "novnc_port": 7901,
            "cdp_http": "http://b.example.com:9222",
        }
        view = main.remote_view(host, item, FakeRequest())
        self.assertEqual(view["host"], "B")
        self.assertEqual(view["cdp_http_proxy"], "https://panel.example.com/remote/B/9222")
        self.assertEqual(view["novnc_url_proxy"], "https://panel.example.com/remote/B/7901")
        self.assertEqual(view["cast_ws"], "/remote/B/ws/cast/sid1/{tid}")
        # 旧字段保持不变，老项目读取方式不受影响
        self.assertEqual(view["cdp_http"], "http://b.example.com:9222")

    def test_cdp_ws_rewrite_with_prefix(self):
        raw = '{"webSocketDebuggerUrl":"ws://127.0.0.1:9222/devtools/browser/abc"}'
        out = main.rewrite_cdp_ws_urls(raw, FakeRequest(), 9222, prefix="/remote/B")
        self.assertIn("wss://panel.example.com/remote/B/9222/devtools/browser/abc", out)

        out_local = main.rewrite_cdp_ws_urls(raw, FakeRequest(), 9222)
        self.assertIn("wss://panel.example.com/9222/devtools/browser/abc", out_local)


@unittest.skipUnless(HAS_TESTCLIENT, "需要 fastapi + httpx，CI 环境自动运行")
class VncRefreshApiTests(unittest.TestCase):
    """全局 VNC 刷新档接口：GET 读档 / POST 持久化并热改。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cdpmgr-vnc-")
        self.patches = [
            patch.object(main, "API_KEY", ""),
            patch.object(main, "VNC_REFRESH_FILE", Path(self.tmp) / "vnc_refresh.json"),
            patch.object(main, "INSTANCES", {}),
            patch.object(main, "apply_vnc_refresh_to_running",
                         side_effect=lambda key: {"refresh": key, "applied": ["abc12345"], "failed": []}),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()

    def test_get_default_and_post_persists(self):
        client = TestClient(main.app)
        self.assertEqual(client.get("/api/vnc-refresh").json()["refresh"], "standard")
        r = client.post("/api/vnc-refresh", json={"refresh": "fast"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["refresh"], "fast")
        self.assertEqual(r.json()["applied"], ["abc12345"])
        self.assertEqual(client.get("/api/vnc-refresh").json()["refresh"], "fast")
        # 新实例默认档位也应读到全局值
        self.assertEqual(main.get_global_vnc_refresh(), "fast")

    def test_post_bad_value_falls_back(self):
        client = TestClient(main.app)
        r = client.post("/api/vnc-refresh", json={"refresh": "bogus"})
        self.assertEqual(r.json()["refresh"], "standard")

    def test_get_tolerates_corrupt_shape(self):
        """存量 vnc_refresh.json 若被篡改成非 dict，GET 不得抛 AttributeError 500。"""
        (Path(self.tmp) / "vnc_refresh.json").write_text("[1,2,3]", encoding="utf-8")
        client = TestClient(main.app)
        r = client.get("/api/vnc-refresh")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["refresh"], "standard")


@unittest.skipUnless(HAS_TESTCLIENT, "需要 fastapi + httpx，CI 环境自动运行")
class ProfileNameValidationTests(unittest.TestCase):
    """持久目录名白名单：export/delete 与 import/新建统一校验。

    name 会拼进 Content-Disposition 头（导出）与 volume 名（删除）。不校验时
    带引号/CRLF 的名字能破坏响应头结构（头注入），也与 import 侧的严格校验
    口径不一致。这里锁死三处 400 行为。
    """

    def setUp(self):
        self.patches = [
            patch.object(main, "API_KEY", ""),
            patch.object(main, "export_profile_bytes", return_value=b"TARDATA"),
            patch.object(main, "remove_profile", return_value=True),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()

    def test_export_rejects_bad_names(self):
        client = TestClient(main.app)
        for bad in ('a%22b', 'a%0d%0aX-Evil:1', 'a' * 49):
            with self.subTest(bad=bad):
                r = client.get("/profile/%s/export" % bad)
                self.assertEqual(r.status_code, 400, r.text)

    def test_export_accepts_valid_name(self):
        client = TestClient(main.app)
        r = client.get("/profile/ok_1.tar-name/export")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.content, b"TARDATA")
        self.assertIn("profile-ok_1.tar-name.tar", r.headers["content-disposition"])

    def test_delete_rejects_bad_names(self):
        client = TestClient(main.app)
        for bad in ('a%22b', 'a%0d%0aX-Evil:1'):
            with self.subTest(bad=bad):
                r = client.delete("/profile/%s" % bad)
                self.assertEqual(r.status_code, 400, r.text)

    def test_delete_accepts_valid_name(self):
        client = TestClient(main.app)
        r = client.delete("/profile/ok_1")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.json()["ok"])


def _approval_headers(client, action, target=""):
    """为默认高危审批动作申请一次性审批码（X-Approval-Id / X-Approval-Code）。"""
    r = client.post("/api/approval/request", json={"action": action, "target": target})
    if r.status_code != 200:
        raise AssertionError("申请审批码失败: %s %s" % (r.status_code, r.text))
    body = r.json()
    if not body.get("required"):
        raise AssertionError("该动作应要求审批: %s" % body)
    return {"X-Approval-Id": body["id"], "X-Approval-Code": body["code"]}


@unittest.skipUnless(HAS_TESTCLIENT, "需要 fastapi + httpx，CI 环境自动运行")
class IntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class RemoteHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, code, obj):
                raw = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _authed(self):
                if self.headers.get("X-API-Key") != "remote-secret":
                    self._send(401, {"detail": "bad key"})
                    return False
                return True

            def do_GET(self):
                if not self._authed():
                    return
                if self.path.startswith("/api/list"):
                    self._send(200, {
                        "instances": {
                            "remote-sid": {
                                "sid": "remote-sid", "status": "running",
                                "debug_port": 9222, "novnc_port": 7901,
                                "cdp_http": "http://b.example.com:9222",
                            }
                        },
                        "profiles": [],
                    })
                elif self.path.startswith("/9222/json/version"):
                    self._send(200, {
                        "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/browser/abc"
                    })
                else:
                    self._send(404, {"detail": "not found"})

            def do_POST(self):
                if not self._authed():
                    return
                if self.path.startswith("/instance/new"):
                    self._send(200, {"sid": "new-sid", "status": "running", "debug_port": 9224})
                else:
                    self._send(404, {"detail": "not found"})

        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), RemoteHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = "http://127.0.0.1:%d" % cls.server.server_address[1]
        cls.hosts = [{"id": "B", "name": "主机B", "base": cls.base, "key": "remote-secret"}]
        # M-10 SSRF 防护默认拒绝环回目标；本套件用本机 ThreadingHTTPServer 模拟
        # 远端 manager，走文档化的 REMOTE_HOSTS_ALLOW_LOOPBACK=1 放行路径。
        cls._loopback_patch = patch.object(main, "_REMOTE_HOSTS_ALLOW_LOOPBACK", True)
        cls._loopback_patch.start()

    @classmethod
    def tearDownClass(cls):
        cls._loopback_patch.stop()
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        main.sync_instances = lambda: None
        main.list_profiles = lambda: []
        main.INSTANCES.clear()
        self.tmp = tempfile.mkdtemp(prefix="cdpmgr-it-")
        self.patches = [
            patch.object(main, "API_KEY", ""),
            # 每个测试用独立的 REMOTE_HOSTS 副本：添加主机会原地改写列表，避免污染类状态
            patch.object(main, "REMOTE_HOSTS", list(self.hosts)),
            patch.object(main, "UI_REMOTE_HOSTS", []),
            patch.object(main, "DATA_DIR", Path(self.tmp)),
            patch.object(main, "UI_HOSTS_FILE", Path(self.tmp) / "remote_hosts.json"),
            patch.object(main, "LINK_TOKENS_FILE", Path(self.tmp) / "link_tokens.json"),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()

    def test_hosts_and_aggregated_list(self):
        client = TestClient(main.app)
        r = client.get("/api/hosts")
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.json()["auth_required"])
        self.assertEqual(len(r.json()["hosts"]), 2)

        r = client.get("/api/list")
        self.assertEqual(r.status_code, 200)
        view = r.json()["instances"]["remote-sid"]
        self.assertEqual(view["host"], "B")
        self.assertIn("/remote/B/9222", view["cdp_http_proxy"])

    def test_http_proxy_rewrites_cdp_ws(self):
        client = TestClient(main.app)
        r = client.get("/remote/B/9222/json/version")
        self.assertEqual(r.status_code, 200)
        self.assertIn("/remote/B/9222/devtools/", r.json()["webSocketDebuggerUrl"])

    def test_remote_create(self):
        client = TestClient(main.app)
        r = client.post("/instance/new", json={"host": "B", "browser_mode": "headless"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["sid"], "new-sid")
        self.assertIn("/remote/B/", r.json()["cdp_http_proxy"])

    def test_stop_route_not_shadowed_by_port_proxy(self):
        """回归：/instance/{sid}/stop 不能再被 /{port}/{rest} 抢走返回 422。"""
        client = TestClient(main.app)
        calls = []
        with patch.object(main, "stop_instance", side_effect=lambda sid: calls.append(sid)):
            for path in ("/instance/abc/stop", "/api/instance/abc/stop", "/instance/stop-all"):
                hdr = (_approval_headers(client, "instances.stop_all", "本机全部实例")
                       if path.endswith("stop-all") else None)
                r = client.post(path, headers=hdr)
                self.assertEqual(r.status_code, 200, "%s -> %s" % (path, r.text))
        self.assertIn("abc", calls)

    def test_api_key_guard(self):
        with patch.object(main, "API_KEY", "local-secret"):
            client = TestClient(main.app)
            self.assertEqual(client.get("/api/list").status_code, 401)
            self.assertEqual(
                client.get("/api/list", headers={"X-API-Key": "local-secret"}).status_code, 200
            )
            info = client.get("/api/hosts").json()
            self.assertTrue(info["auth_required"])
            self.assertTrue(info["needs_key"])
            self.assertEqual(info["hosts"], [])
            # noVNC 静态资源免鉴权（返回 404 说明已穿过中间件，未被 401 拦截）
            self.assertNotEqual(client.get("/7901/vnc_lite.html").status_code, 401)
            # 面板自身 JS/CSS 必须免鉴权，否则设置 API_KEY 后脚本 401 → 白屏、
            # 且密钥输入 UI 无法初始化（showKeyMask 在 02-core.js 里）。
            self.assertEqual(client.get("/static/js/00-shared.js").status_code, 200)
            self.assertEqual(client.get("/static/panel.css").status_code, 200)

    def test_panel_add_and_delete_host_via_link(self):
        """面板粘贴连接串（地址|令牌）添加远程主机，再从界面删除。"""
        client = TestClient(main.app)
        r = client.post("/api/hosts", json={"link": self.base + "|remote-secret"})
        self.assertEqual(r.status_code, 200, r.text)
        hid = r.json()["host"]["id"]
        self.assertTrue(hid)
        hosts = {h["id"]: h for h in client.get("/api/hosts").json()["hosts"]}
        self.assertIn(hid, hosts)
        self.assertTrue(hosts[hid]["removable"])
        # 添加后立即可聚合出远端实例（等价于环境变量配置）
        r = client.get("/api/list")
        self.assertEqual(r.status_code, 200)
        self.assertIn("remote-sid", r.json()["instances"])
        # 删除只移除接入关系
        r = client.delete("/api/hosts/" + hid)
        self.assertEqual(r.status_code, 200)
        self.assertNotIn(hid, [h["id"] for h in client.get("/api/hosts").json()["hosts"]])

    def test_panel_add_host_bad_key_rejected(self):
        client = TestClient(main.app)
        r = client.post("/api/hosts", json={"link": self.base + "|wrong-key"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("令牌", r.json()["detail"])

    def test_panel_add_host_bad_link_format(self):
        client = TestClient(main.app)
        r = client.post("/api/hosts", json={"link": "no-pipe-here"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("连接串", r.json()["detail"])

    def test_panel_add_host_unreachable(self):
        client = TestClient(main.app)
        r = client.post("/api/hosts", json={"link": "http://127.0.0.1:1|k"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("无法连接", r.json()["detail"])

    def test_panel_add_host_requires_key_when_api_key_set(self):
        with patch.object(main, "API_KEY", "local-secret"):
            client = TestClient(main.app)
            r = client.post("/api/hosts", json={"link": self.base + "|remote-secret"})
            self.assertEqual(r.status_code, 401)
            r = client.delete("/api/hosts/b")
            self.assertEqual(r.status_code, 401)

    def test_link_token_generate_list_revoke(self):
        client = TestClient(main.app)
        r = client.post("/api/link/token")
        self.assertEqual(r.status_code, 200, r.text)
        tok = r.json()["token"]
        self.assertEqual(len(tok), 48)
        # 令牌能通过本机鉴权（模拟远端面板拿令牌调用本机）
        self.assertTrue(main.key_ok(tok))
        listed = client.get("/api/link/token").json()["tokens"]
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["token"], tok)
        # 吊销后立即失效
        self.assertEqual(client.delete("/api/link/token?token=" + tok).status_code, 200)
        self.assertEqual(client.get("/api/link/token").json()["tokens"], [])
        with patch.object(main, "API_KEY", "secret"):
            self.assertFalse(main.key_ok(tok))
        # 吊销不存在的令牌返回 404
        self.assertEqual(client.delete("/api/link/token?token=" + tok).status_code, 404)

    def test_websocket_key_guard(self):
        from starlette.websockets import WebSocketDisconnect

        with patch.object(main, "API_KEY", "local-secret"):
            client = TestClient(main.app)
            with self.assertRaises(WebSocketDisconnect) as ctx:
                with client.websocket_connect("/ws/cast/abc/def"):
                    pass
            self.assertEqual(ctx.exception.code, 4401)

    def test_websocket_subprotocol_echoed(self):
        """回归测试：noVNC 的 binary 子协议必须被代理回显，否则 VNC 停在 Connecting。"""
        # 造一个最小 WS 应用，复用真实的 accept 逻辑验证 TestClient 能看到回显。
        from fastapi import WebSocket
        from fastapi.testclient import TestClient as TC
        from starlette.applications import Starlette
        from starlette.routing import WebSocketRoute

        async def echo(ws: WebSocket):
            requested = main.ws_requested_subprotocols(ws.headers)
            subprotocol = "binary" if "binary" in requested else (requested[0] if requested else None)
            await ws.accept(subprotocol=subprotocol)
            await ws.send_text("up")
            await ws.close()

        app = Starlette(routes=[WebSocketRoute("/7901/websockify", echo)])
        with TC(app) as client:
            with client.websocket_connect(
                "/7901/websockify", subprotocols=["binary"]
            ) as ws:
                self.assertEqual(ws.accepted_subprotocol, "binary")
                self.assertEqual(ws.receive_text(), "up")


class RemotePanelJsTests(unittest.TestCase):
    """「远程」接入面板的关键 JS 片段，防回归。"""

    @classmethod
    def setUpClass(cls):
        cls.src = read_index_source()  # index.html + app/static/js/*.js 拼接视图

    def test_modal_and_toolbar_button_exist(self):
        self.assertIn('id="remoteMask"', self.src)
        self.assertIn('id="btnRemote"', self.src)
        self.assertIn("function openRemote()", self.src)

    def test_add_remote_host_posts_link(self):
        i = self.src.index("async function addRemoteHost")
        seg = self.src[i:i + 800]
        self.assertIn('"/api/hosts"', seg)
        self.assertIn('"POST"', seg)
        self.assertIn("{ link: link }", seg)

    def test_delete_remote_host_calls_delete_api(self):
        i = self.src.index("async function delRemoteHost")
        seg = self.src[i:i + 700]
        self.assertIn("/api/hosts/", seg)
        self.assertIn('"DELETE"', seg)

    def test_link_token_generate_and_revoke(self):
        i = self.src.index("async function genLinkToken")
        self.assertIn('"/api/link/token"', self.src[i:i + 600])
        i = self.src.index("async function revokeLinkToken")
        seg = self.src[i:i + 700]
        self.assertIn('"/api/link/token"', seg)
        self.assertIn('"DELETE"', seg)
        # 连接串 = 地址|令牌，复制给对方
        self.assertIn("updateSelfConn", self.src)
        self.assertIn('base + "|" + latestLinkToken', self.src)

    def test_panel_refreshes_hosts_and_instances(self):
        i = self.src.index("async function addRemoteHost")
        seg = self.src[i:i + 1300]
        self.assertIn("initHosts()", seg)
        self.assertIn("load()", seg)


class PanelUiStateTests(unittest.TestCase):
    """本轮 UI 改动：密钥按需、监控记忆、实例分组、停止弹窗。"""

    @classmethod
    def setUpClass(cls):
        cls.src = read_index_source()  # index.html + app/static/js/*.js 拼接视图

    def test_api_key_button_hidden_until_required(self):
        self.assertIn('id="btnKey"', self.src)
        # 初始隐藏，服务端确实启用 API_KEY 后才显示
        btn = self.src[self.src.index('id="btnKey"'):self.src.index('id="btnKey"') + 260]
        self.assertIn('style="display:none"', btn)
        i = self.src.index("function updateKeyLabel()")
        self.assertIn('btn.style.display = authRequired ? "" : "none"', self.src[i:i + 400])

    def test_401_reveals_key_entry(self):
        i = self.src.index("async function api(")
        # R2-05 + M-62：401 判定已收敛到共享 requestJson，页面只保留 on401 语义。
        seg = self.src[i:i + 3200]
        self.assertIn("on401: async function", seg)
        self.assertIn("res.status === 401 && ctx.on401", self.src)
        self.assertIn("authRequired = true", seg)
        self.assertIn("updateKeyLabel()", seg)  # 密钥入口仍可见
        self.assertIn("showKeyMask(", seg)
        self.assertIn("await refreshTicket()", seg)
        self.assertIn("notifyTicketExpired()", seg)
        self.assertIn("凭证已过期，请刷新页面", seg)  # 换票失败有明确提示

    def test_manual_refresh_button_removed(self):
        self.assertNotIn('<button onclick="load()">刷新</button>', self.src)
        # 10 秒自动轮询仍在，移除手动按钮不会失去状态刷新
        self.assertIn("setInterval(() => { if (!document.hidden && !bgEcoMode) load(true); }, 10000)", self.src)

    def test_monitor_view_persisted(self):
        self.assertIn('const MONITOR_VIEW_KEY = CDMP_CONST.STORAGE.monitorView;', self.src)
        self.assertIn("pendingMonitorRestore = loadMonitorView();", self.src)
        i = self.src.index("function toggleMonitorView(")
        seg = self.src[i:i + 700]
        self.assertIn("saveMonitorView()", seg)
        self.assertIn('localStorage.setItem(MONITOR_VIEW_KEY', self.src)
        # 首轮数据到位后恢复，且不重复拉数据
        self.assertIn("toggleMonitorView(true, true)", self.src)

    def test_instances_split_into_temp_and_persist_groups(self):
        self.assertIn('const GROUP_STATE_KEY = CDMP_CONST.STORAGE.groups;', self.src)
        self.assertIn('renderInstGroup("temp", "临时实例"', self.src)
        self.assertIn('renderInstGroup("persist", "持久实例"', self.src)
        self.assertNotIn('renderInstGroup("temp", "临时列表"', self.src)
        self.assertIn("i.profile_mode !== \"persistent\"", self.src)
        self.assertIn("i.profile_mode === \"persistent\"", self.src)
        self.assertIn(".inst-group.collapsed .group-body", self.src)
        self.assertIn("function toggleGroup(key)", self.src)
        self.assertIn("localStorage.setItem(GROUP_STATE_KEY", self.src)

    def test_create_and_stop_icons_moved_into_group_heads(self):
        g = self.src.index("const groupBtns = (key, name) =>")
        # 第 13 轮起按钮带 data-i18n-title / data-i18n-aria-label 显式语言标记，代码变长，窗口相应放宽
        gseg = self.src[g:g + 1800]
        for token in ('data-grp-action="create"', 'data-grp-action="stop"',
                      "openCreate(\\'' + key + '\\')", "openStopDialog(\\'' + key + '\\')",
                      '#i-plus', '#i-stop'):
            self.assertIn(token, gseg)
        i = self.src.index('renderInstGroup("temp"')
        self.assertIn('groupBtns("temp", "临时实例")', self.src[i:i + 200])
        j = self.src.index('renderInstGroup("persist"')
        self.assertIn('groupBtns("persist", "持久实例")', self.src[j:j + 200])
        self.assertIn('document.querySelectorAll(".group-head .grp-btn")', self.src)

    def test_create_dialog_locked_to_clicked_group(self):
        i = self.src.index("function openCreate(group)")
        seg = self.src[i:i + 1700]
        for token in ('const persist = group === "persist"',
                      'textContent = persist ? "新建持久实例" : "新建临时实例"',
                      'eph.hidden = persist', 'eph.disabled = persist',
                      '$("createMode").value = "new"', '$("createMode").value = "ephemeral"',
                      'id="createModeEphemeral"'):
            self.assertIn(token, seg if token != 'id="createModeEphemeral"' else self.src)
        self.assertNotIn("function openCreate() {", self.src)

    def test_stop_dialog_scoped_to_clicked_group(self):
        i = self.src.index("function openStopDialog(group)")
        seg = self.src[i:i + 1200]
        for token in ('.filter(i => persist ? i.profile_mode === "persistent" : i.profile_mode !== "persistent")',
                      'textContent = persist ? "停止持久实例" : "停止临时实例"',
                      '默认全选本组全部持久实例', '默认全选本组全部临时实例'):
            self.assertIn(token, seg)
        self.assertNotIn("function openStopDialog() {", self.src)

    def test_stop_dialog_checks_all_with_full_browser_info(self):
        for token in ('id="stopMask"', 'id="stopList"', 'id="stopSelectAll"',
                      "function openStopDialog(group)", "function confirmStopSelected()",
                      'input type="checkbox" data-sid=', "Promise.allSettled"):
            self.assertIn(token, self.src)
        i = self.src.index("function stopItemHtml(i)")
        seg = self.src[i:i + 2200]
        # 复选项必须展示完整信息，而不只是 sid 前缀
        self.assertIn("esc(i.sid)", seg)
        self.assertIn("statusBadge(i)", seg)
        self.assertIn("kernelBadge(i)", seg)
        self.assertIn("profileBadge(i)", seg)
        self.assertIn("i.container_name", seg)
        self.assertIn("i.created_at", seg)
        self.assertIn("i.cdp_http_proxy", seg)
        self.assertIn("i.vnc_port", seg)
        self.assertIn("i.novnc_port", seg)
        # 远端实例也要能按所属主机路由停止
        self.assertIn('"/instance/" + encodeURIComponent(sid)', self.src)


class PanelEcoAndShareTests(unittest.TestCase):
    """后台省流、远程自动刷新、只读分享的静态回归断言。"""

    @classmethod
    def setUpClass(cls):
        cls.src = read_index_source()  # index.html + app/static/js/*.js 拼接视图
        with open(os.path.join(ROOT, "app", "templates", "share.html"), encoding="utf-8") as f:
            cls.share_src = f.read()
        with open(os.path.join(ROOT, "app", "templates", "cast.html"), encoding="utf-8") as f:
            cls.cast_src = f.read()
        cls.main_src = read_main_source()

    def test_remote_panel_refresh_button_removed_and_auto_poll(self):
        i = self.src.index('id="remoteMask"')
        seg = self.src[i:i + 7000]
        self.assertNotIn('onclick="refreshRemotePanel()">刷新', seg)
        self.assertIn("remotePollTimer = setInterval", self.src)
        self.assertIn("}, 3000);", self.src)
        self.assertIn("clearInterval(remotePollTimer)", self.src)
        self.assertIn("每 3 秒自动刷新", self.src)

    def test_background_eco_disconnect_and_instant_restore(self):
        for token in ("let bgEcoMode = false;", "function enterBgEco()", "function leaveBgEco()",
                      'document.addEventListener("visibilitychange"',
                      'window.addEventListener("focus"',
                      "!document.hidden && !bgEcoMode", "state.connect = connect;"):
            self.assertIn(token, self.src)
        # 焦点进入 VNC/cast iframe 会让父窗口 blur，不能据此移除画面、停轮询。
        self.assertNotIn('window.addEventListener("blur", enterBgEco)', self.src)
        i = self.src.index("function enterBgEco()")
        seg = self.src[i:i + 3200]
        self.assertIn("castWs.close()", seg)
        self.assertIn("frameHost", seg)  # iframe 也要移除，VNC 才能真正断流
        j = self.src.index("function leaveBgEco()")
        seg2 = self.src[j:j + 1200]
        self.assertIn("c.connect(0)", seg2)
        self.assertIn("mountFrame(instances[selectedSid])", seg2)

    def test_share_backend_persistence_and_routes(self):
        for token in ('SHARE_FILE = DATA_DIR / "share.json"',
                      "SHARE_TTLS = (3600, 21600, 86400, 604800)",
                      "def share_active(", "def share_allows(",
                      '@app.get("/api/share")', '@app.post("/api/share")',
                      '@app.post("/api/share/renew")', '@app.get("/api/share/view")',
                      '@app.get("/share", response_class=HTMLResponse)',
                      'path == "/api/share/view" and method == "GET"'):
            self.assertIn(token, self.main_src)

    def test_share_ws_is_readonly(self):
        i = self.main_src.index("async def ws_cast(")
        seg = self.main_src[i:i + 1600]
        self.assertIn("readonly_share = share_allows(share_token, sid)", seg)
        self.assertIn("not readonly_share and not key_valid", seg)
        self.assertIn('websocket.query_params.get("readonly", "")', seg)
        j = self.main_src.index('kind = data.get("type")', i)
        self.assertIn('if readonly_share and kind in ("input", "viewport")',
                      self.main_src[j:j + 400])
        # 远端代理必须把 share 换成 readonly=1，否则远端会用 host key 认证成可操控连接
        k = self.main_src.index("async def remote_ws_proxy(")
        seg3 = self.main_src[k:k + 1600]
        self.assertIn("is_share = share_active(share_token)", seg3)
        self.assertIn('query_items.append(("readonly", "1"))', seg3)
        self.assertIn('if k not in ("key", "share", "readonly")', seg3)
        # 远端 WS 端点只从 query 读 key（不读 X-API-Key 头），host key 必须进 query，
        # 否则远端设了 API_KEY 时抓屏/devtools/noVNC 一律 4401。
        self.assertIn('query_items.append(("key", host["key"]))', seg3)

    def test_ws_malformed_frame_guard(self):
        """R4-04：ws_cast / ws_inspect 收到合法 JSON 非对象帧时必须丢弃而非 .get() 崩溃。

        receive_json / json.loads 对数组/字符串/数字/null 不抛异常；若直接 .get()
        会抛 AttributeError 冒泡到外层 except 并关闭整个 CDP 会话。守卫必须在
        .get() 之前，且语义为「丢弃畸形帧 continue」而非断连。
        """
        # ws_cast：从 kind = data.get 往回截取，确认前面紧邻 isinstance(dict) 守卫
        get_i = self.main_src.index('kind = data.get("type")')
        before = self.main_src[get_i - 500:get_i]
        self.assertIn("if not isinstance(data, dict):", before,
                      "ws_cast 守卫必须在 .get() 之前")
        guard_i = before.index("if not isinstance(data, dict):")
        self.assertIn("continue", before[guard_i:guard_i + 60])
        # ws_inspect：从 req.get 往回截取，确认前面紧邻 isinstance(dict) 守卫
        get2_i = self.main_src.index('req.get("type") == "cmd"')
        before2 = self.main_src[get2_i - 500:get2_i]
        self.assertIn("if not isinstance(req, dict):", before2,
                      "ws_inspect 守卫必须在 .get() 之前")
        guard2_i = before2.index("if not isinstance(req, dict):")
        self.assertIn("continue", before2[guard2_i:guard2_i + 60])

    def test_cast_mouse_coords_map_to_real_viewport(self):
        # 画质档会缩小图片；点击必须经「图片像素 -> 真实视口」两步换算，
        # 否则键盘可用但鼠标点不中（旧代码把图片像素直接当 CDP 坐标）。
        for token in ('bindCastInput(canvas, wsRef, sel, viewport)',
                      'const scale = Math.min(r.width / iw, r.height / ih)',
                      'const offX = (r.width - drawW) / 2',
                      'ix * vw / iw', 'iy * vh / ih',
                      'viewport.w = msg.vw', 'viewport.h = msg.vh',
                      'point(ev, dragging)', 'document.addEventListener("mouseup"',
                      'if (!p) return;'):
            self.assertIn(token, self.src)
        self.assertNotIn("canvas.width / r.width", self.src)
        # 后端必须把浏览器真实视口尺寸随帧推送给前端
        for token in ('"Page.getLayoutMetrics"', 'cssLayoutViewport',
                      'metadata.get("deviceWidth")', '"vw": viewport_w',
                      '"vh": viewport_h'):
            self.assertIn(token, self.main_src)

    def test_cast_full_mouse_and_keyboard_input(self):
        # 鼠标功能要对齐 VNC：侧键、组合按钮、修饰键、滚轮缩放都要下发到 CDP。
        i = self.src.index("function bindCastInput(")
        j = self.src.index("function castSig(", i)
        seg = self.src[i:j]
        for token in (
            'n === 3 ? "back" : n === 4 ? "forward"',  # 前进/后退侧键
            'const buttonBits = (n) => n === 2 ? 2 : n === 1 ? 4',
            ': n === 3 ? 8 : n === 4 ? 16 : 1',  # 侧键 buttons 位
            'const mods = (e) =>',  # 修饰键 Alt/Ctrl/Meta/Shift
            'buttons: e.buttons || buttonBits(e.button)',  # 按下保留组合状态
            'buttons: e.buttons, modifiers: mods(e)',  # 释放也带修饰键
            'type: "mousePressed"', 'type: "mouseReleased"', 'type: "mouseMoved"',
            'clickCount: e.detail || 1',  # 单击/双击/三击
            'e.deltaMode === 1 ? 40',  # 行/页滚动量归一
            'deltaX: dx, deltaY: dy',  # 滚轮走 dispatchMouseEvent + 小步长放大
            'pointerType: "mouse"',
            'modifiers: mods(e),\n                });',  # Ctrl+滚轮缩放
            'canvas.addEventListener("auxclick"',  # 中键自动滚动本地拦截
            'canvas.addEventListener("contextmenu"',  # 右键菜单本地拦截
            'modifiers: mods(e),\n                    text:',  # 键盘组合键
        ):
            self.assertIn(token, seg)
        # 所有输入方法必须留在后端白名单里，否则前端发了也被丢弃
        j = self.main_src.index('kind == "input":')
        seg2 = self.main_src[j:j + 700]
        for method in ("Input.dispatchMouseEvent", "Input.dispatchKeyEvent",
                       "Input.insertText", "Input.dispatchWheelEvent"):
            self.assertIn(method, seg2)

    def test_share_admin_ui_drag_and_reorder(self):
        for token in ('id="btnShare"', 'id="shareMask"', 'id="shareDrop"',
                      'id="shareList"', 'id="shareTtl"', "function renderSharePanel()",
                      "function dropToShare(ev)", "function dropOnShareItem(ev, targetSid)",
                      "function dropToMonitor(ev)", "function syncMonitorOrder()",
                      '"/api/share/renew"', 'ondrop="dropToMonitor(event)"',
                      'card.draggable = true', 'draggable="true"'):
            self.assertIn(token, self.src)

    def test_share_card_shows_full_instance_info(self):
        # 分享卡片只显示 sid+主机时多个实例难以区分，须与左侧列表一致显示完整信息。
        i = self.src.index("function shareItemHtml(")
        seg = self.src[i:i + 1400]
        for token in ("statusBadge(i)", "kernelBadge(i)", "profileBadge(i)",
                      'i.debug_port', "i.host_name || i.host", "share-sid", "share-meta"):
            self.assertIn(token, seg)

    def test_share_left_list_excludes_shared_instances(self):
        # 拖进分享区后左侧实例应立即消失，只有未分享的才留在左侧。
        i = self.src.index("function renderSharePanel(")
        seg = self.src[i:i + 1100]
        self.assertIn("const pending = all.filter(i => !chosen.includes(i.sid));", seg)
        self.assertIn('$("shareAllCount").textContent = pending.length', seg)
        self.assertIn("pending.map(i => shareItemHtml(i, false, false))", seg)
        self.assertIn("可分享实例", self.src)

    def test_scrollbars_are_dark_and_unified(self):
        # 深色主题里不应出现浏览器默认的亮色滚动条；管理页与观看页都要有统一样式。
        for src in (self.src, self.share_src):
            self.assertIn("::-webkit-scrollbar-thumb", src)
            self.assertIn("scrollbar-color:", src)
            self.assertIn("--scroll-thumb", src)
        self.assertIn("::-webkit-scrollbar-corner", self.src)
        self.assertIn("::-webkit-scrollbar-corner", self.share_src)

    def test_cast_wheel_event_has_required_type(self):
        # 滚轮必须走 dispatchMouseEvent + type:mouseWheel（Puppeteer/Playwright 同款路径），
        # 旧的 dispatchWheelEvent 在抓屏链路里不生效，已弃用。
        i = self.src.index('// 滚轮走 CDP 的 dispatchMouseEvent')
        seg = self.src[i:i + 520]
        self.assertIn('"Input.dispatchMouseEvent"', seg)
        self.assertIn('type: "mouseWheel"', seg)
        self.assertIn('pointerType: "mouse"', seg)
        self.assertIn("deltaX: dx, deltaY: dy", seg)
        self.assertIn("MIN_STEP = 20", self.src)
        self.assertIn("point(e, true)", self.src)
        # 画面光标用普通箭头，不再是 crosshair。
        self.assertIn("cursor: default;", self.src)
        self.assertNotIn("cursor: crosshair;", self.src)

    def test_tabs_sorted_by_open_order_backend(self):
        # 后端按打开顺序返回标签：新标签追加末尾、切换不改变顺序、关闭后相对顺序不变。
        for token in ('TAB_ORDER_FILE = DATA_DIR / "tab_order.json"',
                      "def sort_targets_by_open_order(sid: str, pages: list)",
                      'ordered_ids = [tid for tid in old if tid in known]',
                      "ordered_ids.extend(reversed(fresh))",
                      "return [known[tid] for tid in ordered_ids]",
                      'return {"targets": sort_targets_by_open_order(sid, pages)}'):
            self.assertIn(token, self.main_src)

    def test_new_tab_auto_switch_and_restore_button(self):
        # 新标签（含脚本弹出）自动切到最新打开的；VNC 同步激活。
        i = self.src.index("async function pollCastTargets(")
        seg = self.src[i:self.src.index("function retryFrame()")]
        self.assertIn("const added = targets.filter(t => !knownIds.has(t.id));", seg)
        self.assertIn("const newest = added[added.length - 1].id;", seg)
        self.assertIn("setPreferredTid(newest)", seg)
        self.assertIn('"/targets/" + encodeURIComponent(newest) + "/activate"', seg)
        # X 直接关闭：closeTargetById 内不应再出现 confirm。
        j = self.src.index("async function closeTargetById(")
        seg2 = self.src[j:j + 1300]
        self.assertNotIn("confirm(", seg2)
        # 恢复上次关闭标签：栈持久化 + 允许连续恢复 + 导航条图标按钮（VNC 共用）。
        for token in ('const CLOSED_TABS_KEY = CDMP_CONST.STORAGE.closedTabs',
                      "function pushClosedTab(sid, url, title)",
                      "async function restoreClosedTab()",
                      "list.pop()", "pushClosedTab(sel.sid, target.url, target.title)",
                      'id="btnRestoreTab"', "#i-restore", "loadClosedTabs();"):
            self.assertIn(token, self.src)

    def test_vnc_auto_switch_toggle_and_screen_lock_restore(self):
        # VNC 新标签自动切换默认关；屏幕锁期间挂起，解锁后恢复用户原状态。
        for token in (
            "autoSwitchTab: s.autoSwitchTab === true",
            "autoSwitchTab: false, quality: suggestQuality()",
            "let autoSwitchBeforeLock = null;",
            "function autoSwitchEnabled()",
            "settings.autoSwitchTab === true && !screenLocked",
            "function toggleAutoSwitchTab()",
            'id="setAutoSwitchTab"',
            'id="btnAutoSwitch"',
            '"自动切:暂停"',
            # 文字按钮不能套 btn-nav（固定 30px 宽会挤成一团）；状态用圆点区分。
            'class="btn-mini btn-nav btn-auto-switch',  # 断言该冲突写法已不存在
        ):
            if token.startswith('class="btn-mini btn-nav btn-auto-switch'):
                self.assertNotIn(token, self.src)
            else:
                self.assertIn(token, self.src)
        for token in (
            '.castbar .btn-auto-switch {',
            'width: auto; height: 28px; padding: 0 10px;',
            '.castbar .btn-auto-switch::before {',
            '.castbar .btn-auto-switch.on::before { background: var(--accent); }',
            '.castbar .btn-auto-switch.paused {',
            'const autoSwitchState = screenLocked ? " paused"',
            'class="btn-mini btn-auto-switch\' + autoSwitchState',
        ):
            self.assertIn(token, self.src)

        # 新标签分支必须受开关约束，且只在 VNC 模式生效。
        i = self.src.index("async function pollCastTargets(")
        seg = self.src[i:self.src.index("function retryFrame()")]
        self.assertIn("if (vncMode && !autoSwitchEnabled())", seg)
        self.assertIn("renderCastBar(sel, true);", seg)
        # 当前标签被外部关掉的兜底激活：屏幕锁期间也跳过。
        self.assertIn("if (!screenLocked) {", seg)

        # 屏幕锁：上锁记录用户原状态，解锁恢复（不写死为开/关）。
        j = self.src.index("function toggleScreenLock()")
        seg2 = self.src[j:j + 1400]
        self.assertIn(
            "if (autoSwitchBeforeLock === null) autoSwitchBeforeLock = settings.autoSwitchTab === true;",
            seg2,
        )
        self.assertIn("settings.autoSwitchTab = autoSwitchBeforeLock;", seg2)
        self.assertIn("autoSwitchBeforeLock = null;", seg2)

        # 手动激活/实例切换时也不在屏幕锁期间抢焦点。
        k = self.src.index("async function mountVncNav(")
        seg3 = self.src[k:k + 1400]
        self.assertIn("if (changed && !screenLocked)", seg3)

    def test_standalone_cast_page(self):
        # 后端 /cast 页面路由：免鉴权打开，数据层各自鉴权。
        self.assertIn('@app.get("/cast", response_class=HTMLResponse)', self.main_src)
        self.assertIn('templates.TemplateResponse(request, "cast.html", {})', self.main_src)
        # 独立抓屏页：纯画面 + 简易导航条，?sid=&tid= 直达，同源继承密钥与设置。
        c = self.cast_src
        self.assertIn("const SID = QS.get(\"sid\") || \"\";", c)
        self.assertIn("const TID_HINT = QS.get(\"tid\") || \"\";", c)
        self.assertIn('localStorage.getItem(KEY_STORAGE)', c)
        self.assertIn('localStorage.getItem(SETTINGS_KEY)', c)
        self.assertIn('QS.get("key")', c)
        # 复用 manager 的抓屏 WS 通道（含画质/方式/节奏参数）。
        self.assertIn('inst.cast_ws || ("/ws/cast/" + inst.sid + "/{tid}")', c)
        self.assertIn('"&mode=" + captureMode + "&snap=" + encodeURIComponent(snapRate)', c)
        # 远端实例：实例级 API 加 /remote/<host> 前缀。
        self.assertIn('function scopeUrl(url)', c)
        self.assertIn('"/remote/" + encodeURIComponent(host) + url', c)
        # 完整鼠标键盘 + 滚轮（走 dispatchMouseEvent + mouseWheel，与 Puppeteer 同路径）。
        self.assertIn('type: "mouseWheel"', c)
        self.assertIn('pointerType: "mouse"', c)
        self.assertIn('Input.dispatchKeyEvent', c)
        self.assertIn('Input.dispatchMouseEvent', c)
        self.assertIn('const MIN_STEP = 20;', c)
        # 简易导航条：标签切换/关闭、地址栏、前进后退、刷新。
        for token in (
            'id="tabRow"', 'id="navRow"', 'id="castUrl"',
            'function switchTarget(id)', 'function closeTarget(id)',
            'function navigate(raw)', 'function reloadPage()', 'function historyStep(delta)',
            'Page.getNavigationHistory', 'Page.navigateToHistoryEntry',
            'function newTarget()', 'function refreshTargets()',
        ):
            self.assertIn(token, c)
        # 无屏幕锁等管理页专有控件：独立页是纯观看 + 操控画面，不介入脚本前台。
        self.assertNotIn("screenLocked", c)

    def test_cast_frame_drawing_no_flicker(self):
        # Cast 模式两路帧尺寸不同：screencast 按画质档缩放（960x540/1280x720），
        # captureScreenshot 保底帧是原始视口（1920x1080）。旧前端每帧按图片尺寸
        # 重设 canvas，重设会先清空画布露出深色背景 → 周期性黑闪；异步 Image
        # onload 还会让旧帧后画覆盖新帧。三处绘制统一改为：帧序号丢弃过期帧，
        # canvas 只在宽高比真正变化时重设，其余帧缩放绘制。三处绘制都要覆盖：
        # 管理页、独立抓屏页、只读分享页（分享页也走 mode=cast，之前漏修会闪）。
        for src, label in ((self.src, "index.html"), (self.cast_src, "cast.html"),
                           (self.share_src, "share.html")):
            self.assertIn("frameSeq", src, label)
            self.assertIn("drawnSeq", src, label)
            self.assertIn("seq <= drawnSeq", src, label)
            self.assertIn("Math.abs(ratio - cw / ch) > 0.02", src, label)
            self.assertIn("drawImage(img, 0, 0, canvas.width, canvas.height)", src, label)
            self.assertNotIn("canvas.width !== img.width || canvas.height !== img.height", src, label)
        # 管理页两处各自维护序号：主抓屏是挂载级变量，监控是每张卡片 state 上的字段。
        self.assertIn("let frameSeq = 0, drawnSeq = 0;", self.src)
        self.assertIn("frameSeq: 0, drawnSeq: 0", self.src)
        self.assertIn("++state.frameSeq", self.src)
        self.assertIn("seq <= state.drawnSeq", self.src)

    def test_audit_fixes_cast_auth_remote_key_and_lifecycle(self):
        # 1) /cast 页面与首页/分享页一样免鉴权打开：路由注释、鉴权白名单必须一致。
        #    数据层（/api/list、/api/instance/*/cmd、/ws/cast）仍各自鉴权。
        #    逐项核对白名单内容，不写死整行字面量，避免后续新增路由再次误伤。
        wl_lines = [l for l in self.main_src.splitlines()
                    if "if path in (" in l and '"/api/health"' in l]
        self.assertTrue(wl_lines, "未找到 auth_exempt 的页面白名单行")
        wl = wl_lines[0]
        for p in ("/", "/api/health", "/share", "/cast", "/devtools"):
            self.assertIn('"%s"' % p, wl, p + " 必须保持免鉴权")
        # 新增的低暴露抓包页同样免鉴权；页面本身不含凭据，数据层各自鉴权。
        self.assertIn('"/quiet"', wl)

        # 2) 后台 CDP 监控线程整轮 try/except：Docker 偶发异常不能让线程永久死亡。
        i = self.main_src.index("def cdp_monitor_loop():")
        seg = self.main_src[i:i + 2600]
        self.assertIn("while True:", seg)
        self.assertIn("try:", seg)
        self.assertIn("[CDP 监控] 本轮探测异常，8 秒后重试: %s", seg)
        self.assertIn("time.sleep(8)", seg)

        # 3) 独立抓屏页：地址栏是静态 DOM，轮询只改值不重建；输入中不被冲掉。
        c = self.cast_src
        self.assertIn('<input class="url" id="castUrl"', c)
        self.assertIn('if (document.activeElement !== urlBox) urlBox.value = cur.url || "";', c)
        self.assertNotIn('$("navRow").innerHTML', c)
        # M-52：断线指数退避 1/2/4/8/16s（上限 30s），成功后 onopen 归零。
        self.assertIn("function connect(attempt)", c)
        self.assertIn("let curAttempt = Number(attempt) || 0", c)
        self.assertIn("if (curAttempt < 5)", c)  # 重连仍有上限
        self.assertIn("1000 * (1 << curAttempt)", c)
        self.assertIn("const delay = Math.min(30000, 1000 * (1 << curAttempt));", c)
        self.assertIn("setTimeout(() => { if (myGen === gen) connect(curAttempt + 1); }, delay);", c)
        self.assertIn('curAttempt = 0; setState("实时", "live");', c)

        # 4) 管理页 document mouseup 监听可解绑：重挂载前移除，避免切换实例累积。
        self.assertIn("let castDocMouseup = null;", self.src)
        self.assertIn('document.removeEventListener("mouseup", castDocMouseup)', self.src)
        self.assertIn('document.addEventListener("mouseup", castDocMouseup)', self.src)

        # 5) HTTP fetch 只带 X-API-Key 头，不再把密钥拼进 URL（WS/脚本展示除外）。
        #    M-62：面板 API 走 CDMP_SHARED.requestJson，鉴权头由共享层统一拼接。
        self.assertNotIn('fetch(keyQuery("/api/hosts")', self.src)
        self.assertNotIn('fetch(keyQuery("/api/link/token")', self.src)
        for token in (
            'fetch("/api/hosts", { headers: authHeaders() })',
            'fetch("/api/link/token", { headers: authHeaders() })',
            'CDMP_SHARED.requestJson(url, options, timeoutMs',
            'headers: { ...((options || {}).headers || {}), ...authHeaders(ctx.apiKey) }',
        ):
            self.assertIn(token, self.src)

        # 6) CDP 信息弹窗/脚本库三处 JSON 读取统一走 cdpFetch：同源代理带 X-API-Key
        #    （/json/* 不在鉴权白名单），跨源直连不带（避免 CORS 破坏旧回退）。
        #    密钥模式下不能再出现裸 fetch，否则「页面 UA」正常而「原始值」全 401。
        self.assertIn("async function cdpFetch(url)", self.src)
        self.assertIn("new URL(url, location.href).origin === location.origin", self.src)
        self.assertIn("fetch(url, sameOrigin ? { headers: authHeaders() } : {})", self.src)
        for token in (
            'cdpFetch(base + "/json/version")',        # copyBrowserWs
            'cdpFetch(cdpRootOf(i) + "/json/version")',  # refreshCdpInfo
            'cdpFetch(cdpRootOf(sel) + "/json/list")',   # copyCurrentPageWs
            'cdpFetch(cdpRootOf(sel) + "/json/version")',  # loadSnippetWs
        ):
            self.assertIn(token, self.src)
        for bare in (
            'await fetch(base + "/json/version")',
            'await fetch(cdpRootOf(i) + "/json/version")',
            'await fetch(cdpRootOf(sel) + "/json/list")',
            'await fetch(cdpRootOf(sel) + "/json/version")',
        ):
            self.assertNotIn(bare, self.src)

    def test_snippet_modal_width_overrides_base_panel(self):
        # 脚本弹窗要宽于 .panel 基类(440px)。基类规则在文件后面定义，特异性相同会覆盖，
        # 因此必须用 .panel.snippet-panel 提高特异性，并显式给 max-width 覆盖 92vw。
        self.assertIn(".panel.snippet-panel { width: min(1280px, 96vw); max-width: 96vw; }", self.src)
        self.assertNotIn("\n        .snippet-panel { width: min(1280px, 96vw); }", self.src)
        # 窄屏断点里同样要提高特异性，否则仍被基类的 440px 压住。
        self.assertIn(".panel.snippet-panel { width: 96vw; }", self.src)

    def test_detail_cdp_quick_links_and_current_page(self):
        # 原「新窗口打开」→「当前网页」已按用户要求移除：详情栏只留画面直达按钮。
        # 「CDP 信息」仍在左侧实例列表项右上角，不再把 JSON 当画面入口。
        self.assertNotIn("function currentPageUrl()", self.src)
        self.assertNotIn("function openCurrentPage()", self.src)
        self.assertNotIn('">当前网页 ↗</button>', self.src)
        self.assertNotIn('>新窗口打开</a>', self.src)
        # 详情栏只留一个画面按钮：没有下拉、没有笼统的「画面」主按钮，文字与点击都跟
        # 当前模式走（mode === "vnc" 显示 VNC画面、否则抓屏画面），且无空格。
        self.assertNotIn('class="view-group" id="viewGroup"', self.src)
        self.assertNotIn("function toggleViewMenu(ev)", self.src)
        self.assertNotIn("function openDefaultView()", self.src)
        self.assertNotIn('onclick="toggleViewMenu(event)"', self.src)
        self.assertNotIn("'画面 ↗</button>'", self.src)
        self.assertIn(">VNC画面 ↗</button>", self.src)
        self.assertIn(">抓屏画面 ↗</button>", self.src)
        self.assertNotIn(">VNC 画面 ↗</button>", self.src)
        self.assertNotIn(">桌面画面 ↗</button>", self.src)
        self.assertNotIn(">网页画面 ↗</button>", self.src)
        self.assertIn('mode === CDMP_CONST.PREVIEW_VNC && vncUrl(sel)', self.src)
        # VNC 画面：VNC 模式下渲染，打开 noVNC 地址。
        self.assertIn("function openVncPage()", self.src)
        self.assertIn('onclick="openVncPage()"', self.src)
        # 抓屏画面：打开独立 /cast?sid=..&tid=.. 页面，不再走管理页 ?preview=cast 直达。
        self.assertIn("function openCastPage()", self.src)
        self.assertIn('onclick="openCastPage()"', self.src)
        self.assertIn('window.open(base + "/cast" + q, "_blank", "noopener");', self.src)
        self.assertNotIn("function castPageQuery(sel)", self.src)
        self.assertNotIn('"&preview=cast"', self.src)
        self.assertNotIn('q.delete("sid"); q.delete("tid"); q.delete("preview")', self.src)
        # 远端实例跳到那台主机自己的面板（不是当前面板经代理）：从 hosts 按 host id 取 base。
        self.assertIn("function instancePanelBase(i)", self.src)
        self.assertIn('const h = (hosts || []).find(x => x.id === i.host);', self.src)
        self.assertIn("const base = instancePanelBase(sel) || location.origin;", self.src)
        # 实例列表项主机 badge 可点跳对端面板，点链接不触发选中实例。
        self.assertIn('class="badge host badge-host-link"', self.src)
        self.assertIn("esc(instancePanelBase(i) + \"/\")", self.src)
        self.assertIn('a.badge-host-link:hover', self.src)
        # CDP 信息移到左侧实例列表项右上角（红框位置），点它不切换当前实例。
        self.assertIn("function cdpVersionUrl(i)", self.src)
        self.assertIn('class="inst-cdp-link"', self.src)
        self.assertIn("openCdpInfo(", self.src)
        self.assertNotIn('title="浏览器版本与 webSocketDebuggerUrl">CDP 信息 ↗</a>', self.src)

        # 详情栏第二行快捷链接：版本 / 标签 / 协议 / 文档 / WS 复制。
        # VNC 直达与 noVNC 画面两个链接已删，入口由随模式变化的画面按钮承担。
        for token in (
            'class="detail-links"',
            '{ label: "版本信息 ↗", url: versionUrl',
            'cdpRoot + "/json/list"',
            'cdpRoot + "/json/protocol"',
            "chromedevtools.github.io/devtools-protocol",
            'fn: "copyBrowserWs()"',
            "async function copyBrowserWs()",
            "data.webSocketDebuggerUrl",
        ):
            self.assertIn(token, self.src)
        self.assertNotIn('{ label: "VNC 直达"', self.src)
        self.assertNotIn('{ label: "noVNC 画面"', self.src)
        self.assertNotIn("sel.vnc_url_proxy || sel.vnc_url || \"\"", self.src)

    def test_cdp_info_panel_and_script_copy(self):
        # CDP 信息弹窗：结构化展示 /json/version，每项可复制，不再跳原始 JSON。
        for token in (
            'id="cdpInfoMask"', 'id="cdpInfoBody"',
            "async function openCdpInfo(sid)", "async function refreshCdpInfo()",
            "function closeCdpInfo()", "cdp-info-row",
            'd["Protocol-Version"]', 'd["User-Agent"]', 'd["V8-Version"]',
            'd["WebKit-Version"]', "d.webSocketDebuggerUrl", "copyTextValue(",
        ):
            self.assertIn(token, self.src)
        # 原始身份标注「·原始」+ 页面 UA 一行：用 Runtime.evaluate 读 navigator.userAgent，
        # 显示 [已伪装]/[未伪装]，让「进程原始值含 HeadlessChrome」不再被误读成伪装失败。
        for token in (
            "浏览器·原始", "UA·原始", "cdpPageUa", "async function refreshPageUa(sid, gen)",
            "cdpInfoGen", "gen !== cdpInfoGen", 't.type === "page"',
            '"Runtime.evaluate"', '"navigator.userAgent"', "returnByValue: true",
            "r.result.result.value", "[已伪装]", "[未伪装]", "/HeadlessChrome/i.test(ua)",
            '"/api/instance/" + encodeURIComponent(sid) + "/cmd"',
        ):
            self.assertIn(token, self.src)

        # 当前页 WS：代理重写后的 WS + 自动附加 API_KEY。
        for token in (
            "function cdpRootOf(i)",
            "async function copyTextValue(text, label)",
            "async function copyCurrentPageWs()",
            '"/json/list"',
            "t.webSocketDebuggerUrl || t.wssUrl || t.wsUrl",
        ):
            self.assertIn(token, self.src)
        self.assertNotIn("withKey(", self.src)  # 曾经的 bug：未定义的 withKey

    def test_script_snippet_panel_curlconverter_style(self):
        # 脚本代码生成弹窗：类 curlconverter，选库实时生成连接代码，自动附 API_KEY。
        for token in (
            'id="snippetMask"', 'id="snippetWs"', 'id="snippetLibs"',
            'id="snippetCode"', 'id="snippetNote"', 'id="snippetSid"',
            "function openSnippet()", "function closeSnippet()",
            "async function loadSnippetWs()", "async function copySnippetWs()",
            "function renderSnippetLibs()", "function selectSnippetLib(key)",
            "function renderSnippetCode()", "async function copySnippetCode()",
            "const SNIPPET_LIBS = [",
            # 五个库都在列表里
            'key: "pydoll"', 'key: "websocket"', 'key: "playwright"',
            'key: "nodriver"', 'key: "drission"',
            # 各库的关键 API 片段
            "from pydoll.sync import Chrome", "browser.connect(WS)",
            "import json, websocket", "websocket.create_connection(WS)",
            "from playwright.sync_api import sync_playwright",
            "p.chromium.connect_over_cdp(WS)",
            "import nodriver as uc", "await uc.connect(WS)",
            "from DrissionPage import Chromium",
            # WS 自动附 key：修复用现成的 keyQuery，不再有未定义的 withKey
            "$(\"snippetWs\").value = keyQuery(ws)",
            "fn: \"openSnippet()\"", "oninput=\"renderSnippetCode()\"",
        ):
            self.assertIn(token, self.src)

    def test_remote_profiles_listed_sorted_filtered_and_deletable(self):
        # 左侧「持久用户目录」并入各远端主机的目录：本机在前、远端在后，
        # 各自按 created 倒序；受顶部主机筛选器约束；可删除远端目录。
        s = self.src
        for token in (
            "let remoteProfiles = []",
            "async function loadRemoteProfiles(force = false, onlyHost = null)",
            '"/remote/" + encodeURIComponent(h.id) + "/api/profiles"',
            "remoteProfilesBusy",  # 防并发，低频拉取不叠请求
            "const allProfiles = profiles.map",
            ".concat(remoteProfiles)",
            "hostFilter === \"all\" ?",  # 与实例同一筛选器
            "String(b.created || \"\").localeCompare(String(a.created || \"\"))",
            "esc(p.host_name || p.host)",  # 远端条目显示所属主机
            "jsArg(p.host)",  # 删除带上 host，区分本机/远端
        ):
            self.assertIn(token, s)
        # 删除：远端走 /remote/<host>/profile/<name> 的 DELETE 代理，本机走原路径。
        self.assertIn("async function deleteProfile(name, host)", s)
        self.assertIn('"/remote/" + encodeURIComponent(host) + "/profile/" + encodeURIComponent(name)', s)
        self.assertIn('await loadRemoteProfiles(true, isRemote ? host : null)', s)  # force：删除后按主机主动刷新
        # 删除前实时复核远端实例的 used_by：远端走 /remote/<host>/api/profiles
        # 读那台主机自己的实例表，占用则拦截、不发 DELETE；后端 409 兜底。
        self.assertIn('const listUrl = isRemote', s)
        self.assertIn('"/remote/" + encodeURIComponent(host) + "/api/profiles"', s)
        self.assertIn("if (cur && cur.used_by)", s)
        self.assertIn("正在使用该目录，请先停止实例再删除", s)
        # 远端目录拉取与 10 秒实例轮询解耦，另有 60 秒独立定时器。
        # M-57：定时器统一在 startBgPollTimers() 里登记句柄，语义不变。
        self.assertIn("setInterval(() => { if (!document.hidden && !bgEcoMode) loadRemoteProfiles(); }, 60000)", s)
        self.assertIn("function startBgPollTimers()", s)
        self.assertIn("window.addEventListener(\"beforeunload\", stopBgPollTimers)", s)
        # 隐藏（visibilitychange）时暂停定时轮询，保留原本「后台不空转」意图。
        i = s.index("function enterBgEco()")
        self.assertIn("stopBgPollTimers();", s[i:i + 400])
        # 「复用已有持久目录」下拉跟随目标主机：本机列 profiles，远端列那台主机的
        # remoteProfiles；不能像以前那样只列本机（选远程时永远「无可用目录」）。
        seg = s[s.index("async function refreshReuseOptions()"):s.index("async function confirmCreate()")]
        self.assertIn('host === CDMP_CONST.HOST_LOCAL', seg)
        self.assertIn("pool = profiles.filter(p => !p.used_by)", seg)
        self.assertIn("remoteProfiles.filter(p => p.host === host && !p.used_by)", seg)
        self.assertIn('onchange="onCreateHostChange()"', s)
        # 后端通用远端代理必须放行 DELETE，否则远端删除会 405。
        self.assertIn('methods=["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"]', self.main_src)

    def test_viewer_page_is_readonly_with_grid_and_zoom(self):
        for token in ('id="grid"', 'id="large"', "function openLarge(sid)",
                      "function closeLarge()", 'wsUrl(inst, "monitor")',
                      'wsUrl(inst, "low")', "&mode=cast&share=",
                      "tickExpire", "只读画面"):
            self.assertIn(token, self.share_src)
        # 观看端绝不绑定输入事件、导航或管理控件
        for bad in ("dispatchMouseEvent", "dispatchKeyEvent", "Input.insertText",
                    "castSend(", "stopAll(", "openCreate("):
            self.assertNotIn(bad, self.share_src)


class WebConfirmAndRemoteUsageTests(unittest.TestCase):
    """网页内确认弹窗替代原生 confirm；远程目录占用状态即时显示。"""

    @classmethod
    def setUpClass(cls):
        cls.src = read_index_source()  # index.html + app/static/js/*.js 拼接视图

    def test_native_confirm_fully_replaced(self):
        s = self.src
        # 不允许任何浏览器原生 confirm 残留（含 window.confirm）。
        self.assertNotIn("confirm(", s)
        self.assertNotIn("window.confirm", s)
        # 统一网页弹窗：ask() 返回 Promise，resolveAsk() 结算。
        self.assertIn('id="askMask"', s)
        self.assertIn("function ask(message, opts = {})", s)
        self.assertIn("function resolveAsk(value)", s)
        self.assertIn("return new Promise(resolve => { askResolver = resolve; })", s)
        self.assertIn("onclick=\"if(event.target===this) resolveAsk(false)\"", s)
        self.assertIn('class="ask-body"', s)
        self.assertIn("white-space: pre-wrap", s)

    def test_all_confirm_sites_use_await_ask(self):
        s = self.src
        # 5 处确认全部改为 await ask(...)，危险操作带 danger/okText。
        self.assertIn('if (!await ask("删除远程主机 "', s)
        self.assertIn('if (!await ask("吊销该令牌？', s)
        self.assertIn('if (!await ask("确定删除持久目录「"', s)
        self.assertIn('if (!await ask("重置后旧链接立即失效', s)
        self.assertIn("proceed = await ask(", s)
        self.assertIn('title: "删除持久目录"', s)

    def test_remote_used_by_backfilled_from_instances(self):
        s = self.src
        seg = s[s.index("async function loadRemoteProfiles(force = false, onlyHost = null)"):s.index("async function load(")]
        self.assertIn("const busyNames = {}", seg)
        self.assertIn("ins.profile_mode === \"persistent\" && ins.profile_name", seg)
        self.assertIn("used_by: p.used_by || busyNames[p.name] || null", seg)

    def test_remote_profiles_refreshed_on_create_and_stop(self):
        s = self.src
        # 创建远端实例后主动刷新，否则「使用中」要等 60 秒轮询。
        create_seg = s[s.index("closeCreate();"):s.index("async function loadRemoteProfiles") ]
        self.assertIn('if (createHost !== CDMP_CONST.HOST_LOCAL) await loadRemoteProfiles(true, createHost)', create_seg)
        stop_seg = s[s.index("async function stop(sid)"):s.index("async function confirmStopSelected()")]
        self.assertIn("const stoppedHost = (instances[sid] || {}).host || CDMP_CONST.HOST_LOCAL", stop_seg)
        self.assertIn('if (stoppedHost !== CDMP_CONST.HOST_LOCAL) await loadRemoteProfiles(true, stoppedHost)', stop_seg)
        bulk_seg = s[s.index("async function confirmStopSelected()"):s.index("// ---- 只读分享")]
        self.assertIn("const remoteHosts = new Set(", bulk_seg)
        self.assertIn("for (const h of remoteHosts) await loadRemoteProfiles(true, h);", bulk_seg)


class ProfileSafetyAndMigrationTests(unittest.TestCase):
    """持久目录：创建/删除占用检查、离线提示、导入迁移、徽标跳转。"""

    @classmethod
    def setUpClass(cls):
        cls.src = read_index_source()  # index.html + app/static/js/*.js 拼接视图
        cls.main_src = read_main_source()

    def test_create_rejects_reusing_busy_profile_backend(self):
        m = self.main_src
        # 专用异常区分占用（409），不被 new_instance 的泛化 catch 吞成 500。
        self.assertIn("class ProfileInUseError(RuntimeError):", m)
        # 检查必须在持锁分配端口前，避免并发请求都通过后挂同一卷。
        self.assertIn("if persistent:", m)
        self.assertIn('item.get("profile_name") == target', m)
        self.assertIn("raise ProfileInUseError(", m)
        self.assertIn("except ProfileInUseError as e:", m)
        self.assertIn("raise HTTPException(status_code=409, detail=str(e))", m)
        # 远端转发时透传 409。
        self.assertIn("except urllib.error.HTTPError as e:", m)
        self.assertIn("if e.code == 409:", m)

    def test_create_rechecks_busy_profile_frontend(self):
        s = self.src
        self.assertIn('if (profileMode === "persistent") {', s)
        self.assertIn("正在使用该目录，请先停止实例再复用", s)
        # 复核失败不阻止创建，靠后端 409 兜底。
        self.assertIn("复核失败不阻止创建", s)

    def test_remote_offline_not_shown_as_empty(self):
        s = self.src
        self.assertIn("let remoteProfileFail = {}", s)
        self.assertIn("remoteProfileFail[h.id] = true", s)
        self.assertIn("remoteProfileFail[h.id] = false", s)
        self.assertIn("目录无法获取（离线/未授权）", s)
        self.assertIn("profile-offline", s)

    def test_forced_remote_refresh_queues_when_busy(self):
        s = self.src
        self.assertIn("let remoteProfilesQueued = new Set();", s)
        self.assertIn("remoteProfilesQueued.add(onlyHost || \"all\");", s)
        self.assertIn("if (remoteProfilesQueued.size)", s)
        # 删除与导入后的主动刷新都走 force（按主机精确）。
        self.assertIn("await loadRemoteProfiles(true, isRemote ? host : null)", s)

    def test_delete_toast_names_remote_host(self):
        s = self.src
        self.assertIn('"远端主机 " + hostName + " 的目录「" + name + "」已删除"', s)

    def test_profile_export_import_backend(self):
        m = self.main_src
        # 导出用 get_archive + 只读挂卷，占用时拒绝导出；导入用 put_archive 解包。
        self.assertIn("def export_profile_bytes(name: str) -> bytes:", m)
        self.assertIn('"bind": "/data", "mode": "ro"', m)
        self.assertIn("tmp.get_archive(\"/data\")", m)
        self.assertIn("def import_profile_bytes(name: str, raw: bytes) -> bool:", m)
        self.assertIn("tmp.put_archive(\"/\", io.BytesIO(raw))", m)
        # 卷名与 label 按本机 MANAGER_ID 重建，面板才能列出并复用。
        self.assertIn("PROFILE_OWNER_LABEL: MANAGER_ID", m)
        self.assertIn('"cdp.profile.name": name', m)
        # 解包失败回滚半个卷。
        self.assertIn("volume.remove(force=True)", m)
        # 三个路由。
        self.assertIn('@app.get("/profile/{name}/export")', m)
        self.assertIn('@app.post("/profile/import")', m)
        self.assertIn('@app.delete("/profile/{name}")', m)
        # 导出/导入端点在鉴权中间件里不豁免（会走 API_KEY）。
        self.assertNotIn('"/profile/import"', m[m.index("def auth_exempt"):m.index("def auth_exempt") + 900])

    def test_import_modal_defaults_name_and_detects_duplicate(self):
        s = self.src
        self.assertIn('id="importMask"', s)
        self.assertIn('id="importName"', s)
        self.assertIn('id="btnConfirmImport"', s)
        self.assertIn("function openImportProfile(host, source)", s)
        self.assertIn("$(\"importName\").value = source", s)  # 默认沿用远端名字
        self.assertIn("function checkImportName()", s)
        self.assertIn("const dup = (profiles || []).some(p => p.name === name)", s)
        self.assertIn("请换一个名字", s)
        self.assertIn("btn.disabled = true", s)
        self.assertIn("async function confirmImportProfile()", s)
        self.assertIn('method: "POST"', s)
        self.assertIn('"/profile/import"', s)
        self.assertIn("source_name: importCtx.source", s)

    def test_profile_section_collapsible_and_persisted(self):
        s = self.src
        self.assertIn('id="profileHead" onclick="toggleProfiles()"', s)
        self.assertIn('id="profileList"', s)
        self.assertIn("function toggleProfiles()", s)
        self.assertIn("function applyProfilesCollapse()", s)
        self.assertIn("groupsCollapsed.profiles = !groupsCollapsed.profiles", s)
        self.assertIn("profiles: v.profiles === true", s)  # 刷新后保持
        self.assertIn("applyProfilesCollapse();", s)  # 首屏套用
        self.assertIn(".side-head.second.collapsed .head-chev", s)
        self.assertIn("#profileList.collapsed { display: none; }", s)

    def test_reuse_dropdown_follows_target_host(self):
        s = self.src
        # 复现：选远程主机后「复用已有持久目录」下拉为空。修复点是下拉跟随目标主机。
        self.assertIn("async function refreshReuseOptions()", s)
        seg = s[s.index("async function refreshReuseOptions()"):s.index("async function confirmCreate()")]
        self.assertIn('$("createHost") ? $("createHost").value : CDMP_CONST.HOST_LOCAL', seg)
        self.assertIn("remoteProfiles.filter(p => p.host === host && !p.used_by)", seg)
        self.assertIn("await loadRemoteProfiles()", seg)  # 首次切主机主动拉取
        self.assertIn('id="reuseHint"', s)
        self.assertIn("onchange=\"onCreateHostChange()\"", s)
        self.assertIn("refreshReuseOptions()", s[s.index("function onCreateHostChange()"):s.index("function onCreateHostChange()") + 500])
        # 后端创建时 host 来自 createHost，确认远端目录由远端 manager 自己挂载。
        self.assertIn("host: createHost,", s)

    def test_used_by_badge_jumps_to_instance(self):
        s = self.src
        self.assertIn("function jumpToInstance(sid)", s)
        self.assertIn("badge-jump", s)
        self.assertIn("' data-sid=\"' + esc(i.sid) + '\"'", s)  # 实例项加 data-sid 锚点
        self.assertIn("scrollIntoView", s)
        self.assertIn("groupsCollapsed[gkey] = false", s)
        self.assertIn("hostFilter = owner", s)

    def test_instance_usage_change_refreshes_only_that_host(self):
        """实例占用变化 → load() 自动只刷新对应主机的持久目录。"""
        s = self.src
        # 快照按主机记录 目录名->sid，只有持久实例计入。
        self.assertIn("let lastProfileUsage = null;", s)
        self.assertIn("function profileUsageSnapshot()", s)
        self.assertIn('if (ins.profile_mode !== "persistent" || !ins.profile_name) continue;', s)
        self.assertIn("function hostsWithUsageChange(prev, cur)", s)
        # 首轮跳过，避免与初始化全量拉取重复。
        self.assertIn("if (prev === null) return [];", s)
        # load() 拉到实例后对比快照，变化的主机触发按主机刷新。
        seg = s[s.index("const usageSnap = profileUsageSnapshot()"):
                s.index("const usageSnap = profileUsageSnapshot()") + 500]
        self.assertIn("hostsWithUsageChange(lastProfileUsage, usageSnap)", seg)
        self.assertIn("lastProfileUsage = usageSnap", seg)
        self.assertIn("loadRemoteProfiles(true, h)", seg)

    def test_remote_profile_refresh_supports_single_host_and_queue(self):
        """远端目录刷新支持只刷一台、按主机排队、保留其他主机数据。"""
        s = self.src
        self.assertIn("async function loadRemoteProfiles(force = false, onlyHost = null)", s)
        # 排队按主机集合，不是单个布尔。
        self.assertIn("let remoteProfilesQueued = new Set();", s)
        self.assertIn("remoteProfilesQueued.add(onlyHost || \"all\");", s)
        # onlyHost 时只替换该主机条目、保留其余主机。
        self.assertIn("remoteProfiles = remoteProfiles.filter(p => p.host !== onlyHost).concat(...results);", s)
        # 写操作后按主机精确刷新（不再全量）。
        self.assertIn("loadRemoteProfiles(true, stoppedHost)", s)
        self.assertIn("loadRemoteProfiles(true, createHost)", s)
        self.assertIn("loadRemoteProfiles(true, isRemote ? host : null)", s)

    def test_batch_stop_collects_remote_hosts_before_load(self):
        """批量停止在 load() 移除实例前先记下远端主机，避免 host 取成 local。"""
        s = self.src
        seg = s[s.index("async function confirmStopSelected()"):
                s.index("// ---- 只读分享")]
        self.assertIn("const remoteHosts = new Set(", seg)
        self.assertIn(".filter(h => h !== CDMP_CONST.HOST_LOCAL)", seg)
        self.assertIn("for (const h of remoteHosts) await loadRemoteProfiles(true, h);", seg)


class TabOrderTests(unittest.TestCase):
    """标签打开顺序：新标签追加末尾，切换不动，关闭后相对顺序保持。"""

    def setUp(self):
        self.saved = dict(main.TAB_ORDER)

    def tearDown(self):
        main.TAB_ORDER.clear()
        main.TAB_ORDER.update(self.saved)

    def test_open_order_and_close(self):
        sid = "test-tab-order"
        main.TAB_ORDER[sid] = []
        with patch.object(main, "save_tab_order", return_value=True):
            p = lambda tid: {"id": tid, "title": tid, "url": "", "type": "page"}
            # CDP 常把最近激活放最前；首次调用反转后 oldest 在左。
            got = main.sort_targets_by_open_order(sid, [p("c"), p("a"), p("b")])
            self.assertEqual([t["id"] for t in got], ["b", "a", "c"])
            # 切换顺序（CDP 顺序变了）不改变已知标签的相对位置
            got = main.sort_targets_by_open_order(sid, [p("a"), p("c"), p("b")])
            self.assertEqual([t["id"] for t in got], ["b", "a", "c"])
            # 新弹出的标签追加到最右
            got = main.sort_targets_by_open_order(sid, [p("d"), p("a"), p("c"), p("b")])
            self.assertEqual([t["id"] for t in got], ["b", "a", "c", "d"])
            # 关闭一个后其余相对顺序不变
            got = main.sort_targets_by_open_order(sid, [p("d"), p("c"), p("b")])
            self.assertEqual([t["id"] for t in got], ["b", "c", "d"])

    def test_api_targets_marks_browser_active_page(self):
        """CDP /json/list 首项是浏览器前台标签，返回给前端用于同步导航条选中态。"""
        sid = "test-tab-active"
        main.TAB_ORDER[sid] = ["home", "old"]
        raw = [
            {"id": "hot", "title": "热点_百度搜索", "url": "https://www.baidu.com/s?wd=hot", "type": "page"},
            {"id": "home", "title": "百度一下", "url": "https://www.baidu.com/", "type": "page"},
            {"id": "old", "title": "旧页", "url": "https://example.test/", "type": "page"},
            {"id": "devtools", "title": "devtools", "url": "", "type": "other"},
            "garbage", None,
        ]
        with patch.object(main, "cdp_http", return_value=raw) as m, \
             patch.object(main, "save_tab_order", return_value=True):
            res = asyncio.run(main.api_targets(sid))
        m.assert_called_once()
        self.assertEqual([t["id"] for t in res["targets"]], ["home", "old", "hot"])
        self.assertEqual([t.get("active") for t in res["targets"]], [False, False, True])
        self.assertEqual([t["id"] for t in res["targets"] if t.get("active")], ["hot"])


class ExtendedFeaturesTests(unittest.TestCase):
    """方向一~四：CDP 产品化 / 自动化 / 运维 / 安全协作。"""

    @classmethod
    def setUpClass(cls):
        cls.src = read_index_source()  # index.html + app/static/js/*.js 拼接视图
        cls.share_src = Path(ROOT, "app", "templates", "share.html").read_text(encoding="utf-8")
        cls.main_src = read_main_source()
        cls.start_sh = Path(ROOT, "start.sh").read_text(encoding="utf-8")

    def test_cdp_command_whitelist_extended(self):
        m = self.main_src
        for method in ("DOM.getDocument", "DOM.querySelector", "CSS.getComputedStyleForNode",
                       "Network.enable", "Network.getCookies", "Performance.getMetrics",
                       "Runtime.enable", "Log.enable", "Emulation.setDeviceMetricsOverride"):
            self.assertIn('"' + method + '"', m)

    def test_inspect_ws_domains_and_auth(self):
        m = self.main_src
        self.assertIn('@app.websocket("/ws/inspect/{sid}/{tid}")', m)
        self.assertIn("INSPECT_DOMAINS = {", m)
        for d in ("network", "console", "performance", "all"):
            self.assertIn('"' + d + '":', m)
        self.assertIn('query_key_ok(websocket.query_params)', m)
        # all 域：启用全功能 CDP 域并转发所有事件；负数 enable id 避免与前端命令 id 冲突。
        self.assertIn('if domain == "all":', m)
        self.assertIn('enable_id = [-1]', m)
        self.assertIn('"DOM.enable", "CSS.enable", "DOMDebugger.enable"', m)
        self.assertIn('"Debugger.enable", "Performance.enable", "HeapProfiler.enable"', m)
        # 命令 id 沿用前端自带 id，保证回调正确关联。
        self.assertIn('cid = req.get("id")', m)

    def test_store_helpers_and_audit(self):
        m = self.main_src
        self.assertIn('"audit": DATA_DIR / "audit_log.json"', m)
        self.assertIn('"tags": DATA_DIR / "instance_tags.json"', m)
        self.assertIn("def audit(action: str", m)
        # 路由已拆到 store_core.py，由 register(app) 注册；源码视图里两种形式都接受。
        self.assertTrue('@app.get("/api/audit")' in m
                        or 'add_api_route("/api/audit"' in m)
        self.assertTrue('@app.get("/api/tags")' in m
                        or 'add_api_route("/api/tags"' in m)

    def test_batch_monitor_schedule_apis(self):
        m = self.main_src
        for route in ("/api/batch/exec", "/api/metrics", "/api/schedules"):
            self.assertIn('"' + route + '"', m)
        self.assertIn("def schedule_loop()", m)
        self.assertIn("threading.Thread(target=schedule_loop", m)

    def test_per_instance_proxy(self):
        self.assertIn("--proxy-server=", self.start_sh)
        self.assertIn("BROWSER_PROXY", self.start_sh)
        m = self.main_src
        self.assertIn('environment["BROWSER_PROXY"] = proxy', m)
        self.assertIn('proxy = str(payload.get("proxy") or "").strip()', m)
        self.assertIn('"proxy": proxy,', m)

    def test_share_watermark(self):
        s = self.share_src
        self.assertIn('canvas.id === "largeCanvas"', s)
        self.assertIn("只读观看", s)

    def test_frontend_panels_and_entries(self):
        s = self.src
        # 开发者工具为原生 DevTools 独立窗口；不再有 devMask 自研面板。
        for mask in ("batchMask", "snipLibMask", "tplMask", "schedMask",
                     "auditMask", "resMask", "recMask"):
            self.assertIn('id="' + mask + '"', s)
        for fn in ("openDev()", "runBatch()", "loadSnippets()", "loadTpls()",
                   "loadScheds()", "loadAudit()", "loadMetrics()", "toggleRecord()",
                   "toggleTheme()"):
            self.assertIn(fn, s)
        self.assertIn('id="createProxy"', s)
        self.assertIn('proxy: ($("createProxy")', s)
        # 自研面板已移除；开发者工具入口为 detail 栏按钮 + D 键，打开同屏整合页 /devtools
        # （内部仍是原生 DevTools）。openNativeDevTools 保留供直链/兼容调用。
        self.assertIn('fn: "openDev()"', s)
        self.assertIn('"/devtools?sid="', s)
        self.assertIn("function openNativeDevTools()", s)
        self.assertNotIn('id="devToolsFrame"', s)

    def test_theme_attribute_and_shortcuts(self):
        s = self.src
        self.assertIn('data-theme', s)
        self.assertIn('document.addEventListener("keydown"', s)
        self.assertIn('e.key === "l"', s)
        self.assertIn('e.key === "d"', s)


@unittest.skipUnless(HAS_TESTCLIENT, "缺少 fastapi/httpx，跳过集成测试")
class ShareBackendTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(main.app)
        self.saved = dict(main.SHARE_STATE)
        self.saved["sids"] = list(self.saved["sids"])

    def tearDown(self):
        main.SHARE_STATE.clear()
        main.SHARE_STATE.update(self.saved)

    def test_share_view_requires_valid_token(self):
        r = self.client.get("/api/share/view")
        self.assertEqual(r.status_code, 403)
        self.assertIn("过期", r.json()["detail"])

    def test_share_token_expiry_and_sid_scope(self):
        main.SHARE_STATE["token"] = "unit-token"
        main.SHARE_STATE["expires"] = int(time.time()) + 60
        main.SHARE_STATE["sids"] = ["abc"]
        self.assertTrue(main.share_active("unit-token"))
        self.assertTrue(main.share_allows("unit-token", "abc"))
        self.assertFalse(main.share_allows("unit-token", "other"))
        main.SHARE_STATE["expires"] = int(time.time()) - 1
        self.assertFalse(main.share_active("unit-token"))

    def test_share_admin_requires_key_when_api_key_set(self):
        with patch.object(main, "API_KEY", "secret"):
            self.assertEqual(self.client.get("/api/share").status_code, 401)
            self.assertEqual(self.client.post("/api/share", json={}).status_code, 401)
            self.assertEqual(self.client.post("/api/share/renew").status_code, 401)


class FrontendConstantConvergenceTests(unittest.TestCase):
    """M-63：跨页面/跨模块的魔法字符串收敛到 CDMP_CONST。

    收敛的红线是「值不能变」——localStorage 键、主机标识、状态值、画质/抓屏档位
    都直接参与老用户本地存储与后端接口约定，一旦改动会导致升级后丢配置或 404。
    """

    EXPECTED_STORAGE = {
        "apiKey": "cdpManagerApiKey",
        "settings": "cdpManagerSettings",
        "lang": "cdpLang",
        "closedTabs": "cdpManagerClosedTabs",
        "hostFilter": "cdpManagerHostFilter",
        "monitorSids": "cdpManagerMonitorSids",
        "monitorView": "cdpManagerMonitorView",
        "monitorRev": "cdpManagerMonitorRev",
        "uiPrefsRev": "cdpManagerUiPrefsRev",
        "groups": "cdpManagerGroups",
        "sidebarHidden": "cdpManagerSidebarHidden",
        "lastView": "cdpManagerLastView",
        "qualitySuggested": "cdpManagerQualitySuggested",
    }

    @classmethod
    def setUpClass(cls):
        jsdir = Path(ROOT) / "app" / "static" / "js"
        cls.shared = (jsdir / "00-shared.js").read_text(encoding="utf-8", errors="replace")
        cls.other_js = {
            p.name: p.read_text(encoding="utf-8", errors="replace")
            for p in sorted(jsdir.glob("*.js"))
            if p.name != "00-shared.js"
        }
        cls.index_src = read_index_source()

    def test_const_object_defined(self):
        self.assertIn("window.CDMP_CONST = Object.freeze({", self.shared)
        for token in ('HOST_LOCAL: "local"', 'STATUS_RUNNING: "running"',
                      'CAPTURE_CAST: "cast"', 'CAPTURE_SNAP: "snap"',
                      'PREVIEW_VNC: "vnc"', 'CAPTURE_VALUES', "QUALITY_VALUES", "SNAP_RATES"):
            self.assertIn(token, self.shared, token)

    def test_storage_key_values_unchanged(self):
        # 升级兼容红线：键名一个字符都不能改。
        for name, value in self.EXPECTED_STORAGE.items():
            self.assertIn('%s: "%s"' % (name, value), self.shared, name)

    def test_storage_keys_not_duplicated_outside_shared(self):
        for name, js in self.other_js.items():
            for value in self.EXPECTED_STORAGE.values():
                self.assertNotIn('"%s"' % value, js, "%s 仍硬编码 %s" % (name, value))

    def test_semantic_literals_not_duplicated_outside_shared(self):
        # 主机标识/状态/抓屏与预览模式取值只能出现在共享常量里，页面一律引用常量。
        for name, js in self.other_js.items():
            for lit in ('"local"', '"running"', '"snap"', '"cast"', '"vnc"'):
                self.assertNotIn(lit, js, "%s 仍硬编码 %s" % (name, lit))

    def test_quality_and_snap_rate_arrays_centralised(self):
        for name, js in self.other_js.items():
            for lit in ('["low", "medium", "high"]', "['low', 'medium', 'high']",
                        '["fast", "normal", "eco"]', "['fast', 'normal', 'eco']",
                        "['cast', 'snap']"):
                self.assertNotIn(lit, js, "%s 仍硬编码档位数组 %s" % (name, lit))

    def test_pages_use_constants(self):
        # 四类页面（面板/抓屏/同屏工具/分享）都引用了收敛后的常量。
        for token in ("const API_KEY_STORAGE = CDMP_CONST.STORAGE.apiKey",
                      "const SETTINGS_KEY = CDMP_CONST.STORAGE.settings",
                      "const LAST_VIEW_KEY = CDMP_CONST.STORAGE.lastView"):
            self.assertIn(token, self.index_src, token)

class AsyncEventLoopBlockingTests(unittest.TestCase):
    """WS 路由的同步阻塞建连必须投线程池（否则冻结整个事件循环）。

    websocket-client 的 create_connection 是同步阻塞调用（timeout=10）。在 async
    处理函数里直接调用，一个不可达目标就能把事件循环卡满 10 秒——期间面板所有
    HTTP 接口与其它 WS 全部无响应。正确写法是 await run_in_threadpool(...)。
    """

    @classmethod
    def setUpClass(cls):
        cls.src = (Path(ROOT) / "app" / "main.py").read_text(
            encoding="utf-8", errors="replace")

    def test_no_bare_create_connection_assignment(self):
        """不得存在 `upstream = ws_client.create_connection(` 这种同步直调写法。"""
        self.assertNotIn("= ws_client.create_connection(", self.src,
                         "WS 建连仍同步直调，会阻塞事件循环")

    def test_all_create_connection_wrapped_in_threadpool(self):
        """每处 create_connection 都要出现在 run_in_threadpool 的调用里。"""
        import re as _re
        total = len(_re.findall(r"ws_client\.create_connection\(", self.src))
        wrapped = len(_re.findall(
            r"run_in_threadpool\(\s*(?:lambda:\s*)?ws_client\.create_connection\(", self.src))
        self.assertEqual(wrapped, total,
                         "有 create_connection 未包进 run_in_threadpool：%d/%d" % (wrapped, total))

    def test_ws_routes_do_not_call_blocking_docker_in_body(self):
        """WS 路由体内不应直接调阻塞的 Docker IP 查询（此路径在事件循环上）。"""
        import re as _re
        # 允许：变量赋值来自线程池结果。这里只做“裸调用容器 API”的粗筛。
        self.assertIsNone(
            _re.search(r"^\s*(?:ip\s*=\s*)client\.containers\.get\(", self.src, _re.M))


class DirtyStoreAndBadInputTests(unittest.TestCase):
    """存量脏数据 / 畸形入参不得 500、不得静默写坏数据（第 11 轮审计）。

    覆盖的真实缺陷：
      - monitor_sids.json 的 ops 值为 NaN/Infinity → import 期 int() 崩溃（服务起不来）
      - link_tokens.json 的 created 为字符串 → /api/link/token 500
      - instances.json 的 debug_port 非数字 → /devtools 页面 500（页面壳打不开）
      - instance_tags.json 被改成数组 → 标签保存/删除 500
      - snippets/templates/recordings/schedules.json 被改成对象 → 保存 500
      - tags 入参传字符串被逐字符拆成标签、传数字直接 500
      - 标签页列表里出现非对象元素 → /api/instance/*/targets 500
      - /api/instance/*/logs 的 tail 不做上限 → docker 一次读进整份日志
    """

    @classmethod
    def setUpClass(cls):
        if not HAS_TESTCLIENT:
            raise unittest.SkipTest("需要 fastapi + httpx")
        cls.client = TestClient(main.app)

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="cdpmgr-dirty-"))
        self._patches = []
        # STORE_FILES 是 store_core 与 main 共享的同一个 dict，就地替换后两边同时生效。
        files = {k: self.tmp / ("%s.json" % k) for k in
                 ("tags", "snippets", "templates", "recordings", "schedules", "audit")}
        p = patch.dict(main.STORE_FILES, files)
        p.start()
        self._patches.append(p)
        self._inst_bak = dict(main.INSTANCES)
        self._tok_bak = dict(main.LINK_TOKENS)

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()
        main.INSTANCES.clear()
        main.INSTANCES.update(self._inst_bak)
        main.LINK_TOKENS.clear()
        main.LINK_TOKENS.update(self._tok_bak)

    # ---- import 期脏数据 ----
    def test_monitor_ops_nan_does_not_crash_load(self):
        """ops 里的 NaN/Infinity 是合法 JSON 数字（json.loads 默认接受），
        int() 会抛 ValueError/OverflowError；本函数在 import 期执行，必须过滤。"""
        raw = {"sids": ["a", "b"], "rev": 5,
               "ops": {"a": float("nan"), "b": float("inf"), "c": 7, "d": "x"}}
        with patch.object(main, "_load_json", return_value=raw):
            main.load_monitor_sids()  # 不得抛异常
        self.assertEqual(main.MONITOR_SIDS_STATE["ops"], {"c": 7})
        self.assertEqual(sorted(main.MONITOR_SIDS_STATE["sids"]), ["a", "b"])

    # ---- 令牌 ----
    def test_link_token_dirty_created_is_500_free(self):
        main.LINK_TOKENS.clear()
        main.LINK_TOKENS["tok-a"] = {"created": "not-a-number"}
        main.LINK_TOKENS["tok-b"] = {"created": 1700000000}
        r = self.client.get("/api/link/token")
        self.assertEqual(r.status_code, 200, r.text)
        rows = {t["token"]: t["created"] for t in r.json()["tokens"]}
        self.assertEqual(rows["tok-a"], 0)
        self.assertEqual(rows["tok-b"], 1700000000)

    # ---- /devtools 页面壳 ----
    def test_devtools_page_survives_bad_debug_port(self):
        main.INSTANCES["dirty-sid"] = {
            "sid": "dirty-sid", "status": "running",
            "debug_port": "not-a-port", "container_id": "cid-x",
        }
        r = self.client.get("/devtools?sid=dirty-sid")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("<html", r.text.lower())

    # ---- 标签存储 ----
    def test_tags_set_rejects_non_list_tags(self):
        r = self.client.post("/api/tags/sid-a", json={"label": "x", "tags": "ab"})
        self.assertEqual(r.status_code, 400, r.text)
        r = self.client.post("/api/tags/sid-a", json={"label": "x", "tags": 5})
        self.assertEqual(r.status_code, 400, r.text)

    def test_tags_string_no_longer_split_into_chars(self):
        r = self.client.post("/api/tags/sid-a", json={"label": "x", "tags": ["正常"]})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["entry"]["tags"], ["正常"])

    def test_tags_corrupt_file_save_and_delete(self):
        (self.tmp / "tags.json").write_text('["broken"]', encoding="utf-8")
        r = self.client.post("/api/tags/sid-a", json={"label": "x"})
        self.assertEqual(r.status_code, 200, r.text)
        r = self.client.delete("/api/tags/sid-a")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(json.loads((self.tmp / "tags.json").read_text(encoding="utf-8")), {})

    # ---- 列表型存储 ----
    def test_list_stores_survive_object_file(self):
        for kind, url, payload, get_url in (
            ("snippets", "/api/snippets", {"name": "n", "code": "1"}, "/api/snippets"),
            ("templates", "/api/templates", {"name": "t"}, "/api/templates"),
            ("recordings", "/api/recordings", {"name": "r", "events": []}, "/api/recordings"),
        ):
            with self.subTest(kind=kind):
                (self.tmp / ("%s.json" % kind)).write_text('{"a": 1}', encoding="utf-8")
                g = self.client.get(get_url)
                self.assertEqual(g.status_code, 200, g.text)
                key = {"snippets": "snippets", "templates": "templates",
                       "recordings": "recordings"}[kind]
                self.assertEqual(g.json()[key], [])
                r = self.client.post(url, json=payload)
                self.assertEqual(r.status_code, 200, r.text)
                saved = json.loads((self.tmp / ("%s.json" % kind)).read_text(encoding="utf-8"))
                self.assertIsInstance(saved, list)
                self.assertEqual(len(saved), 1)

    def test_list_endpoints_drop_non_object_entries(self):
        """混合数组里的 null / 标量不能原样返回给面板。

        后端 tick 与写路径早已用 isinstance 守住，但 GET 把脏元素原样吐出，
        前端 `list.map(x => esc(x.name))` 遇到 null 直接抛 TypeError：整块
        「脚本片段 / 模板 / 录制 / 审计 / 任务」列表白屏，而用户恰好没法在
        界面上删掉那条脏数据。读取侧必须统一过滤。
        """
        dirty = '[null, {"id":"s1","name":"n","code":"c"}, 5, "x"]'
        for kind, url, key in (
            ("snippets", "/api/snippets", "snippets"),
            ("templates", "/api/templates", "templates"),
            ("recordings", "/api/recordings", "recordings"),
            ("audit", "/api/audit", "rows"),
            ("schedules", "/api/schedules", "schedules"),
        ):
            with self.subTest(kind=kind):
                (self.tmp / ("%s.json" % kind)).write_text(dirty, encoding="utf-8")
                r = self.client.get(url)
                self.assertEqual(r.status_code, 200, r.text)
                rows = r.json()[key]
                self.assertEqual(len(rows), 1, r.text)
                self.assertTrue(all(isinstance(x, dict) for x in rows), r.text)

    def test_dirty_entries_survive_write_but_stay_hidden(self):
        """响应侧过滤，磁盘侧保留：编辑/删除不能顺手清掉用户的其它条目。"""
        (self.tmp / "snippets.json").write_text(
            '[null, {"id":"s1","name":"n","code":"c"}, 5]', encoding="utf-8")
        r = self.client.post("/api/snippets", json={"id": "s2", "name": "n2", "code": "c2"})
        self.assertEqual(r.status_code, 200, r.text)
        saved = json.loads((self.tmp / "snippets.json").read_text(encoding="utf-8"))
        self.assertIn(None, saved)
        self.assertIn(5, saved)
        shown = self.client.get("/api/snippets").json()["snippets"]
        self.assertEqual({x["id"] for x in shown}, {"s1", "s2"})

    def test_audit_recovers_after_store_shaped_as_object(self):
        """审计文件被改成对象后，写操作必须能继续留痕（原来静默全丢）。"""
        (self.tmp / "audit.json").write_text('{"rows": []}', encoding="utf-8")
        r = self.client.post("/api/tags/s-audit", json={"tags": ["x"]})
        self.assertEqual(r.status_code, 200, r.text)
        rows = json.loads((self.tmp / "audit.json").read_text(encoding="utf-8"))
        self.assertIsInstance(rows, list)
        self.assertTrue(any(row.get("action") == "tag.set" for row in rows))

    def test_schedules_corrupt_file_save_and_list(self):
        (self.tmp / "schedules.json").write_text('{"a": 1}', encoding="utf-8")
        g = self.client.get("/api/schedules")
        self.assertEqual(g.status_code, 200, g.text)
        self.assertEqual(g.json()["schedules"], [])
        r = self.client.post("/api/schedules", json={
            "name": "任务", "interval_sec": 60, "expression": "1+1",
            "targets": [{"sid": "s", "tid": "a" * 32}],
        })
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIsInstance(
            json.loads((self.tmp / "schedules.json").read_text(encoding="utf-8")), list)

    # ---- 标签页列表 / 日志 tail ----
    def test_targets_tolerates_non_object_entries(self):
        main.INSTANCES["s-dirty"] = {
            "sid": "s-dirty", "status": "running",
            "debug_port": 9222, "container_id": "cid-y",
        }
        fake = ["junk", None, 7, {"id": "b" * 32, "type": "page", "title": "t", "url": "u"}]
        with patch.object(main, "cdp_http", return_value=fake):
            r = self.client.get("/api/instance/s-dirty/targets")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual([t["id"] for t in r.json()["targets"]], ["b" * 32])

    def test_instance_logs_tail_is_clamped(self):
        main.INSTANCES["s-dirty"] = {
            "sid": "s-dirty", "status": "running",
            "debug_port": 9222, "container_id": "cid-y",
        }
        fake_client = MagicMock()
        container = MagicMock()
        container.logs.return_value = b"line\n"
        fake_client.containers.get.return_value = container
        with patch.object(main, "client", fake_client), \
                patch.object(main, "container_diagnostics", return_value={}):
            r = self.client.get("/api/instance/s-dirty/logs?tail=99999999")
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(container.logs.call_args.kwargs.get("tail"), 120)

    # ---- CDP 帧泵对非对象帧的容错 ----
    def test_cdp_pumps_drop_non_object_frames(self):
        """帧泵里的 msg.get() 若收到 JSON 数组会 AttributeError 打死线程，
        画面/命令永久静默。两条泵（抓屏 + 检查器）都必须先判 isinstance(dict)。"""
        src = (Path(ROOT) / "app" / "main.py").read_text(encoding="utf-8", errors="replace")
        self.assertGreaterEqual(
            src.count("if not isinstance(msg, dict):"), 2,
            "CDP 帧泵缺少非对象帧守卫")


class _FakeWs:
    """最小 WebSocket 替身：query_params/headers/receive 可控，记录 accept/close/send。"""

    def __init__(self, params):
        from starlette.datastructures import Headers, QueryParams
        self.query_params = QueryParams(params)
        self.headers = Headers({})
        self.accepted = False
        self.closed = None
        self.sent = []

    async def accept(self, subprotocol=None):
        self.accepted = True

    async def close(self, code=None, reason=None):
        self.closed = code

    async def send_json(self, payload):
        self.sent.append(payload)

    async def send_text(self, text):
        self.sent.append(text)

    async def send_bytes(self, data):
        self.sent.append(data)

    async def receive(self):
        return {"type": "websocket.disconnect"}


class ShareScopeAndProfileNameTests(unittest.TestCase):
    """分享令牌的权限边界 / 持久目录名归一化（第 12 轮审计）。

    覆盖的真实缺陷：
      - 只读分享令牌能连 /remote/<host>/9222/devtools/browser：分享页只展示
        抓屏，但令牌本身被当成「任意远端 WS 通行证」，等于只读链接拿到 browser
        级 CDP（Runtime.evaluate 可任意执行脚本）。
      - profile_volume_name() 会 strip 首尾 ".-"，于是 "prof1"、"prof1."、
        "prof1-" 派生出同一个 volume；占用检查按原始名字比较 → 两个实例同时
        挂同一个 user-data-dir（SingletonLock 冲突 + 写坏 Cookie/SQLite）。
      - _save_json 写失败（磁盘满 / 不可序列化）残留 .tmp，磁盘越满积得越多。
    """

    @classmethod
    def setUpClass(cls):
        if not HAS_TESTCLIENT:
            raise unittest.SkipTest("需要 fastapi + httpx")
        cls.client = TestClient(main.app)

    def setUp(self):
        self._api_key = main.API_KEY
        self._share = dict(main.SHARE_STATE)
        self._sids = list(main.SHARE_STATE.get("sids") or [])
        main.API_KEY = "round12-secret"
        main.SHARE_STATE["token"] = "t" * 48
        main.SHARE_STATE["expires"] = int(time.time()) + 3600
        main.SHARE_STATE["sids"] = ["s-allowed"]
        main.SHARE_STATE["ttl"] = 3600

    def tearDown(self):
        main.API_KEY = self._api_key
        main.SHARE_STATE.clear()
        main.SHARE_STATE.update(self._share)
        main.SHARE_STATE["sids"] = self._sids

    def _call_remote_ws(self, params, rest, host="somehost"):
        import asyncio
        ws = _FakeWs(params)
        asyncio.run(main.remote_ws_proxy.__wrapped__(ws, host, rest))
        return ws

    # ---- 分享令牌只能走抓屏，且 sid 必须在清单里 ----
    def test_share_token_cannot_reach_remote_devtools_ws(self):
        for rest in ("9222/devtools/browser", "9222/websockify",
                     "9222/devtools/page/" + "a" * 32):
            with self.subTest(rest=rest):
                ws = self._call_remote_ws({"share": "t" * 48}, rest)
                self.assertEqual(ws.closed, 4401, "分享令牌不应能打开 " + rest)
                self.assertFalse(ws.accepted)

    def test_share_token_cannot_cast_unshared_sid(self):
        ws = self._call_remote_ws({"share": "t" * 48}, "ws/cast/other-sid/" + "b" * 32)
        self.assertEqual(ws.closed, 4401)
        self.assertFalse(ws.accepted)

    def test_share_token_still_allows_shared_cast(self):
        """清单内 sid 的抓屏必须照旧放行（未知主机分支说明鉴权已通过）。"""
        ws = self._call_remote_ws({"share": "t" * 48}, "ws/cast/s-allowed/" + "b" * 32)
        self.assertIsNone(ws.closed)
        self.assertTrue(ws.accepted)
        self.assertIn("未知主机", json.dumps(ws.sent, ensure_ascii=False))

    def test_owner_key_still_full_access(self):
        ws = self._call_remote_ws({"key": "round12-secret"}, "9222/devtools/browser")
        self.assertIsNone(ws.closed)
        self.assertTrue(ws.accepted)

    # ---- 目录名：名字与 volume 名必须一一对应 ----
    def test_profile_name_rejects_trailing_dot_or_hyphen(self):
        for name in ("prof1.", "prof1-", ".prof1", "-prof1", "..", ".", "-"):
            with self.subTest(name=name):
                self.assertFalse(main.valid_profile_name(name))
        for name in ("prof1", "p.1", "p-1", "_p", "A1"):
            with self.subTest(name=name):
                self.assertTrue(main.valid_profile_name(name))

    def test_accepted_profile_names_never_collide(self):
        """凡是校验通过的名字，volume 名必须原样带上它——否则就会撞卷。"""
        candidates = ["prof1", "prof1.", "prof1-", "prof_1", "PROF1", "a.b"]
        seen = {}
        for name in candidates:
            if not main.valid_profile_name(name):
                continue
            vol = main.profile_volume_name(name)
            self.assertTrue(vol.endswith("-" + name), "%s -> %s" % (name, vol))
            self.assertNotIn(vol, seen, "两个名字派生出同一个 volume: %s" % vol)
            seen[vol] = name

    def test_profile_routes_reject_bad_name(self):
        hdr = {"x-api-key": "round12-secret"}
        r = self.client.delete("/profile/prof1.", headers=hdr)
        self.assertEqual(r.status_code, 400, r.text)
        r = self.client.get("/profile/prof1-/export", headers=hdr)
        self.assertEqual(r.status_code, 400, r.text)

    def test_frontend_profile_check_matches_backend(self):
        js = (Path(ROOT) / "app" / "static" / "js" / "03-instances.js").read_text(
            encoding="utf-8", errors="replace")
        self.assertIn("function profileNameOk", js)
        self.assertIn("!/^[.-]/", js)
        self.assertIn("!/[.-]$/", js)
        # 旧的四不像校验（只判白名单）不得再出现在提交路径上
        self.assertNotIn('if (!/^[A-Za-z0-9_.-]{1,48}$/.test(profileName))', js)

    # ---- 保存失败不留 .tmp ----
    def test_save_json_leaves_no_tmp_on_failure(self):
        tmpdir = Path(tempfile.mkdtemp(prefix="cdpmgr-savefail-"))
        target = tmpdir / "x.json"
        self.assertFalse(main._save_json(target, {"a": object()}))
        self.assertEqual(sorted(p.name for p in tmpdir.iterdir()), [])
        self.assertTrue(main._save_json(target, {"a": 1}))
        self.assertTrue(target.exists())

    # ---- CDP 单命令对非对象帧的容错 ----
    def test_cdp_command_skips_non_object_frames(self):
        """上游推来 JSON 数组/标量时，msg.get() 会 AttributeError 让命令 502；
        正确行为是丢掉畸形帧，继续等真正的响应。"""
        frames = ['["junk"]', '5', '{"id":1,"result":{"ok":true}}']
        fake = MagicMock()
        fake.recv.side_effect = lambda: frames.pop(0)
        main.INSTANCES["s-frame"] = {
            "sid": "s-frame", "status": "running",
            "debug_port": 9222, "container_id": "cid-frame",
        }
        try:
            with patch.object(main, "container_ip_by_id", return_value="127.0.0.1"), \
                    patch("websocket.create_connection", return_value=fake):
                out = main.cdp_command("s-frame", "a" * 32, "Page.reload", {})
            self.assertEqual(out, {"ok": True})
        finally:
            main.INSTANCES.pop("s-frame", None)

    def test_long_running_cdp_clients_guard_object_frames(self):
        """注入守护 / 身份伪装守护都是长跑线程：非对象帧打断接收循环会触发
        无谓重连（伪装重连还会撤销已下发的身份覆盖）。"""
        for rel, name in (
            ("app/scripts_core.py", "注入守护"),
            ("app/stealth.py", "身份伪装守护"),
        ):
            with self.subTest(module=rel):
                src = (Path(ROOT) / rel).read_text(encoding="utf-8", errors="replace")
                self.assertIn("isinstance(msg, dict)", src, name + " 缺少非对象帧守卫")

    # ---- 资源指标不得为负 ----
    def test_metrics_never_negative_after_container_restart(self):
        """容器重启后 precpu_stats 属于上一个容器实例，两个计数器各自从 0 开始，
        差值成负数——面板会显示 -400.0% 的 CPU 占用。"""
        stats = {
            "cpu_stats": {"cpu_usage": {"total_usage": 100, "percpu_usage": [1, 2]},
                          "system_cpu_usage": 500},
            "precpu_stats": {"cpu_usage": {"total_usage": 900},
                             "system_cpu_usage": 100},
            "memory_stats": {"usage": 10, "limit": 100},
        }
        container = MagicMock()
        container.stats.return_value = stats
        fake_client = MagicMock()
        fake_client.containers.get.return_value = container
        with patch.object(main, "client", fake_client):
            out = main._collect_local_metrics([{"sid": "s1", "container_id": "cid"}])
        self.assertEqual(out["metrics"][0]["cpu_pct"], 0)
        self.assertGreaterEqual(out["metrics"][0]["mem_pct"], 0)


class InstanceRuntimeCleanupTests(unittest.TestCase):
    """实例消失后的运行时状态收尾（第 13 轮审计）。

    覆盖的真实缺陷：
      - 容器被外部删除（docker rm / compose down）时 sync_instances 只把实例
        从 INSTANCES 里 pop 掉，伪装守护线程/注入记录/标签顺序/DT 缓存全留在
        原地。守护线程会对着已经不存在的容器按 15s 退避无限重连，日志每 15
        秒刷一条，且面板里已没有该实例、用户点不到「停止」——彻底僵尸化。
      - stop_instance 在删容器之前就把守护停掉、把注入记录清掉；删除失败时
        容器还在跑，实例却永久失去身份伪装（无头模式直接暴露 HeadlessChrome），
        注入记录也从面板上消失。
      - dt_purge_port 拿到字符串端口（instances.json 被改脏）时永远匹配不上
        int 键，等于没清。
      - restore_instances 裸写 INSTANCES：它跑在池线程里，与并发创建/停止
        同时发生会让对方的 items() 迭代抛 "dictionary changed size"。
    """

    def setUp(self):
        self._inst = dict(main.INSTANCES)
        self._guards = dict(main.STEALTH_GUARDS)
        self._inj = dict(main.INJECTIONS)
        self._tab = dict(main.TAB_ORDER)
        self._client = main.client

    def tearDown(self):
        main.client = self._client
        main.INSTANCES.clear()
        main.INSTANCES.update(self._inst)
        main.STEALTH_GUARDS.clear()
        main.STEALTH_GUARDS.update(self._guards)
        main.INJECTIONS.clear()
        main.INJECTIONS.update(self._inj)
        main.TAB_ORDER.clear()
        main.TAB_ORDER.update(self._tab)

    def test_externally_removed_container_forgets_runtime_state(self):
        guard = MagicMock()
        main.INSTANCES.clear()
        main.INSTANCES["gone-x"] = {"sid": "gone-x", "container_id": "cid-x",
                                    "status": "running", "debug_port": 9222}
        main.STEALTH_GUARDS["gone-x"] = guard
        main.INJECTIONS["gone-x"] = [{"id": "i1"}]
        main.TAB_ORDER["gone-x"] = ["a" * 32]

        fake = MagicMock()
        fake.containers.get.side_effect = main.docker.errors.NotFound("gone")
        with patch.object(main, "client", fake), \
                patch.object(main, "save_tab_order", return_value=True):
            main.sync_instances()

        self.assertNotIn("gone-x", main.INSTANCES)
        guard.stop.assert_called_once()          # 守护线程必须被停，否则永不退出
        self.assertNotIn("gone-x", main.STEALTH_GUARDS)
        self.assertNotIn("gone-x", main.INJECTIONS)
        self.assertNotIn("gone-x", main.TAB_ORDER)   # 标签顺序不再无限累积

    def test_stop_failure_keeps_guard_and_injections(self):
        """删除失败 = 容器还在跑：伪装必须救回来，注入记录不能丢。"""
        main.INSTANCES.clear()
        main.INSTANCES["s-fail"] = {"sid": "s-fail", "container_id": "cid-f",
                                    "status": "running", "debug_port": 9222,
                                    "browser_stealth": True}
        main.STEALTH_GUARDS["s-fail"] = MagicMock()
        main.INJECTIONS["s-fail"] = [{"id": "i1"}]

        class _C:
            def __init__(self):
                pass

            def get(self, cid):
                return self

            def remove(self, force=False):
                raise main.docker.errors.APIError("daemon busy")

        fake = MagicMock()
        fake.containers = _C()
        started = []
        with patch.object(main, "client", fake), \
                patch.object(main, "container_ip_by_id", return_value="127.0.0.1"), \
                patch.object(main, "start_stealth_guard",
                             side_effect=lambda sid, ip: started.append(sid)):
            ok = main.stop_instance("s-fail")

        self.assertFalse(ok)
        self.assertEqual(main.INSTANCES["s-fail"]["status"], "stop_failed")
        self.assertEqual(started, ["s-fail"], "删除失败后必须重启身份伪装守护")
        self.assertEqual(main.INJECTIONS["s-fail"], [{"id": "i1"}],
                         "删除失败不得清掉仍在运行实例的注入记录")

    def test_dt_purge_port_coerces_string_port(self):
        from collections import deque
        cache = main._dt_core._dt_event_cache
        cache[(9222, "tid" * 8)] = deque()
        try:
            main._dt_core.dt_purge_port("9222")   # instances.json 里的脏值形态
            self.assertNotIn((9222, "tid" * 8), cache)
            self.assertEqual(main._dt_core.dt_purge_port("not-a-port"), 0)
        finally:
            cache.pop((9222, "tid" * 8), None)

    # ---- 源码级约定 ----
    def test_restore_instances_insert_under_lock(self):
        src = Path(main.__file__).read_text(encoding="utf-8")
        fn = src.split("def restore_instances():")[1].split("\n\ndef ")[0]
        self.assertIn("with LOCK:", fn,
                      "恢复实例的 INSTANCES 写入必须持锁，否则并发迭代会抛 "
                      "dictionary changed size during iteration")

    def test_devtools_ws_keeps_replay_task_reference(self):
        src = Path(main.__file__).read_text(encoding="utf-8")
        self.assertIn("replay_tasks.add(", src,
                      "回放任务必须保存强引用，否则可能跑完前被 GC 回收")
        self.assertIn("for _rt in list(replay_tasks):", src,
                      "连接断开时应取消仍在等待的回放任务")


class BodyLimitAndConfigParsingTests(unittest.TestCase):
    """入站请求体上限、畸形 CDP 参数与配置解析（第 14 轮审计）。

    覆盖的真实缺陷：
      - uvicorn 不限制请求体。一个 Content-Length 上 GB 的 POST 会把整份 body
        读进内存，manager 被 OOM 杀掉后所有实例一起失管。
      - 上限走 chunked（无 Content-Length）分片时，只看头的实现形同虚设。
      - 上限类环境变量裸 int()：写好 "64MB"/留空（compose 变量未定义展开为空串）
        会让 import 期抛 ValueError，整个面板起不来，且报错里没有变量名。
      - navigation_url_from_cdp 跑在抓屏帧泵里且调用点无 try：上游注入
        params=[] 时 .get 抛 AttributeError 直接打死帧泵线程，画面永久冻结。
      - vnc_refresh 存量文件被改成数组时 .get 抛错，面板接口 500。
    """

    def test_env_bytes_parses_and_falls_back(self):
        """合法的带单位写法要认；非法/空/非正数一律退回默认，绝不抛异常。"""
        cases = {
            "67108864": 67108864,
            "64MB": 64 * 1024 * 1024,
            "64mb": 64 * 1024 * 1024,
            "1.5MiB": 1572864,
            "2GB": 2 * 1024 ** 3,
            "": 1234,
            "64 MegaBytes": 1234,
            "abc": 1234,
            "0": 1234,
            "-8": 1234,
            "1e400": 1234,
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                with patch.dict(os.environ, {"CDPMGR_TEST_BYTES": raw}):
                    self.assertEqual(
                        main._env_bytes("CDPMGR_TEST_BYTES", 1234), expected)
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CDPMGR_TEST_BYTES", None)
            self.assertEqual(main._env_bytes("CDPMGR_TEST_BYTES", 99), 99)

    def test_limits_are_derived_from_safe_parser(self):
        src = read_main_source()
        for name in ("REMOTE_MAX_BODY_BYTES", "MAX_REQUEST_BODY_BYTES",
                     "PROFILE_MAX_BYTES"):
            with self.subTest(name=name):
                self.assertRegex(
                    src, r"%s = _env_bytes\(" % name,
                    "上限配置必须走 _env_bytes，裸 int() 会让非法环境变量在 "
                    "import 期炸掉整个进程")

    def _limited_app(self):
        from fastapi import FastAPI, Request
        app = FastAPI()
        app.add_middleware(main.RequestBodyLimitMiddleware)

        @app.post("/echo")
        async def echo(request: Request):  # noqa: ANN202
            body = await request.body()
            return {"n": len(body)}

        return app

    def test_declared_oversize_body_is_413_before_read(self):
        if not HAS_TESTCLIENT:
            raise unittest.SkipTest("需要 fastapi + httpx")
        app = self._limited_app()
        with patch.object(main, "MAX_REQUEST_BODY_BYTES", 1024):
            r = TestClient(app).post("/echo", content=b"x" * 4096)
        self.assertEqual(r.status_code, 413, r.text)
        self.assertIn("上限", r.text)

    def test_chunked_oversize_body_is_truncated_not_buffered(self):
        """没有 Content-Length 时按实际累计字节截断——端点绝不能收到全量。"""
        if not HAS_TESTCLIENT:
            raise unittest.SkipTest("需要 fastapi + httpx")

        def chunks():
            for _ in range(64):
                yield b"y" * 256

        app = self._limited_app()
        with patch.object(main, "MAX_REQUEST_BODY_BYTES", 1024):
            r = TestClient(app).post("/echo", content=chunks())
        self.assertIn(r.status_code, (200, 400, 413), r.text)
        if r.status_code == 200:
            self.assertLessEqual(r.json()["n"], 1024,
                                 "超限分片必须被丢弃，不能把整份 chunked body 读进内存")

    def test_body_under_limit_passes_through(self):
        if not HAS_TESTCLIENT:
            raise unittest.SkipTest("需要 fastapi + httpx")
        app = self._limited_app()
        with patch.object(main, "MAX_REQUEST_BODY_BYTES", 1024):
            r = TestClient(app).post("/echo", content=b"z" * 512)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["n"], 512)

    # ---- 抓屏帧泵里的畸形 CDP 事件 ----
    def test_navigation_url_ignores_malformed_params(self):
        mf = {}
        for params in ([], "junk", 5, None, {"frame": "not-a-dict"}):
            with self.subTest(params=params):
                msg = {"method": "Page.frameNavigated", "params": params}
                self.assertEqual(main.navigation_url_from_cdp(msg, mf), "")
                msg = {"method": "Page.navigatedWithinDocument", "params": params}
                self.assertEqual(main.navigation_url_from_cdp(msg, mf), "")

    def test_navigation_url_drops_non_string_url(self):
        mf = {}
        msg = {"method": "Page.frameNavigated",
               "params": {"frame": {"id": "F1", "url": 12345}}}
        self.assertEqual(main.navigation_url_from_cdp(msg, mf), "")
        self.assertEqual(mf.get("id"), "F1", "主 frame id 仍应被记住")
        msg = {"method": "Page.navigatedWithinDocument",
               "params": {"frameId": "F1", "url": {"a": 1}}}
        self.assertEqual(main.navigation_url_from_cdp(msg, mf), "")

    def test_navigation_url_normal_path_still_works(self):
        mf = {}
        msg = {"method": "Page.frameNavigated",
               "params": {"frame": {"id": "F1", "url": "https://a.example/x"}}}
        self.assertEqual(main.navigation_url_from_cdp(msg, mf),
                         "https://a.example/x")
        msg = {"method": "Page.navigatedWithinDocument",
               "params": {"frameId": "F1", "url": "/next"}}
        self.assertEqual(main.navigation_url_from_cdp(msg, mf), "/next")

    def test_cdp_request_id_handles_non_dict_params(self):
        for params in ([], "junk", 0, None):
            with self.subTest(params=params):
                self.assertEqual(
                    main._cdp_request_id({"method": "x", "params": params}), "")
        self.assertEqual(main._cdp_request_id({"params": {"requestId": "R1"}}), "R1")
        self.assertEqual(main._cdp_request_id({}), "")

    # ---- 目录迁移接口的错误语义 ----
    def test_import_profile_rejects_bad_names_before_transfer(self):
        """非法源/目标目录名必须当场 400，不能先拉完整份 tar 再拒。"""
        if not HAS_TESTCLIENT:
            raise unittest.SkipTest("需要 fastapi + httpx")
        calls = []
        with patch.object(main, "get_remote", return_value={"id": "h1"}), \
                patch.object(main, "remote_request",
                             side_effect=lambda *a, **k: calls.append(a) or (200, b"", "")):
            r = TestClient(main.app).post("/profile/import", json={
                "host": "h1", "source_name": "ok-name", "name": "bad."})
            self.assertEqual(r.status_code, 400, r.text)
            r = TestClient(main.app).post("/profile/import", json={
                "host": "h1", "source_name": "bad-", "name": "ok-name"})
            self.assertEqual(r.status_code, 400, r.text)
        self.assertEqual(calls, [], "名字非法时不得发起远端传输")

    def test_import_profile_passes_remote_413_through(self):
        """远端 413（目录超上限）必须透传 413，不能被说成 502「连不上」。"""
        if not HAS_TESTCLIENT:
            raise unittest.SkipTest("需要 fastapi + httpx")
        import io
        import urllib.error
        err = urllib.error.HTTPError(
            "http://127.0.0.1/profile/x/export", 413, "too large", {},
            io.BytesIO(json.dumps({"detail": "目录过大"}).encode()))
        with patch.object(main, "get_remote", return_value={"id": "h1"}), \
                patch.object(main, "remote_request", side_effect=err):
            r = TestClient(main.app).post("/profile/import", json={
                "host": "h1", "source_name": "src", "name": "dst"})
        self.assertEqual(r.status_code, 413, r.text)
        self.assertIn("目录过大", r.text)

    def test_import_profile_keeps_409_and_502(self):
        if not HAS_TESTCLIENT:
            raise unittest.SkipTest("需要 fastapi + httpx")
        import io
        import urllib.error

        def _err(code):
            return urllib.error.HTTPError(
                "http://127.0.0.1/profile/x/export", code, "e", {}, io.BytesIO(b"{}"))

        for code, expected in ((409, 409), (500, 502), (404, 502)):
            with self.subTest(code=code):
                with patch.object(main, "get_remote", return_value={"id": "h1"}), \
                        patch.object(main, "remote_request", side_effect=_err(code)):
                    r = TestClient(main.app).post("/profile/import", json={
                        "host": "h1", "source_name": "src", "name": "dst"})
                self.assertEqual(r.status_code, expected, r.text)

    def test_map_unexpected_keeps_semantic_http_error(self):
        """兜底层不得把已分类的 HTTPException 改写成 500。"""
        original = main.HTTPException(status_code=503, detail="Docker 暂不可用")
        mapped = main._map_unexpected(original, 500)
        self.assertIs(mapped, original)
        self.assertEqual(mapped.status_code, 503)
        other = main._map_unexpected(RuntimeError("boom"), 502)
        self.assertEqual(other.status_code, 502)
        self.assertIn("boom", other.detail)

    def test_docker_unavailable_is_503_not_500(self):
        """Docker 守护进程不可用时，profile 接口必须回 503（可重试），不是 500。"""
        if not HAS_TESTCLIENT:
            raise unittest.SkipTest("需要 fastapi + httpx")
        with patch.object(main, "client", main._LazyDockerClient()), \
                patch.object(main.docker, "from_env",
                             side_effect=RuntimeError("daemon down")):
            with TestClient(main.app, raise_server_exceptions=False) as c:
                r = c.get("/profile/prof1/export")
                self.assertEqual(r.status_code, 503, r.text)
                r = c.delete("/profile/prof1")
                self.assertEqual(r.status_code, 503, r.text)

    def test_global_vnc_refresh_survives_corrupt_store(self):
        tmpdir = Path(tempfile.mkdtemp(prefix="cdpmgr-vnc-"))
        target = tmpdir / "vnc_refresh.json"
        target.write_text("[1, 2, 3]", encoding="utf-8")
        with patch.object(main, "VNC_REFRESH_FILE", target):
            self.assertEqual(main.get_global_vnc_refresh(), "standard")
        target.write_text('{"refresh": "ultra"}', encoding="utf-8")
        with patch.object(main, "VNC_REFRESH_FILE", target):
            self.assertEqual(main.get_global_vnc_refresh(), "ultra")
        # 合法 JSON 但档位名不认识（手工改错）时同样退回标准档，而不是原样返回
        target.write_text('{"refresh": "smooth"}', encoding="utf-8")
        with patch.object(main, "VNC_REFRESH_FILE", target):
            self.assertEqual(main.get_global_vnc_refresh(), "standard")


class NewFeaturesTests(unittest.TestCase):
    """新增功能回归：实例显示名/备注、异常通知配置、配置备份/恢复。"""

    @classmethod
    def setUpClass(cls):
        if not HAS_TESTCLIENT:
            raise unittest.SkipTest("需要 fastapi + httpx")
        cls.client = TestClient(main.app, raise_server_exceptions=False)

    def setUp(self):
        import app.store_core as sc
        self.tmp = Path(tempfile.mkdtemp(prefix="cdpmgr-feat-"))
        self._patch = patch.dict(main.STORE_FILES,
                                 {k: self.tmp / ("%s.json" % k) for k in sc.STORE_FILES})
        self._patch.start()
        self._inst_bak = dict(main.INSTANCES)
        main.INSTANCES.clear()
        main.INSTANCES["sid1"] = {"sid": "sid1", "status": "running",
                                  "container_id": "c1", "debug_port": 9222}

    def tearDown(self):
        self._patch.stop()
        main.INSTANCES.clear()
        main.INSTANCES.update(self._inst_bak)

    # ---- 实例显示名 / 备注 ----
    def test_meta_put_get_and_sanitize(self):
        r = self.client.put("/api/instance/sid1/meta",
                            json={"name": "  我的店铺\n", "note": "重要"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["name"], "我的店铺")  # 首尾空白与控制字符被清洗
        r = self.client.get("/api/instance/sid1/meta")
        self.assertEqual(r.json()["note"], "重要")

    def test_meta_nonexistent_instance_404(self):
        r = self.client.put("/api/instance/nope/meta", json={"name": "x"})
        self.assertEqual(r.status_code, 404)

    def test_meta_len_limit(self):
        r = self.client.put("/api/instance/sid1/meta", json={"name": "A" * 200})
        self.assertEqual(len(r.json()["name"]), 48)

    def test_meta_clear_removes_record(self):
        self.client.put("/api/instance/sid1/meta", json={"name": "x", "note": "y"})
        self.client.put("/api/instance/sid1/meta", json={"name": "", "note": ""})
        saved = json.loads((self.tmp / "instance_meta.json").read_text(encoding="utf-8"))
        self.assertEqual(saved, {})

    # ---- 异常通知配置 ----
    def test_notify_url_scheme_guard(self):
        r = self.client.put("/api/notify/config",
                            json={"enabled": True, "url": "file:///etc/passwd", "events": ["oom"]})
        self.assertEqual(r.status_code, 400)

    def test_notify_event_whitelist(self):
        r = self.client.put("/api/notify/config",
                            json={"enabled": True, "url": "https://h/x",
                                  "events": ["oom", "exit", "bogus"]})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["events"], ["oom", "exit"])

    def test_notify_roundtrip(self):
        self.client.put("/api/notify/config",
                        json={"enabled": True, "url": "https://h/x", "events": ["offline"]})
        self.assertEqual(self.client.get("/api/notify/config").json()["events"], ["offline"])

    # ---- 配置备份 / 恢复 ----
    def test_config_export_import_roundtrip(self):
        (self.tmp / "snippets.json").write_text(
            json.dumps([{"id": "s1", "name": "片段", "code": "return 1"}]), encoding="utf-8")
        backup = self.client.get("/api/config/export").json()
        self.assertEqual(backup["format"], "cdp-manager-backup")
        self.assertEqual(backup["data"]["snippets"][0]["id"], "s1")
        (self.tmp / "snippets.json").write_text("[]", encoding="utf-8")
        r = self.client.post("/api/config/import", json=backup)
        self.assertEqual(r.status_code, 428, r.text)
        self.assertEqual(r.json().get("action"), "config.restore")
        r = self.client.post("/api/config/import", json=backup,
                             headers=_approval_headers(self.client, "config.restore", "配置备份"))
        self.assertEqual(r.status_code, 200)
        self.assertIn("snippets", r.json()["restored"])
        self.assertEqual(json.loads((self.tmp / "snippets.json").read_text())[0]["id"], "s1")

    def test_config_import_reject_bad_format(self):
        r = self.client.post("/api/config/import", json={"format": "wrong"},
                             headers=_approval_headers(self.client, "config.restore", "配置备份"))
        self.assertEqual(r.status_code, 400)

    def test_config_import_skips_dirty_values(self):
        payload = {"format": "cdp-manager-backup", "version": 1,
                   "data": {"snippets": "not-a-list", "tags": 42}}
        r = self.client.post("/api/config/import", json=payload,
                             headers=_approval_headers(self.client, "config.restore", "配置备份"))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["restored"], [])

    def test_config_import_reject_future_version(self):
        payload = {"format": "cdp-manager-backup", "version": 999, "data": {}}
        r = self.client.post("/api/config/import", json=payload,
                             headers=_approval_headers(self.client, "config.restore", "配置备份"))
        self.assertEqual(r.status_code, 400)

    # ---- 批量打开网址（batch/exec 扩展 Page.navigate） ----
    def test_batch_navigate_normalizes_url(self):
        seen = {}

        def fake_cdp(sid, tid, method, params):
            seen["call"] = (sid, tid, method, params)
            return {"frameId": "f1"}

        with patch.object(main, "cdp_command", fake_cdp):
            r = self.client.post("/api/batch/exec", json={
                "targets": [{"sid": "sid1", "tid": "t1"}],
                "method": "Page.navigate", "params": {"url": "example.com"},
            })
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["results"][0]["ok"])
        self.assertEqual(seen["call"][2], "Page.navigate")
        self.assertEqual(seen["call"][3]["url"], "https://example.com")

    def test_batch_navigate_requires_url(self):
        r = self.client.post("/api/batch/exec", json={
            "targets": [], "method": "Page.navigate", "params": {"url": "  "}})
        self.assertEqual(r.status_code, 400)

    def test_batch_exec_rejects_unknown_method(self):
        r = self.client.post("/api/batch/exec", json={
            "targets": [], "method": "Page.close", "params": {}})
        self.assertEqual(r.status_code, 400)

    # ---- 异常主动通知发送 ----
    def test_notify_event_respects_config_and_dedupes(self):
        import app.features_core as fc
        self.client.put("/api/notify/config", json={
            "enabled": True, "url": "https://hooks.example.com/x", "events": ["oom"]})
        sent = []
        with patch.object(fc, "_post_webhook", lambda url, payload: sent.append((url, payload))):
            fc._notify_last.clear()
            self.assertTrue(main.notify_event("oom", "sid1", "OOM"))
            self.assertFalse(main.notify_event("oom", "sid1", "dup"))   # 冷却去重
            self.assertFalse(main.notify_event("exit", "sid1", "x"))    # 未订阅
            self.assertFalse(main.notify_event("bogus", "sid1", "x"))   # 非白名单
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][1]["event"], "oom")

    def test_notify_event_disabled_sends_nothing(self):
        import app.features_core as fc
        sent = []
        with patch.object(fc, "_post_webhook", lambda url, payload: sent.append((url, payload))):
            fc._notify_last.clear()
            self.assertFalse(main.notify_event("oom", "sid1", "x"))
        self.assertEqual(sent, [])


class ExtrasFeaturesTests(unittest.TestCase):
    """扩展功能回归：指纹自检、Cookies、代理池、保险库加密。"""

    @classmethod
    def setUpClass(cls):
        if not HAS_TESTCLIENT:
            raise unittest.SkipTest("需要 fastapi + httpx")
        cls.client = TestClient(main.app, raise_server_exceptions=False)

    def setUp(self):
        import app.store_core as sc
        import app.extras_core as ec
        self.ec = ec
        self.tmp = Path(tempfile.mkdtemp(prefix="cdpmgr-extras-"))
        files = {k: self.tmp / ("%s.json" % k) for k in sc.STORE_FILES}
        files["vault"] = self.tmp / "vault.json"
        self._patch = patch.dict(main.STORE_FILES, files)
        self._patch.start()
        self._inst_bak = dict(main.INSTANCES)
        main.INSTANCES.clear()
        main.INSTANCES["sid1"] = {"sid": "sid1", "status": "running",
                                  "container_id": "c1", "debug_port": 9222}
        with ec._vault_key_lock:
            ec._vault_key["key"] = None

    def tearDown(self):
        self._patch.stop()
        main.INSTANCES.clear()
        main.INSTANCES.update(self._inst_bak)
        with self.ec._vault_key_lock:
            self.ec._vault_key["key"] = None

    # ---- 代理池 ----
    def test_proxy_pool_parse_order_dedupe_and_invalid(self):
        text = ("http://1.2.3.4:8080\n"
                "# 注释\n"
                "socks5://5.6.7.8:1080\n"
                "http://1.2.3.4:8080\n"   # 重复
                "not-a-proxy\n"
                "\n")
        r = self.client.post("/api/proxy/pool/parse", json={"text": text})
        self.assertEqual(r.status_code, 200, r.text)
        d = r.json()
        self.assertEqual(d["proxies"], ["http://1.2.3.4:8080", "socks5://5.6.7.8:1080"])
        self.assertEqual(d["count"], 2)
        self.assertEqual(d["skipped"], 2)  # 重复 + 非法

    # ---- 指纹自检：规范化 + 路由 ----
    def test_normalize_fingerprint_filters_and_limits(self):
        raw = {"ua": "UA", "canvasHash": "a" * 900, "webgl": {"vendor": "V" * 900},
               "weird": "drop", "webdriver": True, "deviceMemory": 8}
        out = self.ec.normalize_fingerprint(raw)
        self.assertNotIn("weird", out)
        self.assertEqual(len(out["canvasHash"]), 500)
        self.assertEqual(len(out["webgl"]["vendor"]), 200)
        self.assertIs(out["webdriver"], True)
        self.assertEqual(out["deviceMemory"], 8)
        self.assertEqual(self.ec.normalize_fingerprint("bad"), {})

    def test_fingerprint_probe_ok_and_bad_target(self):
        def fake_cdp(sid, tid, method, params):
            return {"result": {"value": {"ua": "UA-X", "canvasHash": "abc123"}}}
        with patch.object(main, "cdp_command", fake_cdp):
            r = self.client.post("/api/fingerprint/probe", json={
                "targets": [{"sid": "sid1", "tid": "t1"}, {"sid": "sid1", "tid": "!!"}]})
        self.assertEqual(r.status_code, 200, r.text)
        results = r.json()["results"]
        self.assertTrue(results[0]["ok"])
        self.assertEqual(results[0]["fingerprint"]["ua"], "UA-X")
        self.assertFalse(results[1]["ok"])

    def test_fingerprint_probe_rejects_bad_targets(self):
        self.assertEqual(self.client.post("/api/fingerprint/probe", json={"targets": "x"}).status_code, 400)
        self.assertEqual(self.client.post("/api/fingerprint/probe", json={"targets": []}).status_code, 400)

    # ---- Cookies ----
    def test_cookies_export_and_clean(self):
        def fake_cdp(sid, tid, method, params):
            return {"cookies": [
                {"name": "a", "value": "1", "domain": ".x.com", "path": "/",
                 "httpOnly": True, "junk": "drop"},
                {"value": "no-name"},
            ]}
        with patch.object(main, "cdp_command", fake_cdp):
            r = self.client.post("/api/cookies/export", json={"sid": "sid1"})
        self.assertEqual(r.status_code, 200, r.text)
        d = r.json()
        self.assertEqual(d["count"], 1)
        self.assertNotIn("junk", d["cookies"][0])
        self.assertTrue(d["cookies"][0]["httpOnly"])

    def test_cookies_export_falls_back_to_page_target(self):
        """真实 cdp_command 拒绝空 tid：只传 sid 时自动挑页面目标重试（旧前端兼容）。"""
        calls = []

        def fake_cdp(sid, tid, method, params):
            calls.append(tid)
            if not main.valid_target_id(tid):
                raise ValueError("非法的标签 ID")
            return {"cookies": [{"name": "qa", "value": "1", "domain": ".x.com", "path": "/"}]}

        with patch.object(main, "cdp_command", fake_cdp), \
                patch.object(main, "cdp_http", lambda sid, path, method="GET", timeout=None: [
                    {"type": "other", "id": "BAD!"}, {"type": "page", "id": "TID1"}]):
            r = self.client.post("/api/cookies/export", json={"sid": "sid1"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["count"], 1)
        self.assertEqual(calls, ["", "TID1"])
        # 没有可用页面目标时给出清楚的 502 而不是空成功
        with patch.object(main, "cdp_command", fake_cdp), \
                patch.object(main, "cdp_http", lambda sid, path, method="GET", timeout=None: []):
            r2 = self.client.post("/api/cookies/export", json={"sid": "sid1"})
        self.assertEqual(r2.status_code, 502, r2.text)
        self.assertIn("没有可用标签页", r2.json()["detail"])
        # 显式传非法 tid 直接 400
        self.assertEqual(self.client.post("/api/cookies/export",
                                          json={"sid": "sid1", "tid": "BAD!"}).status_code, 400)

    def test_cookies_import_skips_incomplete(self):
        calls = []
        def fake_cdp(sid, tid, method, params):
            calls.append((method, params))
            return {}
        with patch.object(main, "cdp_command", fake_cdp):
            r = self.client.post("/api/cookies/import", json={"sid": "sid1", "tid": "TID1", "cookies": [
                {"name": "a", "value": "1", "domain": ".x.com", "path": "/"},
                {"name": "bad"},  # 无 domain/url → 跳过
            ]})
        self.assertEqual(r.status_code, 200, r.text)
        d = r.json()
        self.assertEqual(d["imported"], 1)
        self.assertEqual(d["skipped"], 1)
        self.assertEqual(calls[0][0], "Network.setCookies")

    def test_cookies_import_falls_back_to_page_target(self):
        """真实 cdp_command 拒绝空 tid：导入同样按页面目标回填，否则真实环境恒失败。"""
        calls = []

        def fake_cdp(sid, tid, method, params):
            calls.append((tid, method))
            if not main.valid_target_id(tid):
                raise ValueError("非法的标签 ID")
            return {}

        cookie = {"name": "a", "value": "1", "domain": ".x.com", "path": "/"}
        with patch.object(main, "cdp_command", fake_cdp), \
                patch.object(main, "cdp_http", lambda sid, path, method="GET", timeout=None: [
                    {"type": "other", "id": "BAD!"}, {"type": "page", "id": "TID1"}]):
            r = self.client.post("/api/cookies/import", json={"sid": "sid1", "cookies": [cookie]})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["imported"], 1)
        self.assertEqual(r.json()["errors"], [])
        self.assertEqual(calls, [("TID1", "Network.setCookies")])
        # 没有可用页面目标时给出清楚的 502，不假装成功
        with patch.object(main, "cdp_command", fake_cdp), \
                patch.object(main, "cdp_http", lambda sid, path, method="GET", timeout=None: []):
            r2 = self.client.post("/api/cookies/import", json={"sid": "sid1", "cookies": [cookie]})
        self.assertEqual(r2.status_code, 502, r2.text)
        self.assertIn("没有可用标签页", r2.json()["detail"])
        # 显式传非法 tid 直接 400；显式合法 tid 直接使用
        self.assertEqual(self.client.post("/api/cookies/import",
                         json={"sid": "sid1", "tid": "BAD!", "cookies": [cookie]}).status_code, 400)
        calls.clear()
        with patch.object(main, "cdp_command", fake_cdp):
            r3 = self.client.post("/api/cookies/import",
                                  json={"sid": "sid1", "tid": "TID9", "cookies": [cookie]})
        self.assertEqual(r3.status_code, 200, r3.text)
        self.assertEqual(calls, [("TID9", "Network.setCookies")])

    def test_cookies_requires_sid_and_valid_array(self):
        self.assertEqual(self.client.post("/api/cookies/export", json={}).status_code, 400)
        self.assertEqual(self.client.post("/api/cookies/import",
                         json={"sid": "sid1", "cookies": "x"}).status_code, 400)

    # ---- 保险库加密 ----
    def test_vault_encrypt_decrypt_roundtrip(self):
        key = self.ec._derive("correct horse battery", b"salt" * 4)
        blob = self.ec._encrypt(key, b"secret-value")
        self.assertNotIn(b"secret-value", blob["ct"].encode())
        self.assertEqual(self.ec._decrypt(key, blob), b"secret-value")
        with self.assertRaises(ValueError):
            self.ec._decrypt(self.ec._derive("wrong", b"salt" * 4), blob)

    def test_vault_init_unlock_lock_secret_roundtrip(self):
        r = self.client.post("/api/vault/init", json={"password": "strongpass"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(r.json()["unlocked"])
        # 已初始化不可重复
        self.assertEqual(self.client.post("/api/vault/init", json={"password": "againlong"}).status_code, 409)
        r = self.client.put("/api/vault/secrets", json={"name": "proxy-pw", "value": "p@ss"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn("proxy-pw", self.client.get("/api/vault/secrets").json()["names"])
        self.assertEqual(self.ec.get_vault_secret("proxy-pw"), "p@ss")
        self.assertEqual(self.client.post("/api/vault/lock").json()["unlocked"], False)
        self.assertEqual(self.ec.get_vault_secret("proxy-pw"), "")  # 锁定后读不到
        # 错误密码 401，正确密码解锁
        self.assertEqual(self.client.post("/api/vault/unlock", json={"password": "bad"}).status_code, 401)
        self.assertTrue(self.client.post("/api/vault/unlock", json={"password": "strongpass"}).json()["unlocked"])
        self.assertEqual(self.ec.get_vault_secret("proxy-pw"), "p@ss")

    def test_vault_short_password_rejected(self):
        self.assertEqual(self.client.post("/api/vault/init", json={"password": "123"}).status_code, 400)

    def test_vault_secret_requires_unlock(self):
        self.assertEqual(self.client.get("/api/vault/secrets").status_code, 423)
        self.assertEqual(self.client.put("/api/vault/secrets",
                         json={"name": "x", "value": "y"}).status_code, 423)

    def test_vault_secret_value_encrypted_on_disk(self):
        self.client.post("/api/vault/init", json={"password": "strongpass"})
        self.client.put("/api/vault/secrets", json={"name": "pw", "value": "topsecret"})
        raw = (self.tmp / "vault.json").read_text(encoding="utf-8")
        self.assertNotIn("topsecret", raw)
        self.assertNotIn("strongpass", raw)


if __name__ == "__main__":
    print("集成测试:", "启用" if HAS_TESTCLIENT else "跳过（本地缺少 fastapi/httpx）")
    unittest.main(verbosity=2)
