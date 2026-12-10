#!/usr/bin/env python3
"""Chrome 直接启动路径的启动层伪装：在 Chrome 读盘前把偏好写进 Default/Preferences。

为什么需要这个文件
------------------
pydoll 路径靠 pydoll 自己的 ``browser_preferences`` 写 Preferences（见 pydoll_start.py），
chrome 直接启动没有那一层，所以这里补上同样的三件事：

  1. ``enable_do_not_track = true``             —— 发 DNT: 1 请求头
  2. ``webrtc.ip_handling_policy = disable_non_proxied_udp``
                                               —— 与命令行参数同策略，双保险
  3. ``intl.accept_languages = zh-CN,zh``       —— 容器里 Chrome 默认 en-US

WebRTC 的**命令行参数**由 start.sh 加进 CHROME_ARGS，这里只管偏好落盘。

与 pydoll 写法的差别（重要）
---------------------------
pydoll 落盘是 ``preferences.update(...)``——**顶层浅合并**，我们点名的顶层 key 会
整块替换旧值。这里改成**深合并**，只覆盖点名的叶子，其它设置一律保留。持久目录
用得越久，这个差别越重要。

失败策略
--------
Preferences 找不到就新建；JSON 坏了先备份成 ``Preferences.bad`` 再重写；写不进去
只告警并返回非 0，start.sh 会继续启动浏览器——伪装是加分项，不该让实例起不来。
"""

import json
import os
import sys
from pathlib import Path

WEBRTC_POLICY = "disable_non_proxied_udp"


def languages() -> str:
    """语言偏好：统一环境变量优先，兼容伪装开关初版用的 PYDOLL_* 名字。"""
    for key in ("BROWSER_STEALTH_LANGUAGES", "PYDOLL_STEALTH_LANGUAGES"):
        value = os.environ.get(key, "").strip()
        if value:
            return value
    return "zh-CN,zh"


def deep_merge(base: dict, updates: dict) -> None:
    """只覆盖点名的叶子；两个 dict 都存在时递归，不整块替换。"""
    for key, value in updates.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            deep_merge(base[key], value)
        else:
            base[key] = value


def apply(user_data_dir: str) -> list:
    """把伪装偏好写进 <user-data-dir>/Default/Preferences，返回生效项清单。"""
    path = Path(user_data_dir) / "Default" / "Preferences"
    path.parent.mkdir(parents=True, exist_ok=True)

    data = {}
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8")) or {}
        except (OSError, ValueError) as exc:
            # 坏文件不能直接丢：留一份现场再重写，方便事后查是谁写坏的。
            backup = path.with_name("Preferences.bad")
            try:
                path.replace(backup)
                print(f"chrome stealth: Preferences 解析失败（{exc}），已备份到 {backup}",
                      file=sys.stderr, flush=True)
            except OSError:
                pass
            data = {}

    if not isinstance(data, dict):
        data = {}

    deep_merge(data, {
        "enable_do_not_track": True,
        "webrtc": {"ip_handling_policy": WEBRTC_POLICY},
        "intl": {"accept_languages": languages()},
    })

    tmp = path.with_name("Preferences.stealth-tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    return ["enable_do_not_track", "webrtc.ip_handling_policy", "intl.accept_languages"]


def main() -> int:
    user_data_dir = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("PROFILE_DIR", "")
    if not user_data_dir:
        print("chrome stealth: 缺少 user-data-dir 参数", file=sys.stderr, flush=True)
        return 1
    try:
        applied = apply(user_data_dir)
    except Exception as exc:  # noqa: BLE001 - 绝不让伪装把浏览器搞得起不来
        print(f"chrome stealth: 偏好写入失败: {type(exc).__name__}: {exc}",
              file=sys.stderr, flush=True)
        return 1
    print("chrome stealth: on -> " + ", ".join(applied), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
