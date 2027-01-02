"""轻量定时任务调度器： schedules.json 持久化 + 后台 tick。

从 main.py 拆出（2026-12-01 巨型单文件拆分）。符号由 main.py 重导出；
对 main 的依赖走 `_m()` 运行时访问；路由由 register(app) 注册。
后台线程 `schedule_loop` 仍从 main 命名空间取（重导出可见）。
"""

import os
import sys
import json
import math
import threading
import time
import urllib.request
import uuid
from urllib.parse import quote
from fastapi import HTTPException, Request


if __package__:
    from .deps import get_deps, fallback_main
else:
    from deps import get_deps, fallback_main

# M-46：显式依赖边界（详见 deps.py）。
REQUIRED_DEPS = (
    "API_KEY", "STORE_FILES", "audit", "cdp_command", "load_json_error",
    "log", "parse_json_body", "store_load", "store_save",
)


def _m():
    deps = get_deps(sys.modules[__name__])
    if deps is not None:
        return deps
    return fallback_main(__name__)


def _auto():
    """惰性取自动化扩展模块（cron 计算 / 执行历史 / 事件派发）；不可用返回 None。"""
    try:
        if __package__:
            from . import automation_core as mod
        else:
            import automation_core as mod
        return mod
    except Exception:
        return None


def _load_jobs() -> list:
    """按列表语义读取 schedules.json：存量文件被改成对象/标量时回落空列表。

    tick、保存、删除都直接对这个返回值做 enumerate/append/切片，非列表会让
    整轮调度抛错（schedule_tick 每 5 秒重试）或写接口 500。
    """
    data = _m().store_load("schedules", [])
    # 保留非 dict 元素：tick 会跳过它们，但删除任务只针对目标 id，不能顺手
    # 清掉文件里的其它条目。面板侧的过滤在 api_schedules_get 做。
    return data if isinstance(data, list) else []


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


def _set_job_status(job_id, status: str, error: str = "") -> None:
    """把执行结果写回 schedules.json：以前失败只留日志，面板永远显示正常。"""
    if not job_id:
        return
    with SCHEDULE_LOCK:
        items = _load_jobs()
        found = False
        for item in items:
            if isinstance(item, dict) and item.get("id") == job_id:
                item["last_status"] = status
                item["last_attempt"] = time.time()
                if error:
                    item["last_error"] = str(error)[:500]
                    try:
                        item["fail_count"] = int(item.get("fail_count") or 0) + 1
                    except (TypeError, ValueError):
                        item["fail_count"] = 1
                else:
                    item["last_error"] = ""
                found = True
                break
        if not found:
            return
        if not _m().store_save("schedules", items):
            _m().log.warning("定时任务 %s 的结果回写失败：数据目录不可写", job_id)


def schedule_run(job: dict) -> None:
    """执行一条定时任务：创建/停止实例，或 Runtime.evaluate。

    执行结果（成功/失败原因）落回 job，面板才能显示「上次失败：…」；
    「0 个有效目标」不再被当成一次成功执行。
    """
    action = job.get("action")
    jid = job.get("id")
    name = job.get("name", "")
    started = time.time()
    error = ""
    sent = 0
    try:
        if action == "stop":
            url = SELF_BASE_URL + "/instance/" + quote(job.get("sid", ""), safe="") + "/stop"
            req = urllib.request.Request(url, method="POST")
            if _m().API_KEY:
                req.add_header("X-API-Key", _m().API_KEY)
            urllib.request.urlopen(req, timeout=10).read()
            sent = 1
        elif action == "eval":
            # 存量数据里可能混有非 dict 元素，跳过但不让整个 tick 抛错；
            # 过滤后一个有效目标都没有，就是配置错误，不能写成功审计。
            targets = [t for t in (job.get("targets") or [])[:50] if isinstance(t, dict)]
            if not targets:
                raise ValueError("eval 任务没有有效目标：targets 为空或元素不是 {sid, tid} 对象")
            # R3-09：整个 eval 有 wall-clock 预算；cdp_command 自身连接/响应各有
            # 6s 超时，这里再加 job 级 deadline，防止 50 个 target 串行累计过长。
            # 用单调时钟，并把剩余预算透传给每次 CDP 调用（返回后再复核）。
            deadline = time.monotonic() + SCHEDULE_CMD_TIMEOUT
            for t in targets:
                remain = deadline - time.monotonic()
                if remain <= 0:
                    _m().log.warning("定时任务 eval 超时，提前结束: %s", name)
                    raise RuntimeError(
                        "eval 任务超时，仅下发 %d/%d 个目标" % (sent, len(targets)))
                # 仅当剩余预算已小于单条默认 6s 超时才收紧透传，其余保持原有调用形态。
                _m().cdp_command(t.get("sid", ""), t.get("tid", ""), "Runtime.evaluate",
                            {"expression": job.get("expression", ""), "returnByValue": True},
                            **({"timeout": remain} if remain < 6.0 else {}))
                sent += 1
            if not sent:
                raise RuntimeError("eval 任务所有目标都未下发（执行超时或目标无效）")
            if time.monotonic() > deadline:
                # 末条调用跨过了预算（例如命令实现忽略了 timeout）：不能记成功。
                raise RuntimeError(
                    "eval 任务超时（已下发 %d/%d 个目标）" % (sent, len(targets)))
        else:
            raise ValueError(f"未知任务类型: {action}")
    except Exception as e:
        error = f"{type(e).__name__}: {e}"
        _m().log.warning("定时任务 %s(%s) 执行失败: %s", name, jid, error)
        # 审计本身失败不得阻断下面的失败状态回写（否则面板看不到本轮失败）。
        try:
            _m().audit("schedule.fail", sid=str(job.get("sid") or ""),
                       detail=f"{name}: {error}"[:300])
        except Exception as ae:
            _m().log.debug("定时任务失败审计写入失败: %s", ae)
        # P1-3：失败分级保留——自动打包失败窗口内的抓包/审计/CDP 调用序列。
        # 取证失败绝不影响原定时任务的状态回写。
        try:
            fc = _forensics()
            if fc is not None:
                targets = [t for t in (job.get("targets") or []) if isinstance(t, dict)]
                fc.capture_incident(
                    reason="schedule.fail",
                    title="定时任务失败: %s" % str(name or jid or "未命名任务")[:80],
                    job_id=str(jid or ""),
                    error=error,
                    sid=str(job.get("sid") or ""),
                    sids=[str(t.get("sid")) for t in targets if t.get("sid")],
                    tids=[str(t.get("tid") or t.get("target_id")) for t in targets
                          if t.get("tid") or t.get("target_id")],
                )
        except Exception as fe:
            _m().log.debug("定时任务失败取证包生成失败: %s", fe)
    if error:
        _set_job_status(jid, "error", error)
    else:
        # 审计失败不得阻断执行结果回写（否则面板一直看不到本轮状态）。
        try:
            _m().audit("schedule.run", detail=name)
        except Exception as ae:
            _m().log.debug("定时任务审计写入失败: %s", ae)
        _set_job_status(jid, "ok")
        # 成功仅按采样率保留轻量样本（默认 0，不增加磁盘占用）
        try:
            fc = _forensics()
            if fc is not None and fc.SAMPLE_RATE > 0:
                fc.capture_sample(
                    reason="schedule.ok",
                    title="定时任务成功: %s" % str(name or jid or "未命名任务")[:80],
                    job_id=str(jid or ""),
                    sid=str(job.get("sid") or ""),
                )
        except Exception as fe:
            _m().log.debug("定时任务成功采样取证包生成失败: %s", fe)
    # 清单 19/24：执行历史 + 事件触发器派发（失败不影响任务结果）
    try:
        ac = _auto()
        if ac is not None:
            ac.record_history("schedule", name=str(name or jid or "定时任务"),
                              status="error" if error else "ok",
                              ok_count=0 if error else max(1, sent), fail_count=1 if error else 0,
                              duration_ms=int((time.time() - started) * 1000),
                              detail=str(action or "") + (f" · {sent} 个目标" if sent else ""), error=error)
            ac.emit_event("schedule.fail" if error else "schedule.ok",
                          {"job_id": str(jid or ""), "name": str(name or ""),
                           "action": str(action or ""), "error": error,
                           "sid": str(job.get("sid") or "")}, sync=True)
    except Exception as he:
        _m().log.debug("定时任务历史/事件派发失败: %s", he)


def _forensics():
    """惰性取会话取证模块；不可用时返回 None。"""
    try:
        if __package__:
            from . import forensics_core
        else:
            import forensics_core
        return forensics_core
    except Exception:
        return None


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
        value = float(job.get("next_run", 0))
    except (TypeError, ValueError, OverflowError):
        return 0.0
    # NaN 与 -inf 都无法参与比较（NaN 比较恒 False 会让任务永远不到期），统一按 0。
    return value if math.isfinite(value) else 0.0


def _job_interval(job: dict) -> int:
    """回写 next_run 时也要容忍单条畸形 interval_sec，不拖垮整轮合并回写。"""
    try:
        interval = int(job.get("interval_sec") or 3600)
    except (TypeError, ValueError, OverflowError):
        # 与 _parse_interval 同口径：存量文件里的 inf/NaN（json 默认接受）会让
        # int() 抛 OverflowError；不兜住则每轮 tick 都在合并回写处抛错，
        # 被中断的这一轮里其它到期任务全都不会执行。
        return 3600
    return max(60, interval)


def _next_run_for(job: dict, now: float) -> float:
    """下次执行时间：配置了 cron 的任务按表达式计算，否则按间隔（清单 19）。"""
    cron = str(job.get("cron") or "").strip()
    if cron:
        ac = _auto()
        if ac is None:
            _m().log.warning("定时任务 %s 配置了 cron，但自动化模块不可用，暂按间隔调度",
                             job.get("id"))
        else:
            try:
                return ac.cron_next(cron, now)
            except Exception as e:
                # 不静默切换规则：记下调度错误，面板与日志可追溯；暂按间隔兜底继续运行。
                _m().log.warning("定时任务 %s 的 cron 计算失败（%s），暂按间隔调度: %s",
                                 job.get("id"), cron[:60], e)
    return now + _job_interval(job)


def schedule_tick() -> None:
    """领取到期任务并回写调度字段；到期判定与占位在同一临界区，防并发重复执行。"""
    pending = []
    submitted = []
    prev_next = {}

    def rollback():
        with _running_lock:
            for jid in pending:
                if jid in _running_ids:
                    _running_ids.remove(jid)
                _ACTIVE["count"] = max(0, _ACTIVE["count"] - 1)
            pending.clear()

    def rearm(jid, nr):
        """启动失败的任务把到期时间回退到原值，避免白吞一次执行机会。"""
        try:
            with SCHEDULE_LOCK:
                items = _load_jobs()
                for it in items:
                    if isinstance(it, dict) and it.get("id") == jid:
                        it["next_run"] = nr
                        break
                else:
                    return
                _m().store_save("schedules", items)
        except Exception as e:
            _m().log.debug("定时任务 %s 回退到期时间失败: %s", jid, e)

    try:
        with SCHEDULE_LOCK:
            now = time.time()
            jobs = _load_jobs()
            # R4-07：逐条健壮判定，单条坏数据不得让整轮 tick 抛错停摆。
            due = [j for j in jobs
                   if isinstance(j, dict) and _job_enabled(j) and _job_next_run(j) <= now]
            for job in due:
                jid = job.get("id")
                # 不可哈希的脏 id 直接跳过，避免 _running_ids.add 抛错中断整轮。
                if isinstance(jid, bool) or not isinstance(jid, (str, int)):
                    continue
                # R3-09：同一 job 仍在跑则跳过本轮（防重叠）；并发达标时本轮不提交，
                # 下一轮 tick 重试。锁内复核 next_run，避免并发 tick 拿到旧到期快照后重复执行。
                with _running_lock:
                    if (jid in _running_ids
                            or _ACTIVE["count"] >= SCHEDULE_MAX_WORKERS
                            or _job_next_run(job) > now):
                        continue
                    _running_ids.add(jid)
                    _ACTIVE["count"] += 1
                    _ACTIVE["peak"] = max(_ACTIVE["peak"], _ACTIVE["count"])
                pending.append(jid)
                submitted.append(job)
                prev_next[jid] = _job_next_run(job)
                job["next_run"] = _next_run_for(job, now)
                job["last_run"] = now
            if submitted:
                # 先持久化领取再执行：落盘失败时磁盘仍是旧的到期时间，若照常执行，
                # 下一轮 tick 会把同一任务再次领出来（重复触发），所以失败即回滚不执行。
                try:
                    # store_save 契约：成功 True / 失败 False；只把显式 False 当失败，
                    # 兼容返回 None 的既有桩实现。
                    saved = _m().store_save("schedules", jobs) is not False
                except Exception as e:
                    saved = False
                    _m().log.warning("定时任务调度字段回写异常：%s", e)
                if not saved:
                    _m().log.warning("定时任务调度字段回写失败：数据目录不可写")
                    rollback()
                    return
        for job in submitted:
            # 逐条启动：某一条启动失败不能拖垮本批其余任务。
            # 用 threading.Thread 保留测试 patch 后的同步执行语义。
            jid = job.get("id")
            try:
                threading.Thread(target=_schedule_run_tracked, args=(job,),
                                 daemon=True, name=f"sched-job-{jid}").start()
            except Exception as e:
                _m().log.warning("定时任务 %s 启动执行线程失败: %s", jid, e)
                with _running_lock:
                    if jid in _running_ids:
                        _running_ids.remove(jid)
                        _ACTIVE["count"] = max(0, _ACTIVE["count"] - 1)
                if jid in pending:
                    pending.remove(jid)
                rearm(jid, prev_next.get(jid, 0.0))
                continue
            if jid in pending:
                pending.remove(jid)
    except Exception:
        rollback()
        raise


def schedule_loop() -> None:
    while True:
        try:
            schedule_tick()
        except Exception as e:
            _m().log.warning("定时任务轮询异常: %s", e)
        time.sleep(5)


threading.Thread(target=schedule_loop, name="schedule-loop", daemon=True).start()


async def api_schedules_get():
    # 响应边界过滤：历史文件里混进 null / 标量时 tick 会跳过，但前端
    # `schedules.map(s => esc(s.name))` 遇到 null 会抛 TypeError 导致整个列表
    # 白屏，且界面里恰好没有那条脏数据可删。磁盘原数据保持不动。
    result = {"schedules": [x for x in _load_jobs() if isinstance(x, dict)]}
    # 文件损坏时明确告诉前端「读不出来」，而不是显示「暂无任务」。
    load_error = _m().load_json_error(_m().STORE_FILES["schedules"])
    if load_error:
        result["load_error"] = load_error
    return result


def _parse_enabled(value) -> bool:
    """严格布尔：字符串 "false"/"0" 必须是 False（旧实现 bool("false") 为 True）。"""
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("1", "true", "yes", "on"):
            return True
        if text in ("0", "false", "no", "off", ""):
            return False
        raise HTTPException(status_code=400, detail="enabled 必须是布尔值或 true/false 字符串")
    return bool(value)


def _parse_interval(value) -> int:
    try:
        if isinstance(value, float) and not value.is_integer():
            raise ValueError
        interval = int(value if value not in (None, "") else 3600)
    except (TypeError, ValueError, OverflowError):
        # JSON 里 1e400 会被 json.loads 解析成 inf（非标准但默认接受），
        # int(inf) 抛的是 OverflowError——只捕 ValueError 会让这个字段
        # 变成 500，而不是明确的 400。
        raise HTTPException(status_code=400, detail="interval_sec 必须是 ≥60 的整数")
    if interval < 60:
        raise HTTPException(status_code=400, detail="interval_sec 必须 ≥60 秒")
    if interval > 86400 * 30:
        raise HTTPException(status_code=400, detail="interval_sec 必须 ≤2592000 秒")
    return interval


async def api_schedules_save(request: Request):
    body = await _m().parse_json_body(request)
    job_id = str(body.get("id") or "")
    with SCHEDULE_LOCK:  # 与 schedule_tick 的 next_run 回写互斥，防丢失更新（R2-01）
        items = _load_jobs()
        idx = next((i for i, x in enumerate(items)
                    if isinstance(x, dict) and x.get("id") == job_id), -1) if job_id else -1
        old = items[idx] if idx >= 0 else {}
        # 局部编辑（只传 name / interval_sec）要沿用存量字段，不能把 targets
        # 当成空数组再判 400——那是历史允许的编辑方式（见 test_backend_batch4）。
        action = body.get("action", old.get("action", "eval"))
        if action not in ("stop", "eval"):
            raise HTTPException(status_code=400, detail="action 只能是 stop 或 eval")
        enabled = _parse_enabled(body.get("enabled", old.get("enabled", True)))
        # 清单 19：cron 模式下用 5 段表达式计算下次执行时间；留空则回退间隔模式
        cron = str(body.get("cron", old.get("cron", "")) or "").strip()[:120]
        if cron:
            ac = _auto()
            err = ac.cron_validate(cron) if ac is not None else "cron 支持不可用"
            if err:
                raise HTTPException(status_code=400, detail="cron 表达式不合法：" + err)
            try:
                next_run_at = ac.cron_next(cron, time.time())
            except Exception as e:
                raise HTTPException(status_code=400, detail="cron 表达式不合法：" + str(e)[:120])
            interval = 60
        else:
            interval = _parse_interval(body.get("interval_sec", old.get("interval_sec")))
            next_run_at = time.time() + interval
        targets = body.get("targets", old.get("targets", []))
        if not isinstance(targets, list):
            raise HTTPException(status_code=400, detail="targets 必须是数组")
        # 存量任务可能本来就是空 targets 且只改名字/间隔；没显式传 targets 时
        # 不拦这种编辑，否则既有数据就没法保存了。
        if action == "eval" and not targets and (idx < 0 or "targets" in body):
            # 兼容存量 targets 里混有非 dict 元素（执行时跳过），但整个数组不能为空，
            # 否则任务一直在跑却从不执行——用户会以为表达式写错了。
            raise HTTPException(status_code=400, detail="eval 任务的 targets 不能为空")
        item = {
            "id": job_id or uuid.uuid4().hex,
            "name": str(body.get("name") or old.get("name") or "未命名任务")[:60],
            "action": action,
            "enabled": enabled,
            "interval_sec": interval,
            "cron": cron,
            "sid": str(body.get("sid", old.get("sid", "")) or ""),
            "targets": targets,
            "expression": str(body.get("expression", old.get("expression", "")) or "")[:10000],
            "next_run": next_run_at,
            "last_run": 0,
            # 新建时状态为空；执行后由 schedule_run 落盘，面板据此显示成功/失败。
            "last_status": "",
            "last_error": "",
            "last_attempt": 0,
            "fail_count": 0,
        }
        if idx >= 0:
            # 编辑任务时保留上次执行结果，别把它清成「从未运行」。
            old = items[idx]
            for key in ("last_run", "last_status", "last_error", "last_attempt", "fail_count"):
                if key in old:
                    item[key] = old[key]
            # 周期未变才沿用旧 next_run；改了 cron/interval 需按新配置重算，
            # 否则用户调短周期后仍要等旧的下次执行时间。
            if ("next_run" in old and old.get("cron") == item.get("cron")
                    and old.get("interval_sec") == item.get("interval_sec")):
                item["next_run"] = old["next_run"]
            items[idx] = item
        else:
            items.append(item)
        if not _m().store_save("schedules", items):
            raise HTTPException(
                status_code=500,
                detail="数据目录不可写或磁盘已满，任务未保存，请检查 DATA_DIR 挂载",
            )
    return {"ok": True, "item": item}


async def api_schedules_delete(job_id: str):
    with SCHEDULE_LOCK:  # 与 schedule_tick 互斥（R2-01）
        # 与 schedule_tick / _set_job_status 一致：存量 schedules.json 可能混有
        # 非 dict 元素（历史版本或手工编辑），直接 x.get 会抛 AttributeError → 500。
        # 这类脏元素本就不含合法 id，删除时一并过滤掉。
        items = [x for x in _load_jobs()
                 if not isinstance(x, dict) or x.get("id") != job_id]
        if not _m().store_save("schedules", items):
            raise HTTPException(
                status_code=500,
                detail="数据目录不可写或磁盘已满，任务未删除，请检查 DATA_DIR 挂载",
            )
    return {"ok": True}

async def api_schedule_run_now(job_id: str):
    """立即执行一次定时任务（不等下次到期），执行结果照常回写任务状态。"""
    with SCHEDULE_LOCK:
        jobs = _load_jobs()
    job = next((j for j in jobs if isinstance(j, dict) and j.get("id") == job_id), None)
    if job is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    with _running_lock:
        if job_id in _running_ids:
            raise HTTPException(status_code=409, detail="任务正在执行中，请稍候")
        _running_ids.add(job_id)
        _ACTIVE["count"] += 1
    try:
        threading.Thread(target=_schedule_run_tracked, args=(dict(job),), daemon=True,
                         name=f"sched-run-{job_id}").start()
    except Exception:
        with _running_lock:
            if job_id in _running_ids:
                _running_ids.remove(job_id)
                _ACTIVE["count"] -= 1
        raise
    return {"ok": True, "started": True}


def register(app):
    """原装饰器声明（拆分前在 main.py）：
    @app.get("/api/schedules")
    @app.post("/api/schedules")
    @app.delete("/api/schedules/{job_id}")
    """
    app.add_api_route('/api/schedules', api_schedules_get, methods=["GET"])
    app.add_api_route('/api/schedules', api_schedules_save, methods=["POST"])
    app.add_api_route('/api/schedules/{job_id}/run', api_schedule_run_now, methods=["POST"])
    app.add_api_route('/api/schedules/{job_id}', api_schedules_delete, methods=["DELETE"])
