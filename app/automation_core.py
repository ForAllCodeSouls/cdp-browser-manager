"""自动化与脚本扩展（清单 18–24）。

- 事件触发器规则引擎：instance.exited / schedule.ok / schedule.fail 事件 → eval / stop / webhook 动作
- cron 定时任务：5 段 cron 表达式校验与下次执行时间计算（schedules_core 调用）
- 组合动作模板：多步骤（eval / navigate / wait）动作序列的存取与执行
- 执行历史：批量执行 / 定时任务 / 组合动作 / 触发器 的有界历史（默认 300 条）
- 片段库导入导出：/api/snippets/export、/api/snippets/import（分组字段由 store_core 保存）

所有落盘走 DATA_DIR 下的独立 JSON 文件并带条数上限；异常一律吞掉不影响主流程。
"""

import json
import os
import re
import sys
import threading
import time
import urllib.request
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from fastapi import HTTPException, Request

if __package__:
    from .deps import get_deps, fallback_main
else:
    from deps import get_deps, fallback_main


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """触发器 webhook 不跟随重定向：3xx 直接抛 HTTPError 记失败，避免被引导到意外目标。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_WEBHOOK_OPENER = urllib.request.build_opener(_NoRedirectHandler)

REQUIRED_DEPS = (
    "DATA_DIR", "audit", "log", "parse_json_body", "cdp_command", "stop_instance",
    "store_load", "store_save", "require_approval",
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


HISTORY_MAX = _env_int("AUTO_HISTORY_MAX", 300, 50, 2000)
TRIGGERS_MAX = _env_int("TRIGGERS_MAX", 200, 10, 1000)
ACTIONS_MAX = _env_int("ACTION_TEMPLATES_MAX", 100, 5, 500)
STEPS_MAX = 20
ACTION_BUDGET = max(5.0, float(os.environ.get("ACTION_RUN_TIMEOUT", "60")))

_io_lock = threading.RLock()

EVENTS = (
    ("instance.exited", "实例意外退出", "实例从运行变为退出/死亡时触发，事件数据含 sid、status"),
    ("schedule.ok", "定时任务成功", "定时任务执行成功时触发，事件数据含 job_id、name"),
    ("schedule.fail", "定时任务失败", "定时任务执行失败时触发，事件数据含 job_id、name、error"),
)
EVENT_KEYS = tuple(e[0] for e in EVENTS)
ACTIONS = ("eval", "stop", "webhook")


def _store_path(name: str) -> Path:
    return Path(_m().DATA_DIR) / name


def _read_rows(name: str, strict: bool = False) -> list:
    """读取列表存储。strict=False 用于只读展示（坏文件视为空）；写路径必须 strict=True，
    仅「文件不存在」视为空库，解析失败/顶层不是列表一律抛错，避免把损坏数据覆盖成空。"""
    p = _store_path(name)
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except Exception:
        if strict:
            raise ValueError(f"数据文件损坏或不可读: {name}")
        return []
    if not isinstance(raw, list):
        if strict:
            raise ValueError(f"数据文件格式异常（应为数组）: {name}")
        return []
    return raw


def _read_rows_for_write(name: str) -> list:
    """写路径读取：仅缺文件视为空库；解析失败/格式异常直接拒绝写入（HTTP 500），
    不让空列表覆盖损坏原数据。非对象脏元素顺带过滤。"""
    try:
        return [r for r in _read_rows(name, strict=True) if isinstance(r, dict)]
    except ValueError as e:
        raise HTTPException(status_code=500, detail=f"{e}，已拒绝写入以免覆盖原数据")


def _write_rows(name: str, rows: list) -> None:
    p = _store_path(name)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, p)


# ---------------------------------------------------------------------------
# 执行历史
# ---------------------------------------------------------------------------

def _history_rows(strict: bool = False) -> list:
    return [r for r in _read_rows("exec_history.json", strict=strict) if isinstance(r, dict)]


def record_history(kind: str, name: str = "", status: str = "ok", ok_count: int = 0,
                   fail_count: int = 0, duration_ms: int = 0, detail: str = "",
                   error: str = "") -> dict:
    """追加一条执行历史（有界，最近的在末尾）。任何异常只记日志、不外抛。"""
    entry = {
        "id": uuid.uuid4().hex[:12], "ts": time.time(), "kind": str(kind or "other")[:16],
        "name": str(name or "")[:80], "status": str(status or "ok")[:16],
        "ok": max(0, int(ok_count or 0)), "fail": max(0, int(fail_count or 0)),
        "duration_ms": max(0, int(duration_ms or 0)), "detail": str(detail or "")[:300],
        "error": str(error or "")[:300],
    }
    try:
        with _io_lock:
            rows = _history_rows(strict=True)
            rows.append(entry)
            _write_rows("exec_history.json", rows[-HISTORY_MAX:])
    except Exception as e:
        try:
            _m().log.debug("执行历史写入失败: %s", e)
        except Exception:
            pass
    return entry


def list_history(kind: str = "", limit: int = 100, q: str = "") -> dict:
    try:
        limit = max(1, min(500, int(limit or 100)))
    except (TypeError, ValueError):
        limit = 100
    kind = str(kind or "").strip()
    q = str(q or "").strip().lower()
    rows = list(reversed(_history_rows()))
    if kind:
        rows = [r for r in rows if r.get("kind") == kind]
    if q:
        rows = [r for r in rows if q in json.dumps(r, ensure_ascii=False).lower()]
    return {"rows": rows[:limit], "total": len(rows), "kinds": ["batch", "schedule", "action", "trigger"]}


def clear_history(kind: str = "") -> dict:
    kind = str(kind or "").strip()
    with _io_lock:
        rows = _read_rows_for_write("exec_history.json")
        keep = [r for r in rows if r.get("kind") != kind] if kind else []
        _write_rows("exec_history.json", keep)
    return {"ok": True, "removed": len(rows) - len(keep)}


# ---------------------------------------------------------------------------
# cron 表达式（5 段：分 时 日 月 周；周 0-7，0/7 均为周日）
# ---------------------------------------------------------------------------

_CRON_MACROS = {
    "@hourly": "0 * * * *", "@daily": "0 0 * * *", "@midnight": "0 0 * * *",
    "@weekly": "0 0 * * 0", "@monthly": "0 0 1 * *", "@yearly": "0 0 1 1 *",
    "@annually": "0 0 1 1 *",
}
_CRON_FIELD = re.compile(r"^[0-9*/,\-]+$")
_CRON_RANGES = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))


def _cron_field(field: str, lo: int, hi: int):
    """解析单个 cron 字段为有序集合；非法返回 None。"""
    if not field or not _CRON_FIELD.match(field):
        return None
    out = set()
    for part in field.split(","):
        if not part:
            return None
        step = 1
        if "/" in part:
            part, _, s = part.partition("/")
            if not s.isdigit() or int(s) <= 0 or int(s) > (hi - lo + 1):
                return None
            step = int(s)
        if part == "*":
            start, end = lo, hi
        elif "-" in part:
            a, _, b = part.partition("-")
            if not (a.isdigit() and b.isdigit()):
                return None
            start, end = int(a), int(b)
        else:
            if not part.isdigit():
                return None
            start = int(part)
            end = hi if step > 1 else start
        if start < lo or end > hi or start > end:
            return None
        out.update(range(start, end + 1, step))
    return sorted(out) if out else None


def cron_validate(expr: str) -> str:
    """返回空串表示合法，否则返回中文原因。"""
    text = str(expr or "").strip()
    if not text:
        return "cron 表达式为空"
    text = _CRON_MACROS.get(text.lower(), text)
    fields = text.split()
    if len(fields) != 5:
        return "需要 5 段（分 时 日 月 周），例如 */10 * * * *"
    if len(text) > 120:
        return "cron 表达式过长"
    for field, (lo, hi) in zip(fields, _CRON_RANGES):
        if _cron_field(field, lo, hi) is None:
            return f"字段「{field[:20]}」不合法（范围 {lo}-{hi}，支持 * , - /）"
    return ""


def cron_next(expr: str, after: float = 0) -> float:
    """计算 after 之后下一个匹配时刻的 Unix 时间戳（本地时区，精确到分钟）。"""
    text = _CRON_MACROS.get(str(expr or "").strip().lower(), str(expr or "").strip())
    fields = text.split()
    if len(fields) != 5:
        raise ValueError("cron 表达式需要 5 段")
    parsed = []
    for field, (lo, hi) in zip(fields, _CRON_RANGES):
        s = _cron_field(field, lo, hi)
        if not s:
            raise ValueError("cron 字段不合法: " + field[:20])
        parsed.append(s)
    minutes, hours, dom, months, dow = parsed
    dow_set = {d % 7 for d in dow}
    dom_any, dow_any = fields[2] == "*", fields[4] == "*"
    base = datetime.fromtimestamp(float(after or 0))
    cur = base.replace(second=0, microsecond=0) + timedelta(minutes=1)
    start_day = cur.date()
    # 最多向后找 5 年（含 2 月 29 日等极端组合），步进按天以控制耗时
    for offset in range(0, 366 * 5 + 1):
        day = start_day + timedelta(days=offset)
        if day.month not in months:
            continue
        dom_ok = day.day in dom
        dow_ok = (day.weekday() + 1) % 7 in dow_set  # Python 周一=0 → cron 周日=0
        if dom_any and dow_any:
            day_ok = True
        elif dom_any:
            day_ok = dow_ok
        elif dow_any:
            day_ok = dom_ok
        else:
            day_ok = dom_ok or dow_ok  # 标准 cron：日与周都受限时取并集
        if not day_ok:
            continue
        for h in hours:
            for m in minutes:
                cand = datetime(day.year, day.month, day.day, h, m)
                if cand >= cur:
                    return cand.timestamp()
    raise ValueError("cron 表达式在可预期范围内没有匹配时刻")


# ---------------------------------------------------------------------------
# 事件触发器规则引擎
# ---------------------------------------------------------------------------

def _clean_bool(v, default=True) -> bool:
    if isinstance(v, str):
        t = v.strip().lower()
        if t in ("1", "true", "yes", "on"):
            return True
        if t in ("0", "false", "no", "off", ""):
            return False
    if v is None:
        return default
    return bool(v)


def _clean_rule(body: dict, old: dict | None = None) -> dict:
    old = old or {}
    name = str(body.get("name", old.get("name", "")) or "").strip()[:60] or "未命名触发器"
    event = str(body.get("event", old.get("event", "")) or "").strip()
    if event not in EVENT_KEYS:
        raise HTTPException(status_code=400, detail="event 只能是 " + " / ".join(EVENT_KEYS))
    action = str(body.get("action", old.get("action", "stop")) or "").strip()
    if action not in ACTIONS:
        raise HTTPException(status_code=400, detail="action 只能是 " + " / ".join(ACTIONS))
    expression = str(body.get("expression", old.get("expression", "")) or "")[:20000]
    if action == "eval" and not expression.strip():
        raise HTTPException(status_code=400, detail="eval 动作需要填写 JS 表达式")
    url = str(body.get("url", old.get("url", "")) or "").strip()[:2000]
    if action == "webhook" and not re.match(r"^https?://", url, re.I):
        raise HTTPException(status_code=400, detail="webhook 地址必须以 http:// 或 https:// 开头")
    try:
        cooldown = int(body.get("cooldown_sec", old.get("cooldown_sec", 60)))
    except (TypeError, ValueError, OverflowError):
        raise HTTPException(status_code=400, detail="cooldown_sec 必须是整数")
    cooldown = max(0, min(86400, cooldown))
    try:
        fire_count = int(old.get("fire_count", 0) or 0)
    except (TypeError, ValueError, OverflowError):
        fire_count = 0
    return {
        "id": str(old.get("id") or uuid.uuid4().hex[:16]),
        "name": name, "event": event, "enabled": _clean_bool(body.get("enabled", old.get("enabled", True))),
        "match_sid": str(body.get("match_sid", old.get("match_sid", "")) or "").strip()[:64],
        "match_keyword": str(body.get("match_keyword", old.get("match_keyword", "")) or "").strip()[:100],
        "action": action, "expression": expression, "sid": str(body.get("sid", old.get("sid", "")) or "").strip()[:64],
        "tid": str(body.get("tid", old.get("tid", "")) or "").strip()[:64], "url": url,
        "cooldown_sec": cooldown,
        "last_fired": old.get("last_fired", 0), "fire_count": fire_count,
        "last_status": str(old.get("last_status", "") or "")[:16], "last_error": str(old.get("last_error", "") or "")[:300],
    }


def list_triggers() -> dict:
    with _io_lock:
        rows = [r for r in _read_rows("triggers.json") if isinstance(r, dict)]
    for r in rows:
        try:
            last = float(r.get("last_fired") or 0)
            cd = int(r.get("cooldown_sec") or 0)
        except (TypeError, ValueError, OverflowError):
            last, cd = 0.0, 0
        r["cooldown_left"] = max(0, int(round(last + cd - time.time())))
    return {"triggers": rows, "events": [{"key": k, "label": a, "desc": b} for k, a, b in EVENTS],
            "actions": list(ACTIONS), "limits": {"max": TRIGGERS_MAX}}


def save_trigger(body: dict) -> dict:
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="请求体必须是对象")
    with _io_lock:
        rows = _read_rows_for_write("triggers.json")
        tid = str(body.get("id") or "")
        idx = next((i for i, x in enumerate(rows) if x.get("id") == tid), -1) if tid else -1
        item = _clean_rule(body, rows[idx] if idx >= 0 else None)
        if idx >= 0:
            rows[idx] = item
        else:
            if len(rows) >= TRIGGERS_MAX:
                raise HTTPException(status_code=400, detail=f"触发器数量已达上限 {TRIGGERS_MAX}，请先删除不用的规则")
            rows.append(item)
        _write_rows("triggers.json", rows)
    _m().audit("trigger.save", detail=f"{item['event']} → {item['action']} ({item['name']})")
    return {"ok": True, "item": item}


def delete_trigger(tid: str) -> dict:
    with _io_lock:
        rows = _read_rows_for_write("triggers.json")
        keep = [r for r in rows if r.get("id") != tid]
        if len(keep) != len(rows):
            _write_rows("triggers.json", keep)
    if len(keep) != len(rows):
        _m().audit("trigger.delete", detail=str(tid)[:64])
    return {"ok": True, "removed": len(keep) != len(rows)}


def _fire_action(rule: dict, data: dict) -> tuple:
    """执行规则动作，返回 (ok, error_text)。"""
    action = rule.get("action")
    sid = str(rule.get("sid") or data.get("sid") or "")
    tid = str(rule.get("tid") or data.get("tid") or "")
    if action == "eval":
        if not (sid and tid):
            return False, "eval 动作缺少目标 sid/tid（规则里没填，事件也未携带）"
        try:
            _m().cdp_command(sid, tid, "Runtime.evaluate",
                             {"expression": rule.get("expression", ""), "returnByValue": True})
            return True, ""
        except Exception as e:
            return False, f"eval 失败: {type(e).__name__}: {e}"[:200]
    if action == "stop":
        if not sid:
            return False, "stop 动作缺少目标 sid"
        try:
            _m().stop_instance(sid)
            return True, ""
        except Exception as e:
            return False, f"stop 失败: {type(e).__name__}: {e}"[:200]
    if action == "webhook":
        url = str(rule.get("url") or "")
        try:
            payload = json.dumps({"rule": {"id": rule.get("id"), "name": rule.get("name")},
                                  "event": data.get("event") or rule.get("event"),
                                  "data": data, "ts": time.time()}, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(url, data=payload, method="POST",
                                         headers={"Content-Type": "application/json", "X-CDP-Trigger": "1"})
            with _WEBHOOK_OPENER.open(req, timeout=5) as resp:
                code = getattr(resp, "status", 200)
            if 200 <= int(code) < 300:
                return True, ""
            return False, f"webhook 返回 HTTP {code}"
        except Exception as e:
            return False, f"webhook 失败: {type(e).__name__}: {e}"[:200]
    return False, f"未知动作: {action}"


def _run_matched(rule_id: str, data: dict, rule: dict | None = None) -> None:
    """锁外执行动作，再回写规则统计（并发安全：只改对应 id 的字段）。
    last_fired 已在 emit_event 锁内占用冷却名额时写回，这里不再改它。"""
    with _io_lock:
        try:
            rows = _read_rows_for_write("triggers.json")
        except HTTPException:
            return
        rule = next((r for r in rows if r.get("id") == rule_id), rule)
    if rule is None:
        return
    ok, err = _fire_action(rule, data)
    try:
        with _io_lock:
            rows = _read_rows_for_write("triggers.json")
            for r in rows:
                if r.get("id") == rule_id:
                    r["fire_count"] = int(r.get("fire_count") or 0) + 1
                    r["last_status"] = "ok" if ok else "error"
                    r["last_error"] = err
                    break
            _write_rows("triggers.json", rows)
    except Exception:
        pass
    try:
        _m().audit("trigger.fire" if ok else "trigger.fail",
                   sid=str(data.get("sid") or rule.get("sid") or ""),
                   detail=f"{rule.get('name', '')} [{rule.get('event')}→{rule.get('action')}]" + (f" {err}" if err else ""))
        record_history("trigger", name=str(rule.get("name") or ""), status="ok" if ok else "error",
                       ok_count=1 if ok else 0, fail_count=0 if ok else 1,
                       detail=f"{rule.get('event')} → {rule.get('action')}", error=err)
    except Exception:
        pass


def emit_event(event: str, data: dict | None = None, sync: bool = False) -> int:
    """把事件派发给匹配的启用规则，返回命中条数。永不向外抛异常。

    匹配与冷却名额占用在同一临界区完成：命中即把 last_fired 写为当前时间并落盘，
    后续并发事件会看到新的冷却起点，不再出现「首个动作还没回写就重复触发」。"""
    event = str(event or "")
    data = dict(data or {})
    data["event"] = event
    matched = []
    snapshots = []
    try:
        now = time.time()
        hay = json.dumps(data, ensure_ascii=False).lower()
        with _io_lock:
            rows = [r for r in _read_rows("triggers.json") if isinstance(r, dict)]
            if not rows:
                return 0
            for r in rows:
                if r.get("event") != event or not _clean_bool(r.get("enabled"), True):
                    continue
                msid = str(r.get("match_sid") or "")
                if msid and msid != str(data.get("sid") or ""):
                    continue
                mkw = str(r.get("match_keyword") or "").lower()
                if mkw and mkw not in hay:
                    continue
                try:
                    last = float(r.get("last_fired") or 0)
                    cd = int(r.get("cooldown_sec") or 0)
                except (TypeError, ValueError, OverflowError):
                    last, cd = 0.0, 0
                if cd > 0 and now - last < cd:
                    continue
                r["last_fired"] = now
                matched.append(str(r.get("id") or ""))
                snapshots.append(dict(r))
            if not matched:
                return 0
            _write_rows("triggers.json", rows)
        if sync:
            for rid, snap in zip(matched, snapshots):
                _run_matched(rid, data, snap)
        else:
            for rid, snap in zip(matched, snapshots):
                threading.Thread(target=_run_matched, args=(rid, data, snap), daemon=True,
                                 name=f"trigger-{rid}").start()
    except Exception as e:
        try:
            _m().log.debug("事件派发失败 %s: %s", event, e)
        except Exception:
            pass
        return 0
    return len(matched)


def trigger_test(tid: str, body: dict | None = None) -> dict:
    with _io_lock:
        rows = _read_rows_for_write("triggers.json")
        rule = next((r for r in rows if r.get("id") == tid), None)
    if rule is None:
        raise HTTPException(status_code=404, detail="触发器不存在")
    data = dict(body or {}) if isinstance(body, dict) else {}
    data.setdefault("event", rule.get("event"))
    data["test"] = True
    ok, err = _fire_action(rule, data)
    with _io_lock:
        rows = _read_rows_for_write("triggers.json")
        found = False
        for r in rows:
            if r.get("id") == tid:
                r["last_fired"] = time.time() if ok else r.get("last_fired", 0)
                r["fire_count"] = int(r.get("fire_count") or 0) + (1 if ok else 0)
                r["last_status"] = "ok" if ok else "error"
                r["last_error"] = err
                found = True
                break
        if found:
            _write_rows("triggers.json", rows)
    return {"ok": ok, "error": err}


# ---------------------------------------------------------------------------
# 组合动作模板（多步骤：eval / navigate / wait）
# ---------------------------------------------------------------------------

def _clean_steps(steps) -> list:
    if not isinstance(steps, list) or not steps:
        raise HTTPException(status_code=400, detail="steps 不能为空")
    if len(steps) > STEPS_MAX:
        raise HTTPException(status_code=400, detail=f"步骤最多 {STEPS_MAX} 个")
    out = []
    for i, s in enumerate(steps):
        if not isinstance(s, dict):
            raise HTTPException(status_code=400, detail=f"第 {i + 1} 步不是对象")
        stype = str(s.get("type") or "").strip().lower()
        if stype == "eval":
            expr = str(s.get("expression") or "")
            if not expr.strip():
                raise HTTPException(status_code=400, detail=f"第 {i + 1} 步 eval 缺少 expression")
            if len(expr) > 20000:
                raise HTTPException(status_code=400, detail=f"第 {i + 1} 步 expression 过长（≤20000 字符）")
            out.append({"type": "eval", "expression": expr})
        elif stype == "navigate":
            url = str(s.get("url") or "").strip()
            if not re.match(r"^https?://", url, re.I) or len(url) > 2000:
                raise HTTPException(status_code=400, detail=f"第 {i + 1} 步 navigate 需要 http/https 地址")
            out.append({"type": "navigate", "url": url})
        elif stype == "wait":
            try:
                ms = int(s.get("ms"))
            except (TypeError, ValueError, OverflowError):
                raise HTTPException(status_code=400, detail=f"第 {i + 1} 步 wait 需要整数毫秒")
            out.append({"type": "wait", "ms": max(0, min(60000, ms))})
        else:
            raise HTTPException(status_code=400, detail=f"第 {i + 1} 步类型只支持 eval / navigate / wait")
    return out


def list_action_templates() -> dict:
    with _io_lock:
        rows = [r for r in _read_rows("action_templates.json") if isinstance(r, dict)]
    return {"templates": rows, "step_types": ["eval", "navigate", "wait"], "max_steps": STEPS_MAX}


def save_action_template(body: dict) -> dict:
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="请求体必须是对象")
    steps = _clean_steps(body.get("steps"))
    with _io_lock:
        rows = _read_rows_for_write("action_templates.json")
        tid = str(body.get("id") or "")
        idx = next((i for i, x in enumerate(rows) if x.get("id") == tid), -1) if tid else -1
        item = {"id": rows[idx].get("id") if idx >= 0 else uuid.uuid4().hex[:16],
                "name": str(body.get("name") or "").strip()[:60] or "未命名动作",
                "steps": steps, "updated": time.time()}
        if idx >= 0:
            rows[idx] = item
        else:
            if len(rows) >= ACTIONS_MAX:
                raise HTTPException(status_code=400, detail=f"组合动作模板已达上限 {ACTIONS_MAX}")
            rows.append(item)
        _write_rows("action_templates.json", rows)
    _m().audit("action.template.save", detail=f"{item['name']} ({len(steps)} 步)")
    return {"ok": True, "item": item}


def delete_action_template(tid: str) -> dict:
    with _io_lock:
        rows = _read_rows_for_write("action_templates.json")
        keep = [r for r in rows if r.get("id") != tid]
        if len(keep) != len(rows):
            _write_rows("action_templates.json", keep)
    return {"ok": True, "removed": len(keep) != len(rows)}


def _clean_targets(targets) -> list:
    if not isinstance(targets, list):
        raise HTTPException(status_code=400, detail="targets 必须是数组")
    out = []
    for t in targets[:50]:
        if not isinstance(t, dict):
            continue
        sid = str(t.get("sid") or "").strip()
        tid = str(t.get("tid") or t.get("target_id") or "").strip()
        if sid and tid:
            out.append({"sid": sid[:64], "tid": tid[:64]})
    if not out:
        raise HTTPException(status_code=400, detail="targets 为空或缺少 sid/tid")
    return out


def run_action_steps(targets, steps) -> dict:
    """按目标顺序执行步骤，返回逐目标逐步骤结果。阻塞调用（路由侧放线程池）。"""
    targets = _clean_targets(targets)
    steps = _clean_steps(steps)
    started = time.monotonic()
    deadline = started + ACTION_BUDGET
    results = []
    ok_n = 0
    names = [s.get("type") for s in steps]
    for t in targets:
        sid, tid = t["sid"], t["tid"]
        step_out = []
        failed = ""
        for i, s in enumerate(steps):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                failed = "超出整体执行时限，未完成"
                step_out.append({"index": i, "type": s["type"], "ok": False, "error": failed})
                break
            try:
                if s["type"] == "wait":
                    want = min(60.0, s["ms"] / 1000.0)
                    # 等待不得超过剩余预算：被裁剪说明已用尽整体时限，按超时失败处理。
                    if remaining + 1e-3 < want:
                        time.sleep(max(0.0, remaining))
                        failed = "超出整体执行时限，未完成"
                        step_out.append({"index": i, "type": "wait", "ok": False, "error": failed})
                        break
                    time.sleep(want)
                    step_out.append({"index": i, "type": "wait", "ok": True, "ms": s["ms"]})
                elif s["type"] == "navigate":
                    _m().cdp_command(sid, tid, "Page.navigate", {"url": s["url"]})
                    step_out.append({"index": i, "type": "navigate", "ok": True})
                else:
                    r = _m().cdp_command(sid, tid, "Runtime.evaluate",
                                         {"expression": s["expression"], "returnByValue": True})
                    val = None
                    try:
                        val = ((r or {}).get("result") or {}).get("result", {}).get("value")
                    except Exception:
                        val = None
                    step_out.append({"index": i, "type": "eval", "ok": True, "value": val})
            except Exception as e:
                failed = f"第 {i + 1} 步失败: {type(e).__name__}: {e}"[:200]
                step_out.append({"index": i, "type": s["type"], "ok": False, "error": failed})
                break
        ok = not failed
        ok_n += 1 if ok else 0
        results.append({"sid": sid, "tid": tid, "ok": ok, "error": failed, "steps": step_out})
    duration = int((time.monotonic() - started) * 1000)
    record_history("action", name=" → ".join(str(x) for x in names)[:60], status="ok" if ok_n == len(results) else "partial",
                   ok_count=ok_n, fail_count=len(results) - ok_n, duration_ms=duration,
                   detail=f"{len(targets)} 个目标 × {len(steps)} 步")
    _m().audit("action.run", detail=f"{len(targets)} targets, {len(steps)} steps")
    return {"results": results, "ok": ok_n, "fail": len(results) - ok_n, "duration_ms": duration}


def run_action_template(body: dict) -> dict:
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="请求体必须是对象")
    steps = body.get("steps")
    tid = str(body.get("id") or "")
    if steps is None and tid:
        with _io_lock:
            rows = [r for r in _read_rows("action_templates.json") if isinstance(r, dict)]
        tpl = next((r for r in rows if r.get("id") == tid), None)
        if tpl is None:
            raise HTTPException(status_code=404, detail="组合动作模板不存在")
        steps = tpl.get("steps")
    return run_action_steps(body.get("targets"), steps)


# ---------------------------------------------------------------------------
# 片段库导入导出（分组字段由 store_core 保存）
# ---------------------------------------------------------------------------

def export_snippets() -> dict:
    rows = _m().store_load("snippets", [])
    items = []
    for x in rows if isinstance(rows, list) else []:
        if not isinstance(x, dict):
            continue
        items.append({"name": str(x.get("name") or "未命名")[:60],
                      "group": str(x.get("group") or "")[:30],
                      "code": str(x.get("code") or "")[:20000]})
    return {"format": "cdp-snippets", "version": 1, "exported": time.time(), "snippets": items}


def import_snippets(body: dict) -> dict:
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="请求体必须是对象")
    if body.get("format") not in (None, "", "cdp-snippets"):
        raise HTTPException(status_code=400, detail="不是片段库导出文件（format=cdp-snippets）")
    incoming = body.get("snippets")
    if not isinstance(incoming, list):
        raise HTTPException(status_code=400, detail="snippets 必须是数组")
    if len(incoming) > 200:
        raise HTTPException(status_code=400, detail="单次最多导入 200 条片段")
    with _io_lock:
        rows = _m().store_load("snippets", [])
        rows = rows if isinstance(rows, list) else []
        added = updated = skipped = 0
        for raw in incoming:
            if not isinstance(raw, dict):
                skipped += 1
                continue
            name = str(raw.get("name") or "").strip()[:60]
            code = str(raw.get("code") or "")[:20000]
            if not name or not code.strip():
                skipped += 1
                continue
            group = str(raw.get("group") or "").strip()[:30]
            idx = next((i for i, x in enumerate(rows)
                        if isinstance(x, dict) and x.get("name") == name and (x.get("group") or "") == group), -1)
            if idx >= 0:
                rows[idx] = {"id": rows[idx].get("id") or uuid.uuid4().hex, "name": name, "group": group, "code": code}
                updated += 1
            else:
                rows.append({"id": uuid.uuid4().hex, "name": name, "group": group, "code": code})
                added += 1
        if len(rows) > 500:
            raise HTTPException(status_code=400, detail="片段库总数将超过 500 条上限，请先清理")
        if not _m().store_save("snippets", rows):
            raise HTTPException(status_code=500, detail="数据目录不可写或磁盘已满，导入未保存")
    _m().audit("snippets.import", detail=f"新增 {added} / 更新 {updated} / 跳过 {skipped}")
    return {"ok": True, "added": added, "updated": updated, "skipped": skipped, "total": len(rows)}


# ---------------------------------------------------------------------------
# 路由
# ---------------------------------------------------------------------------

def register(app):
    @app.get("/api/triggers")
    async def api_triggers_get():
        return list_triggers()

    @app.post("/api/triggers")
    async def api_triggers_save(request: Request):
        body = await _m().parse_json_body(request)
        return save_trigger(body)

    @app.delete("/api/triggers/{tid}")
    async def api_triggers_del(tid: str):
        return delete_trigger(tid)

    @app.post("/api/triggers/{tid}/test")
    async def api_triggers_test(tid: str, request: Request):
        body = await _m().parse_json_body(request)
        from starlette.concurrency import run_in_threadpool
        return await run_in_threadpool(trigger_test, tid, body)

    @app.get("/api/action-templates")
    async def api_action_templates_get():
        return list_action_templates()

    @app.post("/api/action-templates")
    async def api_action_templates_save(request: Request):
        body = await _m().parse_json_body(request)
        return save_action_template(body)

    @app.delete("/api/action-templates/{tid}")
    async def api_action_templates_del(tid: str):
        return delete_action_template(tid)

    @app.post("/api/action-templates/run")
    async def api_action_templates_run(request: Request):
        body = await _m().parse_json_body(request)
        from starlette.concurrency import run_in_threadpool
        return await run_in_threadpool(run_action_template, body)

    @app.get("/api/exec-history")
    async def api_exec_history(kind: str = "", limit: int = 100, q: str = ""):
        return list_history(kind, limit, q)

    @app.delete("/api/exec-history")
    async def api_exec_history_clear(request: Request, kind: str = ""):
        # 清单 29：清空执行历史默认纳入高危二次审批。
        _m().require_approval(request, "exec_history.clear", "执行历史")
        return clear_history(kind)

    @app.get("/api/snippets/export")
    async def api_snippets_export():
        return export_snippets()

    @app.post("/api/snippets/import")
    async def api_snippets_import(request: Request):
        body = await _m().parse_json_body(request)
        return import_snippets(body)
