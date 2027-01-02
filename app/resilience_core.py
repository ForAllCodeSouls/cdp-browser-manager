"""稳定性与资源治理（1-7：内存水位、崩溃自愈、就绪探针、健康度、并发闸门、磁盘配额、优雅退出）。

设计约束：
- 全部能力默认保守（空闲回收与崩溃自愈默认关闭，仅内存/磁盘水位告警常驻），
  不改变既有实例创建、停止、批量执行的默认行为；
- 与「体积与运行内存极简」一致：不引入 psutil 等第三方依赖，cgroup/proc 直读；
- 所有上限与开关可经环境变量或 /api/resilience/config 调整，配置白名单校验；
- 独立 core 模式：REQUIRED_DEPS + _m() + register(app)，不触发循环导入。
"""

import atexit
import collections
import json
import os
import signal
import sys
import threading
import time
import urllib.request
import uuid
from pathlib import Path

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

if __package__:
    from .deps import get_deps, fallback_main
else:
    from deps import get_deps, fallback_main

REQUIRED_DEPS = (
    "DATA_DIR", "INSTANCES", "LOCK", "audit", "log", "parse_json_body",
    "stop_instance", "start_browser_instance", "container_ip_for_sid", "_lr",
)


def _m():
    deps = get_deps(sys.modules[__name__])
    if deps is not None:
        return deps
    return fallback_main(__name__)


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(os.environ.get(name, str(default)))))
    except (TypeError, ValueError):
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


# 默认配置：保守优先，避免自动杀实例或自动重建造成意外资源消耗。
DEFAULTS = {
    "mem_warn_pct": _env_int("RESILIENCE_MEM_WARN", 80, 10, 99),
    "mem_drain_pct": _env_int("RESILIENCE_MEM_DRAIN", 92, 20, 100),
    "mem_reject_pct": _env_int("RESILIENCE_MEM_REJECT", 97, 30, 100),
    "idle_ttl_sec": _env_int("RESILIENCE_IDLE_TTL", 0, 0, 86400),
    "disk_max_mb": _env_int("RESILIENCE_DISK_MAX_MB", 512, 16, 65536),
    "disk_warn_pct": _env_int("RESILIENCE_DISK_WARN", 85, 10, 100),
    "auto_restart": _env_bool("RESILIENCE_AUTO_RESTART", False),
    "auto_restart_max": _env_int("RESILIENCE_AUTO_RESTART_MAX", 3, 1, 20),
    "auto_restart_window_sec": _env_int("RESILIENCE_AUTO_RESTART_WINDOW", 600, 60, 86400),
    "batch_concurrency": _env_int("RESILIENCE_BATCH_CONCURRENCY", 4, 1, 32),
    "check_interval_sec": _env_int("RESILIENCE_CHECK_INTERVAL", 30, 5, 600),
}
_ENABLED = not _env_bool("RESILIENCE_DISABLED", False)
CONFIG_NAME = "resilience_config.json"
_cfg_lock = threading.RLock()  # 可重入：update_config 持锁期间 _normalize_value 会再次进入
# 清理全程串行：扫描/选择/删除共用一把锁，防并发越过目标多删
_PRUNE_LOCK = threading.Lock()
_cfg = dict(DEFAULTS)
_last_check = 0.0
_last_action = ""
_shutdown_done = False
_shutdown_lock = threading.Lock()
_batch_cv = threading.Condition()
_batch_active = 0
_restart_stamps = collections.defaultdict(collections.deque)
_restart_specs = {}
# 替代实例 sid -> 原限频桶键：无名 ephemeral 实例每次重建都换 sid，若按新 sid 计数
# 限频形同虚设（会无限拉起），所以整条重建链共用最初那个桶。
_restart_keys = {}
# 同一退出事件的重复上报去重：sid -> 最近一次处理时间。
_restart_handled = {}
_RESTART_DEDUPE_SEC = 30.0
_RESTART_KEYS_MAX = 2000
_restart_lock = threading.Lock()

# 只允许清理 disposable 目录里的旧文件，绝不触碰配置、审计、用户目录。
DISPOSABLE_DIRS = frozenset(("forensics", "sniff_snapshots", "capture_cache", "tmp"))


def _config_path() -> Path:
    return Path(_m().DATA_DIR) / CONFIG_NAME


def load_config() -> dict:
    """加载并夹紧运行时配置（坏文件不阻断启动）。"""
    global _cfg
    out = dict(DEFAULTS)
    try:
        raw = json.loads(_config_path().read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            for k, v in raw.items():
                if k in DEFAULTS:
                    out[k] = _normalize_value(k, v)
    except Exception:
        pass
    with _cfg_lock:
        _cfg = out
    return dict(out)


def _normalize_value(key: str, value):
    if isinstance(DEFAULTS[key], bool):
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in ("1", "true", "yes", "on")
    try:
        n = int(value)
    except (TypeError, ValueError):
        return DEFAULTS[key]
    limits = {
        "mem_warn_pct": (10, 99), "mem_drain_pct": (20, 100), "mem_reject_pct": (30, 100),
        "idle_ttl_sec": (0, 86400), "disk_max_mb": (16, 65536), "disk_warn_pct": (10, 100),
        "auto_restart_max": (1, 20), "auto_restart_window_sec": (60, 86400),
        "batch_concurrency": (1, 32), "check_interval_sec": (5, 600),
    }
    lo, hi = limits.get(key, (0, 10 ** 9))
    v = max(lo, min(hi, n))
    # 水位顺序不变量：warn <= drain <= reject
    if key in ("mem_warn_pct", "mem_drain_pct", "mem_reject_pct"):
        with _cfg_lock:
            cur = dict(_cfg)
        cur[key] = v
        if cur["mem_warn_pct"] > cur["mem_drain_pct"]:
            cur["mem_drain_pct"] = cur["mem_warn_pct"]
        if cur["mem_drain_pct"] > cur["mem_reject_pct"]:
            cur["mem_reject_pct"] = cur["mem_drain_pct"]
        v = cur[key]
    return v


def update_config(patch: dict) -> dict:
    global _cfg
    if not isinstance(patch, dict):
        raise HTTPException(status_code=400, detail="配置必须是 JSON 对象")
    save_err = None
    # 读-改-写全程持锁：两个并发更新不会各自拿到同一份旧快照后互相覆盖字段。
    with _cfg_lock:
        cur = dict(_cfg)
        for k, v in patch.items():
            if k in DEFAULTS:
                cur[k] = _normalize_value(k, v)
        # 顺序不变量统一收敛
        cur["mem_drain_pct"] = max(cur["mem_warn_pct"], cur["mem_drain_pct"])
        cur["mem_reject_pct"] = max(cur["mem_drain_pct"], cur["mem_reject_pct"])
        _cfg = cur
        try:
            p = _config_path()
            p.parent.mkdir(parents=True, exist_ok=True)
            # 独立临时文件：并发/上次异常遗留的 .tmp 不会互相截断
            tmp = p.with_name(p.name + ".%d.%s.tmp" % (os.getpid(), uuid.uuid4().hex[:8]))
            try:
                tmp.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
                os.replace(tmp, p)
            finally:
                try:
                    if tmp.exists():
                        tmp.unlink()
                except Exception:
                    pass
        except Exception as e:
            save_err = e
            _m().log.warning("保存资源治理配置失败: %s", e)
    if save_err is not None:
        # 落盘失败要显式告知调用方（路由返回 500），不能让前端显示「已保存」而重启后丢失。
        raise HTTPException(status_code=500, detail="保存资源治理配置失败: %s" % save_err)
    _m().audit("resilience.config", detail=",".join(f"{k}={cur[k]}" for k in sorted(patch) if k in DEFAULTS))
    return dict(cur)


# ---- 1. 内存水位（cgroup v2 / v1 / proc 兜底，零第三方依赖） ----

def _read_int(path: str):
    try:
        return int(Path(path).read_text(encoding="utf-8").strip())
    except Exception:
        return None


def read_memory() -> dict:
    for src, cur_p, max_p in (
        ("cgroup-v2", "/sys/fs/cgroup/memory.current", "/sys/fs/cgroup/memory.max"),
        ("cgroup-v1", "/sys/fs/cgroup/memory/memory.usage_in_bytes",
         "/sys/fs/cgroup/memory/memory.limit_in_bytes"),
    ):
        used, limit = _read_int(cur_p), _read_int(max_p)
        if used is not None and limit is not None and 0 < limit < (1 << 60):
            return {"used_bytes": used, "limit_bytes": limit,
                    "pct": round(used * 100.0 / limit, 1), "source": src}
    # 非容器（Windows / 裸机）：/proc/meminfo 不可用则给出 unknown，不猜测百分比。
    try:
        info = {}
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            parts = line.split(":")
            if len(parts) == 2:
                info[parts[0].strip()] = int(parts[1].strip().split()[0]) * 1024
        total, avail = info.get("MemTotal", 0), info.get("MemAvailable")
        if total > 0 and avail is not None:
            used = max(0, total - avail)
            return {"used_bytes": used, "limit_bytes": total,
                    "pct": round(used * 100.0 / total, 1), "source": "proc-meminfo"}
    except Exception:
        pass
    return {"used_bytes": 0, "limit_bytes": 0, "pct": 0.0, "source": "unknown"}


def memory_state() -> dict:
    m = read_memory()
    with _cfg_lock:
        c = dict(_cfg)
    pct = m["pct"]
    if pct >= c["mem_reject_pct"]:
        level = "reject"
    elif pct >= c["mem_drain_pct"]:
        level = "drain"
    elif pct >= c["mem_warn_pct"]:
        level = "warn"
    else:
        level = "ok"
    m["level"] = level
    m["thresholds"] = {"warn": c["mem_warn_pct"], "drain": c["mem_drain_pct"],
                       "reject": c["mem_reject_pct"]}
    return m


def can_create() -> tuple:
    """新建实例前的准入判定；返回 (allowed, reason)。"""
    m = memory_state()
    if m["level"] == "reject":
        return False, f"内存水位已达 {m['pct']}%，已暂时限制新建实例"
    d = disk_state()
    if d["level"] == "full":
        return False, f"数据目录已达 {d['max_bytes'] // (1024 * 1024)}MB 上限，请先清理旧包"
    return True, ""


# ---- 6. 磁盘配额守卫 ----

def _iter_disposable():
    root = Path(_m().DATA_DIR)
    if not root.exists():
        return
    try:
        for entry in root.iterdir():
            if not entry.is_dir() or entry.name not in DISPOSABLE_DIRS:
                continue
            for p in entry.rglob("*"):
                try:
                    if p.is_file() and not p.is_symlink():
                        yield p
                except OSError:
                    continue
    except OSError:
        return


def _dir_usage() -> tuple:
    root = Path(_m().DATA_DIR)
    total = 0
    disp = 0
    disp_set = set(DISPOSABLE_DIRS)
    try:
        for p in root.rglob("*"):
            try:
                if not p.is_file() or p.is_symlink():
                    continue
                sz = p.stat().st_size
                total += sz
                if len(p.relative_to(root).parts) >= 2 and p.relative_to(root).parts[0] in disp_set:
                    disp += sz
            except OSError:
                continue
    except OSError:
        pass
    return total, disp


def disk_state() -> dict:
    total, disp = _dir_usage()
    with _cfg_lock:
        c = dict(_cfg)
    max_bytes = c["disk_max_mb"] * 1024 * 1024
    pct = round(total * 100.0 / max_bytes, 1) if max_bytes > 0 else 0.0
    level = "full" if pct >= 100 else ("warn" if pct >= c["disk_warn_pct"] else "ok")
    return {"used_bytes": total, "disposable_bytes": disp, "max_bytes": max_bytes,
            "pct": pct, "level": level, "warn_pct": c["disk_warn_pct"]}


def prune_disposable(target_bytes: int = None) -> dict:
    """按最旧优先清理可丢弃文件，直到总占用低于 target_bytes。

    全程持 _PRUNE_LOCK：并发调用各自基于同一份用量判定「删一个就够」时，
    会沿旧估算继续多删可弃置文件（越过目标）。
    """
    with _PRUNE_LOCK:
        with _cfg_lock:
            c = dict(_cfg)
        limit = target_bytes if target_bytes is not None else int(c["disk_max_mb"] * 1024 * 1024 * 0.8)
        total, _ = _dir_usage()
        if total <= limit:
            return {"removed": [], "freed_bytes": 0, "used_bytes": total,
                    "max_bytes": limit, "failed_count": 0}
        cands = []
        for p in _iter_disposable():
            try:
                cands.append((p.stat().st_mtime, p.stat().st_size, p))
            except OSError:
                continue
        cands.sort(key=lambda x: x[0])
        removed, freed, failed = [], 0, 0
        for _, sz, p in cands:
            if total - freed <= limit:
                break
            try:
                p.unlink()
                freed += sz
                removed.append(str(p.name))
            except FileNotFoundError:
                # 已被并发删除：既不算成功也不算失败
                continue
            except OSError:
                failed += 1
                continue
        if removed:
            _m().audit("resilience.prune", detail=f"清理 {len(removed)} 个旧文件，释放 {freed} 字节")
        if removed:
            # 删除后重扫真实用量：扫描时的 est 已可能因并发写入失真
            try:
                used_final, _ = _dir_usage()
            except Exception:
                used_final = max(0, total - freed)
        else:
            used_final = max(0, total - freed)
        return {"removed": removed[:50], "removed_count": len(removed),
                "freed_bytes": freed, "used_bytes": used_final, "max_bytes": limit,
                "failed_count": failed}


# ---- 3. 健康度三态 + 4. CDP 就绪主动探针 ----

def health_of(item: dict) -> dict:
    if not isinstance(item, dict):
        return {"state": "unhealthy", "reason": "实例数据异常", "cdp_ready": False}
    status = str(item.get("status") or "")
    ready = bool(item.get("cdp_ready"))
    if status in ("exited", "dead", "stop_failed"):
        reason = str(item.get("stop_error") or "")[:160] or f"实例状态异常（{status}）"
        return {"state": "unhealthy", "reason": reason, "cdp_ready": False}
    if status != "running":
        return {"state": "degraded", "reason": f"实例未运行（{status or '未知'}）", "cdp_ready": False}
    if not ready:
        return {"state": "degraded", "reason": "CDP 尚未就绪", "cdp_ready": False}
    return {"state": "healthy", "reason": "运行正常", "cdp_ready": True}


def health_summary(instances: dict = None) -> dict:
    if instances is None:
        with _m().LOCK:
            instances = dict(_m().INSTANCES)
    counts = {"healthy": 0, "degraded": 0, "unhealthy": 0}
    rows = []
    for sid, item in instances.items():
        h = health_of(item)
        counts[h["state"]] += 1
        rows.append({"sid": sid, "name": str(item.get("display_name") or item.get("profile_name") or sid[:8]),
                     "status": item.get("status"), **h})
    return {"counts": counts, "total": len(rows), "instances": rows}


def probe_cdp_ready(sid: str, timeout: float = 5.0) -> bool:
    """主动探测实例调试端口，成功后写回 cdp_ready。"""
    timeout = max(0.2, min(30.0, float(timeout)))
    with _m().LOCK:
        item = _m().INSTANCES.get(sid)
    if not item:
        return False
    ip = _m().container_ip_for_sid(sid, item)
    if not ip:
        return False
    deadline = time.monotonic() + timeout
    while True:
        try:
            with urllib.request.urlopen(f"http://{ip}:9222/json/version", timeout=0.6) as resp:
                if resp.status == 200:
                    with _m().LOCK:
                        cur = _m().INSTANCES.get(sid)
                        if cur is not None:
                            cur["cdp_ready"] = True
                    return True
        except Exception:
            pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.25)


def touch_instance(sid: str) -> None:
    """记录实例最近活动时间，供空闲排空判断（极轻，仅内存写）。"""
    try:
        with _m().LOCK:
            item = _m().INSTANCES.get(sid)
            if item is not None:
                item["last_activity"] = time.time()
    except Exception:
        pass


def _idle_seconds(item: dict, now: float) -> float:
    ts = None
    for key in ("last_activity", "last_seen", "touched_at", "started_at", "created_at"):
        v = item.get(key)
        if isinstance(v, (int, float)) and v > 0:
            ts = float(v)
            break
    return max(0.0, now - ts) if ts is not None else 0.0


# ---- 空闲排空与优雅退出 ----

def drain_idle(force: bool = False, limit: int = None) -> dict:
    with _cfg_lock:
        ttl = _cfg["idle_ttl_sec"]
    if ttl <= 0 and not force:
        return {"stopped": [], "reason": "空闲回收未开启"}
    cap = limit if limit is not None else (10 if force else 3)
    now = time.time()
    with _m().LOCK:
        snap = [(sid, dict(item)) for sid, item in _m().INSTANCES.items()]
    cands = []
    for sid, item in snap:
        idle = _idle_seconds(item, now)
        if force or idle >= ttl:
            cands.append((idle, sid))
    cands.sort(reverse=True)
    stopped, failed = [], []
    for idle, sid in cands[:max(1, min(20, cap))]:
        try:
            ok = _m().stop_instance(sid)
            (stopped if ok else failed).append({"sid": sid, "idle_sec": round(idle, 1)})
        except Exception as e:
            failed.append({"sid": sid, "error": str(e)[:120]})
    if stopped:
        _m().audit("resilience.drain", detail=f"排空 {len(stopped)} 个空闲实例")
    return {"stopped": stopped, "failed": failed, "idle_ttl_sec": ttl}


def graceful_shutdown() -> None:
    """进程退出前的排空：只清理可丢弃文件与本地进程，不影响容器持久目录。"""
    global _shutdown_done
    with _shutdown_lock:
        if _shutdown_done:
            return
        _shutdown_done = True
    try:
        _m().audit("resilience.shutdown")
    except Exception:
        pass
    try:
        prune_disposable()
    except Exception:
        pass
    try:
        if _m()._lr().is_local():
            _m()._lr().cleanup_all_local()
    except Exception:
        pass
    try:
        # 这里可能运行在信号处理上下文里：不能取锁（主线程被信号打断时若正持锁，
        # 非重入锁会自锁）。单个配置项读取本身是原子的，直接读。
        ttl = _cfg.get("idle_ttl_sec", 0)
        if ttl > 0:
            drain_idle(force=False, limit=3)
    except Exception:
        pass


def register_shutdown_hooks() -> None:
    atexit.register(graceful_shutdown)
    if threading.current_thread() is not threading.main_thread():
        return
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            prev = signal.getsignal(sig)

            def _handler(signum, frame, _prev=prev):
                graceful_shutdown()
                if callable(_prev):
                    _prev(signum, frame)
                elif _prev == signal.SIG_DFL:
                    signal.signal(signum, signal.SIG_DFL)
                    os.kill(os.getpid(), signum)

            signal.signal(sig, _handler)
        except (ValueError, OSError):
            pass


# ---- 5. 批量任务并发闸门 ----

def acquire_batch_slot(timeout: float = 30.0) -> bool:
    global _batch_active
    deadline = time.monotonic() + timeout
    with _batch_cv:
        while True:
            with _cfg_lock:
                limit = _cfg["batch_concurrency"]
            if _batch_active < limit:
                _batch_active += 1
                return True
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            _batch_cv.wait(min(left, 1.0))


def release_batch_slot() -> None:
    global _batch_active
    with _batch_cv:
        _batch_active = max(0, _batch_active - 1)
        _batch_cv.notify()


# ---- 2. 崩溃自动拉起（限频 + 保守参数继承） ----

def _remember_spec(sid: str, item: dict) -> None:
    spec = {k: item.get(k) for k in (
        "profile_mode", "profile_name", "browser_mode", "vnc_refresh",
        "browser_launcher", "browser_stealth", "timezone", "proxy", "local",
    ) if item.get(k) is not None}
    with _restart_lock:
        _restart_specs[sid] = spec


def note_unexpected_exit(sid: str, item: dict) -> bool:
    """实例意外退出时调用；仅开启 auto_restart 且未超限时后台重建。"""
    with _cfg_lock:
        c = dict(_cfg)
    if not c["auto_restart"] or _m()._lr().is_local():
        return False
    _remember_spec(sid, item)
    now = time.time()
    with _restart_lock:
        # 同一退出事件可能被并发巡检重复上报：短窗口内只处理一次，
        # 否则一次退出会多拉起实例并多扣限频额度。
        last = _restart_handled.get(sid)
        if last is not None and now - last < _RESTART_DEDUPE_SEC:
            return False
        _restart_handled[sid] = now
        if len(_restart_handled) > 4000:
            for k in [k for k, ts in _restart_handled.items() if now - ts >= _RESTART_DEDUPE_SEC]:
                _restart_handled.pop(k, None)
        # 上一轮重建出来的替代实例：沿用原桶键，整条重建链共用同一限频额度。
        key = _restart_keys.pop(sid, None) or str(item.get("profile_name") or sid)
        q = _restart_stamps[key]
        while q and now - q[0] > c["auto_restart_window_sec"]:
            q.popleft()
        if len(q) >= c["auto_restart_max"]:
            return False
        q.append(now)
        spec = dict(_restart_specs.get(sid) or {})
    threading.Thread(target=_do_restart, args=(key, sid, spec), daemon=True,
                     name="cdp-auto-restart").start()
    return True


def note_unexpected_gone(sid: str, item: dict) -> bool:
    return note_unexpected_exit(sid, item)


def _do_restart(key: str, old_sid: str, spec: dict) -> None:
    try:
        new_sid = str(uuid.uuid4())
        mode = spec.get("profile_mode") if spec.get("profile_mode") in ("ephemeral", "persistent") else "ephemeral"
        name = str(spec.get("profile_name") or "")
        if mode == "persistent" and not name:
            return
        with _restart_lock:
            # 替代实例再意外退出时仍计入原限频桶；成功拉起前先登记，失败则撤回。
            _restart_keys[new_sid] = key
            if len(_restart_keys) > _RESTART_KEYS_MAX:
                _restart_keys.pop(next(iter(_restart_keys)), None)
        browser_mode = spec.get("browser_mode") or "full"
        try:
            _m().start_browser_instance(
                new_sid, mode, name, browser_mode, spec.get("vnc_refresh"),
                spec.get("proxy") or "", spec.get("browser_launcher") or "chrome",
                browser_stealth=bool(spec.get("browser_stealth")),
                timezone=spec.get("timezone") or "",
            )
        except Exception:
            with _restart_lock:
                _restart_keys.pop(new_sid, None)
            raise
        _m().audit("resilience.auto_restart", sid=new_sid,
                   detail=f"自动拉起替代 {old_sid[:8]}（{key[:40]}）")
    except Exception as e:
        _m().log.warning("实例 %s 自动拉起失败: %s", old_sid[:8], e)


# ---- 后台周期检查 ----

def check_once() -> dict:
    global _last_check, _last_action
    m = memory_state()
    d = disk_state()
    actions = []
    if m["level"] in ("drain", "reject"):
        # 水位自动排空同样只回收「确实空闲超过 TTL」的实例：旧实现在 reject 时传
        # force=True 会跳过空闲判断，把仍在活跃使用的实例也停掉。
        r = drain_idle(force=False)
        if r.get("stopped"):
            actions.append(f"排空 {len(r['stopped'])} 个空闲实例")
            _m().audit("resilience.watermark", detail=f"内存 {m['pct']}% → " + actions[-1])
    if d["level"] in ("warn", "full"):
        p = prune_disposable()
        if p.get("removed_count"):
            actions.append(f"清理 {p['removed_count']} 个旧文件")
    _last_check = time.time()
    _last_action = "；".join(actions) if actions else "无需处理"
    return {"memory": m, "disk": d, "actions": actions}


def _loop():
    while True:
        try:
            check_once()
        except Exception as e:
            try:
                _m().log.debug("资源治理巡检异常: %s", e)
            except Exception:
                pass
        with _cfg_lock:
            interval = _cfg["check_interval_sec"]
        time.sleep(interval)


def status_payload() -> dict:
    with _cfg_lock:
        c = dict(_cfg)
    return {
        "enabled": _ENABLED,
        "memory": memory_state(),
        "disk": disk_state(),
        "health": health_summary(),
        "config": c,
        "last_check": _last_check,
        "last_action": _last_action,
        "batch_active": _batch_active,
    }


def register(app):
    load_config()
    if not _ENABLED:
        return
    register_shutdown_hooks()
    threading.Thread(target=_loop, daemon=True, name="cdp-resilience").start()

    # 批量执行并发闸门：以中间件实现，避免改动既有 /api/batch/exec 主体逻辑。
    @app.middleware("http")
    async def _batch_gate(request, call_next):
        if request.method == "POST" and request.url.path == "/api/batch/exec":
            # 满槽时 acquire_batch_slot 会同步等待最多 30s：直接写在 async 中间件里
            # 会卡住整个事件循环（已占槽的请求也没法跑完释放）。放到工作线程等待。
            if not await run_in_threadpool(acquire_batch_slot):
                return JSONResponse({"detail": "批量任务繁忙，请稍后重试"}, status_code=429)
            try:
                return await call_next(request)
            finally:
                release_batch_slot()
        return await call_next(request)

    @app.get("/api/resilience/status")
    async def api_resilience_status():
        return status_payload()

    @app.post("/api/resilience/config")
    async def api_resilience_config(request: Request):
        body = await _m().parse_json_body(request)
        return {"ok": True, "config": update_config(body)}

    @app.post("/api/resilience/drain")
    async def api_resilience_drain(request: Request):
        body = await _m().parse_json_body(request)
        return {"ok": True, **drain_idle(force=bool(body.get("force")))}

    @app.post("/api/resilience/prune")
    async def api_resilience_prune():
        return {"ok": True, **prune_disposable()}

    @app.get("/api/instance/{sid}/health")
    async def api_instance_health(sid: str):
        with _m().LOCK:
            item = _m().INSTANCES.get(sid)
        if not item:
            raise HTTPException(status_code=404, detail="实例不存在")
        return {"sid": sid, **health_of(item)}

    @app.post("/api/instance/{sid}/cdp-probe")
    async def api_instance_probe(sid: str, request: Request):
        from starlette.concurrency import run_in_threadpool
        body = await _m().parse_json_body(request)
        ok = await run_in_threadpool(probe_cdp_ready, sid, float(body.get("timeout", 5.0)))
        return {"ok": ok, "cdp_ready": ok}
