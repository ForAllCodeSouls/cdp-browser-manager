import asyncio
import errno
import functools
import gzip
import hashlib
import hmac
import io
import json
import logging
import os
import posixpath
import re
import secrets
import socket
import sys
import tarfile
import threading
import time
import http.client
import urllib.request
import uuid

try:  # Linux（生产容器）用 flock；Windows 本地开发用 msvcrt 兜底
    import fcntl
except ImportError:  # pragma: no cover - 非 POSIX 平台
    fcntl = None
    try:
        import msvcrt
    except ImportError:  # pragma: no cover
        msvcrt = None
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict
from urllib.parse import quote, urlencode, urljoin, urlsplit

class _LazyDockerModule:
    """Docker SDK 惰性加载代理（极简体积/内存）。

    docker SDK 会连带 requests/urllib3 等一整串模块（实测约 14MB 常驻）。
    本地进程后端（RUNTIME_BACKEND=local）与启动早期根本用不到它，因此 import
    期只挂一个代理，真正访问 docker.from_env / docker.errors.* 时才导入。
    兼容测试的两种打桩方式：patch('docker.from_env') 与 patch.object(main.docker, ...)——
    后者 setattr 直接落在代理实例 __dict__，不再触发 __getattr__。
    """

    _real = None

    def _load(self):
        real = object.__getattribute__(self, "_real")
        if real is None:
            import importlib
            real = importlib.import_module("docker")
            object.__setattr__(self, "_real", real)
        return real

    def __getattr__(self, name):
        return getattr(self._load(), name)


docker = _LazyDockerModule()
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool

try:
    from .scripts_builtin import BUILTIN_SCRIPTS, BUILTIN_MAP, get_script
except ImportError:  # 兼容直接以 main.py 作为模块启动
    from scripts_builtin import BUILTIN_SCRIPTS, BUILTIN_MAP, get_script

# M-46：core 模块依赖注入入口。各 core 导入后把自身 REQUIRED_DEPS 绑到当前
# main 模块对象；_m() 兼容层委托给绑定视图，测试对 main.X 的 patch 仍生效。
if __package__:  # app.main 与顶层 main 各自使用独立 core 副本，避免 patch 打偏
    from .deps import bind_core_deps
else:
    from deps import bind_core_deps

_LOG_FMT = "%(asctime)s %(levelname)s [%(threadName)s] %(message)s"


class _TzFormatter(logging.Formatter):
    """本地时间附带时区偏移，跨主机日志可按绝对时间对齐。"""

    def formatTime(self, record, datefmt=None):
        return super().formatTime(record, datefmt) + " " + time.strftime(
            "%z", time.localtime(record.created))


logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format=_LOG_FMT,
)
# basicConfig 创建的 stderr 处理器最终进入 docker logs（日志抽屉读它），
# 同步换成带时区的 formatter，否则只有内存 LOG_BUFFER 带时区、界面看不到。
for _h in logging.getLogger().handlers:
    if isinstance(_h.formatter, logging.Formatter) and _h.formatter._fmt == _LOG_FMT:
        _h.setFormatter(_TzFormatter(_LOG_FMT))
log = logging.getLogger("cdp-manager")


def _lr():
    """惰性取本地运行时模块（依包归属选择 main / app.main 对应的一份）。

    定义在这里（靠前）是因为 import 期就会调用 restore_instances()，而它要在
    Docker 尚未就绪时也能按 RUNTIME_BACKEND 分派；真正的路由注册在下方 app 创建后。
    """
    if __package__:
        import app.local_runtime_core as _m
    else:
        import local_runtime_core as _m
    return _m


def _resilience():
    """惰性取资源治理 core（避免在 main import 早期形成环形依赖）。"""
    if __package__:
        import app.resilience_core as _rc
    else:
        import resilience_core as _rc
    return _rc

# M-47：静默吞异常统一计数 + debug 留痕，故障可定位但不改变控制流。
SWALLOWED_ERRORS: "dict[str, int]" = {}


def _note_swallowed(where: str, exc=None) -> None:
    SWALLOWED_ERRORS[where] = SWALLOWED_ERRORS.get(where, 0) + 1
    try:
        log.debug("已忽略异常 [%s]: %s", where, exc)
    except Exception:
        pass

# uvicorn 裸装不含 WebSocket 协议实现，缺库时 /ws/cast 会静默变成 404，
# 面板只显示「画面无法连接」。启动时显式报错，便于从全局日志一眼定位。
try:
    import websockets  # noqa: F401
except ImportError:
    try:
        import wsproto  # noqa: F401
    except ImportError:
        log.error("缺少 WebSocket 协议库：抓屏通道 /ws/cast 将返回 404。请安装 requirements.txt 中的 websockets 后重建 manager 镜像。")

# 内存环形缓冲：即使无法读取自身容器日志（如本地非容器运行），也能提供进程日志。
LOG_BUFFER = deque(maxlen=int(os.environ.get("LOG_BUFFER_SIZE", "500")))


class _BufferHandler(logging.Handler):
    def emit(self, record):
        try:
            LOG_BUFFER.append(self.format(record) + "\n")
        except Exception:
            pass


_buffer_handler = _BufferHandler(level=logging.NOTSET)
_buffer_handler.setFormatter(_TzFormatter(_LOG_FMT))
logging.getLogger().addHandler(_buffer_handler)

# ---------- 可选 API 密钥鉴权（多主机统一操控） ----------
# 默认不设置：完全不启用鉴权，现有单主机部署行为零变化。
# 设置后：本机管理 API / CDP 代理 / WS 通道都必须带同一密钥。
# 远端主机的密钥只写在服务端 REMOTE_HOSTS 里，前端拿不到。
API_KEY = os.environ.get("API_KEY", "").strip()
# 分级角色（清单 28）：API_KEY 视为管理员；这两组逗号分隔的静态密钥分别为
# 操作员 / 观察员（只读）。未设置 API_KEY 时所有请求都是管理员，行为与旧版一致。
OPERATOR_KEYS = tuple(
    k.strip() for k in os.environ.get("OPERATOR_KEYS", "").split(",") if k.strip()
)
VIEWER_KEYS = tuple(
    k.strip() for k in os.environ.get("VIEWER_KEYS", "").split(",") if k.strip()
)


def _const_eq(a, b) -> bool:
    """常量时间字符串比较：按 UTF-8 字节比较，避免非 ASCII 凭据触发 TypeError(500)。"""
    return hmac.compare_digest(str(a or "").encode("utf-8"), str(b or "").encode("utf-8"))


def long_lived_key_ok(supplied: str) -> bool:
    """只接受长期凭据（API_KEY 或面板接入令牌），**不接受短期票据**。

    /api/ticket（换票）和 /api/link/token*（令牌管理）必须走这里：
    否则一张 60 秒票据就能换出永久接入令牌，把泄漏窗口放大到永久。
    未设置 API_KEY 的部署仍与 key_ok 一样全部放行，行为零变化。
    """
    if not API_KEY:
        return True
    supplied = str(supplied or "")
    if not supplied:
        return False
    if _const_eq(supplied, API_KEY):
        return True
    # 分级角色静态密钥（操作员 / 观察员）同样是长期凭据，可换票、可访问只读接口。
    for rk in OPERATOR_KEYS + VIEWER_KEYS:
        if rk and _const_eq(supplied, rk):
            return True
    # 面板生成的接入令牌同样可用：远端主机的面板拿连接串里的令牌调用本机。
    with _STORE_LOCK:
        tokens = list(LINK_TOKENS)
    for tok in tokens:
        if _const_eq(supplied, tok):
            return True
    return False


def key_ok(supplied: str) -> bool:
    """通用鉴权：长期凭据或 TTL 内票据。WS 与页面入口继续用它。"""
    if long_lived_key_ok(supplied):
        return True
    return ticket_ok(supplied)


# ---------- 一次性短期票据（URL 不再携带长期密钥） ----------
# 密钥拼在 WS / iframe 的 ?key= 查询串里会泄漏到浏览器历史、服务器访问日志和
# Referer。改为：面板用密钥 POST /api/ticket 换一张短期票据（默认 60 秒、
# TTL 内可重用以支持 WS 重连），URL 只带票据。票据在内存里，manager 重启即
# 全部失效，泄漏窗口被压到 TTL 以内。key_ok 末尾接受有效票据，因此所有
# HTTP 中间件与 WS 校验点零改动即可支持。
UI_TICKET_TTL = int(os.environ.get("UI_TICKET_TTL", "60"))  # 秒
UI_TICKET_MAX = max(1, int(os.environ.get("UI_TICKET_MAX", "200")))  # 未过期票据上限（M-45 可覆盖）
_TICKETS: "dict[str, float]" = {}  # ticket -> 过期时刻（time.monotonic）
# 票据继承换票凭据的角色（清单 28）：换票用操作员/观察员密钥申请，票据就只能是
# 对应角色，不能靠换一张票提权。票据本身仍在内存、重启即失效。
_TICKET_ROLES: "dict[str, str]" = {}  # ticket -> admin / operator / viewer
_TICKETS_LOCK = threading.Lock()


def ticket_create(role: str = "admin") -> str:
    """签发一张新票据（带角色），顺手清理过期与超量。

    R15-02：非法角色直接拒绝，不回落为管理员；R15-04：低权限换票优先淘汰
    最旧的非管理员票据，避免把仍在用的管理员票据挤掉。
    """
    if role not in ("admin", "operator", "viewer"):
        raise ValueError("invalid ticket role")
    tok = secrets.token_urlsafe(24)
    with _TICKETS_LOCK:
        now = time.monotonic()
        for k in [k for k, exp in _TICKETS.items() if exp <= now]:
            _TICKETS.pop(k, None)
            _TICKET_ROLES.pop(k, None)
        while len(_TICKETS) >= UI_TICKET_MAX:
            old = next((k for k in _TICKETS if _TICKET_ROLES.get(k) != "admin"), None)
            if old is None:
                if role != "admin":
                    raise OverflowError("ticket pool full")
                old = next(iter(_TICKETS))
            _TICKETS.pop(old, None)
            _TICKET_ROLES.pop(old, None)
        _TICKETS[tok] = now + UI_TICKET_TTL
        _TICKET_ROLES[tok] = role
    return tok


def ticket_ok(supplied: str) -> bool:
    """校验票据是否有效（TTL 内可重用，供 WS 断线重连）。"""
    supplied = str(supplied or "")
    if not supplied:
        return False
    with _TICKETS_LOCK:
        now = time.monotonic()
        exp = _TICKETS.get(supplied)
        if exp is None:
            return False
        if exp <= now:
            _TICKETS.pop(supplied, None)
            _TICKET_ROLES.pop(supplied, None)
            return False
        return True


def ticket_role(supplied: str) -> str:
    """票据对应角色；无效/过期/缺角色记录一律返回空串（失败关闭）。"""
    supplied = str(supplied or "")
    if not supplied:
        return ""
    with _TICKETS_LOCK:
        now = time.monotonic()
        exp = _TICKETS.get(supplied)
        if exp is None:
            return ""
        if exp <= now:
            _TICKETS.pop(supplied, None)
            _TICKET_ROLES.pop(supplied, None)
            return ""
        return _TICKET_ROLES.get(supplied, "")


def query_key_ok(query_params) -> bool:
    """HTTP 查询串 / WS 查询参数鉴权：key 与 ticket 都接受。

    前端 URL 现在优先带短期票据（ticket=），只在换不到票据时回退 key；
    所有 WS 与页面入口统一走这里，避免某条通道漏认票据。
    """
    supplied = query_params.get("ticket", "") or query_params.get("key", "")
    return key_ok(supplied)


def request_credential(request) -> str:
    """取 HTTP 请求携带的凭据：X-API-Key 头优先，其次 ticket=/key= 查询参数。

    取值顺序与 ApiKeyGuardMiddleware 一致；这里只负责"取"，是否接受票据由
    调用方决定：普通页面/WS 用 key_ok，换票与令牌管理用 long_lived_key_ok。
    """
    supplied = request.headers.get("x-api-key", "")
    if not supplied:
        supplied = request.query_params.get("ticket", "") or request.query_params.get("key", "")
    return supplied


# ---------- 审计日志凭据脱敏（M-32） ----------
# 所有审计写入（手动 audit + 中间件 http.*）最终都经 store_core._audit_append_locked，
# 掩码统一在该单点执行；这里提供可复用的帮助函数，hosts_core 展示令牌也复用。
_SECRET_KV_RE = re.compile(
    r"(?i)(?P<key>token|api[_-]?key|apikey|key|secret|credential|password|ticket|authorization)"
    r"(?P<sep>[\"']?\s*[:=]\s*[\"']?|\s+)"
    r"(?P<val>(?:Bearer\s+)?[^\s&#,;)\]}\"']+)"
)


def _mask_secret(value) -> str:
    """掩码单个凭据：短值全掩，长值沿用现有 前10…后6 展示风格。"""
    s = str(value or "")
    if len(s) <= 16:
        return "*" * len(s)
    return s[:10] + "…" + s[-6:]


def _mask_secrets_text(value) -> str:
    """掩码自由文本中的 key=value / key: value / Bearer xxx 形式凭据。"""
    text = str(value or "")

    def _repl(m):
        val = m.group("val")
        bearer = val[:7] if val[:7].lower() == "bearer " else ""
        return m.group("key") + m.group("sep") + bearer + _mask_secret(val[len(bearer):])

    out = _SECRET_KV_RE.sub(_repl, text)
    # 清单 36：在默认键值凭据掩码之后追加用户自定义脱敏规则（无规则时零成本）。
    try:
        sec = _security()
        if sec is not None and sec.has_redact_rules():
            out = sec.redact_text(out)
    except Exception:
        pass
    return out


# ---------- 多主机聚合（后端代理，浏览器只连本机） ----------
# REMOTE_HOSTS 是 JSON 数组，每项：
#   {"id":"b","name":"主机B","base":"https://b.example.com","key":"远端API_KEY"}
# 也支持简易格式：id|名称|base|key;id2|名称2|base2|key2
# id 只允许字母数字下划线短横线，防止路径注入；"local" 保留给本机。
REMOTE_HOST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
STATIC_RESOURCE_RE = re.compile(
    r"\.(js|mjs|css|html?|png|svg|ico|woff2?|ttf|webp|jpe?g|gif|map|json)$", re.I
)


# ---------- 远程目标 SSRF 防护（M-10/B-08）----------
# 默认拒绝：环回（127/8、::1）、链路本地（169.254/16 含云元数据 169.254.169.254、
# fe80::/10）、*.internal / metadata.google.internal 主机名。
# 私网（10/8、172.16/12、192.168/16、fc00::/7 ULA、*.local）默认放行——现有
# 内网多 manager 部署是合法场景；REMOTE_HOSTS_DENY_PRIVATE=1 可选收紧。
# 环回被 REMOTE_HOSTS_ALLOW_LOOPBACK=1 显式放行（单机多 manager 的开发场景）。
# hostname 用 getaddrinfo 解析全部 IP 逐一检查，防"域名解析到元数据地址"绕过；
# 解析失败时退回主机名启发式（.internal 已在名字层面拒绝），避免内网环境误伤。
# 校验只在 add/parse（一次）与重定向跳转（每次跳）时执行，不做每请求 DNS。
# 残余风险（如实声明）：add 时校验通过后 DNS 可能被重绑定（DNS rebinding），
# 请求时由 urllib 直接解析不再校验；彻底防护需要 pin IP + Host 头，暂不做。
_REMOTE_HOSTS_DENY_PRIVATE = os.environ.get("REMOTE_HOSTS_DENY_PRIVATE", "0") == "1"
_REMOTE_HOSTS_ALLOW_LOOPBACK = os.environ.get("REMOTE_HOSTS_ALLOW_LOOPBACK", "0") == "1"
_REMOTE_BLOCKED_SUFFIX = ".internal"


def _remote_addr_class(ip_str: str) -> str:
    """给单个 IP 分类：loopback / linklocal / private / ok / bad。"""
    import ipaddress

    try:
        a = ipaddress.ip_address(ip_str)
    except ValueError:
        return "bad"
    if a.is_loopback:
        return "loopback"
    if a.is_link_local:
        return "linklocal"
    if a.is_private:
        # v4: 10/172.16/192.168（loopback/linklocal 已在上面拦下）；v6: fc00::/7 ULA
        return "private"
    return "ok"


def _remote_url_allowed(url: str, *, dns_fail_open: bool = True) -> bool:
    """校验一个远端目标 URL 是否允许访问（M-10/R3-07）。

    add/parse 配置路径用默认 dns_fail_open=True：DNS 暂时解析不了时放行，
    保证「配置主机无 DNS 硬依赖」的可用性（真正请求会在 _remote_open 里
    再次、且以 fail-closed 方式校验）。请求路径（_remote_open）必须传
    dns_fail_open=False：解析失败即拒绝，堵住「解析失败回退放行」绕过。
    """
    try:
        p = urlsplit(url)
    except Exception:
        return False
    if p.scheme not in ("http", "https") or not p.hostname:
        return False
    host = str(p.hostname).lower().rstrip(".")
    if host == "metadata.google.internal" or host.endswith(_REMOTE_BLOCKED_SUFFIX):
        return False
    # IP 字面量直接分类，不做 DNS
    try:
        import ipaddress as _ip

        _ip.ip_address(host)
        infos = [(None, None, None, None, (host, None))]
    except ValueError:
        try:
            infos = socket.getaddrinfo(host, None)
        except Exception:
            # R3-07：配置路径保留可用性（放行），请求路径 fail-closed（拒绝）。
            return dns_fail_open
    for info in infos:
        cls = _remote_addr_class(info[4][0])
        if cls == "bad":
            return False
        if cls == "loopback" and not _REMOTE_HOSTS_ALLOW_LOOPBACK:
            return False
        if cls == "linklocal":
            return False
        if cls == "private" and _REMOTE_HOSTS_DENY_PRIVATE:
            return False
    return True


# ---------- 代理响应体大小硬上限（M-36/B-18）----------
# resp.read() 无上限会把远端一个异常大的响应整体读进内存；M-22 并发聚合上线后
# 多台远端同时回源，最坏 N×limit 字节同时驻留。统一流式读取并强制上限。
def _env_bytes(name: str, default: int) -> int:
    """读字节级上限环境变量，非法值退回默认而不是让 import 期抛异常。

    这些常量在模块导入时求值：运维把 MAX_REQUEST_BODY_BYTES 写成 "64MB" /
    "64m" / 留空（docker-compose 里变量未定义会展开成空串）时，裸 int() 会让
    整个 manager 起不来，报的还是一句没有变量名的 ValueError。上限类配置
    退化到默认远比进程无法启动安全，因此这里一律兜底，并对非正数归零容错。
    """
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    text = str(raw).strip().lower()
    mult = 1
    for suffix, factor in (("kib", 1024), ("kb", 1024), ("mib", 1024 ** 2),
                           ("mb", 1024 ** 2), ("gib", 1024 ** 3), ("gb", 1024 ** 3)):
        if text.endswith(suffix):
            text, mult = text[: -len(suffix)].strip(), factor
            break
    try:
        value = int(float(text) * mult)
    except (TypeError, ValueError, OverflowError):
        return default
    # 0 / 负数上限会把所有请求都判超限（面板彻底不可用），视为配置错误。
    return value if value > 0 else default


REMOTE_MAX_BODY_BYTES = _env_bytes("REMOTE_MAX_BODY_BYTES", 64 * 1024 * 1024)
# 入站请求体的同口径上限：所有 JSON 接口都走 request.json()/request.body()，
# uvicorn 不限制 body 大小，一个 Content-Length 上 GB 的 POST 就能把整个 manager
# 读爆内存（进程被 OOM 杀掉 → 所有实例失去管理）。与响应上限保持一致口径。
MAX_REQUEST_BODY_BYTES = _env_bytes("MAX_REQUEST_BODY_BYTES", REMOTE_MAX_BODY_BYTES)
# 持久目录导出/导入（tar）体积上限：profile 里含 Chrome 缓存，实际远超 64MB，
# 沿用 REMOTE_MAX_BODY_BYTES 会让「目录迁移」对大目录静默失败。
PROFILE_MAX_BYTES = _env_bytes("PROFILE_MAX_BYTES", 512 * 1024 * 1024)
_READ_CHUNK = 65536


class ResponseBodyTooLarge(Exception):
    """响应体超过 REMOTE_MAX_BODY_BYTES 上限（代理调用方转 413）。"""


def _read_bounded(resp, limit: int = None) -> bytes:
    """流式读取 HTTP 响应体，累计超过 limit 即抛 ResponseBodyTooLarge。

    resp 只要求有 read(n)（urllib response / HTTPError 均满足）。
    HTTPResponse.read(n) 的不变量：返回字节数 < n 当且仅当流结束（底层
    BufferedReader/分块读取都会凑满 n），因此"不足一块"即可安全判定 EOF；
    返回超过 n 的块只可能来自非流式实现（测试桩一次性回全量），同样视为读完。
    """
    if limit is None:
        limit = REMOTE_MAX_BODY_BYTES
    parts = []
    total = 0
    while True:
        chunk = resp.read(_READ_CHUNK)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise ResponseBodyTooLarge(
                f"响应体超过 {limit} 字节上限（REMOTE_MAX_BODY_BYTES）"
            )
        parts.append(chunk)
        if len(chunk) != _READ_CHUNK:
            break
    return b"".join(parts)


def parse_remote_hosts(raw: str) -> list:
    raw = (raw or "").strip()
    if not raw:
        return []
    entries = []
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            parsed = [parsed]
        if isinstance(parsed, list):
            entries = parsed
    except Exception:
        for part in raw.split(";"):
            bits = [b.strip() for b in part.strip().split("|")]
            if len(bits) >= 3:
                entries.append({
                    "id": bits[0], "name": bits[1] or bits[0],
                    "base": bits[2], "key": bits[3] if len(bits) > 3 else "",
                })
    result = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        hid = str(entry.get("id") or "").strip()
        base = str(entry.get("base") or entry.get("url") or "").strip().rstrip("/")
        if not REMOTE_HOST_ID_RE.fullmatch(hid) or hid == "local":
            log.warning("忽略非法的 REMOTE_HOSTS id: %r", hid)
            continue
        if not base.startswith(("http://", "https://")):
            log.warning("忽略非法的 REMOTE_HOSTS base: %r", base)
            continue
        # SSRF 防护（M-10）：环境变量配置的主机同样过目标校验，非法的整条丢弃
        if not _remote_url_allowed(base):
            log.warning("忽略被 SSRF 防护拒绝的 REMOTE_HOSTS base: %r", base)
            continue
        result[hid] = {
            "id": hid,
            "name": str(entry.get("name") or hid),
            "base": base,
            "key": str(entry.get("key") or entry.get("api_key") or "").strip(),
        }
    return list(result.values())


REMOTE_HOSTS_ENV = parse_remote_hosts(os.environ.get("REMOTE_HOSTS", ""))
UI_REMOTE_HOSTS: list = []                       # 面板里添加的远程主机，持久化在 DATA_DIR
REMOTE_HOSTS: list = list(REMOTE_HOSTS_ENV)      # 合并结果，reload_hosts() 原地刷新


# ---------- 数据目录：面板添加的远程主机 / 本机接入令牌 ----------
# Docker 部署时把宿主机目录挂到 /app/data（compose 里已预留），容器重建不丢配置。
# 二进制部署（PyInstaller 冻结）时，__file__ 指向临时解包目录，数据目录不能放那里
# （重启即丢），默认落到可执行文件同级的 ./data，可用 DATA_DIR 覆盖。
def _app_dir() -> Path:
    """返回 templates/ 与 static/ 的父目录。

    源码运行时是 app/；PyInstaller 冻结时资源被 collect_data_files('app') 放到
    _MEIPASS/app/ 下，但不同 PyInstaller 版本/spec 也可能放到 _MEIPASS 根，
    因此按实际存在的 templates/ 位置探测，避免打包后白屏。
    """
    if getattr(sys, "frozen", False):
        base = Path(getattr(sys, "_MEIPASS", str(Path(__file__).resolve().parent)))
        for cand in (base / "app", base):
            if (cand / "templates" / "index.html").is_file():
                return cand
        return base / "app"  # 兜底，构建期校验会捕获缺失
    return Path(__file__).resolve().parent


def _default_data_dir() -> Path:
    if getattr(sys, "frozen", False):
        # 跟随可执行文件所在目录，而不是临时解包目录
        return Path(sys.executable).resolve().parent / "data"
    return Path(__file__).resolve().parent / "data"


DATA_DIR = Path(os.environ.get("DATA_DIR", str(_default_data_dir())))
UI_HOSTS_FILE = DATA_DIR / "remote_hosts.json"
LINK_TOKENS_FILE = DATA_DIR / "link_tokens.json"

# 启动期数据目录写入探针：以前 DATA_DIR 没挂对/只读时要等第一个保存请求才 500，
# 而且那个请求还常常假装成功。这里在 import 期探一次，结果进启动日志与 /api/health。
_DATA_DIR_PROBE_ERROR = ""
try:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    _probe = DATA_DIR / f".write-probe-{os.getpid()}"
    _probe.write_text("ok", encoding="utf-8")
    _probe.unlink()
except Exception as e:
    _DATA_DIR_PROBE_ERROR = f"{type(e).__name__}: {e}"
    log.error("数据目录 %s 不可写：%s；配置/任务等修改将无法保存", DATA_DIR, _DATA_DIR_PROBE_ERROR)

# ---------- 端口预占（M-37，方案 B：flock 文件锁） ----------
# uvicorn 纯 CLI 启动没有 Python 入口钩子，因此在模块导入时按启动方式判定：
# 只有真的被 uvicorn 拉起（或显式 MANAGER_PORT_LOCK=1）才抢锁，测试 import
# 不受影响。锁文件放 DATA_DIR（容器内 /app/data，已被 .dockerignore 排除）；
# 独占锁随 fd 关闭 / 进程退出由内核自动释放，无需清理逻辑。
PORT_LOCK_MESSAGE = "端口已被占用，可能是另一个 manager 实例在运行"
_PORT_LOCK_FD = None


def _manager_port() -> int:
    """与 uvicorn 的 --port 对齐：显式参数 > PORT 环境变量 > 8000。"""
    argv = list(sys.argv or [])
    if "--port" in argv:
        i = argv.index("--port")
        if i + 1 < len(argv):
            try:
                return int(argv[i + 1])
            except ValueError:
                pass
    try:
        return int(os.environ.get("PORT", "8000"))
    except ValueError:
        return 8000


def _acquire_port_lock(port=None, lock_dir=None):
    """抢独占文件锁；成功返回 fd（调用方持有到进程退出），重复占用抛 RuntimeError。

    低项加固：os.open 与加锁都纳入异常捕获——Windows 并发启动时 os.open 或
    msvcrt.locking 都可能抛 PermissionError，统一转成友好的 PORT_LOCK_MESSAGE，
    不再裸抛；msvcrt 分支对锁冲突重试一次再判定占用。
    """
    port = _manager_port() if port is None else int(port)
    parent = Path(lock_dir) if lock_dir is not None else DATA_DIR
    fd = None
    try:
        parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(parent / f"port_{port}.lock", os.O_CREAT | os.O_RDWR, 0o644)
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        elif msvcrt is not None:  # pragma: no cover - Windows 本地开发
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, b"0")
            os.lseek(fd, 0, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            except PermissionError:
                # 抢占竞态：稍等重试一次；仍冲突则按占用处理。
                import time as _t
                _t.sleep(0.05)
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:  # pragma: no cover - 无锁原语的平台，放行
            return fd
    except OSError as e:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if isinstance(e, PermissionError) or (getattr(e, "winerror", None) == 33) \
                or (getattr(e, "errno", None) in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK)):
            raise RuntimeError(PORT_LOCK_MESSAGE) from e
        # 文件系统不支持/目录不可写：告警放行，可用性优先于预占检查
        log.warning("端口锁不可用（%s），跳过预占检查", e)
        return None
    return fd


def _release_port_lock(fd):
    """释放测试/短生命周期调用方持有的锁；生产进程靠进程退出自动释放。"""
    if fd is None:
        return
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_UN)
        elif msvcrt is not None:  # pragma: no cover
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    finally:
        os.close(fd)


def _should_lock_port_at_import() -> bool:
    if os.environ.get("MANAGER_PORT_LOCK") == "1":
        return True
    argv0 = Path(sys.argv[0] or "").name.lower()
    return "uvicorn" in sys.modules and (argv0.startswith("uvicorn") or argv0 == "__main__.py")


if _should_lock_port_at_import():
    try:
        _PORT_LOCK_FD = _acquire_port_lock()
    except RuntimeError as e:
        log.error("%s", e)
        raise SystemExit(str(e))

# 用 RLock：reload_hosts() 内部也加锁，而 api_hosts_add 等调用方在持锁状态下
# 再次调用它，普通 Lock 会直接死锁。
_STORE_LOCK = threading.RLock()


# 坏 JSON / 读取失败的路径 → 原因。读取侧仍按 default 返回（不阻断面板），
# 但端点能据此把「文件坏了」和「本来就没数据」区分开，不再显示「暂无」骗人。
_LOAD_ERRORS: dict = {}


def load_json_error(path) -> str:
    """给持久化端点用：返回该文件最近一次读取错误，没有则空串。"""
    return _LOAD_ERRORS.get(str(path), "")


def _load_json(path: Path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        _LOAD_ERRORS.pop(str(path), None)
        return default
    except (ValueError, UnicodeDecodeError) as e:
        # 原文件绝不在这里覆盖：用户还有机会拷出来修。下一次保存走「临时文件 +
        # 原子替换」，会自然地用新数据覆盖坏文件。
        _LOAD_ERRORS[str(path)] = f"JSON 解析失败: {e}"
        log.error("持久化文件 %s 解析失败，已按空数据加载但保留原文件: %s", path, e)
        return default
    except OSError as e:
        _LOAD_ERRORS[str(path)] = f"读取失败: {e}"
        log.error("持久化文件 %s 读取失败: %s", path, e)
        return default
    _LOAD_ERRORS.pop(str(path), None)
    return data if data is not None else default


def _save_json(path: Path, data) -> bool:
    tmp = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # R4-05：若该文件此前读取时报「内容损坏」，覆盖前先把坏文件备份为
        # <name>.<timestamp>.bad，保留用户原始数据供抢救；否则下一次保存会
        # 用新数据静默覆盖坏文件，用户积累的数据永久丢失且无从恢复。
        # 只在确认损坏时备份，正常保存不产生额外文件；备份失败不阻断保存。
        if "解析失败" in _LOAD_ERRORS.get(str(path), ""):
            try:
                import datetime as _dt
                stamp = _dt.datetime.now().strftime("%Y%m%d%H%M%S")
                bad_backup = path.with_name(path.name + f".{stamp}.bad")
                if not bad_backup.exists():
                    os.replace(str(path), str(bad_backup))
            except Exception as _be:
                log.warning("备份损坏文件 %s 失败: %s", path, _be)
        # tmp 名带 pid+随机串（M-41）：多个 manager 进程共享 DATA_DIR 时不会互覆
        tmp = path.with_name(path.name + f".{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            # 关键凭据/配置文件写后 fsync（M-41）：断电不丢已确认的写入；
            # 勾选/偏好等高频文件不强求（性能优先，靠原子替换保证不写坏）。
            if path.name in _FSYNC_FILES:
                f.flush()
                os.fsync(f.fileno())
        tmp.replace(path)
        # R4-05：坏文件已备份且新数据已原子落盘，文件恢复健康。必须清除本次
        # 「解析失败」标记，否则紧接着的第二次保存（跨秒时时间戳不同）会把
        # 刚写好的正常文件再次备份成 .bad，产生多余备份；同时健康接口会一直
        # 误报该文件损坏，直到下一次 _load_json 才被清除。
        _LOAD_ERRORS.pop(str(path), None)
        return True
    except Exception as e:
        # 写失败（典型：磁盘满 ENOSPC、data 里有不可序列化对象）时 tmp 已经创建，
        # 不清理就会每次失败留下一个 .<pid>.<rand>.tmp ——磁盘越满留存越多，
        # 反过来把情况变得更糟。这里尽力删除，删不掉也只告警。
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
        log.warning("持久化 %s 失败: %s", path, e)
        return False


# 关键文件（凭据/接入配置）：写后 fsync（M-41）
_FSYNC_FILES = {"remote_hosts.json", "link_tokens.json", "share.json"}


async def parse_json_body(request: Request) -> dict:
    """写接口统一体解析（M-29/B-04）：非法 JSON 稳定 400，不再 500。

    范本来自 share_core.py 的既有实现；要求顶层是 JSON 对象——所有调用方
    都用 body.get(...) 取字段，数组/标量本就无法工作，提前 400 更明确。
    """
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="请求体不是合法 JSON")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")
    return body


def valid_host_entry(entry: dict) -> dict:
    """校验并规范化一条远程主机记录（环境变量与面板写入共用）。"""
    hid = str(entry.get("id") or "").strip()
    base = str(entry.get("base") or entry.get("url") or "").strip().rstrip("/")
    if not REMOTE_HOST_ID_RE.fullmatch(hid) or hid == "local":
        raise ValueError(f"主机标识不合法: {hid!r}")
    if not base.startswith(("http://", "https://")):
        raise ValueError(f"主机地址不合法: {base!r}")
    # SSRF 防护（M-10）：面板添加的主机在 add 时校验一次；环回/链路本地/ .internal
    # 默认拒绝，私网默认放行（REMOTE_HOSTS_DENY_PRIVATE / ALLOW_LOOPBACK 可调）。
    if not _remote_url_allowed(base):
        raise ValueError(
            "远程主机地址被 SSRF 防护拒绝（环回/链路本地/.internal 默认禁止，"
            "私网可用 REMOTE_HOSTS_DENY_PRIVATE=1 收紧）: " + base
        )
    return {
        "id": hid,
        "name": str(entry.get("name") or hid),
        "base": base,
        "key": str(entry.get("key") or entry.get("api_key") or "").strip(),
    }


def load_ui_hosts():
    raw = _load_json(UI_HOSTS_FILE, [])
    hosts = []
    if isinstance(raw, list):
        for entry in raw:
            if isinstance(entry, dict):
                try:
                    hosts.append(valid_host_entry(entry))
                except ValueError as e:
                    log.warning("忽略 %s 里的非法主机: %s", UI_HOSTS_FILE, e)
    UI_REMOTE_HOSTS[:] = hosts


def save_ui_hosts() -> bool:
    return _save_json(UI_HOSTS_FILE, UI_REMOTE_HOSTS)


def reload_hosts():
    """环境变量主机 + 面板添加主机合并生效；同 id 时面板添加的覆盖环境变量。"""
    with _STORE_LOCK:
        merged = {h["id"]: h for h in REMOTE_HOSTS_ENV}
        for h in UI_REMOTE_HOSTS:
            merged[h["id"]] = h
        REMOTE_HOSTS[:] = list(merged.values())


load_ui_hosts()
reload_hosts()


def get_remote(host_id: str):
    for host in REMOTE_HOSTS:
        if host["id"] == host_id:
            return host
    return None


# ---------- 本机接入令牌（被控端） ----------
# 在面板「远程接入」里生成，供其他主机的面板粘贴连接串（本机地址|令牌）后
# 远控本机。令牌等同本机 API_KEY 的访问权限，保存在数据目录，重启不丢。
LINK_TOKENS: dict = {}   # token -> {"created": ts}


def load_link_tokens():
    raw = _load_json(LINK_TOKENS_FILE, {"tokens": {}})
    toks = raw.get("tokens") if isinstance(raw, dict) else None
    result = {}
    if isinstance(toks, dict):
        for tok, meta in toks.items():
            tok = str(tok).strip()
            if tok:
                result[tok] = meta if isinstance(meta, dict) else {"created": 0}
    LINK_TOKENS.clear()
    LINK_TOKENS.update(result)


def save_link_tokens() -> bool:
    return _save_json(LINK_TOKENS_FILE, {"tokens": LINK_TOKENS})


load_link_tokens()


# ---------- 只读分享：一份全局链接，令牌 + 有效期 ----------
SHARE_FILE = DATA_DIR / "share.json"
SHARE_TTLS = (3600, 21600, 86400, 604800)  # 1 小时 / 6 小时 / 24 小时 / 7 天
SHARE_STATE = {"token": "", "expires": 0, "sids": [], "ttl": 86400}


def load_share():
    raw = _load_json(SHARE_FILE, {})
    if not isinstance(raw, dict):
        return
    try:
        ttl = int(raw.get("ttl") or 86400)
    except Exception:
        ttl = 86400
    # load_share() 在模块 import 期无条件调用：expires/sids 来自存量 share.json，
    # 若被篡改成非数值/非数组，裸 int() 与字符串迭代会抛异常导致服务无法启动。
    try:
        expires = int(raw.get("expires") or 0)
    except Exception:
        expires = 0
    sids = raw.get("sids")
    if not isinstance(sids, list):
        sids = []
    SHARE_STATE["token"] = str(raw.get("token") or "")
    SHARE_STATE["expires"] = expires
    SHARE_STATE["sids"] = [str(x) for x in sids if x]
    SHARE_STATE["ttl"] = ttl if ttl in SHARE_TTLS else 86400


def save_share() -> bool:
    return _save_json(SHARE_FILE, SHARE_STATE)


def share_active(token: str) -> bool:
    token = str(token or "")
    with _STORE_LOCK:
        return bool(token) and _const_eq(token, SHARE_STATE["token"]) and SHARE_STATE["expires"] > time.time()


def share_allows(token: str, sid: str) -> bool:
    """同一次加锁校验令牌、有效期与实例白名单，避免校验间隙轮换令牌放行旧链接。"""
    token = str(token or "")
    if not token:
        return False
    with _STORE_LOCK:
        return (
            _const_eq(token, SHARE_STATE["token"])
            and SHARE_STATE["expires"] > time.time()
            and str(sid) in SHARE_STATE["sids"]
        )


load_share()


def ws_requested_subprotocols(headers) -> list:
    """读取浏览器在 WS 握手时请求的子协议列表（如 noVNC 的 binary）。

    noVNC 只有收到服务端回显的 binary 子协议才会用二进制帧解析 RFB 数据；
    代理若不回显，它会误入 base64 模式，表现为画面一直停在 Connecting。
    """
    raw = ""
    try:
        raw = headers.get("sec-websocket-protocol", "") or ""
    except Exception:
        pass
    return [p.strip() for p in str(raw).split(",") if p.strip()]


def ws_is_idle_timeout(exc: BaseException) -> bool:
    """识别 WS 读超时，避免把「暂时没数据」误判成断连。

    websocket-client 的 recv() 在 socket 超时后抛自有异常类
    WebSocketTimeoutException；标准库超时也会以 socket.timeout / TimeoutError
    出现。代理帧泵统一用 1 秒短超时轮询 stop 信号，必须把这类异常放行。
    原生 DevTools 对此最敏感：空闲十几秒就被断开会直接弹出
    “Debugging connection was closed”。
    """
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return True
    return type(exc).__name__ in ("WebSocketTimeoutException", "TimeoutException")


def ws_pump_start(pump, name: str = "ws-pump") -> "threading.Thread":
    """启动 WS 帧泵线程并保留引用（B-21）：只有保留引用，收尾时才能 join。"""
    t = threading.Thread(target=pump, daemon=True, name=name)
    t.start()
    return t


# ---------- WS 连接数上限（M-34/B-16）----------
# 每条 WS 路由一条泵线程 + 一条上游连接，多画面/反复重连场景下无上限会堆积
# 线程与 fd。全局计数（跨 5 条 WS 路由共享）超限直接 1013 拒绝，不让新连接
# 排队占资源。accept 前判定，避免先建泵再关闭的浪费。
WS_MAX_CONNECTIONS = max(1, int(os.environ.get("WS_MAX_CONNECTIONS", "64")))
_ws_conn_count = 0
_ws_conn_lock = asyncio.Lock()


async def ws_conn_begin() -> bool:
    """尝试占一个 WS 连接名额；满员返回 False（调用方 close 1013）。"""
    global _ws_conn_count
    async with _ws_conn_lock:
        if _ws_conn_count >= WS_MAX_CONNECTIONS:
            return False
        _ws_conn_count += 1
        return True


async def ws_conn_end() -> None:
    global _ws_conn_count
    async with _ws_conn_lock:
        _ws_conn_count = max(0, _ws_conn_count - 1)


def ws_limited(func):
    """WS 路由装饰器：连接数超限时在握手前拒绝（1013），全程保证释放名额。

    functools.wraps 保留原签名，FastAPI 经 inspect.signature(跟随 __wrapped__)
    拿到的仍是 (websocket, ...)，路由注册不受影响。
    """
    @functools.wraps(func)
    async def wrapper(websocket: WebSocket, *args, **kwargs):
        if not await ws_conn_begin():
            try:
                await websocket.close(code=1013, reason="WS 连接数已达上限")
            except Exception:
                pass
            return
        try:
            return await func(websocket, *args, **kwargs)
        finally:
            await ws_conn_end()
    return wrapper


async def ws_pump_cleanup(stop, pump_thread, upstream=None):
    """WS 连接收尾（B-21）：先置停止信号并关闭上游，再限时等帧泵退出。

    顺序很关键：上游 close() 会让阻塞在 recv() 里的泵线程立即返回，而不是
    干等下一个读超时；join 放线程池执行并限时 1 秒，绝不卡事件循环——
    超时仍未退出就放弃（daemon 线程随进程退出兜底）。
    """
    stop.set()
    if upstream is not None:
        # 上游 close() 可能因对端迟滞而阻塞：放到线程池并限时等待，绝不卡事件循环。
        def _close_up():
            try:
                upstream.close()
            except Exception:
                pass
        try:
            await asyncio.wait_for(run_in_threadpool(_close_up), timeout=1.0)
        except Exception:
            # 线程池排队超时时 close 可能尚未执行：直接对底层 socket 发 shutdown，
            # 本地系统调用不阻塞，能让阻塞在 recv()/send() 的泵线程立即醒来。
            try:
                sock = getattr(upstream, "sock", None)
                if sock is not None:
                    sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
    if pump_thread is not None and pump_thread.is_alive():
        await run_in_threadpool(pump_thread.join, 1.0)


def auth_exempt(path: str, method: str) -> bool:
    """免鉴权路径：面板首页、健康检查、主机列表（仅 GET），以及 noVNC 静态资源。

    noVNC 页面里的 <script>/<link> 无法携带 X-API-Key 头，且这些资源不含敏感
    信息，因此按扩展名放行；CDP 的 /<port>/json/* 仍然必须带密钥。
    注意 /api/hosts 只豁免 GET：POST/DELETE 是面板添加/删除远程主机的写操作，
    必须鉴权，否则设置 API_KEY 后任何人都能往本机挂载远程主机。
    """
    # /cast 与 /share 一样是纯页面壳：页面本身不含数据，实例列表 / CDP 命令 /
    # 抓屏 WS 各自按 API_KEY 或分享令牌鉴权，所以页面本身免鉴权打开。
    if path in ("/", "/api/health", "/share", "/cast", "/devtools", "/quiet", "/sniff"):
        return True
    if path == "/api/share/view" and method == "GET":
        return True  # 观看端没有 API_KEY，由分享令牌 + 有效期单独鉴权
    if path == "/api/hosts" and method == "GET":
        return True
    # 面板自身的 JS/CSS（/static/js/*.js、/static/panel.css）由 <script>/<link>
    # 标签加载，浏览器无法给这类请求加 X-API-Key 头。若不放行，设置 API_KEY 后
    # 首页 HTML（已豁免）虽能打开，但脚本全部 401 → showKeyMask 等密钥输入 UI
    # 无法初始化 → 面板白屏且无入口输密钥。这些是纯前端静态代码，不含数据或
    # 凭据（与上面 noVNC 静态资源同理），按 GET 放行；数据/命令通道仍走鉴权。
    if method == "GET" and path.startswith("/static/"):
        return True
    m = re.match(r"^/\d+/(.+)$", path)
    if m and method == "GET":
        rest = m.group(1)
        # DevTools frontend 资源路径不一定带扩展名，整体放行；其 WS 连接
        # 由 cdp_devtools_ws 单独校验 key，页面本身不含敏感数据。
        if rest.startswith("devtools/"):
            return True
        return not rest.startswith("json/") and bool(STATIC_RESOURCE_RE.search(rest))
    # 远端主机上的 DevTools 前端同样由通用远端代理转发。浏览器无法给 iframe
    # 加 X-API-Key 头，因此这里只放行静态前端资源；WS 仍由 remote_ws_proxy
    # 用服务端配置的远端密钥鉴权。
    if method == "GET":
        # 远端 DevTools 前端静态资源由通用远端代理转发（浏览器无法给 iframe/子资源
        # 加 X-API-Key 头）。这里只放行入口文档 inspector.html 与带静态资源扩展名的
        # 文件，避免任意路径（如远端返回的 HTML）以面板同源身份被打开；WS 仍由
        # remote_ws_proxy 用服务端配置的远端密钥鉴权。
        m = re.match(r"^/remote/[^/]+/\d+/devtools/(?:inspector\.html|"
                     r"[A-Za-z0-9_./-]+\.(?:js|mjs|css|svg|png|gif|jpe?g|ico|json|"
                     r"wasm|map|woff2?|ttf|eot))$", path)
        if m:
            return True
    return False


app = FastAPI(title="CDP Browser Manager")


class ApiKeyGuardMiddleware:
    """API 密钥鉴权中间件（纯 ASGI）。

    不用 @app.middleware("http") 的 BaseHTTPMiddleware 包装：那会把端点放到
    独立 task 里执行，端点内 ContextVar.set()（如 AUDIT_DONE）无法传播回
    外层中间件。纯 ASGI 与端点同处一个协程链，鉴权行为与拆分前完全一致。
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            path = scope.get("path", "")
            if API_KEY and not auth_exempt(path, scope.get("method", "")):
                from starlette.datastructures import Headers
                from urllib.parse import parse_qsl
                supplied = Headers(scope=scope).get("x-api-key", "")
                if not supplied:
                    qs = dict(parse_qsl(scope.get("query_string", b"").decode("latin-1")))
                    supplied = qs.get("ticket", "") or qs.get("key", "")
                # 清单 33：鉴权失败按客户端 host 计数，窗口内达阈值临时锁定（429 + Retry-After）。
                client = scope.get("client")
                client_host = (client[0] if client else "unknown") or "unknown"
                sec = _security()
                if sec is not None:
                    wait = sec.auth_locked(client_host)
                    # 管理员解锁入口：锁定期内仍接受正确密钥访问，避免把自己永久锁在门外
                    # （密钥错误时照常落入下方失败计数，不能用来爆破）。
                    unlock_path = path.startswith("/api/auth/lockouts") and key_ok(supplied)
                    if wait > 0 and not unlock_path:
                        secs = max(1, int(wait + 0.999))
                        resp = JSONResponse(
                            status_code=429,
                            content={"detail": f"鉴权失败次数过多，已临时锁定，请 {secs} 秒后重试",
                                     "code": "auth_locked", "retry_after": secs},
                            headers={"Retry-After": str(secs)})
                        await resp(scope, receive, send)
                        return
                if not key_ok(supplied):
                    response_status, detail, retry_secs = 401, "API 密钥无效或缺失", 0
                    if sec is not None:
                        info = sec.auth_fail(client_host)
                        if info.get("locked"):
                            response_status = 429
                            retry_secs = max(1, int(info.get("retry_after") or 1))
                            detail = f"鉴权失败次数过多，已临时锁定，请 {retry_secs} 秒后重试"
                    if response_status == 401:
                        resp = JSONResponse(status_code=401, content={"detail": detail})
                    else:
                        resp = JSONResponse(status_code=429,
                                            content={"detail": detail, "code": "auth_locked",
                                                     "retry_after": retry_secs},
                                            headers={"Retry-After": str(retry_secs)})
                    await resp(scope, receive, send)
                    return
                if sec is not None:
                    sec.auth_ok(client_host)
                # 清单 28：通过鉴权后再做角色越权判定（观察员只读 / 操作员禁管理员操作）。
                # 未设置 API_KEY 时 role 为 "admin"，直接放行，旧部署行为零变化。
                ac = _access()
                role, _kind = ac.role_for(supplied) if ac is not None else ("admin", "open")
                deny = ac.role_denies(role, scope.get("method", ""), path) if ac is not None else None
                if deny:
                    resp = JSONResponse(status_code=403,
                                        content={"detail": deny, "role": role or "",
                                                 "code": "role_forbidden"})
                    await resp(scope, receive, send)
                    return
        await self.app(scope, receive, send)


app.add_middleware(ApiKeyGuardMiddleware)


@app.post("/api/ticket")
async def api_ticket_create(request: Request):
    """用长期凭据换一张短期票据；票据本身不能再换票（防无限续期提权）。

    ApiKeyGuardMiddleware 会先做通用鉴权，这里对「换票」单独收紧：
    必须持有 API_KEY 或 LINK_TOKENS 中的长期凭据。
    """
    if not long_lived_key_ok(request_credential(request)):
        raise HTTPException(status_code=401, detail="API 密钥无效或缺失（票据不能换票据）")
    role, _kind = _access().role_for(request_credential(request))
    if role not in ("admin", "operator", "viewer"):
        raise HTTPException(status_code=403, detail="无法确定凭据角色，拒绝换票")
    try:
        ticket = ticket_create(role)
    except OverflowError:
        raise HTTPException(status_code=429, detail="票据池已满，请稍后重试") from None
    return {"ticket": ticket, "ttl": UI_TICKET_TTL}


# 写操作统一审计：所有 POST/PUT/DELETE 由中间件自动落一条（http.<method> +
# 路径 + 状态码），此前没有手动审计的 hosts / 令牌 / 分享 / 注入 / 定时任务 /
# 实例启停 / 批量执行等约 30 个写路由由此一次覆盖。
# - 处理器里已手动 audit() 过的请求由 AUDIT_DONE 标记去重（见 store_core.py），
#   不产生"语义化 + http"两条重复记录。
# - 高频同步类路由跳过：监控勾选 / 面板偏好是多面板互推（每次勾选 N×M 次写入）、
#   票据是每页面打开都要换的一次性凭据、审计自身是读写通道，记进审计只有刷屏价值。
AUDIT_SKIP_PATHS = ("/api/audit", "/api/monitor/sids", "/api/prefs", "/api/ticket")

# R3-08：401/403 洪水不再逐条触发审计整文件读写。按 (status, path 前缀) 聚合，
# 每累计 AUTH_FAIL_FLUSH_EVERY 次才落一条 http.auth_denied 汇总记录；DEBUG 级别
# 每条留 trace。key 取 path 的前两段（有界），避免攻击者伪造任意 path 撑爆计数器。
AUTH_FAIL_FLUSH_EVERY = max(1, int(os.environ.get("AUTH_FAIL_FLUSH_EVERY", "50")))
_auth_fail_counts: dict = {}
_auth_fail_lock = threading.Lock()


def _auth_fail_bucket(status_code: int, path: str) -> tuple:
    seg = [s for s in path.split("/") if s]
    return (status_code, "/".join(seg[:2])[:80])


def _record_auth_failure(status_code: int, path: str) -> bool:
    """累计一条未授权写尝试；返回是否应落一条聚合审计（达到 flush 阈值）。

    返回值供中间件决定是否调用 audit_async——绝大多数 401 只累加内存计数，
    不产生磁盘 IO。保留「未授权尝试可观测」：DEBUG 全量、INFO 每阈值一条。
    """
    key = _auth_fail_bucket(status_code, path)
    log.debug("未授权写尝试 %s %s", status_code, path)
    with _auth_fail_lock:
        n = _auth_fail_counts.get(key, 0) + 1
        _auth_fail_counts[key] = n
        # 限制 key 数量，防止 path 前缀枚举导致计数字典无界增长。
        if len(_auth_fail_counts) > 256:
            for k in list(_auth_fail_counts)[:128]:
                _auth_fail_counts.pop(k, None)
    should_flush = (n % AUTH_FAIL_FLUSH_EVERY == 0)
    if should_flush:
        log.info("未授权写尝试累计 %d 次: %s %s", n, key[0], key[1])
    return should_flush


class AuditWriteMiddleware:
    """纯 ASGI 中间件（不用 @app.middleware 的 BaseHTTPMiddleware 包装）。

    BaseHTTPMiddleware 会把端点放到独立 task 里执行，端点内 ContextVar.set()
    无法传播回中间件，AUDIT_DONE 去重会失效；纯 ASGI 与端点同处一个协程链，
    标记可见，行为正确。
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] not in ("POST", "PUT", "DELETE"):
            return await self.app(scope, receive, send)
        path = scope.get("path", "")
        if any(path == p or path.startswith(p + "/") for p in AUDIT_SKIP_PATHS):
            return await self.app(scope, receive, send)
        # /remote/<host>/... 代理写操作归属到对应远端主机，便于按主机追责。
        parts = path.split("/", 3)
        host = parts[2] if len(parts) > 3 and parts[1] == "remote" else "local"
        status = {"code": 0}

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                status["code"] = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            # 审计绝不影响主操作；即使请求处理抛异常也留痕。
            # IO 走 audit_async（线程池），2000 行 JSON 的读写不卡事件循环。
            try:
                if not AUDIT_DONE.get():
                    code = status["code"]
                    if code in (401, 403):
                        # R3-08：未授权尝试聚合，不逐条做整文件 load+save。
                        if _record_auth_failure(code, path):
                            await audit_async(
                                "http.auth_denied", host=host,
                                detail=f"未授权写尝试累计（{code} {path.split('/')[1:3]}）",
                            )
                    else:
                        await audit_async(
                            f"http.{scope['method'].lower()}", host=host,
                            detail=f"{scope['method']} {path} -> {code or 'ERR'}",
                        )
            except Exception as e:
                log.warning("审计中间件写入失败: %s", e)


app.add_middleware(AuditWriteMiddleware)


# ---------- 全局请求限流（R3-10）----------
# 纯 ASGI 令牌桶，按 (client host + 端点类) 分桶，优先收紧票据与批量执行。
# 默认开启但阈值宽松（远高于既有测试频率）；RATE_LIMIT_ENABLED=0 可整体关闭。
# 不引入外部依赖、不建任何后台线程——令牌按调用时刻惰性补充。
RATE_LIMIT_ENABLED = os.environ.get("RATE_LIMIT_ENABLED", "1") != "0"
RATE_LIMIT_DEFAULT = max(1, int(os.environ.get("RATE_LIMIT_DEFAULT", "600")))   # 通用：次/分钟
RATE_LIMIT_TICKET = max(1, int(os.environ.get("RATE_LIMIT_TICKET", "300")))     # 换票（防暴力）
RATE_LIMIT_BATCH = max(1, int(os.environ.get("RATE_LIMIT_BATCH", "300")))       # 批量执行（防长耗时占用）
_rate_buckets: dict = {}       # key -> (tokens, last_ts)
_rate_lock = threading.Lock()


def _rate_category(path: str, method: str) -> str:
    if path == "/api/ticket":
        return "ticket"
    if path == "/api/batch/exec":
        return "batch"
    if method in ("POST", "PUT", "DELETE"):
        return "write"
    return "default"


def _rate_capacity(category: str) -> int:
    if category == "ticket":
        return RATE_LIMIT_TICKET
    if category == "batch":
        return RATE_LIMIT_BATCH
    return RATE_LIMIT_DEFAULT


def _rate_check(key: tuple, category: str) -> float:
    """消耗一个令牌，返回不足时需等待的秒数（0 表示放行）。线程安全。"""
    capacity = _rate_capacity(category)
    refill = capacity / 60.0  # 每秒补充
    now = time.monotonic()
    with _rate_lock:
        tokens, last = _rate_buckets.get(key, (float(capacity), now))
        tokens = min(float(capacity), tokens + (now - last) * refill)
        allowed = tokens >= 1.0
        _rate_buckets[key] = (tokens - 1.0, now) if allowed else (tokens, now)
        # 限制桶数量，防 host 伪造 / 大量独立 IP（IPv6 每客户端唯一地址）撑爆内存。
        # 必须两分支都执行：旧实现放在「被限流」分支里，放行快路径提前 return 会跳过
        # 清理，导致只增不减的慢速内存泄漏（实测 3000 个不同 host 放行后桶数=3000）。
        if len(_rate_buckets) > 1024:
            for k in list(_rate_buckets)[:512]:
                _rate_buckets.pop(k, None)
        return 0.0 if allowed else (1.0 - tokens) / refill


class RateLimitMiddleware:
    """全局请求限流（纯 ASGI）：超限返回 429 + Retry-After。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = scope.get("path", "")
        # 静态资源与根目录不参与限流（前端加载高峰不应被误伤）。
        if path == "/" or path.startswith("/static/"):
            return await self.app(scope, receive, send)
        client = scope.get("client")
        host = client[0] if client else "unknown"
        category = _rate_category(path, scope.get("method", "GET"))
        wait = _rate_check((host, category), category) if RATE_LIMIT_ENABLED else 0.0
        if wait > 0:
            resp = JSONResponse(
                status_code=429,
                content={"detail": "请求过于频繁，请稍后重试"},
                headers={"Retry-After": str(max(1, int(wait + 0.999)))},
            )
            return await resp(scope, receive, send)
        return await self.app(scope, receive, send)


app.add_middleware(RateLimitMiddleware)


class _BodyTooLarge(Exception):
    """chunked 请求体超限时由 limited_receive 抛出，中断端点处理。"""


class RequestBodyLimitMiddleware:
    """入站请求体大小上限（纯 ASGI）：超限 413，绝不把整份 body 读进内存。

    优先用 Content-Length 判定——浏览器 fetch/XHR、curl、requests 发 JSON 时
    都会带这个头，判断零成本且能在读 body 之前就拒绝。没有 Content-Length 的
    chunked 请求再用 receive 包装累计字节：超限时提前结束 body（端点读到截断的
    JSON 会得到 400），而不是继续把后续分片读进内存。
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        limit = MAX_REQUEST_BODY_BYTES
        for key, value in (scope.get("headers") or []):
            if key == b"content-length":
                try:
                    declared = int(value)
                except (TypeError, ValueError):
                    break
                if declared > limit:
                    resp = JSONResponse(
                        status_code=413,
                        content={"detail": f"请求体过大（上限 {limit} 字节）"},
                        headers={"Connection": "close"},
                    )
                    return await resp(scope, receive, send)
                break

        total = 0
        truncated = False
        replaced = False
        started = False

        async def _too_large_response():
            return JSONResponse(
                status_code=413,
                content={"detail": f"请求体过大（上限 {limit} 字节）"},
                headers={"Connection": "close"},
            )

        async def limited_receive():
            nonlocal total, truncated
            # 先查超限标志再等待下一条消息，避免下游捕获异常后重读时挂起。
            if truncated:
                raise _BodyTooLarge()
            message = await receive()
            if message.get("type") == "http.request":
                chunk = message.get("body") or b""
                total += len(chunk)
                if total > limit:
                    # 立即中断端点读取，避免合法 JSON 前缀（如 "{}"）触发写操作。
                    truncated = True
                    raise _BodyTooLarge()
            return message

        async def send_with_limit(message):
            nonlocal replaced, started
            if replaced:
                return
            # 端点吞掉异常并自行返回 2xx/4xx 时，仍在响应头发出前改判 413。
            if truncated and message.get("type") == "http.response.start" and not started:
                replaced = True
                await (await _too_large_response())(scope, receive, send)
                return
            started = True
            await send(message)

        try:
            return await self.app(scope, limited_receive, send_with_limit)
        except _BodyTooLarge:
            if not replaced and not started:
                replaced = True
                await (await _too_large_response())(scope, receive, send)


app.add_middleware(RequestBodyLimitMiddleware)


class SecurityHeadersMiddleware:
    """给所有 HTTP 响应补基础安全响应头（纯 ASGI）。

    对自有页面补 CSP 与 Permissions-Policy；原生 DevTools frontend 与端口/远端
    代理页面（/<port>/...、/remote/...）不注入 CSP —— DevTools frontend 重度依赖
    inline script / eval，注入会让 inspector.html 白屏（历史踩坑，见 devtools_core
    里对 <meta http-equiv=CSP> 的剥离）；noVNC 等透传页面的脚本形态不受本项目管理。
    各项对现有页面均兼容：

    - X-Frame-Options: SAMEORIGIN —— /devtools 同屏页与抓屏页的同源 iframe 正常，
      但第三方站点无法把管理面板 / 分享页 frame 进去做点击劫持。
    - X-Content-Type-Options: nosniff —— 阻止浏览器把响应当成声明之外的 MIME 执行。
    - Referrer-Policy: no-referrer —— 独立页面 URL 可能带短期票据或密钥，
      不向任何资源请求发送 Referer，避免凭据落入访问日志（R17 收紧）。
    - Content-Security-Policy（仅自有页面）—— 资源收敛到同源 + ws/wss，
      面板内联事件处理器保留 'unsafe-inline'。
    - Permissions-Policy —— 关闭相机、麦克风、定位等面板不需要的浏览器能力。

    放在中间件栈最外层，连 401 / 413 / 429 这类中间件直接生成的响应也覆盖到。
    端点若已显式给出同名头则不覆盖（保留代理响应自带的策略）。
    """

    _HEADERS = (
        (b"x-content-type-options", b"nosniff"),
        (b"referrer-policy", b"no-referrer"),
        (b"x-frame-options", b"SAMEORIGIN"),
        (b"permissions-policy", b"camera=(), microphone=(), geolocation=()"),
    )

    # 自有管理页面的 CSP。面板前端大量使用内联 onclick/onchange 与内联 style，
    # 所以 script-src/style-src 必须保留 'unsafe-inline'；其余全部收敛到同源，
    # object-src 禁止插件内容，base-uri/form-action 防止注入改写基底与表单外发。
    # 资源全部同源（VNC/DevTools 都走同源代理），图片与抓屏帧用 data:/blob:。
    _CSP = (
        b"default-src 'self'; "
        b"script-src 'self' 'unsafe-inline'; "
        b"style-src 'self' 'unsafe-inline'; "
        b"img-src 'self' data: blob:; "
        b"font-src 'self' data:; "
        b"connect-src 'self' ws: wss:; "
        b"frame-src 'self' blob:; "
        b"media-src 'self' blob:; "
        b"object-src 'none'; "
        b"base-uri 'self'; "
        b"form-action 'self'; "
        b"frame-ancestors 'self'"
    )

    @staticmethod
    def _csp_exempt(path: str) -> bool:
        """这些路径不注入 CSP：DevTools 前端、端口代理与远端代理页面。

        - /<port>/devtools/...（原生 DevTools frontend）重度依赖 inline script /
          eval，任何可用 CSP 都会让 inspector.html 白屏（见 devtools_core 的 meta 剥离）。
        - /<port>/... 与 /remote/<host>/... 是透传的容器页面（noVNC 等），
          其脚本/worker 形态不受本项目管理，注入后可能直接打不开画面。
        注意：面板自有 /devtools 同屏页不是代理页，必须正常下发 CSP。
        """
        segs = [s for s in path.split("/") if s]
        if segs and segs[0].isdigit():
            return True
        if segs and segs[0] == "remote":
            return True
        return False

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = scope.get("path", "") or ""

        async def send_with_headers(message):
            if message.get("type") == "http.response.start":
                headers = list(message.get("headers") or [])
                present = {k.lower() for k, _ in headers}
                for key, value in self._HEADERS:
                    if key not in present:
                        headers.append((key, value))
                if b"content-security-policy" not in present and not self._csp_exempt(path):
                    headers.append((b"content-security-policy", self._CSP))
                message = dict(message, headers=headers)
            await send(message)

        return await self.app(scope, receive, send_with_headers)


app.add_middleware(SecurityHeadersMiddleware)


# 用绝对路径定位模板，避免从别的目录启动 uvicorn 时找不到 templates。
templates = Jinja2Templates(directory=str(_app_dir() / "templates"))


def _map_unexpected(e: Exception, code: int = 500) -> HTTPException:
    """兜底异常转 HTTPException；已带语义的 HTTPException 原样透出。

    端点里 `except Exception as e: raise HTTPException(500, str(e))` 会把内层
    已经分好类的错误降级成 500：Docker 守护进程不可用时 _LazyDockerClient 抛的是
    HTTPException(503)，被兜底后变成 500，detail 里却明写着 "503: Docker 暂不可用"
    ——状态码与文案自相矛盾，监控侧也会把一个「等 10 秒就好」的可重试状况记成
    内部错误。凡是已经转换好的 HTTPException，都不该再被兜底改写。
    """
    if isinstance(e, HTTPException):
        return e
    return HTTPException(status_code=code, detail=str(e))


# Docker 客户端（M-44/B-26）：import 期 socket 暂不可用（Docker 重启窗口、
# 容器启动竞态）时不再让整个 manager 起不来——降级为惰性代理，首次真正
# 调用 Docker API 时重试 from_env；仍失败则以 503 暴露（/api/health 探针
# 本身走 client.ping，会被代理重试逻辑覆盖）。
class _LazyDockerClient:
    """from_env 失败时的占位客户端：属性访问时重试并替换全局 client。"""

    def __getattr__(self, name):
        global client
        if client is None or isinstance(client, _LazyDockerClient):
            try:
                client = docker.from_env()
            except Exception as e:
                raise HTTPException(
                    status_code=503, detail=f"Docker 暂不可用（稍后自动重试）: {e}"
                )
        return getattr(client, name)


def _local_backend_active() -> bool:
    """当前是否本地进程后端（local 模式无需 Docker，也不该在启动期导入 docker SDK）。"""
    try:
        return bool(_lr().is_local())
    except Exception:
        return False


if _local_backend_active():
    # 本地后端：跳过 docker.from_env()（省一次必然失败的连接尝试 + 约 14MB 导入内存）。
    # 后续若真有端点访问 client，_LazyDockerClient 会按需重试 from_env。
    client = _LazyDockerClient()
else:
    try:
        client = docker.from_env()
    except Exception as _docker_err:
        log.warning("Docker 客户端初始化失败，降级为惰性重试: %s", _docker_err)
        client = _LazyDockerClient()
# 完整内核与无头内核是两份独立镜像，改哪个只重新构建哪个。
# 兼容旧部署：若仍只设置了 BROWSER_IMAGE，则作为 full 镜像沿用。
BROWSER_IMAGE_FULL = os.environ.get(
    "BROWSER_IMAGE_FULL",
    os.environ.get("BROWSER_IMAGE", "ghcr.io/forallcodesouls/cdp-browser-full:latest"),
)
BROWSER_IMAGE_HEADLESS = os.environ.get(
    "BROWSER_IMAGE_HEADLESS", "ghcr.io/forallcodesouls/cdp-browser-headless:latest"
)


# 三种启动方式：有头完整 Chrome、老无头壳、完整 Chrome 新无头；两种无头都需身份补丁。
# headless-new 复用 full 镜像——里面已有完整 Chrome，加 --headless=new 即可，无需第三份镜像。
VALID_BROWSER_MODES = ("full", "headless", "headless-new")
HEADLESS_MODES = ("headless", "headless-new")

# 浏览器启动器：只决定「谁把 chrome 二进制拉起来」，CDP 端口/参数/协议完全一致，
# 外部程序的连接方式一点不变。
#   chrome : start.sh 直接启动 chrome（默认，与历史版本行为完全一致）
#   pydoll : 容器内用 pydoll 这个 Python CDP 库启动同一个 chrome
#            —— 需要镜像内装 python3 + pydoll-python；镜像缺失时 start.sh 会回退 chrome。
VALID_BROWSER_LAUNCHERS = ("chrome", "pydoll")
DEFAULT_BROWSER_LAUNCHER = "chrome"


def normalize_browser_launcher(name) -> str:
    """非法/空值统一落到默认启动器，保证老数据、老前端照常工作。"""
    key = str(name or "").strip().lower()
    return key if key in VALID_BROWSER_LAUNCHERS else DEFAULT_BROWSER_LAUNCHER


def parse_browser_stealth(value) -> bool:
    """把请求里的 browser_stealth 解析成布尔（兼容 true / "1" / "on" / "yes"）。

    两种启动器都支持伪装：chrome 直接启动由 start.sh 加 WebRTC 参数并用
    chrome_stealth.py 写偏好，pydoll 由 pydoll_start.py 设 options，效果一致。
    """
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


# VNC 刷新档：只控制完整内核里 x11vnc 的采集节流（-wait 轮询 / -defer 合并延迟），
# 前端 noVNC 的 quality/compression 只影响清晰度与带宽，改不了帧率。
# 档位是**全局**的：面板一次切换对所有实例生效，且持久化到 DATA_DIR，重启不丢。
# 对运行中的实例用 x11vnc -R 热改参数（无需重建容器、不断开 noVNC）；
# 新建实例时仍把参数写进 start.sh 环境变量，容器启动即按当前全局档位运行。
# 默认值与 x11vnc 自带默认一致（20/30ms），旧实例行为不变。
VNC_REFRESH_LABEL = "cdp.vnc.refresh"
VNC_REFRESH_PROFILES = {
    "standard": {"wait": 20, "defer": 30, "label": "标准"},
    "fast": {"wait": 10, "defer": 10, "label": "快速"},
    "ultra": {"wait": 0, "defer": 0, "label": "极速"},
}
VNC_REFRESH_FILE = DATA_DIR / "vnc_refresh.json"


def normalize_vnc_refresh(name: str) -> str:
    key = str(name or "").strip().lower()
    return key if key in VNC_REFRESH_PROFILES else "standard"


def get_global_vnc_refresh() -> str:
    with _STORE_LOCK:
        raw = _load_json(VNC_REFRESH_FILE, {})
        # 存量文件被篡改成非 dict 时 .get 会抛 AttributeError，导致面板 500。
        refresh = raw.get("refresh", "standard") if isinstance(raw, dict) else "standard"
        return normalize_vnc_refresh(refresh)


def set_global_vnc_refresh(name: str) -> str:
    key = normalize_vnc_refresh(name)
    with _STORE_LOCK:
        _save_json(VNC_REFRESH_FILE, {"refresh": key})
    return key


def apply_vnc_refresh_to_running(key: str) -> dict:
    """对所有运行中的完整内核实例热改 x11vnc 采集节流（-R wait/defer）。

    x11vnc 的 -R 通过 X11 属性通道与已运行的实例通信，无需重启容器、
    不会断开 noVNC 连接。无头实例没有 x11vnc，跳过。
    """
    key = normalize_vnc_refresh(key)
    vp = VNC_REFRESH_PROFILES[key]
    done, failed = [], []
    with LOCK:
        targets = [
            (sid, dict(item)) for sid, item in INSTANCES.items()
            if item.get("status") == "running" and item.get("browser_mode") == "full"
        ]
    for sid, item in targets:
        cid = item.get("container_id")
        try:
            c = client.containers.get(cid)
            # -R 走 X11 属性通道，容器内需带 DISPLAY；x11vnc 启动时未带 -noremote，
            # 默认 yesremote，热改被接受。用 && 串联，任一条失败都反映到退出码，
            # 不能用 "; echo ok"——那样退出码永远 0，会把失败误报成成功。
            script = (
                f"DISPLAY=:99 x11vnc -R wait:{vp['wait']} >/dev/null 2>&1 && "
                f"DISPLAY=:99 x11vnc -R defer:{vp['defer']} >/dev/null 2>&1"
            )
            # Docker SDK 的 Container.exec_run 不接受 timeout 参数（传了会抛 TypeError
            # 导致每次热改都失败）；x11vnc -R 为即发即返的 X11 属性写入，直接调用即可。
            code, out = c.exec_run(["sh", "-c", script])
            if code != 0:
                failed.append({"sid": sid[:8], "error": "x11vnc -R 执行失败"})
                log.warning("实例 %s 热改 VNC 刷新失败: code=%s", sid[:8], code)
                continue
            with LOCK:
                if sid in INSTANCES:
                    INSTANCES[sid]["vnc_refresh"] = key
            done.append(sid[:8])
        except Exception as e:
            failed.append({"sid": sid[:8], "error": str(e)[:120]})
            log.warning("实例 %s 热改 VNC 刷新异常: %s", sid[:8], e)
    return {"refresh": key, "applied": done, "failed": failed}


def image_for_mode(browser_mode: str) -> str:
    """按内核选择对应的浏览器镜像。headless-new 复用 full 镜像。"""
    return BROWSER_IMAGE_HEADLESS if browser_mode == "headless" else BROWSER_IMAGE_FULL


# 是否由 manager 自行拉取浏览器镜像。默认开启：Dockge / 部分 compose 面板更新时会跳过
# 带 profile 的占位服务，导致两份 browser 镜像长期停留在旧版本，容器启动即崩溃。
AUTO_PULL_IMAGES = os.environ.get("AUTO_PULL_IMAGES", "1").strip().lower() not in (
    "0", "false", "no", "off"
)
# 定时自动更新：manager 每 N 小时检查一次浏览器镜像，仅当无实例运行时才真正拉取。
try:
    AUTO_UPDATE_INTERVAL_HOURS = max(1, int(os.environ.get("AUTO_UPDATE_INTERVAL_HOURS", "6")))
except ValueError:
    AUTO_UPDATE_INTERVAL_HOURS = 6

# 自动更新运行状态，供设置页展示「上次/下次检查时间、结果」。
AUTO_UPDATE_STATE = {
    "enabled": AUTO_PULL_IMAGES,
    "interval_hours": AUTO_UPDATE_INTERVAL_HOURS,
    "last_check": 0.0,
    "next_check": time.time() + float(os.environ.get("AUTO_UPDATE_START_DELAY", "5")),
    "last_status": "pending",   # pending / up_to_date / updated / skipped / error / disabled
    "last_detail": "尚未检查",
    "last_result": {},
}
AUTO_UPDATE_LOCK = threading.Lock()
PULL_LOCK = threading.Lock()

# 镜像更新检测缓存：避免面板轮询时反复打 GHCR API。
IMAGE_STATUS_CACHE = {"ts": 0.0, "data": {}, "ttl": 600.0}
IMAGE_STATUS_LOCK = threading.Lock()
IMAGE_STATUS_TTL = 600.0


def _split_repo_tag(image: str) -> tuple:
    """从 ghcr.io/owner/repo:tag 解析出 (owner/repo, tag)。"""
    name = image
    tag = "latest"
    tail = image.rsplit("/", 1)[-1]
    if ":" in tail:
        name, tag = image.rsplit(":", 1)
    if "/" in name:
        name = name.split("/", 1)[1]  # 去掉 registry host
    return name, tag


def local_image_digest(image: str) -> str:
    """读取本地镜像的 manifest 摘要（RepoDigests）。"""
    try:
        img = client.images.get(image)
    except Exception:
        return ""
    repo, _ = _split_repo_tag(image)
    for rd in img.attrs.get("RepoDigests") or []:
        if rd.split("@")[0].endswith(repo):
            return rd.split("@", 1)[1]
    rds = img.attrs.get("RepoDigests") or []
    return rds[0].split("@", 1)[1] if rds else ""


def remote_image_digest(image: str) -> str:
    """通过 GHCR 匿名 API 读取远端 latest 的 manifest 摘要。失败时抛异常由调用方降级。"""
    import urllib.request

    repo, tag = _split_repo_tag(image)
    scope = quote(f"repository:{repo}:pull", safe="")
    token_url = f"https://ghcr.io/token?scope={scope}&service=ghcr.io"
    with urllib.request.urlopen(token_url, timeout=10) as resp:
        token = json.load(resp)["token"]
    req = urllib.request.Request(
        f"https://ghcr.io/v2/{repo}/manifests/{tag}",
        method="HEAD",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": (
                "application/vnd.oci.image.index.v1+json, "
                "application/vnd.docker.distribution.manifest.list.v2+json, "
                "application/vnd.oci.image.manifest.v1+json"
            ),
        },
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return resp.headers.get("Docker-Content-Digest", "")


def check_images_status(force: bool = False) -> dict:
    """对比本地与远端镜像摘要，判断是否有新版本。

    带缓存，失败自动降级不影响面板。远端摘要做三次采样取多数，避免 GHCR/CDN
    多节点抖动或 CI 正在推送时出现"有更新/已是最新"反复横跳：

    - 三次里至少两次一致才算「已确认」；无法确认时不翻转上一轮的结论（黏性），
      并标记为 checking，前端显示「检测中」而不是「已是最新」。
    - 有未确认项时用短缓存尽快重试，避免错误结论停留 10 分钟。
    - single-flight（M-43）：多个面板同时刷状态页时只放一个请求出去真正查
      GHCR，其余直接拿缓存（没有缓存就返回 checking），避免 N 个面板触发
      N×3 次远端采样。
    """
    global _IMAGE_STATUS_INFLIGHT
    # 缓存命中检查不加飞行锁：热路径零成本
    now = time.time()
    with IMAGE_STATUS_LOCK:
        cached = IMAGE_STATUS_CACHE["data"]
        cache_ttl = IMAGE_STATUS_CACHE.get("ttl", IMAGE_STATUS_TTL)
        if not force and cached and now - IMAGE_STATUS_CACHE["ts"] < cache_ttl:
            return cached
    # single-flight：已有同款检测在跑就不再叠加（非 force 时退回缓存/空态）
    acquired = _IMAGE_STATUS_INFLIGHT.acquire(blocking=False)
    if not acquired:
        with IMAGE_STATUS_LOCK:
            cached = IMAGE_STATUS_CACHE["data"]
        if cached:
            return cached
        return {k: {"status": "checking"} for k in ("full", "headless")}
    try:
        return _check_images_status_uncached(force)
    finally:
        _IMAGE_STATUS_INFLIGHT.release()


_IMAGE_STATUS_INFLIGHT = threading.Semaphore(1)


def _check_images_status_uncached(force: bool = False) -> dict:
    now = time.time()
    with IMAGE_STATUS_LOCK:
        cached = IMAGE_STATUS_CACHE["data"]
        prev = cached or {}

    result = {}
    any_checking = False
    for label, image in (("full", BROWSER_IMAGE_FULL), ("headless", BROWSER_IMAGE_HEADLESS)):
        local = local_image_digest(image)
        samples = []
        err = ""
        for i in range(3):
            if i:
                time.sleep(0.3)
            try:
                samples.append(remote_image_digest(image))
            except Exception as e:
                err = f"{type(e).__name__}: {e}"
                log.debug("查询 %s 远端镜像摘要失败: %s", label, err)
        # 取出现次数最多的摘要；三次全不同则视为抖动，本轮不确认。
        remote = ""
        confirmed = False
        if samples:
            counts = {}
            for s in samples:
                counts[s] = counts.get(s, 0) + 1
            remote, hits = max(counts.items(), key=lambda kv: kv[1])
            confirmed = hits >= 2
            if not confirmed:
                log.warning(
                    "%s 远端摘要三次采样不一致，本轮未确认（%s）",
                    label, "/".join(s[:12] for s in samples),
                )

        # 无法可靠确认时，沿用上一轮的结论，避免状态翻转；并标记检测中。
        prev_item = prev.get(label, {}) if isinstance(prev, dict) else {}
        if confirmed and local and remote:
            available = remote != local
            checking = False
        else:
            available = bool(prev_item.get("update_available", False))
            checking = True
            any_checking = True

        if checking:
            status = "checking"
        elif available:
            status = "update_available"
        else:
            status = "up_to_date"

        result[label] = {
            "image": image,
            "local": local[:19] if local else "",
            "remote": remote[:19] if remote else "",
            "local_missing": not local,
            "remote_unknown": not remote,
            "unstable": not confirmed,
            "confirmed": confirmed,
            "status": status,
            # checking 时保留历史结论，避免连续抖动把"有更新"抹掉；前端另按 status 显示"检测中"。
            "update_available": bool(available),
            "error": err if not remote else "",
        }

    ttl = 60.0 if any_checking else IMAGE_STATUS_TTL
    with IMAGE_STATUS_LOCK:
        IMAGE_STATUS_CACHE["ts"] = now
        IMAGE_STATUS_CACHE["ttl"] = ttl
        IMAGE_STATUS_CACHE["data"] = result
    return result


def pull_browser_images() -> dict:
    """拉取 full + headless 两份浏览器镜像，返回每份结果。线程安全、失败不影响 manager。"""
    if _lr().is_local():
        return {"skipped": True, "detail": "本地进程模式不使用容器镜像；请用 browser_fetch.py 更新内核"}
    targets = (("full", BROWSER_IMAGE_FULL), ("headless", BROWSER_IMAGE_HEADLESS))
    seen = set()
    results = {}
    with PULL_LOCK:
        for label, image in targets:
            if image in seen:
                continue
            seen.add(image)
            try:
                log.info("开始拉取 %s 浏览器镜像: %s", label, image)
                client.images.pull(image)
                # 拉取成功 ≠ 拉到最新版本：CI 正在构建时，registry 上还是旧 manifest，
                # pull 会正常返回，但拉到的是上一版镜像。用摘要复核并如实告知。
                local = local_image_digest(image)
                try:
                    remote = remote_image_digest(image)
                except Exception as e:
                    remote = ""
                    log.debug("复核 %s 远端摘要失败: %s", label, e)
                stale = bool(remote and local and local != remote)
                results[label] = {
                    "image": image,
                    "ok": True,
                    "stale": stale,
                    "local": local[:19] if local else "",
                    "remote": remote[:19] if remote else "",
                }
                if stale:
                    log.warning(
                        "浏览器镜像 %s 拉取到的不是远端最新（本地 %s / 远端 %s），"
                        "可能 CI 仍在构建，请稍后重试",
                        label, local[:19], remote[:19],
                    )
                else:
                    log.info("浏览器镜像已更新: %s (%s)", label, image)
            except Exception as e:
                results[label] = {"image": image, "ok": False, "error": str(e)}
                log.warning("浏览器镜像拉取失败: %s (%s) - %s", label, image, e)
    # 拉取后本地摘要已变，清掉检测缓存，让红点下次读取立即反映最新状态。
    with IMAGE_STATUS_LOCK:
        IMAGE_STATUS_CACHE["ts"] = 0.0
        IMAGE_STATUS_CACHE["ttl"] = IMAGE_STATUS_TTL
    return results


def ensure_image_available(image: str) -> None:
    """创建前确认镜像已在本地，避免 containers.run 触发漫长 pull 并卡住全局锁。

    镜像缺失时快速失败并给出可执行的提示，而不是让整个面板的接口一起挂起。
    """
    try:
        client.images.get(image)
    except docker.errors.ImageNotFound:
        raise RuntimeError(
            f"镜像 {image} 尚未拉取到本地。manager 会在启动后自动拉取（约几分钟），"
            f"请稍候重试；也可在设置里点「立即更新浏览器镜像」，"
            f"或在服务器执行 docker compose --profile no-auto-start pull。"
        )
    except docker.errors.APIError as e:
        raise RuntimeError(f"检查镜像失败: {e}")


CONTAINER_LABEL = "cdp.browser.manager"
PROFILE_LABEL = "cdp.profile"
PROFILE_OWNER_LABEL = "cdp.profile.owner"
BROWSER_MODE_LABEL = "cdp.browser.mode"
BROWSER_LAUNCHER_LABEL = "cdp.browser.launcher"
# 伪装开关（两种启动器都支持）：label 记成 "1"/"0"，老容器没有这个 label 即视作关闭。
BROWSER_STEALTH_LABEL = "cdp.browser.stealth"
# 时区（IANA 名，如 Asia/Shanghai）：启动层注入 TZ 环境变量，老容器没有该 label 即未设置。
BROWSER_TIMEZONE_LABEL = "cdp.browser.timezone"
TIMEZONE_RE = re.compile(r"^[A-Za-z0-9_+-]+(/[A-Za-z0-9_+-]+){0,2}$")
TIMEZONE_MAX_LEN = 48


def normalize_timezone(raw) -> str:
    """规范化时区名：合法 IANA 名原样返回（或空串表示跟随容器默认/UTC）。

    只允许 `Area/Location` 形式的字符集，拒绝 `..`、前导斜杠等路径成分——
    这个值会进容器启动环境变量并落到 label，必须严格白名单。
    """
    tz = str(raw or "").strip()
    if not tz:
        return ""
    if len(tz) > TIMEZONE_MAX_LEN or ".." in tz or tz.startswith("/"):
        return ""
    if not TIMEZONE_RE.fullmatch(tz):
        return ""
    return tz
MANAGER_ID = os.environ.get("MANAGER_ID", "default")
# M-38：profile 导出/导入用的临时容器打专属 label，manager 启动时按 TTL 清残留。
TEMP_PROFILE_LABEL = "cdp.manager.temp-profile"
TEMP_PROFILE_TTL = max(60, int(os.environ.get("TEMP_PROFILE_TTL", "3600")))

# 参数白名单：与前端提示保持一致，避免同名目录映射到同一个 Volume。
PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,48}$")
PROFILE_NAME_HINT = (
    "目录名只能包含字母、数字、下划线、点和短横线，长度 1-48（首尾不能是点或短横线）"
)


def valid_profile_name(name: str) -> bool:
    """目录名合法性：正则白名单 + 首尾不能是 `.`/`-`。

    profile_volume_name() 会对名字做 `strip("-.")` 归一化，所以 "prof1"、
    "prof1."、"prof1-" 都派生出同一个 volume 名。占用检查按原始名字比较，
    这两个名字互不相等 → 两个实例同时被放行并挂同一个 user-data-dir，
    触发 Chrome 的 SingletonLock 冲突并写坏 Cookie/SQLite。首尾字符限制
    让「名字 ↔ volume 名」一一对应，从入口消掉这条碰撞路径。
    """
    name = str(name or "")
    if not PROFILE_NAME_RE.fullmatch(name):
        return False
    return name[0] not in ".-" and name[-1] not in ".-"
# Chrome 的 target id 是十六进制串，这里放宽到常见的安全字符集即可。
TARGET_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
# 容器共享内存：启动参数已带 --disable-dev-shm-usage，无需给每个实例预留 2GB。
SHM_SIZE = os.environ.get("BROWSER_SHM_SIZE", "512m")
# 抓屏帧上限与 start.sh 的 1920x1080 窗口对齐，避免大帧拖慢 WS 转发。
CAST_MAX_WIDTH = int(os.environ.get("CAST_MAX_WIDTH", "1920"))
CAST_MAX_HEIGHT = int(os.environ.get("CAST_MAX_HEIGHT", "1080"))
# 抓屏画质三档：省流 / 均衡 / 高清。三档都不隔帧（everyNthFrame 恒为 1），
# 帧率一致、只差清晰度与流量：省流靠缩分辨率 + 低 JPEG 质量省带宽，画面不慢半拍。
# 高清保持原(start.sh 窗口)上限。前端按档位把参数带在 WS 查询串上。
def _env_int(name: str, default: int) -> int:
    """M-45：数值型硬编码统一支持环境变量覆盖，默认值保持不变。"""
    try:
        return int(os.environ.get(name, str(default)))
    except ValueError:
        return default


CAST_PROFILES = {
    "low": {"quality": _env_int("CAST_LOW_QUALITY", 45),
            "max_width": _env_int("CAST_LOW_MAX_WIDTH", 960),
            "max_height": _env_int("CAST_LOW_MAX_HEIGHT", 540), "every_nth": 1},
    "medium": {"quality": _env_int("CAST_MEDIUM_QUALITY", 65),
               "max_width": _env_int("CAST_MEDIUM_MAX_WIDTH", 1280),
               "max_height": _env_int("CAST_MEDIUM_MAX_HEIGHT", 720), "every_nth": 1},
    "high": {"quality": _env_int("CAST_HIGH_QUALITY", 80),
             "max_width": CAST_MAX_WIDTH, "max_height": CAST_MAX_HEIGHT, "every_nth": 1},
    # 监控主面板专用：多画面同屏，缩小分辨率 + 低质量，并限制推帧频率（约 1 帧/秒），
    # 避免 N 路并发把 manager 与浏览器的 CPU/带宽打满。用户在画质三档里看不到此档。
    "monitor": {"quality": _env_int("CAST_MONITOR_QUALITY", 30),
                "max_width": _env_int("CAST_MONITOR_MAX_WIDTH", 640),
                "max_height": _env_int("CAST_MONITOR_MAX_HEIGHT", 360),
                "every_nth": 2, "min_interval": float(os.environ.get("CAST_MONITOR_MIN_INTERVAL", "1.0"))},
}
# 无 screencast 帧时，每隔多久主动 captureScreenshot 补一帧（秒）。
# 仅作旧前端/外部脚本不带 snap 参数时的兜底；新版前端按 snap 三档传间隔。
CAST_KEEPALIVE_SEC = float(os.environ.get("CAST_KEEPALIVE_SEC", "1.5"))
# 抓屏方式：Cast = startScreencast 变化推帧 + captureScreenshot 定时保底；
# Snap = 不发 startScreencast，纯 captureScreenshot 按固定间隔轮询抓图。
# 两模式共用同一组定时抓帧间隔：快 0.2s（约 5fps）/ 标准 0.5s（约 2fps）/ 省 1s（约 1fps）。
# Cast 的保底心跳就是这组间隔——变化推帧最快，静止时至少按此节奏兜底，画面不会定格。
SNAP_INTERVALS = {
    "fast": float(os.environ.get("SNAP_FAST_SEC", "0.2")),
    "normal": float(os.environ.get("SNAP_NORMAL_SEC", "0.5")),
    "eco": float(os.environ.get("SNAP_ECO_SEC", "1.0")),
}


def normalize_snap_interval(name: str) -> str:
    key = str(name or "").strip().lower()
    return key if key in SNAP_INTERVALS else "normal"


def cast_quality_profile(name: str) -> dict:
    """按档位名返回抓屏参数；未知/空档位回落均衡，避免恶意超大值。"""
    p = CAST_PROFILES.get(str(name or "").strip().lower())
    return dict(p or CAST_PROFILES["medium"])


def _cdp_request_id(cmd: dict) -> str:
    """从 CDP 命令里安全取 params.requestId（params 可能是任意 JSON 类型）。"""
    params = cmd.get("params")
    if not isinstance(params, dict):
        return ""
    return str(params.get("requestId") or "")


def navigation_url_from_cdp(msg: dict, main_frame: dict) -> str:
    """从 CDP 导航事件里提取主 frame 的新 URL，供地址栏实时更新。

    网页自动化跳转很快时，靠 HTTP 轮询标签列表拿 URL 会滞后数秒。CDP 在页面
    导航时会主动推 Page.frameNavigated（整页跳转）与 Page.navigatedWithinDocument
    （SPA 内部/hash 跳转），抓屏 WS 已 attach 该 target，能实时收到这些事件。
    只认主 frame（无 parentId / frameId 等于已知主 frame），忽略 iframe 噪声。
    main_frame 是可变 dict，用 'id' 键在事件流里记住主 frame 的 id。
    """
    method = msg.get("method", "")
    params = msg.get("params")
    # 这个函数在抓屏帧泵的每条帧上都会调用，且调用点没有 try：上游被替换/代理
    # 注入时 params 可能是字符串或数组，params.get 抛 AttributeError 会打死整个
    # 帧泵线程——画面从此永久冻结且前端没有任何报错。
    if not isinstance(params, dict):
        return ""
    if method == "Page.frameNavigated":
        frame = params.get("frame")
        if not isinstance(frame, dict):
            return ""
        if frame.get("parentId"):  # 子 iframe，忽略
            return ""
        fid = frame.get("id", "")
        if isinstance(fid, str) and fid:
            main_frame["id"] = fid
        url = frame.get("url", "")
        # url 也可能是非字符串（畸形事件）；非字符串直接丢弃，避免把它当 URL
        # 推给前端（前端只认字符串，但没必要让脏值进入广播路径）。
        return url if isinstance(url, str) else ""
    if method == "Page.navigatedWithinDocument":
        fid = params.get("frameId", "")
        known = main_frame.get("id", "")
        # 主 frame 尚未确立时忽略，避免把首个 iframe 的站内跳转当成主页面。
        if not isinstance(fid, str) or not fid or (known and fid != known):
            return ""
        url = params.get("url", "")
        return url if isinstance(url, str) else ""
    return ""


INSTANCES: Dict[str, dict] = {}
LOCK = threading.Lock()

PORT_DEBUG_START = 9222
PORT_DEBUG_END = 9322
PORT_VNC_START = 5901
PORT_VNC_END = 6000
PORT_NOVNC_START = 7901
PORT_NOVNC_END = 7999

# R3-01：浏览器直连端口（CDP 9222 / VNC 5900 / noVNC 6080）默认只绑宿主回环，
# 避免 Docker SDK 默认 0.0.0.0 把无鉴权的浏览器调试端口暴露到局域网。
# manager 容器内经容器网络（container_ip:9222）访问浏览器，不走 published 映射，
# 因此该绑定不影响 CDP 代理链路；显式设 BROWSER_PORTS_BIND=0.0.0.0 才恢复对外发布。
BROWSER_PORTS_BIND = os.environ.get("BROWSER_PORTS_BIND", "127.0.0.1").strip() or "127.0.0.1"

# 若通过反向代理访问，可设置 PUBLIC_HOST，例如 https://cdp.example.com
PUBLIC_HOST = os.environ.get("PUBLIC_HOST", "").strip().rstrip("/")


def find_free(start: int, end: int, used: set) -> int:
    for port in range(start, end + 1):
        if port not in used:
            used.add(port)
            return port
    raise RuntimeError(f"端口池耗尽: {start}-{end}")


def collect_used_ports() -> dict:
    """收集宿主机上所有 Docker 容器占用的端口，避让非本 manager 创建的容器。

    只看带 manager 标签的容器会漏掉其它服务占用的 9222/5900/6080 等端口，
    创建时才会被 Docker 报 "port is already allocated"。这里统一扫描全部容器，
    并把落在三个端口池内的宿主机端口加入避让集合。
    """
    used = {"debug": set(), "vnc": set(), "novnc": set()}
    if _lr().is_local():
        # 本地模式无 Docker；start_local_instance 会把本地实例已用端口并入避让集合。
        return used
    try:
        containers = client.containers.list(all=True)
    except docker.errors.APIError as e:
        log.warning("读取容器列表失败，尝试只读取本 manager 的容器: %s", e)
        try:
            containers = client.containers.list(
                all=True, filters={"label": f"{CONTAINER_LABEL}={MANAGER_ID}"}
            )
        except Exception:
            return used
    for c in containers:
        ports = c.attrs.get("NetworkSettings", {}).get("Ports", {}) or {}
        for bindings in ports.values():
            if not bindings:
                continue
            for binding in bindings:
                raw = binding.get("HostPort") if isinstance(binding, dict) else None
                if not raw or not str(raw).isdigit():
                    continue
                port = int(raw)
                if PORT_DEBUG_START <= port <= PORT_DEBUG_END:
                    used["debug"].add(port)
                elif PORT_VNC_START <= port <= PORT_VNC_END:
                    used["vnc"].add(port)
                elif PORT_NOVNC_START <= port <= PORT_NOVNC_END:
                    used["novnc"].add(port)
    return used


def public_base(request: Request) -> str:
    if PUBLIC_HOST:
        return PUBLIC_HOST
    return f"{request.url.scheme}://{request.headers.get('host', request.client.host)}"


def host_from_base(base: str) -> str:
    """从 public_base 中取纯 host，兼容 IPv6 地址。"""
    parsed = urlsplit(base if "://" in base else "//" + base)
    return parsed.hostname or ""


def host_for_url(host: str) -> str:
    """IPv6 地址放进 URL 时需要方括号。"""
    return f"[{host}]" if ":" in host else host


def external_base(request: Request) -> str:
    """对外可访问的 base（协议 + host），用于同源 CDP 代理改写地址。

    反向代理场景下 request.url.scheme 常是 http（nginx→manager 是明文），
    因此优先取 X-Forwarded-Proto；host 直接用请求头，保持用户访问的域名。
    """
    if PUBLIC_HOST:
        return PUBLIC_HOST
    host = request.headers.get("host", "")
    forwarded = request.headers.get("x-forwarded-proto", "").split(",")[0].strip()
    if forwarded:
        scheme = forwarded
    elif host and not re.match(r"^[\d.:\[\]]+(:\d+)?$", host):
        # 纯域名（无端口，如 browservnc.example.com）走 443 反代，按 https 处理；
        # IP 或带端口的 Host 是直连，沿用请求实际 scheme。
        scheme = "https"
    else:
        scheme = request.url.scheme
    if host:
        return f"{scheme}://{host}"
    return str(request.base_url).rstrip("/")


def parse_ports(container) -> dict:
    ports = container.attrs.get("NetworkSettings", {}).get("Ports", {}) or {}
    result = {}
    for internal, key in (
        ("9222/tcp", "debug_port"),
        ("5900/tcp", "vnc_port"),
        ("6080/tcp", "novnc_port"),
    ):
        try:
            result[key] = int(ports[internal][0]["HostPort"])
        except (KeyError, IndexError, TypeError):
            result[key] = None
    return result


def profile_volume_name(name: str) -> str:
    """把用户给的 profile 名规范成 Docker volume 名。"""
    safe = re.sub(r"[^a-zA-Z0-9_.-]", "-", str(name)).strip("-.")[:48]
    if not safe:
        safe = uuid.uuid4().hex[:12]
    return f"cdp-profile-{MANAGER_ID}-{safe}"


_PROFILES_ERROR = ""


def list_profiles() -> list:
    """列出本 manager 的所有持久 profile volume，并标注是否被实例占用。"""
    global _PROFILES_ERROR
    with LOCK:
        used_by = {
            item.get("profile_name"): sid
            for sid, item in INSTANCES.items()
            if item.get("profile_mode") == "persistent" and item.get("profile_name")
        }
    result = []
    try:
        volumes = client.volumes.list(
            filters={"label": f"{PROFILE_LABEL}=1"}
        )
    except docker.errors.APIError as e:
        # 以前直接返回 []，前端显示「没有持久目录」，实际是 Docker API 失败。
        _PROFILES_ERROR = f"读取持久目录失败: {e}"[:300]
        log.warning("%s", _PROFILES_ERROR)
        return result
    for v in volumes:
        labels = v.attrs.get("Labels") or {}
        if labels.get(PROFILE_OWNER_LABEL) != MANAGER_ID:
            continue
        raw = labels.get("cdp.profile.name", "")
        result.append(
            {
                "name": raw,
                "volume": v.name,
                "created": v.attrs.get("CreatedAt", ""),
                "used_by": used_by.get(raw),
            }
        )
    _PROFILES_ERROR = ""
    return sorted(result, key=lambda x: x["created"], reverse=True)


def remove_profile(name: str) -> bool:
    """删除一个持久 profile volume。被运行中实例占用时拒绝。"""
    vname = profile_volume_name(name)
    with LOCK:
        for sid, item in INSTANCES.items():
            if (
                item.get("profile_mode") == "persistent"
                and item.get("profile_name") == name
            ):
                raise RuntimeError(f"实例 {sid[:8]} 正在使用该目录，请先停止实例")
    try:
        v = client.volumes.get(vname)
        v.remove(force=True)
        log.info("删除持久目录 %s（%s）", name, vname)
        return True
    except docker.errors.NotFound:
        return False
    except docker.errors.APIError as e:
        raise RuntimeError(str(e))


def export_profile_bytes(name: str) -> bytes:
    """把一个持久目录卷打包成 tar 字节，供跨主机迁移。

    用临时容器挂载该卷（只读），通过 Docker 的 get_archive 直接取 tar 流，
    不依赖容器内是否装了 tar 命令。被运行中实例占用时拒绝，避免拷到
    写一半的 Cookie/SQLite。
    """
    vname = profile_volume_name(name)
    with LOCK:
        for sid, item in INSTANCES.items():
            if (item.get("profile_mode") == "persistent"
                    and item.get("profile_name") == name):
                raise ProfileInUseError(
                    f"实例 {sid[:8]} 正在使用该目录，请先停止实例再导出"
                )
    try:
        client.volumes.get(vname)
    except docker.errors.NotFound:
        raise RuntimeError(f"目录不存在: {name}")
    img = image_for_mode("headless")
    ensure_image_available(img)
    tmp = None
    try:
        tmp = client.containers.create(
            img,
            command="sleep 3600",
            volumes={vname: {"bind": "/data", "mode": "ro"}},
            labels={
                TEMP_PROFILE_LABEL: "1",
                "cdp.manager.id": MANAGER_ID,
                "cdp.temp.created": str(int(time.time())),
            },
        )
        stream, _ = tmp.get_archive("/data")
        buf = io.BytesIO()
        total = 0
        for chunk in stream:
            total += len(chunk)
            # 目录里含 Chrome 缓存，实际可能上 GB；整份读进内存会直接 OOM。
            # 超过 PROFILE_MAX_BYTES 明确报错，让用户先清理缓存或调大上限。
            if total > PROFILE_MAX_BYTES:
                raise ProfileTooLargeError(
                    f"目录超过 {PROFILE_MAX_BYTES} 字节上限，无法导出"
                    "（可清理浏览器缓存后重试，或调大 PROFILE_MAX_BYTES）"
                )
            buf.write(chunk)
        return buf.getvalue()
    finally:
        if tmp is not None:
            try:
                tmp.remove(force=True)
            except docker.errors.APIError:
                pass


def import_profile_bytes(name: str, raw: bytes) -> bool:
    """把 tar 字节解包成本机新的持久目录卷（带正确 label）。

    Docker 的 get_archive 把卷内容放在 tar 的 data/ 目录下；put_archive 到
    容器的 / 即可还原成 /data。卷名与 label 按本机 MANAGER_ID 重建，保证
    面板「持久用户目录」能列出并正常复用。
    """
    if not valid_profile_name(name):
        raise RuntimeError(PROFILE_NAME_HINT)
    vname = profile_volume_name(name)
    try:
        client.volumes.get(vname)
        raise ProfileExistsError(f"本机已存在同名目录「{name}」，请换一个名字")
    except docker.errors.NotFound:
        pass
    img = image_for_mode("headless")
    ensure_image_available(img)
    volume = client.volumes.create(
        name=vname,
        labels={
            PROFILE_LABEL: "1",
            PROFILE_OWNER_LABEL: MANAGER_ID,
            "cdp.profile.name": name,
        },
    )
    tmp = None
    try:
        tmp = client.containers.create(
            img,
            command="sleep 3600",
            volumes={vname: {"bind": "/data", "mode": "rw"}},
            labels={
                TEMP_PROFILE_LABEL: "1",
                "cdp.manager.id": MANAGER_ID,
                "cdp.temp.created": str(int(time.time())),
            },
        )
        tmp.put_archive("/", io.BytesIO(raw))
        log.info("导入持久目录 %s（%s，%d 字节）", name, vname, len(raw))
        return True
    except Exception:
        # 解包失败不留半个卷，避免面板列出一个损坏的目录。
        try:
            volume.remove(force=True)
        except docker.errors.APIError:
            pass
        raise
    finally:
        if tmp is not None:
            try:
                tmp.remove(force=True)
            except docker.errors.APIError:
                pass


def cleanup_temp_profile_containers(now: float = None, docker_client=None) -> int:
    """M-38：清理 profile 导出/导入遗留的临时容器（按 label + TTL）。

    只清理带本 manager id 且超过 TEMP_PROFILE_TTL 的容器；正在导出/导入的
    临时容器创建时间很短，不会被误删。返回清理数量。
    """
    cli = docker_client or client
    now = time.time() if now is None else float(now)
    removed = 0
    try:
        items = cli.containers.list(
            all=True, filters={"label": f"{TEMP_PROFILE_LABEL}=1"})
    except Exception as e:
        _note_swallowed("cleanup_temp_profile.list", e)
        return 0
    for c in items:
        labels = getattr(c, "labels", None) or {}
        if labels.get("cdp.manager.id") != MANAGER_ID:
            continue  # 不碰其它 manager 实例的临时容器
        try:
            created = int(labels.get("cdp.temp.created") or 0)
        except (TypeError, ValueError):
            created = 0
        if created and now - created < TEMP_PROFILE_TTL:
            continue
        try:
            c.remove(force=True)
            removed += 1
        except Exception as e:
            _note_swallowed("cleanup_temp_profile.remove", e)
    if removed:
        log.info("清理 %d 个超时 profile 临时容器（TTL=%ds）", removed, TEMP_PROFILE_TTL)
    return removed


def sync_instances():
    if _lr().is_local():
        _lr().sync_local_instances()
        return
    with LOCK:
        snapshot = list(INSTANCES.items())
    for sid, item in snapshot:
        try:
            container = client.containers.get(item["container_id"])
            status = container.status
            ports = parse_ports(container)
            # 统一在锁内写回，避免与 cdp 监控线程/创建接口并发改同一字典。
            with LOCK:
                current = INSTANCES.get(sid)
                if current is None:
                    continue
                prev_status = current.get("status")
                current["status"] = status
                current.update(ports)
                if status != "running":
                    current["cdp_ready"] = False
            # 实例从 running 变为退出/死亡：检查是否 OOM，触发主动通知（去重由冷却窗口保证）。
            if prev_status == "running" and status in ("exited", "dead"):
                try:
                    _resilience().note_unexpected_exit(sid, item)
                except Exception:
                    pass
                try:
                    state = (container.attrs or {}).get("State", {}) or {}
                    if state.get("OOMKilled"):
                        notify_event("oom", sid, f"实例 OOM 被杀（退出码 {state.get('ExitCode')}）")
                    else:
                        notify_event("exit", sid, f"实例意外退出（退出码 {state.get('ExitCode')}）")
                except Exception as e:
                    log.debug("异常通知判断失败 %s: %s", sid[:8], e)
                # 清单 18：事件触发器（instance.exited），规则命中后异步执行动作
                try:
                    ac = _automation()
                    if ac is not None:
                        ac.emit_event("instance.exited", {"sid": sid, "status": status,
                                                          "name": str(item.get("name") or "")})
                except Exception:
                    pass
        except docker.errors.NotFound:
            # 容器被外部删除（docker rm / compose down / 手工清理）。实例从面板
            # 消失后，它的伪装守护线程、注入记录、标签顺序、DT 缓存就再也没人
            # 收尾了——守护会对着不存在的容器每 15 秒重连一次，永不退出。
            with LOCK:
                gone = INSTANCES.pop(sid, None)
            if gone is not None:
                try:
                    _resilience().note_unexpected_gone(sid, gone)
                except Exception:
                    pass
                _forget_instance_runtime(sid, gone, where="sync_instances")
        except docker.errors.APIError:
            pass


def container_created_at(container) -> float:
    """容器创建时间（epoch 秒）；解析失败时兜底为当前时间。排序键，重启后仍稳定。"""
    raw = (container.attrs or {}).get("Created") or ""
    try:
        # Docker 返回形如 2026-11-27T06:12:33.123456789Z，Python 只接受微秒级。
        return datetime.fromisoformat(str(raw).rstrip("Z").split(".")[0] + "+00:00").timestamp()
    except Exception:
        return time.time()


def restore_instances():
    if _lr().is_local():
        _lr().restore_local_instances()
        return
    for c in client.containers.list(
        all=True, filters={"label": f"{CONTAINER_LABEL}={MANAGER_ID}"}
    ):
        sid = c.labels.get("cdp.sid")
        if not sid:
            continue
        mode = c.labels.get(BROWSER_MODE_LABEL, "full")
        if mode not in VALID_BROWSER_MODES:
            mode = "full"
        # 老容器没有这个 label，按默认启动器还原，视图字段始终有值。
        launcher = normalize_browser_launcher(c.labels.get(BROWSER_LAUNCHER_LABEL, ""))
        # 伪装同理：老容器没有这个 label 即关闭；两种启动器都可能开着。
        stealth = c.labels.get(BROWSER_STEALTH_LABEL, "") == "1"
        ports = parse_ports(c)
        # 两种无头模式都没有 VNC/noVNC 端口，只要求 CDP 端口存在
        if ports.get("debug_port") is None:
            continue
        if mode == "full" and (
            ports.get("vnc_port") is None or ports.get("novnc_port") is None
        ):
            continue
        # 恢复是在池线程里跑的（首屏 /api/list 会重试一次），与并发的创建/停止
        # 请求同时改 INSTANCES 时，裸赋值会让对方的 `for ... in INSTANCES.items()`
        # 抛 "dictionary changed size during iteration"（500）。插入必须持锁。
        with LOCK:
            INSTANCES[sid] = {
                "sid": sid,
                "container_id": c.id,
                "container_name": c.name,
                **ports,
                "status": c.status,
                "created_at": container_created_at(c),
                "browser_mode": mode,
                "browser_launcher": launcher,
                "browser_stealth": stealth,
                "profile_mode": c.labels.get("cdp.profile.mode", "ephemeral"),
                "profile_name": c.labels.get("cdp.profile.name", ""),
                "vnc_refresh": normalize_vnc_refresh(c.labels.get(VNC_REFRESH_LABEL, "")),
                "timezone": normalize_timezone(c.labels.get(BROWSER_TIMEZONE_LABEL, "")),
            }
            # 全局档位是权威：manager 重启后，把持久化的档位覆盖回实例视图，
            # 这样界面显示与实际已热改的 x11vnc 参数保持一致。运行中实例在启动时
            # 也会由 reapply_global_vnc_refresh() 再热改一次（见下方）。
            if mode == "full":
                INSTANCES[sid]["vnc_refresh"] = get_global_vnc_refresh()


def to_view(item: dict, request: Request) -> dict:
    data = dict(item)
    try:
        data["health"] = _resilience().health_of(item)
    except Exception:
        pass
    base = external_base(request)
    host = host_for_url(host_from_base(base))
    debug = item.get("debug_port")
    vnc = item.get("vnc_port")
    novnc = item.get("novnc_port")
    # ---- 旧字段：保持历史格式（host:port / http://host:port），老项目零影响 ----
    # 这些字段被外部自动化脚本读取用于拼接连接地址。之前两版把它们改成了
    # 「域名/端口」的同源格式，会破坏仍在用直连方式的老项目，故全部恢复原样。
    data["cdp_addr"] = f"{host}:{debug}" if debug else ""
    data["cdp_http"] = f"http://{host}:{debug}" if debug else ""
    data["vnc_url"] = f"http://{host}:{vnc}" if vnc else ""
    # novnc 包不提供根目录 index.html。这里返回基础地址，
    # 具体页面（vnc_lite.html / vnc.html）与参数由前端设置决定。
    data["novnc_url"] = f"http://{host}:{novnc}" if novnc else ""
    # 直连别名（与旧字段同义，供明确区分语义的调用方使用）
    data["vnc_direct"] = f"http://{host}:{vnc}" if vnc else ""
    data["novnc_direct"] = f"http://{host}:{novnc}" if novnc else ""

    # ---- 新字段：同源代理地址（/<port>/...），供新版面板在域名下使用 ----
    # 域名只转发 443 到 manager，浏览器容器发布的主机端口经域名带端口不可达；
    # manager 新增的同源代理按路径端口转发到容器内网，两者共存互不干扰。
    data["cdp_addr_proxy"] = f"{host}/{debug}" if debug else ""
    data["cdp_http_proxy"] = f"{base}/{debug}" if debug else ""
    data["vnc_url_proxy"] = f"{base}/{vnc}" if vnc else ""
    data["novnc_url_proxy"] = f"{base}/{novnc}" if novnc else ""
    # screencast 前端模板：把 {tid} 换成标签页 id 即可。
    # inspector.html 由浏览器自带的 CDP HTTP 服务提供，页面与 WS 同源，避免 CORS。
    # 抓屏走 manager 的 WS 代理（见 /ws/cast），不依赖浏览器自带 devtools 前端。
    data["cast_ws"] = (
        f"/ws/cast/{item.get('sid', '')}/{{tid}}"
    )
    return data


class _RemoteSSRF:
    """远端请求作用域（挂在 urllib.request 单例上，跨 main 双实例共享）。

    部分测试以 `import main` 再加载一份 main 实例，全局 opener 里的连接类
    可能来自另一份实例——作用域标记与策略模块都从共享上下文取，保证
    「谁发起远端请求，连接期校验就用谁实例的策略」。非 _remote_open 发起的
    urlopen（本机健康探测、watchdog 等）不启用连接期校验，行为与旧版一致。
    """

    def __init__(self):
        self.on = False
        self.mod = None


def _remote_ssrf_ctx():
    ctx = getattr(urllib.request, "_cdmp_remote_ssrf", None)
    if ctx is None:
        ctx = _RemoteSSRF()
        urllib.request._cdmp_remote_ssrf = ctx
    return ctx


def _assert_peer_ip_ok(sock) -> None:
    """连接建立后、发送请求前校验真实对端 IP（R26）。

    旧的 R3-07② 校验发生在响应返回之后——请求头（含 X-API-Key）已经发出，
    恶意 DNS rebinding 仍可截获本机密钥。改为在 TCP 连接成功后立刻检查，
    命中禁区直接断开并抛错，密钥一个字节都不会发出。仅对 _remote_open
    发起的请求生效；取不到对端（测试桩/非 TCP 流）时跳过。
    """
    ctx = getattr(urllib.request, "_cdmp_remote_ssrf", None)
    mod = getattr(ctx, "mod", None) if ctx is not None and getattr(ctx, "on", False) else None
    if mod is None:
        return
    import ipaddress as _ip
    try:
        peer = sock.getpeername()
        ip = peer[0] if isinstance(peer, (tuple, list)) and peer else ""
        if not isinstance(ip, str) or not ip:
            return
        _ip.ip_address(ip)  # 非法/桩对象直接跳过
    except Exception:
        return
    cls = mod._remote_addr_class(ip)
    if (cls == "bad" or cls == "linklocal"
            or (cls == "loopback" and not mod._REMOTE_HOSTS_ALLOW_LOOPBACK)
            or (cls == "private" and mod._REMOTE_HOSTS_DENY_PRIVATE)):
        try:
            sock.close()
        except Exception:
            pass
        raise RuntimeError("SSRF 防护拒绝连接对端 IP: " + str(ip))


class _RemoteHTTPConnection(http.client.HTTPConnection):
    def connect(self):
        super().connect()
        _assert_peer_ip_ok(self.sock)


class _RemoteHTTPSConnection(http.client.HTTPSConnection):
    def connect(self):
        super().connect()
        _assert_peer_ip_ok(self.sock)


class _SSRFHTTPHandler(urllib.request.HTTPHandler):
    def do_open(self, http_class, req, **http_conn_args):
        return super().do_open(_RemoteHTTPConnection, req, **http_conn_args)


class _SSRFHTTPSHandler(urllib.request.HTTPSHandler):
    def do_open(self, http_class, req, **http_conn_args):
        return super().do_open(_RemoteHTTPSConnection, req, **http_conn_args)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """禁用 urllib 自动跟随重定向：3xx 交给 _remote_open 手动处理，逐跳过 SSRF 校验。

    通过 install_opener 装进默认 opener——这样 `urllib.request.urlopen` 本身
    就是禁重定向的单一入口（测试打桩 urlopen 也照常生效），不必绕过 urlopen
    另起 opener 导致打桩失效。
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


urllib.request.install_opener(urllib.request.build_opener(
    _NoRedirect(), _SSRFHTTPHandler(), _SSRFHTTPSHandler()))


def _response_peer_ip(resp) -> str:
    """取 urllib 响应的 TCP 对端 IP（R3-07 peername 校验）。

    用于抵御 DNS rebinding / TOCTOU：校验时的 DNS 与真实连接可能不是同一次
    解析，连接建立后拿 socket 对端 IP 再分类一次才算数。测试桩（MagicMock）
    取不到合法 IP 时返回空串，跳过该项校验，保持 urlopen 单一打桩入口。
    """
    import ipaddress as _ip
    try:
        fp = getattr(resp, "fp", None)
        raw = getattr(fp, "raw", None)
        sock = getattr(raw, "_sock", None) or raw or getattr(resp, "_sock", None)
        peer = sock.getpeername()
        if not isinstance(peer, (tuple, list)) or not peer:
            return ""
        ip = peer[0]
        if not isinstance(ip, str):
            return ""
        _ip.ip_address(ip)  # 非法/桩对象直接弃用
        return ip
    except Exception:
        return ""


def _remote_open(url: str, headers=None, data=None, method: str = "GET",
                 timeout: float = 30.0, max_hops: int = 3, max_bytes: int = None):
    """带 SSRF 重定向防护的远端请求（M-10），返回 (status, bytes, content_type)。

    urllib 默认 opener 已禁自动跟随（见 _NoRedirect）：遇到 3xx 读取 Location，
    目标 URL 重新过 _remote_url_allowed 后手动跟随（303 或 301/302+POST 改写
    为 GET，307/308 保持原方法）；非重定向的 HTTPError 原样抛出，保持旧行为
    （调用方自行处理远端错误状态）。响应体一律走 _read_bounded（M-36）。
    """
    import urllib.error

    cur, body, m = url, data, method
    for _hop in range(max_hops + 1):
        # R3-07①：初始 URL（及每跳）在 urlopen 前一律先过 SSRF 校验，且以
        # fail-closed 方式（解析失败即拒），堵住旧实现「初始 URL 不校验 +
        # 解析失败回退放行」。配置路径 add/parse 仍走默认 dns_fail_open=True。
        if not _remote_url_allowed(cur, dns_fail_open=False):
            raise RuntimeError("SSRF 防护拒绝目标: " + str(cur)[:200])
        req = urllib.request.Request(cur, data=body, headers=headers or {}, method=m)
        ctx = _remote_ssrf_ctx()
        prev_mod = ctx.mod
        ctx.on, ctx.mod = True, sys.modules[__name__]
        try:
            resp = urllib.request.urlopen(req, timeout=timeout)
        except urllib.error.HTTPError as e:
            loc = e.headers.get("Location") if e.code in (301, 302, 303, 307, 308) else None
            if not loc:
                raise
            target = urljoin(cur, loc)
            if not _remote_url_allowed(target, dns_fail_open=False):
                raise RuntimeError("重定向目标被 SSRF 防护拒绝: " + target[:200])
            cur = target
            if e.code == 303 or (e.code in (301, 302) and m.upper() == "POST"):
                m, body = "GET", None
            continue
        finally:
            ctx.on, ctx.mod = False, prev_mod
        # R3-07②：连接建立后取真实对端 IP 再分类，防 DNS rebinding / TOCTOU
        # （校验时解析与实际连接不是同一次 DNS）。命中环回/链路本地/bad 即拒绝。
        peer_ip = _response_peer_ip(resp)
        if peer_ip:
            cls = _remote_addr_class(peer_ip)
            if (cls == "bad" or cls == "linklocal"
                    or (cls == "loopback" and not _REMOTE_HOSTS_ALLOW_LOOPBACK)
                    or (cls == "private" and _REMOTE_HOSTS_DENY_PRIVATE)):
                try:
                    resp.close()
                except Exception:
                    pass
                raise RuntimeError("SSRF 防护拒绝连接对端 IP: " + peer_ip)
        with resp:
            return resp.status, _read_bounded(resp, max_bytes), resp.headers.get("Content-Type", "")
    raise RuntimeError("远端重定向次数超限（> " + str(max_hops) + "）")


def remote_request(host: dict, path: str, method: str = "GET", payload=None,
                   timeout: float = 30.0, max_bytes: int = None):
    """调用远端 manager 的 HTTP API，返回 (status, bytes, content_type)。

    走 _remote_open：重定向手动跟随并逐跳过 SSRF 校验（M-10），响应体
    流式读取并强制 REMOTE_MAX_BODY_BYTES 上限（M-36，超限抛
    ResponseBodyTooLarge，聚合侧转 host_errors、代理侧转 413）。
    """
    url = host["base"] + "/" + str(path).lstrip("/")
    headers = {"Accept": "application/json"}
    if host.get("key"):
        headers["X-API-Key"] = host["key"]
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    return _remote_open(url, headers=headers, data=data, method=method,
                        timeout=timeout, max_bytes=max_bytes)


def remote_view(host: dict, item: dict, request: Request) -> dict:
    """改写远端实例的代理地址，使全部走本机 /remote/<host_id>/ 前缀。"""
    data = dict(item)
    # R26：整包复制可能带出凭据类字段（远端连接串里的 key 等），序列化给
    # 浏览器前剥掉；直连地址等旧字段按兼容承诺保留。
    for _k in ("key", "token", "password", "secret"):
        data.pop(_k, None)
    prefix = "/remote/" + host["id"]
    base = external_base(request).rstrip("/") + prefix
    hostpart = host_for_url(host_from_base(external_base(request)))
    debug = item.get("debug_port")
    vnc = item.get("vnc_port")
    novnc = item.get("novnc_port")
    # 旧字段保留远端 manager 生成的直连地址，老项目的读取方式不变。
    data["host"] = host["id"]
    data["host_name"] = host["name"]
    data["cdp_addr_proxy"] = f"{hostpart}{prefix}/{debug}" if debug else ""
    data["cdp_http_proxy"] = f"{base}/{debug}" if debug else ""
    data["vnc_url_proxy"] = f"{base}/{vnc}" if vnc else ""
    data["novnc_url_proxy"] = f"{base}/{novnc}" if novnc else ""
    data["cast_ws"] = f"{prefix}/ws/cast/{item.get('sid', '')}/{{tid}}"
    return data


def container_ip(container) -> str:
    container.reload()
    networks = container.attrs.get("NetworkSettings", {}).get("Networks", {})
    for net in networks.values():
        if net.get("IPAddress"):
            return net["IPAddress"]
    return ""


def wait_cdp_ready(container, timeout: float = 20.0) -> bool:
    import urllib.request

    deadline = time.time() + timeout
    url = ""
    while time.time() < deadline:
        # 容器若已退出或在反复重启，立即判定失败，不再空等整个超时。
        try:
            container.reload()
            state = container.attrs.get("State", {})
            if state.get("Status") in ("exited", "dead") or state.get("Restarting"):
                log.warning(
                    "容器 %s 在 CDP 就绪前已异常退出/重启：status=%s exit=%s restarting=%s error=%s",
                    container.id[:12], state.get("Status"), state.get("ExitCode"),
                    state.get("Restarting"), state.get("Error", ""),
                )
                # start.sh 把 chrome 报错重定向到 /tmp/chromium.log，容器 stdout 看不到。
                # 主动从容器文件系统读出来写进全局日志，一眼就能定位根因。
                for p in ("/tmp/chromium.log", "/tmp/xvfb.log", "/tmp/websockify.log"):
                    inner = read_container_file(container.id, p, tail=40)
                    if inner.strip():
                        log.error("容器 %s 的 %s:\n%s", container.id[:12], p, inner)
                return False
        except Exception:
            pass
        if not url:
            ip = container_ip(container)
            if not ip:
                time.sleep(0.5)
                continue
            url = f"http://{ip}:9222/json/version"
        try:
            with urllib.request.urlopen(url, timeout=1) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(0.5)
    return False


class ProfileInUseError(RuntimeError):
    """复用持久目录时该目录已被运行中实例占用。"""


class ProfileExistsError(RuntimeError):
    """导入持久目录时本机已存在同名目录。"""


class ProfileTooLargeError(RuntimeError):
    """持久目录 tar 超过 PROFILE_MAX_BYTES：导出/导入都要给出 413 而不是 404/500。"""


def start_browser_instance(
    sid: str,
    profile_mode: str = "ephemeral",
    profile_name: str = "",
    browser_mode: str = "full",
    vnc_refresh: str = "",
    proxy: str = "",
    browser_launcher: str = DEFAULT_BROWSER_LAUNCHER,
    browser_stealth: bool = False,
    timezone: str = "",
) -> dict:
    # 本地进程模式：直接用本机 Chrome 起实例，不走 Docker。
    if _lr().is_local():
        info = _lr().start_local_instance(
            sid, profile_mode=profile_mode, profile_name=profile_name,
            browser_mode=browser_mode, proxy=proxy, browser_launcher=browser_launcher,
            browser_stealth=browser_stealth, timezone=timezone, vnc_refresh=vnc_refresh,
        )
        with LOCK:
            INSTANCES[sid] = info
        log.info("本地实例创建 %s: 内核=%s ip=%s", sid[:8], browser_mode, info.get("local_ip"))
        return info
    persistent = profile_mode == "persistent"
    timezone = normalize_timezone(timezone)
    # 启动器只影响容器内「谁拉起 chrome」，端口/参数/协议不变；非法值落回 chrome。
    launcher = normalize_browser_launcher(browser_launcher)
    # 伪装落在启动参数层，两种启动器都支持（start.sh 按 launcher 选落地方式）。
    stealth = bool(browser_stealth)
    # 每实例独立代理：只放行常见 scheme，禁止注入空白/换行/引号。
    proxy = str(proxy or "").strip()
    if proxy and not re.match(r"^(http|https|socks5|socks4)://[^\s'\"]+$", proxy):
        raise ValueError("代理地址格式不合法（仅支持 http/https/socks5/socks4）")
    # 空值 = 用全局档位：新建弹窗已不再提供该选项，全部实例统一由面板切换的档位决定。
    vnc_key = normalize_vnc_refresh(vnc_refresh or get_global_vnc_refresh())
    # 先确认镜像在本地：否则 containers.run 会触发 pull，长时间占着全局锁，
    # 导致面板其它接口（/api/list 等）全部超时。镜像缺失时立即给出提示。
    ensure_image_available(image_for_mode(browser_mode))
    # 端口分配必须在锁内完成，避免并发创建分配到同一端口
    with LOCK:
        # 复用持久目录时，先确认没有其它运行中实例占用同名目录。两个 Chrome 同时
        # 挂同一个 user-data-dir 会触发 SingletonLock 冲突并写坏 Cookie/SQLite，
        # 比「删除时被挡」严重得多，必须在创建这一侧就拦下。检查放在锁内，避免
        # 两个并发请求都通过检查后挂上同一卷。
        if persistent:
            target = profile_name or ""
            for other_sid, item in INSTANCES.items():
                if (item.get("profile_mode") == "persistent"
                        and item.get("profile_name") == target):
                    raise ProfileInUseError(
                        f"实例 {other_sid[:8]} 正在使用该持久目录，请先停止实例再复用"
                    )
        used = collect_used_ports()

        debug_port = find_free(PORT_DEBUG_START, PORT_DEBUG_END, used["debug"])
        if browser_mode in HEADLESS_MODES:
            # 无头模式没有 Xvfb/VNC，不占用也不映射这两个端口
            vnc_port = None
            novnc_port = None
        else:
            vnc_port = find_free(PORT_VNC_START, PORT_VNC_END, used["vnc"])
            novnc_port = find_free(PORT_NOVNC_START, PORT_NOVNC_END, used["novnc"])

        image = image_for_mode(browser_mode)
        labels = {
            CONTAINER_LABEL: MANAGER_ID,
            "cdp.sid": sid,
            BROWSER_MODE_LABEL: browser_mode,
            BROWSER_LAUNCHER_LABEL: launcher,
            BROWSER_STEALTH_LABEL: "1" if stealth else "0",
            "cdp.browser.image": image,
            "cdp.profile.mode": profile_mode,
            "cdp.profile.name": profile_name if persistent else "",
            VNC_REFRESH_LABEL: vnc_key,
            BROWSER_TIMEZONE_LABEL: timezone,
        }
        environment = {"BROWSER_MODE": browser_mode}
        # 时区一致化：注入 TZ，容器内 Chrome / 页面 Intl 都按这个时区走。
        # 镜像已装 tzdata；空串表示不注入，沿用容器默认（UTC）。
        if timezone:
            environment["TZ"] = timezone
        # 显式下发启动器：老镜像的 start.sh 不认识这个变量，忽略即可，行为不变。
        environment["BROWSER_LAUNCHER"] = launcher
        # 伪装开关同理显式下发（"0"/"1"）；老镜像忽略，chrome 启动路径也不认。
        environment["BROWSER_STEALTH"] = "1" if stealth else "0"
        if proxy:
            environment["BROWSER_PROXY"] = proxy
        if browser_mode == "full":
            # 只有完整内核跑 x11vnc；无头实例不传这组变量（传了也无害，但少点噪音）。
            vp = VNC_REFRESH_PROFILES[vnc_key]
            environment["VNC_WAIT"] = str(vp["wait"])
            environment["VNC_DEFER"] = str(vp["defer"])
        volumes = None
        if persistent:
            name = profile_name or uuid.uuid4().hex[:12]
            vname = profile_volume_name(name)
            # 不存在则创建；已存在则复用，达到"登录态长期保留"
            try:
                client.volumes.get(vname)
            except docker.errors.NotFound:
                client.volumes.create(
                    name=vname,
                    labels={
                        PROFILE_LABEL: "1",
                        PROFILE_OWNER_LABEL: MANAGER_ID,
                        "cdp.profile.name": name,
                    },
                )
            profile_name = name
            labels["cdp.profile.name"] = name
            environment["PROFILE_DIR"] = "/cdp-profile"
            volumes = {vname: {"bind": "/cdp-profile", "mode": "rw"}}
        else:
            environment["PROFILE_DIR"] = "/tmp/cdp-profile"

        published = {"9222/tcp": (BROWSER_PORTS_BIND, debug_port)}
        if browser_mode == "full":
            published["5900/tcp"] = (BROWSER_PORTS_BIND, vnc_port)
            published["6080/tcp"] = (BROWSER_PORTS_BIND, novnc_port)

        run_kwargs = {
            "detach": True,
            "name": f"cdpb-{sid[:8]}",
            "labels": labels,
            "ports": published,
            "environment": environment,
            "volumes": volumes,
            "shm_size": SHM_SIZE,
            "restart_policy": {"Name": "unless-stopped"},
        }
        # 关键：跟 manager 同网，否则跨 bridge 网络被 Docker 隔离，CDP 必然超时。
        same_net = manager_network()
        if same_net:
            run_kwargs["network"] = same_net
            log.info("实例 %s 加入 manager 网络: %s", sid[:8], same_net)
        try:
            container = client.containers.run(image, **run_kwargs)
        except docker.errors.APIError as e:
            if not same_net:
                raise
            # 网络名失效（如 compose 项目名变了）时退回默认 bridge，
            # 后续由 ensure_instances_on_manager_network() 再补接。
            log.warning("使用网络 %s 创建实例失败，退回默认 bridge: %s", same_net, e)
            run_kwargs.pop("network", None)
            container = client.containers.run(image, **run_kwargs)

        info = {
            "sid": sid,
            "container_id": container.id,
            "container_name": container.name,
            "created_at": time.time(),
            "debug_port": debug_port,
            "vnc_port": vnc_port,
            "novnc_port": novnc_port,
            "status": container.status,
            "cdp_ready": False,  # 必须在锁内随实例一起初始化，避免与监控线程竞态
            "browser_mode": browser_mode,
            "browser_launcher": launcher,
            "browser_stealth": stealth,
            "profile_mode": profile_mode,
            "profile_name": profile_name if persistent else "",
            "vnc_refresh": vnc_key,
            "timezone": timezone,
        }
        INSTANCES[sid] = info

    log.info(
        "创建实例 %s：内核=%s 启动器=%s 伪装=%s 镜像=%s CDP=%s VNC=%s",
        sid[:8], browser_mode, launcher, "开" if stealth else "关", image, debug_port, vnc_port,
    )
    # 不再同步空等 CDP 就绪（最长 20 秒会让前端「创建中」显得卡住）。
    # 容器已创建即立即返回，cdp_ready 由后台 cdp_monitor_loop 每 8 秒刷新，
    # 前端拿到 sid 后可立刻在列表显示实例，并异步等待画面连接。
    return info


# 每个实例的身份伪装守护（两种无头都需要：实测 Chrome 158 的 --headless=new 仍报 HeadlessChrome）。
STEALTH_GUARDS: dict[str, object] = {}
STEALTH_LOCK = threading.Lock()


def start_stealth_guard(sid: str, ip: str) -> None:
    """给无头实例挂身份伪装守护；重复调用幂等。"""
    if not ip:
        return
    with STEALTH_LOCK:
        if sid in STEALTH_GUARDS:
            return
        try:
            from stealth import StealthGuard
        except ImportError:
            from app.stealth import StealthGuard
        guard = StealthGuard(sid, f"http://{ip}:9222", log)
        STEALTH_GUARDS[sid] = guard
    guard.start()


def stop_stealth_guard(sid: str) -> None:
    with STEALTH_LOCK:
        guard = STEALTH_GUARDS.pop(sid, None)
    if guard is not None:
        try:
            guard.stop()
        except Exception as e:
            log.debug("停止身份伪装守护失败 %s: %s", sid[:8], e)


def _forget_instance_runtime(sid: str, item: dict | None, *,
                             guard_already_stopped: bool = False,
                             where: str = "stop_instance") -> None:
    """清理实例消失后残留的附属运行时状态。

    实例只要从 INSTANCES 里消失，这些状态就再也没人读、也没人能关：
    - 身份伪装守护线程：连不上（容器已删）时 with 15s 退避无限重试，日志每 15 秒
      刷一条，线程永不退出。面板里已经没有这个实例，用户点不到「停止」，
      于是它就成了僵尸线程；
    - 注入守护线程与注入记录同样失去宿主；
    - tab_order.json 按 sid 累积，从不清除，长期只增不减；
    - DevTools 回放/body/静态资源缓存按 (port, tid) 存，端口会被新实例复用，
      不清理会把旧实例的 Network 列表串到新实例上。
    """
    if not guard_already_stopped:
        stop_stealth_guard(sid)
    try:
        stop_inject_watcher(sid)
    except Exception as e:
        _note_swallowed(f"{where}.stop_inject_watcher", e)
    try:
        # 常驻注入会话的宿主容器没了就关掉连接，避免页级 WS 悬空累积。
        close_inject_sessions(sid)
    except Exception as e:
        _note_swallowed(f"{where}.close_inject_sessions", e)
    with LOCK:
        INJECTIONS.pop(sid, None)
    with _STORE_LOCK:
        if TAB_ORDER.pop(sid, None) is not None:
            save_tab_order()
    try:
        _dt_core.dt_purge_port((item or {}).get("debug_port"))
    except Exception as e:
        _note_swallowed(f"{where}.dt_purge_port", e)


def _restart_stealth_guard(item: dict) -> None:
    """停实例失败时把伪装守护救回来——容器还在跑，就不能丢掉身份覆盖。"""
    if not item.get("browser_stealth"):
        return
    try:
        ip = container_ip_for_sid(item.get("sid") or "", item)
        start_stealth_guard(item.get("sid") or "", ip)
    except Exception as e:
        _note_swallowed("stop_instance.restart_stealth", e)


def stop_instance(sid: str) -> bool:
    with LOCK:
        item = INSTANCES.get(sid)
    if not item:
        return False
    if _lr().is_local() and item.get("local"):
        stop_stealth_guard(sid)
        ok = _lr().stop_local_instance(sid)
        with LOCK:
            INSTANCES.pop(sid, None)
        _forget_instance_runtime(sid, item, guard_already_stopped=True)
        log.info("本地实例停止 %s", sid[:8])
        return ok
    # 先停守护：容器正在被删，守护这时重连只会在日志里刷失败。
    # 但它只是「暂停」——删除失败会立刻救回来（见下面的 _restart_stealth_guard），
    # 否则一个仍在运行的实例会永久失去身份伪装（无头模式下立刻暴露 HeadlessChrome）。
    stop_stealth_guard(sid)
    try:
        c = client.containers.get(item["container_id"])
        c.remove(force=True)
    except docker.errors.NotFound:
        # 容器本来就不在了：对面板来说就是已停止，正常移除。
        pass
    except docker.errors.APIError as e:
        # 删除失败不能再假装成功：容器还活着、端口还占着。保留在面板并标记失败，
        # 否则用户接着新建会撞上 "port is already allocated"，还以为新建坏了。
        reason = f"容器删除失败: {e}"
        log.warning("删除实例 %s 的容器失败: %s", sid[:8], reason)
        _restart_stealth_guard(item)
        with LOCK:
            current = INSTANCES.get(sid)
            if current is not None:
                current["status"] = "stop_failed"
                current["stop_error"] = reason[:500]
        return False
    except Exception as e:
        reason = f"停止实例异常: {type(e).__name__}: {e}"
        log.warning("删除实例 %s 的容器失败: %s", sid[:8], reason)
        _restart_stealth_guard(item)
        with LOCK:
            current = INSTANCES.get(sid)
            if current is not None:
                current["status"] = "stop_failed"
                current["stop_error"] = reason[:500]
        return False
    with LOCK:
        INSTANCES.pop(sid, None)
    # 容器确实没了，这时才清运行时状态：删除失败时清掉注入记录/伪装，会让
    # 仍在运行的实例看起来「干净」，实际该有的保护全没了。
    _forget_instance_runtime(sid, item, guard_already_stopped=True)
    # 持久模式的 volume 不随容器删除，数据保留
    log.info("停止实例 %s", sid[:8])
    return True


# Docker 比 manager 慢就绪时，import 期恢复会失败；以前只在日志里留一行，
# 面板从此一直空着，直到有人重启 manager。这里记住失败，首次 /api/list 起重试。
_RESTORE_INIT_ERROR = ""
_LAST_RESTORE_RETRY = 0.0
try:
    restore_instances()
except Exception as e:
    _RESTORE_INIT_ERROR = f"{type(e).__name__}: {e}"
    log.error("恢复已有实例失败（不影响启动，将在首次 /api/list 后重试）: %s", e)

# M-38：清理上次异常退出遗留的 profile 临时容器（不阻塞启动）。
# 本地进程模式无 Docker，跳过这些容器侧维护。
if not _lr().is_local():
    try:
        cleanup_temp_profile_containers()
    except Exception as e:
        _note_swallowed("startup.cleanup_temp_profile", e)

    # manager 重启后，已运行容器的 x11vnc 仍是创建时的参数；用持久化的全局档位
    # 热改一次，让"界面显示 / 实际帧率 / 用户上次选择"三者一致。
    try:
        apply_vnc_refresh_to_running(get_global_vnc_refresh())
    except Exception as e:
        log.debug("启动时热改 VNC 刷新跳过: %s", e)


def container_ip_by_id(container_id: str) -> str:
    if not container_id:
        # 本地模式下实例没有容器 id，按 sid 反查回环 IP（调用方多数同时传了 sid，
        # 这里优先从 INSTANCES 里找 local=True 且 container_id 为空的那条）。
        if _lr().is_local():
            with LOCK:
                for s, it in INSTANCES.items():
                    if it.get("local") and it.get("local_ip"):
                        # 单实例场景够用；多实例时该函数被 cdp_* 以 sid 直接调用，
                        # 那些入口已改用 sid，见 cdp_host()。
                        return it["local_ip"]
        return ""
    try:
        c = client.containers.get(container_id)
        return container_ip(c)
    except docker.errors.NotFound:
        # 本地实例：container_id 为空，走 sid 反查分支由 container_ip_for_sid 处理。
        return ""
    except Exception as e:
        _note_swallowed("container_ip_by_id", e)
        return ""


def container_ip_for_sid(sid: str, item: dict | None = None) -> str:
    """统一取实例 CDP IP：Docker 走容器网络，本地走回环 IP。

    这是给所有 CDP 访问点用的新入口；旧的 container_ip_by_id(container_id) 保留
    兼容，但本地模式实例 container_id 为空，必须走这里。
    """
    if _lr().is_local():
        ip = _lr().local_container_ip("", sid)
        if ip:
            return ip
        # 兜底：从内存实例读
        it = item or INSTANCES.get(sid, {})
        return str(it.get("local_ip") or "")
    it = item or INSTANCES.get(sid, {})
    return container_ip_by_id(it.get("container_id") or "")


def manager_network() -> str:
    """返回 manager 容器所在的 Docker 网络名。

    docker compose 会自动为项目创建专属 bridge 网络；而 Docker SDK 直接
    containers.run() 创建的浏览器容器默认落到 `bridge`。不同 bridge 网络之间
    被 iptables 的 DOCKER-ISOLATION 规则隔离，manager 按容器 IP 访问 CDP 会
    **超时**（不是 ConnectionRefused），表现为 targets 502 / 抓屏不可用。
    让浏览器容器跟 manager 同网即可根治。
    """
    candidates = [os.environ.get("MANAGER_CONTAINER", "cdp-manager")]
    # 容器里 socket.gethostname() 就是自身 container id，改过容器名也能找到。
    try:
        candidates.append(socket.gethostname())
    except Exception:
        pass
    for name in candidates:
        if not name:
            continue
        try:
            c = client.containers.get(name)
            for net in (c.attrs.get("NetworkSettings", {}).get("Networks") or {}):
                if net not in ("host", "none"):
                    return net
        except Exception as e:
            log.debug("按 %s 读取 manager 网络失败: %s", name, e)
    return ""


def container_logs(container_id: str, tail: int = 120) -> str:
    """读取 browser 容器的 stdout/stderr，用于排查启动崩溃。"""
    c = client.containers.get(container_id)
    raw = c.logs(tail=tail, stdout=True, stderr=True)
    return raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)


def read_container_file(container_id: str, path: str, tail: int = 120) -> str:
    """从容器文件系统读取一个文件（容器退出后仍可读）。

    start.sh 把 chrome 报错重定向到 /tmp/*.log，容器 stdout 看不到；
    这个函数通过 get_archive 把文件从容器里取出来。
    """
    c = client.containers.get(container_id)
    try:
        bits, _stat = c.get_archive(path)
        buf = io.BytesIO()
        for chunk in bits:
            buf.write(chunk)
        buf.seek(0)
        with tarfile.open(fileobj=buf, mode="r:") as tf:
            member = next((m for m in tf.getmembers() if m.isfile()), None)
            if member is None:
                return ""
            f = tf.extractfile(member)
            data = f.read() if f else b""
        text = data.decode("utf-8", "replace")
        lines = text.splitlines()
        return "\n".join(lines[-tail:])
    except Exception:
        return ""


def container_diag_files(container_id: str) -> dict:
    """在容器内搜集启动诊断：各后台服务日志 + chrome 动态库缺失检查。

    start.sh 把 chrome/Xvfb 的输出重定向到 /tmp/*.log，容器 stdout 看不到，
    崩溃根因都在这里。容器反复重启时用 exec 在存活窗口读取。
    """
    c = client.containers.get(container_id)
    result = {"files": {}, "ldd": "", "error": ""}
    # 1) 读取容器内重定向的日志文件（退出容器也能读）
    for path in ("/tmp/chromium.log", "/tmp/xvfb.log", "/tmp/x11vnc.log", "/tmp/websockify.log"):
        text = read_container_file(container_id, path, tail=120)
        if text.strip():
            result["files"][path] = text
    # 2) 尝试用 exec 检查 chrome 动态库（仅容器短暂 running 时可用，失败不影响文件读取）
    try:
        c.reload()
        mode = next(
            (v for v in c.attrs.get("Config", {}).get("Env", []) if str(v).startswith("BROWSER_MODE=")),
            "",
        )
        bin_path = "/usr/bin/chrome-headless-shell" if "headless" in str(mode) else "/usr/bin/chrome"
        result["checked_bin"] = bin_path
        code, out = c.exec_run(
            ["sh", "-c", f"ldd {bin_path} 2>&1 | grep -i 'not found' || true"]
        )
        text = out.decode("utf-8", "replace") if isinstance(out, bytes) else str(out)
        result["ldd"] = text
    except Exception as e:
        result["ldd"] = "(exec 不可用，容器未在 running: " + type(e).__name__ + ")"
    return result


def manager_container_logs(tail: int = 200) -> dict:
    """读取 manager 自身的全局运行日志（含 uvicorn 访问日志）。

    优先读 manager 容器的 stdout/stderr；读不到时回退到进程内存缓冲。
    返回 source 字段标明来源，便于前端提示。
    """
    name = os.environ.get("MANAGER_CONTAINER", "cdp-manager")
    try:
        c = client.containers.get(name)
        raw = c.logs(tail=tail, stdout=True, stderr=True)
        text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
        return {"source": f"container:{name}", "logs": text}
    except Exception as e:
        # 容器日志不可用（本地开发、权限不足等）时回退到内存缓冲
        lines = list(LOG_BUFFER)[-tail:]
        return {
            "source": f"memory ({type(e).__name__})",
            "logs": "".join(lines),
        }


def container_diagnostics(container_id: str) -> dict:
    """返回容器退出码、OOM、重启次数等诊断字段。"""
    c = client.containers.get(container_id)
    c.reload()
    state = c.attrs.get("State", {}) or {}
    return {
        "status": c.status,
        "exit_code": state.get("ExitCode"),
        "oom_killed": bool(state.get("OOMKilled")),
        "error": state.get("Error", "") or "",
        "restart_count": state.get("RestartCount", 0),
        "started_at": state.get("StartedAt", ""),
        "finished_at": state.get("FinishedAt", ""),
    }


_LAST_NET_FIX = [0.0]


def ensure_instances_on_manager_network() -> None:
    """把历史遗留的浏览器容器补进 manager 网络（升级后无需删实例重建）。

    老版本创建的实例落在默认 bridge，跨网访问 CDP 会超时。manager 更新后
    这里会自动 network connect，旧实例随即恢复；已同网的容器是幂等操作。
    """
    if _lr().is_local():
        return  # 本地进程模式无 Docker 网络概念
    if time.time() - _LAST_NET_FIX[0] < 30:
        return
    _LAST_NET_FIX[0] = time.time()
    net = manager_network()
    if not net:
        return
    with LOCK:
        targets = [
            (sid, item) for sid, item in INSTANCES.items()
            if item.get("status") == "running"
        ]
    for sid, item in targets:
        try:
            c = client.containers.get(item.get("container_id", ""))
            networks = (c.attrs.get("NetworkSettings", {}).get("Networks") or {})
            if net in networks:
                continue
            client.networks.get(net).connect(c)
            log.info("实例 %s 已接入 manager 网络 %s", sid[:8], net)
            with LOCK:
                if sid in INSTANCES:
                    INSTANCES[sid]["cdp_ready"] = False
        except Exception as e:
            log.debug("实例 %s 接入网络 %s 失败: %s", sid[:8], net, e)


def cdp_monitor_loop():
    """后台持续探测 running 实例的 CDP 就绪状态，覆盖 restore 恢复的实例。"""
    import urllib.request

    while True:
        # 整轮包 try：Docker SDK 偶发抛错（守护进程瞬时不可用、容器刚好被删）
        # 不能让线程直接退出，否则所有实例的 cdp_ready 从此永不更新。
        try:
            # 每轮先自愈网络归属，再探测 CDP；已同网时这里只是几次本地查询。
            ensure_instances_on_manager_network()
            with LOCK:
                targets = [
                    (sid, item) for sid, item in INSTANCES.items()
                    if item.get("status") == "running"
                ]
            for sid, item in targets:
                ip = container_ip_for_sid(item.get("sid") or "", item)
                ready = False
                if ip:
                    try:
                        with urllib.request.urlopen(
                            f"http://{ip}:9222/json/version", timeout=1
                        ) as resp:
                            ready = resp.status == 200
                    except Exception:
                        ready = False
                with LOCK:
                    if sid in INSTANCES:
                        prev = INSTANCES[sid].get("cdp_ready")
                        INSTANCES[sid]["cdp_ready"] = ready
                        if prev is True and ready is False:
                            log.warning("实例 %s 的 CDP 失联", sid[:8])
                        elif prev is False and ready is True:
                            log.info("实例 %s 的 CDP 恢复", sid[:8])
                # 两种无头都挂身份伪装守护（实测 Chrome 158 的 --headless=new 仍报
                # HeadlessChrome，并非天然干净）。放在锁外避免阻塞列表接口；幂等。
                if ready and item.get("browser_mode") in HEADLESS_MODES:
                    start_stealth_guard(sid, ip)
        except Exception as e:
            log.error("[CDP 监控] 本轮探测异常，8 秒后重试: %s", e)
        time.sleep(8)


def _auto_update_tick() -> None:
    """一次定时检查：无实例且远端有更新时才拉取，并记录结果供设置页展示。"""
    if not AUTO_PULL_IMAGES:
        with AUTO_UPDATE_LOCK:
            AUTO_UPDATE_STATE["last_status"] = "disabled"
            AUTO_UPDATE_STATE["last_detail"] = "自动更新已在配置中关闭（AUTO_PULL_IMAGES=0）"
        log.info("[自动更新] 已关闭，跳过本次检查")
        return

    running = running_instance_count()
    if running:
        with AUTO_UPDATE_LOCK:
            AUTO_UPDATE_STATE["last_status"] = "skipped"
            AUTO_UPDATE_STATE["last_detail"] = f"有 {running} 个运行中的实例，跳过更新；关闭全部实例后下次检查会自动更新"
        log.info("[自动更新] 有 %d 个运行中的实例，跳过本次检查", running)
        return

    # 无实例：先比对远端摘要，确实有更新才拉镜像，避免每轮空耗几分钟拉大镜像。
    try:
        status = check_images_status(force=True)
    except Exception as e:
        with AUTO_UPDATE_LOCK:
            AUTO_UPDATE_STATE["last_status"] = "error"
            AUTO_UPDATE_STATE["last_detail"] = f"检查更新失败: {type(e).__name__}: {e}"
        log.error("[自动更新] 检查更新失败: %s", e)
        return
    outdated = [k for k, v in status.items() if v.get("update_available") or v.get("local_missing")]
    if not outdated:
        unknown = [k for k, v in status.items() if v.get("remote_unknown")]
        with AUTO_UPDATE_LOCK:
            AUTO_UPDATE_STATE["last_status"] = "up_to_date"
            AUTO_UPDATE_STATE["last_detail"] = (
                "两份镜像均已是最新版本" if not unknown
                else "无法检测远端，暂不更新（下次检查会重试）"
            )
        log.info("[自动更新] 无需更新（有更新=%s，远端未知=%s）", outdated, unknown)
        return

    log.info("[自动更新] 检测到镜像更新（%s），开始拉取", ", ".join(outdated))
    result = pull_browser_images()
    stale = any(v.get("stale") for v in result.values())
    # 必须遍历 items()：values() 给出的是结果字典（含 image/ok/stale/local/remote 五个键），
    # 用 k, v 解包会把字典的 5 个键拆给两个变量，抛 "too many values to unpack (expected 2)"，
    # 导致每次自动更新拉取完镜像后都在这里崩溃、状态被误记为 error。
    failed = [k for k, v in result.items() if not v.get("ok")]
    with AUTO_UPDATE_LOCK:
        AUTO_UPDATE_STATE["last_result"] = result
        if failed:
            AUTO_UPDATE_STATE["last_status"] = "error"
            AUTO_UPDATE_STATE["last_detail"] = "部分镜像拉取失败，详见运行日志"
        elif stale:
            AUTO_UPDATE_STATE["last_status"] = "pending"
            AUTO_UPDATE_STATE["last_detail"] = "拉到的仍是旧版本，CI 可能仍在构建，下轮会自动重试"
        else:
            AUTO_UPDATE_STATE["last_status"] = "updated"
            AUTO_UPDATE_STATE["last_detail"] = "已自动更新浏览器镜像，新建实例将使用新版本"


def auto_pull_loop() -> None:
    """定时自动更新循环：每 AUTO_UPDATE_INTERVAL_HOURS 小时检查一次。

    启动时先等片刻做一次检查（兼容 Dockge 只更新 manager、跳过 profile 占位服务），
    之后严格按固定间隔执行；检查间隔与结果写入 AUTO_UPDATE_STATE 供设置页展示。
    """
    # 启动稍等片刻，让 web 服务先可用，拉取大镜像期间面板不卡死。
    time.sleep(5)
    interval = AUTO_UPDATE_INTERVAL_HOURS * 3600
    while True:
        with AUTO_UPDATE_LOCK:
            AUTO_UPDATE_STATE["next_check"] = time.time()
        try:
            _auto_update_tick()
        except Exception as e:
            log.error("[自动更新] 未预期的异常: %s", e)
            with AUTO_UPDATE_LOCK:
                AUTO_UPDATE_STATE["last_status"] = "error"
                AUTO_UPDATE_STATE["last_detail"] = f"{type(e).__name__}: {e}"
        with AUTO_UPDATE_LOCK:
            AUTO_UPDATE_STATE["last_check"] = time.time()
            AUTO_UPDATE_STATE["next_check"] = time.time() + interval
        log.info("[自动更新] 本轮完成，下次检查约 %d 小时后", AUTO_UPDATE_INTERVAL_HOURS)
        time.sleep(interval)


threading.Thread(target=cdp_monitor_loop, daemon=True).start()
threading.Thread(target=auto_pull_loop, daemon=True, name="browser-image-puller").start()


# ---------- 内置 CDP 自测：临时有头/无头实例上跑官方 CDP WebSocket 用例 ----------
SELFTEST_STATE = {
    "running": False, "started": 0.0, "result": {}, "error": "",
    # 当前正在自测的临时实例信息，供前端把画面临时挂到被测浏览器上依次展示。
    # {"sid": ..., "mode": "full"|"headless", "phase": "starting"|"running"|"display"}
    "current": None,
}
SELFTEST_LOCK = threading.Lock()
# 每个内核测完后让临时实例多存活几秒，供面板画面区展示被测浏览器。
SELFTEST_DISPLAY_SECONDS = 6.0


def _selftest_set_current(sid: str, mode: str, phase: str):
    with SELFTEST_LOCK:
        SELFTEST_STATE["current"] = {"sid": sid, "mode": mode, "phase": phase}


def _selftest_one_mode(browser_mode: str) -> dict:
    """在一份临时实例上跑完整自测，无论成败都在结束时销毁实例。

    过程中把临时实例信息写进 SELFTEST_STATE["current"]，并在测试跑完后
    刻意多存活 SELFTEST_DISPLAY_SECONDS 秒（phase=display），让面板画面区
    能挂载并展示这个被测浏览器，然后才销毁。
    """
    sid = str(uuid.uuid4())
    created = False
    try:
        log.info("[自测] 创建临时实例：内核=%s sid=%s", browser_mode, sid[:8])
        _selftest_set_current(sid, browser_mode, "starting")
        info = start_browser_instance(sid, "ephemeral", "", browser_mode)
        created = True
        container = client.containers.get(info["container_id"])
        # 等待 CDP 就绪（自测可以同步等；用户实例创建接口已经改为异步）。
        if not wait_cdp_ready(container, timeout=25.0):
            raise RuntimeError("临时实例 CDP 未就绪")
        ip = container_ip(container)
        if not ip:
            raise RuntimeError("临时实例容器网络未就绪")
        # 两种无头的临时实例都要打身份补丁，否则自测里的身份断言会看到 HeadlessChrome。
        if browser_mode in HEADLESS_MODES:
            start_stealth_guard(sid, ip)
            time.sleep(0.8)  # 给守护一点时间接管现有页面，避免首轮断言读旧值
        # 镜像里 main.py 被平铺到 /app 且以 uvicorn main:app 启动，模块是顶层 selftest；
        # 本地源码目录结构是 app/ 包。两种环境都兼容。
        try:
            from app.selftest import run_all
        except ImportError:
            from selftest import run_all

        def emit(level, name, detail):
            log.info("[自测][%s][%s] %s %s", browser_mode, level, name, detail)

        _selftest_set_current(sid, browser_mode, "running")
        result = run_all(f"http://{ip}:9222", emit, browser_mode=browser_mode)
        # 测试全部跑完，留一段展示窗口，前端趁此把画面挂到该临时实例上。
        _selftest_set_current(sid, browser_mode, "display")
        time.sleep(SELFTEST_DISPLAY_SECONDS)
        return result
    except Exception as e:
        log.error("[自测][%s] 执行异常: %s", browser_mode, e)
        return {"passed": 0, "failed": 1, "cases": [], "error": f"{type(e).__name__}: {e}"}
    finally:
        if created:
            try:
                stop_instance(sid)
                log.info("[自测] 已销毁临时实例 %s", sid[:8])
            except Exception as e:
                log.warning("[自测] 销毁临时实例失败 %s: %s", sid[:8], e)


def selftest_worker():
    log.info("========== 开始内置 CDP 自测（有头 + 老无头 + 新无头）==========")
    modes = ("full", "headless", "headless-new")
    result = {m: {} for m in modes}
    # 先发布空壳结果，前端据此逐卡渲染（full 先出结果，随后两种无头）。
    with SELFTEST_LOCK:
        SELFTEST_STATE["result"] = {"modes": result, "passed": 0, "failed": 0}
    # 整体 try/finally：任何意外异常都必须复位 running，否则自测状态永久卡在
    # running=True，后续所有 POST /api/selftest/run 都会返回 409，再也跑不了。
    try:
        # 顺序与设置页三栏卡片一致：有头 → 老无头 → 新无头。
        for mode in modes:
            label = {
                "full": "完整内核(full)",
                "headless": "老无头(headless-shell)",
                "headless-new": "新无头(chrome --headless=new)",
            }[mode]
            log.info("---------- 自测开始：%s ----------", label)
            one = _selftest_one_mode(mode)
            result[mode] = one
            # 每跑完一个内核就发布一次，前端能逐个看到卡片结果，不必等全部结束。
            with SELFTEST_LOCK:
                SELFTEST_STATE["result"] = {
                    "modes": result,
                    "passed": sum((result[m] or {}).get("passed", 0) for m in result),
                    "failed": sum((result[m] or {}).get("failed", 0) for m in result),
                }
            log.info(
                "---------- 自测结束：%s 通过 %d / 失败 %d ----------",
                label,
                one.get("passed", 0),
                one.get("failed", 0),
            )
        total_pass = sum((result[m] or {}).get("passed", 0) for m in result)
        total_fail = sum((result[m] or {}).get("failed", 0) for m in result)
        log.info(
            "========== 自测完成：通过 %d / 失败 %d ==========",
            total_pass, total_fail,
        )
    except Exception as e:
        log.error("========== 自测 worker 意外异常: %s ==========", e)
        with SELFTEST_LOCK:
            SELFTEST_STATE["error"] = f"{type(e).__name__}: {e}"
    finally:
        total_pass = sum((result[m] or {}).get("passed", 0) for m in result)
        total_fail = sum((result[m] or {}).get("failed", 0) for m in result)
        with SELFTEST_LOCK:
            SELFTEST_STATE["running"] = False
            SELFTEST_STATE["current"] = None
            SELFTEST_STATE["result"] = {
                "modes": result,
                "passed": total_pass,
                "failed": total_fail,
            }


# ---------- CDP 代理：供面板的 screencast 视图管理标签与下发命令 ----------
# 面板页面与 CDP 端口是不同源，浏览器 JS 直接 fetch /json/* 会被 CORS 拦截；
# 因此统一经 manager 用容器内网 IP 代理，前端只跟 8000 端口打交道。

def get_instance(sid: str) -> dict:
    with LOCK:
        item = INSTANCES.get(sid)
    if not item:
        raise HTTPException(status_code=404, detail="实例不存在")
    return item


def valid_target_id(tid: str) -> bool:
    return bool(TARGET_ID_RE.fullmatch(tid or ""))


def instance_by_port(port: int) -> dict | None:
    """按对外 CDP 端口找运行中的实例（同源代理用 /<port>/... 定位目标）。"""
    with LOCK:
        for item in INSTANCES.values():
            if item.get("debug_port") == port and item.get("status") == "running":
                return dict(item)
    return None


def instance_by_novnc_port(port: int) -> dict | None:
    """按对外 noVNC 端口找运行中的实例（VNC 同源代理用 /<port>/... 定位目标）。"""
    with LOCK:
        for item in INSTANCES.values():
            if item.get("novnc_port") == port and item.get("status") == "running":
                return dict(item)
    return None


def cdp_http(sid: str, path: str, method: str = "GET", timeout: float = None) -> object:
    """从容器内网访问 CDP HTTP 端点，返回解析后的 JSON。

    `timeout` 默认 5 秒；高频枚举路径（全局抓包协调线程）可传更短的超时，
    避免单个失联实例拖慢整轮协调。越界值会被夹到 [0.2, 30] 秒。
    """
    import urllib.request

    if not path.startswith("/"):
        raise RuntimeError("非法 CDP 路径")
    try:
        tmo = 5.0 if timeout is None else max(0.2, min(30.0, float(timeout)))
    except (TypeError, ValueError):
        tmo = 5.0
    item = get_instance(sid)
    ip = container_ip_for_sid(item.get("sid") or "", item)
    if not ip:
        raise RuntimeError("容器网络未就绪")
    url = f"http://{ip}:9222{path}"
    try:
        req = urllib.request.Request(url, method=method)
        with urllib.request.urlopen(req, timeout=tmo) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        return {}
    except Exception as e:
        raise RuntimeError(f"CDP 请求失败: {e}")


def _record_cdp_call(sid: str, tid: str, method: str, ok: bool,
                     error: str, started: float) -> None:
    """向会话取证模块登记一次 CDP 调用元信息（仅成功/失败、耗时，不含参数）。"""
    try:
        if __package__:
            from . import forensics_core as _fc
        else:
            import forensics_core as _fc
        _fc.record_cdp_call(sid, tid, method, ok, error, started,
                            (time.time() - started) * 1000.0)
    except Exception:
        pass


def cdp_command(sid: str, target_id: str, method: str, params: dict,
                timeout: float = 0) -> dict:
    """通过 CDP WebSocket 向指定标签下发命令，等待对应 id 的响应。

    timeout>0 时把连接与等待的预算收紧到 min(6s, timeout)，供定时任务把
    剩余总预算透传进来；默认 0 保持原有 6s 行为。
    """
    import websocket

    started = time.time()
    try:
        budget = float(timeout or 0)
    except (TypeError, ValueError):
        budget = 0.0
    if not (budget > 0):  # 含 NaN / 负数，按默认 6s
        budget = 6.0
    budget = max(0.2, min(6.0, budget))
    try:
        _resilience().touch_instance(sid)
    except Exception:
        pass
    ok = False
    err = ""
    # 防御性校验：定时任务等内部调用方可能把持久化文件里的 tid 直接传进来，
    # 若含 / ? # 等字符会拼出非预期的 ws://.../devtools/page/... 路径。
    if not valid_target_id(target_id):
        raise ValueError("非法的标签 ID")
    item = get_instance(sid)
    ip = container_ip_for_sid(item.get("sid") or "", item)
    if not ip:
        raise RuntimeError("容器网络未就绪")
    url = f"ws://{ip}:9222/devtools/page/{target_id}"
    ws = None
    try:
        ws = websocket.create_connection(
            url, timeout=budget, suppress_origin=True
        )
        call_id = 1
        ws.send(json.dumps({"id": call_id, "method": method, "params": params or {}}))
        deadline = time.monotonic() + budget
        while time.monotonic() < deadline:
            try:
                msg = json.loads(ws.recv())
            except Exception:
                break
            # CDP 正常只推 JSON 对象；万一上游推来数组/标量，msg.get 会抛
            # AttributeError，让这条命令以 502 收场（而不是等到超时重试）。
            if not isinstance(msg, dict):
                continue
            if msg.get("id") == call_id:
                if "error" in msg:
                    raise RuntimeError(str(msg["error"]))
                ok = True
                return msg.get("result", {})
        raise RuntimeError("CDP 命令响应超时")
    except Exception as e:
        err = str(e)[:200]
        raise
    finally:
        _record_cdp_call(sid, target_id, method, ok, err, started)
        if ws is not None:
            try:
                ws.close()
            except Exception as e:
                _note_swallowed("cdp_command.close_ws", e)


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    # 主页面 JS/CSS 已拆到 /static/js/*.js 与 /static/panel.css（模板只剩壳），
    # 但 HTML 本身仍强制 no-store：防止浏览器缓存旧 HTML 引用已改名的静态文件。
    return templates.TemplateResponse(
        request,
        "index.html",
        {},
        headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                 "Pragma": "no-cache", "Expires": "0"},
    )


# 拆分出的前端静态资源（panel.css + js/*.js）。no-cache + ETag：每次刷新向
# 服务端校验，内容没变走 304，升级后绝不会用到旧版脚本（历史上有旧 HTML
# 缓存导致 DevTools 断连的教训）。
STATIC_DIR = _app_dir() / "static"


@app.get("/static/{fname:path}")
async def serve_static(fname: str):
    # 用 is_relative_to 做路径边界判定，不能用字符串前缀：
    # str("/app/static_evil/x").startswith("/app/static") 为 True，
    # 攻击者可用 /static/../static_evil/secret 读到 static 之外的兄弟目录。
    root = STATIC_DIR.resolve()
    f = (root / fname).resolve()
    if not f.is_relative_to(root) or not f.is_file():
        raise HTTPException(status_code=404, detail="静态资源不存在")
    return FileResponse(f, headers={"Cache-Control": "no-cache, must-revalidate"})


@app.get("/api/vnc-refresh")
async def api_get_vnc_refresh():
    """读取全局 VNC 刷新档位（面板打开时同步显示用）。"""
    return {"refresh": get_global_vnc_refresh()}


@app.post("/api/vnc-refresh")
async def api_set_vnc_refresh(request: Request):
    """全局切换 VNC 刷新档位：持久化 + 对所有运行中的完整内核实例热改。

    前端同时在每一台已接入的远端主机上调用同名接口，实现"全部实例统一"。
    """
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    name = payload.get("refresh", "") if isinstance(payload, dict) else ""
    key = set_global_vnc_refresh(name)
    result = await run_in_threadpool(apply_vnc_refresh_to_running, key)
    # 远端主机由控制端面板通过 /remote/<id>/api/vnc-refresh 代理调用；
    # 这里不做服务端 fan-out，避免 A 控制 B、B 又反向控制 A 的环路。
    return JSONResponse(result)


# 多主机管理 API（主机清单 / 接入令牌）已拆到 app/hosts_core.py。
# 底层工具仍留在 main 供多域共用；路由由 register 注册，依赖走 _m() 保证 patch 生效。
if __package__:
    from .hosts_core import *  # noqa: F401,F403
    from .hosts_core import register as _register_hosts_core, _derive_host_id, _probe_remote
else:
    from hosts_core import *  # noqa: F401,F403
    from hosts_core import register as _register_hosts_core, _derive_host_id, _probe_remote
bind_core_deps("hosts_core", sys.modules[__name__])
_register_hosts_core(app)

# 新增功能（实例显示名/备注、异常通知配置、配置备份/恢复）拆到 app/features_core.py。
if __package__:
    from .features_core import *  # noqa: F401,F403
    from .features_core import register as _register_features_core
else:
    from features_core import *  # noqa: F401,F403
    from features_core import register as _register_features_core
bind_core_deps("features_core", sys.modules[__name__])
_register_features_core(app)

# 扩展功能（环境指纹自检、Cookies 导出/注入、代理池、敏感配置保险库）拆到
# app/extras_core.py，接入方式同上，依赖经 bind_core_deps 显式注入。
if __package__:
    from .extras_core import *  # noqa: F401,F403
    from .extras_core import register as _register_extras_core
else:
    from extras_core import *  # noqa: F401,F403
    from extras_core import register as _register_extras_core
bind_core_deps("extras_core", sys.modules[__name__])
_register_extras_core(app)


# 本地进程运行时（无 Docker / 二进制部署）：RUNTIME_BACKEND=local 时 manager 直接
# 在本机拉起 Chrome；默认 docker，行为零改动。_lr() 定义在本文件靠前处，
# 路由注册放在 app 创建之后（见下方），dispatch 通过 _lr() 惰性访问。
if __package__:
    from .local_runtime_core import register as _register_local_runtime
else:
    from local_runtime_core import register as _register_local_runtime
bind_core_deps("local_runtime_core", sys.modules[__name__])
_register_local_runtime(app)
if _lr().is_local():
    import atexit
    atexit.register(_lr().cleanup_all_local)
    log.info("运行时后端=local（本地进程模式，无需 Docker）")


# 全局抓包（sniff）：常驻订阅所有实例所有标签的 Network 域，汇总到一处展示。
# 依赖经 bind_core_deps 显式注入；协调线程在 register 内部 import 期启动，
# 与其它后台线程（cdp_monitor_loop 等）同构。SNIFF_DISABLED=1 可整体关闭。
SNIFF_ENABLED = os.environ.get("SNIFF_DISABLED", "").strip() not in ("1", "true", "True")
if SNIFF_ENABLED:
    if __package__:
        from .global_capture_core import (
            register as _register_global_capture,
            start_engine as _start_sniff_engine,
        )
    else:
        from global_capture_core import (
            register as _register_global_capture,
            start_engine as _start_sniff_engine,
        )
    bind_core_deps("global_capture_core", sys.modules[__name__])
    _register_global_capture(app)
    _start_sniff_engine()


# 远端聚合并发上限（B-14）：串行时 N 台主机 = N×30s，最慢一台拖垮整个列表。
# 可用环境变量覆盖；Semaphore 限流避免 fan-out 放大远端压力。
REMOTE_FETCH_CONCURRENCY = max(1, int(os.environ.get("REMOTE_FETCH_CONCURRENCY", "4")))
remote_fetch_semaphore = asyncio.Semaphore(REMOTE_FETCH_CONCURRENCY)


async def build_list_payload(request: Request) -> dict:
    """本机 + 所有远端主机的实例聚合，管理列表与分享观看页共用。"""
    global _LAST_RESTORE_RETRY, _RESTORE_INIT_ERROR
    if _RESTORE_INIT_ERROR and time.time() - _LAST_RESTORE_RETRY >= 10:
        _LAST_RESTORE_RETRY = time.time()
        try:
            await run_in_threadpool(restore_instances)
        except Exception as e:
            log.warning("实例恢复重试失败（10 秒后再试）: %s", e)
        else:
            log.info("Docker 就绪后已重新发现实例")
            _RESTORE_INIT_ERROR = ""
    await run_in_threadpool(sync_instances)
    with LOCK:
        snapshot = list(INSTANCES.items())
    profiles = await run_in_threadpool(list_profiles)
    # 实例显示名/备注：一次读盘，注入到本机视图；远端视图由对方 /api/list 自带。
    try:
        meta_all = _load_json(STORE_FILES["instance_meta"], {})
        if not isinstance(meta_all, dict):
            meta_all = {}
    except Exception:
        meta_all = {}
    instances = {}
    for sid, item in snapshot:
        view = to_view(item, request)
        view["host"] = "local"
        view["host_name"] = "本机"
        meta = meta_all.get(sid) if isinstance(meta_all.get(sid), dict) else {}
        view["name"] = str(meta.get("name", "") or "")
        view["note"] = str(meta.get("note", "") or "")
        instances[sid] = view

    async def fetch_host(host: dict):
        """单台远端拉取：独立超时由 remote_request 自带；失败返回错误不抛出。"""
        async with remote_fetch_semaphore:
            try:
                _, raw, _ = await run_in_threadpool(remote_request, host, "/api/list")
                return host, raw, None
            except Exception as e:
                return host, None, e

    results = await asyncio.gather(*(fetch_host(h) for h in REMOTE_HOSTS))
    host_errors = []
    for host, raw, err in results:
        if err is not None:
            log.warning("远端主机 %s 拉取实例失败: %s", host["id"], err)
            host_errors.append({
                "host": host["id"], "name": host["name"], "error": str(err)[:200]
            })
            try:
                notify_event("offline", host["id"], f"主机 {host['name']} 拉取实例失败: {str(err)[:160]}")
            except Exception as e:
                log.debug("主机离线通知失败: %s", e)
            continue
        try:
            payload = json.loads(raw.decode("utf-8", "replace"))
            for sid, view in (payload.get("instances") or {}).items():
                # key 必须等于 view.sid：前端按 sid 索引实例并决定请求前缀。
                # sid 是 uuid4，跨主机碰撞可忽略；真碰撞时以后端为准覆盖。
                instances[sid] = remote_view(host, view, request)
        except Exception as e:
            log.warning("远端主机 %s 解析实例失败: %s", host["id"], e)
            host_errors.append({
                "host": host["id"], "name": host["name"], "error": str(e)[:200]
            })
    return {
        "instances": instances,
        "profiles": profiles,
        "host_errors": host_errors,
        # Docker API 失败时列出空数组是假象，前端据此显示明确错误条。
        "profiles_error": _PROFILES_ERROR,
    }


@app.get("/api/list")
async def api_list(request: Request):
    return await build_list_payload(request)


# 只读分享 API 已拆到 app/share_core.py；路由由 register 注册，
# require_manager_key / share_payload 等共用符号由重导出保持 main 命名空间不变。
if __package__:
    from .share_core import *  # noqa: F401,F403
    from .share_core import register as _register_share_core
else:
    from share_core import *  # noqa: F401,F403
    from share_core import register as _register_share_core
bind_core_deps("share_core", sys.modules[__name__])
_register_share_core(app)


# 监控同步域已拆到 monitor_core.py（M-48）：状态 / rev 合并 / WS 广播 /
# /api/prefs 与 /api/monitor/sids 均在该模块；符号重导出保持 main 命名空间不变。
if __package__:
    from .monitor_core import *  # noqa: F401,F403
    from .monitor_core import (  # 下划线符号不被 import * 带入，显式重导出保持兼容
        _WS_SEND_LOCKS, _ws_send_lock, _monitor_sids_commit_sync, _prefs_commit_sync,
    )
    from .monitor_core import register as _register_monitor_core
else:
    from monitor_core import *  # noqa: F401,F403
    from monitor_core import (
        _WS_SEND_LOCKS, _ws_send_lock, _monitor_sids_commit_sync, _prefs_commit_sync,
    )
    from monitor_core import register as _register_monitor_core
bind_core_deps("monitor_core", sys.modules[__name__])
_register_monitor_core(app)


@app.get("/api/share/view")
async def api_share_view(request: Request, token: str = ""):
    """观看端：仅返回分享的实例和 tid，不暴露 CDP/VNC 管理地址。"""
    if not share_active(token):
        raise HTTPException(status_code=403, detail="分享链接无效或已过期")
    payload = await build_list_payload(request)
    with _STORE_LOCK:
        sids = list(SHARE_STATE["sids"])
        expires = SHARE_STATE["expires"]
    result = {}
    for sid in sids:
        view = payload["instances"].get(sid)
        if not view:
            continue
        tid = ""
        try:
            host_id = view.get("host") or "local"
            if host_id != "local":
                host = next((h for h in REMOTE_HOSTS if h["id"] == host_id), None)
                if host:
                    _, raw, _ = await run_in_threadpool(
                        remote_request, host, f"/api/instance/{sid}/targets"
                    )
                    tl = json.loads(raw.decode("utf-8", "replace")).get("targets") or []
                    tid = str(tl[0].get("id") or "") if tl else ""
            else:
                tl = await run_in_threadpool(cdp_http, sid, "/json/list")
                raw_pages = [
                    {"id": t.get("id", ""), "title": t.get("title", ""),
                     "url": t.get("url", ""), "type": t.get("type", "")}
                    for t in (tl or []) if t.get("type") == "page" and t.get("id")
                ]
                pages = sort_targets_by_open_order(sid, raw_pages)
                tid = str(pages[0]["id"]) if pages else ""
        except Exception as e:
            log.warning("分享实例 %s 读取标签失败: %s", sid[:8], e)
        result[sid] = {
            "sid": sid,
            "host_name": view.get("host_name") or "本机",
            "browser_mode": view.get("browser_mode") or "full",
            "status": view.get("status") or "",
            "cast_ws": view.get("cast_ws") or "",
            "tid": tid,
        }
    return {"instances": result, "expires": expires, "token": token}


@app.get("/share", response_class=HTMLResponse)
async def share_page(request: Request):
    return templates.TemplateResponse(request, "share.html", {})


@app.get("/cast", response_class=HTMLResponse)
async def cast_page(request: Request):
    """独立抓屏页：?sid=&tid= 直达，纯画面 + 简易导航条。

    页面本身免鉴权打开（同 / 与 /share），实例数据走 /api/list、CDP 命令走
    /api/instance/*/cmd、画面走 /ws/cast/*，这些通道各自按 API_KEY 鉴权。
    """
    return templates.TemplateResponse(request, "cast.html", {})


# 预热任务的强引用集合。asyncio 对 Task 只持弱引用：create_task 后不保存
# 返回值，任务可能在跑完前就被 GC 回收（表现为预热静默失效，控制台偶发
# "Task was destroyed but it is pending!"）。跑完即从集合中移除，不会累积。
_PREWARM_TASKS: set = set()


async def _prewarm_quiet(port: int, cid: str, ip: str) -> None:
    """后台预热 DevTools 静态资源；预热是旁路，任何失败都不该冒泡成告警。"""
    try:
        await run_in_threadpool(_dt_prewarm, port, cid, ip)
    except Exception as e:
        _note_swallowed("devtools.prewarm", e)


@app.get("/devtools", response_class=HTMLResponse)
async def devtools_page(request: Request):
    """同屏开发者工具页：?sid=&tid= 直达。
    这是套皮壳：内部仍是 CDP 原生 DevTools（inspector.html?ws=），左侧并排画面。
    页面本身免鉴权（同 /cast），实例数据 / CDP 命令 / 画面 WS 各自按 API_KEY 鉴权。
    打开页面时后台预热该实例的 DevTools 静态资源，缩短右侧面板首屏等待。
    """
    # 后台预热：从 query 的 sid 解析实例端口/容器，异步拉取核心模块进缓存。
    # 不阻塞页面返回；无 sid / 实例未就绪 / 非本机实例时静默跳过。
    sid = (request.query_params.get("sid") or "").strip()
    item = INSTANCES.get(sid)
    if item and item.get("status") == "running" and item.get("debug_port"):
        # debug_port 来自 instances.json：存量/被篡改成非数字时裸 int() 会让
        # 打开 /devtools 页直接 500（页面壳本应无论如何都能打开，预热是旁路）。
        try:
            port = int(item["debug_port"])
        except (TypeError, ValueError, OverflowError):
            port = 0
        cid = item.get("container_id") or ""
        ip = container_ip_for_sid(sid, item) if (port > 0) else ""
        if ip:
            task = asyncio.create_task(_prewarm_quiet(port, cid, ip))
            _PREWARM_TASKS.add(task)
            task.add_done_callback(_PREWARM_TASKS.discard)
    return templates.TemplateResponse(request, "devtools.html", {})


@app.get("/quiet", response_class=HTMLResponse)
async def quiet_page(request: Request):
    """低暴露抓包 + 暴露度体检页（新增模式，原有 DevTools 完全不变）。

    页面本身免鉴权（同 /devtools）：实例列表 / WS / 体检 API 各自按凭据鉴权。
    """
    return templates.TemplateResponse(request, "quiet.html", {})


@app.get("/sniff", response_class=HTMLResponse)
async def sniff_page(request: Request):
    """全局抓包页：常驻订阅所有实例所有标签的 Network 流量，汇总展示与筛选。

    页面本身免鉴权（同 /devtools / /quiet）：数据 API 与 /ws/sniff 各自按凭据鉴权。
    SNIFF_DISABLED=1 时返回 404（与 API/WS 一致地关闭）。
    """
    if not SNIFF_ENABLED:
        raise HTTPException(status_code=404, detail="全局抓包已关闭")
    return templates.TemplateResponse(request, "sniff.html", {})


# 已知会触发页面侧序列化副作用的「高风险」域：Runtime / Log / Console / Debugger。
_EXPOSURE_HIGH_PREFIXES = ("Runtime.enable", "Log.enable", "Console.", "Debugger.enable",
                          "DOMDebugger.enable")


def exposure_risk(commands: list) -> str:
    """按启用的 CDP 域推断暴露风险（纯函数，便于测试）。

    - 含 Runtime.enable / Log.enable / Debugger.enable 等 → high（V8 inspector
      会序列化 console 参数，触发页面里挂载的 getter）。
    - 只含 Network.* 且非空 → low（纯网络事件，页面 JS 无标准 API 可感知订阅者）。
    - 其它组合 → medium。
    """
    cmds = [str(c) for c in (commands or [])]
    if any(c.startswith(_EXPOSURE_HIGH_PREFIXES) for c in cmds):
        return "high"
    if cmds and all(c.startswith("Network.") for c in cmds):
        return "low"
    return "medium"


def exposure_signals(commands: list) -> list:
    """把启用的域展开成用户可读的检测项，并诚实标注哪些只能靠配置推断。"""
    cmds = [str(c) for c in (commands or [])]
    out = []
    for c in cmds:
        if c.startswith(_EXPOSURE_HIGH_PREFIXES):
            out.append({
                "name": c, "status": "warn",
                "detail": "该域会让 V8 inspector 序列化 console 参数或注入调试能力，"
                          "页面可通过 getter / binding / 时序观测到 CDP 附加",
            })
        elif c.startswith("Network."):
            out.append({
                "name": c, "status": "ok",
                "detail": "纯网络事件通道，页面 JS 没有标准 API 可查询订阅者",
            })
        else:
            out.append({
                "name": c, "status": "info",
                "detail": "事件型域，是否产生页面可观测副作用取决于目标页实现",
            })
    out.append({
        "name": "页面侧探针", "status": "info",
        "detail": "后端无法代跑页面侧探针；本结论只基于 CDP 域配置推断。"
                  "经典 Error.stack getter 探针在 Chrome 138+ 已失效，"
                  "但其它 inspector 预览副作用仍有报告",
    })
    return out


@app.get("/api/devtools/exposure")
async def api_devtools_exposure(request: Request):
    """暴露度体检：返回各 DevTools 模式会启用哪些域、以及风险推断。

    只读、不连浏览器、不启用任何域。返回的是 INSPECT_DOMAINS 的静态推断，
    **不是「页面没有检测到你」的证明**——这一点在 signals 里明确告知用户。
    可选 ?domain= 只返回指定模式；未指定则返回全部模式，便于对比。
    """
    wanted = (request.query_params.get("domain") or "").strip().lower()
    if wanted and wanted not in INSPECT_DOMAINS:
        raise HTTPException(status_code=400, detail="未知的 DevTools 模式")
    domains = [wanted] if wanted else list(INSPECT_DOMAINS.keys())
    modes = []
    for key in domains:
        cmds = list(INSPECT_DOMAINS[key])
        modes.append({
            "domain": key,
            "commands": cmds,
            "runtime_enabled": any(c.startswith("Runtime.enable") for c in cmds),
            "network_enabled": any(c.startswith("Network.enable") for c in cmds),
            "console_probe": "n/a",
            "risk": exposure_risk(cmds),
            "signals": exposure_signals(cmds),
        })
    return {
        "modes": modes,
        "checked_at": time.time(),
        "note": "基于 CDP 域配置的静态推断，非页面侧实时探测；"
                "无头渲染、IP 信誉、行为时序、TLS 指纹不在本体检范围内",
    }


@app.get("/api/health")
async def api_health():
    """存活探针：面板在线、Docker 可达、数据目录可写。"""
    if _DATA_DIR_PROBE_ERROR:
        raise HTTPException(
            status_code=503,
            detail=f"DATA_DIR 不可写，配置与任务修改无法保存: {_DATA_DIR_PROBE_ERROR}",
        )
    if _lr().is_local():
        # 本地进程模式不依赖 Docker；存活即可。内核缺失时给出 warning 但不阻断面板。
        result = {"ok": True, "runtime": "local"}
        if not _lr().find_browser_exe("full") and not _lr().find_browser_exe("headless"):
            result["warnings"] = ["未找到浏览器内核，请先用 browser_fetch.py 下载或导入"]
        if _LOAD_ERRORS:
            result["warnings"] = result.get("warnings", []) + [
                f"{p}: {msg}" for p, msg in sorted(_LOAD_ERRORS.items())
            ]
        return result
    try:
        await run_in_threadpool(client.ping)
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"Docker 不可用: {e}")
    result = {"ok": True}
    # 坏文件不阻断启动，但必须让人看见：否则任务列表会显示「暂无」而不是「文件坏了」。
    if _LOAD_ERRORS:
        result["warnings"] = [f"{p}: {msg}" for p, msg in sorted(_LOAD_ERRORS.items())]
    return result


def running_instance_count() -> int:
    """当前运行中的浏览器实例数（自愈/自动更新前的安全检查）。"""
    with LOCK:
        return sum(1 for v in INSTANCES.values() if v.get("status") == "running")


@app.post("/api/images/pull")
async def api_pull_images():
    """手动拉取最新的 full/headless 浏览器镜像（Dockge 只更新 manager 时用）。"""
    return await run_in_threadpool(pull_browser_images)


class UpdateBlocked(Exception):
    """因仍有实例运行而拒绝自动更新。"""


def auto_update_when_idle() -> dict:
    """仅在没有任何运行实例时更新浏览器镜像，避免更新后旧实例仍用旧镜像。"""
    n = running_instance_count()
    if n:
        raise UpdateBlocked(f"仍有 {n} 个运行中的实例，请先停止全部实例再更新")
    return pull_browser_images()


@app.post("/api/images/update-auto")
async def api_images_update_auto():
    """自动更新浏览器镜像：仅当无实例运行时执行，否则返回 409 并说明原因。"""
    try:
        return await run_in_threadpool(auto_update_when_idle)
    except UpdateBlocked as e:
        raise HTTPException(status_code=409, detail=str(e))


@app.get("/api/instances/count")
async def api_instances_count():
    """返回运行实例数与实例总数（清单 27 主机拓扑用它统计远端实例分布）。

    前端旧调用只看 running；total 为新增字段，向后兼容。
    """
    with LOCK:
        total = len(INSTANCES)
    return {"running": running_instance_count(), "total": total}


@app.get("/api/images/auto-status")
async def api_images_auto_status():
    """定时自动更新的计划与上次结果，设置页据此展示「下次检查时间」。"""
    with AUTO_UPDATE_LOCK:
        s = dict(AUTO_UPDATE_STATE)
    s["running"] = running_instance_count()
    s["now"] = time.time()
    return s


@app.post("/api/selftest/run")
async def api_selftest_run():
    """启动内置 CDP 自测（后台运行，日志写入全局运行日志，可实时查看）。"""
    with SELFTEST_LOCK:
        if SELFTEST_STATE["running"]:
            raise HTTPException(status_code=409, detail="自测正在进行中，请稍候")
        SELFTEST_STATE["running"] = True
        SELFTEST_STATE["started"] = time.time()
        SELFTEST_STATE["result"] = {}
        SELFTEST_STATE["error"] = ""
        SELFTEST_STATE["current"] = None
    threading.Thread(target=selftest_worker, daemon=True, name="cdp-selftest").start()
    return {"started": True}


@app.get("/api/selftest/status")
async def api_selftest_status():
    """查询自测运行状态与结果摘要。"""
    with SELFTEST_LOCK:
        return {
            "running": SELFTEST_STATE["running"],
            "result": SELFTEST_STATE["result"],
            "error": SELFTEST_STATE["error"],
            "current": SELFTEST_STATE.get("current"),
        }


@app.get("/api/images/status")
async def api_images_status(force: bool = False):
    """对比本地与 GHCR 远端镜像摘要，用于设置入口的更新红点。"""
    return await run_in_threadpool(check_images_status, force)


def _swallowed_errors_snapshot() -> dict:
    """汇总当前进程所有 core 副本里被防御性 except 吞掉的异常计数。

    每个 core 模块（main / devtools_core / monitor_core / selftest）各自持有
    SWALLOWED_ERRORS；且 `main` 与 `app.main` 两种导入形态各自有独立副本。
    运维在 README 里被引导「按位置键名查 SWALLOWED_ERRORS」，但此前没有任何
    HTTP 出口能读到它——这里从 sys.modules 逐个收集同名计数器合并，避免
    只暴露 main 自己那一份而漏掉 core 里真正吞异常的位置。
    只返回计数（不含异常原文），无错误时返回空 dict，不增加 INFO 日志噪音。

    注意 deps.bind_core_deps 会把 main 的属性绑进 core 模块命名空间，同一份
    SWALLOWED_ERRORS 会被多个模块名引用；这里按 dict 对象 id 去重，否则同一
    异常会重复计数。真正独立的 core 副本（如 app.devtools_core 与顶层
    devtools_core 同时被导入）id 不同，仍会被分别汇总。
    """
    merged: dict[str, int] = {}
    seen_ids: set[int] = set()
    for mod in list(sys.modules.values()):
        counter = getattr(mod, "SWALLOWED_ERRORS", None)
        if not isinstance(counter, dict) or id(counter) in seen_ids:
            continue
        seen_ids.add(id(counter))
        for key, value in counter.items():
            if isinstance(key, str) and isinstance(value, int) and value > 0:
                merged[key] = merged.get(key, 0) + value
    return dict(sorted(merged.items()))


@app.get("/api/logs/global")
async def api_global_logs(tail: int = 200):
    """manager 自身的全局运行日志，用于整体排查（访问日志、异常堆栈、静默异常计数）。"""
    if tail < 1 or tail > 2000:
        tail = 200

    def _collect():
        data = manager_container_logs(tail)
        swallowed = _swallowed_errors_snapshot()
        if swallowed:
            data["swallowed"] = swallowed
        return data

    return await run_in_threadpool(_collect)


def _instance_diag_sync(container_id: str) -> dict:
    """诊断全量同步收集（B-13）：manager_network() 与容器查询都是 Docker/网络 IO，
    必须整体放进池线程执行，不得散落在事件循环里。"""
    result = container_diag_files(container_id)
    # 附带网络归属：CDP 超时最常见的原因就是 manager 与浏览器不同网。
    result["manager_network"] = manager_network()
    c = client.containers.get(container_id)
    result["container_networks"] = list(
        (c.attrs.get("NetworkSettings", {}).get("Networks") or {}).keys()
    )
    return result


@app.get("/api/instance/{sid}/diag")
async def api_instance_diag(sid: str):
    """读取实例容器内的重定向日志与动态库缺失检查，用于定位启动崩溃根因。"""
    item = get_instance(sid)
    try:
        return await run_in_threadpool(_instance_diag_sync, item["container_id"])
    except docker.errors.NotFound:
        raise HTTPException(status_code=404, detail="容器已不存在")
    except Exception as e:
        raise _map_unexpected(e, 502)


@app.get("/api/instance/{sid}/logs")
async def api_instance_logs(sid: str, tail: int = 120):
    """读取实例容器日志与退出状态；容器反复重启时用它定位根因。"""
    item = get_instance(sid)
    # 与 /api/logs/global 同一口径：tail 直接透传给 Docker，不收敛的话
    # ?tail=99999999 会把整份日志读进内存（docker SDK 一次性返回 bytes）。
    if tail < 1 or tail > 2000:
        tail = 120
    try:
        logs = await run_in_threadpool(container_logs, item["container_id"], tail)
        diag = await run_in_threadpool(container_diagnostics, item["container_id"])
        return {"ok": True, "diagnostics": diag, "logs": logs}
    except docker.errors.NotFound:
        raise HTTPException(status_code=404, detail="容器已不存在")
    except Exception as e:
        raise _map_unexpected(e, 502)


@app.get("/api/profiles")
async def api_profiles():
    return {"profiles": await run_in_threadpool(list_profiles)}


@app.post("/instance/new")
async def new_instance(request: Request):
    mode = "ephemeral"
    name = ""
    browser_mode = "full"
    browser_launcher = DEFAULT_BROWSER_LAUNCHER
    browser_stealth = False
    timezone = ""
    host_id = "local"
    # 全局档位：新建弹窗已不再让用户选 VNC 刷新，统一用面板当前保存的档位。
    # 仍接受 payload 里的 vnc_refresh（兼容旧前端 / 远端转发）。
    vnc_refresh = get_global_vnc_refresh()
    # 空 body / 非法 JSON 时 request.json() 会抛异常；以前 except 后 payload
    # 没有初值，紧接着 payload.get("proxy") 直接 UnboundLocalError → 500。
    payload = {}
    try:
        payload = await request.json()
        if isinstance(payload, dict):
            mode = payload.get("profile_mode", mode)
            name = str(payload.get("profile_name", "") or "")
            browser_mode = payload.get("browser_mode", browser_mode)
            # 启动器：不传 = chrome（老前端/老脚本行为不变）。
            browser_launcher = payload.get("browser_launcher", browser_launcher)
            # 伪装开关：不传 = 关（老前端行为不变）。两种启动器都支持，
            # 由 start.sh 按启动器决定落地方式（WebRTC 参数 + Preferences）。
            browser_stealth = parse_browser_stealth(payload.get("browser_stealth", False))
            timezone = normalize_timezone(payload.get("timezone", ""))
            host_id = str(payload.get("host") or "local")
            if payload.get("vnc_refresh"):
                vnc_refresh = normalize_vnc_refresh(payload["vnc_refresh"])
    except Exception:
        pass
    vnc_refresh = normalize_vnc_refresh(vnc_refresh)
    browser_launcher = str(browser_launcher or "").strip().lower() or DEFAULT_BROWSER_LAUNCHER
    # payload 可能是合法 JSON 但非对象（如 []）：try 内的读取有 isinstance 保护，
    # 但这里在 try 之外，必须同样保护，否则 [].get() → AttributeError 500。
    proxy = str(payload.get("proxy") or "").strip() if isinstance(payload, dict) else ""

    # 远端主机：由本机代理转发创建，密钥只在本机使用。
    if host_id != "local":
        host = get_remote(host_id)
        if not host:
            raise HTTPException(status_code=404, detail=f"未知主机: {host_id}")
        forwarded = {
            "profile_mode": mode, "profile_name": name,
            "browser_mode": browser_mode, "vnc_refresh": vnc_refresh,
            "browser_launcher": browser_launcher,
            "browser_stealth": browser_stealth,
            "timezone": timezone,
            "proxy": proxy,
        }
        import urllib.error
        try:
            _, raw, _ = await run_in_threadpool(
                remote_request, host, "/instance/new", "POST", forwarded
            )
            view = json.loads(raw.decode("utf-8", "replace"))
            return JSONResponse(remote_view(host, view, request))
        except urllib.error.HTTPError as e:
            # 远端目录被它自己的实例占用时，远端 /instance/new 返回 409；
            # 原样透传状态码与提示，让本机面板知道是哪台主机、哪个目录被占。
            if e.code == 409:
                try:
                    detail = json.loads(e.read().decode("utf-8", "replace")).get(
                        "detail", "远端持久目录正被占用"
                    )
                except Exception:
                    detail = "远端持久目录正被占用"
                raise HTTPException(status_code=409, detail=detail)
            raise HTTPException(status_code=502, detail=f"远端主机创建失败: {e}")
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"远端主机创建失败: {e}")

    if mode not in ("ephemeral", "persistent"):
        raise HTTPException(status_code=400, detail="profile_mode 只能是 ephemeral 或 persistent")
    if browser_mode not in VALID_BROWSER_MODES:
        raise HTTPException(
            status_code=400,
            detail="browser_mode 只能是 " + " / ".join(VALID_BROWSER_MODES),
        )
    if browser_launcher not in VALID_BROWSER_LAUNCHERS:
        raise HTTPException(
            status_code=400,
            detail="browser_launcher 只能是 " + " / ".join(VALID_BROWSER_LAUNCHERS),
        )
    if mode == "persistent" and not valid_profile_name(name):
        raise HTTPException(
            status_code=400,
            detail=PROFILE_NAME_HINT,
        )
    try:
        allowed, reason = _resilience().can_create()
        if not allowed:
            raise HTTPException(status_code=503, detail=reason)
        sid = str(uuid.uuid4())
        data = await run_in_threadpool(
            start_browser_instance, sid, mode, name, browser_mode, vnc_refresh, proxy,
            browser_launcher, browser_stealth=browser_stealth, timezone=timezone,
        )
        audit(
            "instance.create", sid,
            detail=f"{mode}/{browser_mode}/{browser_launcher}"
                   + ("/stealth" if browser_stealth else ""),
        )
        return JSONResponse(to_view(data, request))
    except ProfileInUseError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        log.warning("创建实例失败: %s", e)
        raise _map_unexpected(e, 500)


TAB_ORDER_FILE = DATA_DIR / "tab_order.json"
TAB_ORDER: dict = {}  # sid -> [tid, ...]，按打开顺序；切换标签不改变顺序，关闭后其余相对顺序不变


def load_tab_order():
    raw = _load_json(TAB_ORDER_FILE, {})
    TAB_ORDER.clear()
    if isinstance(raw, dict):
        for sid, tids in raw.items():
            if isinstance(tids, list):
                TAB_ORDER[str(sid)] = [str(x) for x in tids if x]


def save_tab_order():
    return _save_json(TAB_ORDER_FILE, TAB_ORDER)


def sort_targets_by_open_order(sid: str, pages: list) -> list:
    """把 CDP 返回的页面标签按打开顺序排列。

    CDP /json/list 的顺序是 Chrome 内部的（通常是最近激活在前），直接展示会让
    "切换标签后顺序跳变"。这里按已记录的顺序排：老标签保持原有相对位置，
    新出现的追加到末尾（脚本 window.open 弹出的新标签也排到最后），关闭的自动消失。
    顺序持久化到数据目录，manager 重启后仍保持。
    """
    known = {t.get("id"): t for t in pages if t.get("id")}
    with _STORE_LOCK:
        old = TAB_ORDER.get(sid, [])
        ordered_ids = [tid for tid in old if tid in known]
        seen = set(ordered_ids)
        # 新标签按 CDP 返回顺序追加到末尾；CDP 一般把最新的放前面，这里反转
        # 让"同时冒出多个新标签"时最新打开的落在最右。
        fresh = [t["id"] for t in pages if t.get("id") and t["id"] not in seen]
        ordered_ids.extend(reversed(fresh))
        if ordered_ids != old:
            TAB_ORDER[sid] = ordered_ids
            save_tab_order()
        return [known[tid] for tid in ordered_ids]


load_tab_order()


@app.get("/api/instance/{sid}/targets")
async def api_targets(sid: str):
    """列出实例里的页面标签，供抓屏视图选择要显示的目标（按打开顺序）。"""
    try:
        raw = await run_in_threadpool(cdp_http, sid, "/json/list")
    except HTTPException:
        raise
    except Exception as e:
        raise _map_unexpected(e, 502)
    # CDP /json/list 按最近焦点排序：首个页面即浏览器当前前台标签。
    # 标记 active 供前端 VNC 模式在「自动切:关」时跟随用户点击弹出的新标签，
    # 同时不主动激活脚本在后台打开的新页（不抢焦点）。
    valid_raw = [
        t for t in (raw if isinstance(raw, list) else [])
        # 列表元素必须是对象：CDP 正常返回对象，但代理层/被改写的响应可能出现
        # 字符串或 null，裸 t.get() 会 AttributeError → 500。
        if isinstance(t, dict) and t.get("type") == "page" and t.get("id")
    ]
    pages = [
        {
            "id": t.get("id", ""),
            "title": t.get("title", ""),
            "url": t.get("url", ""),
            "type": t.get("type", ""),
            "active": idx == 0,
        }
        for idx, t in enumerate(valid_raw)
    ]
    return {"targets": sort_targets_by_open_order(sid, pages)}


def normalize_target_url(raw: object) -> str:
    """把用户输入的 baidu.com / localhost:8080 补成 CDP 能接受的完整 URL。

    CDP 的 Page.navigate 和 /json/new 都不接受无协议的裸域名，
    直接透传会得到 Chrome 的 -32000 Cannot navigate to invalid URL。
    """
    s = str(raw or "").strip()
    if not s:
        return "about:blank"
    if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", s):  # 已有协议：http/https/about/file 等
        return s
    if s.startswith("//"):
        return "https:" + s
    if re.match(r"^localhost(:\d+)?(/|$|\?)", s, re.I):
        return "http://" + s
    return "https://" + s


@app.post("/api/instance/{sid}/targets")
async def api_new_target(sid: str, request: Request):
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")
    url = normalize_target_url(payload.get("url", "about:blank"))
    # Chrome 要求 /json/new 使用 PUT，且 URL 必须放在查询串里
    # 返回值是新标签的描述（含 id），前端据此自动切到新标签
    try:
        created = await run_in_threadpool(
            cdp_http, sid, "/json/new?" + quote(url, safe=""), "PUT"
        )
    except HTTPException:
        raise
    except Exception as e:
        raise _map_unexpected(e, 502)
    tid = ""
    if isinstance(created, dict):
        tid = str(created.get("id", "") or "")
    return {"ok": True, "id": tid}


@app.post("/api/instance/{sid}/targets/{tid}/activate")
async def api_activate_target(sid: str, tid: str):
    if not valid_target_id(tid):
        raise HTTPException(status_code=400, detail="非法的标签 ID")
    try:
        await run_in_threadpool(cdp_http, sid, "/json/activate/" + quote(tid, safe=""))
    except HTTPException:
        raise
    except Exception as e:
        raise _map_unexpected(e, 502)
    return {"ok": True}


@app.delete("/api/instance/{sid}/targets/{tid}")
async def api_close_target(sid: str, tid: str):
    if not valid_target_id(tid):
        raise HTTPException(status_code=400, detail="非法的标签 ID")

    # 关键：有头 Chrome（full 内核）关掉最后一个窗口会直接退出浏览器进程，
    # start.sh 的 `wait -n` 随即结束容器并触发重启——此时"关完再补"根本来不及，
    # 表现为补建 500、CDP 失联、抓屏 [Errno 111] Connection refused。
    # 因此改为"先建保底、再关目标"：仅当目标是最后一个页面时预先建一个
    # about:blank，保证任何时刻都至少有一个窗口，Chrome 不会退出（headless 同样安全）。
    recreated = False
    new_tid = ""
    try:
        remaining = await run_in_threadpool(cdp_http, sid, "/json/list")
        pages = [t for t in (remaining if isinstance(remaining, list) else [])
                 if isinstance(t, dict) and t.get("type") == "page" and t.get("id")]
        if len(pages) <= 1 and any(t.get("id") == tid for t in pages):
            created = await run_in_threadpool(
                cdp_http, sid, "/json/new?" + quote("about:blank", safe=""), "PUT"
            )
            if isinstance(created, dict):
                new_tid = str(created.get("id", "") or "")
            recreated = bool(new_tid)
            if recreated:
                log.info(
                    "实例 %s 关闭最后一个标签前已补建保底空白页 %s",
                    sid[:8], new_tid[:12],
                )
            else:
                log.warning("实例 %s 预建保底空白页未返回有效 id", sid[:8])
    except Exception as e:
        # 预建失败不阻断关闭主流程，继续尝试关闭；由前端兜底逻辑处理空标签。
        log.warning("实例 %s 预建保底空白页失败: %s", sid[:8], e)

    try:
        await run_in_threadpool(cdp_http, sid, "/json/close/" + quote(tid, safe=""))
    except HTTPException:
        raise
    except Exception as e:
        raise _map_unexpected(e, 502)

    return {"ok": True, "recreated": recreated, "tid": new_tid}


# ---- DevTools 窗口内嵌标签栏用的按端口 API ----
# 注入到 inspector.html 的标签栏脚本从自身 URL 解析 CDP 端口，无需在链接里
# 额外传 sid（用户直接贴 inspector.html?ws=... 时同样能用）。这三个接口
# 完全复用上面按 sid 的实现：新建含 URL 规范化、关闭含"最后一个标签先补
# 保底空白页"的防退出逻辑。远端场景加 /remote/<host> 前缀后由通用代理转发。
def _devtools_sid_by_port(port: int) -> str:
    item = instance_by_port(port)
    return str((item or {}).get("sid") or "")


@app.get("/api/devtools/{port}/tabs")
async def api_devtools_tabs(port: int):
    sid = _devtools_sid_by_port(port)
    if not sid:
        raise HTTPException(status_code=404, detail=f"端口 {port} 没有运行中的实例")
    return await api_targets(sid)


@app.post("/api/devtools/{port}/tabs")
async def api_devtools_new_tab(port: int, request: Request):
    sid = _devtools_sid_by_port(port)
    if not sid:
        raise HTTPException(status_code=404, detail=f"端口 {port} 没有运行中的实例")
    return await api_new_target(sid, request)


@app.delete("/api/devtools/{port}/tabs/{tid}")
async def api_devtools_close_tab(port: int, tid: str):
    sid = _devtools_sid_by_port(port)
    if not sid:
        raise HTTPException(status_code=404, detail=f"端口 {port} 没有运行中的实例")
    return await api_close_target(sid, tid)


# CDP 命令单一可审计边界（M-11/B-09）：/api/cdp 主端点与脚本注入通道共用同一
# 白名单。全集 = 主端点原有白名单 ∪ scripts_builtin.py 内置脚本用到的 method
# （cdp 类脚本只用 Emulation.*，已包含在内）。scripts_core 的三处直通点
# （apply_inject_script / inject_watch_loop / api_inject 内联命令）与保存校验
# 都从这里取，不再各自为政。
ALLOWED_CDP_METHODS = frozenset({
    "Page.navigate",
    "Page.reload",
    "Page.bringToFront",
    "Page.getNavigationHistory",
    "Page.navigateToHistoryEntry",
    "Page.captureScreenshot",
    "Page.printToPDF",
    "Page.getLayoutMetrics",
    "Runtime.evaluate",
    # CDP 脚本注入：新文档持久注入 / 撤销。
    "Page.addScriptToEvaluateOnNewDocument",
    "Page.removeScriptToEvaluateOnNewDocument",
    "Page.enable",
    # 元素检查器：DOM 查询 + 计算样式 + 外链 CSS 内容。
    "DOM.getDocument",
    "DOM.querySelector",
    "DOM.querySelectorAll",
    "DOM.getBoxModel",
    "DOM.getOuterHTML",
    "CSS.getComputedStyleForNode",
    "CSS.getMatchedStylesForNode",
    "CSS.getStyleSheetText",
    # 网络抓包：允许按需启用/停用并读取 CDP 缓存的 Cookie。
    "Network.enable",
    "Network.disable",
    "Network.getCookies",
    "Network.setExtraHTTPHeaders",
    "Network.setUserAgentOverride",
    # Console / 性能 / 设备模拟 / 离线限速。
    "Runtime.enable",
    "Runtime.discardConsoleEntries",
    "Log.enable",
    "Log.clear",
    "Performance.enable",
    "Performance.getMetrics",
    "Emulation.setDeviceMetricsOverride",
    "Emulation.clearDeviceMetricsOverride",
    "Emulation.setUserAgentOverride",
    "Emulation.setGeolocationOverride",
    "Emulation.clearGeolocationOverride",
    "Emulation.setTimezoneOverride",
    "Emulation.setLocaleOverride",
    "Network.emulateNetworkConditions",
})
# 允许保存/下发的 CDP 域集合（存脚本时只校验域，执行时校验精确 method）
ALLOWED_CDP_DOMAINS = frozenset(m.split(".", 1)[0] for m in ALLOWED_CDP_METHODS)


@app.post("/api/instance/{sid}/cmd")
async def api_cdp_cmd(sid: str, request: Request):
    """下发 CDP 命令，如 Page.navigate / Page.reload。"""
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")
    tid = str(payload.get("target_id", "") or "")
    method = str(payload.get("method", "") or "")
    params = payload.get("params")
    if params is None:
        params = {}
    if not tid or not method:
        raise HTTPException(status_code=400, detail="缺少 target_id 或 method")
    if not isinstance(params, dict):
        raise HTTPException(status_code=400, detail="params 必须是 JSON 对象")
    if not valid_target_id(tid):
        raise HTTPException(status_code=400, detail="非法的标签 ID")
    # 导航条的后退/前进需要读取历史栈并按 entryId 回退/前进；
    # 与 Page.navigate 一样作用在当前 target 上，不接触其他标签页。
    allowed = ALLOWED_CDP_METHODS
    if method not in allowed:
        raise HTTPException(status_code=400, detail="不支持的 CDP 命令: " + method)
    if method == "Page.navigate" and isinstance(params, dict) and "url" in params:
        params["url"] = normalize_target_url(params.get("url"))
    try:
        result = await run_in_threadpool(cdp_command, sid, tid, method, params)
    except HTTPException:
        raise
    except Exception as e:
        raise _map_unexpected(e, 502)
    return {"ok": True, "result": result}


@app.websocket("/ws/cast/{sid}/{tid}")
@ws_limited
async def ws_cast(websocket: WebSocket, sid: str, tid: str):
    """抓屏代理：把容器 CDP 的 screencast 帧转发给浏览器，并转发输入事件。

    不直接用 devtools/inspector.html 的原因：它内置 CSP 只放行 ws://127.0.0.1，
    公网访客无法连接其 WS；这里由 manager 中转，前端只需连 8000 端口。
    """
    import websocket as ws_client

    # WS 不走 HTTP 中间件，需单独校验密钥（从查询参数取，浏览器 WS 无法自定义头）。
    # 分享观看端用 share 令牌且只能看配置里列出的实例；即使伪造输入消息也只读。
    share_token = str(websocket.query_params.get("share", "") or "")
    # readonly=1 由本机远端代理转发分享流量时注入：远端自己的分享配置里没有
    # 本机的令牌，不能靠 share_allows 判定。它必须配合合法密钥才生效，
    # 否则任何人加个参数就能绕过 API_KEY 看画面。
    readonly_flag = str(websocket.query_params.get("readonly", "") or "") == "1"
    key_valid = query_key_ok(websocket.query_params)
    if readonly_flag:
        if not key_valid:
            await websocket.close(code=4401)
            return
        readonly_share = True
    else:
        readonly_share = share_allows(share_token, sid)
        if not readonly_share and not key_valid:
            await websocket.close(code=4401)
            return

    if not valid_target_id(tid):
        await websocket.accept()
        await websocket.send_json({"type": "error", "message": "非法的标签 ID"})
        await websocket.close()
        return

    # 画质档位从 WS 查询串读取，未知档位后端回落均衡，前端无需信任用户输入。
    profile = cast_quality_profile(websocket.query_params.get("quality", ""))
    # 抓屏方式：cast（startScreencast 变化推帧，静止补帧）或 snap（纯定时截图）。
    # 监控档必须走 cast：它靠 screencast + min_interval 限帧，snap 会退化为定时抓图。
    capture_mode = str(websocket.query_params.get("mode", "cast") or "").strip().lower()
    if capture_mode not in ("cast", "snap") or profile.get("min_interval"):
        capture_mode = "cast"
    snap_key = normalize_snap_interval(websocket.query_params.get("snap", ""))
    snap_interval = SNAP_INTERVALS[snap_key]
    # 旧前端/外部脚本不带 snap 参数时用 CAST_KEEPALIVE_SEC 兜底，保持旧行为；
    # 新版前端始终带档位（默认 normal 0.5s），Cast 与 Snap 都按此节奏定时抓帧。
    if not str(websocket.query_params.get("snap", "") or "").strip():
        snap_interval = CAST_KEEPALIVE_SEC
    await websocket.accept()
    upstream = None
    pump_thread = None
    stop = threading.Event()
    send_lock = threading.Lock()
    loop = asyncio.get_running_loop()

    def upstream_send(payload: dict) -> None:
        # websocket-client 的 send 不是线程安全的：帧泵与事件循环都会调用它。
        with send_lock:
            upstream.send(json.dumps(payload))

    try:
        item = get_instance(sid)
        ip = container_ip_for_sid(sid, item)
        if not ip:
            await websocket.send_json({"type": "error", "message": "容器网络未就绪"})
            await websocket.close()
            return
        # 建连是同步阻塞调用（最长 10s）：必须放线程池，否则单个不可达目标会把
        # 事件循环冻住，面板所有接口与其它 WS 一起卡死。与 cdp_devtools_ws 同口径。
        upstream = await run_in_threadpool(lambda: ws_client.create_connection(
            f"ws://{ip}:9222/devtools/page/{tid}",
            timeout=10,
            suppress_origin=True,
        ))
        upstream.settimeout(1)

        # 帧接收线程：转发 screencast 帧 / captureScreenshot 补帧给前端。
        # 两个关键修复：
        # 1) recv 空闲超时不再当断连退出 —— 页面静止（挑战页、静态页）时 CDP
        #    可能几十秒不推帧，旧实现直接 break，画面永久卡住。
        # 2) 持续补帧 —— 超过 CAST_KEEPALIVE_SEC 没有 screencast 帧，就主动
        #    captureScreenshot 推一帧，让静止页面也保持"活着"、画面不冻结。
        def pump():
            call_id = 100
            ack_id = call_id + 1
            shot_id = call_id + 2  # captureScreenshot 用递增 id，避免与 ack 混淆
            metrics_id = call_id + 3  # 查询浏览器真实视口尺寸，供前端换算点击坐标
            pending_shots = set()  # 已发出、尚未收到响应的截图 id（首帧 + 多次补帧可能重叠）
            shot_times = {}        # 截图 id -> 发出时刻（monotonic），用于检测上游僵死
            main_frame = {}  # 记住主 frame id，用于过滤 iframe 的导航事件
            q = profile["quality"]
            # 画质档会把画面缩小（如 960×540），但 CDP 输入坐标用的是浏览器真实
            # 视口（如 1920×1080）。前端必须知道视口尺寸才能把点击坐标按比例回算，
            # 否则「键盘能输入、鼠标点不中」。screencast metadata 会在窗口变化时更新。
            viewport_w = 0
            viewport_h = 0
            upstream_send({"id": call_id, "method": "Page.enable", "params": {}})
            upstream_send({"id": metrics_id, "method": "Page.getLayoutMetrics", "params": {}})
            if capture_mode == "cast":
                upstream_send({
                    "id": ack_id,
                    "method": "Page.startScreencast",
                    "params": {
                        "format": "jpeg",
                        "quality": q,
                        "everyNthFrame": profile["every_nth"],
                        "maxWidth": profile["max_width"],
                        "maxHeight": profile["max_height"],
                    },
                })

            def request_shot() -> bool:
                nonlocal shot_id
                # 上一次补帧还没回来就不再堆请求：页面卡死时截图可能长时间无响应，
                # 无限累积 pending_shots 和 CDP 请求会拖慢通道，最多留 2 个在途。
                if len(pending_shots) >= 2:
                    return False
                shot_id += 1
                pending_shots.add(shot_id)
                shot_times[shot_id] = time.monotonic()
                try:
                    upstream_send({
                        "id": shot_id,
                        "method": "Page.captureScreenshot",
                        "params": {
                            "format": "jpeg", "quality": q,
                            "fromSurface": True,
                            "captureBeyondViewport": False,
                        },
                    })
                    return True
                except Exception:
                    pending_shots.discard(shot_id)
                    shot_times.pop(shot_id, None)
                    return False

            # 首帧兜底：两种模式都先主动抓一帧，避免等 screencast 推帧的空窗。
            request_shot()
            last_frame = time.monotonic()
            last_sent = 0.0  # 监控档限帧：距离上次转发不足 min_interval 的帧直接丢弃
            min_interval = float(profile.get("min_interval", 0) or 0)
            # 定时保底心跳靠 recv 超时唤醒检查；超时必须短于抓帧间隔才能准时
            # 发下一帧（0.2s 档才不会卡成 1s 一帧）。两种模式统一处理。
            upstream.settimeout(max(0.05, min(snap_interval, 0.25)))
            while not stop.is_set():
                now = time.monotonic()
                # 在途截图僵死检测（R29）：传输层还活着但截图命令持续无响应时，
                # 名额被占满、画面永远冻结且会话不结束——超时后主动收尾。
                if pending_shots and max(now - shot_times.get(i, now) for i in pending_shots) > 15.0:
                    break
                # 两模式共用定时节奏：Cast 变化推帧走 screencast（更快），
                # 同时按此间隔兜底抓帧，静止页最长滞后 = snap_interval。
                if now - last_frame >= snap_interval:
                    # 只有真的发出截图请求才重置计时；在途满时不重置，
                    # 这样一旦有响应腾出名额会立刻再补，不会卡住不补帧。
                    if request_shot():
                        last_frame = now
                try:
                    raw = upstream.recv()
                except ws_client.WebSocketTimeoutException:
                    # 空闲超时 ≠ 断连：没有新帧，继续等，绝不退出帧泵。
                    continue
                except Exception:
                    break
                if not raw:
                    break
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue
                # 顶层必须是对象：CDP 协议只会推送 JSON 对象，但上游被替换/代理
                # 注入时可能出现数组或标量——后面 msg.get(...) 会抛 AttributeError
                # 打死整个帧泵线程，画面从此永久卡住且前端无任何报错。
                if not isinstance(msg, dict):
                    continue
                data = ""
                method = msg.get("method", "")
                if method == "Page.screencastFrame":
                    params = msg.get("params", {})
                    try:
                        upstream_send({
                            "id": ack_id,
                            "method": "Page.screencastFrameAck",
                            "params": {"sessionId": params.get("sessionId", "")},
                        })
                    except Exception:
                        pass
                    data = params.get("data", "")
                    # metadata 带 deviceWidth/deviceHeight，窗口缩放后会变化，
                    # 用它覆盖初次查询值，保证 click 坐标始终对应当前视口。
                    metadata = params.get("metadata") or {}
                    try:
                        dw = int(metadata.get("deviceWidth") or 0)
                        dh = int(metadata.get("deviceHeight") or 0)
                        if dw > 0 and dh > 0:
                            viewport_w, viewport_h = dw, dh
                    except Exception:
                        pass
                    last_frame = time.monotonic()  # 收到实帧，重置补帧计时
                elif msg.get("id") == metrics_id and isinstance(msg.get("result"), dict):
                    # 初次视口尺寸：cssLayoutViewport 是 CSS 像素，正好是
                    # Input.dispatchMouseEvent 使用的坐标系；Snap 模式没有
                    # screencast metadata，只能靠这里拿到尺寸。
                    lay = msg["result"].get("cssLayoutViewport") or {}
                    vis = msg["result"].get("cssVisualViewport") or {}
                    try:
                        viewport_w = int(lay.get("clientWidth") or vis.get("clientWidth") or 0)
                        viewport_h = int(lay.get("clientHeight") or vis.get("clientHeight") or 0)
                    except Exception:
                        pass
                elif msg.get("id") in pending_shots and isinstance(msg.get("result"), dict):
                    # captureScreenshot 响应：{id, result:{data}}；Snap 的每一帧、
                    # Cast 的首帧/保底帧都走这里。收到实帧即重置保底计时，
                    # screencast 帧与截图帧统一对待，避免截图在途时重复发请求。
                    pending_shots.discard(msg["id"])
                    shot_times.pop(msg["id"], None)
                    data = msg["result"].get("data", "")
                    last_frame = time.monotonic()

                # 导航事件实时推给前端更新地址栏：网页自动化跳转很快，靠 HTTP
                # 轮询标签列表会滞后数秒，CDP 的 frameNavigated/站内跳转事件是
                # 实时的，抓屏 WS 已经 attach 到该 target，顺手转发即可。
                nav_url = navigation_url_from_cdp(msg, main_frame)
                if nav_url:
                    try:
                        asyncio.run_coroutine_threadsafe(
                            websocket.send_json({"type": "url", "url": nav_url}),
                            loop,
                        ).result(timeout=2)
                    except Exception:
                        break

                if data:
                    # 监控档限帧：CDP 帧照常 ack（不能停流），但转发给前端的
                    # 频率压到约 1 帧/秒，多画面监控才不会拖垮带宽与 CPU。
                    if min_interval:
                        now_send = time.monotonic()
                        if now_send - last_sent < min_interval:
                            data = ""
                        else:
                            last_sent = now_send
                if data:
                    try:
                        asyncio.run_coroutine_threadsafe(
                            websocket.send_json({
                                "type": "frame", "data": data,
                                "vw": viewport_w, "vh": viewport_h,
                            }),
                            loop,
                        ).result(timeout=2)
                    except Exception:
                        break

        pump_thread = ws_pump_start(pump, "cast-pump")

        # 前端 -> CDP：输入事件 / viewport / 停止
        while True:
            try:
                data = await websocket.receive_json()
            except WebSocketDisconnect:
                break
            except Exception:
                break
            # R4-04：receive_json 对合法 JSON 非对象（数组/字符串/数字）不抛异常，
            # 直接返回非 dict；此时 .get() 会抛 AttributeError 冒泡中断整个抓屏会话。
            # 丢弃畸形帧并继续，与非法 JSON 的容错语义一致。
            if not isinstance(data, dict):
                continue
            kind = data.get("type")
            # 分享通道只读：丢弃输入与视口操控，观看端无法反向控制浏览器。
            if readonly_share and kind in ("input", "viewport"):
                continue
            if kind == "input":
                method = data.get("method", "")
                if method in (
                    "Input.dispatchMouseEvent",
                    "Input.dispatchKeyEvent",
                    "Input.insertText",
                    "Input.dispatchWheelEvent",
                ):
                    try:
                        upstream_send({
                            "id": 200, "method": method, "params": data.get("params", {})
                        })
                    except Exception:
                        break
            elif kind == "viewport":
                try:
                    upstream_send({
                        "id": 201,
                        "method": "Emulation.setDeviceMetricsOverride",
                        "params": {
                            "width": int(data.get("width", 1280)),
                            "height": int(data.get("height", 720)),
                            "deviceScaleFactor": 1,
                            "mobile": False,
                        },
                    })
                except Exception:
                    break
    except Exception as e:
        try:
            await websocket.send_json({"type": "error", "message": str(e)[:200]})
        except Exception:
            pass
    finally:
        if upstream is not None:
            if capture_mode == "cast":
                try:
                    upstream_send({"id": 999, "method": "Page.stopScreencast", "params": {}})
                except Exception:
                    pass
        # 先 stop + close 上游（让泵的 recv 立即返回），再限时 join 泵线程。
        await ws_pump_cleanup(stop, pump_thread, upstream)
        try:
            await websocket.close()
        except Exception:
            pass


# ---------- 同源 CDP 代理：让 /<port>/... 等价于直连浏览器 CDP 端口 ----------
# 背景：反向代理通常只把 443 转给 manager，浏览器 CDP 端口发布在主机上却无法
# 通过域名访问；且 Chrome 校验 Host，用域名直连 CDP 会被拒。这里由 manager
# 按路径里的端口找到实例，从容器内网访问真实 CDP，并把响应里的 WS 地址改写
# 成同源地址。这样 Playwright/Puppeteer 等客户端用 https://域名/<port> 即可连接。

def rewrite_cdp_ws_urls(text: str, request: Request, port: int, prefix: str = "") -> str:
    """把 CDP JSON 里的 ws://127.0.0.1:9223/devtools/... 改成同源 wss 地址。

    prefix 用于远端聚合：改写为 /remote/<host_id>/<port>/devtools/...，
    否则远端返回的 WS 地址会指向用户浏览器不可达的远端主机。
    """
    base = external_base(request)
    ws_base = "wss://" + base.split("://", 1)[-1] if base.startswith("https://") else "ws://" + base.split("://", 1)[-1]

    def repl(m):
        # JSON 允许把斜杠写成 \/：路径部分先还原再拼到同源代理地址上。
        path = m.group(2).replace("\\/", "/")
        return '"' + m.group(1) + '":"' + ws_base + prefix + "/" + str(port) + path + '"'

    # 兼容两种写法：普通 "ws://.../devtools/..." 与转义斜杠 "ws:\/\/...\/devtools\/..."
    pattern = re.compile(
        r'"(webSocketDebuggerUrl|wss?Url|wsUrl)"\s*:\s*"ws(?:s)?:'
        r'(?:\\?/){2}[^"]*?(/devtools/[^"]*|(?:\\/devtools(?:\\/)[^"]*))"'
    )
    return pattern.sub(repl, text)


# ---------- 远端主机通用代理（HTTP + WS） ----------
# 浏览器只与本机面板通信；/remote/<host_id>/<原路径> 由本机转发到远端 manager。
# 远端密钥放在服务端配置里，绝不出现在页面或 URL 中。

# R26：代理转发请求体的内存上限（默认 32MB，可用环境变量调整）。
_REMOTE_PROXY_BODY_MAX = int(os.environ.get("REMOTE_PROXY_BODY_MAX", str(32 * 1024 * 1024)))


@app.api_route(
    "/remote/{host_id}/{rest:path}",
    methods=["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"],
)
async def remote_http_proxy(host_id: str, rest: str, request: Request):
    host = get_remote(host_id)
    if not host:
        raise HTTPException(status_code=404, detail=f"未知主机: {host_id}")
    # R26：保留原始路径编码（%2F、%3F 等不解码），避免路径里编码的 ?/#
    # 被解码后破坏 URL 结构；查询串单独过滤本机凭据后再拼接。
    raw_path = request.scope.get("raw_path") or b""
    if isinstance(raw_path, bytes):
        raw_path = raw_path.decode("utf-8", "replace")
    prefix = f"/remote/{host_id}/"
    path = raw_path[len(prefix):] if raw_path.startswith(prefix) else rest
    if request.url.query:
        # 本机鉴权用的 ticket/key 只在本机中间件消费，绝不转发给远端主机
        # （远端用服务端配置的 X-API-Key 鉴权），避免本机凭据泄漏。
        from urllib.parse import parse_qsl
        safe_qs = [(k, v) for k, v in parse_qsl(request.url.query, keep_blank_values=True)
                   if k.lower() not in ("key", "ticket")]
        if safe_qs:
            path += "?" + urlencode(safe_qs)
    # R26：请求体读入内存前设上限，超限直接 413，防止大包撑爆内存。
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > _REMOTE_PROXY_BODY_MAX:
            raise HTTPException(
                status_code=413,
                detail="请求体超过代理上限（%d MB）" % (_REMOTE_PROXY_BODY_MAX // (1024 * 1024)),
            )

    def do():
        import urllib.error

        url = host["base"] + "/" + path
        headers = {}
        if host.get("key"):
            headers["X-API-Key"] = host["key"]
        if request.headers.get("content-type"):
            headers["Content-Type"] = request.headers["content-type"]
        # 清单 29：高危操作的二次审批头随代理转发给远端（仅白名单这两个头），
        # 远端 manager 自己校验审批码；不转发其它头，避免把本机凭据泄漏给远端。
        for _ah in ("x-approval-id", "x-approval-code"):
            if request.headers.get(_ah):
                headers[_ah] = request.headers[_ah]
        try:
            # _remote_open：重定向手动跟随并逐跳过 SSRF 校验（M-10），
            # 响应体走 _read_bounded 强制大小上限（M-36，超限抛 ResponseBodyTooLarge）
            return _remote_open(url, headers=headers, data=body if body else None,
                                method=request.method, timeout=30)
        except urllib.error.HTTPError as e:
            # 远端错误状态原样透传（404/401 等带体），错误体同样限读
            return e.code, _read_bounded(e, limit=1024 * 1024), e.headers.get("Content-Type", "")

    try:
        status, raw, ctype = await run_in_threadpool(do)
    except ResponseBodyTooLarge as e:
        raise HTTPException(status_code=413, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"远端主机 {host_id} 请求失败: {e}")

    # 远端 DevTools 的 network.js 同样注入中文「复制为 Python」菜单项。
    # 远端 manager 若已带注入则幂等跳过；未带则由这里补齐。
    if raw and rest.endswith("/devtools/panels/network/network.js"):
        text = raw.decode("utf-8", "replace")
        injected = inject_devtools_python_menu(text)
        if injected != text:
            raw = injected.encode("utf-8")
            ctype = "application/javascript; charset=utf-8"

    # 远端 DevTools 主文档同样注入顶部标签栏（幂等）。远端 manager 若是新版
    # 已自带则跳过；老版本则在此补齐，保证多主机场景下标签栏一致可用。
    if raw and rest.endswith("/devtools/inspector.html"):
        text = raw.decode("utf-8", "replace")
        injected = relax_devtools_csp(text)
        # 语言覆盖（同本地实例）：按 cdmp_lang 写 navigator.language 与
        # localStorage['language']（DevTools 以设置值为准，详见 devtools_core 注释）。
        injected = inject_devtools_lang(injected)
        # 标头页长值横向滚动（同本地实例）。
        injected = inject_devtools_headers_scroll(injected)
        # WS 状态上报，供父页面自动重连（同本地实例）。
        injected = inject_devtools_ws_watch(injected)
        bare = (parse_qs(urlsplit(str(request.url)).query).get("cdmp_bare") or [""])[0] == "1"
        if not bare:
            injected = inject_devtools_tabbar(injected)
        if injected != text:
            raw = injected.encode("utf-8")
            ctype = "text/html; charset=utf-8"

    # CDP JSON 里的 WS 地址需要二次改写到本机代理路径。
    first = rest.split("/", 1)[0]
    if first.isdigit() and rest.startswith(first + "/json/") and raw:
        try:
            json.loads(raw.decode("utf-8", "replace"))
            raw = rewrite_cdp_ws_urls(
                raw.decode("utf-8", "replace"), request, int(first),
                prefix="/remote/" + host_id,
            ).encode("utf-8")
        except Exception:
            pass
    return Response(content=raw, status_code=status, media_type=ctype or None)


@app.websocket("/remote/{host_id}/{rest:path}")
@ws_limited
async def remote_ws_proxy(websocket: WebSocket, host_id: str, rest: str):
    import websocket as ws_client

    share_token = str(websocket.query_params.get("share", "") or "")
    is_share = share_active(share_token)
    key_valid = query_key_ok(websocket.query_params)
    if not is_share and not key_valid:
        await websocket.close(code=4401)
        return
    if is_share and not key_valid:
        # 分享令牌只能打开「抓屏」这一条只读通道，且 sid 必须在该分享的清单里。
        # 旧实现只校验令牌本身：一个「只看 s1」的只读链接可以拿它去连
        # /remote/<host>/9222/devtools/browser（browser 级 CDP，可 Runtime.evaluate
        # 任意执行 JS），或清单外 sid 的抓屏——只读观看直接升级成完全控制。
        shared = re.match(r"^ws/cast/([^/]+)/([^/]+)$", rest)
        if not shared or not share_allows(share_token, shared.group(1)):
            await websocket.close(code=4401)
            return
    host = get_remote(host_id)
    if not host:
        await websocket.accept()
        await websocket.send_json({"error": f"未知主机: {host_id}"})
        await websocket.close()
        return

    # 本机 key 与分享令牌都不原样转发：远端 manager 的分享配置里没有本机令牌。
    # 远端 WS 端点（/ws/cast、/{port}/devtools、/{port}/websockify）不走 HTTP
    # 中间件，只从 query 的 key 取密钥、不读 X-API-Key 头。服务端配置的 host key
    # 必须放进 query，否则远端设了 API_KEY 时一律 4401。服务端到服务端，浏览器看不到。
    query_items = [
        (k, v) for k, v in websocket.query_params.multi_items()
        if k not in ("key", "share", "readonly")
    ]
    if host.get("key"):
        query_items.append(("key", host["key"]))
    # 分享流量改传 readonly=1 让上游强制只读（上游 readonly 必须有合法 key）。
    if is_share:
        query_items.append(("readonly", "1"))
    query = urlencode(query_items)
    parsed = urlsplit(host["base"])
    scheme = "wss" if parsed.scheme == "https" else "ws"
    url = f"{scheme}://{parsed.netloc}/{rest}" + ("?" + query if query else "")
    # 头也保留：兼容未来改为读头部的上游，且与 HTTP 代理行为一致。
    headers = []
    if host.get("key"):
        headers.append(f"X-API-Key: {host['key']}")

    # 透传浏览器请求的子协议（noVNC 的 binary）：R26 改为先与上游握手，
    # 用上游实际协商的结果回显浏览器——旧实现握手前就按候选第一个确认，
    # 上游拒绝该协议时浏览器与上游各说各话，VNC 卡在 Connecting。
    requested = ws_requested_subprotocols(websocket.headers)
    upstream = None
    pump_thread = None
    stop = threading.Event()
    loop = asyncio.get_running_loop()
    # R26：上游接收线程退出时置位，主循环据此断开，避免上游已死、
    # 浏览器静默时会话永不关闭。
    upstream_dead = loop.create_future()

    def pump():
        try:
            while not stop.is_set():
                try:
                    raw = upstream.recv()
                except Exception as e:
                    # 远端 DevTools / VNC 都可能长时间静默；读超时不能当断连。
                    if ws_is_idle_timeout(e):
                        continue
                    break
                if raw is None:
                    continue
                try:
                    coro = (
                        websocket.send_bytes(raw) if isinstance(raw, (bytes, bytearray))
                        else websocket.send_text(raw)
                    )
                    asyncio.run_coroutine_threadsafe(coro, loop).result(timeout=3)
                except Exception:
                    break
        finally:
            if not upstream_dead.done():
                loop.call_soon_threadsafe(upstream_dead.set_result, True)

    try:
        upstream_opts = dict(timeout=10, header=headers, suppress_origin=True)
        if requested:
            # 把完整候选列表交给上游协商，而不是替上游挑第一个。
            upstream_opts["subprotocols"] = list(requested)
        # 同步阻塞建连（最长 10s）放线程池，避免冻结事件循环。
        upstream = await run_in_threadpool(
            lambda: ws_client.create_connection(url, **upstream_opts))
        upstream.settimeout(1)
        negotiated = getattr(upstream, "subprotocol", None) or None
        await websocket.accept(subprotocol=negotiated)
        pump_thread = ws_pump_start(pump, "remote-ws-pump")
        dead_task = asyncio.ensure_future(upstream_dead)
        recv_task = None
        try:
            while True:
                recv_task = asyncio.ensure_future(websocket.receive())
                done, pending = await asyncio.wait(
                    {recv_task, dead_task}, return_when=asyncio.FIRST_COMPLETED)
                if recv_task in pending:
                    # 上游已断：取消挂起的 receive 并结束会话。
                    recv_task.cancel()
                    break
                try:
                    msg = recv_task.result()
                except Exception:
                    break
                if msg.get("type") == "websocket.disconnect":
                    break
                payload = msg.get("bytes") if msg.get("bytes") is not None else msg.get("text")
                if payload is None:
                    continue
                # 与 noVNC 代理同理：二进制帧必须显式 BINARY opcode，否则上游按
                # 文本帧拒绝。CDP 的 JSON 命令是文本帧，保持默认 TEXT 即可。
                try:
                    if isinstance(payload, (bytes, bytearray)):
                        await run_in_threadpool(
                            upstream.send, payload, ws_client.ABNF.OPCODE_BINARY
                        )
                    else:
                        await run_in_threadpool(upstream.send, payload)
                except Exception:
                    break
        finally:
            if not dead_task.done():
                dead_task.cancel()
            if recv_task is not None and not recv_task.done():
                recv_task.cancel()
    except Exception as e:
        try:
            await websocket.accept()
            await websocket.send_json({"error": str(e)[:200]})
        except Exception:
            pass
    finally:
        await ws_pump_cleanup(stop, pump_thread, upstream)
        try:
            await websocket.close()
        except Exception:
            pass


@app.api_route("/{port:int}/json/{rest:path}", methods=["GET", "PUT", "POST", "DELETE"])
async def cdp_json_proxy(port: int, rest: str, request: Request):
    """CDP HTTP 端点同源代理：/9222/json/version -> 容器 CDP /json/version。"""
    item = instance_by_port(port)
    if not item:
        raise HTTPException(status_code=404, detail=f"端口 {port} 没有运行中的实例")
    ip = container_ip_for_sid(item.get("sid") or "", item)
    if not ip:
        raise HTTPException(status_code=502, detail="容器网络未就绪")

    path = "/json/" + rest
    if request.url.query:
        path += "?" + request.url.query
    body = await request.body()

    def do():
        import urllib.request
        req = urllib.request.Request(
            f"http://{ip}:9222{path}",
            data=body if body else None,
            method=request.method,
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            # 响应体大小上限（M-36）：CDP JSON 一般很小，超限视为异常
            return _read_bounded(resp).decode("utf-8", "replace")

    try:
        raw = await run_in_threadpool(do)
    except ResponseBodyTooLarge as e:
        raise HTTPException(status_code=413, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"CDP 请求失败: {e}")

    try:
        json.loads(raw)
        raw = rewrite_cdp_ws_urls(raw, request, port)
    except Exception:
        pass
    return Response(content=raw, media_type="application/json; charset=utf-8")


# DevTools 注入逻辑已拆到 app/devtools_core.py（纯字符串处理，命名空间不变）
if __package__:  # app.main 使用包内副本，顶层 main 使用顶层副本
    from .devtools_core import *  # noqa: F401,F403
    from .devtools_core import (
        _dt_event_cache, _dt_event_lock, _dt_event_key, _dt_event_put,
        _dt_event_replay, _dt_event_clear, _dt_event_is_replayable,
        _dt_body_cache, _dt_body_lock, _dt_body_put, _dt_body_get, _dt_body_clear,
        _dt_asset_cache, _dt_asset_lock, _dt_asset_key, _dt_asset_get,
        _dt_asset_put, _dt_asset_etag, _dt_prepare, _dt_fetch, _dt_discover,
        _dt_prewarm, _IMPORT_RE,
    )
    from . import devtools_core as _dt_core
else:
    from devtools_core import *  # noqa: F401,F403
    from devtools_core import (
        _dt_event_cache, _dt_event_lock, _dt_event_key, _dt_event_put,
        _dt_event_replay, _dt_event_clear, _dt_event_is_replayable,
        _dt_body_cache, _dt_body_lock, _dt_body_put, _dt_body_get, _dt_body_clear,
        _dt_asset_cache, _dt_asset_lock, _dt_asset_key, _dt_asset_get,
        _dt_asset_put, _dt_asset_etag, _dt_prepare, _dt_fetch, _dt_discover,
        _dt_prewarm, _IMPORT_RE,
    )
    import devtools_core as _dt_core
_dt_core.log = log
bind_core_deps("devtools_core", sys.modules[__name__])


# 事件/body 缓存与 WS watch 注入已拆到 devtools_core.py
# 静态资源缓存已拆到 devtools_core.py
@app.api_route("/{port:int}/devtools/{rest:path}", methods=["GET", "HEAD"])
async def cdp_devtools_http(port: int, rest: str, request: Request):
    """DevTools frontend 静态资源同源代理：/<port>/devtools/inspector.html。

    浏览器自带的 inspector.html 与内核版本天然匹配，无需额外打包前端资源。
    这里从容器内网拉取资源，并对 HTML 改写 CSP 以允许 manager 同源 WS 连接。
    WS 本身由下方同名 websocket 路由透传。
    """
    item = instance_by_port(port)
    if not item:
        raise HTTPException(status_code=404, detail=f"端口 {port} 没有运行中的实例")
    ip = container_ip_for_sid(item.get("sid") or "", item)
    if not ip:
        raise HTTPException(status_code=502, detail="容器网络未就绪")

    from urllib.parse import parse_qs, urlsplit

    qs = parse_qs(urlsplit(str(request.url)).query)
    bare = (qs.get("cdmp_bare") or [""])[0] == "1"
    cid = item.get("container_id") or ""
    # 用扩展名判定 HTML：旧实现是 `"html" in rest`，于是名字里含 html 的模块
    # （如 ui/legacy/HTMLTitleElement.js）会被当成 HTML 下发 —— media_type 变
    # text/html、缓存变体也按 HTML 记，浏览器对 ES module 做严格 MIME 校验会
    # 直接拒绝执行（面板白屏），且与预热侧按 Content-Type 记的变体不一致，
    # 每次都回源。HTML 只认 .html/.htm 后缀。
    is_html = rest.lower().endswith((".html", ".htm"))

    # 直接贴 inspector.html?ws=... 打开时目标标签可能在后台冻结，需后端兜底激活。
    # 这是副作用，必须每次执行（不能随 HTML 缓存跳过），因此在查缓存前做；失败静默。
    if rest == "inspector.html":
        try:
            ws_val = (qs.get("ws") or [""])[0]
            m = re.search(r"/devtools/page/([0-9A-Fa-f]{32})", ws_val)
            if m and item.get("sid"):
                await run_in_threadpool(
                    cdp_http, item["sid"], "/json/activate/" + m.group(1)
                )
        except Exception:
            pass

    # 变体：HTML 的注入字节随 cdmp_bare 变化（cdmp_lang 由前端脚本读 URL，不改字节）；
    # 静态资源注入固定，variant=()。预热已按 bare=True 填好同屏页所需 HTML。
    variant = (bare,) if is_html else ()
    cached = _dt_asset_get(port, cid, rest, variant)

    if cached is None:
        # 未命中：回源 + 注入 + 预压缩全部在工作线程完成，不阻塞事件循环。
        path = "/devtools/" + rest

        def do():
            import urllib.request

            req = urllib.request.Request(f"http://{ip}:9222{path}", method="GET")
            with urllib.request.urlopen(req, timeout=10) as resp:
                # 响应体大小上限（M-36）：DevTools 资产最大也就几 MB
                return _read_bounded(resp), resp.headers.get("Content-Type", "application/octet-stream")

        try:
            raw, ctype = await run_in_threadpool(do)
        except ResponseBodyTooLarge as e:
            raise HTTPException(status_code=413, detail=str(e))
        except Exception as e:
            raise HTTPException(status_code=502, detail=f"DevTools 资源请求失败: {e}")
        entry = await run_in_threadpool(_dt_prepare, raw, ctype, rest, bare)
        _dt_asset_put(port, cid, rest, variant, entry)
        cached = entry

    final, gz, ctype, etag = cached

    if is_html:
        # HTML 保留 no-store：ws= 参数逐标签不同，且 activate 副作用需每次触达后端；
        # 但字节来自内存缓存（零回源、零注入 CPU），7KB 传输可忽略。
        return Response(content=final, media_type="text/html; charset=utf-8",
                        headers={"Cache-Control": "no-store"})

    # 协商缓存：ETag 基于注入后的最终字节。
    if etag and request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={
            "ETag": etag, "Cache-Control": "public, max-age=86400, immutable"})

    resp_headers = {"ETag": etag, "Cache-Control": "public, max-age=86400, immutable",
                    "Vary": "Accept-Encoding"}
    accept = request.headers.get("accept-encoding", "").lower()
    # 命中路径零 CPU：gz 是预热/首次回源时预压缩好的，这里只做字节选择。
    body = gz if (gz and "gzip" in accept) else final
    if gz and "gzip" in accept:
        resp_headers["Content-Encoding"] = "gzip"
    return Response(content=body, media_type=ctype, headers=resp_headers)


@app.websocket("/{port:int}/devtools/{rest:path}")
@ws_limited
async def cdp_devtools_ws(websocket: WebSocket, port: int, rest: str):
    """CDP WebSocket 通用透传：browser 级与 page 级都支持，供自动化客户端连接。"""
    import websocket as ws_client

    if not query_key_ok(websocket.query_params):
        await websocket.close(code=4401)
        return

    item = instance_by_port(port)
    if not item:
        await websocket.close(code=4404, reason=f"端口 {port} 没有运行中的实例")
        return
    ip = container_ip_for_sid(item.get("sid") or "", item)
    if not ip:
        await websocket.close(code=503, reason="容器网络未就绪")
        return

    # 先把上游 CDP 连接建好再 accept 浏览器：目标标签已关闭时上游会握手失败，
    # 若先 accept 再报错，DevTools frontend 会误报「Debugging connection was
    # closed」并让用户检查 --remote-allow-origins（实际是 No such target id）。
    # accept 与建连放在同一个 try 里（R2-07）：上游握手最长 10s，期间客户端
    # 断连会让 accept 抛错——此前这条路径跳过收尾、upstream 不显式 close。
    upstream = None
    try:
        upstream = await run_in_threadpool(lambda: ws_client.create_connection(
            f"ws://{ip}:9222/devtools/{rest}", timeout=10, suppress_origin=True
        ))
        await websocket.accept()
    except Exception as e:
        if upstream is not None:
            try:
                upstream.close()  # accept 失败/建连失败都要关掉已建立的连接
            except Exception:
                pass
        audit("inspect.devtools_failed", item.get("sid", ""), detail=("upstream=" + rest + " err=" + str(e)[:160]))
        try:
            await websocket.close(code=4404, reason=("目标不可达: " + str(e)[:120]))
        except Exception:
            pass
        return
    stop = threading.Event()
    loop = asyncio.get_running_loop()
    # rest 形如 "page/<tid>" 或 "browser"；page 级才做事件回放缓存。
    m_tid = re.search(r"(?:^|/)page/([0-9a-fA-F]{32})", rest)
    tid = m_tid.group(1) if m_tid else ""
    event_key = _dt_event_key(port, tid) if (DT_EVENT_REPLAY_ENABLED and tid) else None
    # 连接建立瞬间抓快照：此刻缓存里只有「上次连接的历史」，不会混入本次
    # 新连上后 pump 刚收到的实时事件，避免补发与实时流重复。
    replay_snapshot = _dt_event_replay(event_key) if event_key is not None else []
    replayed = [False]  # 本次连接是否已补发缓存，避免重复
    heartbeat_task = None
    pump_thread = None
    # getResponseBody 命令 id → requestId。pump 收到对应响应时缓存 body；
    # 重连后前端再取同一 requestId 时由代理直接回填，绕过已释放的上游 body。
    body_key = _dt_event_key(port, tid) if (DT_BODY_CACHE_ENABLED and tid) else None
    pending_body_ids = {}   # cmd id -> requestId
    pending_lock = threading.Lock()
    # 补发事件后的一小段窗口内，前端会批量取历史请求 body；此时优先用缓存回填。
    # 窗口外（正常浏览）仍走上游，保证拿到的是实时数据。
    body_replay_until = [0.0]
    # 上游死亡唤醒（R29）：目标标签关闭后 pump 断开，前端可能只订阅事件不再发
    # 命令，主循环必须被唤醒才能进入清理并释放 ws_limited 名额。
    downstream_gone = asyncio.Event()

    def pump():
        try:
            while not stop.is_set():
                try:
                    raw = upstream.recv()
                except Exception as e:
                    # 关键：DevTools 空闲时 CDP 长时间无消息，websocket-client
                    # 会在 recv 超时后抛异常。旧实现直接 break 并关闭上游，
                    # 前端遂弹「Debugging connection was closed」。
                    if ws_is_idle_timeout(e):
                        continue
                    break
                if raw is None or raw == "":
                    # websocket-client 收到 Close 帧时 recv() 返回 ""（不是 None）：
                    # 转发会变成一条不存在的空文本消息（CDP 客户端解析 JSON 会报
                    # 错）；上游已关，直接退出。
                    break
                # 边收边缓存可回放事件（在转发给前端之前），供重连/切标签后恢复数据。
                if event_key is not None and isinstance(raw, str) and _dt_event_is_replayable(raw):
                    _dt_event_put(event_key, raw)
                # 缓存 getResponseBody 的响应结果，供重连后回填。
                if body_key is not None and isinstance(raw, str):
                    try:
                        resp_msg = json.loads(raw)
                        if isinstance(resp_msg, dict) and "id" in resp_msg and "result" in resp_msg:
                            with pending_lock:
                                req_id = pending_body_ids.pop(resp_msg["id"], None)
                            if req_id:
                                _dt_body_put(body_key, req_id, resp_msg["result"])
                    except Exception:
                        pass
                try:
                    # CDP 几乎全是文本帧（JSON），但截图/二进制响应按协议可能以
                    # 二进制帧送达；按类型转发避免 send_text 收到 bytes 抛错断连。
                    if isinstance(raw, (bytes, bytearray)):
                        coro = websocket.send_bytes(bytes(raw))
                    else:
                        coro = websocket.send_text(raw)
                    asyncio.run_coroutine_threadsafe(coro, loop).result(timeout=3)
                except Exception:
                    break
        finally:
            loop.call_soon_threadsafe(downstream_gone.set)

    async def heartbeat():
        """定期发 WebSocket ping 帧，维持链路活跃，减少被中间层空闲超时掐断。

        注意：浏览器冻结标签页时 JS 层不再收发，ping 对「浏览器主动冻结」无效，
        只对「反代/网络层空闲超时」有效。真正的兜底在前端回前台自动重连。
        """
        while not stop.is_set():
            try:
                await asyncio.sleep(DT_WS_HEARTBEAT_INTERVAL)
                # starlette 的 send() 只放行 websocket.send/close，ping 必须走
                # 底层 _send（ASGI 扩展，uvicorn 支持发 ping 帧）。不支持时
                # 抛异常由下方吞掉，心跳静默失效，不影响主转发。
                await websocket._send({"type": "websocket.ping"})
            except Exception:
                break

    async def replay_cached():
        """前端 enable 后延迟补发缓存事件，让 Network/Console 列表重建。"""
        try:
            await asyncio.sleep(0.4)  # 等前端 SDK 注册完事件监听
            if event_key is None or replayed[0] or stop.is_set():
                return
            events = replay_snapshot
            if not events:
                return
            for raw in events:
                if stop.is_set():
                    break
                await websocket.send_text(raw)
            replayed[0] = True
            # 开启短暂回填窗口：前端此刻会批量点开历史请求取 body。
            body_replay_until[0] = time.monotonic() + 3.0
            audit("devtools.replay", "", detail=("tid=" + tid + " events=" + str(len(events))))
        except Exception:
            pass

    # 回放任务的强引用集合：create_task 只用局部变量接住，任务跑完前若被 GC
    # 回收，Network/Console 列表会静默补不出来（前端看起来像「抓包丢了」）。
    replay_tasks: set = set()

    try:
        # 上游已在 accept 前建好；这里只调整读超时并启动转发。
        # 1 秒短超时便于及时响应停止信号，超时由 pump 放行，不当作断连。
        upstream.settimeout(1)
        pump_thread = ws_pump_start(pump, "devtools-pump")
        if DT_WS_HEARTBEAT_ENABLED:
            heartbeat_task = asyncio.create_task(heartbeat())
        while not downstream_gone.is_set():
            recv_task = asyncio.ensure_future(websocket.receive())
            gone_task = asyncio.ensure_future(downstream_gone.wait())
            done, pending = await asyncio.wait(
                {recv_task, gone_task}, return_when=asyncio.FIRST_COMPLETED)
            for t in pending:
                t.cancel()
            if pending:
                await asyncio.wait(pending)
            if gone_task in done:
                break
            try:
                msg = recv_task.result()
            except Exception:
                break
            if msg.get("type") == "websocket.disconnect":
                break
            data = msg.get("bytes") if msg.get("bytes") is not None else msg.get("text")
            if data is None:
                continue
            # 前端发出 Network.enable 时触发一次缓存补发（重连/切标签后恢复数据）。
            cmd = None
            if (event_key is not None and not replayed[0] and isinstance(data, str)):
                try:
                    cmd = json.loads(data)
                    if isinstance(cmd, dict) and cmd.get("method") == "Network.enable":
                        _rt = asyncio.create_task(replay_cached())
                        replay_tasks.add(_rt)
                        _rt.add_done_callback(replay_tasks.discard)
                except Exception:
                    pass
            # getResponseBody 回填：仅补发窗口内、且缓存命中的历史请求直接由代理应答，
            # 绕过 Chrome 已释放的 body；其余情况照常转发上游。
            body_served = False
            if (body_key is not None and isinstance(data, str) and cmd is None):
                try:
                    cmd = json.loads(data)
                except Exception:
                    cmd = None
            if (body_key is not None and isinstance(cmd, dict)
                    and cmd.get("method") == "Network.getResponseBody"
                    and time.monotonic() < body_replay_until[0]):
                req_id = str(_cdp_request_id(cmd))
                cached = _dt_body_get(body_key, req_id)
                if cached is not None:
                    # 用与上游一致的 CDP 响应格式回给前端（原生 DevTools 直接解析）。
                    await websocket.send_text(json.dumps({
                        "id": cmd.get("id"), "result": cached
                    }, ensure_ascii=False))
                    body_served = True
            if body_served:
                continue
            # 记录 getResponseBody 命令 id → requestId，供 pump 缓存实时响应。
            if (body_key is not None and isinstance(cmd, dict)
                    and cmd.get("method") == "Network.getResponseBody"
                    and isinstance(cmd.get("id"), int)):
                with pending_lock:
                    pending_body_ids[cmd["id"]] = str(_cdp_request_id(cmd))
            # 与 noVNC/远端代理同理：二进制帧显式 BINARY opcode，文本帧走默认 TEXT。
            try:
                if isinstance(data, (bytes, bytearray)):
                    await run_in_threadpool(
                        upstream.send, data, ws_client.ABNF.OPCODE_BINARY
                    )
                else:
                    await run_in_threadpool(upstream.send, data)
            except Exception:
                break
    except Exception as e:
        try:
            await websocket.send_json({"error": str(e)[:200]})
        except Exception:
            pass
    finally:
        stop.set()
        if heartbeat_task is not None:
            heartbeat_task.cancel()
        for _rt in list(replay_tasks):
            _rt.cancel()
        await ws_pump_cleanup(stop, pump_thread, upstream)
        try:
            await websocket.close()
        except Exception:
            pass


# ---------- VNC/noVNC 同源代理：让 /<novnc_port>/... 等价于直连 noVNC 端口 ----------
# 背景同 CDP：域名只把 443 转给 manager，浏览器容器发布的 noVNC 主机端口
# 经「域名:端口」访问不可达（混合内容 + 未转发）。这里由 manager 按路径里的
# noVNC 端口找到实例，从容器内网访问 6080 上的 websockify/web 服务。
# noVNC 页面把 WS 地址拼成 <scheme>://<host>[:<port>]/<path>，其中 path 来自
# URL 查询参数 ?path=（默认 websockify）。前端把 path 设为 "<novnc_port>/websockify"，
# WS 便落到同源的 /<port>/websockify 路由，无需改 nginx。

@app.api_route(
    "/{port:int}/{rest:path}",
    methods=["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"],
)
async def novnc_http_proxy(port: int, rest: str, request: Request):
    """noVNC 静态资源同源代理：/7901/vnc_lite.html -> 容器 :6080/vnc_lite.html。"""
    item = instance_by_novnc_port(port)
    if not item:
        raise HTTPException(status_code=404, detail=f"端口 {port} 没有运行中的 VNC 实例")
    ip = container_ip_for_sid(item.get("sid") or "", item)
    if not ip:
        raise HTTPException(status_code=502, detail="容器网络未就绪")

    path = "/" + rest
    if request.url.query:
        path += "?" + request.url.query
    body = await request.body()

    def do():
        import urllib.request

        req = urllib.request.Request(
            f"http://{ip}:6080{path}",
            data=body if body else None,
            method=request.method,
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            # 响应体大小上限（M-36）：noVNC 静态资源均为 KB 级
            return _read_bounded(resp), resp.headers.get("Content-Type", "application/octet-stream")

    try:
        data, ctype = await run_in_threadpool(do)
    except ResponseBodyTooLarge as e:
        raise HTTPException(status_code=413, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"noVNC 请求失败: {e}")
    return Response(content=data, media_type=ctype)


@app.websocket("/{port:int}/websockify")
@ws_limited
async def novnc_ws_proxy(websocket: WebSocket, port: int):
    """noVNC websockify 二进制 WS 同源透传（RFB 协议帧，非文本）。"""
    import websocket as ws_client

    if not query_key_ok(websocket.query_params):
        await websocket.close(code=4401)
        return

    # noVNC 靠 binary 子协议决定用二进制帧解析 RFB 数据。必须原样回显浏览器
    # 请求的子协议；否则它会退回 base64 模式，把二进制字节当 base64 解，
    # 画面永远停在 Connecting。上游 websockify 也用同一子协议连接，帧模式一致。
    requested = ws_requested_subprotocols(websocket.headers)
    subprotocol = "binary" if "binary" in requested else (requested[0] if requested else None)
    await websocket.accept(subprotocol=subprotocol)
    item = instance_by_novnc_port(port)
    if not item:
        await websocket.close(code=1008)
        return
    ip = container_ip_for_sid(item.get("sid") or "", item)
    if not ip:
        await websocket.close(code=1011)
        return

    upstream = None
    pump_thread = None
    stop = threading.Event()
    loop = asyncio.get_running_loop()
    # 上游死亡唤醒（R29）：VNC 容器退出后 pump 断开，但浏览器可能不再发消息，
    # 主循环必须被唤醒才能进入清理，否则连接和 ws_limited 名额一直占着。
    downstream_gone = asyncio.Event()

    def pump():
        try:
            while not stop.is_set():
                try:
                    raw = upstream.recv()
                except Exception as e:
                    # 静态 VNC 画面可能几十秒无更新；读超时必须继续等待。
                    if ws_is_idle_timeout(e):
                        continue
                    break
                if raw is None or raw == "":
                    # websocket-client 收到 Close 帧时 recv() 返回 ""（不是 None）：
                    # 转发会变成一条不存在的空文本消息；上游已关，直接退出。
                    break
                try:
                    # binary 模式下 recv 返回 bytes；base64 模式下返回 str。
                    # 按类型回发对应帧，避免把 base64 文本错当二进制帧。
                    if isinstance(raw, (bytes, bytearray)):
                        coro = websocket.send_bytes(bytes(raw))
                    else:
                        coro = websocket.send_text(raw)
                    asyncio.run_coroutine_threadsafe(coro, loop).result(timeout=3)
                except Exception:
                    break
        finally:
            loop.call_soon_threadsafe(downstream_gone.set)

    try:
        upstream_opts = dict(timeout=10, suppress_origin=True)
        if subprotocol:
            upstream_opts["subprotocols"] = [subprotocol]
        # 同步阻塞建连（最长 10s）放线程池，避免冻结事件循环。
        upstream = await run_in_threadpool(
            lambda: ws_client.create_connection(f"ws://{ip}:6080/websockify", **upstream_opts)
        )
        upstream.settimeout(1)
        pump_thread = ws_pump_start(pump, "novnc-pump")
        while not stop.is_set() and not downstream_gone.is_set():
            recv_task = asyncio.ensure_future(websocket.receive())
            gone_task = asyncio.ensure_future(downstream_gone.wait())
            done, pending = await asyncio.wait(
                {recv_task, gone_task}, return_when=asyncio.FIRST_COMPLETED)
            for t in pending:
                t.cancel()
            if pending:
                await asyncio.wait(pending)
            if gone_task in done:
                break
            try:
                msg = recv_task.result()
            except Exception:
                break
            if msg.get("type") == "websocket.disconnect":
                break
            data = msg.get("bytes")
            is_binary = data is not None
            if not is_binary:
                text = msg.get("text")
                data = text.encode("utf-8") if text else b""
            # websocket-client 的 send() 默认 opcode=TEXT，直接发 bytes 会被
            # websockify 当作文本帧拒绝（"Unsupported: Text frames are not
            # supported"）并关闭连接 —— VNC 就此卡在 Connecting。RFB 帧必须
            # 显式用 BINARY opcode 转发。
            try:
                if is_binary:
                    await run_in_threadpool(
                        upstream.send, data, ws_client.ABNF.OPCODE_BINARY
                    )
                else:
                    await run_in_threadpool(upstream.send, data)
            except Exception:
                break
    finally:
        await ws_pump_cleanup(stop, pump_thread, upstream)
        try:
            await websocket.close()
        except Exception:
            pass


@app.post("/instance/{sid}/stop")
@app.post("/api/instance/{sid}/stop")
async def stop_one(sid: str):
    with LOCK:
        existed_before = sid in INSTANCES
    # 即使 sid 不在列表里也照常调用（保持既有路由契约与幂等清理），
    # 但返回值要区分「本来就没这个实例」和「删除失败」。
    ok = await run_in_threadpool(stop_instance, sid)
    if ok and existed_before:
        audit("instance.stop", sid)
        return {"ok": True}
    if ok or not existed_before:
        return {"ok": True, "already_stopped": True}
    with LOCK:
        info = INSTANCES.get(sid) or {}
    reason = info.get("stop_error") or "容器删除失败，实例仍保留在列表里"
    raise HTTPException(
        status_code=502,
        detail=f"停止实例 {sid[:8]} 失败：{reason}；容器可能仍在运行、端口仍被占用，请检查 Docker 后重试",
    )


@app.post("/instance/stop-all")
@app.post("/api/instance/stop-all")
async def stop_all(request: Request):
    # 清单 29：停止全部实例默认纳入高危二次审批（risk_policy.require 可关闭）。
    _access().require_approval(request, "instances.stop_all", "本机全部实例")
    with LOCK:
        sids = list(INSTANCES.keys())
    failed = []
    for sid in sids:
        ok = await run_in_threadpool(stop_instance, sid)
        if not ok:
            with LOCK:
                info = INSTANCES.get(sid) or {}
            failed.append({"sid": sid, "reason": str(info.get("stop_error") or "")[:200]})
    result = {
        "ok": not failed,
        "stopped": len(sids) - len(failed),
        "failed": failed,
    }
    if failed:
        result["detail"] = f"{len(failed)} 个实例停止失败，容器可能仍在运行、端口仍被占用"
    return result


@app.get("/profile/{name}/export")
async def export_profile(name: str):
    """导出持久目录为 tar 字节（远端迁移的数据源）。"""
    # name 会拼进 Content-Disposition 头。不校验时带引号/CRLF 的名字会破坏
    # 头部结构（响应头注入 / 部分服务器的协议错误）。与 import/新建统一用
    # PROFILE_NAME_RE 白名单 + 首尾限制，非法一律 400。
    if not valid_profile_name(name):
        raise HTTPException(status_code=400, detail=PROFILE_NAME_HINT)
    try:
        raw = await run_in_threadpool(export_profile_bytes, name)
        return Response(
            content=raw,
            media_type="application/x-tar",
            headers={"Content-Disposition": f'attachment; filename="profile-{name}.tar"'},
        )
    except ProfileInUseError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except ProfileTooLargeError as e:
        raise HTTPException(status_code=413, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise _map_unexpected(e, 500)


@app.post("/profile/import")
async def import_profile(request: Request):
    """从远端主机导入持久目录到本机。

    payload: {host: <远端主机 id>, source_name: <远端目录名>, name: <本机目录名>}
    远端 tar 走本机 /remote/<host> 代理，远端 key 由服务端配置提供。
    """
    import urllib.error
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="请求体必须是 JSON")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")
    host_id = str(payload.get("host") or "")
    source_name = str(payload.get("source_name") or "")
    name = str(payload.get("name") or "")
    if not host_id or host_id == "local":
        raise HTTPException(status_code=400, detail="host 必须是远端主机 id")
    if not source_name or not name:
        raise HTTPException(status_code=400, detail="source_name 与 name 不能为空")
    # 名字在入口就校验，别等做完事再拒：
    #  - source_name 不校验时，远端 /profile/<name>/export 会回 400，而下面把
    #    非 409 的 HTTPError 一律映射成 502，用户看到的是「远端连不上」这种
    #    完全指错方向的报错；
    #  - name 只在 import_profile_bytes 深处校验，意味着一个非法目标名也要先
    #    把整份 tar（上限 512MB）从远端拉下来才被拒绝——纯浪费带宽和内存。
    if not valid_profile_name(source_name):
        raise HTTPException(status_code=400,
                            detail="source_name " + PROFILE_NAME_HINT)
    if not valid_profile_name(name):
        raise HTTPException(status_code=400, detail=PROFILE_NAME_HINT)
    host = get_remote(host_id)
    if not host:
        raise HTTPException(status_code=404, detail=f"未知主机: {host_id}")
    try:
        _, raw, _ = await run_in_threadpool(
            remote_request,
            host,
            "/profile/" + quote(source_name, safe="") + "/export",
            "GET", None, 300.0, PROFILE_MAX_BYTES,
        )
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read().decode("utf-8", "replace")).get("detail", "")
        except Exception:
            detail = ""
        # 409（目录被占用）/ 413（远端目录超上限）是远端给出的确定结论，原样透传；
        # 其余状态才当成「远端不可用」的 502。旧实现把 413 也说成 502，用户会去
        # 查网络和 key，而真正原因是目录太大。
        mapped = {409: 409, 413: 413}.get(e.code, 502)
        raise HTTPException(
            status_code=mapped,
            detail=detail or f"远端导出失败: HTTP {e.code}",
        )
    except ResponseBodyTooLarge as e:
        # 远端目录超过 PROFILE_MAX_BYTES：这不是「连不上」，给 413 才是准确的。
        raise HTTPException(status_code=413, detail=f"远端目录过大: {e}")
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"远端导出失败: {e}")
    try:
        await run_in_threadpool(import_profile_bytes, name, raw)
        return {"ok": True, "name": name, "bytes": len(raw)}
    except ProfileExistsError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except ProfileInUseError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise _map_unexpected(e, 500)


@app.delete("/profile/{name}")
async def delete_profile(name: str):
    # 与新建/导入/导出口径一致：非法名不进入 volume 名推导，直接 400，
    # 避免有人拿异常名字去猜/误删其它资源（volume 名由 name 派生）。
    if not valid_profile_name(name):
        raise HTTPException(status_code=400, detail=PROFILE_NAME_HINT)
    try:
        ok = await run_in_threadpool(remove_profile, name)
        return {"ok": ok}
    except ProfileInUseError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except Exception as e:
        raise _map_unexpected(e, 500)


# ===========================================================================
# 通用持久化（审计 / 标签 / 片段 / 模板 / 录制）已拆到 app/store_core.py。
# 该模块在 import 时把路由注册到 app，符号由下方 `from store_core import *` 重导出，
# 对 main 的依赖走 _m() 运行时访问，保证测试对 main.X 的 patch 生效。
if __package__:
    from .store_core import *  # noqa: F401,F403
    from .store_core import register as _register_store_core
else:
    from store_core import *  # noqa: F401,F403
    from store_core import register as _register_store_core
bind_core_deps("store_core", sys.modules[__name__])
_register_store_core(app)



# ===========================================================================
# 方向一：CDP 事件流代理。网络抓包 / Console 日志 / 性能面板共用一条 WS，
# 通过 domain 查询参数决定启用哪些 CDP 域，避免三套重复的转发代码。
# 前端连 manager 的 /ws/inspect，manager 连容器 CDP，鉴权同 /ws/cast。
# ===========================================================================
INSPECT_DOMAINS = {
    "network": ["Network.enable", "Runtime.enable"],
    "console": ["Runtime.enable", "Log.enable"],
    "performance": ["Performance.enable"],
    # 低暴露抓包模式：只启用 Network 域，不启用 Runtime / Log / Console。
    # Runtime.enable 会让 V8 inspector 为每次 console.* 调用序列化参数、
    # 触发页面里挂的 getter（经典 CDP 检测探针）；纯 Network 域无此副作用，
    # 页面 JS 也没有标准 API 可以查询「谁订阅了 Network 域」。
    # 这是新增项，原有四项保持一字不动。
    "network-quiet": ["Network.enable"],
    # all：九面板共用的全功能域，启用后前端按 method 自行分发事件。
    # 只启用事件型域；Emulation/Tracing/Storage 等命令型域按需直接调用即可。
    "all": [
        "Runtime.enable", "Log.enable", "Network.enable",
        "DOM.enable", "CSS.enable", "DOMDebugger.enable",
        "Debugger.enable", "Performance.enable", "HeapProfiler.enable",
        "DOMStorage.enable", "IndexedDB.enable", "ServiceWorker.enable",
        "Security.enable", "Page.enable",
    ],
}


@app.websocket("/ws/inspect/{sid}/{tid}")
@ws_limited
async def ws_inspect(websocket: WebSocket, sid: str, tid: str):
    import websocket as ws_client

    if not query_key_ok(websocket.query_params):
        await websocket.close(code=4401)
        return
    if not valid_target_id(tid):
        await websocket.accept()
        await websocket.send_json({"type": "error", "message": "非法的标签 ID"})
        await websocket.close()
        return
    domain = str(websocket.query_params.get("domain", "console") or "").strip().lower()
    if domain not in INSPECT_DOMAINS:
        domain = "console"
    await websocket.accept()

    upstream = None
    pump_thread = None
    stop = threading.Event()
    send_lock = threading.Lock()
    loop = asyncio.get_running_loop()
    call_id = [100]
    # 下游发送背压（R29）：fire-and-forget 的发送协程在浏览器读取缓慢时会无界堆积。
    # 有界跟踪：事件超过上限直接丢弃（可丢），结果等待后仍满才丢弃并在清理时全部取消。
    pending_sends = set()

    def _send_done(fut):
        pending_sends.discard(fut)

    def downstream_send(coro, droppable=True):
        if droppable and len(pending_sends) >= 128:
            return None  # 下游积压：丢弃事件帧，绝不让待发送协程无界增长
        fut = asyncio.run_coroutine_threadsafe(coro, loop)
        pending_sends.add(fut)
        fut.add_done_callback(_send_done)
        return fut

    # 上游死亡唤醒（R29）：pump 退出后主循环不能永远卡在 receive_text 上
    # 等浏览器发消息——被检查的标签页关闭后浏览器可能只订阅事件。
    downstream_gone = asyncio.Event()

    def upstream_send(payload: dict) -> None:
        with send_lock:
            upstream.send(json.dumps(payload))

    try:
        item = get_instance(sid)
        ip = container_ip_for_sid(sid, item)
        if not ip:
            await websocket.send_json({"type": "error", "message": "容器网络未就绪"})
            await websocket.close()
            return
        # 同步阻塞建连（最长 10s）放线程池，避免冻结事件循环。
        upstream = await run_in_threadpool(lambda: ws_client.create_connection(
            f"ws://{ip}:9222/devtools/page/{tid}", timeout=10, suppress_origin=True
        ))
        upstream.settimeout(1)
        # 启用事件域。使用独立负数 id 段，避免与前端命令 id 冲突误触发前端回调。
        enable_id = [-1]
        for m in INSPECT_DOMAINS[domain]:
            enable_id[0] -= 1
            upstream_send({"id": enable_id[0], "method": m, "params": {}})
        audit("inspect.open", sid, detail="domain=" + domain)

        def pump():
            try:
                while not stop.is_set():
                    try:
                        raw = upstream.recv()
                    except Exception as e:
                        # 只放行空闲超时；真正断开时退出，避免 100% CPU 空转。
                        if ws_is_idle_timeout(e):
                            continue
                        break
                    try:
                        msg = json.loads(raw)
                    except Exception:
                        continue
                    # 同上：非对象帧直接丢弃，否则 msg.get / "id" in msg 抛异常会让
                    # 帧泵线程静默退出（前端收不到 result，命令全部超时）。
                    if not isinstance(msg, dict):
                        continue
                    if "id" in msg:
                        # 命令响应：转发给前端（用于 getResponseBody / getMetrics 等主动调用）。
                        # 结果帧不轻易丢：下游积压时最多等 1s，仍满才放弃。
                        fut = downstream_send(
                            websocket.send_json({"type": "result", "msg": msg}), droppable=False)
                        if fut is None:
                            continue
                        try:
                            fut.result(timeout=1.0)
                        except Exception:
                            break
                        continue
                    method = msg.get("method", "")
                    params = msg.get("params", {})
                    # 按域过滤，只推前端订阅的事件，避免画面帧等无关流量。
                    keep = False
                    if domain == "all":
                        # 全功能模式：前端按 method 分发给九个面板，后端不再过滤。
                        keep = True
                    elif domain in ("network", "network-quiet") and method.startswith("Network."):
                        keep = True
                    elif domain == "console" and (
                        method in ("Runtime.consoleAPICalled", "Runtime.exceptionThrown",
                                   "Log.entryAdded")
                    ):
                        keep = True
                    elif domain == "performance" and method == "Performance.metrics":
                        keep = True
                    if keep:
                        downstream_send(
                            websocket.send_json({"type": "event", "method": method, "params": params}))
            finally:
                loop.call_soon_threadsafe(downstream_gone.set)

        pump_thread = ws_pump_start(pump, "inspect-pump")

        # 前端 → CDP：转发命令（如 Network.getResponseBody 取响应体）。
        # 同时等待下游消息与「上游已死」事件：被检查标签页关闭后，浏览器可能
        # 只订阅事件不再发命令，此时必须由 pump 退出事件唤醒清理，释放名额。
        while not downstream_gone.is_set():
            recv_task = asyncio.ensure_future(websocket.receive_text())
            gone_task = asyncio.ensure_future(downstream_gone.wait())
            done, pending = await asyncio.wait(
                {recv_task, gone_task}, return_when=asyncio.FIRST_COMPLETED)
            for t in pending:
                t.cancel()
            if gone_task in done:
                break
            try:
                text = recv_task.result()
            except WebSocketDisconnect:
                break
            except Exception:
                break
            try:
                req = json.loads(text)
            except Exception:
                continue
            # R4-04：合法 JSON 非对象（数组/字符串/数字/null）不触发上面的 except，
            # req.get() 会抛 AttributeError 冒泡到外层 except 并关闭 inspect 会话。
            # 丢弃畸形帧并继续，与非法 JSON 的容错语义一致。
            if not isinstance(req, dict):
                continue
            if req.get("type") == "cmd" and req.get("method"):
                # 沿用前端自带的 id；前端按此 id 关联回调，后端不得另分配。
                cid = req.get("id")
                if not isinstance(cid, int):
                    call_id[0] += 1
                    cid = call_id[0]
                upstream_send({
                    "id": cid,
                    "method": req["method"],
                    "params": req.get("params") or {},
                })
                # 响应通过 pump 以 type=result 回推；前端按 id 关联。
                await websocket.send_json({"type": "sent", "id": cid})
    except WebSocketDisconnect:
        pass
    except Exception as e:
        try:
            await websocket.send_json({"type": "error", "message": str(e)[:200]})
        except Exception:
            pass
    finally:
        await ws_pump_cleanup(stop, pump_thread, upstream)
        # 清理在途下游发送，避免其与 websocket.close() 并发交错
        for fut in list(pending_sends):
            fut.cancel()


# ---- 批量执行 CDP 命令：对多个实例/标签下发同一 Runtime.evaluate ----
# 低项：整体 wall-clock 预算（默认 60s），防止 100 targets × 单步 6s 长时间占用
# 请求与工作线程；客户端断开时立即停止，剩余 target 标记未完成。
BATCH_EXEC_TIMEOUT = max(1.0, float(os.environ.get("BATCH_EXEC_TIMEOUT", "60")))


def _automation():
    """惰性取自动化扩展模块（触发规则 / 执行历史 / cron）；不可用返回 None。"""
    try:
        if __package__:
            from . import automation_core as mod
        else:
            import automation_core as mod
        return mod
    except Exception:
        return None


@app.post("/api/batch/exec")
async def api_batch_exec(request: Request):
    _batch_t0 = time.monotonic()
    body = await parse_json_body(request)
    targets = body.get("targets") or []   # [{sid, tid}]
    # R4-06：targets 必须是数组，否则字符串/dict/数字会被切片或遍历成非 dict
    # 元素，t.get 抛 AttributeError → 500。入口即 400 拒绝。
    if not isinstance(targets, list):
        raise HTTPException(status_code=400, detail="targets 必须是数组")
    method = str(body.get("method") or "Runtime.evaluate")
    params = body.get("params") or {}
    if method not in ("Runtime.evaluate", "Page.navigate"):
        raise HTTPException(
            status_code=400,
            detail="批量执行仅支持 Runtime.evaluate 与 Page.navigate",
        )
    if method == "Page.navigate":
        # 批量打开网址：把裸域名补成完整 URL，并对 params 做类型收敛。
        if not isinstance(params, dict):
            raise HTTPException(status_code=400, detail="params 必须是 JSON 对象")
        raw_url = str(params.get("url") or "").strip()
        if not raw_url:
            raise HTTPException(status_code=400, detail="批量打开网址必须提供 url")
        params = {"url": normalize_target_url(raw_url),
                  "referrer": str(params.get("referrer") or "").strip()[:500] or None}
        if params["referrer"] is None:
            params.pop("referrer")
    results = []
    deadline = time.monotonic() + BATCH_EXEC_TIMEOUT
    truncated = len(targets) > 100
    selected = list(targets[:100])

    def _sid_of(item) -> str:
        # R4-06：断连/超时分支也要对非 dict 元素安全取值，避免剩余元素畸形时
        # rest.get("sid") 抛 AttributeError。
        return str(item.get("sid") or "") if isinstance(item, dict) else ""

    for idx, t in enumerate(selected):
        # 客户端断开或超整体预算：剩余 target 标记未完成，提前返回。
        try:
            if await request.is_disconnected():
                for rest in selected[idx:]:
                    results.append({"sid": _sid_of(rest), "ok": False,
                                    "error": "客户端已断开"})
                break
        except Exception:
            pass  # 某些测试桩无 is_disconnected，忽略即可
        if time.monotonic() >= deadline:
            for rest in selected[idx:]:
                results.append({"sid": _sid_of(rest), "ok": False,
                                "error": "超出整体执行时限，未完成"})
            break
        # R4-06：元素非 dict 逐条标记「参数不合法」，与 schedules_core 对同类
        # targets 元素的处理一致，不让单条坏数据 500。
        if not isinstance(t, dict):
            results.append({"sid": "", "ok": False, "error": "参数不合法"})
            continue
        sid = str(t.get("sid") or "")
        tid = str(t.get("target_id") or t.get("tid") or "")
        if not sid or not valid_target_id(tid):
            results.append({"sid": sid, "ok": False, "error": "参数不合法"})
            continue
        try:
            r = await run_in_threadpool(cdp_command, sid, tid, method, params)
            results.append({"sid": sid, "ok": True, "result": r})
        except Exception as e:
            results.append({"sid": sid, "ok": False, "error": str(e)[:200]})
    audit("batch.exec", detail=f"{len(results)} targets, method={method}")
    # 清单 24：批量执行历史（有界落盘，失败不影响原响应）
    try:
        ac = _automation()
        ok_n = sum(1 for r in results if r.get("ok"))
        if ac is not None:
            ac.record_history("batch", name="批量执行 " + method.split(".")[-1],
                              status="ok" if ok_n == len(results) else ("partial" if ok_n else "error"),
                              ok_count=ok_n, fail_count=len(results) - ok_n,
                              duration_ms=int((time.monotonic() - _batch_t0) * 1000),
                              detail=f"{len(results)} 个目标 · {method}")
    except Exception:
        pass
    return {"results": results, "truncated": truncated}


# ---- 资源监控：逐实例容器 CPU/内存/网络 ----
def _collect_local_metrics(items: list) -> dict:
    """逐实例拉取容器 CPU/内存指标（B-13：Docker API 调用必须在池线程执行，
    stats() 单实例可耗数百毫秒，放事件循环里会拖慢所有并发请求）。"""
    out = []
    for item in items:
        try:
            c = client.containers.get(item["container_id"])
            c.reload()
            st = c.stats(stream=False)
            cpu = st.get("cpu_stats", {})
            mem = st.get("memory_stats", {})
            precpu = st.get("precpu_stats", {})
            cpu_delta = cpu.get("cpu_usage", {}).get("total_usage", 0) - \
                precpu.get("cpu_usage", {}).get("total_usage", 0)
            sys_delta = cpu.get("system_cpu_usage", 0) - precpu.get("system_cpu_usage", 0)
            # 容器重启后 precpu_stats 来自上一个容器实例，两边计数各算各的，
            # 差值会变成负数——面板上就会出现 -123.4% 的 CPU 占用。负数一律归零。
            cpu_delta = max(0, cpu_delta)
            cpu_pct = round((cpu_delta / sys_delta) * (cpu.get("cpu_usage", {}).get(
                "percpu_usage") and len(cpu["cpu_usage"]["percpu_usage"]) or 1) * 100, 1) \
                if sys_delta > 0 else 0
            mem_used = mem.get("usage", 0)
            mem_limit = mem.get("limit", 1)
            out.append({
                "sid": item.get("sid"),
                "host": "local",
                "cpu_pct": cpu_pct,
                "mem_used": mem_used,
                "mem_limit": mem_limit,
                "mem_pct": round(mem_used / mem_limit * 100, 1) if mem_limit else 0,
            })
        except Exception:
            continue
    return {"metrics": out}


@app.get("/api/metrics")
async def api_metrics():
    with LOCK:
        items = list(INSTANCES.values())
    return await run_in_threadpool(_collect_local_metrics, items)


# 定时任务调度器已拆到 app/schedules_core.py；路由由 register 注册，
# 后台 schedule_loop 线程由模块 import 时启动（行为与拆分前一致）。
if __package__:
    from .schedules_core import *  # noqa: F401,F403
    from .schedules_core import register as _register_schedules_core
else:
    from schedules_core import *  # noqa: F401,F403
    from schedules_core import register as _register_schedules_core
bind_core_deps("schedules_core", sys.modules[__name__])
_register_schedules_core(app)


# ===========================================================================
# CDP 脚本注入（指纹伪装 / 反调试 / 实用片段 / 注入记录 / 自动守护）
# 已拆到 app/scripts_core.py。符号重导出保持命名空间不变；路由由 register 注册。
if __package__:
    from .scripts_core import *  # noqa: F401,F403
    from .scripts_core import register as _register_scripts_core
else:
    from scripts_core import *  # noqa: F401,F403
    from scripts_core import register as _register_scripts_core
bind_core_deps("scripts_core", sys.modules[__name__])
_register_scripts_core(app)


# ===========================================================================
# 会话取证包与失败分级保留（P1-3 / I-3）
# 已拆到 app/forensics_core.py；依赖经 bind_core_deps 显式注入，
# 路由由 register 注册；cdp_command 通过惰性 helper 登记调用元信息。
if __package__:
    from .forensics_core import register as _register_forensics_core
else:
    from forensics_core import register as _register_forensics_core
bind_core_deps("forensics_core", sys.modules[__name__])
_register_forensics_core(app)


# ===========================================================================
# 稳定性与资源治理（内存水位 / 崩溃自愈 / 就绪探针 / 健康度 / 并发闸门 / 磁盘配额 / 优雅退出）
# 已拆到 app/resilience_core.py；依赖经 bind_core_deps 显式注入，默认保守不干预既有流程。
if __package__:
    from .resilience_core import register as _register_resilience_core
else:
    from resilience_core import register as _register_resilience_core
bind_core_deps("resilience_core", sys.modules[__name__])
_register_resilience_core(app)

# ===========================================================================
# 抓包扩展（标签备注 / 快照 / 重放 / 对比）
# 已拆到 app/sniff_ext_core.py；依赖经 bind_core_deps 显式注入。
if __package__:
    from .sniff_ext_core import register as _register_sniff_ext_core
else:
    from sniff_ext_core import register as _register_sniff_ext_core
bind_core_deps("sniff_ext_core", sys.modules[__name__])
_register_sniff_ext_core(app)

# ===========================================================================
# 自动化与脚本扩展（触发规则 / cron / 组合动作 / 执行历史 / 片段导入导出）
# 已拆到 app/automation_core.py；依赖经 bind_core_deps 显式注入。
if __package__:
    from .automation_core import register as _register_automation_core
else:
    from automation_core import register as _register_automation_core
bind_core_deps("automation_core", sys.modules[__name__])
_register_automation_core(app)

# ===========================================================================
# 多主机与权限（清单 25–30）：主机分组标签 / 统一搜索 / 主机拓扑 /
# 分级角色 / 高危操作二次审批 / 按主机差异化偏好校验。
# 已拆到 app/access_core.py；符号重导出供中间件与其它 core 使用。
if __package__:
    from .access_core import *  # noqa: F401,F403
    from .access_core import register as _register_access_core
else:
    from access_core import *  # noqa: F401,F403
    from access_core import register as _register_access_core


def _access():
    """惰性取多主机与权限模块（角色 / 审批 / 搜索 / 拓扑）；不可用返回 None。"""
    try:
        if __package__:
            from . import access_core as mod
        else:
            import access_core as mod
        return mod
    except Exception:
        return None


bind_core_deps("access_core", sys.modules[__name__])
_register_access_core(app)

# ===========================================================================
# 安全与合规（清单 31–36）：会话级拦截策略 / 敏感信息泄漏扫描 /
# 鉴权失败锁定 / TLS 证书校验报告 / 审计哈希链 / 自定义脱敏规则。
# 已拆到 app/security_core.py。
if __package__:
    from .security_core import *  # noqa: F401,F403
    from .security_core import register as _register_security_core
else:
    from security_core import *  # noqa: F401,F403
    from security_core import register as _register_security_core


def _security():
    """惰性取安全与合规模块；不可用返回 None。"""
    try:
        if __package__:
            from . import security_core as mod
        else:
            import security_core as mod
        return mod
    except Exception:
        return None


bind_core_deps("security_core", sys.modules[__name__])
_register_security_core(app)
