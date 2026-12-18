"""全局抓包（sniff）：常驻订阅所有实例的所有页面标签，汇总 Network 请求到一处。

设计要点
--------
* 与 `/quiet` 的单 tab 按需订阅不同：全局抓包在 import 期起一条守护协调线程，
  周期性枚举 INSTANCES 里 status=running 的实例，对每个实例的每个 page 标签
  建立一条 CDP WebSocket（只启用 Network 域，低暴露），把 Network 事件规整成
  统一的请求记录，写入进程内环形缓冲。实例 / 标签的增减会被协调线程自动跟踪。
* 所有 CDP 访问统一走 main 的 `container_ip_for_sid`，兼容 Docker 与本地进程后端。
* 环形缓冲 + 每请求聚合：requestWillBeSent 建骨架，responseReceived / loadingFinished /
  loadingFailed 补齐状态、耗时、大小；按 requestId 去重（重定向同 id 更新）。
* REST API 提供多维查询 / 统计 / 过滤规则 / 清空 / 详情（Body 按需拉取），
  WS `/ws/sniff` 增量推送新记录 + 统计快照。前端按筛选条件展示。
* 过滤「不显示但计数」：过滤规则命中只影响 `rows` 是否返回该条，`stats` 仍按全量
  统计并给出 `filtered` 计数，前端可显示「已隐藏 N 条」。

对 main 的依赖走 `_m()`（deps 注入），保持测试 patch 生效。
"""

import sys
import re
import json
import time
import threading
from collections import deque, OrderedDict

from fastapi import HTTPException, Request, WebSocket, WebSocketDisconnect

if __package__:
    from .deps import get_deps, fallback_main
else:
    from deps import get_deps, fallback_main

REQUIRED_DEPS = (
    "log", "INSTANCES", "LOCK", "DATA_DIR", "container_ip_for_sid",
    "cdp_http", "_load_json", "_save_json", "STORE_FILES",
    "query_key_ok", "run_in_threadpool",
)


def _m():
    deps = get_deps(sys.modules[__name__])
    if deps is not None:
        return deps
    return fallback_main(__name__)


# ---------------------------------------------------------------------------
# 配置 / 常量
# ---------------------------------------------------------------------------
RING_MAX = 3000              # 环形缓冲最多保留多少条请求
RECONCILE_INTERVAL = 2.0     # 协调线程枚举实例/标签的间隔（秒）
PENDING_MAX = 4000           # 在途 requestId 表上限，防止永不结束的请求无界增长
BODY_CACHE_MAX = 200         # 响应体缓存条数
MAX_URL = 2048
MAX_HEADER = 4096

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


def default_filters() -> dict:
    """默认不隐藏任何请求，只给出结构。"""
    return {
        "hide_types": [],          # 隐藏的资源类型，如 ["image","font"]
        "hide_status": [],         # 隐藏的状态码段：字符串 "4xx"/"5xx" 或具体 "404"
        "hide_keywords": [],       # URL 含任一关键字则隐藏（子串匹配，不区分大小写）
        "hide_regex": "",          # URL 正则（单条，置空关闭），编译失败自动忽略
        "only_keywords": [],       # 仅显示 URL 含这些关键字之一（全为空=不限制）
    }


# ---------------------------------------------------------------------------
# 请求记录聚合：每条 record 是一个 dict
# ---------------------------------------------------------------------------
_RECORDS = deque(maxlen=RING_MAX)          # 最新的在队尾
_RECORD_LOCK = threading.RLock()
_SEQ = [0]                                   # 自增序号
_PENDING = OrderedDict()                     # (sid,tid,requestId) -> record 引用（在途）
_BODY_CACHE = OrderedDict()                  # seq -> {"request":..., "response":...}

# 协调线程状态：key=(sid,tid) -> Subscription
_SUBS = {}
_SUBS_LOCK = threading.RLock()
_ENGINE = {"enabled": True, "started": False, "errors": 0, "last_reconcile": 0.0}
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
                for k in base:
                    if k in raw and isinstance(raw[k], list if isinstance(base[k], list) else str):
                        base[k] = raw[k]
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
    with _FILTERS_LOCK:
        _FILTERS = clean
        try:
            _m()._save_json(_filter_path(), clean)
        except Exception:
            pass
    return dict(clean)


def _compile_regex(pattern: str):
    if not pattern:
        return None
    try:
        return re.compile(pattern, re.I)
    except Exception:
        return None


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


def _on_request(sid, tid, inst_label, tab_title, tab_url, params):
    req = params.get("request") or {}
    url = str(req.get("url") or "")[:MAX_URL]
    rid = str(params.get("requestId") or "")
    if not url or not rid:
        return None
    headers = {}
    for k, v in (req.get("headers") or {}).items():
        headers[str(k)[:128]] = str(v)[:MAX_HEADER]
    with _RECORD_LOCK:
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
        }
        _RECORDS.append(rec)
        key = (sid, tid, rid)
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


def _on_response(sid, tid, params):
    resp = params.get("response") or {}
    rec = _find_pending(sid, tid, params)
    if rec is None:
        return
    with _RECORD_LOCK:
        rec["status"] = int(resp.get("status") or 0)
        rec["status_text"] = str(resp.get("statusText") or "")[:80]
        rec["mime"] = str(resp.get("mimeType") or "")[:120]
        rec["type"] = _type_of(params) if params.get("type") else rec.get("type", "other")
        rec["size"] = int(resp.get("encodedDataLength") or 0)
        hdrs = {}
        for k, v in (resp.get("headers") or {}).items():
            hdrs[str(k)[:128]] = str(v)[:MAX_HEADER]
        rec["resp_headers"] = hdrs
        rec["from_cache"] = bool(resp.get("fromDiskCache") or rec.get("from_cache"))


def _on_finished(sid, tid, params):
    rec = _find_pending(sid, tid, params)
    if rec is None:
        return
    with _RECORD_LOCK:
        enc = params.get("encodedDataLength")
        if enc is not None:
            rec["size"] = int(enc) or rec.get("size", 0)
        rt = params.get("timestamp")
        if rt is not None and rec.get("_req_ts") is not None:
            rec["duration_ms"] = max(0, int((float(rt) - float(rec["_req_ts"])) * 1000))
        _PENDING.pop((sid, tid, str(params.get("requestId") or "")), None)


def _on_failed(sid, tid, params):
    rec = _find_pending(sid, tid, params)
    if rec is None:
        return
    with _RECORD_LOCK:
        rec["failed"] = str(params.get("errorText") or "error")[:200]
        _PENDING.pop((sid, tid, str(params.get("requestId") or "")), None)


def _apply_event(sid, tid, inst_label, tab_title, tab_url, method, params):
    """把一条 CDP Network 事件并入聚合记录。返回骨架记录（若有）。"""
    result = None
    if method == "Network.requestWillBeSent":
        rec = _on_request(sid, tid, inst_label, tab_title, tab_url, params)
        if rec is not None:
            ts = params.get("timestamp")
            if ts is not None:
                with _RECORD_LOCK:
                    rec["_req_ts"] = float(ts)
            _broadcast("row", _public(rec))
            result = rec
    elif method == "Network.responseReceived":
        _on_response(sid, tid, params)
    elif method == "Network.loadingFinished":
        _on_finished(sid, tid, params)
    elif method == "Network.loadingFailed":
        _on_failed(sid, tid, params)
    return result


def _public(rec: dict) -> dict:
    """对外记录（去掉内部字段）。"""
    d = {k: v for k, v in rec.items() if not k.startswith("_")}
    return d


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
        with self.send_lock:
            self.cmd_id[0] += 1
            cid = self.cmd_id[0]
            slot = {"event": threading.Event(), "msg": None}
            with self.pending_lock:
                self.pending[cid] = slot
            self.ws.send(json.dumps({"id": cid, "method": method, "params": params or {}}))
        try:
            if not slot["event"].wait(timeout):
                raise TimeoutError("CDP 命令超时")
            msg = slot["msg"] or {}
            if "error" in msg:
                raise RuntimeError(str(msg["error"]))
            return msg.get("result", {})
        finally:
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
                try:
                    _apply_event(sub.sid, sub.tid, sub.inst_label,
                                 sub.tab_title, sub.tab_url, method,
                                 msg.get("params") or {})
                except Exception as e:
                    log.debug("sniff event %s 处理失败: %s", method, e)
    except Exception as e:
        log.debug("sniff 订阅 %s/%s 失败: %s", sub.sid[:8], sub.tid[:8], e)
        with _ENGINE_LOCK:
            _ENGINE["errors"] += 1
    finally:
        sub.alive = False
        try:
            if sub.ws:
                sub.ws.close()
        except Exception:
            pass


_ENGINE_LOCK = threading.RLock()


def _start_sub(sid, tid, ip, inst_label, tab_title, tab_url):
    with _SUBS_LOCK:
        if (sid, tid) in _SUBS:
            return
        sub = Subscription(sid, tid, ip, inst_label, tab_title, tab_url)
        _SUBS[(sid, tid)] = sub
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


def _reconcile_loop():
    """协调线程：周期性枚举实例/标签，增删订阅。"""
    log = _m().log
    while True:
        try:
            if _ENGINE.get("enabled"):
                with _m().LOCK:
                    items = {sid: dict(it) for sid, it in _m().INSTANCES.items()
                             if it.get("status") == "running"}
                wanted = {}
                for sid, item in items.items():
                    try:
                        targets = _m().cdp_http(sid, "/json/list")
                    except Exception:
                        continue
                    if not isinstance(targets, list):
                        continue
                    ip = _m().container_ip_for_sid(sid, item)
                    if not ip:
                        continue
                    label = _inst_label(sid, item)
                    for t in targets:
                        if not isinstance(t, dict) or t.get("type") != "page":
                            continue
                        tid = str(t.get("id") or "")
                        if not tid:
                            continue
                        wanted[(sid, tid)] = (
                            ip, label, str(t.get("title") or ""),
                            str(t.get("url") or "")[:MAX_URL],
                        )
                with _SUBS_LOCK:
                    existing = set(_SUBS.keys())
                # 停掉已消失 / 实例已停止的订阅
                for key in existing - set(wanted.keys()):
                    _stop_sub(key)
                # 新增订阅
                for key, (ip, label, title, url) in wanted.items():
                    if key not in existing:
                        _start_sub(key[0], key[1], ip, label, title, url)
                        log.debug("sniff 订阅新标签 %s/%s", key[0][:8], key[1][:8])
                with _ENGINE_LOCK:
                    _ENGINE["last_reconcile"] = time.time()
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
    include_hidden = bool(q.get("include_hidden"))
    limit = min(max(int(q.get("limit") or 200), 1), 1000)
    offset = max(int(q.get("offset") or 0), 0)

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
    page = [_public(r) for r in matched[offset:offset + limit]]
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
    # 复用该标签的订阅会话发命令，新开连接会报 "No resource with given identifier found"。
    with _SUBS_LOCK:
        sub = _SUBS.get((rec["sid"], rec["tid"]))
    if sub is None or not sub.alive:
        result["error"] = "该标签的抓包会话已断开，无法读取内容"
    else:
        try:
            req_body = _sub_command(sub, "Network.getRequestPostData",
                                    {"requestId": rec["rid"]}, timeout=5)
            result["request"] = _extract_body(req_body)
        except Exception:
            result["request"] = ""
        try:
            resp_body = _sub_command(sub, "Network.getResponseBody",
                                     {"requestId": rec["rid"]}, timeout=5)
            result["response"] = _extract_body(resp_body)
        except Exception as e:
            result["error"] = str(e)[:200]

    with _BODY_CACHE_LOCK:
        _BODY_CACHE[seq] = result
        while len(_BODY_CACHE) > BODY_CACHE_MAX:
            _BODY_CACHE.popitem(last=False)
    return result


_BODY_CACHE_LOCK = threading.RLock()


def _extract_body(result) -> str:
    if not isinstance(result, dict):
        return ""
    body = result.get("result") or result
    if not isinstance(body, dict):
        return ""
    text = body.get("body")
    if text is None:
        return ""
    if body.get("base64Encoded"):
        import base64
        try:
            raw = base64.b64decode(str(text))
            return "<binary " + str(len(raw)) + " bytes>"
        except Exception:
            return "<binary>"
    return str(text)[:200000]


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
        with _RECORD_LOCK:
            records = len(_RECORDS)
        eng["subscriptions"] = subs
        eng["records"] = records
        eng["ws_clients"] = len(_WS_CLIENTS)
        return eng

    @app.post("/api/sniff/enable")
    async def api_sniff_enable(request: Request):
        body = await _parse_body(request)
        val = body.get("enabled", True)
        enabled = bool(val)
        with _ENGINE_LOCK:
            _ENGINE["enabled"] = enabled
        if not enabled:
            with _SUBS_LOCK:
                keys = list(_SUBS.keys())
            for key in keys:
                _stop_sub(key)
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
    async def api_sniff_clear():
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

    @app.get("/api/sniff/body/{seq}")
    async def api_sniff_body(seq: int):
        return await _m().run_in_threadpool(get_body, seq)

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
        with _WS_LOCK:
            _WS_CLIENTS.add(websocket)

        async def writer():
            while True:
                frame = await q.get()
                await websocket.send_json(frame)

        writer_task = asyncio.create_task(writer())
        try:
            # 首帧：全量快照
            snapshot = query_rows({"limit": 200})
            await websocket.send_json({"type": "snapshot", "data": snapshot})
            while True:
                await websocket.receive_text()  # 客户端保活/心跳，忽略内容
        except (WebSocketDisconnect, Exception):
            pass
        finally:
            writer_task.cancel()
            with _WS_LOCK:
                _WS_CLIENTS.discard(websocket)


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
