"""会话取证包与失败分级保留（P1-3 / I-3）。

定位：定时任务 / 批量执行失败时，自动把「失败窗口内」的抓包记录、审计日志、
CDP 调用序列与可用的控制台事件打包为一份只读取证快照；成功执行可按采样率
保留轻量样本。所有落盘内容强制脱敏（即使页面关闭了敏感头脱敏开关）。

设计约束（与「体积与运行内存极简」保持一致）：
- 磁盘：包数 / 总字节 / 单包记录数 / 保留天数四重上限，按最旧优先淘汰；
- 内存：CDP 调用序列使用有界 deque，不缓存完整请求/响应体；
- 依赖：仅经 REQUIRED_DEPS 声明 main 依赖，core 之间按需惰性导入，不触发循环导入。
"""

import collections
import json
import math
import os
import random
import re
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from fastapi import HTTPException, Request
from fastapi.responses import Response

if __package__:
    from .deps import get_deps, fallback_main
else:
    from deps import get_deps, fallback_main

# M-46：显式依赖边界（详见 deps.py）
REQUIRED_DEPS = ("DATA_DIR", "_mask_secrets_text", "audit", "log", "parse_json_body")


def _m():
    deps = get_deps(sys.modules[__name__])
    if deps is not None:
        return deps
    return fallback_main(__name__)


def _cap():
    """惰性取全局抓包 core（不依赖 main import 期顺序）。"""
    if __package__:
        from . import global_capture_core as mod
    else:
        import global_capture_core as mod
    return mod


def _dt():
    """惰性取 DevTools core（仅用于尽力提取控制台/异常回放事件）。"""
    try:
        if __package__:
            from . import devtools_core as mod
        else:
            import devtools_core as mod
        return mod
    except Exception:
        return None


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(os.environ.get(name, str(default)))))
    except (TypeError, ValueError):
        return default


# ---- 上限与保留策略（全部可调） ----
FORENSICS_ENABLED = os.environ.get("FORENSICS_DISABLED", "").strip() not in ("1", "true", "True", "yes")
DIR_NAME = "forensics"
MAX_PACKS = _env_int("FORENSICS_MAX_PACKS", 20, 1, 500)
MAX_BYTES = _env_int("FORENSICS_MAX_BYTES", 16 * 1024 * 1024, 64 * 1024, 512 * 1024 * 1024)
MAX_RECORDS = _env_int("FORENSICS_MAX_RECORDS", 300, 10, 2000)
MAX_AUDIT = _env_int("FORENSICS_MAX_AUDIT", 100, 0, 500)
MAX_CONSOLE = _env_int("FORENSICS_MAX_CONSOLE", 50, 0, 200)
CDP_CALL_MAX = _env_int("FORENSICS_CDP_CALL_MAX", 300, 10, 2000)
DEFAULT_WINDOW = _env_int("FORENSICS_WINDOW_SEC", 60, 5, 3600)
RETENTION_DAYS = _env_int("FORENSICS_RETENTION_DAYS", 7, 1, 365)
BODY_MAX_ENTRIES = _env_int("FORENSICS_BODY_MAX_ENTRIES", 20, 0, 100)
BODY_MAX_CHARS = _env_int("FORENSICS_BODY_MAX_CHARS", 32 * 1024, 1024, 256 * 1024)
BODY_BUDGET = _env_int("FORENSICS_BODY_BUDGET", 2 * 1024 * 1024, 16 * 1024, 32 * 1024 * 1024)
try:
    SAMPLE_RATE = max(0.0, min(1.0, float(os.environ.get("FORENSICS_SAMPLE_RATE", "0"))))
except (TypeError, ValueError):
    SAMPLE_RATE = 0.0

_ID_RE = re.compile(r"^f[0-9a-f]{20}$")
_MASKED = "***"
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{6,}")
_CONSOLE_METHODS = frozenset({"Runtime.consoleAPICalled", "Runtime.exceptionThrown", "Log.entryAdded"})


def _mask_text(value) -> str:
    """在 main 的 key=value 掩码之上补一层裸 Bearer 凭据掩码。"""
    base = _m()._mask_secrets_text(value)
    return _BEARER_RE.sub("Bearer " + _MASKED, str(base or ""))

# CDP 调用序列轻量环形缓冲：只记元信息，不记 params / 返回值，避免凭据落盘。
CDP_CALLS = collections.deque(maxlen=CDP_CALL_MAX)
_CALLS_LOCK = threading.Lock()
_DIR_LOCK = threading.Lock()


def record_cdp_call(sid: str, tid: str, method: str, ok: bool,
                    error: str = "", started: float = None, duration_ms: float = 0) -> None:
    """由 main.cdp_command 调用，记录一次 CDP 命令的元信息。永不抛异常影响主路径。"""
    try:
        mask = _mask_text
        with _CALLS_LOCK:
            CDP_CALLS.append({
                "ts": time.time(),
                "sid": str(sid or "")[:64],
                "tid": str(tid or "")[:80],
                "method": str(method or "")[:80],
                "ok": bool(ok),
                "error": mask(str(error or "")[:200]),
                "started": float(started or time.time()),
                "duration_ms": round(max(0.0, float(duration_ms or 0)), 1),
            })
    except Exception:
        pass


def _iso_utc(ts: float) -> str:
    try:
        dt = datetime.fromtimestamp(float(ts), tz=timezone.utc)
    except Exception:
        dt = datetime.now(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + ("%03d" % (dt.microsecond // 1000)) + "Z"


def _dir() -> Path:
    return Path(_m().DATA_DIR) / DIR_NAME


def _valid_id(fid: str) -> bool:
    return isinstance(fid, str) and bool(_ID_RE.match(fid))


def _new_id(now: float) -> str:
    return "f%08x%012x" % (int(now * 1000) & 0xFFFFFFFF, random.getrandbits(48))


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".%d.%s.tmp" % (os.getpid(), uuid.uuid4().hex[:8]))
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass


def _read_json(path: Path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _pack_path(fid: str) -> Path:
    return _dir() / (fid + ".json")


def _summary(pack: dict) -> dict:
    keys = ("id", "created", "created_iso", "level", "reason", "title", "job_id",
            "error", "window_sec", "sids", "tids", "counts", "bytes", "include_bodies")
    return {k: pack.get(k) for k in keys if k in pack}


def _finite_num(value, default: float = 0.0) -> float:
    """宽松数值解析：脏数据（非数字/NaN/Inf）回落默认值，绝不抛异常。"""
    try:
        n = float(value)
    except (TypeError, ValueError):
        return default
    return n if math.isfinite(n) else default


def _pack_ok(data, fid: str = None) -> bool:
    """取证包结构校验：必须为 dict，且 id 与文件名一致（避免读到伪造/串号文件）。"""
    if not isinstance(data, dict):
        return False
    if fid is not None and data.get("id") != fid:
        return False
    return isinstance(data.get("id"), str) and _valid_id(data.get("id"))


def list_packs() -> list:
    """列出所有取证包摘要，按创建时间倒序；坏文件跳过。"""
    try:
        files = sorted(_dir().glob("*.json"))
    except FileNotFoundError:
        return []
    packs = []
    for p in files:
        if not _valid_id(p.stem):
            continue
        data = _read_json(p)
        if _pack_ok(data, p.stem):
            packs.append(_summary(data))
    # 脏 created（字符串/NaN）会让排序整体抛 ValueError：统一走有限数值解析。
    packs.sort(key=lambda x: _finite_num(x.get("created")), reverse=True)
    return packs


def get_pack(fid: str):
    if not _valid_id(fid):
        return None
    data = _read_json(_pack_path(fid))
    # 与 list_packs 同口径：id 与文件名不一致的包视为无效，不提供读取/下载。
    return data if _pack_ok(data, fid) else None


def delete_pack(fid: str) -> bool:
    if not _valid_id(fid):
        return False
    with _DIR_LOCK:
        try:
            # 不用 missing_ok：并发删除时只有真正删掉文件的那一次返回 True，
            # 另一次得到 FileNotFoundError → False，接口据此返回 404 而不是双成功。
            _pack_path(fid).unlink()
            return True
        except FileNotFoundError:
            return False
        except Exception:
            return False


def _enforce_retention() -> list:
    """保留策略：过期 → 总字节 → 包数，按最旧优先淘汰。返回被删除的 id 列表。"""
    removed = []
    with _DIR_LOCK:
        try:
            files = sorted(_dir().glob("*.json"))
        except FileNotFoundError:
            return removed
        items = []
        for p in files:
            if not _valid_id(p.stem):
                continue
            data = _read_json(p)
            if _pack_ok(data, p.stem):
                try:
                    size = p.stat().st_size
                except OSError:
                    size = len(json.dumps(data, ensure_ascii=False).encode("utf-8"))
                created = _finite_num(data.get("created"), 0.0)
                if created <= 0:
                    try:
                        created = p.stat().st_mtime
                    except OSError:
                        created = 0.0
                items.append((created, size, p))
        items.sort(key=lambda x: x[0])
        now = time.time()
        deadline = now - RETENTION_DAYS * 86400
        keep = []
        for created, size, p in items:
            if created < deadline:
                p.unlink(missing_ok=True)
                removed.append(p.stem)
            else:
                keep.append((created, size, p))
        total = sum(x[1] for x in keep)
        while keep and (total > MAX_BYTES or len(keep) > MAX_PACKS):
            created, size, p = keep.pop(0)
            p.unlink(missing_ok=True)
            total -= size
            removed.append(p.stem)
    return removed


def _sids_tids(sids, tids, sid="") -> tuple:
    def _clean(val):
        if val is None:
            return []
        if isinstance(val, str):
            val = [val]
        if not isinstance(val, (list, tuple, set)):
            return []
        return sorted({str(x).strip()[:80] for x in val if str(x).strip()})

    all_sids = _clean(sids)
    if sid:
        all_sids = sorted(set(all_sids) | {str(sid).strip()[:80]})
    return all_sids, _clean(tids)


def _inline_bodies(records: list, raw_by_seq: dict) -> dict:
    """可选内联请求体/响应体：仅文本、有单条与总预算上限。"""
    cap = _cap()
    out = {"enabled": True, "inlined": 0, "chars": 0, "skipped": 0}
    budget = BODY_BUDGET
    for rec in records:
        if out["inlined"] >= BODY_MAX_ENTRIES or budget <= 0:
            out["skipped"] += 1
            continue
        raw = raw_by_seq.get(rec.get("seq"))
        if not raw:
            out["skipped"] += 1
            continue
        try:
            text, is_base64 = cap._har_fetch_body(raw, timeout=2.0)
        except Exception:
            out["skipped"] += 1
            continue
        if not text:
            out["skipped"] += 1
            continue
        if is_base64:
            import base64
            try:
                text = base64.b64decode(text).decode("utf-8")
            except Exception:
                out["skipped"] += 1
                continue
        truncated = False
        if len(text) > min(BODY_MAX_CHARS, budget):
            limit = min(BODY_MAX_CHARS, budget)
            text = text[:limit]
            truncated = True
        budget -= len(text)
        rec["_body"] = {"text": _mask_text(text), "truncated": truncated}
        out["chars"] += len(text)
        out["inlined"] += 1
    return out


def _collect_audit(now: float, window: float, sids: list) -> list:
    if MAX_AUDIT <= 0:
        return []
    try:
        path = Path(_m().DATA_DIR) / "audit_log.json"
        with open(path, "r", encoding="utf-8") as f:
            rows = json.load(f)
        if not isinstance(rows, list):
            return []
    except Exception:
        return []
    mask = _mask_text
    min_ts = now - window
    max_ts = now + 5.0  # 容忍轻微时钟偏差；远超当前时间的脏行不混入本次窗口
    out = []
    for row in reversed(rows[-2000:]):
        if not isinstance(row, dict):
            continue
        ts = _finite_num(row.get("ts"), -1.0)
        if ts < 0:
            continue
        # 审计日志可能乱序追加：遇到旧行不能 break（会漏掉更早的有效行），逐行跳过。
        if ts < min_ts or ts > max_ts:
            continue
        if sids and str(row.get("sid") or "") not in sids:
            continue
        out.append({
            "ts": ts,
            "action": mask(str(row.get("action") or "")[:80]),
            "sid": mask(str(row.get("sid") or "")[:80]),
            "host": mask(str(row.get("host") or "")[:80]),
            "detail": mask(str(row.get("detail") or "")[:300]),
        })
        if len(out) >= MAX_AUDIT:
            break
    return out


def _collect_cdp_calls(now: float, window: float, sids: list) -> list:
    min_ts = now - window
    max_ts = now + 5.0
    with _CALLS_LOCK:
        snapshot = list(CDP_CALLS)
    return [dict(x) for x in reversed(snapshot)
            if min_ts <= _finite_num(x.get("ts"), -1.0) <= max_ts
            and (not sids or x.get("sid") in sids)][:MAX_AUDIT]


def _collect_console(now: float, window: float, tids: list) -> list:
    """尽力提取 DevTools 回放缓存中的控制台/异常事件（仅当该页开过 DevTools）。"""
    dt = _dt()
    if dt is None or MAX_CONSOLE <= 0:
        return []
    mask = _mask_text
    cache = getattr(dt, "_dt_event_cache", None)
    lock = getattr(dt, "_dt_event_lock", None)
    if not cache:
        return []
    out = []
    # CDP 的 params.timestamp 是 time.monotonic() 时钟秒数，而非 Unix epoch；
    # 统一折算为 epoch 秒并按窗口过滤，避免导出包里出现 1970 年或旧事件混入。
    mono_now = time.monotonic()
    min_ts = now - window
    try:
        with (lock if lock else _NULL_LOCK):
            for key, frames in list(cache.items()):
                if tids and str(key[-1]) not in tids:
                    continue
                for raw in list(frames)[-MAX_CONSOLE:]:
                    try:
                        msg = json.loads(raw)
                    except Exception:
                        continue
                    if not isinstance(msg, dict) or msg.get("method") not in _CONSOLE_METHODS:
                        continue
                    params = msg.get("params") or {}
                    ts = params.get("timestamp")
                    if ts is None:
                        ts = now
                    else:
                        ts = _finite_num(ts, float("nan"))
                        if not math.isfinite(ts):
                            ts = now
                    if ts < 1e9:
                        ts = now - (mono_now - ts)
                    if ts < min_ts or ts > now + 5.0:
                        continue
                    out.append({
                        "ts": ts,
                        "method": msg["method"],
                        "detail": mask(json.dumps(params, ensure_ascii=False)[:600]),
                    })
                    if len(out) >= MAX_CONSOLE:
                        return out
    except Exception:
        return out
    return out


class _NullLock:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


_NULL_LOCK = _NullLock()


def capture(level: str = "incident", reason: str = "manual", title: str = "",
            job_id: str = "", error: str = "", sid: str = "", sids=None, tids=None,
            window_sec=None, include_bodies: bool = False, created: float = None) -> dict:
    """生成一份会话取证包并落盘；失败绝不影响调用方主流程。"""
    if not FORENSICS_ENABLED:
        return None
    level = "sample" if level == "sample" else "incident"
    if level == "sample" and (SAMPLE_RATE <= 0 or random.random() > SAMPLE_RATE):
        return None
    now = float(created or time.time())
    try:
        window = float(window_sec or DEFAULT_WINDOW)
    except (TypeError, ValueError):
        window = float(DEFAULT_WINDOW)
    window = max(5.0, min(3600.0, window))
    mask = _mask_text
    sids, tids = _sids_tids(sids, tids, sid)
    cap = _cap()
    with cap._RECORD_LOCK:
        raw_records = list(cap._RECORDS)
    min_ts = (now - window) * 1000.0
    raw_by_seq = {}
    records = []
    for rec in raw_records:
        try:
            ts = float(rec.get("ts") or 0)
        except (TypeError, ValueError):
            continue
        if ts < min_ts:
            continue
        if sids and str(rec.get("sid") or "") not in sids:
            continue
        if tids and str(rec.get("tid") or "") not in tids:
            continue
        raw_by_seq[rec.get("seq")] = rec
        records.append(cap._public(rec, redact=True))
        if len(records) >= MAX_RECORDS:
            break
    bodies = _inline_bodies(records, raw_by_seq) if include_bodies else None
    audit_rows = _collect_audit(now, window, sids)
    cdp_calls = _collect_cdp_calls(now, window, sids)
    console = _collect_console(now, window, tids)
    pack = {
        "id": _new_id(now),
        "created": now,
        "created_iso": _iso_utc(now),
        "level": level,
        "reason": mask(str(reason or "manual")[:80]),
        "title": mask(str(title or reason or "会话取证")[:120]),
        "job_id": mask(str(job_id or "")[:80]),
        "error": mask(str(error or "")[:500]),
        "window_sec": window,
        "sids": sids,
        "tids": tids,
        "include_bodies": bool(include_bodies),
        "counts": {
            "requests": len(records),
            "audit": len(audit_rows),
            "cdp_calls": len(cdp_calls),
            "console": len(console),
        },
        "requests": records,
        "audit": audit_rows,
        "cdp_calls": cdp_calls,
        "console": console,
        "limitations": [
            "requests/audit/cdp_calls/console 均强制脱敏；请求体与响应体默认不内联",
            "console 仅包含曾打开 DevTools 回放缓存的事件，非全量页面控制台",
        ],
    }
    if bodies is not None:
        pack["bodies"] = bodies
    text = json.dumps(pack, ensure_ascii=False, separators=(",", ":"))
    pack["bytes"] = len(text.encode("utf-8"))
    text = json.dumps(pack, ensure_ascii=False, separators=(",", ":"))
    # 单包本身就超过总字节预算：写下去也会被紧随其后的淘汰逻辑立刻删掉，
    # 与其返回一个「不存在的包」，不如不写并明确返回 None（调用方按未落盘处理）。
    if MAX_BYTES > 0 and pack["bytes"] > MAX_BYTES:
        _m().log.warning("取证包 %s 体积 %d 字节超过保留上限 %d，未落盘",
                         pack["id"], pack["bytes"], MAX_BYTES)
        return None
    _atomic_write(_pack_path(pack["id"]), text)
    removed = _enforce_retention()
    if not _pack_path(pack["id"]).exists():
        _m().log.warning("取证包 %s 写入后未能保留（保留策略）", pack["id"])
        return None
    try:
        _m().audit("forensics.capture", sid=sids[0] if sids else "",
                   detail="%s %s req=%d bytes=%d" % (level, pack["reason"], len(records), pack["bytes"]))
    except Exception:
        pass
    if removed:
        _m().log.debug("取证包保留策略淘汰 %d 个旧包", len(removed))
    return _summary(pack)


def capture_incident(reason: str = "incident", **kwargs) -> dict:
    """失败 Incident 快捷入口：强制 level=incident。"""
    kwargs["level"] = "incident"
    kwargs["reason"] = reason
    return capture(**kwargs)


def capture_sample(reason: str = "success", **kwargs) -> dict:
    """成功采样快捷入口：受 SAMPLE_RATE 约束。"""
    kwargs["level"] = "sample"
    kwargs["reason"] = reason
    return capture(**kwargs)


def register(app):
    @app.get("/api/forensics")
    async def api_forensics_list():
        from starlette.concurrency import run_in_threadpool
        return {
            "enabled": FORENSICS_ENABLED,
            "packs": await run_in_threadpool(list_packs),
            "limits": {
                "max_packs": MAX_PACKS, "max_bytes": MAX_BYTES,
                "max_records": MAX_RECORDS, "retention_days": RETENTION_DAYS,
                "window_sec": DEFAULT_WINDOW, "sample_rate": SAMPLE_RATE,
            },
        }

    @app.post("/api/forensics/collect")
    async def api_forensics_collect(request: Request):
        if not FORENSICS_ENABLED:
            raise HTTPException(status_code=503, detail="取证包已通过 FORENSICS_DISABLED 关闭")
        from starlette.concurrency import run_in_threadpool
        body = await _m().parse_json_body(request)
        level = str(body.get("level") or "incident")
        if level not in ("incident", "sample"):
            raise HTTPException(status_code=400, detail="level 只能是 incident 或 sample")
        try:
            window = body.get("window_sec")
            if window is not None:
                window = float(window)
                if not math.isfinite(window):
                    raise ValueError("window_sec 必须是有限数字")
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="window_sec 必须是数字")
        raw_bodies = body.get("include_bodies", False)
        # 严格布尔：字符串 "false"/"0" 曾因 bool() 真值被当成开启内联正文。
        if not isinstance(raw_bodies, bool):
            raise HTTPException(status_code=400, detail="include_bodies 必须是布尔值")
        pack = await run_in_threadpool(
            capture,
            level=level,
            reason=str(body.get("reason") or "manual"),
            title=str(body.get("title") or ""),
            job_id=str(body.get("job_id") or ""),
            error=str(body.get("error") or ""),
            sid=str(body.get("sid") or ""),
            sids=body.get("sids"),
            tids=body.get("tids"),
            window_sec=window,
            include_bodies=raw_bodies,
        )
        if pack is None:
            return {"ok": True, "sampled_out": level == "sample", "stored": False, "pack": None}
        return {"ok": True, "stored": True, "pack": pack}

    @app.get("/api/forensics/{fid}")
    async def api_forensics_get(fid: str):
        from starlette.concurrency import run_in_threadpool
        pack = await run_in_threadpool(get_pack, fid)
        if not pack:
            raise HTTPException(status_code=404, detail="取证包不存在")
        return pack

    @app.get("/api/forensics/{fid}/download")
    async def api_forensics_download(fid: str):
        from starlette.concurrency import run_in_threadpool
        pack = await run_in_threadpool(get_pack, fid)
        if not pack:
            raise HTTPException(status_code=404, detail="取证包不存在")
        raw = json.dumps(pack, ensure_ascii=False, indent=2).encode("utf-8")
        return Response(
            content=raw,
            media_type="application/json",
            headers={"Content-Disposition": 'attachment; filename="%s.json"' % fid},
        )

    @app.delete("/api/forensics/{fid}")
    async def api_forensics_delete(fid: str):
        from starlette.concurrency import run_in_threadpool
        if not _valid_id(fid):
            raise HTTPException(status_code=400, detail="取证包 ID 不合法")
        existed = await run_in_threadpool(get_pack, fid)
        if not existed:
            raise HTTPException(status_code=404, detail="取证包不存在")
        ok = await run_in_threadpool(delete_pack, fid)
        if not ok:
            raise HTTPException(status_code=500, detail="删除取证包失败")
        return {"ok": True}
