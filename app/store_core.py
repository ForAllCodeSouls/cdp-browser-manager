"""通用持久化扩展：审计日志 / 标签 / 脚本片段 / 实例模板 / 录制脚本。

从 main.py 拆出（2026-12-01 巨型单文件拆分第一批）。约定：
- 本模块的所有符号由 main.py 通过 `from store_core import *` 重导出，
  命名空间与拆分前完全一致，外部调用 `main.store_load(...)` 不受影响。
- 对 main 全局的依赖用 `_m()` 运行时访问而非 import 快照，保证测试
  `patch.object(main, "_load_json", ...)` 等打桩仍然生效。
- 路由通过模块末尾的 `register(app)` 统一注册到 FastAPI 实例（不在 import 时绑定）。
"""

import json
import os
import sys
import time
import uuid
from contextvars import ContextVar
from pathlib import Path
from typing import Dict

from fastapi import HTTPException, Request
from starlette.concurrency import run_in_threadpool


if __package__:
    from .deps import get_deps, fallback_main
else:
    from deps import get_deps, fallback_main

# M-46：显式依赖边界（详见 deps.py）。
REQUIRED_DEPS = (
    "_STORE_LOCK", "_load_json", "_mask_secrets_text", "_save_json",
    "app", "log", "parse_json_body", "require_approval",
)


def _m():
    """兼容层：优先用 main 显式绑定的受限依赖视图，未绑定时回退旧反射。"""
    deps = get_deps(sys.modules[__name__])
    if deps is not None:
        return deps
    return fallback_main(__name__)


# 扩展功能基础设施：通用持久化（审计日志 / 标签 / 脚本库 / 模板 / 定时任务 /
# 录制脚本共用）。沿用 DATA_DIR 挂载，容器重建不丢；_STORE_LOCK 保证读写原子。
# M-46：数据目录由本模块按同一公式自持，import 期不再访问 main（独立导入前提）。
DATA_DIR = Path(os.environ.get("DATA_DIR", str(Path(__file__).resolve().parent / "data")))
# 库级容量上限：持续新增不同 ID 会让整文件 JSON 无限膨胀，读改写成本随之恶化
TAGS_MAX = 500
SNIPPETS_MAX = 200
TEMPLATES_MAX = 100
RECORDINGS_MAX = 200
TEMPLATE_CONFIG_MAX_BYTES = 64 * 1024
STORE_FILES = {
    "audit": DATA_DIR / "audit_log.json",
    "tags": DATA_DIR / "instance_tags.json",
    "snippets": DATA_DIR / "js_snippets.json",
    "templates": DATA_DIR / "instance_templates.json",
    "schedules": DATA_DIR / "schedules.json",
    "recordings": DATA_DIR / "recordings.json",
    # CDP 脚本注入：自定义脚本库（内置脚本在 scripts_builtin.py 里，不落盘）。
    "inject_scripts": DATA_DIR / "inject_scripts.json",
    # 实例显示名/备注：sid -> {name, note}。与容器 label 解耦，运行中也改得动。
    "instance_meta": DATA_DIR / "instance_meta.json",
    # 异常主动通知配置：{enabled, url, events:[...]}，Webhook 推送目标。
    "notify_config": DATA_DIR / "notify_config.json",
    # 敏感配置保险库：{salt, verifier, secrets:{name: blob}}，主密码永不落盘。
    "vault": DATA_DIR / "vault.json",
    # 全局抓包过滤规则：{hide_types, hide_status, hide_keywords, hide_regex, only_keywords}。
    "sniff_filters": DATA_DIR / "sniff_filters.json",
}

# CDP 脚本注入的运行态：注入记录 + 自动跟随新标签守护。
# 记录不是持久化数据：实例停止即失效，重启后 identifier 也已失效。
INJECTIONS: Dict[str, list] = {}
WATCHERS: Dict[str, dict] = {}


def store_load(kind: str, default=None):
    if kind not in STORE_FILES:
        raise ValueError("未知存储类型: " + kind)
    with _m()._STORE_LOCK:
        return _m()._load_json(STORE_FILES[kind], default if default is not None else [])


def store_save(kind: str, data) -> bool:
    if kind not in STORE_FILES:
        raise ValueError("未知存储类型: " + kind)
    with _m()._STORE_LOCK:
        return _m()._save_json(STORE_FILES[kind], data)


def _load_list(kind: str) -> list:
    """按列表语义读取：存量文件被改成对象/标量时回落空列表。

    否则 tags/snippets 等端点会在 `items[idx] = ...`、`items.append(...)`
    上抛 TypeError/AttributeError，用户看到的是 500 而不是「数据坏了」。

    注意这里**保留**非 dict 元素：批量删除只针对目标 id，不能顺手清掉用户
    文件里的其它条目。要展示给面板时用 _public_list 过滤，不能在读取层丢。
    """
    data = store_load(kind, [])
    return data if isinstance(data, list) else []


def _public_list(rows: list) -> list:
    """面向面板的列表：剔除 null/标量，前端 map 才不会抛 TypeError。

    历史文件里常混有 `[null, {...}, 5]`。后端写路径虽已用 isinstance 守住，
    GET 若原样吐出，前端 `list.map(x => esc(x.name))` 遇到 null 直接抛错，
    整块列表白屏——而用户恰好没法在界面删掉那条脏数据。这里只在**响应边界**
    过滤：磁盘原数据保留，后续删除/保存不会误伤其它条目。
    """
    return [x for x in rows if isinstance(x, dict)]


def _load_dict(kind: str) -> dict:
    """按字典语义读取：存量文件被改成数组时回落空字典（同理）。"""
    data = store_load(kind, {})
    return data if isinstance(data, dict) else {}


SAVE_FAILED_DETAIL = "数据目录不可写或磁盘已满，本次修改未保存，请检查 DATA_DIR 挂载"


def _save_or_500(kind: str, data) -> None:
    """保存类端点统一入口：写失败必须 500，不能再返回 ok 骗用户。

    审计写入是 best-effort（失败只告警），不在这里，保持独立。
    """
    if not store_save(kind, data):
        raise HTTPException(status_code=500, detail=SAVE_FAILED_DETAIL)


# 请求内"已手动审计"标记：处理器调用 audit() 后置 True，写操作统一审计中间件
# 据此跳过该请求，避免同一操作出现语义化 + http 两条重复记录。
# ContextVar 保证并发请求之间互不串扰；后台线程（schedule.run 等）不在请求
# 上下文里，读到默认 False，无副作用。
AUDIT_DONE = ContextVar("audit_done", default=False)


def _security():
    """惰性取安全与合规模块（清单 31–36）；缺失时返回 None（旧部署可降级）。"""
    try:
        if __package__:
            from . import security_core as mod
        else:
            import security_core as mod
        return mod
    except Exception:
        return None


def _anchor_after_write(rows) -> None:
    sec = _security()
    if sec is not None:
        try:
            sec.audit_anchor_after_write(rows)
        except Exception:
            pass


def _audit_append_locked(action: str, sid: str, host: str, detail: str) -> None:
    """审计写入主体（B-13）：load+append+save 合并进单次锁临界区。

    旧实现 store_load/store_save 各自加锁，两次加锁之间其他写者可能插队；
    合并后「读-改-写」原子完成。IO 失败只告警，绝不影响主操作。
    M-32：所有审计写入都在此单点掩码，字段里的 token/key/Bearer 等凭据
    不会以明文落盘（中间件 detail 里的 URL query 也可能带 ticket=）。
    """
    try:
        mask = _m()._mask_secrets_text
        with _m()._STORE_LOCK:
            # 必须走 _load_list：audit_log.json 被改成对象/标量时，裸
            # _load_json 会把它原样返回，rows.append 抛 AttributeError 被
            # 外层 except 吞掉——之后每一次写操作的审计都静默丢失，而面板
            # 因为 GET 侧走了 _load_list 只显示「暂无记录」，用户毫不知情。
            rows = _load_list("audit")
            rows.append({
                "ts": time.time(),
                "action": mask(action),
                "sid": mask(sid),
                "host": mask(host),
                "detail": mask(detail[:300]),
            })
            saved_rows = rows[-2000:]
            if not _m()._save_json(STORE_FILES["audit"], saved_rows):
                # 落盘失败时绝不能更新锚点：否则锚点指向从未持久化的记录，
                # 下次校验必然 mismatch 且无法自愈。锁内告警后直接返回。
                _m().log.warning("审计日志落盘失败，跳过锚点更新（本次记录未持久化）")
                return
            # 锚点更新放进同一存储临界区：与审计清空（先清日志再重置锚点）
            # 共享锁顺序，避免并发下锚点收到旧快照或被清空操作覆盖。
            _anchor_after_write(saved_rows)
    except Exception as e:
        _m().log.warning("审计日志写入失败: %s", e)


def audit(action: str, sid: str = "", host: str = "local", detail: str = "") -> None:
    """记一条语义化操作审计，写失败不影响主操作。最多保留 2000 条。

    同步版本：供后台线程（定时任务执行、自测等）调用；写完才返回。
    """
    AUDIT_DONE.set(True)
    _audit_append_locked(action, sid, host, detail)


async def audit_async(action: str, sid: str = "", host: str = "local", detail: str = "") -> None:
    """异步版本（B-13）：先在当前协程置 ContextVar，再把磁盘 IO 投到线程池。

    AUDIT_DONE 必须在调用方（请求）上下文里 set——写操作统一审计中间件靠
    它去重；IO 部分移出事件循环，2000 行 JSON 的读写不再阻塞并发请求。
    """
    AUDIT_DONE.set(True)
    await run_in_threadpool(_audit_append_locked, action, sid, host, detail)


async def api_audit_get(limit: int = 200):
    # 审计文件被改成对象/标量时 _load_list 回落空列表，切片不再 TypeError。
    rows = _public_list(_load_list("audit"))
    rows = rows[-max(1, min(limit, 2000)):][::-1]
    sec = _security()
    if sec is not None:
        try:
            rows = sec.redact_rows(rows)
        except Exception:
            pass
    return {"rows": rows}


async def api_audit_clear(request: Request):
    # 清单 29：清空审计默认属于高危操作，需要二次审批码（X-Approval-Id/Code）。
    _m().require_approval(request, "audit.clear", "审计日志")
    sec = _security()
    with _m()._STORE_LOCK:
        # 清空日志与重置锚点必须在同一存储临界区：追加线程也要先拿同一把
        # 锁（见 _audit_append_locked），否则「清空后、重置前」插入的新记录
        # 会拿到随即被作废的锚点，校验永远 mismatch。
        if not _m()._save_json(STORE_FILES["audit"], []):
            raise HTTPException(status_code=500, detail=SAVE_FAILED_DETAIL)
        if sec is not None:
            try:
                sec.audit_anchor_reset()
            except Exception:
                pass
    return {"ok": True}


# ---- 实例标签 / 备注：按 sid 存，跟随实例删除自动清理 ----
async def api_tags_get():
    return {"tags": _load_dict("tags")}


async def api_tags_set(sid: str, request: Request):
    body = await _m().parse_json_body(request)
    tags = _load_dict("tags")
    raw_tags = body.get("tags")
    if raw_tags is None:
        raw_tags = []
    # tags 必须是数组：以前直接迭代入参，字符串会被逐字符拆成标签
    # （"ab" → ["a","b"]），数字/布尔则 TypeError → 500。写接口入口即拒绝。
    if not isinstance(raw_tags, list):
        raise HTTPException(status_code=400, detail="tags 必须是数组")
    if sid not in tags and len(tags) >= TAGS_MAX:
        raise HTTPException(status_code=400, detail=f"最多保存 {TAGS_MAX} 条实例标签")
    entry = {
        "label": str(body.get("label") or "")[:80],
        "tags": [str(x)[:30] for x in raw_tags][:20],
    }
    tags[sid] = entry
    _save_or_500("tags", tags)
    await audit_async("tag.set", sid, detail=entry["label"])
    return {"ok": True, "entry": entry}


async def api_tags_delete(sid: str):
    tags = _load_dict("tags")
    # 未命中不写盘：存量文件是坏结构时，无意义的整文件覆盖会把原数据抹成空
    if sid not in tags:
        return {"ok": True, "removed": False}
    tags.pop(sid, None)
    _save_or_500("tags", tags)
    return {"ok": True, "removed": True}


# ---- 脚本片段库 ----
async def api_snippets_get():
    return {"snippets": _public_list(_load_list("snippets"))}


async def api_snippets_save(request: Request):
    body = await _m().parse_json_body(request)
    items = _load_list("snippets")
    item = {
        "id": str(body.get("id") or uuid.uuid4().hex),
        "name": str(body.get("name") or "未命名")[:60],
        "group": str(body.get("group") or "").strip()[:30],
        "code": str(body.get("code") or "")[:20000],
    }
    idx = next((i for i, x in enumerate(items)
                if isinstance(x, dict) and x.get("id") == item["id"]), -1)
    if idx < 0 and sum(1 for x in items if isinstance(x, dict)) >= SNIPPETS_MAX:
        raise HTTPException(status_code=400, detail=f"最多保存 {SNIPPETS_MAX} 条代码片段")
    if idx >= 0:
        items[idx] = item
    else:
        items.append(item)
    _save_or_500("snippets", items)
    return {"ok": True, "item": item}


async def api_snippets_delete(sid: str):
    items = _load_list("snippets")
    kept = [x for x in items
            if not isinstance(x, dict) or x.get("id") != sid]
    # 未命中不写盘：避免坏结构文件被无意义的整文件覆盖抹成空列表
    if len(kept) == len(items):
        return {"ok": True, "removed": False}
    _save_or_500("snippets", kept)
    return {"ok": True, "removed": True}


# ---- 实例配置模板 ----
async def api_templates_get():
    return {"templates": _public_list(_load_list("templates"))}


async def api_templates_save(request: Request):
    body = await _m().parse_json_body(request)
    items = _load_list("templates")
    cfg = body.get("config") or {}
    if not isinstance(cfg, dict):
        raise HTTPException(status_code=400, detail="config 必须是对象")
    # 模板配置整体序列化限长：单字段截断会破坏结构语义，按整包上限拒绝
    cfg_raw = json.dumps(cfg, ensure_ascii=False)
    if len(cfg_raw.encode("utf-8")) > TEMPLATE_CONFIG_MAX_BYTES:
        raise HTTPException(status_code=413, detail="模板配置超过大小上限")
    item = {
        "id": str(body.get("id") or uuid.uuid4().hex),
        "name": str(body.get("name") or "未命名模板")[:60],
        "config": cfg,
    }
    idx = next((i for i, x in enumerate(items)
                if isinstance(x, dict) and x.get("id") == item["id"]), -1)
    if idx < 0 and sum(1 for x in items if isinstance(x, dict)) >= TEMPLATES_MAX:
        raise HTTPException(status_code=400, detail=f"最多保存 {TEMPLATES_MAX} 条实例模板")
    if idx >= 0:
        items[idx] = item
    else:
        items.append(item)
    _save_or_500("templates", items)
    return {"ok": True, "item": item}


async def api_templates_delete(tid: str):
    items = _load_list("templates")
    kept = [x for x in items
            if not isinstance(x, dict) or x.get("id") != tid]
    if len(kept) == len(items):
        return {"ok": True, "removed": False}
    _save_or_500("templates", kept)
    return {"ok": True, "removed": True}


# ---- 录制脚本（前端事件序列，后端只存取） ----
def _clean_delay(v):
    try:
        d = float(v)
    except (TypeError, ValueError, OverflowError):
        return None
    if not 0 <= d < float("inf"):  # NaN / 负数 / 无穷值（无穷值转 int 会抛 OverflowError）
        return None
    return min(60000, int(d))


def _clean_rec_events(events) -> list:
    """录制事件入库规整（清单 22：支持前端编辑后回存）。

    只保留 click / key 两类可回放事件，字段白名单 + 数值范围收敛；最多 500 条。
    未知类型/畸形元素直接丢弃而不是 500——编辑后的脏数据不应阻断保存。
    """
    if not isinstance(events, list):
        return []
    out = []
    for ev in events[:500]:
        if not isinstance(ev, dict):
            continue
        t = str(ev.get("t") or "")
        if t == "click":
            item = {"t": "click"}
            for k, hi in (("x", 100000), ("y", 100000), ("vw", 100000), ("vh", 100000)):
                try:
                    item[k] = max(0, min(hi, int(round(float(ev.get(k) or 0)))))
                except (TypeError, ValueError, OverflowError):
                    item[k] = 0
            for k in ("nx", "ny"):
                try:
                    v = float(ev.get(k))
                    if v == v:
                        item[k] = max(0.0, min(1.0, v))
                except (TypeError, ValueError, OverflowError):
                    pass
        elif t == "key":
            key = str(ev.get("key") or "")
            if not key or len(key) > 40:
                continue
            item = {"t": "key", "key": key}
            code = str(ev.get("code") or "")
            if code and len(code) <= 40:
                item["code"] = code
            for k in ("ctrlKey", "metaKey", "altKey", "shiftKey"):
                if ev.get(k):
                    item[k] = True
        else:
            continue
        delay = _clean_delay(ev.get("delay"))
        if delay is not None:
            item["delay"] = delay
        out.append(item)
    return out


async def api_recordings_get():
    return {"recordings": _public_list(_load_list("recordings"))}


async def api_recordings_save(request: Request):
    body = await _m().parse_json_body(request)
    if "events" in body and not isinstance(body["events"], list):
        raise HTTPException(status_code=400, detail="events 必须是数组")
    items = _load_list("recordings")
    item = {
        "id": str(body.get("id") or uuid.uuid4().hex),
        "name": str(body.get("name") or "未命名录制")[:60],
        "events": [],
    }
    idx = next((i for i, x in enumerate(items)
                if isinstance(x, dict) and x.get("id") == item["id"]), -1)
    # 编辑已有录制但只改名称时保留原事件，避免静默清空用户脚本（R16）。
    if "events" in body:
        item["events"] = _clean_rec_events(body["events"])
    elif idx >= 0:
        prev = items[idx].get("events")
        item["events"] = _clean_rec_events(prev) if isinstance(prev, list) else []
    if idx >= 0:
        items[idx] = item
    else:
        if sum(1 for x in items if isinstance(x, dict)) >= RECORDINGS_MAX:
            raise HTTPException(status_code=400, detail=f"最多保存 {RECORDINGS_MAX} 条录制脚本")
        items.append(item)
    _save_or_500("recordings", items)
    return {"ok": True, "item": item}


async def api_recordings_delete(rid: str):
    items = _load_list("recordings")
    kept = [x for x in items
            if not isinstance(x, dict) or x.get("id") != rid]
    if len(kept) == len(items):
        return {"ok": True, "removed": False}
    _save_or_500("recordings", kept)
    return {"ok": True, "removed": True}


def register(app):
    """把本模块的路由注册到给定的 app 实例。

    main.py 在导入后调用本函数并传入自己的 app。这样即使测试里同时存在
    `import main` 与 `import app.main` 两套实例，各自的 app 也能拿到路由，
    不会像模块级 `app = _m().app` 那样绑定到先导入的那套导致路由丢失。
    """
    app.add_api_route("/api/audit", api_audit_get, methods=["GET"])
    app.add_api_route("/api/audit", api_audit_clear, methods=["DELETE"])
    app.add_api_route("/api/tags", api_tags_get, methods=["GET"])
    app.add_api_route("/api/tags/{sid}", api_tags_set, methods=["POST"])
    app.add_api_route("/api/tags/{sid}", api_tags_delete, methods=["DELETE"])
    app.add_api_route("/api/snippets", api_snippets_get, methods=["GET"])
    app.add_api_route("/api/snippets", api_snippets_save, methods=["POST"])
    app.add_api_route("/api/snippets/{sid}", api_snippets_delete, methods=["DELETE"])
    app.add_api_route("/api/templates", api_templates_get, methods=["GET"])
    app.add_api_route("/api/templates", api_templates_save, methods=["POST"])
    app.add_api_route("/api/templates/{tid}", api_templates_delete, methods=["DELETE"])
    app.add_api_route("/api/recordings", api_recordings_get, methods=["GET"])
    app.add_api_route("/api/recordings", api_recordings_save, methods=["POST"])
    app.add_api_route("/api/recordings/{rid}", api_recordings_delete, methods=["DELETE"])
