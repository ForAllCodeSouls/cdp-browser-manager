"""多主机与权限（清单 25–30）。

- 主机分组与标签（25）：DATA_DIR/host_meta.json 存 {host_id: {group, tags}}，
  并入 GET /api/hosts；PUT /api/hosts/{id}/meta 修改（分组 ≤30 字、标签 ≤8 个）。
- 跨主机统一搜索（26）：GET /api/search?q= 聚合 主机（含全部已接入远端）/
  实例 / 抓包 / 审计 / 片段；多关键字空格分隔取交集；单源异常只记 errors 不拖垮整次搜索。
  实例、抓包、审计为本机数据；远端实例由面板用已聚合列表补齐（与侧栏一致）。
- 主机延迟与拓扑（27）：GET /api/hosts/topology 并发探测各远端 /api/health 与
  /api/instances/count，记录最近 20 次采样的在线率、平均/最大往返延迟与实例分布；
  结果带 TTL 缓存（HOST_TOPO_TTL 默认 5 秒），?force=1 跳过缓存。
- 分级角色权限（28）：admin / operator / viewer。API_KEY 为 admin；
  OPERATOR_KEYS / VIEWER_KEYS（逗号分隔）为静态角色密钥；LINK_TOKENS 支持 role 字段
  （默认 admin 兼容旧数据）；票据（/api/ticket）继承换票凭据的角色。
  viewer 只读（仅 GET/HEAD/OPTIONS，/api/ticket 除外）；operator 禁止管理员操作
  （主机增删改、接入令牌、分享、保险库、风险策略、清审计、恢复配置）。
  未设置 API_KEY 的部署角色恒为 admin，行为零变化。
- 高危操作白名单与二次审批（29）：risk_policy.json 的 require 列表决定哪些高危
  操作需要二次确认（audit.clear / sniff.clear / exec_history.clear /
  instances.stop_all / config.restore / hosts.delete）。请求前先 POST
  /api/approval/request 取一次性审批码（120 秒、绑定动作与目标、最多试 5 次），
  高危接口通过 X-Approval-Id + X-Approval-Code 头校验；缺失或无效返回 428
  {"approval_required": true}。仅单操作员确认码，不是双人审批。
- 按主机差异化偏好（30）：偏好白名单扩展 hostPrefs（新建实例默认：内核/启动器/
  伪装/时区）与 hostGroupsCollapsed（主机分组折叠），由 monitor_core 校验落盘。

所有落盘走 DATA_DIR 下的独立 JSON、原子替换（tmp + os.replace）并带条数上限。
"""

import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import threading
import time
from collections import deque
from pathlib import Path

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

if __package__:
    from .deps import get_deps, fallback_main
else:
    from deps import get_deps, fallback_main

REQUIRED_DEPS = (
    "API_KEY", "LINK_TOKENS", "OPERATOR_KEYS", "VIEWER_KEYS", "_STORE_LOCK",
    "DATA_DIR", "REMOTE_HOSTS", "LOCK", "INSTANCES", "audit", "log",
    "parse_json_body", "remote_request", "run_in_threadpool", "store_load",
    "ticket_role",
)


def _m():
    deps = get_deps(sys.modules[__name__])
    if deps is not None:
        return deps
    return fallback_main(__name__)


# ---------------------------------------------------------------------------
# 常量与上限
# ---------------------------------------------------------------------------

ROLES = ("admin", "operator", "viewer")
ROLE_LABELS = {"admin": "管理员", "operator": "操作员", "viewer": "观察员"}

# operator 禁止的管理员写操作：(方法, 路径前缀)。前缀匹配 path == prefix 或 prefix + "/..."。
ADMIN_ONLY_WRITES = (
    ("POST", "/api/link/token"), ("DELETE", "/api/link/token"),
    ("POST", "/api/hosts"), ("PUT", "/api/hosts"), ("DELETE", "/api/hosts"),
    ("POST", "/api/share"),
    ("DELETE", "/api/auth/lockouts"), ("POST", "/api/share/renew"),
    ("POST", "/api/config/import"),
    ("DELETE", "/api/audit"),
    ("POST", "/api/risk-policy"),
    ("POST", "/api/vault"), ("PUT", "/api/vault"), ("DELETE", "/api/vault"),
)

HOST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
HOST_META_MAX = 500
HOST_GROUP_MAX = 30
HOST_TAGS_MAX = 8
HOST_TAG_LEN = 20

SEARCH_Q_MAX = 80
SEARCH_LIMIT_MAX = 20
SEARCH_LIMIT_DEFAULT = 8
SEARCH_TYPES = ("hosts", "instances", "capture", "audit", "snippets")

TOPO_TTL = max(1.0, float(os.environ.get("HOST_TOPO_TTL", "5")))
TOPO_TIMEOUT = max(0.5, float(os.environ.get("HOST_TOPO_TIMEOUT", "3")))
TOPO_HISTORY_MAX = 20
TOPO_WORKERS = 4

HIGH_RISK_ACTIONS = (
    {"id": "audit.clear", "label": "清空审计日志", "desc": "删除全部操作审计记录，不可恢复"},
    {"id": "sniff.clear", "label": "清空抓包缓冲", "desc": "清空全局抓包的请求环形缓冲"},
    {"id": "exec_history.clear", "label": "清空执行历史", "desc": "删除批量/定时/动作/触发器的执行历史"},
    {"id": "instances.stop_all", "label": "停止全部实例", "desc": "停止本机所有运行中的浏览器实例"},
    {"id": "config.restore", "label": "恢复配置备份", "desc": "用导入的备份覆盖当前配置与数据文件"},
    {"id": "hosts.delete", "label": "删除远程主机", "desc": "移除远程主机接入关系（可选纳入审批）"},
)
HIGH_RISK_LABELS = {a["id"]: a["label"] for a in HIGH_RISK_ACTIONS}
HIGH_RISK_DESCS = {a["id"]: a["desc"] for a in HIGH_RISK_ACTIONS}
DEFAULT_REQUIRE = (
    "audit.clear", "sniff.clear", "exec_history.clear", "instances.stop_all", "config.restore",
)
ADMIN_ONLY_ACTIONS = {"audit.clear", "config.restore"}

PROOF_TTL = max(30, min(600, int(os.environ.get("APPROVAL_TTL", "120") or 120)))
APPROVAL_MAX = 200
APPROVAL_TRIES = 5

_io_lock = threading.RLock()
_approval_lock = threading.Lock()
_APPROVALS: "dict[str, dict]" = {}


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def _cred_from_request(request) -> str:
    cred = request.headers.get("x-api-key", "") if request is not None else ""
    if not cred and request is not None:
        cred = request.query_params.get("ticket", "") or request.query_params.get("key", "")
    return cred


def _data_path(name: str) -> Path:
    return Path(_m().DATA_DIR) / name


def _read_obj(name: str) -> dict:
    try:
        raw = json.loads(_data_path(name).read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def _write_obj(name: str, obj) -> bool:
    try:
        p = _data_path(name)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, p)
        return True
    except Exception as e:
        try:
            _m().log.warning("写入 %s 失败: %s", name, e)
        except Exception:
            pass
        return False


# ---------------------------------------------------------------------------
# 25. 主机分组与标签
# ---------------------------------------------------------------------------

def _clean_group(value) -> str:
    return str(value or "").strip()[:HOST_GROUP_MAX]


def _clean_tags(value) -> list:
    if isinstance(value, str):
        parts = re.split(r"[,，\s]+", value)
    elif isinstance(value, (list, tuple)):
        parts = list(value)
    else:
        parts = []
    out = []
    for p in parts:
        if not isinstance(p, (str, int, float)):
            continue
        tag = str(p).strip()[:HOST_TAG_LEN]
        if tag and tag not in out:
            out.append(tag)
        if len(out) >= HOST_TAGS_MAX:
            break
    return out


def _meta_all() -> dict:
    """读取并规整 host_meta.json，丢弃空项与畸形条目。"""
    raw = _read_obj("host_meta.json")
    out = {}
    for hid, v in list(raw.items())[:HOST_META_MAX]:
        if not isinstance(hid, str) or not isinstance(v, dict):
            continue
        group = _clean_group(v.get("group"))
        tags = _clean_tags(v.get("tags"))
        if group or tags:
            out[hid] = {"group": group, "tags": tags}
    return out


def host_meta(host_id: str) -> dict:
    """单个主机的分组/标签（未设置返回空值）。"""
    item = _meta_all().get(str(host_id or ""))
    if not item:
        return {"group": "", "tags": []}
    return {"group": item["group"], "tags": list(item["tags"])}


def _valid_host_id(host_id: str) -> bool:
    return host_id == "local" or bool(HOST_ID_RE.match(host_id or ""))


def _host_exists(host_id: str) -> bool:
    if host_id == "local":
        return True
    try:
        return any(isinstance(h, dict) and h.get("id") == host_id for h in (_m().REMOTE_HOSTS or []))
    except Exception:
        return False


def save_host_meta(host_id: str, body: dict) -> dict:
    host_id = str(host_id or "").strip()
    if not _valid_host_id(host_id):
        raise HTTPException(status_code=400, detail="主机标识不合法")
    if not _host_exists(host_id):
        raise HTTPException(status_code=404, detail=f"未知主机: {host_id}")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="请求体必须是对象")
    group = _clean_group(body.get("group"))
    tags = _clean_tags(body.get("tags"))
    with _io_lock:
        all_meta = _meta_all()
        if group or tags:
            if host_id not in all_meta and len(all_meta) >= HOST_META_MAX:
                raise HTTPException(status_code=400, detail="主机元数据条目已达上限")
            all_meta[host_id] = {"group": group, "tags": tags}
        else:
            all_meta.pop(host_id, None)
        if not _write_obj("host_meta.json", all_meta):
            raise HTTPException(status_code=500, detail="主机分组保存失败（数据目录不可写）")
    _m().audit("host.meta", detail=f"{host_id} 分组={group or '-'} 标签={len(tags)}")
    return {"ok": True, "host_id": host_id, "group": group, "tags": tags}


def drop_host_meta(host_id: str) -> bool:
    """主机被移除时清掉其分组/标签（存在才写盘）。"""
    host_id = str(host_id or "")
    with _io_lock:
        all_meta = _meta_all()
        if host_id not in all_meta:
            return False
        all_meta.pop(host_id, None)
        return _write_obj("host_meta.json", all_meta)


async def api_host_meta_put(host_id: str, request: Request):
    body = await _m().parse_json_body(request)
    return save_host_meta(host_id, body)


# ---------------------------------------------------------------------------
# 28. 分级角色权限
# ---------------------------------------------------------------------------

def _const_eq(a, b) -> bool:
    """常量时间字符串比较：按 UTF-8 字节比较，避免非 ASCII 凭据触发 TypeError(500)。"""
    return hmac.compare_digest(str(a or "").encode("utf-8"), str(b or "").encode("utf-8"))


def _role_from_key(supplied: str):
    """按凭据解析 (role, kind)；无效返回 (None, "")。"""
    supplied = str(supplied or "")
    if not _m().API_KEY:
        return "admin", "open"
    if not supplied:
        return None, ""
    if _const_eq(supplied, _m().API_KEY):
        return "admin", "api_key"
    for k in tuple(getattr(_m(), "OPERATOR_KEYS", ()) or ()):
        if k and _const_eq(supplied, k):
            return "operator", "operator_key"
    for k in tuple(getattr(_m(), "VIEWER_KEYS", ()) or ()):
        if k and _const_eq(supplied, k):
            return "viewer", "viewer_key"
    try:
        with _m()._STORE_LOCK:
            items = list(_m().LINK_TOKENS.items())
    except Exception:
        items = []
    for tok, meta in items:
        if _const_eq(supplied, str(tok)):
            role = meta.get("role") if isinstance(meta, dict) else ""
            if role not in ROLES:
                role = "admin"
            return role, "link_token"
    try:
        t_role = _m().ticket_role(supplied) or ""
    except Exception:
        t_role = ""
    if t_role in ROLES:
        return t_role, "ticket"
    return None, ""


def role_for(supplied: str) -> tuple:
    """公共入口：返回 (role, kind)。"""
    return _role_from_key(supplied)


def role_denies(role, method: str, path: str):
    """角色越权判定：返回人话原因（字符串）或 None（放行）。"""
    if not role or role == "admin":
        return None
    m = str(method or "GET").upper()
    p = str(path or "")
    if role == "viewer":
        if m in ("GET", "HEAD", "OPTIONS"):
            return None
        if p == "/api/ticket":
            return None  # 只读角色也要换票才能打开 WS 画面（票据只读继承 viewer 角色）
        return "当前凭据为只读角色（观察员），不能执行写操作"
    if role == "operator":
        for method0, prefix in ADMIN_ONLY_WRITES:
            if m == method0 and (p == prefix or p.startswith(prefix + "/")):
                return "该操作需要管理员角色（当前为操作员）"
        return None
    return "未知角色，已拒绝访问"


async def api_auth_whoami(request: Request):
    role, kind = role_for(_cred_from_request(request))
    if not role:
        role = "admin" if not _m().API_KEY else "viewer"
        kind = "open" if not _m().API_KEY else ""
    return {
        "role": role, "kind": kind or "", "auth_required": bool(_m().API_KEY),
        "is_admin": role == "admin", "can_write": role != "viewer",
        "roles": [{"id": r, "label": ROLE_LABELS[r]} for r in ROLES],
    }


# ---------------------------------------------------------------------------
# 29. 高危操作白名单与二次审批
# ---------------------------------------------------------------------------

class ApprovalRequired(HTTPException):
    """需要二次审批（428）。由 register 注册的异常处理器转成带 approval_required 的 JSON。"""

    def __init__(self, action: str, label: str = "", detail: str = "", target: str = ""):
        self.action = action
        self.label = label or HIGH_RISK_LABELS.get(action, action)
        self.target = str(target or "")[:200]
        msg = detail or f"高危操作「{self.label}」需要二次确认，请先获取审批码（POST /api/approval/request）"
        super().__init__(status_code=428, detail=msg)


def risk_policy() -> dict:
    raw = _read_obj("risk_policy.json")
    req = raw.get("require") if isinstance(raw, dict) else None
    if not isinstance(req, list):
        req = list(DEFAULT_REQUIRE)
    clean = []
    for x in req:
        if isinstance(x, str) and x in HIGH_RISK_LABELS and x not in clean:
            clean.append(x)
    return {
        "require": clean, "ttl": PROOF_TTL,
        "actions": [
            {"id": a["id"], "label": a["label"], "desc": a["desc"],
             "require": a["id"] in clean, "default": a["id"] in DEFAULT_REQUIRE}
            for a in HIGH_RISK_ACTIONS
        ],
    }


def set_risk_policy(body: dict) -> dict:
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="请求体必须是对象")
    req = body.get("require")
    if not isinstance(req, list):
        raise HTTPException(status_code=400, detail="require 必须是数组")
    if len(req) > len(HIGH_RISK_ACTIONS):
        raise HTTPException(status_code=400, detail="require 条目超出高危操作清单")
    unknown = [str(x) for x in req if not isinstance(x, str) or x not in HIGH_RISK_LABELS]
    if unknown:
        raise HTTPException(status_code=400, detail="未知的高危操作: " + ", ".join(unknown[:5]))
    clean = list(dict.fromkeys(req))
    with _io_lock:
        if not _write_obj("risk_policy.json", {"require": clean}):
            raise HTTPException(status_code=500, detail="风险策略保存失败（数据目录不可写）")
    _m().audit("risk_policy.update", detail="需二次确认: " + (", ".join(clean) or "无"))
    return risk_policy()


def _prune_approvals(now: float, for_insert: bool = False) -> None:
    for k in [k for k, v in _APPROVALS.items() if v.get("expires", 0) <= now]:
        _APPROVALS.pop(k, None)
    # 容量淘汰只在签发新记录时执行；核验时腾位会把仍有效的审批码误删，
    # 导致持正确审批码的请求在表满时收到 428。
    if for_insert:
        while len(_APPROVALS) >= APPROVAL_MAX:
            _APPROVALS.pop(next(iter(_APPROVALS)), None)


def _code_hash(code: str) -> str:
    return hashlib.sha256(str(code).encode("utf-8")).hexdigest()


def create_approval(action, target="", role: str = "", kind: str = "") -> dict:
    action = str(action or "").strip()
    if action not in HIGH_RISK_LABELS:
        raise HTTPException(status_code=400, detail="未知的高危操作: " + action[:40])
    label = HIGH_RISK_LABELS[action]
    policy = risk_policy()
    if action not in policy["require"]:
        return {"required": False, "action": action, "label": label,
                "detail": "该操作当前未纳入二次审批（白名单已关闭）"}
    if role == "viewer":
        raise HTTPException(status_code=403, detail="当前凭据为只读角色（观察员），不能执行写操作")
    if role == "operator" and action in ADMIN_ONLY_ACTIONS:
        raise HTTPException(status_code=403, detail="该操作需要管理员角色（当前为操作员）")
    now = time.time()
    aid = secrets.token_hex(8)
    code = "%06d" % secrets.randbelow(1000000)
    target = str(target or "").strip()[:200]
    with _approval_lock:
        _prune_approvals(now, for_insert=True)
        _APPROVALS[aid] = {
            "id": aid, "code_hash": _code_hash(code), "action": action,
            "target": target, "expires": now + PROOF_TTL, "tries": 0,
            "role": role, "kind": kind,
        }
    try:
        _m().log.info("签发高危操作审批码: %s target=%s by=%s", action, target or "-", role or kind or "-")
    except Exception:
        pass
    try:
        _m().audit("approval.issue", detail=f"{action}" + (f" target={target}" if target else ""))
    except Exception:
        pass
    return {"required": True, "id": aid, "code": code, "action": action, "label": label,
            "target": target, "ttl": PROOF_TTL, "expires_in": PROOF_TTL}


def require_approval(request, action: str, target: str = "") -> None:
    """高危接口入口校验：白名单未要求则放行；否则校验 X-Approval-Id/Code 头。

    通过后记录一次性消费；缺失/错误/过期/不匹配动作或目标一律抛 ApprovalRequired
    （428），由前端弹出确认码输入框并向 /api/approval/request 申请新码。
    """
    try:
        policy = risk_policy()
    except Exception:
        policy = {"require": list(DEFAULT_REQUIRE)}
    if action not in policy["require"]:
        return
    label = HIGH_RISK_LABELS.get(action, action)
    aid = str(request.headers.get("x-approval-id") or "").strip()
    code = str(request.headers.get("x-approval-code") or "").strip()
    if not aid or not code:
        raise ApprovalRequired(action, label, "", target)
    target = str(target or "").strip()[:200]
    req_role, req_kind = _role_from_key(_cred_from_request(request))
    err = ""
    with _approval_lock:
        # 锁内重取当前时间：凭据解析可能跨过到期点，过期校验必须按锁内时间算。
        now = time.time()
        _prune_approvals(now)
        rec = _APPROVALS.get(aid)
        if rec is None:
            err = "审批码不存在或已过期，请重新获取"
        elif rec.get("expires", 0) <= now:
            _APPROVALS.pop(aid, None)
            err = "审批码已过期，请重新获取"
        elif rec.get("action") != action:
            err = "审批码与当前操作不匹配，请重新获取"
        elif rec.get("role") and rec.get("role") != req_role:
            err = "审批码与当前凭据角色不匹配，请重新获取"
        elif rec.get("kind") and rec.get("kind") != req_kind:
            err = "审批码与当前凭据类型不匹配，请重新获取"
        elif str(rec.get("target") or "") != target:
            err = "审批码与操作目标不匹配，请重新获取"
        else:
            rec["tries"] = int(rec.get("tries", 0)) + 1
            if rec["tries"] > APPROVAL_TRIES:
                _APPROVALS.pop(aid, None)
                err = "审批码尝试次数过多，已作废，请重新获取"
            elif not hmac.compare_digest(rec.get("code_hash", ""), _code_hash(code)):
                err = "审批码不正确，请核对后重试"
            else:
                _APPROVALS.pop(aid, None)
    if err:
        raise ApprovalRequired(action, label, err, target)
    try:
        _m().log.info("高危操作二次审批通过: %s target=%s", action, target or "-")
        _m().audit("approval.consume", detail=f"{action}" + (f" target={target}" if target else ""))
    except Exception:
        pass


async def _approval_exception_handler(request, exc: "ApprovalRequired"):
    return JSONResponse(status_code=428, content={
        "detail": exc.detail, "approval_required": True,
        "action": exc.action, "label": exc.label,
        "target": getattr(exc, "target", ""),
        "code": "approval_required",
    })


async def api_risk_policy_get():
    return risk_policy()


async def api_risk_policy_set(request: Request):
    body = await _m().parse_json_body(request)
    return set_risk_policy(body)


async def api_approval_request(request: Request):
    body = await _m().parse_json_body(request)
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="请求体必须是对象")
    role, kind = role_for(_cred_from_request(request))
    return create_approval(body.get("action"), body.get("target"), role or "", kind or "")


# ---------------------------------------------------------------------------
# 26. 跨主机统一搜索
# ---------------------------------------------------------------------------

def _hit(tokens, text) -> bool:
    hay = str(text or "").lower()
    return all(t in hay for t in tokens)


def _search_hosts(tokens) -> list:
    meta = _meta_all()
    rows = [{"id": "local", "name": "本机", "base": "", "local": True}]
    try:
        for h in _m().REMOTE_HOSTS or []:
            if isinstance(h, dict) and h.get("id"):
                rows.append({"id": str(h["id"]), "name": str(h.get("name") or ""),
                             "base": str(h.get("base") or ""), "local": False})
    except Exception:
        pass
    hits = []
    for h in rows:
        hm = meta.get(h["id"], {"group": "", "tags": []})
        hay = " ".join([h["id"], h["name"], h["base"], hm["group"], " ".join(hm["tags"]),
                        "本机" if h["local"] else ""])
        if _hit(tokens, hay):
            hits.append({
                "type": "host", "id": h["id"], "title": h["name"] or h["id"],
                "sub": h["base"] or "本机", "host": h["id"], "local": h["local"],
                "group": hm["group"], "tags": list(hm["tags"]),
            })
    return hits


def _search_instances(tokens) -> list:
    try:
        imeta = _m().store_load("instance_meta", {}) or {}
    except Exception:
        imeta = {}
    if not isinstance(imeta, dict):
        imeta = {}
    try:
        itags = _m().store_load("tags", {}) or {}
    except Exception:
        itags = {}
    if not isinstance(itags, dict):
        itags = {}
    with _m().LOCK:
        snap = list(_m().INSTANCES.items())
    hits = []
    for sid, item in snap:
        if not isinstance(item, dict):
            continue
        m = imeta.get(sid) if isinstance(imeta.get(sid), dict) else {}
        raw_tags = itags.get(sid)
        tags = [str(x) for x in raw_tags] if isinstance(raw_tags, list) else []
        hay = " ".join([
            str(sid), str(item.get("label") or ""), str(item.get("name") or ""),
            str(item.get("profile_name") or ""), str(item.get("status") or ""),
            str(item.get("debug_port") or ""), str(m.get("name") or ""),
            str(m.get("note") or ""), " ".join(tags),
        ])
        if not _hit(tokens, hay):
            continue
        title = str(m.get("name") or item.get("label") or str(sid)[:8])
        sub = "本机 · " + str(item.get("status") or "-")
        if item.get("profile_name"):
            sub += " · " + str(item.get("profile_name"))
        hits.append({
            "type": "instance", "id": str(sid), "sid": str(sid), "title": title[:80],
            "sub": sub[:120], "host": "local", "host_name": "本机",
            "status": str(item.get("status") or ""), "tags": tags[:20],
            "note": str(m.get("note") or "")[:80],
        })
    return hits


def _search_capture(tokens, q, limit) -> tuple:
    """返回 (hits, matched_total)；异常向上抛给 search_all 记入 errors，不拖垮其它数据源。"""
    if __package__:
        from . import global_capture_core as gc
    else:
        import global_capture_core as gc
    res = gc.query_rows({"q": q, "limit": limit, "include_hidden": "0"})
    if not isinstance(res, dict):
        return [], 0
    hits = []
    for r in (res.get("rows") or [])[:limit]:
        if not isinstance(r, dict):
            continue
        status = r.get("status")
        dur = r.get("duration_ms")
        sub = " ".join(x for x in [
            str(status) if status not in (None, "", 0) else "",
            (str(dur) + "ms") if isinstance(dur, (int, float)) else "",
            str(r.get("inst") or ""),
        ] if x)
        hits.append({
            "type": "capture", "id": r.get("seq"), "seq": r.get("seq"),
            "title": (str(r.get("method") or "GET") + " " + str(r.get("url") or ""))[:140],
            "sub": sub[:120] or "抓包记录", "method": str(r.get("method") or ""),
            "url": str(r.get("url") or "")[:300], "status": status,
            "host": "local",
        })
    try:
        total = int(res.get("matched") or len(hits))
    except Exception:
        total = len(hits)
    return hits, max(total, len(hits))


def _search_audit(tokens) -> list:
    try:
        rows = _m().store_load("audit", [])
    except Exception:
        rows = []
    if not isinstance(rows, list):
        rows = []
    hits = []
    for idx in range(len(rows) - 1, -1, -1):
        r = rows[idx]
        if not isinstance(r, dict):
            continue
        hay = " ".join(str(r.get(k) or "") for k in ("action", "sid", "host", "detail"))
        if not _hit(tokens, hay):
            continue
        hits.append({
            "type": "audit", "id": "a%d" % idx, "idx": idx,
            "title": str(r.get("action") or "")[:80], "sub": str(r.get("detail") or "")[:160],
            "ts": r.get("ts") or 0, "sid": str(r.get("sid") or "")[:64],
            "host": str(r.get("host") or "local")[:40],
        })
    return hits


def _search_snippets(tokens) -> list:
    try:
        rows = _m().store_load("snippets", [])
    except Exception:
        rows = []
    if not isinstance(rows, list):
        rows = []
    hits = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        name = str(r.get("name") or "")
        group = str(r.get("group") or "")
        code = str(r.get("code") or "")
        if not _hit(tokens, " ".join([name, group, code[:4000]])):
            continue
        first = code.strip().splitlines()[0][:60] if code.strip() else ""
        hits.append({
            "type": "snippet", "id": str(r.get("id") or ""), "title": name[:60] or "未命名",
            "sub": ((group + " · ") if group else "") + first, "group": group[:30],
        })
    return hits


def search_all(q, limit=SEARCH_LIMIT_DEFAULT, types="", request=None) -> dict:
    """跨主机统一搜索：返回五组结果与各组命中总数；单源异常只进 errors。"""
    q = str(q or "").strip()[:SEARCH_Q_MAX]
    try:
        limit = max(1, min(SEARCH_LIMIT_MAX, int(limit or SEARCH_LIMIT_DEFAULT)))
    except (TypeError, ValueError):
        limit = SEARCH_LIMIT_DEFAULT
    wanted = [t.strip() for t in str(types or "").split(",") if t.strip() in SEARCH_TYPES]
    if not wanted:
        wanted = list(SEARCH_TYPES)
    tokens = [t for t in q.lower().split() if t]
    empty_groups = {t: [] for t in SEARCH_TYPES}
    if not tokens:
        return {"q": q, "tokens": [], "limit": limit, "groups": empty_groups,
                "counts": {t: 0 for t in SEARCH_TYPES}, "searched": wanted,
                "truncated": False, "errors": []}
    errors = []
    groups = {}
    counts = {}
    runners = {
        "hosts": lambda: _search_hosts(tokens),
        "instances": lambda: _search_instances(tokens),
        "audit": lambda: _search_audit(tokens),
        "snippets": lambda: _search_snippets(tokens),
    }
    for name in SEARCH_TYPES:
        if name not in wanted:
            groups[name] = []
            counts[name] = 0
            continue
        try:
            if name == "capture":
                hits, total = _search_capture(tokens, q, limit)
                counts[name] = total
            else:
                hits = runners[name]()
                counts[name] = len(hits)
            groups[name] = hits[:limit]
        except Exception as e:
            errors.append(name + ": " + str(e)[:80])
            groups[name] = []
            counts[name] = 0
    truncated = any(counts.get(t, 0) > len(groups.get(t, [])) for t in SEARCH_TYPES)
    return {
        "q": q, "tokens": tokens, "limit": limit,
        "groups": {t: groups.get(t, []) for t in SEARCH_TYPES},
        "counts": {t: int(counts.get(t, 0)) for t in SEARCH_TYPES},
        "searched": wanted, "truncated": truncated, "errors": errors,
    }


async def api_global_search(request: Request):
    qp = request.query_params
    return await _m().run_in_threadpool(
        search_all, qp.get("q", ""), qp.get("limit", SEARCH_LIMIT_DEFAULT), qp.get("types", "")
    )


# ---------------------------------------------------------------------------
# 27. 主机延迟与拓扑
# ---------------------------------------------------------------------------

_topo_lock = threading.Lock()
_TOPO_STATE = {"ts": 0.0, "data": None}
_TOPO_HISTORY: "dict[str, deque]" = {}


def _topo_note(host_id: str, ok: bool, rtt_ms: float) -> None:
    with _topo_lock:
        dq = _TOPO_HISTORY.get(host_id)
        if dq is None:
            dq = _TOPO_HISTORY[host_id] = deque(maxlen=TOPO_HISTORY_MAX)
        dq.append({"t": time.time(), "ok": bool(ok),
                   "rtt": round(max(0.0, float(rtt_ms or 0.0)), 1)})
        while len(_TOPO_HISTORY) > 256:
            oldest = next((k for k in _TOPO_HISTORY if k != host_id), None)
            if oldest is None:
                break
            _TOPO_HISTORY.pop(oldest, None)


def _topo_stats(host_id: str) -> dict:
    with _topo_lock:
        dq = list(_TOPO_HISTORY.get(host_id) or ())
    n = len(dq)
    ok_vals = [float(x.get("rtt") or 0.0) for x in dq if x.get("ok")]
    return {
        "samples": n, "ok_samples": len(ok_vals),
        "online_rate": round(len(ok_vals) * 100.0 / n, 1) if n else None,
        "avg_rtt_ms": round(sum(ok_vals) / len(ok_vals), 1) if ok_vals else None,
        "max_rtt_ms": round(max(ok_vals), 1) if ok_vals else None,
    }


def _probe_remote_host(host: dict) -> dict:
    """探测单台远端：/api/health 往返延迟 + /api/instances/count 实例分布。"""
    t0 = time.monotonic()
    ok, err, running, total = False, "", None, None
    try:
        status, _raw, _ctype = _m().remote_request(host, "/api/health", "GET", None, TOPO_TIMEOUT)
        rtt = max(0.0, (time.monotonic() - t0) * 1000.0)
        if status == 200:
            ok = True
        else:
            err = "HTTP " + str(status)
    except Exception as e:
        rtt = max(0.0, (time.monotonic() - t0) * 1000.0)
        err = str(e)[:160] or e.__class__.__name__
    if ok:
        try:
            st2, raw2, _c2 = _m().remote_request(host, "/api/instances/count", "GET", None, TOPO_TIMEOUT)
            if st2 == 200:
                d = json.loads(raw2.decode("utf-8", "replace"))
                if isinstance(d, dict):
                    if isinstance(d.get("running"), (int, float)):
                        running = max(0, int(d["running"]))
                    if isinstance(d.get("total"), (int, float)):
                        total = max(0, int(d["total"]))
        except Exception:
            pass
    return {"ok": ok, "rtt_ms": round(rtt, 1), "error": err, "running": running, "instances": total}


def _topo_row(host: dict, hm: dict, ok: bool, rtt: float, err: str,
              running, total) -> dict:
    st = _topo_stats(str(host.get("id") or ""))
    rate = st["online_rate"]
    if rate is None:
        rate = 100.0 if ok else 0.0
    return {
        "id": str(host.get("id") or ""), "name": str(host.get("name") or host.get("id") or ""),
        "base": str(host.get("base") or ""), "local": bool(host.get("local")),
        "group": str(hm.get("group") or ""), "tags": list(hm.get("tags") or []),
        "online": bool(ok), "rtt_ms": round(float(rtt), 1) if ok else None,
        "last_rtt_ms": round(float(rtt or 0.0), 1), "error": str(err or "")[:160],
        "running": running, "instances": total,
        "online_rate": rate, "avg_rtt_ms": st["avg_rtt_ms"], "max_rtt_ms": st["max_rtt_ms"],
        "samples": st["samples"],
    }


def topology_snapshot(force: bool = False) -> dict:
    """各主机在线状态 / 往返延迟 / 在线率 / 实例分布（带 TTL 缓存）。"""
    now = time.time()
    with _topo_lock:
        cached = _TOPO_STATE["data"]
        if not force and cached is not None and (now - _TOPO_STATE["ts"]) < TOPO_TTL:
            out = dict(cached)
            out["cached"] = True
            return out
    meta = _meta_all()
    with _m().LOCK:
        items = list(_m().INSTANCES.values())
    local_total = len(items)
    local_running = sum(1 for v in items if isinstance(v, dict) and v.get("status") == "running")
    _topo_note("local", True, 0.0)
    rows = [_topo_row({"id": "local", "name": "本机", "base": "", "local": True},
                      meta.get("local", {}), True, 0.0, "", local_running, local_total)]
    remotes = [h for h in (_m().REMOTE_HOSTS or []) if isinstance(h, dict) and h.get("id")]
    results = []
    if remotes:
        try:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=min(TOPO_WORKERS, len(remotes))) as ex:
                results = list(ex.map(_probe_remote_host, remotes))
        except Exception as e:
            results = [{"ok": False, "rtt_ms": 0.0, "error": str(e)[:120],
                        "running": None, "instances": None} for _ in remotes]
    for h, r in zip(remotes, results):
        _topo_note(str(h.get("id")), r["ok"], r["rtt_ms"])
        rows.append(_topo_row(h, meta.get(h.get("id"), {}), r["ok"], r["rtt_ms"],
                              r["error"], r["running"], r["instances"]))
    data = {"hosts": rows, "checked_at": now, "ttl": TOPO_TTL, "cached": False}
    with _topo_lock:
        _TOPO_STATE["ts"] = now
        _TOPO_STATE["data"] = data
    return data


async def api_hosts_topology(force: int = 0):
    return await _m().run_in_threadpool(topology_snapshot, bool(force))


# ---------------------------------------------------------------------------
# 路由注册
# ---------------------------------------------------------------------------

def register(app):
    app.add_api_route("/api/auth/whoami", api_auth_whoami, methods=["GET"])
    app.add_api_route("/api/hosts/{host_id}/meta", api_host_meta_put, methods=["PUT"])
    app.add_api_route("/api/search", api_global_search, methods=["GET"])
    app.add_api_route("/api/hosts/topology", api_hosts_topology, methods=["GET"])
    app.add_api_route("/api/risk-policy", api_risk_policy_get, methods=["GET"])
    app.add_api_route("/api/risk-policy", api_risk_policy_set, methods=["POST"])
    app.add_api_route("/api/approval/request", api_approval_request, methods=["POST"])
    app.add_exception_handler(ApprovalRequired, _approval_exception_handler)
