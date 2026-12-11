"""只读分享 API：全局令牌 + 有效期 + 观看页校验。

从 main.py 拆出（2026-12-01 巨型单文件拆分）。`require_manager_key` 与
`share_payload` 被多域共用，重导出后 main 命名空间不变；依赖走 `_m()`。
路由由 register(app) 注册。
"""

import sys
import json
import secrets
import time
from fastapi import HTTPException, Request


if __package__:
    from .deps import get_deps, fallback_main
else:
    from deps import get_deps, fallback_main

# M-46：显式依赖边界（详见 deps.py）。
REQUIRED_DEPS = (
    "API_KEY", "SHARE_STATE", "SHARE_TTLS", "_STORE_LOCK", "external_base",
    "key_ok", "log", "query_key_ok", "save_share",
)


def _m():
    deps = get_deps(sys.modules[__name__])
    if deps is not None:
        return deps
    return fallback_main(__name__)


def require_manager_key(request: Request):
    if _m().API_KEY and not _m().query_key_ok(request.query_params) and not _m().key_ok(
        request.headers.get("x-api-key", "")
    ):
        raise HTTPException(status_code=401, detail="API 密钥无效或缺失")


def share_payload(request: Request) -> dict:
    with _m()._STORE_LOCK:
        data = dict(_m().SHARE_STATE)
        data["sids"] = list(_m().SHARE_STATE["sids"])
    data["active"] = bool(data["token"]) and data["expires"] > time.time()
    data["url"] = (
        str(_m().external_base(request)).rstrip("/") + "/share?token=" + data["token"]
        if data["token"] else ""
    )
    return data


async def api_share_get(request: Request):
    require_manager_key(request)
    return share_payload(request)


async def api_share_update(request: Request):
    """更新分享实例列表与有效期；已有链接地址不变，只续期。"""
    require_manager_key(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="请求体不是合法 JSON")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")
    sids = body.get("sids") or []
    if not isinstance(sids, list):
        raise HTTPException(status_code=400, detail="sids 必须是数组")
    sids = [str(x) for x in sids if x][:100]
    try:
        ttl = int(body.get("ttl") or 86400)
    except Exception:
        ttl = 86400
    if ttl not in _m().SHARE_TTLS:
        raise HTTPException(status_code=400, detail="有效期只能是 1 小时 / 6 小时 / 24 小时 / 7 天")
    with _m()._STORE_LOCK:
        _m().SHARE_STATE["sids"] = sids
        _m().SHARE_STATE["ttl"] = ttl
        _m().SHARE_STATE["expires"] = int(time.time()) + ttl
        if not _m().SHARE_STATE["token"]:
            _m().SHARE_STATE["token"] = secrets.token_hex(24)
        saved = _m().save_share()
    if not saved:
        raise HTTPException(status_code=500, detail="分享配置保存失败（数据目录不可写）")
    _m().log.info("更新分享配置：%d 个实例，有效期 %d 秒", len(sids), ttl)
    return share_payload(request)


async def api_share_renew(request: Request):
    """重置分享令牌：旧链接立即失效，生成新链接。"""
    require_manager_key(request)
    with _m()._STORE_LOCK:
        _m().SHARE_STATE["token"] = secrets.token_hex(24)
        _m().SHARE_STATE["expires"] = int(time.time()) + _m().SHARE_STATE["ttl"]
        saved = _m().save_share()
    if not saved:
        raise HTTPException(status_code=500, detail="分享配置保存失败（数据目录不可写）")
    return share_payload(request)

def register(app):
    """原装饰器声明（拆分前在 main.py）：
    @app.get("/api/share")
    @app.post("/api/share")
    @app.post("/api/share/renew")
    """
    app.add_api_route('/api/share', api_share_get, methods=["GET"])
    app.add_api_route('/api/share', api_share_update, methods=["POST"])
    app.add_api_route('/api/share/renew', api_share_renew, methods=["POST"])
