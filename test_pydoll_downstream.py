#!/usr/bin/env python3
"""可选 e2e：pydoll 启动的浏览器能否配合 manager 的下游 CDP 功能正常工作。

这是启动器功能里此前唯一没被覆盖的组合：pydoll_start.py 在启动成功后会
主动 close() 自己的 CDP 连接，manager 的 StealthGuard / DevTools / 低暴露
抓包都要另起连接访问同一浏览器。本测试真跑完整链路：

  1. 用 pydoll_start.py 拉起真实 Chrome（带 --remote-debugging-port 等参数）
  2. 直接实例化项目里的 app.stealth.StealthGuard，走它的真实连接与打补丁逻辑
  3. 在守护运行期间新建页面，验证身份覆盖确实作用到页面（独立 CDP 会话读回）
  4. 验证 DevTools 所需的 Runtime.enable、低暴露抓包所需的 Network.enable
     在同一浏览器上仍可用，且页面 WS 端点可被第三方连接
  5. 验证守护 stop() 后能干净退出，以及浏览器死亡后看门狗主动退出

用真实浏览器而非 mock，因为要证明的是「两条独立 CDP 连接并存」这个只有
真 Chrome 才能验证的性质。

运行条件（缺任一即优雅 skip，exit 0，不污染 CI）：
  - 一个装了 pydoll / websocket-client / requests 的 Python
  - 一个可执行的 Chrome for Testing
  - 该 Python 能 import 项目里的 app.stealth

配置（环境变量，均有合理默认值）：
  DOWNSTREAM_TEST_PY       带 pydoll 的 python（默认当前解释器）
  DOWNSTREAM_TEST_CHROME   chrome 可执行文件（默认自动探测常见位置）
  DOWNSTREAM_TEST_PORT     CDP 端口（默认 9333，换端口可避开 TIME_WAIT）
  DOWNSTREAM_TEST_ARGS_FILE 现成的参数清单（每行一个参数）。指定后直接用它，
                           验证 start.sh 真实产出的完整参数集而非内置简化清单。

示例（简化参数）：
  DOWNSTREAM_TEST_PY=./.venv_pydollcheck/Scripts/python.exe \\
  DOWNSTREAM_TEST_CHROME=./_slim_probe/chrome-win64/chrome.exe \\
  python test_pydoll_downstream.py

示例（生产真实参数集，从 start.sh 的 CHROME_ARGS 原样导出成文件）：
  DOWNSTREAM_TEST_ARGS_FILE=/path/to/real_chrome_args.txt \\
  python test_pydoll_downstream.py
"""

import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SYNC = ROOT


def _find_chrome(explicit: str) -> Path | None:
    """按显式路径 → 环境变量 → 常见位置顺序找一个可执行 Chrome。"""
    candidates = []
    if explicit:
        candidates.append(Path(explicit))
    for env in ("CHROME_BIN", "CHROME_PATH"):
        if os.environ.get(env):
            candidates.append(Path(os.environ[env]))
    candidates += [
        ROOT / "_slim_probe" / "chrome-win64" / "chrome.exe",  # 本机 e2e 产物
        ROOT / "_slim_probe" / "chrome-win64" / "chrome",
        Path("/usr/bin/chrome"),
        Path("/usr/bin/google-chrome"),
        Path("/usr/bin/chromium"),
    ]
    for c in candidates:
        if c.is_file() and os.access(str(c), os.X_OK):
            return c
    return None


PY = Path(os.environ.get("DOWNSTREAM_TEST_PY", sys.executable))
PORT = int(os.environ.get("DOWNSTREAM_TEST_PORT", "9333"))
CDP = f"http://127.0.0.1:{PORT}"


class _Skip(Exception):
    """环境不满足时抛出，交给 main 统一打印 skip 原因并以 0 退出。"""


def kill_test_chrome() -> subprocess.CompletedProcess | None:
    """按命令行精确匹配杀掉本次测试端口的 chrome 主进程，绝不按进程名通配。

    只匹配 --remote-debugging-port={PORT}，不会误伤机器上其他 Chrome；launcher
    的 python 进程命令行里没有这个字符串（端口走环境变量），也不会被误杀。
    """
    marker = f"--remote-debugging-port={PORT}"
    if os.name == "nt":
        ps = (
            "Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
            f"Where-Object {{ $_.CommandLine -like '*{marker}*' }} | "
            "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"
        )
        return subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=15,
        )
    # Unix：pkill -f 按完整命令行匹配；|| true 保证没匹配到时不算失败
    return subprocess.run(
        ["sh", "-c", f"pkill -f '{marker}' 2>/dev/null || true"],
        capture_output=True, text=True, timeout=15,
    )



class FakeLog:
    """StealthGuard 只用到 info/warning/debug 三个方法。"""

    def __init__(self):
        self.lines = []

    def _add(self, level, msg, *args):
        try:
            text = msg % args if args else str(msg)
        except Exception:
            text = str(msg) + " " + " ".join(map(str, args))
        self.lines.append(f"[{level}] {text}")
        print(text, flush=True)

    def info(self, msg, *args):
        self._add("INFO", msg, *args)

    def warning(self, msg, *args):
        self._add("WARN", msg, *args)

    def debug(self, msg, *args):
        self._add("DEBUG", msg, *args)


class CdpClient:
    """独立的浏览器级 CDP 客户端，模拟 DevTools 面板 / 外部抓包程序。"""

    def __init__(self, url, timeout=1.0):
        self.ws = websocket.create_connection(url, timeout=timeout, suppress_origin=True)
        self.n = 0
        self.events = []

    def call(self, method, params=None, session_id=None, timeout=10):
        self.n += 1
        cid = self.n
        frame = {"id": cid, "method": method, "params": params or {}}
        if session_id:
            frame["sessionId"] = session_id
        self.ws.send(json.dumps(frame))
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                msg = json.loads(self.ws.recv())
            except websocket.WebSocketTimeoutException:
                continue
            if msg.get("method"):
                self.events.append(msg)
                continue
            if msg.get("id") == cid:
                if "error" in msg:
                    raise RuntimeError(f"{method} 返回错误: {msg['error']}")
                return msg.get("result", {})
        raise TimeoutError(f"{method} 响应超时")

    def evaluate(self, expression, session_id):
        res = self.call(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True},
            session_id=session_id,
        )
        if "exceptionDetails" in res:
            raise RuntimeError(f"JS 求值失败: {res['exceptionDetails']}")
        return res.get("result", {}).get("value")

    def close(self):
        try:
            self.ws.close()
        except Exception:
            pass


def http_json(path, timeout=5):
    with urllib.request.urlopen(CDP + path, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def start_local_page_server():
    """navigator.userAgentData 只在安全上下文可用，用 127.0.0.1 供给测试页面。"""

    class QuietServer(http.server.ThreadingHTTPServer):
        def handle_error(self, request, client_address):
            pass  # chrome 被杀时对测试页的半开连接会触发 reset，静默掉

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"<!doctype html><html><body>downstream</body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = QuietServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}/"


def wait_for_cdp(deadline_s=40):
    end = time.time() + deadline_s
    last = None
    while time.time() < end:
        try:
            data = http_json("/json/version", timeout=2)
            if data.get("webSocketDebuggerUrl"):
                return data
        except Exception as exc:
            last = exc
        time.sleep(0.25)
    raise RuntimeError(f"CDP 端点 {CDP} 在 {deadline_s}s 内未就绪: {last}")


def start_launcher(chrome: Path):
    args_file = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", suffix=".txt", delete=False
    )
    source = os.environ.get("DOWNSTREAM_TEST_ARGS_FILE", "")
    if source:
        # 用 start.sh 真实产出的参数清单（生产路径），把端口换成测试端口。
        # pydoll_start.py 的 read_args() 会剔除 --remote-debugging-port=，
        # 端口实际由 PYDOLL_PORT 决定，这里替换只为清单语义一致。
        raw = Path(source).read_text(encoding="utf-8")
        lines = []
        for line in raw.splitlines():
            line = line.strip()
            if line.startswith("--remote-debugging-port="):
                line = f"--remote-debugging-port={PORT}"
            if line:
                lines.append(line)
        args_file.write("\n".join(lines) + "\n")
        print(f"[INFO] 使用真实参数清单 {source}: {len(lines)} 项", flush=True)
    else:
        args_file.write(
            f"--remote-debugging-port={PORT}\n"
            "--no-first-run\n"
            "--no-default-browser-check\n"
            "--disable-blink-features=AutomationControlled\n"
        )
    args_file.close()

    env = os.environ.copy()
    env.update(
        {
            "PYDOLL_ARGS_FILE": args_file.name,
            "PYDOLL_BIN": str(chrome),
            "PYDOLL_PORT": str(PORT),
            "PYDOLL_START_TIMEOUT": "30",
            "PYDOLL_PROBE_INTERVAL": "2",
            "PYDOLL_PROBE_MAX_MISS": "3",
        }
    )
    proc = subprocess.Popen(
        [str(PY), str(SYNC / "pydoll_start.py")],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )
    output = []

    def drain():
        for line in proc.stdout:
            output.append(line)
            print("[launcher]", line.rstrip(), flush=True)

    t = threading.Thread(target=drain, daemon=True)
    t.start()
    return proc, args_file.name, output


def _preflight() -> Path:
    """缺依赖就抛 _Skip；返回找到的 Chrome 路径。"""
    if not PY.exists():
        raise _Skip(f"找不到 Python: {PY}（可用 DOWNSTREAM_TEST_PY 指定）")
    # 先探测解释器能否 import 真跑所需依赖（CI 里常有 Chrome 却没 pydoll）
    probe = subprocess.run(
        [str(PY), "-c", "import pydoll.browser.chromium, websocket, requests"],
        capture_output=True, text=True, timeout=30,
    )
    if probe.returncode != 0:
        raise _Skip(
            f"解释器 {PY} 缺少 pydoll/websocket-client/requests: "
            + (probe.stderr or "").strip()[:200]
        )
    chrome = _find_chrome(os.environ.get("DOWNSTREAM_TEST_CHROME", ""))
    if chrome is None:
        raise _Skip("找不到可执行的 Chrome（可用 DOWNSTREAM_TEST_CHROME 指定）")
    return chrome


def main():
    chrome = _preflight()
    global websocket
    import websocket  # _preflight 已确认可导入，这里不会失败

    sys.path.insert(0, str(SYNC))
    from app.stealth import StealthGuard, browser_major

    page_server, page_url = start_local_page_server()
    proc, args_path, output = start_launcher(chrome)
    guard = None
    clients = []
    try:
        version = wait_for_cdp()
        print(f"[OK] pydoll 启动器已拉起浏览器: {version.get('Browser')}", flush=True)

        # 关键前提：pydoll 自己的连接已 close，但 browser WS 仍可被第三方连上。
        ws_url = version["webSocketDebuggerUrl"]
        probe = websocket.create_connection(ws_url, timeout=5, suppress_origin=True)
        probe.close()
        print("[OK] pydoll close() 之后 browser WS 仍可被独立客户端连接", flush=True)

        major = browser_major(CDP)
        print(f"[OK] browser_major() = {major}", flush=True)

        log = FakeLog()
        guard = StealthGuard("downstream", CDP, log)
        assert guard._ws_url().startswith("ws://"), guard._ws_url()
        guard.start()

        # 等守护真正接管浏览器（拿到「已接管」日志），再新建页面测 autoAttach。
        end = time.time() + 15
        while time.time() < end and not any("已接管浏览器" in x for x in log.lines):
            time.sleep(0.2)
        assert any("已接管浏览器" in x for x in log.lines), (
            "StealthGuard 没能接管 pydoll 启动的浏览器；日志:\n" + "\n".join(log.lines)
        )
        print("[OK] StealthGuard 已通过 browser WS 接管浏览器", flush=True)

        # 守护运行期间新建页面 —— 走 autoAttach 路径，不是 _patch_existing。
        cdp = CdpClient(guard._ws_url())
        clients.append(cdp)
        tid = cdp.call("Target.createTarget", {"url": page_url})["targetId"]
        sid = cdp.call("Target.attachToTarget", {"targetId": tid, "flatten": True})[
            "sessionId"
        ]
        print(f"[OK] 独立会话新建并 attach 页面 target={tid[:8]}", flush=True)

        expected_ua = f"Chrome/{major}.0.0.0"
        ua = ""
        for _ in range(40):
            ua = cdp.evaluate("navigator.userAgent", sid) or ""
            if expected_ua in ua and "HeadlessChrome" not in ua:
                break
            time.sleep(0.25)
        assert expected_ua in ua and "HeadlessChrome" not in ua, (
            f"页面 UA 未被 StealthGuard 覆盖: {ua!r}"
        )
        print(f"[OK] 页面 UA 已被覆盖: {ua}", flush=True)

        brands = cdp.evaluate(
            "JSON.stringify(navigator.userAgentData.brands.map(b=>[b.brand,b.version]))",
            sid,
        )
        brands = json.loads(brands)
        assert ["Chromium", major] in brands, brands
        assert ["Not.A/Brand", "24"] in brands, brands
        print(f"[OK] Client Hints brands 已被覆盖: {brands}", flush=True)

        webdriver = cdp.evaluate("navigator.webdriver", sid)
        assert webdriver is False, f"navigator.webdriver 应为 False，实为 {webdriver!r}"
        print("[OK] navigator.webdriver = False", flush=True)

        # DevTools 面板路径：Runtime.enable 必须能在同一页面开起来并收到事件。
        cdp.call("Runtime.enable", {}, session_id=sid)
        print("[OK] DevTools 所需 Runtime.enable 在独立会话可用", flush=True)

        # 低暴露抓包路径：Network.enable 必须可用（network-quiet 模式只订阅这一域）。
        cdp.call("Network.enable", {}, session_id=sid)
        print("[OK] 低暴露抓包所需 Network.enable 在独立会话可用", flush=True)

        # 页面 WS 端点必须能被第三方直连（manager 的代理 / Playwright 等）。
        pages = http_json("/json/list")
        page = next((p for p in pages if p.get("id") == tid), None)
        assert page and page.get("webSocketDebuggerUrl"), (
            f"/json/list 里找不到页面 {tid}"
        )
        third = websocket.create_connection(
            page["webSocketDebuggerUrl"], timeout=5, suppress_origin=True
        )
        third.close()
        print("[OK] 页面 WS 端点可被第三方连接", flush=True)

        guard.stop()
        time.sleep(1)
        assert not guard._thread.is_alive(), "StealthGuard stop() 后线程仍在运行"
        print("[OK] StealthGuard stop() 后干净退出", flush=True)

        # 看门狗：pydoll 启动方式下 python 是浏览器父进程，浏览器死了必须主动
        # 非 0 退出，restart_policy 才会重建容器（否则就是「容器活着但没浏览器」
        # 的假活实例）。这里按命令行精确匹配杀掉本次测试拉起的那个 chrome 主进程，
        # 模拟「浏览器进程死亡」。绝不按进程名通配，避免误杀机器上其他 Chrome。
        print("[INFO] 杀掉本次测试的 chrome 主进程，观察看门狗...", flush=True)
        kill = kill_test_chrome()
        if kill is not None:
            print(f"[INFO] 杀进程返回码={kill.returncode} "
                  f"stderr={(kill.stderr or '').strip()[:200]}", flush=True)

        # 断言 1：cdp 端点确实断了 —— 否则下面 rc!=0 可能是别的原因（如端口占用
        # 导致启动失败），不能算看门狗走通。
        end = time.time() + 8
        cdp_down = False
        while time.time() < end:
            try:
                http_json("/json/version", timeout=1)
            except Exception:
                cdp_down = True
                break
            time.sleep(0.25)
        assert cdp_down, "杀掉 chrome 后 CDP 端点仍可访问，无法验证看门狗"
        print("[OK] chrome 已死，CDP 端点不可访问", flush=True)

        end = time.time() + 20
        while time.time() < end and proc.poll() is None:
            time.sleep(0.25)
        rc = proc.poll()
        assert rc is not None, "浏览器关闭后 20s 内启动器看门狗未退出（假活实例）"
        assert rc != 0, f"浏览器死亡时看门狗应以非 0 退出触发重建，实为 {rc}"
        # 断言 2：必须是看门狗的探测失败路径触发退出，而不是启动阶段就崩了。
        launcher_log = "".join(output)
        assert "CDP 探测失败" in launcher_log and "浏览器已无响应，退出" in launcher_log, (
            "启动器虽非 0 退出，但输出里没有看门狗探测失败日志，"
            "不能证明是看门狗路径；launcher 输出:\n" + launcher_log
        )
        assert "FailedToStartBrowser" not in launcher_log, (
            "launcher 输出含 FailedToStartBrowser，说明启动阶段就失败了，"
            "本次绿灯无效；launcher 输出:\n" + launcher_log
        )
        print(f"[OK] 浏览器死亡后看门狗探测失败并退出 rc={rc}（触发容器重建）", flush=True)

        print("\n=== 全部下游兼容性检查通过 ===", flush=True)
        return 0
    except Exception as exc:
        print(f"\n=== 失败: {type(exc).__name__}: {exc} ===", flush=True)
        print("--- launcher 输出 ---\n" + "".join(output), flush=True)
        return 1
    finally:
        if guard is not None:
            try:
                guard.stop()
            except Exception:
                pass
        for c in clients:
            c.close()
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
        # launcher 的 python 进程被强杀时 chrome 会变孤儿，兜底按端口精确清理，
        # 绝不用进程名通配，避免误杀机器上其他 Chrome。
        try:
            kill_test_chrome()
        except Exception:
            pass
        try:
            os.unlink(args_path)
        except OSError:
            pass
        page_server.shutdown()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except _Skip as exc:
        # 环境不满足（缺 Chrome / pydoll / 依赖）时优雅跳过，不污染 CI。
        print(f"[SKIP] {exc}", flush=True)
        sys.exit(0)
