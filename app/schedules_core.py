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


if __package__:
    from .deps import get_deps, fallback_main
else:
    from deps import get_deps, fallback_main

# M-46：显式依赖边界（详见 deps.py）。
REQUIRED_DEPS = (
    "API_KEY", "audit", "cdp_command", "log", "parse_json_body",
    "store_load", "store_save",
)


def _m():
    deps = get_deps(sys.modules[__name__])
    if deps is not None:
        return deps
    return fallback_main(__name__)


# 定时任务 stop 动作自调用 manager 的地址。默认沿用历史行为（容器内 127.0.0.1:8000），
# 非默认端口或 socket 挂载部署可用 SCHEDULE_SELF_BASE_URL 覆盖。
SELF_BASE_URL = os.environ.get("SCHEDULE_SELF_BASE_URL", "http://127.0.0.1:8000").rstrip("/")


# ---- 定时任务：轻量调度器，持久化到 schedules.json ----
SCHEDULE_JOBS = {}
# M-46：锁与调度线程用本模块已导入的 threading/time，import 期不再访问 main。
SCHEDULE_LOCK = threading.Lock()

# R3-09：到期任务并发上限，同一 job 未跑完时跳过本轮（防重叠）。
SCHEDULE_MAX_WORKERS = max(1, int(os.environ.get("SCHEDULE_MAX_WORKERS", "8")))
# 单条 CDP 命令超时；eval 任务的 targets 串行下发，防止单条卡死拖垮整个 job。
SCHEDULE_CMD_TIMEOUT = max(1.0, float(os.environ.get("SCHEDULE_CMD_TIMEOUT", "30")))
# 用 threading.Thread + 自管理计数实现有界并发：保留「测试 patch threading.Thread
# 即可同步执行」的既有语义（test_backend_p0_fixes），同时限制并发峰值。
_ACTIVE = {"count": 0, "peak": 0}
_running_ids = set()          # 正在执行的 job id（防同一 job 重叠）
_running_lock = threading.Lock()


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
            # R3-09：整个 eval 有 wall-clock 预算；cdp_command 自身连接/响应各有
            # 6s 超时，这里再加 job 级 deadline，防止 50 个 target 串行累计过长。
            deadline = time.time() + SCHEDULE_CMD_TIMEOUT
            for t in targets[:50]:
                if time.time() >= deadline:
                    _m().log.warning("定时任务 eval 超时，提前结束: %s", job.get("name", ""))
                    break
                # 存量数据里可能混有非 dict 元素，跳过而非让整个 tick 抛错。
                if not isinstance(t, dict):
                    continue
                _m().cdp_command(t.get("sid", ""), t.get("tid", ""), "Runtime.evaluate",
                            {"expression": job.get("expression", ""), "returnByValue": True})
        _m().audit("schedule.run", detail=job.get("name", ""))
    except Exception as e:
        _m().log.warning("定时任务 %s 执行失败: %s", job.get("name"), e)


def _schedule_run_tracked(job: dict) -> None:
    """带 running_ids 与并发计数记账的执行包装：跑完（含异常）必定释放占位。"""
    jid = job.get("id")
    try:
        schedule_run(job)
    finally:
        with _running_lock:
            _running_ids.discard(jid)
            _ACTIVE["count"] = max(0, _ACTIVE["count"] - 1)


def _job_enabled(job: dict) -> bool:
    """显式判定启用状态：存量数据可能有 "false"/"0" 这类字符串。"""
    enabled = job.get("enabled")
    if isinstance(enabled, str):
        return enabled.strip().lower() in ("1", "true", "yes", "on")
    return bool(enabled)


def _job_next_run(job: dict) -> float:
    """把 next_run 归一为数字；畸形值按 0 处理，保持历史缺省到期语义。"""
    try:
        return float(job.get("next_run", 0))
    except (TypeError, ValueError):
        return 0.0


def _job_interval(job: dict) -> int:
    """回写 next_run 时也要容忍单条畸形 interval_sec，不拖垮整轮合并回写。"""
    try:
        return max(60, int(job.get("interval_sec") or 3600))
    except (TypeError, ValueError):
        return 3600


def schedule_tick() -> None:
    now = time.time()
    with SCHEDULE_LOCK:
        jobs = _m().store_load("schedules", [])
    # R4-07：逐条健壮判定，单条坏数据不得让整轮 tick 抛错停摆。
    due = [j for j in jobs
           if isinstance(j, dict) and _job_enabled(j) and _job_next_run(j) <= now]
    submitted = []
    for job in due:
        jid = job.get("id")
        # R3-09：同一 job 仍在跑则跳过本轮（防重叠）；并发达标时本轮不提交，
        # 下一轮 tick 重试（其 next_run 未回写，仍为 due）。并发峰值受
        # SCHEDULE_MAX_WORKERS 限制。用 threading.Thread 保留测试同步语义。
        with _running_lock:
            if jid in _running_ids or _ACTIVE["count"] >= SCHEDULE_MAX_WORKERS:
                continue
            _running_ids.add(jid)
            _ACTIVE["count"] += 1
            _ACTIVE["peak"] = max(_ACTIVE["peak"], _ACTIVE["count"])
        threading.Thread(target=_schedule_run_tracked, args=(job,),
                         daemon=True, name=f"sched-job-{jid}").start()
        submitted.append(job)
    if submitted:
        # 本轮所有已提交任务的 next_run 合并为一次 load+save（R2-01）：消除
        # N 个任务 × 全文件读写的 O(N) 放大，也把「用户编辑被 tick 旧快照
        # 覆盖」的丢失更新窗口缩到单次原子写。被跳过的（running）不回写，
        # 下一轮 tick 仍会被判定为 due 并重新尝试。
        with SCHEDULE_LOCK:
            current = _m().store_load("schedules", [])
            sub_ids = {j.get("id") for j in submitted}
            for j in current:
                # 存量 schedules.json 可能混有非 dict 元素，回写阶段同样要跳过。
                if not isinstance(j, dict) or j.get("id") not in sub_ids:
                    continue
                j["next_run"] = now + _job_interval(j)
                j["last_run"] = now
            _m().store_save("schedules", current)


def schedule_loop() -> None:
    while True:
        try:
            schedule_tick()
        except Exception as e:
            _m().log.warning("定时任务轮询异常: %s", e)
        time.sleep(5)


threading.Thread(target=schedule_loop, name="schedule-loop", daemon=True).start()


async def api_schedules_get():
    return {"schedules": _m().store_load("schedules", [])}


async def api_schedules_save(request: Request):
    body = await _m().parse_json_body(request)
    with SCHEDULE_LOCK:  # 与 schedule_tick 的 next_run 回写互斥，防丢失更新（R2-01）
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
    with SCHEDULE_LOCK:  # 与 schedule_tick 互斥（R2-01）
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
