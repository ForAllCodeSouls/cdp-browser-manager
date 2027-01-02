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
    has_sids = "sids" in body
    if has_sids:
        raw_sids = body.get("sids")
        if not isinstance(raw_sids, list):
            raise HTTPException(status_code=400, detail="sids 必须是数组")
        sids = [str(x) for x in raw_sids if x][:100]
    else:
        sids = None  # 省略 sids 时保留原白名单；显式 [] 仍可清空
    try:
        ttl = int(body.get("ttl") or 86400)
    except Exception:
        ttl = 86400
    if ttl not in _m().SHARE_TTLS:
        raise HTTPException(status_code=400, detail="有效期只能是 1 小时 / 6 小时 / 24 小时 / 7 天")
    with _m()._STORE_LOCK:
        state = _m().SHARE_STATE
        before = dict(state)
        before["sids"] = list(state["sids"])
        now = time.time()
        # R26：白名单扩大（加入新实例）时轮换令牌——旧链接不自动获得
        # 新增实例的观看权限，管理员需把新链接重新发给观看者。
        expanded = bool(sids) and sids is not None and set(sids) - set(state["sids"])
        # 已过期的旧链接不静默复活：续期时也换发新令牌。
        if not state["token"] or state["expires"] <= now or expanded:
            state["token"] = secrets.token_hex(24)
            if expanded:
                _m().log.info("分享白名单扩大，轮换分享令牌（旧链接立即失效）")
        if sids is not None:
            state["sids"] = sids
        state["ttl"] = ttl
        state["expires"] = int(now) + ttl
        saved = _m().save_share()
        if not saved:
            # 落盘失败不得让内存先生效，否则返回 500 后配置却已变更。
            state.clear()
            state.update(before)
        count = len(state["sids"])
    if not saved:
        raise HTTPException(status_code=500, detail="分享配置保存失败（数据目录不可写）")
    _m().log.info("更新分享配置：%d 个实例，有效期 %d 秒", count, ttl)
    return share_payload(request)


async def api_share_renew(request: Request):
    """重置分享令牌：旧链接立即失效，生成新链接。"""
    require_manager_key(request)
    with _m()._STORE_LOCK:
        state = _m().SHARE_STATE
        before = dict(state)
        before["sids"] = list(state["sids"])
        state["token"] = secrets.token_hex(24)
        state["expires"] = int(time.time()) + state["ttl"]
        saved = _m().save_share()
        if not saved:
            state.clear()
            state.update(before)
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
