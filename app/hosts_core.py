"""多主机管理 API：主机清单 / 接入令牌。

从 main.py 拆出（2026-12-01 巨型单文件拆分）。底层工具（parse_remote_hosts /
load_ui_hosts / key_ok 等）仍留在 main.py 供多域共用；本模块只承载路由层，
所有对 main 的依赖走 `_m()` 运行时访问——测试对 main.API_KEY、
main.UI_HOSTS_FILE、main.LINK_TOKENS 等打桩因此仍然生效。
路由由 register(app) 注册到 main 自己的 app 实例。
"""

import sys
import json
import hashlib
import re
import secrets
import time
from pathlib import Path
from urllib.parse import urlsplit, urlencode
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse


if __package__:
    from .deps import get_deps, fallback_main
else:
    from deps import get_deps, fallback_main

# M-46：本模块真正使用的 main 全局，main 导入后显式绑定；_m() 仅作兼容层。
REQUIRED_DEPS = (
    "API_KEY", "LINK_TOKENS", "REMOTE_HOSTS", "UI_HOSTS_FILE", "UI_REMOTE_HOSTS",
    "_STORE_LOCK", "_mask_secret", "key_ok", "log", "long_lived_key_ok",
    "reload_hosts", "remote_request", "request_credential", "run_in_threadpool",
    "save_link_tokens", "save_ui_hosts", "valid_host_entry",
)


def _m():
    deps = get_deps(sys.modules[__name__])
    if deps is not None:
        return deps
    return fallback_main(__name__)


def _access():
    """惰性取多主机与权限模块（主机分组/标签）；不可用返回 None。"""
    try:
        if __package__:
            from . import access_core as mod
        else:
            import access_core as mod
        return mod
    except Exception:
        return None


def _host_with_meta(host: dict) -> dict:
    """主机条目附加分组/标签（清单 25），未设置时给空值保持字段稳定。"""
    ac = _access()
    meta = ac.host_meta(host.get("id", "")) if ac is not None else {"group": "", "tags": []}
    out = dict(host)
    out["group"] = meta["group"]
    out["tags"] = meta["tags"]
    return out


async def api_hosts(request: Request):
    """主机列表（免鉴权，供面板在输入密钥前判断是否需要鉴权）。

    未通过本机鉴权时不泄露远端主机信息，只返回 needs_key。
    removable=True 表示是面板里添加的，可在界面删除；
    环境变量 _m().REMOTE_HOSTS 配置的主机需在服务端修改。
    """
    needs_key = bool(_m().API_KEY) and not _m().key_ok(
        request.headers.get("x-api-key") or request.query_params.get("key", "")
    )
    with _m()._STORE_LOCK:
        ui_ids = {h["id"] for h in _m().UI_REMOTE_HOSTS}
    return {
        "auth_required": bool(_m().API_KEY),
        "needs_key": needs_key,
        "hosts": [] if needs_key else [
            _host_with_meta({"id": "local", "name": "本机", "base": "", "removable": False})
        ] + [
            _host_with_meta({"id": h["id"], "name": h["name"], "base": h["base"],
                             "removable": h["id"] in ui_ids})
            for h in _m().REMOTE_HOSTS
        ],
    }


def _derive_host_id(base: str) -> str:
    """从地址推导一个不冲突的主机标识，如 b.example.com -> b-example-com。"""
    host = (urlsplit(base).hostname or "").lower()
    slug = re.sub(r"[^a-z0-9_-]+", "-", host).strip("-")[:24] or "host"
    with _m()._STORE_LOCK:
        existing = {h["id"] for h in _m().REMOTE_HOSTS} | {"local"}
    hid, n = slug, 2
    while hid in existing:
        hid = f"{slug}-{n}"
        n += 1
    return hid


def _probe_remote(base: str, key: str):
    """添加前先试连远端 /api/list，验证地址可达且密钥正确。"""
    probe = {"id": "probe", "name": "probe", "base": base, "key": key}
    status, raw, _ = _m().remote_request(probe, "/api/list", "GET", None, 10.0)
    body = json.loads(raw.decode("utf-8", "replace"))
    if status != 200 or not isinstance(body, dict) or "instances" not in body:
        raise ValueError(f"远端返回异常（HTTP {status}）")


async def api_hosts_add(request: Request):
    """面板添加远程主机：粘贴对方面板「远程接入」生成的连接串（地址|令牌）。"""
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="请求体必须是 JSON")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")
    link = str(payload.get("link") or "").strip()
    if link:
        # 连接串格式：地址|令牌（令牌可为空，对方未启用鉴权时允许）
        if "|" not in link:
            raise HTTPException(
                status_code=400,
                detail="连接串格式应为：地址|令牌，例如 https://b.example.com|令牌",
            )
        base, key = link.split("|", 1)
        payload = {"base": base.strip(), "key": key.strip()}
    base = str(payload.get("base") or "").strip().rstrip("/")
    key = str(payload.get("key") or "").strip()
    name = str(payload.get("name") or "").strip()
    if not base.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="地址必须以 http:// 或 https:// 开头")
    hid = str(payload.get("id") or "").strip() or _derive_host_id(base)
    # R26：先做完整字段校验，再向远端发起探测——校验不过不外发任何请求。
    try:
        entry = _m().valid_host_entry({
            "id": hid, "name": name or (urlsplit(base).hostname or hid), "base": base, "key": key,
        })
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    try:
        await _m().run_in_threadpool(_probe_remote, base, key)
    except Exception as e:
        text = str(e)
        if "401" in text or "Unauthorized" in text:
            raise HTTPException(
                status_code=400,
                detail="远端开启了 API_KEY 鉴权，但连接串里的令牌无效",
            )
        raise HTTPException(
            status_code=400, detail="无法连接远端面板，请确认地址与网络可达：" + text
        )
    # R26：ID 唯一性判定与写入放同一临界区，并发添加不再互相覆盖。
    with _m()._STORE_LOCK:
        if str(payload.get("id") or "").strip() == "":
            existing = {h["id"] for h in _m().UI_REMOTE_HOSTS} | {"local"}
            slug = re.sub(r"[^a-z0-9_-]+", "-", (urlsplit(base).hostname or "").lower()
                          ).strip("-")[:24] or "host"
            n = 2
            while entry["id"] in existing:
                entry["id"] = f"{slug}-{n}"
                n += 1
        old = next((h for h in _m().UI_REMOTE_HOSTS if h["id"] == entry["id"]), None)
        _m().UI_REMOTE_HOSTS[:] = [h for h in _m().UI_REMOTE_HOSTS if h["id"] != entry["id"]]
        _m().UI_REMOTE_HOSTS.append(entry)
        saved = _m().save_ui_hosts()
        if not saved:
            # R26：落盘失败回滚内存（含恢复被覆盖的同 id 旧条目），并如实返回 500。
            _m().UI_REMOTE_HOSTS[:] = [
                h for h in _m().UI_REMOTE_HOSTS if h["id"] != entry["id"]]
            if old is not None:
                _m().UI_REMOTE_HOSTS.append(old)
        _m().reload_hosts()
    if not saved:
        raise HTTPException(
            status_code=500,
            detail="远程主机保存失败（数据目录不可写），请检查 DATA_DIR 挂载",
        )
    _m().log.info("面板添加远程主机 %s -> %s", entry["id"], entry["base"])
    return {"ok": True, "host": {"id": entry["id"], "name": entry["name"], "base": entry["base"]}}


async def api_hosts_delete(host_id: str, request: Request):
    """删除面板添加的远程主机（只移除接入关系，远端实例不受影响）。"""
    ac = _access()
    if ac is not None:
        # 清单 29：删除主机可被管理员纳入高危二次审批（默认不要求）。
        ac.require_approval(request, "hosts.delete", host_id)
    with _m()._STORE_LOCK:
        victim_idx = next(
            (i for i, h in enumerate(_m().UI_REMOTE_HOSTS) if h["id"] == host_id), None)
        if victim_idx is None:
            raise HTTPException(
                status_code=400,
                detail="该主机不是面板添加的（环境变量 REMOTE_HOSTS 配置的主机需在服务端修改）",
            )
        victim = _m().UI_REMOTE_HOSTS[victim_idx]
        del _m().UI_REMOTE_HOSTS[victim_idx]
        saved = _m().save_ui_hosts()
        if not saved:
            # R26：落盘失败回滚内存，并如实返回 500。
            _m().UI_REMOTE_HOSTS.insert(victim_idx, victim)
        _m().reload_hosts()
    if not saved:
        raise HTTPException(
            status_code=500,
            detail="远程主机删除保存失败（数据目录不可写），请检查 DATA_DIR 挂载",
        )
    if ac is not None:
        try:
            ac.drop_host_meta(host_id)
        except Exception:
            pass
    _m().log.info("面板删除远程主机 %s", host_id)
    return {"ok": True}


def _token_created(meta) -> int:
    """取令牌创建时间：存量/被篡改的 link_tokens.json 里 created 可能是字符串或
    非有限浮点（json.loads 默认接受 NaN），裸 int() 会 500，这里统一归 0。"""
    if not isinstance(meta, dict):
        return 0
    try:
        return int(meta.get("created", 0))
    except (TypeError, ValueError, OverflowError):
        return 0


async def api_link_tokens(request: Request):
    """列出本机接入令牌（被控端）。

    只接受长期凭据：短期票据若也能列/建/吊销令牌，就构成
    「60 秒票据 -> 永久接入令牌」的提权链。
    """
    if not _m().long_lived_key_ok(_m().request_credential(request)):
        raise HTTPException(status_code=401, detail="API 密钥无效或缺失")
    with _m()._STORE_LOCK:
        tokens = []
        for t, m in _m().LINK_TOKENS.items():
            meta = m if isinstance(m, dict) else {}
            role = meta.get("role") if meta.get("role") in ("admin", "operator", "viewer") else "admin"
            tokens.append({
                "masked": _m()._mask_secret(t), "created": _token_created(m), "token": t,
                # 清单 28：令牌带角色（旧令牌无 role 字段按管理员兼容）。
                "role": role, "name": str(meta.get("name") or "")[:40],
            })
    return {"auth_required": bool(_m().API_KEY), "tokens": tokens,
            "roles": ["admin", "operator", "viewer"]}


async def api_link_token_create(request: Request):
    """生成本机接入令牌：给其他主机的面板粘贴连接串（本机地址|令牌）用。

    可选 JSON 体 {"role": "admin|operator|viewer", "name": "用途备注"}；
    不带体或旧客户端默认管理员，行为与升级前一致。
    """
    if not _m().long_lived_key_ok(_m().request_credential(request)):
        raise HTTPException(status_code=401, detail="API 密钥无效或缺失")
    role, name = "admin", ""
    try:
        raw = await request.body()
        if raw:
            body = json.loads(raw.decode("utf-8", "replace"))
            if isinstance(body, dict):
                want_role = str(body.get("role") or "").strip() or "admin"
                if want_role not in ("admin", "operator", "viewer"):
                    raise HTTPException(status_code=400, detail="角色只能是 admin / operator / viewer")
                role = want_role
                name = str(body.get("name") or "").strip()[:40]
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")
    token = secrets.token_hex(24)
    with _m()._STORE_LOCK:
        _m().LINK_TOKENS[token] = {"created": int(time.time()), "role": role, "name": name}
        saved = _m().save_link_tokens()
        if not saved:
            # R26：落盘失败回滚内存，不让「保存失败却已生效」的令牌继续可用。
            _m().LINK_TOKENS.pop(token, None)
    if not saved:
        raise HTTPException(
            status_code=500,
            detail="令牌保存失败（数据目录不可写），请检查 DATA_DIR 挂载",
        )
    _m().log.info("生成新的本机接入令牌（角色 %s，当前共 %d 个）", role, len(_m().LINK_TOKENS))
    return {"ok": True, "token": token, "created": int(time.time()),
            "role": role, "name": name}


async def api_link_token_revoke(request: Request, token: str = ""):
    """吊销接入令牌：token 为空时吊销全部。吊销后旧连接串立即失效。

    token 的取值优先级（M-50）：query `?token=`（旧前端兼容）> `X-Token` 头
    > body JSON `{"token": ...}`——按此顺序取第一个非空值；body/header 不进
    访问日志，是前端迁移的目标形态。
    """
    if not _m().long_lived_key_ok(_m().request_credential(request)):
        raise HTTPException(status_code=401, detail="API 密钥无效或缺失")
    if not token:
        token = str(request.headers.get("x-token") or "").strip()
    allow_all = False
    if not token:
        try:
            body = await request.json()
        except Exception as exc:
            # 坏 JSON 不能退化为「吊销全部」，否则畸形请求会误删所有接入令牌。
            raise HTTPException(status_code=400, detail="请求体 JSON 无效") from exc
        if isinstance(body, dict):
            token = str(body.get("token") or "").strip()
            allow_all = body.get("all") is True
    if not token and not allow_all:
        # R26：批量吊销必须显式确认（body {"all": true}），空参数/空 body
        # 不再静默清空全部令牌——防误操作把所有主机的接入一次性打断。
        raise HTTPException(
            status_code=400,
            detail='吊销单个令牌请带 token；吊销全部需在请求体中显式传 {"all": true}',
        )
    with _m()._STORE_LOCK:
        removed = {}
        if token:
            if token not in _m().LINK_TOKENS:
                raise HTTPException(status_code=404, detail="令牌不存在或已吊销")
            removed[token] = _m().LINK_TOKENS.pop(token)
        else:
            removed = dict(_m().LINK_TOKENS)
            _m().LINK_TOKENS.clear()
        saved = _m().save_link_tokens()
        if not saved:
            # R26：落盘失败回滚内存，重启后不会出现「已吊销却复活」。
            _m().LINK_TOKENS.update(removed)
    if not saved:
        raise HTTPException(
            status_code=500,
            detail="令牌吊销保存失败（数据目录不可写），请检查 DATA_DIR 挂载",
        )
    # 不把可关联的令牌前缀写进日志，改记短哈希，便于排障又无法还原/串联令牌。
    digest = hashlib.sha256(str(token).encode("utf-8")).hexdigest()[:8]
    _m().log.info("吊销接入令牌%s（剩余 %d 个）", "全部" if not token else " #" + digest, len(_m().LINK_TOKENS))
    return {"ok": True}

def register(app):
    """原装饰器声明（拆分前在 main.py）：
    @app.get("/api/hosts")
    @app.post("/api/hosts")
    @app.delete("/api/hosts/{host_id}")
    @app.get("/api/link/token")
    @app.post("/api/link/token")
    @app.delete("/api/link/token")
    """
    app.add_api_route('/api/hosts', api_hosts, methods=["GET"])
    app.add_api_route('/api/hosts', api_hosts_add, methods=["POST"])
    app.add_api_route('/api/hosts/{host_id}', api_hosts_delete, methods=["DELETE"])
    app.add_api_route('/api/link/token', api_link_tokens, methods=["GET"])
    app.add_api_route('/api/link/token', api_link_token_create, methods=["POST"])
    app.add_api_route('/api/link/token', api_link_token_revoke, methods=["DELETE"])
