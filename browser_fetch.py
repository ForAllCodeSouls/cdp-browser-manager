#!/usr/bin/env python3
"""浏览器内核获取 CLI 入口。

真实实现在 app/browser_fetch.py（供 manager 与本地运行时 import 复用）。
本文件只是可独立运行的包装：`python browser_fetch.py <command> ...`。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app.browser_fetch import _cli  # noqa: E402

if __name__ == "__main__":
    sys.exit(_cli())
