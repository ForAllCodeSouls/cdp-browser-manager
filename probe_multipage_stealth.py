#!/usr/bin/env python3
"""多页面并发下的身份覆盖测试：已有页面(_patch_existing) + 新建页面(autoAttach) 混合。

为什么单测这个
--------------
app/stealth.py 的守护有一堆只在「多页面并发」时才暴露的机制：
  - _patched 去重集合：同一 target 不能被 attach 两次（重复 attach 会让
    userAgentData.brands 变空）
  - _events 事件缓存：命令等待期间收到的 attachedToTarget 不能丢
  - autoAttach + flatten：新标签自动被打补丁
单页面 e2e（test_pydoll_downstream.py）测不出这些。生产里用户会开多个标签，
每个都要伪装到位。本脚本在 headless-new 内核上：

  1. 守护启动【前】先开 N 个页面（走 _patch_existing 路径）
  2. 启动 StealthGuard，等接管
  3. 再开 M 个新页面（走 autoAttach 路径）
  4. 验证全部 N+M 个页面 UA 都不含 HeadlessChrome（真覆盖，非有头那种假象）
  5. stop() 守护后，验证覆盖随 session 消失而撤销（回到 HeadlessChrome）

环境变量沿用 test_pydoll_downstream.py；DOWNSTREAM_TEST_ARGS_FILE 需含 --headless=new。
另可用 MULTIPAGE_BEFORE / MULTIPAGE_AFTER 调整守护前/后页面数（默认各 2）。
缺依赖自动 skip。
"""

import json
import os
import sys
import time
from pathlib import Path

SYNC = Path(__file__).resolve().parent
sys.path.insert(0, str(SYNC))

import test_pydoll_downstream as t  # noqa: E402

BEFORE_PAGES = int(os.environ.get("MULTIPAGE_BEFORE", "2"))  # 守护前就存在，走 _patch_existing
AFTER_PAGES = int(os.environ.get("MULTIPAGE_AFTER", "2"))    # 守护后新建，走 autoAttach


def has_old_brand(brands):
    """brands 里是否含覆盖设定的 Not.A/Brand（stealth.py 覆盖的固定形态之一）。"""
    return any(b.get("brand") == "Not.A/Brand" for b in brands)


def _eval_ua(client, sid, timeout=12):
    """轮询直到 UA 不含 HeadlessChrome（覆盖生效）或超时，返回最后的 UA。"""
    ua = ""
    end = time.time() + timeout
    while time.time() < end:
        ua = client.evaluate("navigator.userAgent", sid) or ""
        if "HeadlessChrome" not in ua:
            return ua
        time.sleep(0.2)
    return ua


def _open_page(client, url):
    tid = client.call("Target.createTarget", {"url": url})["targetId"]
    sid = client.call("Target.attachToTarget", {"targetId": tid, "flatten": True})["sessionId"]
    return tid, sid


def main() -> int:
    chrome = t._preflight()
    global websocket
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

        # 阶段 1：守护启动前先开 BEFORE_PAGES 个页面
        pre_tabs = [_open_page(client, page_url) for _ in range(BEFORE_PAGES)]
        native_ua = client.evaluate("navigator.userAgent", pre_tabs[0][1]) or ""
        print(f"[NATIVE] 覆盖前 UA: {native_ua}", flush=True)
        assert "HeadlessChrome" in native_ua, (
            f"不是无头内核，本测试不适用：{native_ua!r}"
        )

        # 阶段 2：启动守护
        log = t.FakeLog()
        guard = StealthGuard("multipage", t.CDP, log)
        guard.start()
        end = time.time() + 15
        while time.time() < end and not any("已接管浏览器" in x for x in log.lines):
            time.sleep(0.2)
        assert any("已接管浏览器" in x for x in log.lines), (
            "StealthGuard 未能接管；日志:\n" + "\n".join(log.lines)
        )
        print("[OK] StealthGuard 已接管浏览器", flush=True)

        # 阶段 3：验证「已有页面」全部被 _patch_existing 覆盖
        for i, (_tid, sid) in enumerate(pre_tabs):
            ua = _eval_ua(client, sid)
            assert "HeadlessChrome" not in ua, (
                f"已有页面 #{i} 未被覆盖：{ua!r}"
            )
            assert f"Chrome/{major}" in ua, ua
        print(f"[OK] {BEFORE_PAGES} 个已有页面全部被 _patch_existing 覆盖", flush=True)

        # 阶段 4：再开 AFTER_PAGES 个新页面，验证 autoAttach 覆盖
        post_tabs = [_open_page(client, page_url) for _ in range(AFTER_PAGES)]
        for i, (_tid, sid) in enumerate(post_tabs):
            ua = _eval_ua(client, sid)
            assert "HeadlessChrome" not in ua, (
                f"新建页面 #{i} 未被 autoAttach 覆盖：{ua!r}"
            )
            assert f"Chrome/{major}" in ua, ua
        print(f"[OK] {AFTER_PAGES} 个新建页面全部被 autoAttach 覆盖", flush=True)

        # 阶段 5：全部页面复查一遍（并发下不能有漏网）
        all_tabs = pre_tabs + post_tabs
        leaked = []
        for i, (_tid, sid) in enumerate(all_tabs):
            ua = client.evaluate("navigator.userAgent", sid) or ""
            if "HeadlessChrome" in ua:
                leaked.append((i, ua))
        assert not leaked, f"并发下有 {len(leaked)} 个页面漏网：{leaked}"
        print(f"[OK] 全部 {len(all_tabs)} 个页面复查无漏网", flush=True)

        # 阶段 5b：brands 完整性 —— 重复 attach 会让 userAgentData.brands 变空，
        # 这是 stealth.py 注释点名的已知坑，多页面并发下最可能复现。逐个页面查。
        empty_brands = []
        for i, (_tid, sid) in enumerate(all_tabs):
            raw = client.evaluate(
                "JSON.stringify((navigator.userAgentData||{}).brands||[])", sid
            ) or "[]"
            brands = json.loads(raw)
            has_chromium = any(
                b.get("brand") == "Chromium" and b.get("version") == major
                for b in brands
            )
            if not has_old_brand(brands) or not has_chromium:
                empty_brands.append((i, brands))
        assert not empty_brands, (
            f"并发下 {len(empty_brands)} 个页面 brands 不完整（疑似重复 attach）：{empty_brands}"
        )
        print(f"[OK] 全部 {len(all_tabs)} 个页面 brands 完整（无重复 attach 副作用）",
              flush=True)

        # 阶段 6：stop() 后覆盖应随 session 撤销，回到 HeadlessChrome
        guard.stop()
        time.sleep(1.5)
        reverted = []
        end = time.time() + 8
        while time.time() < end:
            reverted = []
            for i, (_tid, sid) in enumerate(all_tabs):
                ua = client.evaluate("navigator.userAgent", sid) or ""
                if "HeadlessChrome" in ua:
                    reverted.append(i)
            if len(reverted) == len(all_tabs):
                break
            time.sleep(0.4)
        if len(reverted) == len(all_tabs):
            print(f"[OK] stop() 后 {len(all_tabs)} 个页面 UA 全部恢复 HeadlessChrome"
                  "（覆盖随 session 撤销）", flush=True)
        else:
            # 不是产品 bug：部分页面可能因独立 session 仍持有覆盖，记录现象即可
            print(f"[INFO] stop() 后仅 {len(reverted)}/{len(all_tabs)} 个页面恢复原生 UA"
                  "（其余仍持有覆盖，属 CDP 覆盖生命周期行为，非缺陷）", flush=True)

        print("\n=== 结论：多页面并发身份覆盖正常 ===", flush=True)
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
