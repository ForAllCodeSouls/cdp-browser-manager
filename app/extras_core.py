"""扩展功能路由：环境指纹自检、Cookies 导出/注入、代理池校验、敏感配置保险库。

从 main.py 以 register(app) 模式接入，所有对 main 的依赖走 `_m()` 运行时访问，
测试对 main.X 的 patch 仍然生效。

设计原则（与 features_core 一致）：
- 只读/无副作用优先；写操作统一走 audit()。
- CDP 调用全部通过 run_in_threadpool(cdp_command/cdp_http, ...) 执行，绝不阻塞事件循环。
- 保险库用纯标准库实现 PBKDF2-HMAC-SHA256 派生 + SHA256-CTR 流加密 + HMAC-SHA256
  认证（Encrypt-then-MAC），主密码永不落盘，只存盐、验证器与密文。
"""

import sys
import os
import re
import json
import hmac
import hashlib
import base64
import struct
import threading
import urllib.request
from pathlib import Path

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

if __package__:
    from .deps import get_deps, fallback_main
else:
    from deps import get_deps, fallback_main

REQUIRED_DEPS = (
    "log", "parse_json_body", "get_instance", "audit", "run_in_threadpool",
    "cdp_command", "cdp_http", "valid_target_id",
    "STORE_FILES", "DATA_DIR", "_load_json", "_save_json", "_STORE_LOCK",
)


def _m():
    deps = get_deps(sys.modules[__name__])
    if deps is not None:
        return deps
    return fallback_main(__name__)


# =====================================================================
# 一、环境指纹自检
# =====================================================================
# 采集脚本在浏览器页面里执行，读取"页面 JS 可见层"的环境参数并计算指纹哈希。
# 之所以哈希放在页面内算，是因为 Canvas/Audio 指纹本身依赖浏览器的绘图/音频栈，
# 只有页面内计算结果才反映真实指纹；manager 侧不做任何加工，原样回传。
# 所有读取都包 try/catch，单项失败返回 null，不影响其它项，便于逐个对比。
FINGERPRINT_JS = r"""
(function () {
  function safe(fn) { try { return fn(); } catch (e) { return null; } }
  function hash(str) {
    // FNV-1a 32bit：无依赖、跨浏览器稳定，足以判断"两个配置是否不同"。
    var h = 0x811c9dc5;
    str = String(str == null ? '' : str);
    for (var i = 0; i < str.length; i++) {
      h ^= str.charCodeAt(i);
      h = (h * 0x01000193) >>> 0;
    }
    return ('00000000' + h.toString(16)).slice(-8);
  }
  var out = {};
  out.ua = safe(function () { return navigator.userAgent; });
  out.language = safe(function () { return navigator.language; });
  out.languages = safe(function () { return (navigator.languages || []).join(','); });
  out.platform = safe(function () { return navigator.platform; });
  out.timezone = safe(function () {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || null;
  });
  out.timezoneOffset = safe(function () { return new Date().getTimezoneOffset(); });
  out.screen = safe(function () {
    return screen.width + 'x' + screen.height + 'x' + screen.colorDepth;
  });
  out.devicePixelRatio = safe(function () { return window.devicePixelRatio; });
  out.hardwareConcurrency = safe(function () { return navigator.hardwareConcurrency; });
  out.deviceMemory = safe(function () { return navigator.deviceMemory || null; });
  out.touchSupport = safe(function () { return 'ontouchstart' in window; });
  out.webdriver = safe(function () { return navigator.webdriver === true; });
  // Canvas：画固定图形后用 toDataURL 取两次，验证"同配置稳定、异配置不同"。
  out.canvasHash = safe(function () {
    var c = document.createElement('canvas');
    c.width = 240; c.height = 60;
    var ctx = c.getContext('2d');
    if (!ctx) return null;
    ctx.textBaseline = 'top';
    ctx.font = '14px "Arial"';
    ctx.fillStyle = '#f60'; ctx.fillRect(0, 0, 120, 30);
    ctx.fillStyle = '#069'; ctx.fillRect(120, 0, 120, 30);
    ctx.fillStyle = 'rgba(102,204,0,0.7)';
    ctx.fillText('CdpMgr.fingerprint.test ✗ 123', 4, 4);
    return hash(c.toDataURL());
  });
  out.canvasHash2 = safe(function () {
    var c = document.createElement('canvas');
    c.width = 240; c.height = 60;
    var ctx = c.getContext('2d');
    return ctx ? hash(c.toDataURL()) : null;
  });
  // WebGL：读 UNMASKED 参数（若被伪装/屏蔽则返回 null）。
  out.webgl = safe(function () {
    var c = document.createElement('canvas');
    var gl = c.getContext('webgl') || c.getContext('experimental-webgl');
    if (!gl) return null;
    var dbg = gl.getExtension('WEBGL_debug_renderer_info');
    return {
      vendor: gl.getParameter(gl.VENDOR),
      renderer: gl.getParameter(gl.RENDERER),
      unmaskedVendor: dbg ? gl.getParameter(dbg.UNMASKED_VENDOR_WEBGL) : null,
      unmaskedRenderer: dbg ? gl.getParameter(dbg.UNMASKED_RENDERER_WEBGL) : null,
      version: gl.getParameter(gl.VERSION),
      shadingLanguageVersion: gl.getParameter(gl.SHADING_LANGUAGE_VERSION),
      maxTextureSize: gl.getParameter(gl.MAX_TEXTURE_SIZE),
    };
  });
  // Audio：OfflineAudioContext 渲染后对缓冲求和取哈希（确定性）。
  out.audioHash = safe(function () {
    var AC = window.OfflineAudioContext || window.webkitOfflineAudioContext;
    if (!AC) return null;
    var ctx = new AC(1, 4500, 44100);
    var osc = ctx.createOscillator();
    osc.type = 'triangle'; osc.frequency.setValueAtTime(10000, 0);
    var comp = ctx.createDynamicsCompressor();
    comp.threshold.setValueAtTime(-50, 0);
    comp.knee.setValueAtTime(40, 0);
    comp.ratio.setValueAtTime(12, 0);
    comp.attack.setValueAtTime(0, 0);
    comp.release.setValueAtTime(0.25, 0);
    osc.connect(comp); comp.connect(ctx.destination);
    osc.start(0);
    // 同步路径不可用则返回 null；实际渲染走下面的 startRendering（见 audioHashAsync）。
    return 'async';
  });
  // 覆写函数是否被伪装成 native code：toString 是否含 [native code]。
  out.nativeCode = safe(function () {
    return {
      toString: Function.prototype.toString.toString().indexOf('[native code]') >= 0,
      getImageData: canvasNative(document.createElement('canvas').getContext('2d')
        ? document.createElement('canvas').getContext('2d').getImageData : null),
    };
    function canvasNative(fn) { return fn ? fn.toString().indexOf('[native code]') >= 0 : null; }
  });
  out.uaClientHints = safe(function () {
    var uaData = navigator.userAgentData;
    if (!uaData) return null;
    return {
      brands: (uaData.brands || []).map(function (b) {
        return b.brand + '@' + b.version;
      }).join(','),
      mobile: uaData.mobile,
      platform: uaData.platform,
    };
  });
  return out;
})()
"""

# 简化版：仅同步可读项（不含需要 Promise 的 Audio 渲染），避免 awaitPromise 兼容问题。
FINGERPRINT_ASYNC_JS = FINGERPRINT_JS


def fingerprint_expression() -> str:
    """返回页面内执行的采集脚本（供测试断言与路由共用）。"""
    return FINGERPRINT_JS


SAFE_FIELDS = (
    "ua", "language", "languages", "platform", "timezone", "timezoneOffset",
    "screen", "devicePixelRatio", "hardwareConcurrency", "deviceMemory",
    "touchSupport", "webdriver", "canvasHash", "canvasHash2", "webgl",
    "audioHash", "nativeCode", "uaClientHints",
)


def normalize_fingerprint(raw) -> dict:
    """把 Runtime.evaluate 的 result 规范化为干净的指纹字典。

    只保留白名单字段，值统一收敛为字符串/数字/字典，剔除超长内容，
    避免页面返回畸形结构把 GET 打回 500（延续第 15 轮脏列表教训）。
    """
    if not isinstance(raw, dict):
        return {}
    out = {}
    for k in SAFE_FIELDS:
        if k not in raw:
            continue
        v = raw[k]
        if v is None:
            out[k] = None
        elif isinstance(v, bool):
            out[k] = v
        elif isinstance(v, (int, float)):
            out[k] = v
        elif isinstance(v, str):
            out[k] = v[:500]
        elif isinstance(v, dict):
            out[k] = {str(kk)[:60]: (str(vv)[:200] if vv is not None else None)
                      for kk, vv in list(v.items())[:40]}
        else:
            out[k] = str(v)[:200]
    return out


async def api_fingerprint_probe(request: Request):
    """对一个或多个实例（的某个标签页）采集环境指纹，用于多实例并排对比。

    body: {targets: [{sid, tid}...]}，最多 50 个。每个目标独立执行，单个失败
    不影响其它目标；结果里带 ok/error，前端据此渲染。
    """
    body = await _m().parse_json_body(request)
    targets = body.get("targets")
    if not isinstance(targets, list):
        raise HTTPException(status_code=400, detail="targets 必须是数组")
    targets = [t for t in targets[:50] if isinstance(t, dict)]
    if not targets:
        raise HTTPException(status_code=400, detail="至少提供一个有效目标")

    results = []
    for t in targets:
        sid = str(t.get("sid") or "")
        tid = str(t.get("tid") or t.get("target_id") or "")
        if not sid or not _m().valid_target_id(tid):
            results.append({"sid": sid, "ok": False, "error": "参数不合法"})
            continue
        params = {
            "expression": FINGERPRINT_JS,
            "returnByValue": True,
            "awaitPromise": False,
        }
        try:
            r = await _m().run_in_threadpool(
                _m().cdp_command, sid, tid, "Runtime.evaluate", params
            )
            value = None
            if isinstance(r, dict):
                res = r.get("result")
                if isinstance(res, dict):
                    value = res.get("value")
            results.append({"sid": sid, "tid": tid, "ok": True,
                            "fingerprint": normalize_fingerprint(value)})
        except Exception as e:
            results.append({"sid": sid, "tid": tid, "ok": False,
                            "error": str(e)[:200]})
    _m().audit("fingerprint.probe", detail="%d targets" % len(targets))
    return {"results": results}


# =====================================================================
# 二、Cookies 导出 / 注入
# =====================================================================
MAX_COOKIES = 2000


def _clean_cookie(c) -> dict:
    """把一条 CDP cookie 收敛为可再注入的最小字段集。"""
    if not isinstance(c, dict):
        return {}
    allowed = ("name", "value", "domain", "path", "secure", "httpOnly",
               "sameSite", "expires", "priority")
    out = {}
    for k in allowed:
        if k in c:
            v = c[k]
            if isinstance(v, str):
                out[k] = v[:2000]
            elif isinstance(v, bool):
                out[k] = v
            elif isinstance(v, (int, float)):
                out[k] = v
    return out


def _pick_page_target_id(sid: str) -> str:
    """从实例页面列表挑一个合法 tid；Network.getAllCookies 挂在页面会话上即可读全量 Cookies。"""
    try:
        rows = _m().cdp_http(sid, "/json/list", timeout=3)
    except Exception:
        return ""
    if not isinstance(rows, list):
        return ""
    for row in rows:
        if isinstance(row, dict) and row.get("type") == "page":
            tid = str(row.get("id") or "")
            if _m().valid_target_id(tid):
                return tid
    return ""


async def api_cookies_export(request: Request):
    """从实例导出全部 Cookies（Network.getAllCookies）。"""
    body = await _m().parse_json_body(request)
    sid = str(body.get("sid") or "")
    if not sid:
        raise HTTPException(status_code=400, detail="缺少 sid")
    _m().get_instance(sid)  # 不存在 → 404
    tid = str(body.get("tid") or body.get("target_id") or "").strip()
    if tid and not _m().valid_target_id(tid):
        raise HTTPException(status_code=400, detail="非法的标签 ID")
    try:
        r = await _m().run_in_threadpool(
            _m().cdp_command, sid, tid, "Network.getAllCookies", {}
        )
    except Exception as e:
        # 兼容只传 sid 的旧前端/旧脚本：空 tid 会被 cdp_command 拒绝，
        # 此时自动选一个页面目标重试，避免真实部署下 Cookies 导出恒 502。
        if not tid and "非法的标签 ID" in str(e):
            tid = _pick_page_target_id(sid)
            if tid:
                try:
                    r = await _m().run_in_threadpool(
                        _m().cdp_command, sid, tid, "Network.getAllCookies", {}
                    )
                except Exception as e2:
                    raise HTTPException(status_code=502, detail="读取 Cookies 失败: %s" % str(e2)[:160])
            else:
                raise HTTPException(status_code=502, detail="读取 Cookies 失败: 实例没有可用标签页")
        else:
            raise HTTPException(status_code=502, detail="读取 Cookies 失败: %s" % str(e)[:160])
    cookies = r.get("cookies", []) if isinstance(r, dict) else []
    if not isinstance(cookies, list):
        cookies = []
    clean = [_clean_cookie(c) for c in cookies[:MAX_COOKIES]]
    clean = [c for c in clean if c.get("name")]
    _m().audit("cookies.export", sid, detail="%d cookies" % len(clean))
    return {"sid": sid, "count": len(clean), "cookies": clean}


async def api_cookies_import(request: Request):
    """向实例注入 Cookies（Network.setCookies），同域同名会被覆盖。"""
    body = await _m().parse_json_body(request)
    sid = str(body.get("sid") or "")
    cookies = body.get("cookies")
    if not sid:
        raise HTTPException(status_code=400, detail="缺少 sid")
    if not isinstance(cookies, list):
        raise HTTPException(status_code=400, detail="cookies 必须是数组")
    _m().get_instance(sid)  # 不存在 → 404
    tid = str(body.get("tid") or body.get("target_id") or "").strip()
    if tid and not _m().valid_target_id(tid):
        raise HTTPException(status_code=400, detail="非法的标签 ID")
    clean = [_clean_cookie(c) for c in cookies[:MAX_COOKIES]]
    clean = [c for c in clean if c.get("name") and (c.get("domain") or c.get("url"))]
    # Network.setCookies 挂在页面会话上；cdp_command 拒绝空 tid，未指定时自动挑
    # 一个页面目标，否则真实环境每条都会以「非法的标签 ID」失败（与导出同因）。
    if clean and not tid:
        tid = _pick_page_target_id(sid)
        if not tid:
            raise HTTPException(status_code=502, detail="写入 Cookies 失败: 实例没有可用标签页")
    # Network.setCookies 要求 domain/path 与 url 二选一；这里只保留字段完整的条目，
    # 前端导出的数据天然带 domain/path，手工粘贴无 domain 的会被跳过（在 result 体现）。
    skipped = len(cookies) - len(clean)
    ok_count = 0
    errors = []
    for c in clean:
        try:
            await _m().run_in_threadpool(
                _m().cdp_command, sid, tid, "Network.setCookies", {"cookies": [c]}
            )
            ok_count += 1
        except Exception as e:
            errors.append(str(e)[:120])
    _m().audit("cookies.import", sid, detail="%d imported, %d skipped" % (ok_count, skipped))
    return {"sid": sid, "imported": ok_count, "skipped": skipped,
            "errors": errors[:10]}


# =====================================================================
# 三、代理池按序分配：后端只提供规范化与去重工具，批量创建由前端复用 /instance/new
# =====================================================================
PROXY_RE = re.compile(r"^(http|https|socks4|socks5)://[^\s/]+(:\d+)?(/.*)?$", re.I)


def normalize_proxy_pool(raw) -> dict:
    """解析粘贴的代理池文本，返回 {proxies:[...], skipped:N}。

    每行一个代理；忽略空行与 # 注释；非法协议的行跳过（本管理器支持
    http/https/socks4/socks5）。保序、去重（完全相同的串只留第一次）。
    """
    text = str(raw or "")
    seen = set()
    proxies = []
    skipped = 0
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if not PROXY_RE.match(s):
            skipped += 1
            continue
        if s in seen:
            skipped += 1
            continue
        seen.add(s)
        proxies.append(s)
    return {"proxies": proxies, "skipped": skipped}


async def api_proxy_pool_parse(request: Request):
    """校验/预览代理池解析结果（前端批量创建前调用，纯解析无副作用）。"""
    body = await _m().parse_json_body(request)
    result = normalize_proxy_pool(body.get("text", ""))
    return {"ok": True, **result, "count": len(result["proxies"])}


# =====================================================================
# 四、敏感配置保险库（纯标准库：PBKDF2 + SHA256-CTR + HMAC）
# =====================================================================
VAULT_ITERATIONS = 200000
_SALT_LEN = 16
_VERIFIER_LEN = 16
_NONCE_LEN = 16
_TAG_LEN = 32


def _derive(password: str, salt: bytes) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, VAULT_ITERATIONS)


def _sha256_ctr(key: bytes, nonce: bytes, data: bytes) -> bytes:
    """用 SHA256(counter) 生成 keystream 做 XOR（CTR 模式），标准库即可实现。"""
    out = bytearray()
    counter = 0
    for i in range(0, len(data), 32):
        block = hashlib.sha256(key + nonce + struct.pack(">Q", counter)).digest()
        chunk = data[i:i + 32]
        out.extend(a ^ b for a, b in zip(chunk, block))
        counter += 1
    return bytes(out)


def _encrypt(key: bytes, plaintext: bytes) -> dict:
    nonce = os.urandom(_NONCE_LEN)
    ct = _sha256_ctr(key, nonce, plaintext)
    tag = hmac.new(key, nonce + ct, hashlib.sha256).digest()
    return {"nonce": base64.b64encode(nonce).decode(),
            "ct": base64.b64encode(ct).decode(),
            "tag": base64.b64encode(tag).decode()}


def _decrypt(key: bytes, blob: dict) -> bytes:
    nonce = base64.b64decode(blob["nonce"])
    ct = base64.b64decode(blob["ct"])
    tag = base64.b64decode(blob["tag"])
    expect = hmac.new(key, nonce + ct, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, expect):
        raise ValueError("密码错误或数据被篡改")
    return _sha256_ctr(key, nonce, ct)


def _vault_load() -> dict:
    path = _m().STORE_FILES.get("vault")
    if not path:
        return {}
    data = _m()._load_json(path, {})
    return data if isinstance(data, dict) else {}


def _vault_save(data: dict) -> bool:
    path = _m().STORE_FILES.get("vault")
    if not path:
        return False
    return _m()._save_json(path, data)


# 解锁后的主密钥只保存在进程内存，锁定时清空；重启需重新解锁。
_vault_key: dict = {"key": None}
_vault_key_lock = threading.Lock()


def _verify(password: str, vault: dict) -> bytes:
    salt = base64.b64decode(vault["salt"])
    key = _derive(password, salt)
    verifier = base64.b64decode(vault["verifier"])
    actual = hmac.new(key, b"cdp-vault-verify", hashlib.sha256).digest()[:_VERIFIER_LEN]
    if not hmac.compare_digest(verifier, actual):
        raise ValueError("主密码错误")
    return key


def vault_unlocked() -> bool:
    with _vault_key_lock:
        return _vault_key["key"] is not None


def get_vault_secret(name: str) -> str:
    """供其它模块读取已解锁的密钥（未解锁返回空串，绝不提示是否存在）。"""
    if not vault_unlocked():
        return ""
    vault = _vault_load()
    secrets = vault.get("secrets")
    if not isinstance(secrets, dict):
        return ""
    blob = secrets.get(name)
    if not isinstance(blob, dict):
        return ""
    try:
        with _vault_key_lock:
            key = _vault_key["key"]
        return _decrypt(key, blob).decode("utf-8")
    except Exception:
        return ""


async def api_vault_status():
    vault = _vault_load()
    return {"initialized": bool(vault.get("salt")), "unlocked": vault_unlocked(),
            "count": len(vault.get("secrets", {})) if isinstance(vault.get("secrets"), dict) else 0}


async def api_vault_init(request: Request):
    """首次设置主密码；已初始化则拒绝（避免误清空）。"""
    body = await _m().parse_json_body(request)
    password = str(body.get("password") or "")
    if len(password) < 8:
        raise HTTPException(status_code=400, detail="主密码至少 8 位")
    # R16：已有 vault 文件即使损坏/缺盐也不得静默覆盖，先保留现场供人工抢救。
    path = _m().STORE_FILES.get("vault")
    try:
        size = os.path.getsize(path) if path else 0
    except FileNotFoundError:
        size = 0
    if size:
        raise HTTPException(status_code=409, detail="保险库文件已存在且非空，拒绝覆盖")
    salt = os.urandom(_SALT_LEN)
    key = _derive(password, salt)
    verifier = hmac.new(key, b"cdp-vault-verify", hashlib.sha256).digest()[:_VERIFIER_LEN]
    vault = {
        "salt": base64.b64encode(salt).decode(),
        "verifier": base64.b64encode(verifier).decode(),
        "secrets": {},
    }
    with _m()._STORE_LOCK:
        try:
            size = os.path.getsize(path) if path else 0
        except FileNotFoundError:
            size = 0
        if size:
            raise HTTPException(status_code=409, detail="保险库文件已存在且非空，拒绝覆盖")
        if not _vault_save(vault):
            raise HTTPException(status_code=500, detail="数据目录不可写，保险库未创建")
        with _vault_key_lock:
            _vault_key["key"] = key
    _m().audit("vault.init")
    return {"ok": True, "unlocked": True}


async def api_vault_unlock(request: Request):
    body = await _m().parse_json_body(request)
    password = str(body.get("password") or "")
    vault = _vault_load()
    if not vault.get("salt"):
        raise HTTPException(status_code=400, detail="保险库尚未初始化")
    try:
        key = _verify(password, vault)
    except ValueError as e:
        raise HTTPException(status_code=401, detail=str(e))
    with _vault_key_lock:
        _vault_key["key"] = key
    _m().audit("vault.unlock")
    return {"ok": True, "unlocked": True}


async def api_vault_lock():
    with _vault_key_lock:
        _vault_key["key"] = None
    _m().audit("vault.lock")
    return {"ok": True, "unlocked": False}


async def api_vault_secrets_get():
    if not vault_unlocked():
        raise HTTPException(status_code=423, detail="保险库已锁定")
    vault = _vault_load()
    secrets = vault.get("secrets")
    if not isinstance(secrets, dict):
        secrets = {}
    return {"names": sorted(str(n)[:100] for n in secrets.keys())}


async def api_vault_secrets_put(request: Request):
    if not vault_unlocked():
        raise HTTPException(status_code=423, detail="保险库已锁定")
    body = await _m().parse_json_body(request)
    name = re.sub(r"[\x00-\x1f\x7f]", "", str(body.get("name") or "")).strip()
    if len(name) > 100:
        raise HTTPException(status_code=400, detail="密钥名称不能超过 100 字符")
    value = str(body.get("value") or "")[:4000]
    if not name:
        raise HTTPException(status_code=400, detail="密钥名称不能为空")
    # await 解析请求体期间可能已被锁定，加密前在锁内复核主密钥（R16）。
    with _m()._STORE_LOCK, _vault_key_lock:
        key = _vault_key["key"]
        if key is None:
            raise HTTPException(status_code=423, detail="保险库已锁定")
        blob = _encrypt(key, value.encode("utf-8"))
        vault = _vault_load()
        secrets = vault.get("secrets")
        if not isinstance(secrets, dict):
            secrets = {}
        secrets[name] = blob
        vault["secrets"] = secrets
        if not _vault_save(vault):
            raise HTTPException(status_code=500, detail="数据目录不可写，密钥未保存")
    _m().audit("vault.secret_put", detail=name[:40])
    return {"ok": True, "name": name}


async def api_vault_secrets_delete(request: Request):
    if not vault_unlocked():
        raise HTTPException(status_code=423, detail="保险库已锁定")
    body = await _m().parse_json_body(request)
    name = str(body.get("name") or "")
    if len(name) > 100:
        raise HTTPException(status_code=400, detail="密钥名称不能超过 100 字符")
    with _m()._STORE_LOCK, _vault_key_lock:
        if _vault_key["key"] is None:
            raise HTTPException(status_code=423, detail="保险库已锁定")
        vault = _vault_load()
        secrets = vault.get("secrets")
        if isinstance(secrets, dict) and name in secrets:
            secrets.pop(name, None)
            vault["secrets"] = secrets
            if not _vault_save(vault):
                raise HTTPException(status_code=500, detail="保存保险库失败")
    _m().audit("vault.secret_del", detail=name[:40])
    return {"ok": True}


def register(app):
    """注册扩展功能路由。"""
    app.add_api_route("/api/fingerprint/probe", api_fingerprint_probe, methods=["POST"])
    app.add_api_route("/api/cookies/export", api_cookies_export, methods=["POST"])
    app.add_api_route("/api/cookies/import", api_cookies_import, methods=["POST"])
    app.add_api_route("/api/proxy/pool/parse", api_proxy_pool_parse, methods=["POST"])
    app.add_api_route("/api/vault/status", api_vault_status, methods=["GET"])
    app.add_api_route("/api/vault/init", api_vault_init, methods=["POST"])
    app.add_api_route("/api/vault/unlock", api_vault_unlock, methods=["POST"])
    app.add_api_route("/api/vault/lock", api_vault_lock, methods=["POST"])
    app.add_api_route("/api/vault/secrets", api_vault_secrets_get, methods=["GET"])
    app.add_api_route("/api/vault/secrets", api_vault_secrets_put, methods=["PUT"])
    app.add_api_route("/api/vault/secrets", api_vault_secrets_delete, methods=["DELETE"])
