#!/usr/bin/env python3
"""真机 e2e：勾选「pydoll 伪装」前后，浏览器的语言 / DNT / 命令行真的变了吗。

为什么需要这个脚本
------------------
单元测试能证明「值设进了 pydoll 的 options 对象」，证明不了「Chrome 真的按它运行了」。
这里用两个端口、两次真实启动做前后对照——同一台机器、同一个 Chrome、同一份参数，
唯一的差别是有没有 PYDOLL_STEALTH=1：

  1. 命令行：stealth 开启时真实 Chrome 进程的命令行里必须出现
     --force-webrtc-ip-handling-policy=disable_non_proxied_udp
  2. navigator.language / navigator.languages：必须变成 zh-CN（关闭时是 Chrome 默认 en-US）
  3. navigator.doNotTrack：必须变成 "1"（关闭时通常不是）
  4. 启动器日志：必须打出 "pydoll stealth: on -> ..." 的生效清单

运行条件（缺任一即优雅 skip，exit 0）：
  - 一个装了 pydoll / websocket-client / requests 的 Python（复用 test_pydoll_downstream 的探测）
  - 一个可执行的 Chrome for Testing

配置（环境变量，均有合理默认值）：
  DOWNSTREAM_TEST_PY        带 pydoll 的 python（默认当前解释器）
  DOWNSTREAM_TEST_CHROME    chrome 可执行文件（默认自动探测）
  STEALTH_PROBE_PORT_OFF    「关闭」对照组的 CDP 端口（默认 9351）
  STEALTH_PROBE_PORT_ON     「开启」实验组的 CDP 端口（默认 9352）

示例：
  DOWNSTREAM_TEST_PY=./.venv_pydollcheck/Scripts/python.exe \\
  DOWNSTREAM_TEST_CHROME=./_slim_probe/chrome-win64/chrome.exe \\
  python probe_stealth_e2e.py
"""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import test_pydoll_downstream as t  # noqa: E402 - 复用它的启动器 / CDP 客户端 / 清理钩子

PORT_OFF = int(os.environ.get("STEALTH_PROBE_PORT_OFF", "9351"))
PORT_ON = int(os.environ.get("STEALTH_PROBE_PORT_ON", "9352"))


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


def probe(stealth: bool, port: int) -> dict:
    """起一次浏览器，读回语言 / DNT，并抓取进程命令行与启动器日志。"""
    t.PORT = port
    t.CDP = f"http://127.0.0.1:{port}"
    os.environ.pop("PYDOLL_STEALTH", None)
    os.environ.pop("PYDOLL_STEALTH_LANGUAGES", None)
    if stealth:
        os.environ["PYDOLL_STEALTH"] = "1"

    chrome = t._preflight()
    proc, _args_path, lines = t.start_launcher(chrome)
    out = {"stealth": stealth, "port": port}
    try:
        version = t.wait_for_cdp()
        client = t.CdpClient(version["webSocketDebuggerUrl"])
        try:
            tid = client.call("Target.createTarget", {"url": "about:blank"})["targetId"]
            sid = client.call(
                "Target.attachToTarget", {"targetId": tid, "flatten": True}
            )["sessionId"]
            raw = client.evaluate(
                "JSON.stringify({"
                " lang: navigator.language,"
                " langs: navigator.languages,"
                " dnt: navigator.doNotTrack"
                "})",
                sid,
            )
            out.update(json.loads(raw))
        finally:
            client.close()
        # 命令行要在 chrome 还活着的时候抓
        out["cmdline"] = chrome_cmdline(port)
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


def main() -> int:
    try:
        chrome = t._preflight()
    except t._Skip as exc:
        print(f"[SKIP] {exc}", flush=True)
        return 0
    # test_pydoll_downstream 把 websocket 的导入放在它自己的 main() 里（配合 _preflight
    # 探测），这里只 import 了模块没跑它的 main，所以要把模块级名字补上：
    # CdpClient 里的 websocket.create_connection 查的是该模块的全局。
    import websocket  # noqa: F401 - _preflight 已确认可导入
    t.websocket = websocket
    print(f"[INFO] chrome={chrome}", flush=True)

    print("\n=== 对照组：不勾伪装 ===", flush=True)
    off = probe(False, PORT_OFF)
    print(f"[OFF] language={off.get('lang')} languages={off.get('langs')} "
          f"dnt={off.get('dnt')}", flush=True)

    print("\n=== 实验组：勾选伪装 ===", flush=True)
    on = probe(True, PORT_ON)
    print(f"[ON ] language={on.get('lang')} languages={on.get('langs')} "
          f"dnt={on.get('dnt')}", flush=True)

    failures = []

    flag = "--force-webrtc-ip-handling-policy=disable_non_proxied_udp"
    if not on.get("cmdline"):
        failures.append("没抓到开启组的 chrome 命令行（无法核对 WebRTC 参数）")
    elif flag not in on["cmdline"]:
        failures.append(f"开启组的命令行里没有 {flag}")
    else:
        print(f"[OK] 真实 chrome 命令行含 {flag}", flush=True)
    if flag in (off.get("cmdline") or ""):
        failures.append("关闭组的命令行里居然也有 WebRTC 防泄漏参数（默认行为被改了）")
    else:
        print("[OK] 关闭组命令行不含该参数（默认行为未变）", flush=True)

    if not str(on.get("lang") or "").startswith("zh-CN"):
        failures.append(f"开启组 navigator.language 不是 zh-CN：{on.get('lang')!r}")
    else:
        print(f"[OK] 开启组 navigator.language={on['lang']}", flush=True)
    if not any(str(x).startswith("zh") for x in (on.get("langs") or [])):
        failures.append(f"开启组 navigator.languages 不含中文：{on.get('langs')!r}")
    else:
        print(f"[OK] 开启组 navigator.languages={on['langs']}", flush=True)
    # 语言这条能不能做「前后对照」取决于宿主机：Chrome 默认取系统界面语言。
    # 中文 Windows 本机默认就是 zh-CN，对照组一样是 zh-CN，没法靠它分辨；
    # Linux 容器里默认 en-US（镜像只留 en-US / zh-CN 语言包），那里才是对照组。
    if off.get("lang") == on.get("lang"):
        print(f"[INFO] 对照组语言与开启组相同（{off.get('lang')}）：本机系统语言本就是 "
              f"zh-CN，语言这条在本机不能作为判据；容器里默认为 en-US，才是对照组。"
              f"真正的判据看命令行与 DNT。", flush=True)
    else:
        print(f"[OK] 语言前后变化 {off.get('lang')} → {on.get('lang')}", flush=True)

    if on.get("dnt") != "1":
        failures.append(f"开启组 navigator.doNotTrack 应为 '1'，实际 {on.get('dnt')!r}")
    else:
        print("[OK] 开启组 DNT=1", flush=True)

    if "pydoll stealth: on ->" not in (on.get("launcher_log") or ""):
        failures.append("启动器日志里没有 'pydoll stealth: on ->' 生效清单")
    else:
        line = [ln for ln in on["launcher_log"].splitlines()
                if "pydoll stealth: on ->" in ln][0]
        print(f"[OK] 启动器日志：{line.strip()}", flush=True)
    if "pydoll stealth:" in (off.get("launcher_log") or ""):
        failures.append("关闭组也打了伪装日志，开关没起到隔离作用")

    print("", flush=True)
    if failures:
        for f in failures:
            print(f"[FAIL] {f}", flush=True)
        return 1
    print("=== 结论：pydoll 伪装开关在真实 Chrome 上确实生效，且默认行为未变 ===", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
