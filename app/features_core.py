"""新增功能路由：实例显示名/备注、异常主动通知配置、配置备份/恢复。

从 main.py 以 register(app) 模式接入，所有对 main 的依赖走 `_m()` 运行时访问，
测试对 main.X 的 patch 仍然生效。命名/备注存 instance_meta.json（sid -> dict），
与容器 label 解耦，运行中也改得动；配置备份把 DATA_DIR 下所有持久化 JSON 打成一个
带版本号的归档，导入按白名单键恢复，绝不执行归档里的任何代码。
"""

import sys
import json
import time
import re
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
    "STORE_FILES", "DATA_DIR", "_load_json",
    "_save_json", "_STORE_LOCK", "INSTANCES", "LOCK", "require_approval",
)


def _m():
    deps = get_deps(sys.modules[__name__])
    if deps is not None:
        return deps
    return fallback_main(__name__)


def _store_load(kind: str, default):
    path = _m().STORE_FILES.get(kind)
    if not path:
        return default
    return _m()._load_json(path, default)


def _store_save(kind: str, data) -> bool:
    path = _m().STORE_FILES.get(kind)
    if not path:
        return False
    return _m()._save_json(path, data)


META_NAME_MAX = 48
META_NOTE_MAX = 200


def _clean_meta(raw) -> dict:
    """规范化一条显示名/备注，去掉控制字符并限长；空值视为清除。"""
    name = str(raw.get("name", "") or "")
    note = str(raw.get("note", "") or "")
    # 去掉控制字符（换行/制表等），保留可打印内容，避免破坏列表布局。
    name = re.sub(r"[\x00-\x1f\x7f]", "", name).strip()[:META_NAME_MAX]
    note = re.sub(r"[\x00-\x1f\x7f]", "", note).strip()[:META_NOTE_MAX]
    return {"name": name, "note": note}


def _all_meta() -> dict:
    data = _store_load("instance_meta", {})
    return data if isinstance(data, dict) else {}


async def api_instance_meta_get(sid: str):
    meta = _all_meta().get(sid)
    if not isinstance(meta, dict):
        meta = {"name": "", "note": ""}
    return {"sid": sid, "name": meta.get("name", ""), "note": meta.get("note", "")}


async def api_instance_meta_put(sid: str, request: Request):
    body = await _m().parse_json_body(request)
    _m().get_instance(sid)  # 实例不存在 → 404
    clean = _clean_meta(body)
    with _m()._STORE_LOCK:
        all_meta = _all_meta()
        if clean["name"] or clean["note"]:
            all_meta[sid] = clean
        else:
            all_meta.pop(sid, None)  # 都清空则删除记录，避免残留空条目
        ok = _store_save("instance_meta", all_meta)
    if not ok:
        raise HTTPException(status_code=500, detail="数据目录不可写，备注未保存")
    _m().audit("instance.meta", sid, detail=f"name={clean['name'][:20]}")
    return {"ok": True, "sid": sid, **clean}


# ---------------- 异常主动通知配置 ----------------
VALID_NOTIFY_EVENTS = ("oom", "exit", "offline")


def _clean_notify(raw) -> dict:
    enabled = bool(raw.get("enabled", False))
    url = str(raw.get("url", "") or "").strip()[:500]
    events = raw.get("events", [])
    if not isinstance(events, list):
        events = []
    events = [e for e in events if e in VALID_NOTIFY_EVENTS]
    return {"enabled": enabled, "url": url, "events": events}


def notify_config() -> dict:
    """供通知发送方读取当前配置（不经过 HTTP，其它模块可直接调用）。"""
    data = _store_load("notify_config", {})
    if not isinstance(data, dict):
        return {"enabled": False, "url": "", "events": []}
    return _clean_notify(data)


async def api_notify_get():
    return notify_config()


async def api_notify_put(request: Request):
    body = await _m().parse_json_body(request)
    clean = _clean_notify(body)
    # 仅允许 http(s) 的 Webhook 地址，杜绝 file:// 之类被误用。
    if clean["enabled"] and clean["url"]:
        low = clean["url"].lower()
        if not (low.startswith("http://") or low.startswith("https://")):
            raise HTTPException(status_code=400, detail="通知地址必须是 http:// 或 https://")
    if not _store_save("notify_config", clean):
        raise HTTPException(status_code=500, detail="数据目录不可写，通知配置未保存")
    _m().audit("notify.config", detail=",".join(clean["events"]) or "无事件")
    return {"ok": True, **clean}


# ---- 异常通知发送（供监控循环 / 主机拉取失败处调用） ----
# 去重冷却：同一 (事件+sid) 在冷却窗口内只推一次，避免 8 秒监控循环刷屏。
NOTIFY_COOLDOWN = 300
_notify_last: dict = {}
_notify_lock = threading.Lock()


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Webhook 不允许被重定向到其它地址，避免凭据/ payload 被转交第三方。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _post_webhook(url: str, payload: dict) -> None:
    """在后台线程里 POST JSON；任何失败只记日志，绝不影响主流程。"""
    try:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url, data=data, method="POST",
            headers={"Content-Type": "application/json"},
        )
        opener = urllib.request.build_opener(_NoRedirectHandler())
        with opener.open(req, timeout=5) as resp:
            resp.read(1024)
    except Exception as e:
        _m().log.warning("异常通知推送失败: %s", e)


def notify_event(event: str, sid: str, detail: str = "") -> bool:
    """按当前配置推送一条异常通知；冷却窗口内重复事件被抑制。

    返回是否真正发起了推送（用于测试断言）。事件名必须在白名单内。
    """
    if event not in VALID_NOTIFY_EVENTS:
        return False
    cfg = notify_config()
    if not cfg.get("enabled") or not cfg.get("url"):
        return False
    if event not in cfg.get("events", []):
        return False
    key = (event, sid)
    now = time.time()
    with _notify_lock:
        last = _notify_last.get(key, 0)
        if now - last < NOTIFY_COOLDOWN:
            return False
        _notify_last[key] = now
    payload = {
        "event": event,
        "sid": sid,
        "detail": detail[:300],
        "ts": now,
        "source": "cdp-manager",
    }
    threading.Thread(target=_post_webhook, args=(cfg["url"], payload), daemon=True).start()
    return True



# ---------------- 配置备份 / 恢复 ----------------
# 允许导出的持久化键（与 STORE_FILES 对齐），白名单杜绝导出任意文件。
BACKUP_KEYS = (
    "audit", "tags", "snippets", "templates", "schedules", "recordings",
    "inject_scripts", "instance_meta", "notify_config", "vault",
)
BACKUP_VERSION = 1
BACKUP_LIST_KEYS = frozenset((
    "audit", "snippets", "templates", "schedules", "recordings", "inject_scripts",
))
BACKUP_DICT_KEYS = frozenset((
    "tags", "instance_meta", "notify_config", "vault",
))


async def api_config_export():
    files = _m().STORE_FILES
    payload = {
        "format": "cdp-manager-backup",
        "version": BACKUP_VERSION,
        "exported_at": time.time(),
        "data": {},
        "failed": [],
    }
    missing = object()
    failed = []
    # 与写入共用 _STORE_LOCK，避免逐键读取混入不同批次数据（R16）。
    with _m()._STORE_LOCK:
        for key in BACKUP_KEYS:
            path = files.get(key)
            if not path:
                continue
            try:
                value = _m()._load_json(path, missing)
            except Exception as e:
                value = missing
                _m().log.warning("配置备份读取失败 (%s): %s", key, e)
            if value is missing:
                failed.append(key)
                continue
            payload["data"][key] = value
    payload["failed"] = failed
    detail = f"{len(payload['data'])} kinds"
    if failed:
        detail += ", 读取失败 " + ",".join(failed)
    _m().audit("config.export", detail=detail)
    return JSONResponse(payload)


async def api_config_import(request: Request):
    # 清单 29：恢复配置备份会覆盖多份数据文件，默认纳入高危二次审批。
    _m().require_approval(request, "config.restore", "配置备份")
    body = await _m().parse_json_body(request)
    if body.get("format") != "cdp-manager-backup":
        raise HTTPException(status_code=400, detail="不是有效的配置备份文件")
    version = body.get("version")
    if type(version) is not int or not 1 <= version <= BACKUP_VERSION:
        raise HTTPException(status_code=400, detail=f"不支持的备份版本: {version}")
    data = body.get("data")
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="备份 data 必须是对象")
    # 只恢复白名单键，且按键校验原本期望的 JSON 类型（list/dict），
    # 杜绝导入畸形数据把 GET 接口再打回 500（第 15 轮脏列表教训）。
    # 错型键沿用既定「跳过并返回 200」契约，同时在响应中显式列出，
    # 避免用户误以为该类配置已恢复。
    files = _m().STORE_FILES
    restored = []
    skipped = []
    pending = []
    for key in BACKUP_KEYS:
        if key not in data or key not in files:
            continue
        value = data[key]
        expect = list if key in BACKUP_LIST_KEYS else dict
        if not isinstance(value, expect):
            skipped.append(key)
            continue
        pending.append((key, Path(files[key]), value))
    # R16：落盘中途失败时，把已触碰文件按原始字节回滚，避免「报 500 却已部分恢复」。
    with _m()._STORE_LOCK:
        before = {}
        touched = []
        try:
            for _, path, _ in pending:
                try:
                    before[path] = path.read_bytes()
                except FileNotFoundError:
                    before[path] = None
            for key, path, value in pending:
                touched.append(path)
                try:
                    saved = _m()._save_json(files[key], value)
                except Exception as e:
                    _m().log.warning("配置恢复写入失败 (%s): %s", key, e)
                    saved = False
                if not saved:
                    raise OSError("写入失败: " + key)
                restored.append(key)
        except Exception as e:
            for path in reversed(touched):
                try:
                    if before.get(path) is None:
                        path.unlink(missing_ok=True)
                    else:
                        path.write_bytes(before[path])
                except Exception as rb_err:
                    _m().log.warning("配置恢复回滚失败 (%s): %s", path, rb_err)
            raise HTTPException(status_code=500, detail="配置恢复失败，已回滚已写入项: " + str(e)) from None
    _m().audit("config.import", detail=f"{len(restored)} kinds" +
               (", 跳过 " + ",".join(skipped) if skipped else ""))
    return {"ok": True, "restored": restored, "skipped": skipped}


def register(app):
    """注册新增功能路由（装饰器声明见各函数上方）。"""
    app.add_api_route('/api/instance/{sid}/meta', api_instance_meta_get, methods=["GET"])
    app.add_api_route('/api/instance/{sid}/meta', api_instance_meta_put, methods=["PUT"])
    app.add_api_route('/api/notify/config', api_notify_get, methods=["GET"])
    app.add_api_route('/api/notify/config', api_notify_put, methods=["PUT"])
    app.add_api_route('/api/config/export', api_config_export, methods=["GET"])
    app.add_api_route('/api/config/import', api_config_import, methods=["POST"])
