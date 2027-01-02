"""全局抓包（sniff）：常驻订阅所有实例的所有页面标签，汇总 Network 请求到一处。

设计要点
--------
* 与 `/quiet` 的单 tab 按需订阅不同：全局抓包在 import 期起一条守护协调线程，
  周期性枚举 INSTANCES 里 status=running 的实例，把 Network 事件规整成统一的
  请求记录，写入进程内环形缓冲。实例 / 标签的增减会被协调线程自动跟踪。
* 连接模型（省连接）：默认「共享模式」——每个实例只建 **一条浏览器级 CDP WS**，
  对每个 page 标签用 `Target.attachToTarget(flatten=true)` 拿到独立 sessionId，
  命令与事件都带 sessionId 区分。N 个标签只占 1 条连接（连接数从 O(总标签)
  降为 O(实例数)）。若浏览器不支持 browser 级连接 / flatten session，则按实例
  自动回退到「每标签一条 CDP WS」的旧模式（Subscription）。`SNIFF_SHARED_CDP=0`
  可全局关闭共享模式。两种模式都只启用 Network 域（低暴露）。
* 所有 CDP 访问统一走 main 的 `container_ip_for_sid`，兼容 Docker 与本地进程后端。
* 环形缓冲 + 每请求聚合：requestWillBeSent 建骨架，responseReceived / loadingFinished /
  loadingFailed 补齐状态、耗时、大小；按 requestId 去重（重定向同 id 更新）。
* REST API 提供多维查询 / 统计 / 过滤规则 / 清空 / 详情（Body 按需拉取），
  WS `/ws/sniff` 增量推送新记录 + 统计快照。前端按筛选条件展示。
* 过滤「不显示但计数」：过滤规则命中只影响 `rows` 是否返回该条，`stats` 仍按全量
  统计并给出 `filtered` 计数，前端可显示「已隐藏 N 条」。

对 main 的依赖走 `_m()`（deps 注入），保持测试 patch 生效。
"""

import os
import sys
import re
import json
import time
import threading
from functools import lru_cache
from collections import deque, OrderedDict
from concurrent.futures import ThreadPoolExecutor

from fastapi import HTTPException, Request, WebSocket, WebSocketDisconnect

if __package__:
    from .deps import get_deps, fallback_main
else:
    from deps import get_deps, fallback_main

REQUIRED_DEPS = (
    "log", "INSTANCES", "LOCK", "DATA_DIR", "container_ip_for_sid",
    "cdp_http", "_load_json", "_save_json", "STORE_FILES",
    "query_key_ok", "run_in_threadpool", "require_approval",
)


def _m():
    deps = get_deps(sys.modules[__name__])
    if deps is not None:
        return deps
    return fallback_main(__name__)


# ---------------------------------------------------------------------------
# 配置 / 常量
# ---------------------------------------------------------------------------
def _env_int(name, default, lo, hi):
    """读取整型环境变量并夹到 [lo, hi]；非法值回落默认，保证内存上限可控。"""
    try:
        val = int(str(os.environ.get(name, "") or default).strip())
    except Exception:
        val = default
    return max(lo, min(hi, val))


def _env_float(name, default, lo, hi):
    """读取浮点环境变量并夹到 [lo, hi]；非法值回落默认。"""
    try:
        val = float(str(os.environ.get(name, "") or default).strip())
    except Exception:
        val = float(default)
    return max(lo, min(hi, val))


# 内存极简默认值：常驻只保留最近 1000 条请求（原 3000），可用环境变量调回。
RING_MAX = _env_int("SNIFF_RING_MAX", 1000, 50, 20000)
RECONCILE_INTERVAL = 2.0     # 协调线程枚举实例/标签的间隔（秒）
ENUM_WORKERS = max(1, min(8, int(os.environ.get("SNIFF_ENUM_WORKERS", "8"))))
# 枚举专用短超时：失联实例不再占用 5 秒，避免单轮协调被拖慢（默认 2 秒）。
ENUM_TIMEOUT = _env_float("SNIFF_ENUM_TIMEOUT", 2.0, 0.5, 10.0)
# 连续失败达到阈值后进入指数退避（2s → 4s → … 上限 30s），成功一次即清零。
ENUM_BACKOFF_FAILS = _env_int("SNIFF_ENUM_BACKOFF_FAILS", 3, 1, 20)
ENUM_BACKOFF_BASE = _env_float("SNIFF_ENUM_BACKOFF_BASE", 2.0, 1.0, 60.0)
ENUM_BACKOFF_MAX = _env_float("SNIFF_ENUM_BACKOFF_MAX", 30.0, 2.0, 600.0)
PENDING_MAX = _env_int("SNIFF_PENDING_MAX", 2000, 100, 20000)   # 在途 requestId 表上限
BODY_CACHE_MAX = _env_int("SNIFF_BODY_CACHE_MAX", 100, 1, 2000)  # 响应体缓存条数
# 响应体缓存的总字节预算：只限条数时，100 条大响应可达数百 MB；
# 这里额外给总内存封顶，超出按 LRU 淘汰最久未用项。
BODY_CACHE_BYTES_MAX = _env_int("SNIFF_BODY_CACHE_BYTES", 8 * 1024 * 1024,
                                256 * 1024, 512 * 1024 * 1024)
# 单条请求/响应详情展示上限（字符）：超出截断并附标记。
BODY_MAX_CHARS = _env_int("SNIFF_BODY_MAX_CHARS", 128 * 1024, 1024, 4 * 1024 * 1024)
MAX_URL = 2048
MAX_HEADER = 4096
MAX_HEADERS_BYTES = 8 * 1024   # 单条记录请求头/响应头合计上限，防畸形头撑大记录
# HAR 1.2 导出：单次最多导出的条目数（环形缓冲默认上限 1000，可调高 RING_MAX）
HAR_MAX_ENTRIES = _env_int("SNIFF_HAR_MAX_ENTRIES", 2000, 50, 20000)
HAR_CREATOR = {"name": "CDP Browser Manager", "version": "1.0"}
# HAR 第二阶段：按需内联请求体/响应体（GET /api/sniff/har?bodies=1）。
# 四重上限：单条字符数、总字符预算、最多内联条数、总耗时，避免导出文件与内存失控。
HAR_BODY_MAX_CHARS = _env_int("SNIFF_HAR_BODY_MAX_CHARS", 256 * 1024, 1024, 4 * 1024 * 1024)
HAR_BODY_BUDGET = _env_int("SNIFF_HAR_BODY_BYTES", 16 * 1024 * 1024, 256 * 1024, 128 * 1024 * 1024)
HAR_BODY_MAX_ENTRIES = _env_int("SNIFF_HAR_BODY_MAX_ENTRIES", 300, 1, 5000)
HAR_BODY_TIME = _env_float("SNIFF_HAR_BODY_TIME", 10.0, 1.0, 120.0)
HAR_SKIP_BODY_TYPES = frozenset(("image", "font", "media", "websocket"))

# 敏感头（不区分大小写）：默认在对外输出（API / WS / 导出）时掩码为 ***。
SENSITIVE_HEADERS = (
    "authorization", "proxy-authorization", "cookie", "set-cookie",
    "x-api-key", "x-auth-token", "x-csrf-token",
)
MASKED_VALUE = "***"

# 资源类型（CDP Network.requestWillBeSent.type）
RESOURCE_TYPES = (
    "document", "stylesheet", "script", "image", "font", "xhr", "fetch",
    "websocket", "manifest", "media", "other",
)

# 过滤规则存储
_FILTER_FILE_KEY = "sniff_filters"


def _filter_path():
    from pathlib import Path
    sf = _m().STORE_FILES
    p = sf.get(_FILTER_FILE_KEY) if isinstance(sf, dict) else None
    if p:
        return p
    # 兜底：与 store_core 的数据目录一致
    root = getattr(_m(), "DATA_DIR", None)
    return (Path(root) / "sniff_filters.json") if root else Path("sniff_filters.json")


def _truthy(v) -> bool:
    """把查询串/JSON 里的布尔值统一解析：字符串 "0" / "false" 视为假（bool("0") 为真会误判）。"""
    if isinstance(v, bool):
        return v
    if v is None:
        return False
    if isinstance(v, (int, float)):
        return v != 0
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def default_filters() -> dict:
    """默认不隐藏任何请求，只给出结构。redact_headers 默认开启。"""
    return {
        "hide_types": [],          # 隐藏的资源类型，如 ["image","font"]
        "hide_status": [],         # 隐藏的状态码段：字符串 "4xx"/"5xx" 或具体 "404"
        "hide_keywords": [],       # URL 含任一关键字则隐藏（子串匹配，不区分大小写）
        "hide_regex": "",          # URL 正则（单条，置空关闭），编译失败自动忽略
        "only_keywords": [],       # 仅显示 URL 含这些关键字之一（全为空=不限制）
        "redact_headers": True,    # 敏感头（Authorization/Cookie 等）输出时掩码为 ***
    }


# ---------------------------------------------------------------------------
# 请求记录聚合：每条 record 是一个 dict
# ---------------------------------------------------------------------------
_RECORDS = deque(maxlen=RING_MAX)          # 最新的在队尾
_RECORD_LOCK = threading.RLock()
_SEQ = [0]                                   # 自增序号
_PENDING = OrderedDict()                     # (sid,tid,requestId) -> record 引用（在途）
_BODY_CACHE = OrderedDict()                  # seq -> {"request":..., "response":...}
# 第九轮：子目标（iframe / Worker）自动补挂与 WebSocket 帧有界缓冲
POST_DATA_MAX = _env_int("SNIFF_POST_DATA_MAX", 64 * 1024, 1024, 1024 * 1024)
WS_FRAMES_MAX = _env_int("SNIFF_WS_FRAMES_MAX", 2000, 100, 10000)
WS_PAYLOAD_MAX = _env_int("SNIFF_WS_PAYLOAD_MAX", 16 * 1024, 512, 256 * 1024)
AUTO_ATTACH = os.environ.get("SNIFF_AUTO_ATTACH", "").strip().lower() not in ("0", "false", "no")
MAX_CHILD_SESSIONS = _env_int("SNIFF_MAX_CHILD_SESSIONS", 8, 0, 32)
_WS_FRAMES = deque(maxlen=WS_FRAMES_MAX)     # 最新在队尾
_WS_FRAMES_LOCK = threading.RLock()
_WS_SEQ = [0]
_WS_CONN = OrderedDict()                     # (sid,tid,requestId) -> 连接元信息（有界 300）

# 协调线程状态：key=(sid,tid) -> Subscription（回退模式：每标签一条连接）
_SUBS = {}
_SUBS_LOCK = threading.RLock()
# 共享模式：key=sid -> BrowserLink（每实例一条浏览器级连接 + flatten sessions）
_LINKS = {}
_LINKS_LOCK = threading.RLock()
# mode per instance: sid -> "shared" | "fallback"
_MODES = {}
# 是否启用共享模式（SNIFF_SHARED_CDP=0 关闭，全走回退）
_SHARED_ENABLED = os.environ.get("SNIFF_SHARED_CDP", "").strip().lower() not in ("0", "false", "no")
# gen：启用代次，每次开关推进；并发的协调轮在注册新连接前校验它，禁用后不再建连。
_ENGINE = {"enabled": True, "started": False, "errors": 0, "last_reconcile": 0.0, "gen": 0}
# 枚举失败退避状态：sid -> {"fails": 连续失败次数, "next": 下次允许枚举的时间戳}
_ENUM_FAILS = {}
_ENUM_LOCK = threading.Lock()
_FILTERS = None
_FILTERS_LOCK = threading.RLock()

# WS 订阅者
_WS_CLIENTS = set()
_WS_LOCK = threading.Lock()


def _now_ms() -> int:
    return int(time.time() * 1000)


def _load_filters() -> dict:
    global _FILTERS
    with _FILTERS_LOCK:
        if _FILTERS is None:
            raw = _m()._load_json(_filter_path(), {})
            base = default_filters()
            if isinstance(raw, dict):
                for k, default in base.items():
                    if k not in raw:
                        continue
                    value = raw[k]
                    if isinstance(default, bool):
                        # 脱敏等开关只接受真正的 bool，避免磁盘脏数值 0 悄悄关闭脱敏
                        if isinstance(value, bool):
                            base[k] = value
                    elif isinstance(default, list):
                        if isinstance(value, list):
                            items = []
                            for item in value:
                                # 状态码规则允许数字（如 404），其余关键词只接受字符串
                                if isinstance(item, str):
                                    text = item.strip()[:500]
                                elif k == "hide_status" and type(item) is int:
                                    text = str(item)
                                else:
                                    continue
                                if text:
                                    items.append(text)
                                    if len(items) == 100:
                                        break
                            base[k] = items
                    elif isinstance(value, str):
                        base[k] = value
            _FILTERS = base
        return dict(_FILTERS)


def _save_filters(filters: dict) -> dict:
    global _FILTERS
    clean = default_filters()
    for k in ("hide_types", "hide_status", "hide_keywords", "only_keywords"):
        vals = filters.get(k, [])
        if isinstance(vals, list):
            clean[k] = [str(x).strip() for x in vals if str(x).strip()][:100]
    clean["hide_regex"] = str(filters.get("hide_regex", "") or "")[:500]
    # 脱敏开关：缺省（未提交该字段）保持默认开启；显式 false / 0 / "0" 才关闭。
    if "redact_headers" in filters:
        rv = filters.get("redact_headers")
        clean["redact_headers"] = not (rv is False or rv in (0, "0", "false", "False"))
    # 先落盘、成功后才更新内存：写盘失败时内存与磁盘保持一致，并把错误抛给调用方
    # （路由返回 500 + 前端提示），而不是内存生效、重启后规则又丢失。
    with _FILTERS_LOCK:
        _m()._save_json(_filter_path(), clean)
        _FILTERS = clean
    return dict(clean)


@lru_cache(maxsize=128)
def _compile_regex_cached(pattern: str):
    try:
        return re.compile(pattern, re.I)
    except Exception:
        return None


def _compile_regex(pattern: str):
    if not isinstance(pattern, str) or not pattern or len(pattern) > 500:
        return None
    return _compile_regex_cached(pattern)


def _parse_page_int(value, default: int) -> int:
    try:
        return int(value or default)
    except (TypeError, ValueError, OverflowError):
        return default


def _status_hidden(status: int, rules: list) -> bool:
    s = str(status)
    for r in rules:
        r = str(r).strip().lower()
        if not r:
            continue
        if r in ("4xx", "5xx", "3xx", "2xx", "1xx"):
            if s.startswith(r[0]) and len(s) == 3:
                return True
        elif r == s:
            return True
    return False


def _is_hidden(rec: dict, filters: dict, regex=None) -> bool:
    """判断某条记录是否被过滤规则隐藏（仅影响显示，不影响统计）。"""
    url = rec.get("url", "") or ""
    low = url.lower()
    if rec.get("type") in filters.get("hide_types", []):
        return True
    if _status_hidden(int(rec.get("status") or 0), filters.get("hide_status", [])):
        return True
    for kw in filters.get("hide_keywords", []):
        if kw and kw.lower() in low:
            return True
    if regex is None:
        regex = _compile_regex(filters.get("hide_regex", ""))
    if regex and regex.search(url):
        return True
    return False


def _passes_only(rec: dict, filters: dict) -> bool:
    only = filters.get("only_keywords", [])
    if not only:
        return True
    low = (rec.get("url", "") or "").lower()
    return any(k and k.lower() in low for k in only)


# ---------------------------------------------------------------------------
# 事件规整
# ---------------------------------------------------------------------------
def _type_of(params: dict) -> str:
    t = str(params.get("type") or "other").lower()
    return t if t in RESOURCE_TYPES else "other"


def _clip_headers(raw):
    """规整 headers 为受限字典：整条合计不超过 MAX_HEADERS_BYTES。"""
    hdrs = {}
    total = 0
    if not isinstance(raw, dict):
        return hdrs
    for k, v in raw.items():
        ks = str(k)[:128]
        vs = str(v)[:MAX_HEADER]
        if total + len(ks) + len(vs) > MAX_HEADERS_BYTES:
            break
        hdrs[ks] = vs
        total += len(ks) + len(vs)
    return hdrs


def _mask_headers(hdrs):
    """敏感头（Authorization / Cookie 等）值替换为 ***，返回新字典不修改原记录。"""
    if not isinstance(hdrs, dict):
        return {}
    out = {}
    for k, v in hdrs.items():
        key = str(k).strip().lower()
        out[k] = MASKED_VALUE if key in SENSITIVE_HEADERS else v
    return out


def _on_request(sid, tid, inst_label, tab_title, tab_url, params):
    req = params.get("request") or {}
    url = str(req.get("url") or "")[:MAX_URL]
    rid = str(params.get("requestId") or "")
    if not url or not rid:
        return None
    headers = _clip_headers(req.get("headers"))
    with _RECORD_LOCK:
        key = (sid, tid, rid)
        # 同一 requestId 再次 requestWillBeSent（典型：HTTP 重定向）复用原记录，
        # 避免产生一条 status 永远停在 0 的「幽灵请求」。更新为目标 URL 与最新元数据，
        # 使后续 responseReceived/loadingFinished 仍聚合到这唯一一条记录上。
        rec = _PENDING.get(key)
        if rec is not None:
            rec["url"] = url
            rec["method"] = str(req.get("method") or "GET")[:16]
            rec["type"] = _type_of(params)
            rec["req_headers"] = headers
            rec["from_cache"] = bool(params.get("fromDiskCache"))
            rec["wall_time"] = params.get("wallTime", "")
            _PENDING.move_to_end(key)
            return rec
        _SEQ[0] += 1
        rec = {
            "seq": _SEQ[0],
            "ts": _now_ms(),
            "sid": sid,
            "inst": inst_label,
            "mode": params.get("_mode", ""),
            "tid": tid,
            "tab_title": str(tab_title or "")[:300],
            "tab_url": str(tab_url or "")[:MAX_URL],
            "rid": rid,
            "method": str(req.get("method") or "GET")[:16],
            "url": url,
            "status": 0,
            "status_text": "",
            "type": _type_of(params),
            "mime": "",
            "size": 0,
            "duration_ms": 0,
            "req_headers": headers,
            "resp_headers": {},
            "failed": "",
            "from_cache": bool(params.get("fromDiskCache")),
            "wall_time": params.get("wallTime", ""),
            "origin": "page",
            "frame_url": "",
            "post_data": "",
            "timings": {},
        }
        pd = req.get("postData")
        if pd is not None:
            rec["post_data"] = str(pd)[:POST_DATA_MAX]
        try:
            if req.get("hasPostData") and not rec["post_data"]:
                # 大请求体 CDP 不在事件里内联，仅标记存在，由详情/重放按需获取
                rec["post_data_truncated"] = True
        except Exception:
            pass
        _RECORDS.append(rec)
        _PENDING[key] = rec
        while len(_PENDING) > PENDING_MAX:
            _PENDING.popitem(last=False)
    return rec


def _find_pending(sid, tid, params) -> dict | None:
    rid = str(params.get("requestId") or "")
    key = (sid, tid, rid)
    with _RECORD_LOCK:
        rec = _PENDING.get(key)
        return rec


def _compute_timings(timing) -> dict:
    """把 CDP response.timing 换算成毫秒分阶段耗时（非法/缺失返回空 dict）。"""
    if not isinstance(timing, dict):
        return {}
    try:
        def num(k, default=0.0):
            v = timing.get(k, default)
            return float(v) if isinstance(v, (int, float)) else default
        req_t = float(timing.get("requestTime", 0) or 0)
        dns_s, dns_e = num("dnsStart", -1), num("dnsEnd", -1)
        con_s, con_e = num("connectStart", -1), num("connectEnd", -1)
        ssl_s, ssl_e = num("sslStart", -1), num("sslEnd", -1)
        snd_s, snd_e = num("sendStart", -1), num("sendEnd", -1)
        recv_h = num("receiveHeadersEnd", 0)
        dns = max(0.0, dns_e - dns_s) if dns_s >= 0 and dns_e >= 0 else 0.0
        connect = max(0.0, con_e - con_s) if con_s >= 0 and con_e >= 0 else 0.0
        ssl = max(0.0, ssl_e - ssl_s) if ssl_s >= 0 and ssl_e >= 0 else 0.0
        send = max(0.0, snd_e - snd_s) if snd_s >= 0 and snd_e >= 0 else 0.0
        base = snd_e if snd_e >= 0 else (con_e if con_e >= 0 else 0.0)
        # 首字节（TTFB）以「响应头开始到达」为准；老数据没有该字段时退回 receiveHeadersEnd。
        recv_s = num("receiveHeadersStart", -1)
        ttfb_raw = recv_s if 0 < recv_s <= recv_h else recv_h
        wait = max(0.0, ttfb_raw - base) if ttfb_raw > 0 else 0.0
        total = max(recv_h, dns + connect + send + wait)
        def rd(v):
            return round(min(v, 3600000.0), 1)
        out = {"dns": rd(dns), "connect": rd(connect), "ssl": rd(ssl), "send": rd(send),
               "wait": rd(wait), "receive": 0.0, "ttfb": rd(ttfb_raw), "total": rd(total)}
        if req_t <= 0:
            out.pop("total", None)
        return out
    except Exception:
        return {}


def _on_response(sid, tid, params):
    resp = params.get("response") or {}
    key = (sid, tid, str(params.get("requestId") or ""))
    timings = _compute_timings(resp.get("timing"))
    with _RECORD_LOCK:
        rec = _PENDING.get(key)
        if rec is None:
            return None
        rec["status"] = int(resp.get("status") or 0)
        rec["status_text"] = str(resp.get("statusText") or "")[:80]
        rec["mime"] = str(resp.get("mimeType") or "")[:120]
        rec["type"] = _type_of(params) if params.get("type") else rec.get("type", "other")
        rec["size"] = int(resp.get("encodedDataLength") or 0)
        rec["resp_headers"] = _clip_headers(resp.get("headers"))
        rec["from_cache"] = bool(resp.get("fromDiskCache") or rec.get("from_cache"))
        if timings:
            rec["timings"] = timings
    return rec


def _on_finished(sid, tid, params):
    key = (sid, tid, str(params.get("requestId") or ""))
    with _RECORD_LOCK:
        rec = _PENDING.get(key)
        if rec is None:
            return None
        enc = params.get("encodedDataLength")
        if enc is not None:
            rec["size"] = int(enc) or rec.get("size", 0)
        rt = params.get("timestamp")
        if rt is not None and rec.get("_req_ts") is not None:
            rec["duration_ms"] = max(0, int((float(rt) - float(rec["_req_ts"])) * 1000))
        t = rec.get("timings")
        if isinstance(t, dict) and t:
            total = float(t.get("total") or rec.get("duration_ms") or 0)
            ttfb = float(t.get("ttfb") or 0)
            # 顺序：先用实测总耗时抬高 total，再以 total - ttfb 得出「接收」阶段，
            # 否则响应体接收耗时会被低估为 0（timings 只覆盖到首字节）。
            t["total"] = round(max(total, float(rec.get("duration_ms") or 0)), 1)
            t["receive"] = round(max(0.0, float(t["total"]) - ttfb), 1)
        _PENDING.pop((sid, tid, str(params.get("requestId") or "")), None)
    return rec


def _on_failed(sid, tid, params):
    key = (sid, tid, str(params.get("requestId") or ""))
    with _RECORD_LOCK:
        rec = _PENDING.get(key)
        if rec is None:
            return None
        rec["failed"] = str(params.get("errorText") or "error")[:200]
        _PENDING.pop(key, None)
    return rec


def _row_payload(rec: dict) -> dict:
    """对外记录 + 是否命中过滤规则（hidden）。实时推送据此与 rows 查询保持一致的
    「隐藏但计数」语义：hidden 的记录仍广播（前端计入统计），但默认不进列表。"""
    try:
        filters = _load_filters()
    except Exception:
        filters = None
    data = _public(rec, redact=bool(filters.get("redact_headers", True)) if filters else True)
    try:
        data["hidden"] = bool(_is_hidden(rec, filters or default_filters(),
                                          _compile_regex(filters.get("hide_regex", "") if filters else "")))
    except Exception:
        data["hidden"] = False
    return data


_WS_MASK_RE = re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]{6,}")
_WS_SECRET_RE = re.compile(r'(?i)("(?:password|passwd|token|secret|api_?key)"\s*:\s*")([^"]{2,})(")')


def _mask_ws_payload(text: str) -> str:
    """WebSocket 载荷脱敏：Bearers 与常见 JSON 密钥字段，避免帧详情泄漏令牌。"""
    try:
        text = _WS_MASK_RE.sub(r"\1 ***", text)
        text = _WS_SECRET_RE.sub(r"\1***\3", text)
    except Exception:
        pass
    return text


def _ws_public(frame: dict) -> dict:
    return dict(frame)


def _ws_append(sid, tid, rid, direction, payload, opcode="", error=""):
    text = str(payload if payload is not None else "")
    truncated = len(text) > WS_PAYLOAD_MAX
    # 先脱敏再截断：先截断会把落在边界上的密钥 JSON 字符串截成残片，
    # 脱敏正则因缺少闭合引号匹配不到，反而把密钥前缀泄漏出去。
    shown = _mask_ws_payload(text)[:WS_PAYLOAD_MAX]
    with _WS_FRAMES_LOCK:
        _WS_SEQ[0] += 1
        frame = {"seq": _WS_SEQ[0], "ts": _now_ms(), "sid": sid, "tid": tid, "rid": rid,
                 "dir": direction, "opcode": str(opcode or ""), "len": len(text),
                 "payload": shown, "truncated": truncated, "error": str(error or "")[:200]}
        _WS_FRAMES.append(frame)
    _broadcast("ws_frame", _ws_public(frame))
    return frame


def _ws_conn_put(sid, tid, rid, **kw):
    with _WS_FRAMES_LOCK:
        key = (sid, tid, rid)
        info = _WS_CONN.get(key) or {"sid": sid, "tid": tid, "rid": rid, "url": "", "status": 0,
                                     "opened_ms": _now_ms(), "closed": False, "frames": 0,
                                     "bytes": 0}
        info.update(kw)
        _WS_CONN[key] = info
        while len(_WS_CONN) > 300:
            _WS_CONN.popitem(last=False)
        if "closed" in kw:
            info["closed"] = bool(kw["closed"])


def ws_frames(q: dict | None = None) -> dict:
    """WebSocket 帧查询：按 sid/tid/dir/关键字过滤，最新在前分页。"""
    q = q or {}
    sid = str(q.get("sid") or "").strip()
    tid = str(q.get("tid") or "").strip()
    direction = str(q.get("dir") or "").strip()
    kw = str(q.get("q") or "").strip().lower()
    limit = min(max(_parse_page_int(q.get("limit"), 200), 1), 1000)
    offset = max(_parse_page_int(q.get("offset"), 0), 0)
    with _WS_FRAMES_LOCK:
        frames = list(_WS_FRAMES)
        conns = list(_WS_CONN.values())
    matched = []
    for f in reversed(frames):
        if sid and f.get("sid") != sid:
            continue
        if tid and f.get("tid") != tid:
            continue
        if direction and f.get("dir") != direction:
            continue
        if kw:
            hay = (str(f.get("payload") or "") + " " + str(f.get("rid") or "")).lower()
            if kw not in hay:
                continue
        matched.append(f)
    page = matched[offset:offset + limit]
    stats = {"total": len(frames), "matched": len(matched), "connections": len(conns),
             "sent": sum(1 for f in frames if f.get("dir") == "sent" and (not sid or f.get("sid") == sid)),
             "recv": sum(1 for f in frames if f.get("dir") == "recv" and (not sid or f.get("sid") == sid))}
    return {"frames": [_ws_public(f) for f in page], "total": len(frames),
            "matched": len(matched), "offset": offset, "limit": limit, "stats": stats,
            "connections": [dict(c) for c in conns[-50:]]}


def aggregate_errors(limit: int = 20) -> dict:
    """错误请求聚合：4xx/5xx 与 failed 按状态/原因归组，返回计数、代表样本与明细。"""
    limit = max(1, min(100, int(limit or 20)))
    filters = _load_filters()
    with _RECORD_LOCK:
        snapshot = list(_RECORDS)
    groups = {}
    total = 0
    for rec in snapshot:
        st = int(rec.get("status") or 0)
        failed = str(rec.get("failed") or "")
        if 400 <= st < 600:
            key = f"http:{st}"
            label = f"HTTP {st}"
        elif failed:
            key = "fail:" + failed[:40]
            label = failed[:80]
        else:
            continue
        total += 1
        g = groups.get(key)
        if not g:
            g = {"key": key, "label": label, "count": 0, "bytes": 0, "sample": None,
                 "methods": {}, "types": {}}
            groups[key] = g
        g["count"] += 1
        g["bytes"] += int(rec.get("size") or 0)
        g["methods"][rec.get("method", "GET")] = g["methods"].get(rec.get("method", "GET"), 0) + 1
        g["types"][rec.get("type", "other")] = g["types"].get(rec.get("type", "other"), 0) + 1
        if g["sample"] is None or int(rec.get("seq") or 0) > int(g["sample"].get("seq") or 0):
            g["sample"] = _public(rec, redact=bool(filters.get("redact_headers", True)))
    rows = sorted(groups.values(), key=lambda g: (-g["count"], -g["bytes"]))
    return {"total": total, "groups": rows[:limit]}


def aggregate_slow(threshold_ms: int = 1000, limit: int = 10) -> dict:
    """慢请求 Top N（按耗时降序，含分阶段 timings）。"""
    try:
        threshold_ms = max(1, int(threshold_ms))
    except (TypeError, ValueError):
        threshold_ms = 1000
    limit = max(1, min(100, int(limit or 10)))
    filters = _load_filters()
    with _RECORD_LOCK:
        snapshot = list(_RECORDS)
    slow = [r for r in snapshot if int(r.get("duration_ms") or 0) >= threshold_ms]
    slow.sort(key=lambda r: int(r.get("duration_ms") or 0), reverse=True)
    rows = [_public(r, redact=bool(filters.get("redact_headers", True))) for r in slow[:limit]]
    return {"threshold_ms": threshold_ms, "total": len(slow), "rows": rows}


def get_record(seq: int):
    """按 seq 取原始记录引用（内部使用，调用方勿写回）。"""
    with _RECORD_LOCK:
        for rec in reversed(_RECORDS):
            if int(rec.get("seq") or 0) == int(seq):
                return rec
    return None


def clear_ws() -> int:
    with _WS_FRAMES_LOCK:
        n = len(_WS_FRAMES)
        _WS_FRAMES.clear()
        _WS_CONN.clear()
    return n


def _apply_event(sid, tid, inst_label, tab_title, tab_url, method, params, origin="page", frame_url=""):
    """把一条 CDP Network 事件并入聚合记录。返回骨架记录（若有）。"""
    result = None
    if method == "Network.requestWillBeSent":
        rec = _on_request(sid, tid, inst_label, tab_title, tab_url, params)
        if rec is not None:
            if origin and origin != "page":
                rec["origin"] = origin
                if frame_url:
                    rec["frame_url"] = str(frame_url)[:MAX_URL]
            ts = params.get("timestamp")
            if ts is not None:
                with _RECORD_LOCK:
                    rec["_req_ts"] = float(ts)
            _broadcast("row", _row_payload(rec))
            result = rec
    elif method == "Network.responseReceived":
        rec = _on_response(sid, tid, params)
        if rec is not None:
            _broadcast("row_update", _row_payload(rec))
    elif method == "Network.loadingFinished":
        rec = _on_finished(sid, tid, params)
        if rec is not None:
            _broadcast("row_update", _row_payload(rec))
    elif method == "Network.loadingFailed":
        rec = _on_failed(sid, tid, params)
        if rec is not None:
            _broadcast("row_update", _row_payload(rec))
    elif method == "Network.webSocketCreated":
        rid = str(params.get("requestId") or "")
        if rid:
            _ws_conn_put(sid, tid, rid, url=str(params.get("url") or "")[:MAX_URL])
    elif method == "Network.webSocketHandshakeResponseReceived":
        rid = str(params.get("requestId") or "")
        resp = params.get("response") or {}
        if rid:
            _ws_conn_put(sid, tid, rid, status=int(resp.get("status") or 0))
    elif method == "Network.webSocketFrameSent":
        rid = str(params.get("requestId") or "")
        r = params.get("response") or {}
        _ws_append(sid, tid, rid, "sent", r.get("payloadData") or "", r.get("opcode"))
    elif method == "Network.webSocketFrameReceived":
        rid = str(params.get("requestId") or "")
        r = params.get("response") or {}
        _ws_append(sid, tid, rid, "recv", r.get("payloadData") or "", r.get("opcode"))
    elif method == "Network.webSocketFrameError":
        rid = str(params.get("requestId") or "")
        _ws_append(sid, tid, rid, "recv", "", "", params.get("errorMessage") or "frame error")
    elif method == "Network.webSocketClosed":
        rid = str(params.get("requestId") or "")
        if rid:
            _ws_conn_put(sid, tid, rid, closed=True)
    return result


def _custom_redact_record(d: dict) -> dict:
    """清单 36：在默认脱敏之后应用用户自定义脱敏规则（无规则时零成本返回）。"""
    try:
        if __package__:
            from . import security_core as _sec
        else:
            import security_core as _sec
        if not _sec.has_redact_rules():
            return d
        red = _sec.redact_text
    except Exception:
        return d

    def walk(v, depth):
        if isinstance(v, str):
            return red(v)
        if depth >= 2:
            return v
        if isinstance(v, dict):
            return {k: walk(x, depth + 1) for k, x in v.items()}
        if isinstance(v, list):
            return [walk(x, depth + 1) for x in v[:64]]
        return v

    try:
        return {k: walk(v, 0) for k, v in d.items()}
    except Exception:
        return d


def _public(rec: dict, redact=None) -> dict:
    """对外记录（去掉内部字段）。

    `redact` 为 None 时按当前过滤规则里的 redact_headers（默认开启）；
    开启时把 req_headers / resp_headers 中的敏感头值掩码为 ***（不改原记录），
    随后追加应用用户自定义脱敏规则（清单 36）。
    """
    d = {k: v for k, v in rec.items() if not k.startswith("_")}
    if redact is None:
        try:
            redact = bool(_load_filters().get("redact_headers", True))
        except Exception:
            redact = True
    if redact:
        if isinstance(d.get("req_headers"), dict):
            d["req_headers"] = _mask_headers(d["req_headers"])
        if isinstance(d.get("resp_headers"), dict):
            d["resp_headers"] = _mask_headers(d["resp_headers"])
        d = _custom_redact_record(d)
    return d


def security_snapshot(limit: int = 800) -> list:
    """清单 32：供泄漏扫描读取最近记录的原样浅拷贝（最新在前，不做脱敏）。"""
    try:
        n = max(1, min(2000, int(limit or 800)))
    except (TypeError, ValueError):
        n = 800
    with _RECORD_LOCK:
        sel = list(_RECORDS)[-n:]
    out = []
    for r in reversed(sel):
        if isinstance(r, dict):
            out.append({k: v for k, v in r.items() if not k.startswith("_")})
    return out


# ---------------------------------------------------------------------------
# 每个标签页的订阅（CDP WebSocket 帧泵）
# ---------------------------------------------------------------------------
class Subscription:
    def __init__(self, sid, tid, ip, inst_label, tab_title, tab_url):
        self.sid = sid
        self.tid = tid
        self.ip = ip
        self.inst_label = inst_label
        self.tab_title = tab_title
        self.tab_url = tab_url
        self.stop = threading.Event()
        self.ws = None
        self.thread = None
        self.alive = True
        self.send_lock = threading.Lock()   # websocket-client 多线程发送需加锁
        self.cmd_id = [100]                 # 命令 id 分配（正数，Network.enable 用 -1）
        self.pending = {}                # id -> threading.Event+result 容器
        self.pending_lock = threading.Lock()

    def command(self, method, params, timeout=5):
        """在同一 CDP 会话上发命令并等响应（getResponseBody 必须在 enable 的会话上）。"""
        if not self.ws or not self.alive:
            raise RuntimeError("订阅会话不可用")
        cid = None
        try:
            with self.send_lock:
                self.cmd_id[0] += 1
                cid = self.cmd_id[0]
                slot = {"event": threading.Event(), "msg": None}
                with self.pending_lock:
                    self.pending[cid] = slot
                self.ws.send(json.dumps({"id": cid, "method": method, "params": params or {}}))
            if not slot["event"].wait(timeout):
                raise TimeoutError("CDP 命令超时")
            msg = slot["msg"] or {}
            if "error" in msg:
                raise RuntimeError(str(msg["error"]))
            return msg.get("result", {})
        finally:
            if cid is not None:
                with self.pending_lock:
                    self.pending.pop(cid, None)


def _sub_command(sub, method, params, timeout=5):
    """给订阅会话发命令并等待响应（见 Subscription.command）。"""
    return sub.command(method, params, timeout)


def _sub_pump(sub: Subscription):
    import websocket as ws_client
    log = _m().log
    try:
        sub.ws = ws_client.create_connection(
            f"ws://{sub.ip}:9222/devtools/page/{sub.tid}",
            timeout=6, suppress_origin=True,
        )
        sub.ws.settimeout(1)
        sub.ws.send(json.dumps({"id": -1, "method": "Network.enable", "params": {}}))
        while not sub.stop.is_set():
            try:
                raw = sub.ws.recv()
            except Exception as e:
                msg = str(e).lower()
                if ("timed out" in msg) or ("timeout" in msg):
                    continue
                break
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            if not isinstance(msg, dict):
                continue
            # 命令响应：分发给等待中的 command()（getResponseBody 等）
            if "id" in msg and "method" not in msg:
                cid = msg.get("id")
                with sub.pending_lock:
                    slot = sub.pending.get(cid)
                if slot is not None:
                    slot["msg"] = msg
                    slot["event"].set()
                continue
            method = msg.get("method", "")
            if method.startswith("Network."):
                # 停订与重订交错时，旧泵的迟到事件不得重复采集
                with _SUBS_LOCK:
                    if _SUBS.get((sub.sid, sub.tid)) is not sub:
                        sub.stop.set()
                        break
                try:
                    _apply_event(sub.sid, sub.tid, sub.inst_label,
                                 sub.tab_title, sub.tab_url, method,
                                 msg.get("params") or {})
                except Exception as e:
                    log.debug("sniff event %s 处理失败: %s", method, e)
    except Exception as e:
        log.debug("sniff 订阅 %s/%s 失败: %s", sub.sid[:8], sub.tid[:8], e)
    finally:
        sub.alive = False
        with _SUBS_LOCK:
            # 断线退出的订阅必须摘除（仅当注册表仍指向自己）：否则协调轮看到
            # 「该标签已有订阅」而不再重建，这条标签的抓包就永久停摆了。
            if _SUBS.get((sub.sid, sub.tid)) is sub:
                _SUBS.pop((sub.sid, sub.tid), None)
        if not sub.stop.is_set():
            with _ENGINE_LOCK:
                _ENGINE["errors"] += 1
        try:
            if sub.ws:
                sub.ws.close()
        except Exception:
            pass


_ENGINE_LOCK = threading.RLock()


def _gen_ok(gen) -> bool:
    """启用代次校验：gen=None 表示不校验（兼容直接调用与单测）。"""
    if gen is None:
        return True
    with _ENGINE_LOCK:
        return bool(_ENGINE.get("enabled")) and int(_ENGINE.get("gen") or 0) == int(gen)


def _start_sub(sid, tid, ip, inst_label, tab_title, tab_url, gen=None):
    key = (sid, tid)
    with _SUBS_LOCK:
        if not _gen_ok(gen):
            return
        old = _SUBS.get(key)
        if old is not None and old.alive:
            return
        if old is not None:
            # 已断线但尚未摘除的旧订阅：让位给新订阅
            old.stop.set()
        sub = Subscription(sid, tid, ip, inst_label, tab_title, tab_url)
        _SUBS[key] = sub
    t = threading.Thread(target=_sub_pump, args=(sub,), daemon=True,
                         name=f"sniff-{sid[:6]}-{tid[:6]}")
    sub.thread = t
    t.start()


def _stop_sub(key):
    with _SUBS_LOCK:
        sub = _SUBS.pop(key, None)
    if sub:
        sub.stop.set()
        try:
            if sub.ws:
                sub.ws.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 共享连接：每实例一条 browser 级 CDP WS + flatten session（省连接）
# ---------------------------------------------------------------------------
class BrowserLink:
    """一个实例一条浏览器级 CDP WS，用 flatten session 承载该实例所有标签。

    连接地址取 `/json/version` 的 webSocketDebuggerUrl 路径（/devtools/browser/...），
    host 换成可达 IP。对每个 page 标签 `Target.attachToTarget(flatten=true)` 拿到
    sessionId，在该 session 上 `Network.enable`；事件按 sessionId 路由回标签。
    命令响应按 id 分发（与 session 无关）。
    """

    def __init__(self, sid, ip, label, ws_url):
        self.sid = sid
        self.ip = ip
        self.label = label
        self.ws_url = ws_url
        self.stop = threading.Event()
        self.ws = None
        self.thread = None
        self.alive = True
        self.send_lock = threading.Lock()
        self.cmd_id = [10000]                 # 与 per-tab 订阅的 id 空间隔开
        self.pending = {}                     # id -> {"event","msg"}
        self.pending_lock = threading.Lock()
        self.sessions = {}                    # tid -> sessionId
        self.tid_by_session = {}              # sessionId -> tid
        self.child_sessions = {}              # 子 sessionId -> {tid, origin, url, type}
        self.child_lock = threading.RLock()
        self.meta = {}                        # tid -> (title, url)
        self.meta_lock = threading.RLock()

    def command_local(self, method, params, session_id=None, timeout=5):
        """在本连接上发命令并等响应；session_id 非空则带上（flatten 路由）。"""
        if not self.ws or not self.alive:
            raise RuntimeError("共享订阅会话不可用")
        cid = None
        try:
            with self.send_lock:
                self.cmd_id[0] += 1
                cid = self.cmd_id[0]
                slot = {"event": threading.Event(), "msg": None}
                with self.pending_lock:
                    self.pending[cid] = slot
                msg = {"id": cid, "method": method, "params": params or {}}
                if session_id:
                    msg["sessionId"] = session_id
                # send 抛错也要走 finally 清掉 pending 项，否则 pending 表里留死条目
                self.ws.send(json.dumps(msg))
            if not slot["event"].wait(timeout):
                raise TimeoutError("CDP 命令超时")
            resp = slot["msg"] or {}
            if "error" in resp:
                raise RuntimeError(str(resp["error"]))
            return resp.get("result", {})
        finally:
            if cid is not None:
                with self.pending_lock:
                    self.pending.pop(cid, None)

    def command(self, tid, method, params, timeout=5):
        """在指定标签的 session 上发命令（供 get_body 复用同一会话取响应体）。"""
        with self.meta_lock:
            sess = self.sessions.get(tid)
        if not sess:
            raise RuntimeError("标签 session 不存在")
        return self.command_local(method, params, session_id=sess, timeout=timeout)

    def attach(self, tid, title, url):
        with self.meta_lock:
            if tid in self.sessions:
                self.meta[tid] = (title, url)
                return
        res = self.command_local("Target.attachToTarget", {"targetId": tid, "flatten": True})
        sess = str(res.get("sessionId") or "")
        if not sess:
            raise RuntimeError("attachToTarget 未返回 sessionId")
        self.command_local("Network.enable", {}, session_id=sess)
        with self.meta_lock:
            self.sessions[tid] = sess
            self.tid_by_session[sess] = tid
            self.meta[tid] = (title, url)
        # 第九轮：对页 session 启用自动补挂，覆盖同源/OOPIF iframe 与 Worker 流量
        self._enable_auto_attach(sess)

    def _enable_auto_attach(self, sess):
        if not AUTO_ATTACH or MAX_CHILD_SESSIONS <= 0:
            return
        try:
            self.command_local(
                "Target.setAutoAttach",
                {"autoAttach": True, "waitForDebuggerOnStart": False, "flatten": True},
                session_id=sess, timeout=2,
            )
        except Exception:
            # 旧内核不支持 autoAttach 时静默退回仅 page 级抓包
            pass

    def _send_fire_and_forget(self, method, params, session_id):
        """不等待响应的发送（在 pump 线程内启用子 session 用，避免自锁）。"""
        if not self.ws or not self.alive:
            return
        with self.send_lock:
            self.cmd_id[0] += 1
            msg = {"id": self.cmd_id[0], "method": method, "params": params or {}}
            if session_id:
                msg["sessionId"] = session_id
            try:
                self.ws.send(json.dumps(msg))
            except Exception:
                pass

    def handle_message(self, m: dict) -> bool:
        """处理一条浏览器级 CDP 消息；返回是否被消费（可脱离网络单测）。"""
        if not isinstance(m, dict):
            return False
        if "id" in m and "method" not in m:
            cid = m.get("id")
            with self.pending_lock:
                slot = self.pending.get(cid)
            if slot is not None:
                slot["msg"] = m
                slot["event"].set()
            return True
        method = str(m.get("method") or "")
        params = m.get("params") or {}
        sess = str(m.get("sessionId") or "")
        if method == "Target.attachedToTarget":
            info = params.get("targetInfo") or {}
            child = str(params.get("sessionId") or "")
            ttype = str(info.get("type") or "")
            if not child or ttype not in ("iframe", "worker", "shared_worker", "service_worker"):
                return True
            with self.meta_lock:
                parent_tid = self.tid_by_session.get(sess)
            if not parent_tid:
                with self.child_lock:
                    parent = self.child_sessions.get(sess)
                parent_tid = parent.get("tid") if parent else None
            if not parent_tid:
                return True
            with self.child_lock:
                if child in self.child_sessions:
                    return True
                if len(self.child_sessions) >= MAX_CHILD_SESSIONS:
                    return True
                origin = "worker" if "worker" in ttype else "iframe"
                self.child_sessions[child] = {
                    "tid": parent_tid, "origin": origin,
                    "url": str(info.get("url") or "")[:MAX_URL], "type": ttype,
                }
            self._send_fire_and_forget("Network.enable", {}, child)
            return True
        if method == "Target.detachedFromTarget":
            child = str(params.get("sessionId") or "")
            with self.child_lock:
                self.child_sessions.pop(child, None)
            return True
        if not method.startswith("Network."):
            return False
        with self.child_lock:
            cinfo = self.child_sessions.get(sess)
        with self.meta_lock:
            tid = self.tid_by_session.get(sess)
            title, url = self.meta.get(tid, ("", "")) if tid else ("", "")
            if not tid and cinfo:
                tid = cinfo.get("tid")
                title, url = self.meta.get(tid, ("", ""))
        if not tid:
            return False
        origin = cinfo.get("origin") if cinfo else "page"
        frame_url = cinfo.get("url", "") if cinfo else ""
        _apply_event(self.sid, tid, self.label, title, url, method, params,
                     origin=origin or "page", frame_url=frame_url)
        return True

    def detach(self, tid):
        with self.meta_lock:
            sess = self.sessions.pop(tid, None)
            if sess:
                self.tid_by_session.pop(sess, None)
            self.meta.pop(tid, None)
        if sess:
            try:
                self.command_local("Target.detachFromTarget", {"sessionId": sess})
            except Exception:
                pass

    def update_meta(self, tid, title, url):
        with self.meta_lock:
            if tid in self.sessions:
                self.meta[tid] = (title, url)

    def pump(self):
        import websocket as ws_client
        log = _m().log
        try:
            self.ws = ws_client.create_connection(
                self.ws_url, timeout=6, suppress_origin=True)
            self.ws.settimeout(1)
            while not self.stop.is_set():
                try:
                    raw = self.ws.recv()
                except Exception as e:
                    msg = str(e).lower()
                    if ("timed out" in msg) or ("timeout" in msg):
                        continue
                    break
                try:
                    m = json.loads(raw)
                except Exception:
                    continue
                if not isinstance(m, dict):
                    continue
                try:
                    self.handle_message(m)
                except Exception as e:
                    log.debug("sniff link event %s 处理失败: %s", m.get("method", ""), e)
        except Exception as e:
            log.debug("sniff 共享连接 %s 失败: %s", self.sid[:8], e)
            with _ENGINE_LOCK:
                _ENGINE["errors"] += 1
        finally:
            self.alive = False
            try:
                if self.ws:
                    self.ws.close()
            except Exception:
                pass


def _browser_ws_url(sid, ip):
    """从 /json/version 取 browser WS 路径，host 换成可达 IP。失败抛异常。"""
    ver = _m().cdp_http(sid, "/json/version")
    wsurl = str(ver.get("webSocketDebuggerUrl") or "") if isinstance(ver, dict) else ""
    if not wsurl:
        raise RuntimeError("CDP 未提供 webSocketDebuggerUrl")
    try:
        from urllib.parse import urlparse
        p = urlparse(wsurl)
        path = p.path or "/devtools/browser/"
    except Exception:
        path = "/devtools/browser/"
    return f"ws://{ip}:9222{path}"


def _stop_link(sid, expected=None):
    """停止指定共享连接；expected 用于避免并发协调时误停胜出的新连接。"""
    with _LINKS_LOCK:
        if expected is None:
            link = _LINKS.pop(sid, None)
            _MODES.pop(sid, None)   # 模式与连接一起原子清除，避免残留 "shared"
        elif _LINKS.get(sid) is expected:
            link = _LINKS.pop(sid)
            _MODES.pop(sid, None)
        else:
            link = None
    if link:
        link.stop.set()
        try:
            if link.ws:
                link.ws.close()
        except Exception:
            pass


def _send_command(sid, tid, method, params, timeout=5):
    """统一命令通道：共享模式走 BrowserLink.session，回退模式走 Subscription。"""
    if _MODES.get(sid) == "shared":
        link = _LINKS.get(sid)
        if link and link.alive:
            return link.command(tid, method, params, timeout)
        raise RuntimeError("共享抓包会话已断开")
    sub = _SUBS.get((sid, tid))
    if sub and sub.alive:
        return sub.command(method, params, timeout)
    raise RuntimeError("抓包会话不可用")


def _inst_label(sid, item) -> str:
    """实例显示名：优先 instance_meta 的 name，其次 profile_name / 容器名 / sid。"""
    try:
        sf = _m().STORE_FILES
        path = sf.get("instance_meta") if isinstance(sf, dict) else None
        if path:
            meta = _m()._load_json(path, {}) or {}
            ent = meta.get(sid) if isinstance(meta, dict) else None
            if isinstance(ent, dict) and str(ent.get("name") or "").strip():
                return str(ent["name"]).strip()
    except Exception:
        pass
    return str(item.get("profile_name") or item.get("container_name") or sid[:8])[:120]


def _reconcile_shared(sid, ip, label, tabs, gen=None):
    """协调单个实例的共享连接（每实例 1 条 CDP WS）。成功返回 True，失败返回 False。"""
    log = _m().log
    if not _gen_ok(gen):
        return False
    with _LINKS_LOCK:
        link = _LINKS.get(sid)
    if link is not None and link.alive:
        # 增量：detach 消失的、attach 新增的、更新 title/url
        wanted_ids = set(tabs)
        with link.meta_lock:
            existing_ids = set(link.sessions)
        for tid in existing_ids - wanted_ids:
            link.detach(tid)
        for tid, (title, url) in tabs.items():
            if tid not in existing_ids:
                try:
                    link.attach(tid, title, url)
                    log.debug("sniff 共享连接附加标签 %s/%s", sid[:8], tid[:8])
                except Exception as e:
                    log.debug("sniff 共享连接 attach 失败 %s/%s: %s", sid[:8], tid[:8], e)
            else:
                link.update_meta(tid, title, url)
        with _LINKS_LOCK:
            # 协调期间可能刚被禁用/替换：连接已不在或代次不符时不得回填模式
            if _LINKS.get(sid) is not link or not _gen_ok(gen):
                return False
            _MODES[sid] = "shared"
        return True

    # 需要新建共享连接：先尝试建，失败则回退该实例到 per-tab
    new_link = None
    try:
        ws_url = _browser_ws_url(sid, ip)
        link = new_link = BrowserLink(sid, ip, label, ws_url)
        with _LINKS_LOCK:
            if not _gen_ok(gen):
                # 禁用已发生：不登记新连接（也不碰别人可能新建的连接）
                new_link = None
                raise RuntimeError("抓包已被禁用")
            _LINKS[sid] = link
        t = threading.Thread(target=link.pump, daemon=True,
                             name=f"sniff-link-{sid[:6]}")
        link.thread = t
        t.start()
        # 等连接建立（最多 ~6s），再 attach 标签
        deadline = time.time() + 6
        while time.time() < deadline and not link.ws and link.alive:
            time.sleep(0.05)
        if not link.alive or not link.ws:
            raise RuntimeError("共享连接未能建立")
        for tid, (title, url) in tabs.items():
            link.attach(tid, title, url)
        with _LINKS_LOCK:
            if _LINKS.get(sid) is not link or not _gen_ok(gen):
                raise RuntimeError("抓包已被禁用")
            _MODES[sid] = "shared"
        log.debug("sniff 实例 %s 使用共享连接（%d 标签，1 条 CDP WS）", sid[:8], len(tabs))
        return True
    except Exception as e:
        log.debug("sniff 实例 %s 共享连接失败，回退每标签连接: %s", sid[:8], e)
        if new_link is not None:
            new_link.stop.set()
            _stop_link(sid, expected=new_link)
        return False


def _enum_http(sid, path):
    """调用 main.cdp_http 枚举端点，尽量传短超时；兼容不接受 timeout 的旧桩函数。"""
    fn = _m().cdp_http
    try:
        return fn(sid, path, timeout=ENUM_TIMEOUT)
    except TypeError:
        return fn(sid, path)


def _enumerate_targets(sid, item, log=None):
    """枚举单个实例的 page 标签；失败返回 None（调用方应保留该实例现有订阅）。"""
    log = log or _m().log
    try:
        targets = _enum_http(sid, "/json/list")
        if not isinstance(targets, list):
            return None
        ip = _m().container_ip_for_sid(sid, item)
        if not ip:
            return None
        label = _inst_label(sid, item)
        tabs = {}
        for t in targets:
            if not isinstance(t, dict) or t.get("type") != "page":
                continue
            tid = str(t.get("id") or "")
            if not tid:
                continue
            tabs[tid] = (str(t.get("title") or ""),
                         str(t.get("url") or "")[:MAX_URL])
        return (ip, label, tabs)
    except Exception as e:
        log.debug("sniff 枚举实例 %s 失败（保留现有订阅）: %s", str(sid)[:8], e)
        return None


def _reconcile_once(items=None, log=None, gen=None):
    """执行一次实例/标签协调，供协调线程与单测复用。

    gen 为协调轮开始时捕获的启用代次；传 None 时不校验（兼容直接调用与单测）。
    """
    log = log or _m().log
    if gen is not None and not _gen_ok(gen):
        return
    if items is None:
        with _m().LOCK:
            items = {sid: dict(it) for sid, it in _m().INSTANCES.items()
                     if it.get("status") == "running"}
    # 并发枚举：避免单个失联实例的 CDP 超时串行阻塞所有其它实例。
    # 连续失败达到阈值的实例进入指数退避：本轮跳过枚举、保留其现有订阅，不再累加 errors。
    now = time.time()
    due = {}
    skipped_sids = set()
    with _ENUM_LOCK:
        for sid in list(_ENUM_FAILS):
            if sid not in items:
                _ENUM_FAILS.pop(sid, None)
        for sid, item in items.items():
            st = _ENUM_FAILS.get(sid)
            if st and st.get("fails", 0) >= ENUM_BACKOFF_FAILS and now < st.get("next", 0):
                skipped_sids.add(sid)
            else:
                due[sid] = item
    per_sid = {}
    if due:
        with ThreadPoolExecutor(max_workers=min(ENUM_WORKERS, len(due))) as pool:
            futs = {pool.submit(_enumerate_targets, sid, item, log): sid
                    for sid, item in due.items()}
            for fut, sid in futs.items():
                try:
                    val = fut.result()
                except Exception:
                    val = None
                if val is not None:
                    per_sid[sid] = val
    failed_sids = set(due) - set(per_sid)
    if failed_sids:
        with _ENUM_LOCK:
            for sid in failed_sids:
                st = _ENUM_FAILS.get(sid) or {"fails": 0, "next": 0.0}
                st["fails"] = int(st.get("fails", 0)) + 1
                if st["fails"] >= ENUM_BACKOFF_FAILS:
                    exp = st["fails"] - ENUM_BACKOFF_FAILS  # 0,1,2...
                    delay = min(ENUM_BACKOFF_MAX, ENUM_BACKOFF_BASE * (2 ** min(exp, 10)))
                    st["next"] = now + delay
                    log.debug("sniff 枚举退避 %s：连续失败 %d 次，%ss 后再试",
                              str(sid)[:8], st["fails"], round(delay, 2))
                _ENUM_FAILS[sid] = st
        with _ENGINE_LOCK:
            _ENGINE["errors"] += len(failed_sids)
    if per_sid:
        with _ENUM_LOCK:
            for sid in per_sid:
                _ENUM_FAILS.pop(sid, None)

    # 只停止「已不在 running」实例的共享连接；枚举瞬时失败时保留现有连接
    with _LINKS_LOCK:
        for stale_sid in set(_LINKS) - set(items):
            _stop_link(stale_sid)
            _MODES.pop(stale_sid, None)

    wanted_subs = {}  # (sid, tid) -> (ip, label, title, url)
    for sid, (ip, label, tabs) in per_sid.items():
        if gen is not None and not _gen_ok(gen):
            return  # 本轮协调期间被禁用/重启：不再新建任何连接
        if not tabs:
            # 实例仍运行但已无任何可抓页面：收掉共享连接（连同模式一起清除）
            _stop_link(sid)
            continue
        shared_ok = False
        if _SHARED_ENABLED:
            shared_ok = _reconcile_shared(sid, ip, label, tabs, gen)
        if shared_ok:
            continue
        # 回退：该实例按每标签一条连接
        for tid, (title, url) in tabs.items():
            wanted_subs[(sid, tid)] = (ip, label, title, url)

    with _SUBS_LOCK:
        existing = set(_SUBS.keys())
    # 枚举失败 / 处于退避跳过状态的实例保留其回退订阅，避免一次超时导致整实例丢包
    keep_sids = failed_sids | skipped_sids
    keep_failed = {(sid, tid) for (sid, tid) in existing if sid in keep_sids}
    for key in existing - set(wanted_subs.keys()) - keep_failed:
        _stop_sub(key)
    for key, (ip, label, title, url) in wanted_subs.items():
        if key not in existing:
            _start_sub(key[0], key[1], ip, label, title, url, gen)
            log.debug("sniff 回退订阅新标签 %s/%s", key[0][:8], key[1][:8])
    with _ENGINE_LOCK:
        _ENGINE["last_reconcile"] = time.time()


def _reconcile_loop():
    """协调线程：周期性枚举实例/标签，增删订阅（共享优先，失败回退 per-tab）。"""
    log = _m().log
    while True:
        try:
            with _ENGINE_LOCK:
                enabled = bool(_ENGINE.get("enabled"))
                gen = int(_ENGINE.get("gen") or 0)
            if enabled:
                _reconcile_once(log=log, gen=gen)
        except Exception as e:
            log.debug("sniff reconcile 异常: %s", e)
        time.sleep(RECONCILE_INTERVAL)


# ---------------------------------------------------------------------------
# 查询 / 统计
# ---------------------------------------------------------------------------
def query_rows(q: dict) -> dict:
    """按多维条件查询，返回 {total, filtered, returned, rows, stats}。

    `filtered` = 被「过滤规则」隐藏的条数（仍计入 total/stats）。
    """
    filters = _load_filters()
    regex = _compile_regex(filters.get("hide_regex", ""))
    sid = str(q.get("sid") or "").strip()
    tid = str(q.get("tid") or "").strip()
    kw = str(q.get("q") or "").strip().lower()
    rtype = str(q.get("type") or "").strip()
    status = str(q.get("status") or "").strip()
    method = str(q.get("method") or "").strip().upper()
    origin = str(q.get("origin") or "").strip()
    sort_key = str(q.get("sort") or "").strip().lower()
    try:
        min_ms = max(0, int(q.get("min_ms") or 0))
    except (TypeError, ValueError):
        min_ms = 0
    include_hidden = _truthy(q.get("include_hidden"))
    limit = min(max(_parse_page_int(q.get("limit"), 200), 1), 1000)
    offset = max(_parse_page_int(q.get("offset"), 0), 0)

    with _RECORD_LOCK:
        snapshot = list(_RECORDS)

    stats = {
        "total": len(snapshot),
        "by_type": {},
        "by_status": {},
        "by_instance": {},
        "by_method": {},
        "filtered": 0,
        "shown": 0,
    }
    matched = []
    for rec in snapshot:
        # 全量统计（不受过滤规则影响）
        t = rec.get("type", "other")
        st = str(rec.get("status") or 0)
        ins = rec.get("inst", "")
        mt = rec.get("method", "GET")
        stats["by_type"][t] = stats["by_type"].get(t, 0) + 1
        stats["by_status"][st] = stats["by_status"].get(st, 0) + 1
        stats["by_instance"][ins] = stats["by_instance"].get(ins, 0) + 1
        stats["by_method"][mt] = stats["by_method"].get(mt, 0) + 1

        hidden = _is_hidden(rec, filters, regex)
        if hidden:
            stats["filtered"] += 1

        # 用户筛选条件
        if sid and rec.get("sid") != sid:
            continue
        if tid and rec.get("tid") != tid:
            continue
        if rtype and rec.get("type") != rtype:
            continue
        if method and rec.get("method", "").upper() != method:
            continue
        if origin and str(rec.get("origin") or "page") != origin:
            continue
        if min_ms and int(rec.get("duration_ms") or 0) < min_ms:
            continue
        if status:
            st_num = int(rec.get("status") or 0)
            if not _status_hidden(st_num, [status]) and str(st_num) != status:
                continue
        if kw:
            hay = (rec.get("url", "") + " " + rec.get("tab_title", "")).lower()
            if kw not in hay:
                continue
        # 过滤规则：默认隐藏条目的前提下，只显示关键字（only_keywords）仍生效
        if hidden and not include_hidden:
            continue
        if not _passes_only(rec, filters):
            continue
        stats["shown"] += 1
        matched.append(rec)

    total_matched = len(matched)
    if sort_key in ("duration", "duration_ms"):
        matched.sort(key=lambda r: int(r.get("duration_ms") or 0), reverse=True)
    elif sort_key == "size":
        matched.sort(key=lambda r: int(r.get("size") or 0), reverse=True)
    elif sort_key == "seq":
        matched.sort(key=lambda r: int(r.get("seq") or 0), reverse=True)
    redact = bool(filters.get("redact_headers", True))
    page = [_public(r, redact=redact) for r in matched[offset:offset + limit]]
    return {
        "total": stats["total"],
        "matched": total_matched,
        "returned": len(page),
        "offset": offset,
        "limit": limit,
        "filtered": stats["filtered"],
        "rows": page,
        "stats": stats,
        "filters": filters,
    }


def _iso_utc(ms) -> str:
    """毫秒时间戳 → ISO 8601 UTC 字符串（带毫秒）。"""
    from datetime import datetime, timezone
    try:
        dt = datetime.fromtimestamp(float(ms) / 1000.0, tz=timezone.utc)
    except Exception:
        dt = datetime.now(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + ("%03d" % (dt.microsecond // 1000)) + "Z"


def _har_headers(hdrs) -> list:
    if not isinstance(hdrs, dict):
        return []
    return [{"name": str(k), "value": str(v)} for k, v in hdrs.items()]


def _har_query_string(url: str) -> list:
    from urllib.parse import urlsplit, parse_qsl
    try:
        q = urlsplit(url).query
        if not q:
            return []
        return [{"name": k, "value": v} for k, v in parse_qsl(q, keep_blank_values=True)]
    except Exception:
        return []


def _header_value(hdrs, name: str) -> str:
    """大小写不敏感地取请求/响应头里的某个值，取不到返回空串。"""
    if not isinstance(hdrs, dict):
        return ""
    want = str(name).lower()
    for k, v in hdrs.items():
        if str(k).lower() == want:
            return str(v)
    return ""


def _har_skip_body(rec) -> str:
    """判断是否跳过内联响应体：失败请求或明显二进制资源，返回原因（空串=可内联）。"""
    if rec.get("failed"):
        return "failed"
    if str(rec.get("type") or "").lower() in HAR_SKIP_BODY_TYPES:
        return "binary"
    mime = str(rec.get("mime") or "").lower()
    if "/" in mime and mime.split("/", 1)[0] in ("image", "audio", "video", "font"):
        return "binary"
    return ""


def _har_mime_text(mime: str) -> bool:
    """按 MIME 粗判是否文本类（base64Encoded 的响应体据此决定是否解码内联）。"""
    m = str(mime or "").lower()
    if not m:
        return False
    if m.startswith(("text/", "application/json", "application/javascript",
                     "application/xml", "application/xhtml",
                     "application/x-www-form-urlencoded")):
        return True
    if m.endswith(("+json", "+xml")):
        return True
    return "javascript" in m or "ecmascript" in m


def _decode_har_body(res, mime) -> tuple:
    """规整 CDP getResponseBody / getRequestPostData 返回为 (text, usable)。

    base64Encoded 为真时：能严格按 UTF-8 解码为文本的才内联（或 MIME 明确文本时容错解码）；
    其余二进制（图片/字体/压缩包等）返回 ("", False)，由调用方标记 skipped-binary。
    """
    if not isinstance(res, dict):
        return "", False
    inner = res.get("result") if isinstance(res.get("result"), dict) else res
    text = inner.get("body")
    if text is None:
        text = inner.get("postData")
    if text is None:
        return "", True
    text = str(text)
    if not inner.get("base64Encoded"):
        return text, True
    import base64
    try:
        raw = base64.b64decode(text)
    except Exception:
        return "", False
    try:
        return raw.decode("utf-8"), True
    except UnicodeDecodeError:
        if _har_mime_text(mime):
            return raw.decode("utf-8", "replace"), True
        return "", False


def _clip_har_text(text: str, max_chars: int) -> tuple:
    """按字符上限截断，返回 (text, 是否被截断)。"""
    if max_chars <= 0:
        return "", bool(text)
    if len(text) > max_chars:
        return text[:max_chars], True
    return text, False


_BODY_TRUNC_MARK = "\n…[已截断，原始 "


def _har_fetch_body(rec, timeout=5.0) -> tuple:
    """经原 CDP 会话取响应体，返回 (text, note)。

    note: "" 成功；"unavailable" 取不到；"binary" 二进制跳过；
    "cached_truncated" 复用详情缓存且缓存中已被截断。
    优先复用 /api/sniff/body 写入的 _BODY_CACHE，避免同一请求重复发 CDP 命令。
    """
    seq = rec.get("seq")
    cached = None
    with _BODY_CACHE_LOCK:
        if seq is not None and seq in _BODY_CACHE:
            cached = _BODY_CACHE[seq]
            _BODY_CACHE.move_to_end(seq)
    if cached is not None:
        txt = str(cached.get("response") or "")
        if txt.startswith("<binary"):
            return "", "binary"
        if _BODY_TRUNC_MARK in txt:
            return txt.split(_BODY_TRUNC_MARK, 1)[0], "cached_truncated"
        if txt:
            return txt, ""
    try:
        res = _send_command(rec["sid"], rec["tid"], "Network.getResponseBody",
                            {"requestId": rec["rid"]}, timeout=timeout)
    except Exception:
        return "", "unavailable"
    text, usable = _decode_har_body(res, rec.get("mime"))
    if not usable:
        return "", "binary"
    return text, ""


def _har_fetch_post(rec, timeout=5.0) -> str:
    """取请求体（POST/PUT/PATCH 等）；优先复用详情缓存，失败静默返回空串。"""
    seq = rec.get("seq")
    with _BODY_CACHE_LOCK:
        cached = _BODY_CACHE.get(seq)
        if cached is not None and cached.get("request"):
            _BODY_CACHE.move_to_end(seq)
            return str(cached.get("request") or "")
    try:
        res = _send_command(rec["sid"], rec["tid"], "Network.getRequestPostData",
                            {"requestId": rec["rid"]}, timeout=timeout)
    except Exception:
        return ""
    text, usable = _decode_har_body(res, "")
    return text if usable else ""


def _inline_har_bodies(pairs, body_max: int) -> dict:
    """为 HAR 条目按需内联响应体/请求体，受条数、单条字符数、总字符预算与总耗时四重约束。

    每条目的状态写入 entry._body：
      inlined / truncated / skipped-binary / skipped-failed /
      unavailable / budget / limit / timeout
    返回汇总写入 log._bodies。
    """
    summary = {
        "requested": len(pairs), "max_chars": body_max,
        "max_entries": HAR_BODY_MAX_ENTRIES, "budget_chars": HAR_BODY_BUDGET,
    }
    counts = {"inlined": 0, "truncated": 0, "skipped": 0, "unavailable": 0,
              "budget": 0, "limit": 0, "timeout": 0, "chars": 0}
    budget_left = HAR_BODY_BUDGET
    # 单调时钟：系统时间被调整时不会让截止时间失真或倒退。
    deadline = time.monotonic() + HAR_BODY_TIME
    calls = 0
    for entry, rec in pairs:
        reason = _har_skip_body(rec)
        if reason:
            entry["_body"] = "skipped-" + reason
            counts["skipped"] += 1
            continue
        if budget_left <= 0:
            entry["_body"] = "budget"
            counts["budget"] += 1
            continue
        if calls >= HAR_BODY_MAX_ENTRIES:
            entry["_body"] = "limit"
            counts["limit"] += 1
            continue
        remain = deadline - time.monotonic()
        if remain <= 0:
            entry["_body"] = "timeout"
            counts["timeout"] += 1
            continue
        calls += 1
        # 每次调用都按当前剩余时间重算超时，不再给下限抬升（旧实现 max(0.5, remain)
        # 在剩余不足 0.5 秒时仍会多等 0.5 秒，整体超出 HAR_BODY_TIME）。
        timeout = min(5.0, max(0.01, remain))
        text, note = _har_fetch_body(rec, timeout=timeout)
        if note == "binary":
            entry["_body"] = "skipped-binary"
            counts["skipped"] += 1
            continue
        if note == "unavailable":
            entry["_body"] = "unavailable"
            counts["unavailable"] += 1
            continue
        allowed = min(body_max, budget_left)
        clipped, cut = _clip_har_text(text, allowed)
        truncated = cut or note == "cached_truncated"
        content = entry["response"]["content"]
        if clipped:
            content["text"] = clipped
            if int(content.get("size") or 0) <= 0:
                # HAR content.size 按字节计，不是字符数
                content["size"] = len(text.encode("utf-8"))
            counts["chars"] += len(clipped)
            budget_left -= len(clipped)
        if truncated:
            content["_truncated"] = True
            entry["_body"] = "truncated"
            counts["truncated"] += 1
        else:
            entry["_body"] = "inlined"
            counts["inlined"] += 1
        # 请求体：仅对可能带 body 的方法抓取，与响应体共享预算（同一截止时间）
        method = str(rec.get("method") or "").upper()
        remain_post = deadline - time.monotonic()
        if method in ("POST", "PUT", "PATCH", "DELETE") and budget_left > 0 and remain_post > 0:
            post = _har_fetch_post(rec, timeout=min(5.0, max(0.01, remain_post)))
            if post:
                pclip, pcut = _clip_har_text(post, min(body_max, budget_left))
                if pclip:
                    pd = {
                        "mimeType": _header_value(rec.get("req_headers"), "content-type"),
                        "text": pclip,
                    }
                    if pcut:
                        pd["_truncated"] = True
                    entry["request"]["postData"] = pd
                    counts["chars"] += len(pclip)
                    budget_left -= len(pclip)
    summary.update(counts)
    return summary


def build_har(q: dict | None = None) -> dict:
    """按标准 HAR 1.2 结构导出当前筛选命中的记录（只读）。

    * 筛选条件与 query_rows 一致（sid/tid/type/status/method/q/include_hidden），
      同样遵循「过滤规则隐藏但计数」：默认不导出隐藏项，include_hidden=1 时导出。
    * 头值遵循敏感头脱敏开关（默认开启）；HAR 输出中 Authorization/Cookie 为 ***。
    * 默认不内联响应体（content 仅给 size/mimeType）；传 bodies=1 时按需经
      Network.getResponseBody 拉取并内联 content.text（受条数/单条/总预算/耗时四重上限，
      二进制资源跳过），POST/PUT/PATCH 等同时内联 request.postData；
      每条目状态见 entry._body，汇总见 log._bodies。
    * 条目上限 HAR_MAX_ENTRIES，超出截断并在 log._truncated 标记数量。
    """
    q = q or {}
    filters = _load_filters()
    regex = _compile_regex(filters.get("hide_regex", ""))
    sid = str(q.get("sid") or "").strip()
    tid = str(q.get("tid") or "").strip()
    kw = str(q.get("q") or "").strip().lower()
    rtype = str(q.get("type") or "").strip()
    status = str(q.get("status") or "").strip()
    method = str(q.get("method") or "").strip().upper()
    origin = str(q.get("origin") or "").strip()
    try:
        min_ms = max(0, int(q.get("min_ms") or 0))
    except (TypeError, ValueError):
        min_ms = 0
    include_hidden = _truthy(q.get("include_hidden"))
    inline_bodies = _truthy(q.get("bodies"))
    try:
        body_max = int(str(q.get("body_max") or "").strip() or 0)
    except Exception:
        body_max = 0
    if body_max <= 0:
        body_max = HAR_BODY_MAX_CHARS
    body_max = max(1, min(body_max, HAR_BODY_MAX_CHARS))

    with _RECORD_LOCK:
        snapshot = list(_RECORDS)

    matched = []
    for rec in snapshot:
        if sid and rec.get("sid") != sid:
            continue
        if tid and rec.get("tid") != tid:
            continue
        if rtype and rec.get("type") != rtype:
            continue
        if method and str(rec.get("method", "")).upper() != method:
            continue
        # 与 query_rows 的筛选口径保持一致（origin / min_ms 也作用于导出）
        if origin and str(rec.get("origin") or "page") != origin:
            continue
        if min_ms and int(rec.get("duration_ms") or 0) < min_ms:
            continue
        if status:
            st_num = int(rec.get("status") or 0)
            if not _status_hidden(st_num, [status]) and str(st_num) != status:
                continue
        if kw:
            hay = (rec.get("url", "") + " " + rec.get("tab_title", "")).lower()
            if kw not in hay:
                continue
        if _is_hidden(rec, filters, regex):
            if not include_hidden:
                continue
        if not _passes_only(rec, filters):
            continue
        matched.append(rec)

    redact = bool(filters.get("redact_headers", True))
    truncated = max(0, len(matched) - HAR_MAX_ENTRIES)
    pages = {}
    entries = []
    pairs = []
    for rec in matched[:HAR_MAX_ENTRIES]:
        pub = _public(rec, redact=redact)
        page_id = str(rec.get("sid") or "") + ":" + str(rec.get("tid") or "")
        started = _iso_utc(rec.get("ts") or 0)
        dur = max(0, int(rec.get("duration_ms") or 0))
        pg = pages.get(page_id)
        if pg is None:
            pages[page_id] = {
                "startedDateTime": started,
                "id": page_id,
                "title": rec.get("tab_title") or rec.get("tab_url") or page_id,
                "pageTimings": {"onContentLoad": -1, "onLoad": -1},
            }
        elif started < pg["startedDateTime"]:
            pg["startedDateTime"] = started
        size = int(rec.get("size") or 0)
        entry = {
            "startedDateTime": started,
            "time": dur,
            "request": {
                "method": rec.get("method") or "GET",
                "url": rec.get("url") or "",
                "httpVersion": "HTTP/1.1",
                "cookies": [],
                "headers": _har_headers(pub.get("req_headers")),
                "queryString": _har_query_string(rec.get("url") or ""),
                "headersSize": -1,
                "bodySize": -1,
            },
            "response": {
                "status": int(rec.get("status") or 0),
                "statusText": rec.get("status_text") or "",
                "httpVersion": "HTTP/1.1",
                "cookies": [],
                "headers": _har_headers(pub.get("resp_headers")),
                "content": {"size": size, "mimeType": rec.get("mime") or "x-unknown"},
                "redirectURL": "",
                "headersSize": -1,
                "bodySize": size,
            },
            "cache": {},
            "timings": {"send": 0, "wait": dur, "receive": 0},
            "pageref": page_id,
            "_resourceType": rec.get("type") or "other",
            "_inst": pub.get("inst") or "",
            "_sid": rec.get("sid") or "",
            "_tid": rec.get("tid") or "",
            "_failed": rec.get("failed") or "",
            "_fromCache": bool(rec.get("from_cache")),
        }
        entries.append(entry)
        pairs.append((entry, rec))

    body_summary = _inline_har_bodies(pairs, body_max) if inline_bodies else None
    return {
        "log": {
            "version": "1.2",
            "creator": dict(HAR_CREATOR),
            "pages": list(pages.values()),
            "entries": entries,
            "_total": len(matched),
            "_truncated": truncated,
            "_bodies": body_summary,
        }
    }

def clear_records() -> int:
    global _SEQ
    with _RECORD_LOCK:
        n = len(_RECORDS)
        _RECORDS.clear()
        _PENDING.clear()
        _BODY_CACHE.clear()
    _broadcast("cleared", {"count": n})
    return n


def get_tabs() -> list:
    """返回当前被订阅的 (实例, 标签) 列表，供筛选下拉用。"""
    out = []
    with _SUBS_LOCK:
        for (sid, tid), sub in _SUBS.items():
            out.append({
                "sid": sid, "tid": tid,
                "inst": sub.inst_label,
                "tab_title": sub.tab_title,
                "tab_url": sub.tab_url,
                "alive": sub.alive,
                "mode": "fallback",
            })
    with _LINKS_LOCK:
        links = list(_LINKS.values())
    for link in links:
        with link.meta_lock:
            for tid, (title, url) in link.meta.items():
                out.append({
                    "sid": link.sid, "tid": tid,
                    "inst": link.label,
                    "tab_title": title,
                    "tab_url": url,
                    "alive": link.alive,
                    "mode": "shared",
                })
    return out


def get_body(seq: int) -> dict:
    """按需拉取某条请求的响应体（经 CDP Network.getResponseBody）。"""
    with _RECORD_LOCK:
        rec = None
        for r in _RECORDS:
            if r.get("seq") == seq:
                rec = r
                break
    if rec is None:
        raise HTTPException(status_code=404, detail="记录不存在或已过期")
    with _BODY_CACHE_LOCK:
        cached = _BODY_CACHE.get(seq)
        if cached is not None:
            _BODY_CACHE.move_to_end(seq)
            return cached

    result = {"seq": seq, "request": "", "response": "", "error": ""}
    # getResponseBody 只能在当初 Network.enable 的那条 CDP 会话上取；
    # 复用该标签的订阅会话（共享模式的 flatten session / 回退模式的 per-tab WS）
    # 发命令，新开连接会报 "No resource with given identifier found"。
    try:
        req_body = _send_command(rec["sid"], rec["tid"], "Network.getRequestPostData",
                                 {"requestId": rec["rid"]}, timeout=5)
        result["request"] = _extract_body(req_body)
    except Exception:
        result["request"] = ""
    try:
        resp_body = _send_command(rec["sid"], rec["tid"], "Network.getResponseBody",
                                  {"requestId": rec["rid"]}, timeout=5)
        result["response"] = _extract_body(resp_body)
    except Exception as e:
        result["error"] = str(e)[:200]

    # 只有真正拿到内容才缓存：抓取超时/瞬时失败（error 非空且两段正文皆空）若也缓存，
    # 后续再点详情会一直命中错误、直到该条被 LRU 淘汰。
    if result.get("response") or result.get("request") or not result.get("error"):
        _cache_body(seq, result)
    return result


_BODY_CACHE_LOCK = threading.RLock()


def _body_size(item) -> int:
    if not isinstance(item, dict):
        return 0
    return len(item.get("request") or "") + len(item.get("response") or "")


def _cache_body(seq: int, result: dict) -> None:
    """写入响应体缓存：同时受条数上限与总字节预算约束，超出按 LRU 淘汰。"""
    if _body_size(result) > BODY_CACHE_BYTES_MAX:
        return  # 单条就超总预算：不缓存，避免一条大响应把整个预算挤空
    with _BODY_CACHE_LOCK:
        _BODY_CACHE[seq] = result
        _BODY_CACHE.move_to_end(seq)
        while _BODY_CACHE:
            total = sum(_body_size(v) for v in _BODY_CACHE.values())
            if len(_BODY_CACHE) <= BODY_CACHE_MAX and total <= BODY_CACHE_BYTES_MAX:
                break
            _BODY_CACHE.popitem(last=False)


def _extract_body(result) -> str:
    if not isinstance(result, dict):
        return ""
    body = result.get("result") or result
    if not isinstance(body, dict):
        return ""
    text = body.get("body")
    if text is None:
        text = body.get("postData")
    if text is None:
        return ""
    if body.get("base64Encoded"):
        import base64
        raw_text = str(text)
        # 不整份解码也能算出解码后字节数：避免大载荷额外分配完整解码缓冲。
        compact = "".join(raw_text.split())
        size = max(0, (len(compact) * 3) // 4 - compact.count("="))
        # 小载荷尝试按 UTF-8 文本还原（CDP 对部分文本响应也会以 base64 返回）；
        # 超大或非文本载荷直接给出字节数占位，不做全量解码。
        if size <= 256 * 1024:
            try:
                decoded = base64.b64decode(compact, validate=True).decode("utf-8")
                if "\x00" not in decoded:
                    if len(decoded) > BODY_MAX_CHARS:
                        return (decoded[:BODY_MAX_CHARS] + "\n…[已截断，原始 "
                                + str(len(decoded)) + " 字符]")
                    return decoded
            except Exception:
                pass
        return "<binary " + str(size) + " bytes>"
    text = str(text)
    if len(text) > BODY_MAX_CHARS:
        return text[:BODY_MAX_CHARS] + "\n…[已截断，原始 " + str(len(text)) + " 字符]"
    return text


# ---------------------------------------------------------------------------
# WS 广播
# ---------------------------------------------------------------------------
_WS_QUEUE_MAX = 500  # 每个客户端待推送帧上限，超出丢弃最旧，避免慢客户端拖垮帧泵


def _broadcast(kind: str, payload):
    """向所有 WS 客户端广播。帧泵线程调用，跨线程入队，单一 writer 串行发送。"""
    if not _WS_CLIENTS:
        return
    import asyncio as _aio
    frame = {"type": kind, "data": payload}
    with _WS_LOCK:
        clients = list(_WS_CLIENTS)
    for ws in clients:
        q = getattr(ws, "_sniff_queue", None)
        loop = getattr(ws, "_sniff_loop", None)
        if q is None or loop is None:
            continue
        try:
            # 从泵线程安全地投递到该客户端事件循环
            loop.call_soon_threadsafe(_ws_enqueue, q, frame)
        except Exception:
            pass


def _ws_enqueue(q, frame):
    """在事件循环线程执行：入队，超出上限丢最旧。"""
    try:
        if q.full():
            try:
                q.get_nowait()
            except Exception:
                pass
        q.put_nowait(frame)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------
def register(app):
    @app.get("/api/sniff/status")
    async def api_sniff_status():
        with _ENGINE_LOCK:
            eng = dict(_ENGINE)
        with _SUBS_LOCK:
            subs = len(_SUBS)
        with _LINKS_LOCK:
            links = len(_LINKS)
            shared_sessions = sum(len(l.sessions) for l in _LINKS.values() if l.alive)
        with _RECORD_LOCK:
            records = len(_RECORDS)
        eng["subscriptions"] = subs                 # 回退模式的 per-tab 连接数
        eng["shared_links"] = links                  # 共享模式的实例连接数
        eng["shared_sessions"] = shared_sessions     # 共享连接承载的标签数
        eng["shared_enabled"] = bool(_SHARED_ENABLED)
        eng["records"] = records
        eng["ws_clients"] = len(_WS_CLIENTS)
        now_ts = time.time()
        with _ENUM_LOCK:
            eng["enum_timeout"] = ENUM_TIMEOUT
            eng["enum_backoff"] = sum(
                1 for st in _ENUM_FAILS.values()
                if st.get("fails", 0) >= ENUM_BACKOFF_FAILS and now_ts < st.get("next", 0)
            )
            eng["enum_failing"] = sum(1 for st in _ENUM_FAILS.values() if st.get("fails", 0) > 0)
        # cdp_connections：当前实际占用的 CDP WS 条数（共享模式通常远小于标签数）
        eng["cdp_connections"] = links + subs
        eng["auto_attach"] = bool(AUTO_ATTACH)
        eng["child_sessions"] = sum(len(getattr(l, "child_sessions", {}) or {}) for l in _LINKS.values() if getattr(l, "alive", False))
        with _WS_FRAMES_LOCK:
            eng["ws_frames"] = len(_WS_FRAMES)
            eng["ws_connections"] = len(_WS_CONN)
        return eng

    @app.post("/api/sniff/enable")
    async def api_sniff_enable(request: Request):
        body = await _parse_body(request)
        val = body.get("enabled", True)
        enabled = bool(val)
        with _ENGINE_LOCK:
            _ENGINE["enabled"] = enabled
            # 推进启用代次：与禁用并发的协调轮在注册新连接前校验代次并放弃
            _ENGINE["gen"] = int(_ENGINE.get("gen") or 0) + 1
        if not enabled:
            with _SUBS_LOCK:
                keys = list(_SUBS.keys())
            for key in keys:
                _stop_sub(key)
            with _LINKS_LOCK:
                sids = list(_LINKS.keys())
            for sid in sids:
                _stop_link(sid)
            _MODES.clear()
        return {"enabled": enabled}

    @app.get("/api/sniff/rows")
    async def api_sniff_rows(request: Request):
        q = dict(request.query_params)
        return await _m().run_in_threadpool(query_rows, q)

    @app.get("/api/sniff/tabs")
    async def api_sniff_tabs():
        return {"tabs": get_tabs()}

    @app.get("/api/sniff/stats")
    async def api_sniff_stats():
        return query_rows({"limit": 1})

    @app.post("/api/sniff/clear")
    async def api_sniff_clear(request: Request):
        # 清单 29：清空抓包缓冲默认纳入高危二次审批。
        _m().require_approval(request, "sniff.clear", "抓包缓冲")
        n = clear_records()
        return {"cleared": n}

    @app.get("/api/sniff/filters")
    async def api_sniff_get_filters():
        return {"filters": _load_filters()}

    @app.post("/api/sniff/filters")
    async def api_sniff_set_filters(request: Request):
        body = await _parse_body(request)
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="请求体必须是对象")
        filters = body.get("filters", body)
        saved = _save_filters(filters if isinstance(filters, dict) else {})
        _broadcast("filters", {"filters": saved})
        return {"filters": saved}

    @app.get("/api/sniff/har")
    async def api_sniff_har(request: Request):
        q = dict(request.query_params)
        har = await _m().run_in_threadpool(build_har, q)
        from fastapi.responses import JSONResponse
        return JSONResponse(
            content=har,
            headers={"Content-Disposition": 'attachment; filename="sniff-%d.har"' % int(time.time())},
        )
    @app.get("/api/sniff/body/{seq}")
    async def api_sniff_body(seq: int):
        return await _m().run_in_threadpool(get_body, seq)

    @app.get("/api/sniff/ws")
    async def api_sniff_ws(request: Request):
        q = dict(request.query_params)
        return await _m().run_in_threadpool(ws_frames, q)

    @app.post("/api/sniff/ws/clear")
    async def api_sniff_ws_clear():
        return {"ok": True, "cleared": await _m().run_in_threadpool(clear_ws)}

    @app.get("/api/sniff/errors")
    async def api_sniff_errors(limit: int = 20):
        return await _m().run_in_threadpool(aggregate_errors, limit)

    @app.get("/api/sniff/slow")
    async def api_sniff_slow(ms: int = 1000, limit: int = 10):
        return await _m().run_in_threadpool(aggregate_slow, ms, limit)

    @app.websocket("/ws/sniff")
    async def ws_sniff(websocket: WebSocket):
        import asyncio
        if not _m().query_key_ok(websocket.query_params):
            await websocket.close(code=4401)
            return
        await websocket.accept()
        loop = asyncio.get_running_loop()
        q = asyncio.Queue(maxsize=_WS_QUEUE_MAX)
        websocket._sniff_loop = loop
        websocket._sniff_queue = q

        async def writer():
            # 唯一写者：快照首帧与后续广播都经队列串行发送，避免同一 ws 并发 send_json。
            try:
                while True:
                    frame = await q.get()
                    await websocket.send_json(frame)
            except asyncio.CancelledError:
                raise
            except Exception:
                # 写失败说明连接已不可用：关掉连接让接收侧退出，而不是继续挂着占资源。
                try:
                    await websocket.close()
                except Exception:
                    pass

        # 首帧快照先入队、再登记客户端：保证快照严格排在所有增量帧之前。
        try:
            snapshot = query_rows({"limit": 200})
        except Exception:
            snapshot = {"total": 0, "filtered": 0, "returned": 0, "rows": [], "stats": {}}
        q.put_nowait({"type": "snapshot", "data": snapshot})
        with _WS_LOCK:
            _WS_CLIENTS.add(websocket)
        writer_task = asyncio.create_task(writer())
        try:
            while True:
                recv_task = asyncio.create_task(websocket.receive_text())
                done, _pending = await asyncio.wait(
                    {recv_task, writer_task}, return_when=asyncio.FIRST_COMPLETED)
                if writer_task in done:
                    # 发送侧已退出（连接不可写）：停止等待接收，释放本连接
                    recv_task.cancel()
                    try:
                        await recv_task
                    except (asyncio.CancelledError, Exception):
                        pass
                    break
                recv_task.result()  # 客户端断开时抛出 WebSocketDisconnect
        except (WebSocketDisconnect, Exception):
            pass
        finally:
            with _WS_LOCK:
                _WS_CLIENTS.discard(websocket)
            writer_task.cancel()
            try:
                await writer_task
            except (asyncio.CancelledError, Exception):
                pass


async def _parse_body(request: Request) -> dict:
    try:
        data = await request.json()
    except Exception:
        data = {}
    return data if isinstance(data, dict) else {"_invalid": True}


# ---------------------------------------------------------------------------
# 启动协调线程（import 期，与其它后台任务一致）
# ---------------------------------------------------------------------------
def start_engine():
    with _ENGINE_LOCK:
        if _ENGINE.get("started"):
            return
        _ENGINE["started"] = True
    t = threading.Thread(target=_reconcile_loop, daemon=True, name="sniff-reconcile")
    t.start()
    try:
        _m().log.info("全局抓包引擎已启动（常驻订阅）")
    except Exception:
        pass
