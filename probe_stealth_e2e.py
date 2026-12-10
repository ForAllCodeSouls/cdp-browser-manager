#!/usr/bin/env python3
"""真机 e2e：勾选「启动层伪装」前后，浏览器真的变了吗（两条启动路径都比）。

为什么需要这个脚本
------------------
单元测试能证明「值设进了 options 对象 / Preferences 文件」，证明不了「Chrome 真的按它
运行了」。这里对**每条启动路径**都做前后对照——同一台机器、同一个 Chrome、同一份参数，
唯一差别是有没有把伪装打开：

  路径 A（pydoll）  ：pydoll_start.py 拉起 Chrome，开关走 PYDOLL_STEALTH
  路径 B（chrome）  ：直接执行 start.sh 里求值出来的 CHROME_ARGS 拉起 Chrome，
                     偏好由真实的 chrome_stealth.py 写入，开关走 BROWSER_STEALTH

每条路径都核对三件事：
  1. 真实 chrome 进程的命令行里必须出现
     --force-webrtc-ip-handling-policy=disable_non_proxied_udp
  2. navigator.doNotTrack 必须变成 "1"
  3. navigator.language 必须是 zh-CN
     注意这条不能做「前后必须不同」的断言——Chrome 默认取系统界面语言，中文 Windows
     上对照组本来就是 zh-CN；Linux 容器里默认 en-US 才是天然对照组。

运行条件（缺任一即优雅 skip，exit 0）：
  - 一个装了 pydoll / websocket-client / requests 的 Python（复用 test_pydoll_downstream 的探测）
  - 一个可执行的 Chrome for Testing
  - bash（路径 B 要真实求值 start.sh 里的参数定义）

配置（环境变量，均有合理默认值）：
  DOWNSTREAM_TEST_PY        带 pydoll 的 python（默认当前解释器）
  DOWNSTREAM_TEST_CHROME    chrome 可执行文件（默认自动探测）
  STEALTH_PROBE_PORT_OFF    pydoll 路径「关闭」组端口（默认 9351）
  STEALTH_PROBE_PORT_ON     pydoll 路径「开启」组端口（默认 9352）
  STEALTH_PROBE_DIRECT_OFF  chrome 路径「关闭」组端口（默认 9353）
  STEALTH_PROBE_DIRECT_ON   chrome 路径「开启」组端口（默认 9354）

示例：
  DOWNSTREAM_TEST_PY=./.venv_pydollcheck/Scripts/python.exe \\
  DOWNSTREAM_TEST_CHROME=./_slim_probe/chrome-win64/chrome.exe \\
  python probe_stealth_e2e.py
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import test_pydoll_downstream as t  # noqa: E402 - 复用它的启动器 / CDP 客户端 / 清理钩子

PORT_PYDOLL_OFF = int(os.environ.get("STEALTH_PROBE_PORT_OFF", "9351"))
PORT_PYDOLL_ON = int(os.environ.get("STEALTH_PROBE_PORT_ON", "9352"))
PORT_DIRECT_OFF = int(os.environ.get("STEALTH_PROBE_DIRECT_OFF", "9353"))
PORT_DIRECT_ON = int(os.environ.get("STEALTH_PROBE_DIRECT_ON", "9354"))

WEBRTC_FLAG = "--force-webrtc-ip-handling-policy=disable_non_proxied_udp"
STEALTH_WRITER = ROOT / "chrome_stealth.py"

# navigator.userAgentData 只在安全上下文可用（data:/about:blank 不是），这里只读
# 与伪装直接相关的三个属性，避免踩那个老坑。
JS_STATE = (
    "JSON.stringify({"
    " lang: navigator.language,"
    " langs: navigator.languages,"
    " dnt: navigator.doNotTrack"
    "})"
)


def chrome_cmdline(port: int) -> str:
    """读真实 chrome 进程的命令行：Windows 走 WMI，*nix 走 /proc。"""
    marker = f"--remote-debugging-port={port}"
    if os.name == "nt":
        ps = (
            "Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
            f"Where-Object {{ $_.CommandLine -like '*{marker}*' }} | "
            "Select-Object -First 1 -ExpandProperty CommandLine"
        )
        p = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20,
        )
        return (p.stdout or "").strip()
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit():
            continue
        try:
            raw = (proc / "cmdline").read_bytes().decode("utf-8", "replace")
        except Exception:
            continue
        if marker in raw:
            return raw.replace("\x00", " ")
    return ""


def read_js_state(ws_url: str) -> dict:
    client = t.CdpClient(ws_url)
    try:
        tid = client.call("Target.createTarget", {"url": "about:blank"})["targetId"]
        sid = client.call(
            "Target.attachToTarget", {"targetId": tid, "flatten": True}
        )["sessionId"]
        return json.loads(client.evaluate(JS_STATE, sid))
    finally:
        client.close()


def _use_port(port: int) -> None:
    """wait_for_cdp / http_json / kill_test_chrome 都读模块级 PORT/CDP，切端口要一起改。"""
    t.PORT = port
    t.CDP = f"http://127.0.0.1:{port}"


# --------------------------------------------------------------- 路径 A：pydoll
def pydoll_probe(stealth: bool, port: int) -> dict:
    _use_port(port)
    for key in ("PYDOLL_STEALTH", "PYDOLL_STEALTH_LANGUAGES", "BROWSER_STEALTH_LANGUAGES"):
        os.environ.pop(key, None)
    if stealth:
        os.environ["PYDOLL_STEALTH"] = "1"

    chrome = t._preflight()
    proc, _args_path, lines = t.start_launcher(chrome)
    out = {"stealth": stealth, "port": port, "path": "pydoll"}
    try:
        version = t.wait_for_cdp()
        out.update(read_js_state(version["webSocketDebuggerUrl"]))
        out["cmdline"] = chrome_cmdline(port)  # 命令行要在 chrome 还活着时抓
    finally:
        t.kill_test_chrome()
        try:
            proc.terminate()
            proc.wait(timeout=20)
        except Exception:
            pass
        time.sleep(0.5)
        # start_launcher 用后台线程把 stdout 收进 lines 列表（管道已被它读走，
        # 这里不能再 communicate()，否则拿到空串）。
        out["launcher_log"] = "".join(lines)
    return out


# --------------------------------------------------------------- 路径 B：chrome 直接启动
def start_sh_args(stealth: bool, profile_dir: str) -> list:
    """用 bash 真实求值 start.sh 里的 CHROME_ARGS 与伪装参数块。

    不是抄一份参数，而是把源文件那一段原样跑一遍——start.sh 改了参数，探针跟着变，
    不会出现「探针绿、生产红」。
    """
    src = (ROOT / "start.sh").read_text(encoding="utf-8").replace("\r\n", "\n")
    begin = src.index("CHROME_ARGS=(")
    end = src.index("# 每实例独立代理")  # 数组 + 伪装参数块都落在这一区间
    block = src[begin:end]
    # 那一段里有 echo 日志（"browser stealth: ..."），必须把它的 stdout 丢到 stderr，
    # 否则日志会混进参数清单，被当成第一个参数传给 chrome（实测会让浏览器起不来）。
    script = (
        "#!/bin/bash\n"
        "set -e\n"
        "CDP_LISTEN_PORT=9223\n"
        f'PROFILE_DIR="{profile_dir}"\n'
        f"BROWSER_STEALTH={1 if stealth else 0}\n"
        "{\n" + block + "} 1>&2\n"
        + 'for _a in "${CHROME_ARGS[@]}"; do printf \'%s\\n\' "$_a"; done\n'
    )
    p = subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=30,
    )
    if p.returncode != 0:
        raise RuntimeError(f"求值 start.sh 参数失败: {(p.stderr or '').strip()[:300]}")
    return [ln for ln in p.stdout.splitlines() if ln.strip()]


def direct_probe(stealth: bool, port: int) -> dict:
    """完全按 start.sh 的 chrome 分支来：真实参数 + 真实偏好写入器 + 真实 Chrome。"""
    _use_port(port)
    profile_dir = tempfile.mkdtemp(prefix="cdp-direct-stealth-")
    args = [a for a in start_sh_args(stealth, profile_dir)
            if not a.startswith("--remote-debugging-port=")]
    args += [f"--remote-debugging-port={port}", "--headless=new"]

    out = {"stealth": stealth, "port": port, "path": "chrome"}
    writer_log = ""
    if stealth:
        # 与 start.sh 同一句：python3 chrome_stealth.py "$PROFILE_DIR"
        w = subprocess.run(
            [sys.executable, str(STEALTH_WRITER), profile_dir],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
        )
        writer_log = (w.stdout or "") + (w.stderr or "")
        out["writer_rc"] = w.returncode

    proc = subprocess.Popen(
        [str(t._preflight()), *args, "about:blank"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace",
    )
    log_lines = []
    threading.Thread(
        target=lambda: [log_lines.append(ln) for ln in proc.stdout], daemon=True
    ).start()
    try:
        version = t.wait_for_cdp()
        out.update(read_js_state(version["webSocketDebuggerUrl"]))
        out["cmdline"] = chrome_cmdline(port)
    finally:
        t.kill_test_chrome()
        try:
            proc.terminate()
            proc.wait(timeout=20)
        except Exception:
            pass
        time.sleep(0.5)
        out["launcher_log"] = writer_log + "".join(log_lines)
        shutil.rmtree(profile_dir, ignore_errors=True)
    return out


# --------------------------------------------------------------- 判据
def check(tag: str, off: dict, on: dict, failures: list) -> None:
    print(f"\n[{tag}] 关闭组 language={off.get('lang')} dnt={off.get('dnt')}", flush=True)
    print(f"[{tag}] 开启组 language={on.get('lang')} dnt={on.get('dnt')}", flush=True)

    if not on.get("cmdline"):
        failures.append(f"{tag}: 没抓到开启组的 chrome 命令行")
    elif WEBRTC_FLAG not in on["cmdline"]:
        failures.append(f"{tag}: 开启组命令行里没有 {WEBRTC_FLAG}")
    else:
        print(f"[OK] {tag}: 真实 chrome 命令行含 WebRTC 防泄漏参数", flush=True)

    if WEBRTC_FLAG in (off.get("cmdline") or ""):
        failures.append(f"{tag}: 关闭组命令行里也有 WebRTC 参数（默认行为被改了）")
    else:
        print(f"[OK] {tag}: 关闭组命令行不含该参数（默认行为未变）", flush=True)

    if on.get("dnt") != "1":
        failures.append(f"{tag}: 开启组 navigator.doNotTrack 应为 '1'，实际 {on.get('dnt')!r}")
    else:
        print(f"[OK] {tag}: 开启组 DNT=1", flush=True)

    if not str(on.get("lang") or "").startswith("zh-CN"):
        failures.append(f"{tag}: 开启组 navigator.language 不是 zh-CN：{on.get('lang')!r}")
    elif not any(str(x).startswith("zh") for x in (on.get("langs") or [])):
        failures.append(f"{tag}: 开启组 navigator.languages 不含中文：{on.get('langs')!r}")
    else:
        print(f"[OK] {tag}: 开启组 language={on['lang']} languages={on['langs']}", flush=True)

    if off.get("lang") == on.get("lang"):
        print(f"[INFO] {tag}: 对照组语言与开启组相同（{off.get('lang')}）——本机系统语言"
              f"本就是中文，语言这条在本机不能做「前后必须不同」的断言；容器里默认 "
              f"en-US 才是天然对照组。判据看命令行与 DNT。", flush=True)
    else:
        print(f"[OK] {tag}: 语言前后变化 {off.get('lang')} → {on.get('lang')}", flush=True)


def main() -> int:
    try:
        t._preflight()
    except t._Skip as exc:
        print(f"[SKIP] {exc}", flush=True)
        return 0
    # test_pydoll_downstream 把 websocket 的导入放在它自己的 main() 里（配合 _preflight
    # 探测），这里只 import 了模块没跑它的 main，所以要把模块级名字补上：
    # CdpClient 里的 websocket.create_connection 查的是该模块的全局。
    import websocket  # noqa: F401 - _preflight 已确认可导入
    t.websocket = websocket
    if not shutil.which("bash"):
        print("[SKIP] 没有 bash，无法真实求值 start.sh 的参数定义", flush=True)
        return 0
    print(f"[INFO] chrome={t._preflight()}", flush=True)

    failures = []

    print("\n=== 路径 A：pydoll 启动 ===", flush=True)
    a_off = pydoll_probe(False, PORT_PYDOLL_OFF)
    a_on = pydoll_probe(True, PORT_PYDOLL_ON)
    check("pydoll", a_off, a_on, failures)
    if "pydoll stealth: on ->" not in (a_on.get("launcher_log") or ""):
        failures.append("pydoll: 启动器日志里没有 'pydoll stealth: on ->' 生效清单")
    else:
        print("[OK] pydoll: 启动器日志有生效清单", flush=True)
    if "pydoll stealth:" in (a_off.get("launcher_log") or ""):
        failures.append("pydoll: 关闭组也打了伪装日志，开关没起到隔离作用")

    print("\n=== 路径 B：chrome 直接启动（参数取自 start.sh）===", flush=True)
    b_off = direct_probe(False, PORT_DIRECT_OFF)
    b_on = direct_probe(True, PORT_DIRECT_ON)
    check("chrome", b_off, b_on, failures)
    if b_on.get("writer_rc") != 0:
        failures.append(f"chrome: chrome_stealth.py 返回 {b_on.get('writer_rc')}")
    elif "chrome stealth: on ->" not in (b_on.get("launcher_log") or ""):
        failures.append("chrome: 偏好写入脚本没有打出生效清单")
    else:
        print("[OK] chrome: chrome_stealth.py 写入成功", flush=True)
    if b_off.get("writer_rc") is not None:
        failures.append("chrome: 关闭组不该调用偏好写入脚本")

    print("", flush=True)
    if failures:
        for f in failures:
            print(f"[FAIL] {f}", flush=True)
        return 1
    print("=== 结论：两条启动路径的伪装开关都在真实 Chrome 上生效，且默认行为未变 ===",
          flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
