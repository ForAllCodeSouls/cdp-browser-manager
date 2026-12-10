#!/usr/bin/env python3
"""对照实验：headless-new 内核下 StealthGuard 是否真的把 HeadlessChrome 盖掉。

为什么单独做这个实验
--------------------
test_pydoll_downstream.py 用的是有头 Chrome，而有头 Chrome 原生 UA 本来就是
Chrome/158.0.0.0，StealthGuard 覆盖成的也是同一个串——所以「UA 被覆盖成功」
在有头模式下证明不了覆盖真的生效（覆盖与否结果相同）。

headless-new 原生 UA 是 HeadlessChrome/...，只有覆盖真的作用到页面，才会变成
不带 HeadlessChrome 的 Chrome/...。本实验在【同一个页面】上：
  1. 接管前读 UA → 应含 HeadlessChrome
  2. 启动 StealthGuard 接管
  3. 接管后读同一页面 UA → 应不含 HeadlessChrome，且形如 Chrome/<major>.0.0.0
两步结果不同，才真正证明身份伪装对 headless 内核实打实生效。

为什么 CI 里没有这一步
--------------------
CI 的 ci_browser_tests.py 只在 full 模式验「身份天然干净」，headless 模式因无
manager/StealthGuard 守护而跳过身份验证；headless 内核实测原生确实报 HeadlessChrome。
本脚本补的正是「headless 内核上 StealthGuard 能否真的盖掉」这块缺口。CI 里没有
manager，也无 headless-shell 二进制可供本地复现，故作为可选真机 e2e 留在仓库，
有环境的机器上跑（缺依赖自动跳过）。沿用 test_pydoll_downstream.py 的环境变量：
  DOWNSTREAM_TEST_PY / DOWNSTREAM_TEST_CHROME / DOWNSTREAM_TEST_PORT / DOWNSTREAM_TEST_ARGS_FILE
其中 DOWNSTREAM_TEST_ARGS_FILE 需指向含 --headless=new 的参数清单。
"""

import json
import sys
import time
from pathlib import Path

SYNC = Path(__file__).resolve().parent
sys.path.insert(0, str(SYNC))

import test_pydoll_downstream as t  # noqa: E402


def main() -> int:
    chrome = t._preflight()
    import websocket  # noqa: F401
    t.websocket = websocket
    from app.stealth import StealthGuard, browser_major

    proc = None
    guard = None
    client = None
    page_server = None
    try:
        page_server, page_url = t.start_local_page_server()
        proc, args_path, output = t.start_launcher(chrome)
        version = t.wait_for_cdp()
        print(f"[OK] 拉起 headless 浏览器: {version.get('Browser')}", flush=True)
        major = browser_major(t.CDP)

        client = t.CdpClient(version["webSocketDebuggerUrl"])
        tid = client.call("Target.createTarget", {"url": page_url})["targetId"]
        sid = client.call(
            "Target.attachToTarget", {"targetId": tid, "flatten": True}
        )["sessionId"]

        native_ua = client.evaluate("navigator.userAgent", sid) or ""
        print(f"[NATIVE] 接管前 UA: {native_ua}", flush=True)
        if "HeadlessChrome" not in native_ua:
            print("[SKIP] 该内核原生 UA 不含 HeadlessChrome，本对照实验不适用", flush=True)
            return 0

        log = t.FakeLog()
        guard = StealthGuard("headless", t.CDP, log)
        guard.start()
        end = time.time() + 15
        while time.time() < end and not any("已接管浏览器" in x for x in log.lines):
            time.sleep(0.2)
        assert any("已接管浏览器" in x for x in log.lines), (
            "StealthGuard 未能接管；日志:\n" + "\n".join(log.lines)
        )

        patched_ua = ""
        for _ in range(30):
            patched_ua = client.evaluate("navigator.userAgent", sid) or ""
            if "HeadlessChrome" not in patched_ua and f"Chrome/{major}" in patched_ua:
                break
            time.sleep(0.25)
        print(f"[PATCHED] 接管后 UA: {patched_ua}", flush=True)

        assert "HeadlessChrome" in native_ua, native_ua
        assert "HeadlessChrome" not in patched_ua, (
            f"接管后仍残留 HeadlessChrome：{patched_ua!r}"
        )
        assert f"Chrome/{major}.0.0.0" in patched_ua, (
            f"接管后 UA 不是预期的 Chrome/{major}.0.0.0：{patched_ua!r}"
        )
        assert native_ua != patched_ua, "UA 前后一致，覆盖可能没生效"

        brands = json.loads(
            client.evaluate(
                "JSON.stringify(navigator.userAgentData.brands.map(b=>[b.brand,b.version]))",
                sid,
            )
            or "[]"
        )
        assert ["Chromium", major] in brands, brands
        print(f"[OK] brands 覆盖正确: {brands}", flush=True)

        print("\n=== 结论：headless-new 下 HeadlessChrome 已被 StealthGuard 盖掉 ===",
              flush=True)
        return 0
    except Exception as exc:
        print(f"\n=== 失败: {type(exc).__name__}: {exc} ===", flush=True)
        return 1
    finally:
        if guard is not None:
            try:
                guard.stop()
            except Exception:
                pass
        if client is not None:
            client.close()
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except Exception:
                proc.kill()
        try:
            t.kill_test_chrome()
        except Exception:
            pass
        if page_server is not None:
            try:
                page_server.shutdown()
            except Exception:
                pass


if __name__ == "__main__":
    try:
        sys.exit(main())
    except t._Skip as exc:
        print(f"[SKIP] {exc}", flush=True)
        sys.exit(0)
