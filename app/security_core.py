"""安全与合规（清单 31–36）。

- 31 会话级统一拦截策略：DATA_DIR/intercept_policies.json 存策略（URL 通配 + 方法 →
  block / mock / header / delay 动作），按实例 sid 挂载；后台会话线程对实例各 page 标签
  连 CDP 开 Fetch 域，命中规则时自动 fail / fulfill / 改写请求头 / 延迟放行，未命中直接放行。
  支持 attach / detach 与命中统计；规则非法一律 400 中文原因。
- 32 敏感信息泄漏扫描：扫描最近抓包记录与审计日志的文本字段，识别私钥块、云厂商
  AccessKey、GitHub / OpenAI / Slack / Google 令牌、JWT、Bearer、URL 内嵌口令、
  key=value 形式凭据；返回位置、类型、严重度与脱敏预览（不把原始秘密回传给前端）。
- 33 鉴权速率限制与锁定：按客户端 host 记录鉴权失败，窗口内达到阈值后临时锁定
  （429 + Retry-After / code=auth_locked），鉴权成功即清零，支持管理员解锁查看。
- 34 TLS 证书校验报告：连接目标主机完成握手（先校验证书链，失败再用不校验方式取证书），
  返回 TLS 版本 / 加密套件 / 主体 / 颁发者 / 有效期与剩余天数 / 证书链指纹 / 自签名与
  过期等风险提示；只做标准库 ssl + socket，无第三方依赖。
- 35 审计日志哈希链：每条审计记录按 prev_hash + [ts, action, sid, host, detail] 做
  SHA-256 链式哈希；写入时同步更新锚点文件（audit_anchor.json），校验接口重算全链并
  比对锚点以发现篡改 / 删除；导出附带每行 prev/hash 的完整链。
- 36 自定义脱敏规则：DATA_DIR/redact_rules.json 存用户正则（≤50 条，名称 / 模式 /
  替换串 / 启停，拒绝无效正则与匹配空串的表达式）；提供即时预览（逐规则命中次数）；
  规则生效于抓包对外输出（_public）、审计写入与审计读取展示。

所有依赖走 `_m()`（deps 显式注入），独立 import 不拉入 main。
"""

import hashlib
import itertools
import json
import os
import re
import socket
import ssl
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import HTTPException, Request

if __package__:
    from .deps import get_deps, fallback_main
else:
    from deps import get_deps, fallback_main

REQUIRED_DEPS = (
    "DATA_DIR", "STORE_FILES", "log", "audit", "parse_json_body",
    "run_in_threadpool", "INSTANCES", "cdp_http", "get_instance",
    "container_ip_for_sid", "store_load",
)


def _m():
    deps = get_deps(sys.modules[__name__])
    if deps is not None:
        return deps
    return fallback_main(__name__)


# ---------------------------------------------------------------------------
# 通用落盘工具（有界 + 原子替换）
# ---------------------------------------------------------------------------

def _sec_path(name: str) -> Path:
    return Path(_m().DATA_DIR) / name


def _read_obj(path, default=None):
    """读 JSON 对象；缺失 / 损坏 / 非对象统一返回 default（不抛）。"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return default
    return data if isinstance(data, (dict, list)) else default


def _write_obj(path, data) -> bool:
    """原子写 JSON（唯一 tmp + os.replace）；失败告警并返回 False。

    临时文件名带 pid+uuid：固定 `.tmp` 名下两个并发写者会互相破坏——
    A 刚 os.replace 发布，B 还握着同一个已发布文件的句柄继续写。
    """
    tmp = None
    try:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name("%s.%d.%s.tmp" % (p.name, os.getpid(), uuid.uuid4().hex[:8]))
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        # Windows 上目标文件可能被杀软/索引器短暂占用导致 replace 瞬时失败，
        # 有界重试 5 次（指数退避 20/40/80/160ms）再判失败。
        last_err = None
        for attempt in range(5):
            try:
                os.replace(tmp, p)
                return True
            except OSError as e:
                last_err = e
                time.sleep(0.02 * (2 ** attempt))
        raise last_err
    except Exception as e:
        try:
            _m().log.warning("写入 %s 失败: %s", path, e)
        except Exception:
            pass
        return False
    finally:
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    try:
        v = int(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        v = default
    return max(lo, min(hi, v))


# ---------------------------------------------------------------------------
# 33 鉴权失败锁定
# ---------------------------------------------------------------------------

AUTH_LOCK_ENABLED = os.environ.get("AUTH_LOCK_ENABLED", "1") != "0"
AUTH_LOCK_THRESHOLD = _env_int("AUTH_LOCK_THRESHOLD", 8, 2, 100)
AUTH_LOCK_WINDOW = _env_int("AUTH_LOCK_WINDOW", 300, 5, 3600)
AUTH_LOCK_SECONDS = _env_int("AUTH_LOCK_SECONDS", 60, 5, 3600)
AUTH_LOCK_MAX = 1024
_AUTH_LOCK = threading.Lock()
_AUTH_FAILS = {}  # host -> {"fails": [ts,...], "locked_until": ts}


def _auth_prune(host: str, rec: dict, now: float) -> None:
    rec["fails"] = [t for t in rec.get("fails", []) if now - t <= AUTH_LOCK_WINDOW]


def auth_locked(host: str) -> float:
    """返回该 host 剩余锁定秒数（0 表示未锁定）。"""
    if not AUTH_LOCK_ENABLED:
        return 0.0
    with _AUTH_LOCK:
        # 锁内取时：线程在取时后被抢占的等待时间不得算进剩余锁定
        now = time.time()
        rec = _AUTH_FAILS.get(host)
        if not isinstance(rec, dict):
            return 0.0
        until = float(rec.get("locked_until") or 0)
        if until > now:
            return until - now
        if until:
            # 锁定到期：清掉锁定标记与累计失败，给一个新的窗口（否则旧失败会在窗口内立即再次触发锁定）
            rec["locked_until"] = 0.0
            rec["fails"] = []
        return 0.0


def auth_fail(host: str) -> dict:
    """记一次鉴权失败；窗口内达到阈值即锁定，返回 {locked, retry_after, fails}。"""
    if not AUTH_LOCK_ENABLED:
        return {"locked": False, "retry_after": 0, "fails": 0}
    locked_now = False
    with _AUTH_LOCK:
        now = time.time()
        rec = _AUTH_FAILS.get(host)
        if not isinstance(rec, dict):
            rec = {"fails": [], "locked_until": 0.0}
        if float(rec.get("locked_until") or 0) <= now:
            # 未锁定或锁定已到期：到期视为新窗口起点（见 auth_locked 注释）
            if rec.get("locked_until"):
                rec["locked_until"] = 0.0
                rec["fails"] = []
            _auth_prune(host, rec, now)
        if float(rec.get("locked_until") or 0) > now:
            retry = float(rec["locked_until"]) - now
            _AUTH_FAILS[host] = rec
            return {"locked": True, "retry_after": max(1, int(retry + 0.999)),
                    "fails": len(rec["fails"])}
        rec["fails"].append(now)
        if len(rec["fails"]) >= AUTH_LOCK_THRESHOLD:
            rec["locked_until"] = now + AUTH_LOCK_SECONDS
            locked_now = True
        _AUTH_FAILS[host] = rec
        retry = AUTH_LOCK_SECONDS if locked_now else 0
        fails = len(rec["fails"])
        if len(_AUTH_FAILS) > AUTH_LOCK_MAX:
            # 优先淘汰未锁定或锁定已到期的记录，避免把生效中的锁定裁掉造成绕过。
            quota = max(AUTH_LOCK_MAX // 2, len(_AUTH_FAILS) - AUTH_LOCK_MAX)
            idle = [k for k, v in _AUTH_FAILS.items()
                    if k != host and float(v.get("locked_until") or 0) <= now]
            for k in idle[:quota]:
                _AUTH_FAILS.pop(k, None)
            if len(_AUTH_FAILS) > AUTH_LOCK_MAX:
                for k in [k for k in _AUTH_FAILS if k != host][:len(_AUTH_FAILS) - AUTH_LOCK_MAX]:
                    _AUTH_FAILS.pop(k, None)
    if locked_now:
        try:
            _m().audit("auth.lock", "", detail=f"client={host} fails={AUTH_LOCK_THRESHOLD} "
                        f"lock={AUTH_LOCK_SECONDS}s")
        except Exception:
            pass
    return {"locked": locked_now, "retry_after": retry, "fails": fails}


def auth_ok(host: str) -> None:
    """鉴权成功：清空该 host 的失败计数（不影响已生效的锁定）。"""
    with _AUTH_LOCK:
        if host in _AUTH_FAILS:
            rec = _AUTH_FAILS.get(host) or {}
            rec["fails"] = []
            _AUTH_FAILS[host] = rec


def auth_unlock(host: str) -> bool:
    with _AUTH_LOCK:
        return _AUTH_FAILS.pop(host, None) is not None


def auth_lock_snapshot() -> dict:
    rows = []
    with _AUTH_LOCK:
        now = time.time()
        for host, rec in list(_AUTH_FAILS.items()):
            if not isinstance(rec, dict):
                continue
            until = float(rec.get("locked_until") or 0)
            if until and until <= now:
                rec["locked_until"] = 0.0
                rec["fails"] = []
                until = 0.0
            _auth_prune(host, rec, now)
            fails = len(rec.get("fails", []))
            if until > now:
                rows.append({"host": host, "locked": True, "fails": fails,
                             "retry_after": max(1, int(until - now + 0.999))})
            elif fails:
                rows.append({"host": host, "locked": False, "fails": fails,
                             "retry_after": 0})
    rows.sort(key=lambda r: (-r["retry_after"], -r["fails"], r["host"]))
    return {
        "enabled": AUTH_LOCK_ENABLED, "threshold": AUTH_LOCK_THRESHOLD,
        "window_sec": AUTH_LOCK_WINDOW, "lock_sec": AUTH_LOCK_SECONDS,
        "locked_count": sum(1 for r in rows if r["locked"]), "rows": rows[:200],
    }


async def api_auth_lockouts():
    return auth_lock_snapshot()


async def api_auth_unlock(host: str):
    removed = await _m().run_in_threadpool(auth_unlock, str(host)[:80])
    if removed:
        try:
            _m().audit("auth.unlock", detail=f"client={str(host)[:80]}")
        except Exception:
            pass
    return {"ok": True, "removed": removed}


# ---------------------------------------------------------------------------
# 31 会话级统一拦截策略
# ---------------------------------------------------------------------------

INTERCEPT_FILE = "intercept_policies.json"
INTERCEPT_ACTIONS = ("block", "mock", "header", "delay")
INTERCEPT_METHODS = ("GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS")
POLICY_MAX = 50
RULES_PER_POLICY = 50
POLICY_NAME_MAX = 40
PATTERN_MAX = 200
MOCK_STATUS = (100, 599)
MOCK_BODY_MAX = 20000
DELAY_MAX_MS = 5000
HEADERS_MAX = 16
HEADER_NAME_MAX = 64
HEADER_VALUE_MAX = 1024
INTERCEPT_REFRESH_SEC = 2.0
_TID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

_INTERCEPT_LOCK = threading.Lock()
_INTERCEPT_RUNNERS = {}   # sid -> _SessionRunner
_INTERCEPT_STATS = {}     # sid -> {"hits","by_action","targets","last_ts","errors"}
# 同一 sid 的启停串行化：并发 _start_runner 会互相覆盖注册表，留下孤儿线程。
_RUNNER_LIFE_LOCK = threading.RLock()
# Fetch 暂停事件必须回命令（CDP 把无 id 的消息当事件丢弃，暂停请求将永不放行）。
_CDP_CMD_SEQ = itertools.count(1)


def _clean_header_map(raw, default=None):
    if raw is None:
        return dict(default or {})
    if not isinstance(raw, dict):
        raise HTTPException(status_code=400, detail="headers 必须是 JSON 对象")
    if len(raw) > HEADERS_MAX:
        raise HTTPException(status_code=400, detail=f"headers 最多 {HEADERS_MAX} 个")
    out = {}
    for k, v in raw.items():
        ks = str(k).strip()
        vs = str(v)
        if (not ks or len(ks) > HEADER_NAME_MAX or
                not re.match(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]+$", ks)):
            raise HTTPException(status_code=400, detail=f"请求头名称不合法：{ks[:30]}")
        if len(vs) > HEADER_VALUE_MAX or "\r" in vs or "\n" in vs:
            raise HTTPException(status_code=400, detail=f"请求头 {ks[:30]} 的值过长或含换行")
        out[ks] = vs
    return out


def _wildcard_regex(pattern: str):
    return re.compile("^" + re.escape(pattern).replace(r"\*", ".*") + "$", re.IGNORECASE)


def _clean_rule(raw, idx: int) -> dict:
    if not isinstance(raw, dict):
        raise HTTPException(status_code=400, detail=f"规则 #{idx + 1} 必须是 JSON 对象")
    pat = str(raw.get("url_pattern") or "").strip()
    if not pat or len(pat) > PATTERN_MAX:
        raise HTTPException(status_code=400,
                            detail=f"规则 #{idx + 1} 的 URL 模式需为 1–{PATTERN_MAX} 个字符")
    method = str(raw.get("method") or "").strip().upper()
    if method and method not in INTERCEPT_METHODS:
        raise HTTPException(status_code=400, detail=f"规则 #{idx + 1} 的请求方法不合法：{method[:16]}")
    action = str(raw.get("action") or "").strip().lower()
    if action not in INTERCEPT_ACTIONS:
        raise HTTPException(status_code=400,
                            detail=f"规则 #{idx + 1} 的动作只能是 block / mock / header / delay")
    rule = {"url_pattern": pat, "method": method, "action": action}
    if action == "mock":
        try:
            status = int(raw.get("status") if raw.get("status") not in (None, "") else 200)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail=f"规则 #{idx + 1} 的状态码不是整数")
        if not (MOCK_STATUS[0] <= status <= MOCK_STATUS[1]):
            raise HTTPException(status_code=400, detail=f"规则 #{idx + 1} 的状态码需在 100–599 之间")
        ctype = str(raw.get("content_type") or "text/plain; charset=utf-8").strip()[:80]
        body = raw.get("body")
        body = "" if body is None else str(body)
        if len(body) > MOCK_BODY_MAX:
            raise HTTPException(status_code=400,
                                detail=f"规则 #{idx + 1} 的响应体最多 {MOCK_BODY_MAX} 字符")
        rule.update({"status": status, "content_type": ctype or "text/plain; charset=utf-8",
                     "body": body, "headers": _clean_header_map(raw.get("headers"))})
    elif action == "header":
        hdrs = _clean_header_map(raw.get("headers"))
        if not hdrs:
            raise HTTPException(status_code=400, detail=f"规则 #{idx + 1} 的「改写请求头」至少需要 1 个头")
        rule["headers"] = hdrs
    elif action == "delay":
        try:
            ms = int(raw.get("delay_ms") if raw.get("delay_ms") not in (None, "") else 500)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail=f"规则 #{idx + 1} 的延迟毫秒不是整数")
        if not (1 <= ms <= DELAY_MAX_MS):
            raise HTTPException(status_code=400,
                                detail=f"规则 #{idx + 1} 的延迟需在 1–{DELAY_MAX_MS} 毫秒之间")
        rule["delay_ms"] = ms
    try:
        _wildcard_regex(pat)
    except re.error as e:
        raise HTTPException(status_code=400, detail=f"规则 #{idx + 1} 的 URL 模式无效：{e}")
    return rule


def _clean_policy(body, existing_id: str = "") -> dict:
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")
    name = str(body.get("name") or "未命名策略").strip()[:POLICY_NAME_MAX] or "未命名策略"
    raw_rules = body.get("rules")
    if raw_rules is None:
        raw_rules = []
    if not isinstance(raw_rules, list):
        raise HTTPException(status_code=400, detail="rules 必须是数组")
    if len(raw_rules) > RULES_PER_POLICY:
        raise HTTPException(status_code=400, detail=f"单条策略最多 {RULES_PER_POLICY} 条规则")
    rules = [_clean_rule(r, i) for i, r in enumerate(raw_rules)]
    enabled = body.get("enabled")
    enabled = True if enabled is None else bool(enabled)
    pid = str(existing_id or body.get("id") or "").strip()[:32]
    if not re.match(r"^[A-Za-z0-9_-]{1,32}$", pid or ""):
        pid = uuid.uuid4().hex[:12]
    return {"id": pid, "name": name, "enabled": enabled, "rules": rules}


def load_intercept_state() -> dict:
    raw = _read_obj(_sec_path(INTERCEPT_FILE), {})
    if not isinstance(raw, dict):
        raw = {}
    policies = raw.get("policies") if isinstance(raw.get("policies"), list) else []
    sessions = raw.get("sessions") if isinstance(raw.get("sessions"), dict) else {}
    clean_p = [p for p in policies if isinstance(p, dict) and isinstance(p.get("rules"), list)][:POLICY_MAX]
    clean_s = {str(k)[:64]: str(v)[:32] for k, v in list(sessions.items())[:500]
               if isinstance(k, str) and isinstance(v, str)}
    return {"policies": clean_p, "sessions": clean_s}


def _save_intercept_state(state: dict) -> None:
    if not _write_obj(_sec_path(INTERCEPT_FILE), state):
        raise HTTPException(status_code=500, detail="拦截策略保存失败（数据目录不可写）")


def _find_policy(state: dict, pid: str):
    for p in state.get("policies", []):
        if isinstance(p, dict) and p.get("id") == pid:
            return p
    return None


def intercept_compile(policy: dict):
    """把策略规则编译为 [(regex, method_upper, rule)]；非法规则跳过。"""
    out = []
    if not isinstance(policy, dict):
        return out
    for rule in policy.get("rules") or []:
        if not isinstance(rule, dict):
            continue
        try:
            rx = _wildcard_regex(str(rule.get("url_pattern") or ""))
        except Exception:
            continue
        if not str(rule.get("url_pattern") or ""):
            continue
        out.append((rx, str(rule.get("method") or "").upper(), rule))
    return out


def intercept_match(policy: dict, url: str, method: str = "GET"):
    """按规则顺序返回首个命中的规则（未命中返回 None）。"""
    u = str(url or "")
    m = str(method or "GET").upper()
    for rx, rm, rule in intercept_compile(policy):
        if rm and rm != m:
            continue
        if rx.match(u):
            return rule
    return None


def _header_entries(raw):
    out = []
    if isinstance(raw, dict):
        for k, v in raw.items():
            out.append({"name": str(k), "value": str(v)})
    elif isinstance(raw, list):
        for it in raw:
            if isinstance(it, dict) and it.get("name") is not None:
                out.append({"name": str(it.get("name")), "value": str(it.get("value", ""))})
    return out


def build_paused_commands(rule: dict, params: dict) -> list:
    """根据命中规则与 Fetch.requestPaused 事件构造 CDP 命令列表（纯函数）。"""
    rid = str(params.get("requestId") or "")
    if not rid or not isinstance(rule, dict):
        return []
    action = rule.get("action")
    if action == "block":
        return [{"method": "Fetch.failRequest",
                 "params": {"requestId": rid, "errorReason": "BlockedByClient"}}]
    if action == "mock":
        headers = [{"name": "Content-Type",
                    "value": str(rule.get("content_type") or "text/plain; charset=utf-8")}]
        for k, v in (rule.get("headers") or {}).items():
            headers.append({"name": str(k), "value": str(v)})
        body = str(rule.get("body") or "").encode("utf-8")
        return [{"method": "Fetch.fulfillRequest",
                 "params": {"requestId": rid, "responseCode": int(rule.get("status") or 200),
                            "responseHeaders": headers,
                            "body": __import__("base64").b64encode(body).decode("ascii")}}]
    if action == "header":
        req = params.get("request") if isinstance(params.get("request"), dict) else {}
        merged = {}
        order = []
        for h in _header_entries(req.get("headers")):
            lk = h["name"].lower()
            if lk not in merged:
                order.append(lk)
            merged[lk] = h
        for k, v in (rule.get("headers") or {}).items():
            lk = str(k).lower()
            if lk not in merged:
                order.append(lk)
            merged[lk] = {"name": str(k), "value": str(v)}
        return [{"method": "Fetch.continueRequest",
                 "params": {"requestId": rid, "headers": [merged[k] for k in order]}}]
    # delay / 未知动作：无头放行
    return [{"method": "Fetch.continueRequest", "params": {"requestId": rid}}]


def _stat_add(sid: str, action: str) -> None:
    with _INTERCEPT_LOCK:
        st = _INTERCEPT_STATS.setdefault(sid, {"hits": 0, "by_action": {},
                                               "targets": 0, "last_ts": 0, "errors": 0})
        st["hits"] += 1
        st["by_action"][action] = st["by_action"].get(action, 0) + 1
        st["last_ts"] = int(time.time())


def _stat_set_targets(sid: str, n: int) -> None:
    with _INTERCEPT_LOCK:
        st = _INTERCEPT_STATS.setdefault(sid, {"hits": 0, "by_action": {},
                                               "targets": 0, "last_ts": 0, "errors": 0})
        st["targets"] = n


def handle_paused_event(ws, policy: dict, params: dict, sid: str = "") -> str:
    """处理一条 Fetch.requestPaused：命中规则按动作执行，未命中直接放行。返回处理结果。"""
    rid = str(params.get("requestId") or "")
    req = params.get("request") if isinstance(params.get("request"), dict) else {}
    if not rid:
        return "ignored"
    url = str(req.get("url") or "")
    method = str(req.get("method") or "GET").upper()
    rule = intercept_match(policy, url, method)
    if rule is None:
        # 必须带 id：CDP 把无 id 消息当作事件直接丢弃，暂停的请求会卡死标签页。
        ws.send(json.dumps({"id": next(_CDP_CMD_SEQ), "method": "Fetch.continueRequest",
                            "params": {"requestId": rid}}))
        return "passthrough"
    action = str(rule.get("action") or "")
    if action == "delay":
        try:
            ms = max(1, min(DELAY_MAX_MS, int(rule.get("delay_ms") or 0)))
        except (TypeError, ValueError):
            ms = 500
        time.sleep(ms / 1000.0)
    cmds = build_paused_commands(rule, params)
    for c in cmds:
        c["id"] = next(_CDP_CMD_SEQ)
        ws.send(json.dumps(c))
    if sid:
        _stat_add(sid, action)
    return action


class _TargetWorker(threading.Thread):
    """单个 page 标签的 Fetch 拦截循环（独立 CDP WS）。"""

    def __init__(self, sid: str, tid: str, ip: str, policy_ref: list):
        super().__init__(daemon=True)
        self.sid = sid
        self.tid = tid
        self.ip = ip
        self.policy_ref = policy_ref  # [policy] 共享引用，策略停用时清空
        self.stop_event = threading.Event()
        self.ws = None

    def run(self):
        import websocket
        url = f"ws://{self.ip}:9222/devtools/page/{self.tid}"
        try:
            ws = websocket.create_connection(url, timeout=2, suppress_origin=True)
        except Exception:
            return
        self.ws = ws
        try:
            try:
                ws.settimeout(0.8)
            except Exception:
                pass
            ws.send(json.dumps({"id": 1, "method": "Fetch.enable",
                                "params": {"patterns": [{"urlPattern": "*", "requestStage": "Request"}]}}))
            while not self.stop_event.is_set():
                pol = self.policy_ref[0] if self.policy_ref else None
                if not isinstance(pol, dict) or not pol.get("enabled", True):
                    break
                try:
                    raw = ws.recv()
                except Exception:
                    # 读超时继续循环；连接已断开（websocket-client 会置 connected=False）则退出
                    if self.stop_event.is_set():
                        break
                    if getattr(ws, "connected", False) is False:
                        break
                    continue
                if self.stop_event.is_set():
                    # recv 返回后再查一次：停止请求不能让刚收到的事件按旧策略处理
                    break
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue
                if isinstance(msg, dict) and msg.get("method") == "Fetch.requestPaused":
                    try:
                        handle_paused_event(ws, pol, msg.get("params") or {}, self.sid)
                    except Exception:
                        with _INTERCEPT_LOCK:
                            st = _INTERCEPT_STATS.setdefault(self.sid, {"hits": 0, "by_action": {},
                                                                        "targets": 0, "last_ts": 0,
                                                                        "errors": 0})
                            st["errors"] = int(st.get("errors") or 0) + 1
        except Exception:
            pass
        finally:
            try:
                ws.close()
            except Exception:
                pass
            self.ws = None


class _SessionRunner(threading.Thread):
    """按实例维护各 page 标签的拦截 worker，并跟踪目标增减。"""

    def __init__(self, sid: str, policy_id: str):
        super().__init__(daemon=True)
        self.sid = sid
        self.policy_id = policy_id
        self.stop_event = threading.Event()
        self.workers = {}  # tid -> _TargetWorker
        self.policy_ref = [None]

    def _policy(self):
        st = load_intercept_state()
        if st.get("sessions", {}).get(self.sid) != self.policy_id:
            return None
        p = _find_policy(st, self.policy_id)
        if not p or not p.get("enabled", True):
            return None
        return p

    def _list_targets(self):
        try:
            data = _m().cdp_http(self.sid, "/json/list", timeout=1.5)
        except Exception:
            return []
        out = []
        if isinstance(data, list):
            for t in data:
                if not isinstance(t, dict) or t.get("type") != "page":
                    continue
                tid = str(t.get("id") or "")
                if _TID_RE.match(tid):
                    out.append(tid)
        return out[:20]

    def run(self):
        while not self.stop_event.is_set():
            pol = self._policy()
            if pol is None:
                break
            self.policy_ref[0] = pol
            try:
                item = _m().get_instance(self.sid)
                ip = _m().container_ip_for_sid(self.sid, item) if item else ""
            except Exception:
                ip = ""
            tids = self._list_targets() if ip else []
            if self.stop_event.is_set():
                # 目标查询（最长 1.5s）期间可能已收到停止请求，不得再启动新 worker
                break
            alive = set(tids)
            for tid in list(self.workers):
                if tid not in alive:
                    w = self.workers.pop(tid)
                    w.stop_event.set()
            for tid in tids:
                w = self.workers.get(tid)
                if w is None or not w.is_alive():
                    nw = _TargetWorker(self.sid, tid, ip, self.policy_ref)
                    self.workers[tid] = nw
                    nw.start()
            # 只统计存活且已建立连接的 worker：连接失败的 worker 立即退出，
            # 若按字典条目数上报，快照会持续显示 targets>0 但实际没有任何拦截连接。
            _stat_set_targets(self.sid, sum(
                1 for w in self.workers.values() if w.is_alive() and w.ws is not None))
            self.stop_event.wait(INTERCEPT_REFRESH_SEC)
        self._cleanup_on_exit()

    def _cleanup_on_exit(self) -> None:
        for w in list(self.workers.values()):
            w.stop_event.set()
        self.policy_ref[0] = None
        # 只有自己仍是注册表里的 runner 时才清零统计；被新一代 runner 顶替后
        # 退出，不能把新代的 targets 抹掉。
        with _INTERCEPT_LOCK:
            if _INTERCEPT_RUNNERS.get(self.sid) is self:
                st = _INTERCEPT_STATS.get(self.sid)
                if isinstance(st, dict):
                    st["targets"] = 0


def _stop_runner(sid: str) -> None:
    with _RUNNER_LIFE_LOCK:
        with _INTERCEPT_LOCK:
            r = _INTERCEPT_RUNNERS.pop(sid, None)
        if r is not None:
            r.stop_event.set()
            if r.is_alive():
                try:
                    r.join(timeout=0.8)
                except Exception:
                    pass


def _start_runner(sid: str, pid: str) -> None:
    with _RUNNER_LIFE_LOCK:
        _stop_runner(sid)
        r = _SessionRunner(sid, pid)
        with _INTERCEPT_LOCK:
            _INTERCEPT_RUNNERS[sid] = r
            _INTERCEPT_STATS[sid] = {"hits": 0, "by_action": {}, "targets": 0, "last_ts": 0, "errors": 0}
        r.start()


def stop_all_intercept() -> None:
    """停止全部拦截会话线程（模块卸载 / 测试清理用）。"""
    with _INTERCEPT_LOCK:
        sids = list(_INTERCEPT_RUNNERS)
    for sid in sids:
        _stop_runner(sid)


def _session_payload(sid: str, pid: str, policies: dict) -> dict:
    with _INTERCEPT_LOCK:
        st = dict(_INTERCEPT_STATS.get(sid) or {})
        # by_action 必须同锁深拷贝，否则序列化时 hits 与 by_action 可能来自不同时间点
        st["by_action"] = dict(st.get("by_action") or {})
        runner = _INTERCEPT_RUNNERS.get(sid)
        alive = bool(runner and runner.is_alive())
    p = policies.get(pid) or {}
    return {"sid": sid, "policy_id": pid, "policy_name": p.get("name") or "",
            "active": alive, "targets": st.get("targets", 0), "hits": st.get("hits", 0),
            "by_action": st.get("by_action", {}), "errors": st.get("errors", 0),
            "last_ts": st.get("last_ts", 0)}


def intercept_snapshot() -> dict:
    st = load_intercept_state()
    pols = {p.get("id"): p for p in st["policies"] if isinstance(p, dict)}
    sessions = [_session_payload(sid, pid, pols) for sid, pid in st["sessions"].items()]
    return {
        "ok": True,
        "policies": [{"id": p.get("id"), "name": p.get("name"), "enabled": bool(p.get("enabled", True)),
                      "rules": p.get("rules") if isinstance(p.get("rules"), list) else []}
                     for p in st["policies"]],
        "sessions": sessions,
        "limits": {"policies": POLICY_MAX, "rules": RULES_PER_POLICY,
                   "body": MOCK_BODY_MAX, "delay_ms": DELAY_MAX_MS, "headers": HEADERS_MAX},
        "actions": list(INTERCEPT_ACTIONS), "methods": list(INTERCEPT_METHODS),
    }


async def api_intercept_get():
    return await _m().run_in_threadpool(intercept_snapshot)


async def api_intercept_policy_save(request: Request):
    body = await _m().parse_json_body(request)
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")
    st = load_intercept_state()
    pid = str(body.get("id") or "").strip()
    existing = _find_policy(st, pid) if pid else None
    if existing is None:
        if len(st["policies"]) >= POLICY_MAX:
            raise HTTPException(status_code=400, detail=f"最多保存 {POLICY_MAX} 条拦截策略")
        policy = _clean_policy(body)
    else:
        policy = _clean_policy(body, existing_id=pid)
    st["policies"] = [p for p in st["policies"] if p.get("id") != policy["id"]] + [policy]
    await _m().run_in_threadpool(_save_intercept_state, st)
    # 更新已挂载该策略的会话线程（使新规则即时生效）
    for sid, apid in st["sessions"].items():
        if apid == policy["id"]:
            _start_runner(sid, policy["id"])
    try:
        _m().audit("intercept.policy.save", detail=f"{policy['id']} {policy['name']} rules={len(policy['rules'])}")
    except Exception:
        pass
    return {"ok": True, "policy": policy, "policies": intercept_snapshot()["policies"]}


async def api_intercept_policy_delete(pid: str):
    st = load_intercept_state()
    if _find_policy(st, pid) is None:
        raise HTTPException(status_code=404, detail="拦截策略不存在")
    st["policies"] = [p for p in st["policies"] if p.get("id") != pid]
    detached = [sid for sid, apid in list(st["sessions"].items()) if apid == pid]
    for sid in detached:
        st["sessions"].pop(sid, None)
        _stop_runner(sid)
    await _m().run_in_threadpool(_save_intercept_state, st)
    try:
        _m().audit("intercept.policy.delete", detail=f"{pid} detached={len(detached)}")
    except Exception:
        pass
    return {"ok": True, "detached": detached}


async def api_intercept_session_put(sid: str, request: Request):
    body = await _m().parse_json_body(request)
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")
    pid = str(body.get("policy_id") or "").strip()
    st = load_intercept_state()
    if not pid:
        st["sessions"].pop(sid, None)
        _stop_runner(sid)
        await _m().run_in_threadpool(_save_intercept_state, st)
        return {"ok": True, "sid": sid, "detached": True}
    if _find_policy(st, pid) is None:
        raise HTTPException(status_code=404, detail="拦截策略不存在")
    if sid not in (_m().INSTANCES or {}):
        raise HTTPException(status_code=404, detail="实例不存在")
    p = _find_policy(st, pid)
    if not p.get("enabled", True):
        raise HTTPException(status_code=400, detail="该拦截策略已停用，请先启用")
    st["sessions"][sid] = pid
    await _m().run_in_threadpool(_save_intercept_state, st)
    _start_runner(sid, pid)
    try:
        _m().audit("intercept.attach", sid=sid, detail=f"policy={pid}")
    except Exception:
        pass
    pols = {p.get("id"): p for p in st["policies"]}
    return {"ok": True, "session": _session_payload(sid, pid, pols)}


async def api_intercept_session_delete(sid: str):
    st = load_intercept_state()
    had = st["sessions"].pop(sid, None)
    _stop_runner(sid)
    await _m().run_in_threadpool(_save_intercept_state, st)
    if had:
        try:
            _m().audit("intercept.detach", sid=sid, detail=f"policy={had}")
        except Exception:
            pass
    return {"ok": True, "sid": sid, "removed": bool(had)}


async def api_intercept_test(request: Request):
    """干跑：按策略（或临时 rules）判断某个 URL 是否命中，不接触浏览器。"""
    body = await _m().parse_json_body(request)
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")
    url = str(body.get("url") or "").strip()
    if not url or len(url) > 2000:
        raise HTTPException(status_code=400, detail="请填写 1–2000 字符的 URL")
    method = str(body.get("method") or "GET").upper()
    policy = None
    pid = str(body.get("policy_id") or "").strip()
    if pid:
        policy = _find_policy(load_intercept_state(), pid)
        if policy is None:
            raise HTTPException(status_code=404, detail="拦截策略不存在")
    else:
        raw_rules = body.get("rules")
        if raw_rules is None:
            raise HTTPException(status_code=400, detail="请提供 policy_id 或 rules")
        if not isinstance(raw_rules, list) or len(raw_rules) > RULES_PER_POLICY:
            raise HTTPException(status_code=400, detail=f"rules 需为不超过 {RULES_PER_POLICY} 条的数组")
        policy = {"rules": [_clean_rule(r, i) for i, r in enumerate(raw_rules)]}
    rule = intercept_match(policy, url, method)
    return {
        "ok": True, "matched": rule is not None, "rule": rule, "url": url, "method": method,
        "preview": build_paused_commands(rule, {"requestId": "preview", "request": {
            "url": url, "method": method, "headers": {}}}) if rule else [],
    }


# ---------------------------------------------------------------------------
# 32 敏感信息泄漏扫描
# ---------------------------------------------------------------------------

LEAK_MAX = 200
LEAK_TEXT_MAX = 32768
LEAK_DEFAULT_LIMIT = 600

LEAK_PATTERNS = [
    ("private_key", "私钥块", "high",
     re.compile(r"-----BEGIN [A-Z0-9 ]{0,20}PRIVATE KEY-----")),
    ("aws_ak", "AWS Access Key", "high", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("aliyun_ak", "阿里云 AccessKey", "high", re.compile(r"\bLTAI[0-9A-Za-z]{12,24}\b")),
    ("github_pat", "GitHub 令牌", "high", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}\b")),
    ("github_fine", "GitHub 细粒度令牌", "high", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{22,}\b")),
    ("openai_key", "OpenAI / 兼容接口密钥", "high", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}\b")),
    ("slack_token", "Slack 令牌", "high", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("google_api", "Google API Key", "high", re.compile(r"\bAIza[0-9A-Za-z_-]{30,40}\b")),
    ("jwt", "JWT 令牌", "high",
     re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")),
    ("bearer", "Bearer 凭据", "high", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{16,}")),
    ("url_cred", "URL 内嵌口令", "medium",
     re.compile(r"\b[a-z][a-z0-9+.-]{1,12}://[^/\s:@]{1,48}:[^/\s@]{1,64}@", re.I)),
    ("secret_kv", "疑似密钥键值", "medium",
     re.compile(r"(?i)\b(?:api[_-]?key|secret|token|password|passwd|pwd|access[_-]?key)"
                r"[\"']?\s*[:=]\s*[\"']?([A-Za-z0-9._~+/=-]{12,})")),
]


def _mask_preview(s: str) -> str:
    s = str(s or "")
    if len(s) <= 10:
        return "***"
    return s[:4] + "…" + s[-2:]


def _url_brief(url: str) -> str:
    """展示用 URL 摘要：去掉 query 与 URL 内嵌凭据（user:pass@）。"""
    try:
        p = urlsplit(str(url or ""))
        if p.scheme and p.hostname:
            net = p.hostname + (f":{p.port}" if p.port else "")
            return (p.scheme + "://" + net + (p.path or ""))[:110]
    except Exception:
        pass
    return str(url or "").split("?", 1)[0][:110]


def _scan_value(text, where: str, base: dict, findings: list, seen: set) -> None:
    if not text or len(findings) >= LEAK_MAX:
        return
    s = str(text)
    if len(s) > LEAK_TEXT_MAX:
        s = s[:LEAK_TEXT_MAX]
    for kind, label, severity, rx in LEAK_PATTERNS:
        for m in rx.finditer(s):
            snip = m.group(0)
            prev = _mask_preview(snip)
            key = (where, base.get("ref", ""), kind, prev, base.get("field", ""))
            if key in seen:
                continue
            seen.add(key)
            findings.append({
                "where": where, "ref": base.get("ref", ""), "title": base.get("title", ""),
                "sid": base.get("sid", ""), "ts": base.get("ts", 0),
                "kind": kind, "label": label, "severity": severity,
                "field": base.get("field", ""), "preview": prev,
                "pattern": m.re.pattern[:80],
            })
            if len(findings) >= LEAK_MAX:
                return


def _scan_capture_row(rec: dict, findings: list, seen: set) -> None:
    if not isinstance(rec, dict):
        return
    base = {"ref": "seq:" + str(rec.get("seq") or ""),
            "title": (str(rec.get("method") or "") + " " + _url_brief(rec.get("url") or ""))[:140],
            "sid": str(rec.get("sid") or ""), "ts": rec.get("ts") or 0}
    for field in ("url", "tab_url", "frame_url", "post_data"):
        _scan_value(rec.get(field), "capture", dict(base, field=field), findings, seen)
    for hname in ("req_headers", "resp_headers"):
        h = rec.get(hname)
        if isinstance(h, dict):
            for _k, v in h.items():
                _scan_value(v, "capture", dict(base, field=f"{hname}"), findings, seen)


def scan_leaks(capture_limit: int = LEAK_DEFAULT_LIMIT,
               audit_limit: int = LEAK_DEFAULT_LIMIT) -> dict:
    """扫描最近抓包与审计文本，返回脱敏后的发现列表与汇总。"""
    try:
        cap_limit = max(1, min(2000, int(capture_limit or LEAK_DEFAULT_LIMIT)))
    except (TypeError, ValueError):
        cap_limit = LEAK_DEFAULT_LIMIT
    try:
        aud_limit = max(1, min(2000, int(audit_limit or LEAK_DEFAULT_LIMIT)))
    except (TypeError, ValueError):
        aud_limit = LEAK_DEFAULT_LIMIT
    findings = []
    seen = set()
    cap_rows = []
    try:
        if __package__:
            from . import global_capture_core as gc
        else:
            import global_capture_core as gc
        cap_rows = gc.security_snapshot(cap_limit) or []
    except Exception:
        cap_rows = []
    aud_rows = []
    try:
        raw = _m().store_load("audit", [])
        if isinstance(raw, list):
            aud_rows = [r for r in raw[-aud_limit:] if isinstance(r, dict)][::-1]
    except Exception:
        aud_rows = []
    for rec in cap_rows:
        _scan_capture_row(rec, findings, seen)
        if len(findings) >= LEAK_MAX:
            break
    if len(findings) < LEAK_MAX:
        for idx, row in enumerate(aud_rows):
            base = {"ref": f"audit:{idx}", "title": str(row.get("action") or "")[:80],
                    "sid": str(row.get("sid") or ""), "ts": row.get("ts") or 0}
            for field in ("action", "detail", "sid"):
                _scan_value(row.get(field), "audit", dict(base, field=field), findings, seen)
            if len(findings) >= LEAK_MAX:
                break
    by_kind, by_sev = {}, {}
    labels = {k: (label, sev) for k, label, sev, _ in LEAK_PATTERNS}
    for f in findings:
        by_kind[f["kind"]] = by_kind.get(f["kind"], 0) + 1
        by_sev[f["severity"]] = by_sev.get(f["severity"], 0) + 1
    return {
        "ok": True, "scanned": {"capture": len(cap_rows), "audit": len(aud_rows)},
        "total": len(findings), "truncated": len(findings) >= LEAK_MAX,
        "by_kind": by_kind, "by_severity": by_sev, "findings": findings,
        "patterns": [{"id": k, "label": labels[k][0], "severity": labels[k][1]} for k in labels],
        "note": "结果只展示脱敏预览（前 4 位…后 2 位），不返回原始敏感串；仅扫描本机抓包与审计。",
    }


async def api_leak_scan(capture_limit: int = LEAK_DEFAULT_LIMIT,
                        audit_limit: int = LEAK_DEFAULT_LIMIT):
    return await _m().run_in_threadpool(scan_leaks, capture_limit, audit_limit)


# ---------------------------------------------------------------------------
# 34 TLS 证书校验报告
# ---------------------------------------------------------------------------

TLS_TIMEOUT_DEFAULT = 5.0
TLS_CHAIN_MAX = 10
_HOST_RE = re.compile(r"^[A-Za-z0-9.\-:\[\]_]{1,253}$")


def _parse_tls_target(target, port=None):
    """解析目标为 (host, port, timeout 缺省)；非法抛 400 中文原因。"""
    s = str(target or "").strip()
    if not s or len(s) > 300 or any(c in s for c in " \t\r\n"):
        raise HTTPException(status_code=400, detail="目标地址格式不正确（示例：example.com 或 https://example.com:443）")
    host = ""
    p = 443
    if "://" in s:
        try:
            parts = urlsplit(s)
        except Exception:
            raise HTTPException(status_code=400, detail="目标地址格式不正确")
        host = parts.hostname or ""
        if parts.port:
            p = parts.port
    else:
        try:
            parts = urlsplit("//" + s)
            host = parts.hostname or ""
            if parts.port:
                p = parts.port
        except Exception:
            raise HTTPException(status_code=400, detail="目标地址格式不正确")
    if port not in (None, ""):
        try:
            p = int(port)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="端口必须是 1–65535 的整数")
    if not host or not _HOST_RE.match(host):
        raise HTTPException(status_code=400, detail="目标主机名不合法")
    if not (1 <= p <= 65535):
        raise HTTPException(status_code=400, detail="端口需在 1–65535 之间")
    return host.strip("[]"), p


def _cert_name(seq) -> str:
    if not seq or not isinstance(seq, (list, tuple)):
        return ""
    parts = []
    for rdn in seq:
        try:
            for pair in rdn:
                if isinstance(pair, (list, tuple)) and len(pair) == 2:
                    parts.append(f"{pair[0]}={pair[1]}")
        except Exception:
            continue
    return ", ".join(parts)[:200]


def _cert_ts(val) -> int:
    if not val:
        return 0
    try:
        return int(ssl.cert_time_to_seconds(val))
    except Exception:
        return 0


def _decode_cert_der(der: bytes) -> dict:
    """DER → {sha256, subject, issuer, not_before, not_after}；解析失败只保留指纹。"""
    out = {"sha256": hashlib.sha256(der).hexdigest(), "subject": "", "issuer": "",
           "not_before": 0, "not_after": 0}
    try:
        pem = ssl.DER_cert_to_PEM_cert(der)
        fd, name = tempfile.mkstemp(suffix=".pem")
        try:
            with os.fdopen(fd, "w", encoding="ascii") as f:
                f.write(pem)
            info = ssl._ssl._test_decode_cert(name) or {}  # CPython 私有但无第三方依赖
            out["subject"] = _cert_name(info.get("subject"))
            out["issuer"] = _cert_name(info.get("issuer"))
            out["not_before"] = _cert_ts(info.get("notBefore"))
            out["not_after"] = _cert_ts(info.get("notAfter"))
        finally:
            try:
                os.unlink(name)
            except Exception:
                pass
    except Exception:
        pass
    return out


def build_tls_report(host: str, port: int, *, leaf: dict, chain: list,
                     verified: bool, verify_error: str, tls_version: str,
                     cipher: str, now: float = None) -> dict:
    """纯函数：由采集到的证书信息生成报告与风险提示（便于单测）。"""
    now = time.time() if now is None else float(now)
    leaf = leaf if isinstance(leaf, dict) else {}
    subject = str(leaf.get("subject") or "")
    issuer = str(leaf.get("issuer") or "")
    not_after = int(leaf.get("not_after") or 0)
    not_before = int(leaf.get("not_before") or 0)
    days_left = int((not_after - now) // 86400) if not_after else None
    self_signed = bool(subject and issuer and subject == issuer)
    warnings = []
    verr = str(verify_error or "")
    if verr:
        if "expired" in verr.lower():
            warnings.append("证书已过期：" + verr)
        else:
            warnings.append("证书校验未通过：" + verr)
    if self_signed:
        warnings.append("自签名证书（颁发者与主体相同）")
    if days_left is not None and days_left < 0 and not any("过期" in w for w in warnings):
        warnings.append("证书已过期")
    elif days_left is not None and 0 <= days_left < 30:
        warnings.append(f"证书将在 {days_left} 天内过期")
    if tls_version and tls_version in ("SSLv3", "TLSv1", "TLSv1.1"):
        warnings.append("TLS 协议版本过旧：" + tls_version)
    if not verified and not verr:
        warnings.append("未能完成证书链校验")
    return {
        "ok": True, "host": host, "port": port, "verified": bool(verified),
        "verify_error": verr[:200], "tls_version": tls_version or "",
        "cipher": cipher or "", "subject": subject, "issuer": issuer,
        "not_before": not_before, "not_after": not_after, "days_left": days_left,
        "self_signed": self_signed,
        "chain": [c for c in (chain or []) if isinstance(c, dict)][:TLS_CHAIN_MAX],
        "chain_len": len(chain or []), "warnings": warnings,
        "checked_at": int(now),
    }


def _tls_handshake(host: str, port: int, timeout: float, verify: bool) -> dict:
    ctx = ssl.create_default_context() if verify else ssl._create_unverified_context()
    with socket.create_connection((host, port), timeout=timeout) as raw:
        with ctx.wrap_socket(raw, server_hostname=host) as ss:
            version = ss.version() or ""
            c = ss.cipher()
            cipher = f"{c[0]} ({c[1]}, {c[2]}位)" if c else ""
            peer = ss.getpeercert() or {}
            certs = []
            try:
                unver = ss.get_unverified_chain() if hasattr(ss, "get_unverified_chain") else []
            except Exception:
                unver = []
            for cert in unver or []:
                try:
                    der = cert.public_bytes() if hasattr(cert, "public_bytes") else b""
                except Exception:
                    der = b""
                if der:
                    certs.append(_decode_cert_der(der))
            leaf = certs[0] if certs else {}
            if not leaf:
                der = ss.getpeercert(binary_form=True) or b""
                if der:
                    leaf = _decode_cert_der(der)
            if not leaf and peer:
                leaf = {"sha256": "", "subject": _cert_name(peer.get("subject")),
                        "issuer": _cert_name(peer.get("issuer")),
                        "not_before": _cert_ts(peer.get("notBefore")),
                        "not_after": _cert_ts(peer.get("notAfter"))}
            return {"leaf": leaf, "chain": certs or ([leaf] if leaf else []),
                    "tls_version": version, "cipher": cipher}
    return {}


def tls_inspect(target, port=None, timeout=TLS_TIMEOUT_DEFAULT) -> dict:
    """对目标主机做 TLS 握手并返回证书报告（失败也返回结构化结果，不抛网络异常）。"""
    host, p = _parse_tls_target(target, port)
    try:
        tmo = max(1.0, min(15.0, float(timeout)))
    except (TypeError, ValueError):
        tmo = TLS_TIMEOUT_DEFAULT
    verify_error = ""
    data = None
    verified = False
    try:
        data = _tls_handshake(host, p, tmo, True)
        verified = True
    except ssl.SSLCertVerificationError as e:
        verify_error = str(getattr(e, "verify_message", "") or e)[:200]
    except (ssl.SSLError, socket.timeout, TimeoutError, OSError) as e:
        return {"ok": False, "host": host, "port": p, "verified": False,
                "error": ("连接失败：" + str(e))[:200], "warnings": [],
                "checked_at": int(time.time())}
    if data is None:
        try:
            data = _tls_handshake(host, p, tmo, False)
        except (ssl.SSLError, socket.timeout, TimeoutError, OSError) as e:
            return {"ok": False, "host": host, "port": p, "verified": False,
                    "error": ("TLS 握手失败：" + (verify_error or str(e)))[:200],
                    "warnings": ["证书校验未通过：" + verify_error] if verify_error else [],
                    "checked_at": int(time.time())}
    if not data:
        return {"ok": False, "host": host, "port": p, "verified": False,
                "error": "未获取到证书信息", "warnings": [], "checked_at": int(time.time())}
    report = build_tls_report(
        host, p, leaf=data.get("leaf") or {}, chain=data.get("chain") or [],
        verified=verified, verify_error=verify_error,
        tls_version=data.get("tls_version") or "", cipher=data.get("cipher") or "")
    try:
        _m().audit("tls.inspect", detail=f"{host}:{p} verified={verified} err={verify_error[:60]}")
    except Exception:
        pass
    return report


async def api_tls_inspect(request: Request):
    body = await _m().parse_json_body(request)
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")
    return await _m().run_in_threadpool(tls_inspect, body.get("target") or body.get("host"),
                                        body.get("port"), body.get("timeout", TLS_TIMEOUT_DEFAULT))


# ---------------------------------------------------------------------------
# 35 审计日志哈希链
# ---------------------------------------------------------------------------

AUDIT_GENESIS = "0" * 64
AUDIT_ANCHOR_FILE = "audit_anchor.json"
_AUDIT_ANCHOR_LOCK = threading.Lock()


def audit_hash(prev: str, row: dict) -> str:
    r = row if isinstance(row, dict) else {}
    payload = json.dumps(
        [r.get("ts"), str(r.get("action") or ""), str(r.get("sid") or ""),
         str(r.get("host") or ""), str(r.get("detail") or "")],
        ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256((str(prev) + "|" + payload).encode("utf-8")).hexdigest()


def build_audit_chain(rows) -> list:
    """返回 [{index, prev, hash, row}]；非法元素按空对象参与哈希。"""
    out = []
    prev = AUDIT_GENESIS
    for i, r in enumerate(rows if isinstance(rows, list) else []):
        rr = r if isinstance(r, dict) else {}
        h = audit_hash(prev, rr)
        out.append({"index": i, "prev": prev, "hash": h, "row": rr})
        prev = h
    return out


def _anchor_path():
    try:
        base = Path(_m().STORE_FILES["audit"]).parent
    except Exception:
        base = Path(_m().DATA_DIR)
    return base / AUDIT_ANCHOR_FILE


def audit_anchor_after_write(rows) -> None:
    """审计写入后同步锚点：常规追加走增量，裁剪 / 乱序时整链重算。"""
    try:
        rows = rows if isinstance(rows, list) else []
        path = _anchor_path()
        with _AUDIT_ANCHOR_LOCK:
            anchor = _read_obj(path, {})
            prev_count = anchor.get("count") if isinstance(anchor, dict) else None
            prev_tip = anchor.get("tip") if isinstance(anchor, dict) else ""
            if (isinstance(prev_count, int) and prev_count >= 0 and
                    prev_count + 1 == len(rows) and isinstance(prev_tip, str) and len(prev_tip) == 64):
                tip = audit_hash(prev_tip, rows[-1] if rows else {})
            else:
                tip = AUDIT_GENESIS
                for r in rows:
                    tip = audit_hash(tip, r if isinstance(r, dict) else {})
            _write_obj(path, {"count": len(rows), "tip": tip, "updated": time.time()})
    except Exception:
        pass


def audit_anchor_reset() -> None:
    try:
        with _AUDIT_ANCHOR_LOCK:
            _write_obj(_anchor_path(), {"count": 0, "tip": AUDIT_GENESIS, "updated": time.time()})
    except Exception:
        pass


def audit_chain_snapshot(rows=None) -> dict:
    if rows is None:
        try:
            rows = _m().store_load("audit", [])
        except Exception:
            rows = []
    rows = rows if isinstance(rows, list) else []
    entries = build_audit_chain(rows)
    count = len(entries)
    tip = entries[-1]["hash"] if entries else AUDIT_GENESIS
    path = _anchor_path()
    with _AUDIT_ANCHOR_LOCK:
        anchor = _read_obj(path, None)
        if isinstance(anchor, dict) and isinstance(anchor.get("tip"), str):
            match = (anchor.get("count") == count and anchor.get("tip") == tip)
            anchor_state = "match" if match else "mismatch"
            anchor_ok = match
            anchor_count = anchor.get("count")
        else:
            _write_obj(path, {"count": count, "tip": tip, "updated": time.time()})
            anchor_state = "initialized"
            anchor_ok = True
            anchor_count = count
    return {
        "ok": True, "algo": "sha256", "genesis": AUDIT_GENESIS, "count": count,
        "tip": tip, "anchor_ok": anchor_ok, "anchor_state": anchor_state,
        "anchor_count": anchor_count, "checked_at": int(time.time()),
    }


def _audit_verify_sync() -> dict:
    return audit_chain_snapshot()


async def api_audit_verify():
    return await _m().run_in_threadpool(_audit_verify_sync)


def audit_export_payload() -> dict:
    try:
        rows = _m().store_load("audit", [])
    except Exception:
        rows = []
    rows = rows if isinstance(rows, list) else []
    entries = build_audit_chain(rows)
    out_rows = []
    for e in entries:
        r = e["row"]
        out_rows.append({
            "index": e["index"], "ts": r.get("ts"), "action": r.get("action"),
            "sid": r.get("sid"), "host": r.get("host"), "detail": r.get("detail"),
            "prev": e["prev"], "hash": e["hash"],
        })
    payload = {
        "format": "cdp-audit-chain", "version": 1, "algo": "sha256",
        "genesis": AUDIT_GENESIS, "exported_at": int(time.time()),
        "count": len(out_rows), "tip": out_rows[-1]["hash"] if out_rows else AUDIT_GENESIS,
        "verify": "hash = sha256(prev + '|' + json([ts, action, sid, host, detail]))",
        "rows": out_rows,
    }
    try:
        _m().audit("audit.export", detail=f"count={len(out_rows)}")
    except Exception:
        pass
    return payload


async def api_audit_export():
    return await _m().run_in_threadpool(audit_export_payload)


# ---------------------------------------------------------------------------
# 36 自定义脱敏规则
# ---------------------------------------------------------------------------

REDACT_FILE = "redact_rules.json"
REDACT_MAX = 50
REDACT_NAME_MAX = 30
REDACT_PATTERN_MAX = 160
REDACT_REPL_MAX = 40
REDACT_PREVIEW_MAX = 20000

_REDACT_LOCK = threading.Lock()
_REDACT_CACHE = {"sig": None, "compiled": [], "path": "", "checked": 0.0}


def _clean_redact_rule(raw, existing_id: str = "") -> dict:
    if not isinstance(raw, dict):
        raise HTTPException(status_code=400, detail="规则必须是 JSON 对象")
    name = str(raw.get("name") or "").strip()[:REDACT_NAME_MAX]
    if not name:
        raise HTTPException(status_code=400, detail="规则名称不能为空")
    pattern = str(raw.get("pattern") or "")
    if not pattern or len(pattern) > REDACT_PATTERN_MAX:
        raise HTTPException(status_code=400,
                            detail=f"正则表达式长度需为 1–{REDACT_PATTERN_MAX} 个字符")
    try:
        rx = re.compile(pattern)
    except re.error as e:
        raise HTTPException(status_code=400, detail=f"正则表达式无效：{e}")
    try:
        if rx.match("") is not None:
            raise HTTPException(status_code=400,
                                detail="正则表达式不应匹配空字符串（会改写全部文本）")
    except HTTPException:
        raise
    except Exception:
        pass
    repl = raw.get("replacement")
    repl = "***" if repl is None or repl == "" else str(repl)
    if len(repl) > REDACT_REPL_MAX or "\x00" in repl:
        raise HTTPException(status_code=400, detail=f"替换文本最多 {REDACT_REPL_MAX} 个字符")
    try:
        rx.sub(repl, "sample")
    except re.error as e:
        raise HTTPException(status_code=400, detail=f"替换文本不合法：{e}")
    enabled = raw.get("enabled")
    enabled = True if enabled is None else bool(enabled)
    rid = str(existing_id or raw.get("id") or "").strip()[:32]
    if not re.match(r"^[A-Za-z0-9_-]{1,32}$", rid or ""):
        rid = uuid.uuid4().hex[:10]
    return {"id": rid, "name": name, "pattern": pattern, "replacement": repl,
            "enabled": enabled}


def load_redact_rules() -> list:
    raw = _read_obj(_sec_path(REDACT_FILE), {})
    rules = raw.get("rules") if isinstance(raw, dict) else []
    out = []
    if isinstance(rules, list):
        for r in rules[:REDACT_MAX]:
            if isinstance(r, dict) and r.get("pattern"):
                out.append(r)
    return out


def _save_redact_rules(rules: list) -> None:
    if not _write_obj(_sec_path(REDACT_FILE), {"rules": rules[:REDACT_MAX]}):
        raise HTTPException(status_code=500, detail="脱敏规则保存失败（数据目录不可写）")
    with _REDACT_LOCK:
        _REDACT_CACHE["sig"] = None


def _compiled_redact_rules():
    """带缓存（按文件 mtime/size）的已启用规则：[(rule, compiled)]。

    同路径 1 秒内不重复 stat（每条抓包记录会多次调用）；保存规则时主动失效缓存。
    """
    path = _sec_path(REDACT_FILE)
    pstr = str(path)
    now = time.time()
    with _REDACT_LOCK:
        if (_REDACT_CACHE["sig"] is not None and _REDACT_CACHE.get("path") == pstr
                and now - float(_REDACT_CACHE.get("checked") or 0) < 1.0):
            return _REDACT_CACHE["compiled"]
    try:
        st = os.stat(path)
        sig = (pstr, st.st_mtime_ns, st.st_size)
    except OSError:
        sig = (pstr, 0, 0)
    with _REDACT_LOCK:
        if _REDACT_CACHE["sig"] == sig and _REDACT_CACHE.get("path") == pstr:
            _REDACT_CACHE["checked"] = now
            return _REDACT_CACHE["compiled"]
    compiled = []
    for r in load_redact_rules():
        if not isinstance(r, dict) or r.get("enabled") is False:
            continue
        try:
            rx = re.compile(str(r.get("pattern") or ""))
            repl = str(r.get("replacement") if r.get("replacement") is not None else "***")
            rx.sub(repl, "sample")
        except re.error:
            continue
        if not rx.pattern:
            continue
        compiled.append((r, rx, repl))
    with _REDACT_LOCK:
        _REDACT_CACHE["sig"] = sig
        _REDACT_CACHE["path"] = pstr
        _REDACT_CACHE["checked"] = now
        _REDACT_CACHE["compiled"] = compiled
    return compiled


def has_redact_rules() -> bool:
    return bool(_compiled_redact_rules())


def redact_text(text):
    """应用全部启用的自定义脱敏规则；无规则时原样返回（零正则开销）。"""
    if text is None:
        return text
    s = text if isinstance(text, str) else str(text)
    rules = _compiled_redact_rules()
    if not rules or not s:
        return s
    out = s
    for _r, rx, repl in rules:
        try:
            out = rx.sub(repl, out)
        except Exception:
            continue
    return out


def redact_rows(rows):
    """对审计行做展示脱敏（返回新字典，不改原对象）；无规则时原样返回。"""
    if not isinstance(rows, list):
        return rows
    if not _compiled_redact_rules():
        return rows
    out = []
    for r in rows:
        if not isinstance(r, dict):
            out.append(r)
            continue
        rr = dict(r)
        for k in ("action", "sid", "host", "detail"):
            if isinstance(rr.get(k), str):
                rr[k] = redact_text(rr[k])
        out.append(rr)
    return out


def redact_preview(text) -> dict:
    s = str(text or "")
    if len(s) > REDACT_PREVIEW_MAX:
        s = s[:REDACT_PREVIEW_MAX]
    out = s
    hits = []
    total = 0
    for r, rx, repl in _compiled_redact_rules():
        try:
            new, n = rx.subn(repl, out)
        except Exception:
            continue
        if n:
            hits.append({"id": r.get("id"), "name": r.get("name") or "", "count": n})
            total += n
            out = new
    return {"ok": True, "text": out, "total": total, "hits": hits,
            "truncated": len(str(text or "")) > REDACT_PREVIEW_MAX}


def redact_rules_payload() -> dict:
    rules = load_redact_rules()
    return {
        "ok": True, "rules": rules,
        "limits": {"rules": REDACT_MAX, "pattern": REDACT_PATTERN_MAX,
                   "replacement": REDACT_REPL_MAX, "name": REDACT_NAME_MAX,
                   "preview": REDACT_PREVIEW_MAX},
        "builtin": [
            {"id": "headers", "label": "敏感请求/响应头", "desc": "Authorization / Cookie / Set-Cookie / X-API-Key 等默认显示为 ***"},
            {"id": "secret_kv", "label": "键值凭据", "desc": "token= / api_key: / password= / Bearer xxx 等在审计写入时掩码"},
            {"id": "ws", "label": "WebSocket 帧", "desc": "Bearer 与 JSON 中 password / token / secret / api_key 字段掩码"},
        ],
        "note": "自定义规则在默认脱敏之后追加执行，作用于抓包对外输出、审计写入与审计展示；不会改写已落盘的历史抓包。",
    }


async def api_redact_rules_get():
    return await _m().run_in_threadpool(redact_rules_payload)


async def api_redact_rule_save(request: Request):
    body = await _m().parse_json_body(request)
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")
    rules = load_redact_rules()
    rid = str(body.get("id") or "").strip()
    existing = next((r for r in rules if isinstance(r, dict) and r.get("id") == rid), None) if rid else None
    rule = _clean_redact_rule(body, existing.get("id") if existing else "")
    if existing is None and len(rules) >= REDACT_MAX:
        raise HTTPException(status_code=400, detail=f"最多保存 {REDACT_MAX} 条脱敏规则")
    rules = [r for r in rules if not (isinstance(r, dict) and r.get("id") == rule["id"])] + [rule]
    await _m().run_in_threadpool(_save_redact_rules, rules)
    try:
        _m().audit("redact.rule.save", detail=f"{rule['id']} {rule['name']}")
    except Exception:
        pass
    return {"ok": True, "rule": rule, "rules": load_redact_rules()}


async def api_redact_rule_delete(rid: str):
    rules = load_redact_rules()
    keep = [r for r in rules if not (isinstance(r, dict) and r.get("id") == rid)]
    if len(keep) == len(rules):
        raise HTTPException(status_code=404, detail="脱敏规则不存在")
    await _m().run_in_threadpool(_save_redact_rules, keep)
    try:
        _m().audit("redact.rule.delete", detail=str(rid)[:32])
    except Exception:
        pass
    return {"ok": True, "removed": True, "rules": keep}


async def api_redact_preview(request: Request):
    body = await _m().parse_json_body(request)
    text = body.get("text") if isinstance(body, dict) else ""
    return await _m().run_in_threadpool(redact_preview, text)


# ---------------------------------------------------------------------------
# 路由注册
# ---------------------------------------------------------------------------

def register(app):
    app.add_api_route("/api/auth/lockouts", api_auth_lockouts, methods=["GET"])
    app.add_api_route("/api/auth/lockouts/{host}", api_auth_unlock, methods=["DELETE"])
    app.add_api_route("/api/intercept", api_intercept_get, methods=["GET"])
    app.add_api_route("/api/intercept/policies", api_intercept_policy_save, methods=["POST"])
    app.add_api_route("/api/intercept/policies/{pid}", api_intercept_policy_delete, methods=["DELETE"])
    app.add_api_route("/api/intercept/sessions/{sid}", api_intercept_session_put, methods=["PUT"])
    app.add_api_route("/api/intercept/sessions/{sid}", api_intercept_session_delete, methods=["DELETE"])
    app.add_api_route("/api/intercept/test", api_intercept_test, methods=["POST"])
    app.add_api_route("/api/leak-scan", api_leak_scan, methods=["GET"])
    app.add_api_route("/api/tls/inspect", api_tls_inspect, methods=["POST"])
    app.add_api_route("/api/audit/verify", api_audit_verify, methods=["GET"])
    app.add_api_route("/api/audit/export", api_audit_export, methods=["GET"])
    app.add_api_route("/api/redact/rules", api_redact_rules_get, methods=["GET"])
    app.add_api_route("/api/redact/rules", api_redact_rule_save, methods=["POST"])
    app.add_api_route("/api/redact/rules/{rid}", api_redact_rule_delete, methods=["DELETE"])
    app.add_api_route("/api/redact/preview", api_redact_preview, methods=["POST"])
