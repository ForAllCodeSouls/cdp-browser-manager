"""轻量定时任务调度器： schedules.json 持久化 + 后台 tick。

从 main.py 拆出（2026-12-01 巨型单文件拆分）。符号由 main.py 重导出；
对 main 的依赖走 `_m()` 运行时访问；路由由 register(app) 注册。
后台线程 `schedule_loop` 仍从 main 命名空间取（重导出可见）。
"""

import os
import sys
import json
import threading
import time
import urllib.request
import uuid
from urllib.parse import quote
from fastapi import Request


def _m():
    return sys.modules.get("app.main") or sys.modules["main"]


# 定时任务 stop 动作自调用 manager 的地址。默认沿用历史行为（容器内 127.0.0.1:8000），
# 非默认端口或 socket 挂载部署可用 SCHEDULE_SELF_BASE_URL 覆盖。
SELF_BASE_URL = os.environ.get("SCHEDULE_SELF_BASE_URL", "http://127.0.0.1:8000").rstrip("/")


# ---- 定时任务：轻量调度器，持久化到 schedules.json ----
SCHEDULE_JOBS = {}
SCHEDULE_LOCK = _m().threading.Lock()


def schedule_run(job: dict) -> None:
    """执行一条定时任务：创建/停止实例，或 Runtime.evaluate。"""
    action = job.get("action")
    try:
        if action == "stop":
            url = SELF_BASE_URL + "/instance/" + quote(job.get("sid", ""), safe="") + "/stop"
            req = urllib.request.Request(url, method="POST")
            if _m().API_KEY:
                req.add_header("X-API-Key", _m().API_KEY)
            urllib.request.urlopen(req, timeout=10).read()
        elif action == "eval":
            targets = job.get("targets") or []
            for t in targets[:50]:
                # 存量数据里可能混有非 dict 元素，跳过而非让整个 tick 抛错。
                if not isinstance(t, dict):
                    continue
                _m().cdp_command(t.get("sid", ""), t.get("tid", ""), "Runtime.evaluate",
                            {"expression": job.get("expression", ""), "returnByValue": True})
        _m().audit("schedule.run", detail=job.get("name", ""))
    except Exception as e:
        _m().log.warning("定时任务 %s 执行失败: %s", job.get("name"), e)


def schedule_tick() -> None:
    now = time.time()
    with SCHEDULE_LOCK:
        jobs = _m().store_load("schedules", [])
    for job in jobs:
        if not job.get("enabled") or job.get("next_run", 0) > now:
            continue
        _m().threading.Thread(target=schedule_run, args=(job,), daemon=True).start()
        with SCHEDULE_LOCK:
            current = _m().store_load("schedules", [])
            for j in current:
                if j.get("id") == job.get("id"):
                    interval = max(60, int(job.get("interval_sec") or 3600))
                    j["next_run"] = now + interval
                    j["last_run"] = now
            _m().store_save("schedules", current)


def schedule_loop() -> None:
    while True:
        try:
            schedule_tick()
        except Exception as e:
            _m().log.warning("定时任务轮询异常: %s", e)
        _m().time.sleep(5)


_m().threading.Thread(target=schedule_loop, name="schedule-loop", daemon=True).start()


async def api_schedules_get():
    return {"schedules": _m().store_load("schedules", [])}


async def api_schedules_save(request: Request):
    body = await request.json()
    items = _m().store_load("schedules", [])
    item = {
        "id": str(body.get("id") or uuid.uuid4().hex),
        "name": str(body.get("name") or "未命名任务")[:60],
        "action": body.get("action") if body.get("action") in ("stop", "eval") else "eval",
        "enabled": bool(body.get("enabled", True)),
        "interval_sec": max(60, int(body.get("interval_sec") or 3600)),
        "sid": str(body.get("sid") or ""),
        "targets": body.get("targets") or [],
        "expression": str(body.get("expression") or "")[:10000],
        "next_run": time.time() + max(60, int(body.get("interval_sec") or 3600)),
        "last_run": 0,
    }
    idx = next((i for i, x in enumerate(items) if x.get("id") == item["id"]), -1)
    if idx >= 0:
        item["next_run"] = items[idx].get("next_run", item["next_run"])
        items[idx] = item
    else:
        items.append(item)
    _m().store_save("schedules", items)
    return {"ok": True, "item": item}


async def api_schedules_delete(job_id: str):
    items = [x for x in _m().store_load("schedules", []) if x.get("id") != job_id]
    _m().store_save("schedules", items)
    return {"ok": True}

def register(app):
    """原装饰器声明（拆分前在 main.py）：
    @app.get("/api/schedules")
    @app.post("/api/schedules")
    @app.delete("/api/schedules/{job_id}")
    """
    app.add_api_route('/api/schedules', api_schedules_get, methods=["GET"])
    app.add_api_route('/api/schedules', api_schedules_save, methods=["POST"])
    app.add_api_route('/api/schedules/{job_id}', api_schedules_delete, methods=["DELETE"])
