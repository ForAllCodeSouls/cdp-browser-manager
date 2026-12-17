#!/usr/bin/env python3
"""二进制部署入口：以单进程启动 manager Web 服务（等价于 uvicorn main:app）。

PyInstaller 打包时把本文件作为入口。启动参数全部走环境变量，与 Docker 部署一致：
  - HOST / PORT           监听地址（默认 0.0.0.0:8000）
  - API_KEY               管理密钥
  - RUNTIME_BACKEND       docker（默认）或 local（本地进程模式）
  - DATA_DIR              持久化目录（默认可执行文件同级 ./data）
  - LOCAL_BROWSER_DIR     本地内核目录（local 模式）
  - 其余见 README「可配置环境变量」表

用法：
  源码运行：python run_binary.py
  二进制运行：./cdp-manager（Windows: cdp-manager.exe）
"""

import os
import sys

# 冻结态下把 app/ 加入导入路径的顶层：main.py 用 `if __package__` 决定相对/绝对导入，
# 二进制里以 `app.main` 包形式导入最稳（core 模块都按 app.* 打包）。
try:
    import uvicorn
except ImportError:
    sys.stderr.write("缺少 uvicorn，请先 pip install -r requirements.txt\n")
    sys.exit(1)


def main():
    host = os.environ.get("HOST", "0.0.0.0").strip() or "0.0.0.0"
    try:
        port = int(os.environ.get("PORT", "8000").strip() or "8000")
    except ValueError:
        port = 8000
    log_level = os.environ.get("LOG_LEVEL", "info").lower()
    # websockets-sansio 需 uvicorn>=0.35 + websockets>=13（见 README 依赖下限说明）。
    # 若用户的环境较旧，允许 WS_DRIVER=auto 回退到默认，避免模块直接起不来。
    ws = os.environ.get("WS_DRIVER", "websockets-sansio").strip()
    kwargs = dict(host=host, port=port, log_level=log_level, ws=ws)
    uvicorn.run("app.main:app", **kwargs)


if __name__ == "__main__":
    main()
