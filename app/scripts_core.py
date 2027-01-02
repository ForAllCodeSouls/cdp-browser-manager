"""CDP 脚本注入：指纹伪装 / 反调试 / 环境模拟 / 实用片段 + 注入记录与自动守护。

从 main.py 拆出（2026-12-01 巨型单文件拆分）。约定同 store_core.py：
符号由 main.py `from scripts_core import *` 重导出；对 main 的依赖走 `_m()`
运行时访问，保证 `patch.object(main, "cdp_http", ...)` 等打桩生效；
路由由 register(app) 注册到 main 自己的 app 实例（兼容双模块实例导入）。
"""

import sys
import json
import re
import time
import uuid
import threading
from urllib.parse import urlsplit
from fastapi import HTTPException, Request
from starlette.concurrency import run_in_threadpool as _noop

try:
    from .scripts_builtin import BUILTIN_SCRIPTS, BUILTIN_MAP, get_script
except ImportError:
    from scripts_builtin import BUILTIN_SCRIPTS, BUILTIN_MAP, get_script


if __package__:
    from .deps import get_deps, fallback_main
else:
    from deps import get_deps, fallback_main

# M-46：显式依赖边界（详见 deps.py）。
REQUIRED_DEPS = (
    "ALLOWED_CDP_DOMAINS", "ALLOWED_CDP_METHODS", "INJECTIONS", "LOCK", "WATCHERS",
    "audit", "cdp_command", "cdp_http", "container_ip_by_id", "container_ip_for_sid",
    "get_instance", "log", "run_in_threadpool", "store_load", "store_save",
    "valid_target_id",
)


def _m():
    """兼容层：优先用 main 显式绑定的受限依赖视图，未绑定时回退旧反射。"""
    deps = get_deps(sys.modules[__name__])
    if deps is not None:
        return deps
    return fallback_main(__name__)


# CDP 脚本注入：页面 JS 可见层的指纹伪装 / 反调试 / 环境模拟 / 实用片段。
# 与 stealth.py 的 UA/Client Hints 覆盖互补：stealth 改的是浏览器身份层，
# 这里改的是页面可读的 JS 对象层。网络层指纹（TLS/JA3、HTTP/2）不在范围内。
# ===========================================================================
def load_inject_scripts() -> dict:
    data = _m().store_load("inject_scripts", {})
    return data if isinstance(data, dict) else {}


def resolve_inject_script(script_id: str):
    builtin = get_script(script_id)
    if builtin:
        return builtin
    # 存量 inject_scripts.json 的值可能被篡改成非 dict；非 dict 无法作为脚本使用。
    found = load_inject_scripts().get(script_id)
    return found if isinstance(found, dict) else None


def all_inject_scripts() -> list:
    items = [{**s, "origin": "builtin"} for s in BUILTIN_SCRIPTS]
    for sid_, s in load_inject_scripts().items():
        # 跳过存量脏数据中的非 dict 值，避免 {**s} 抛 TypeError 导致 500。
        if isinstance(s, dict):
            items.append({**s, "id": sid_, "origin": "custom"})
    return items


def cdp_browser_ws_url(sid: str) -> str:
    info = _m().cdp_http(sid, "/json/version")
    url = str(info.get("webSocketDebuggerUrl", ""))
    if not url:
        raise RuntimeError("未获取到 browser WebSocket 地址")
    item = _m().get_instance(sid)
    ip = _m().container_ip_by_id(item.get("container_id"))
    if not ip:
        raise RuntimeError("容器网络未就绪")
    parsed = urlsplit(url)
    return f"ws://{ip}:{parsed.port or 9222}{parsed.path}"


def cdp_ws_call(url: str, method: str, params: dict = None,
                session_id: str = None, timeout: int = 6) -> dict:
    import websocket as ws_client

    ws = ws_client.create_connection(url, timeout=timeout, suppress_origin=True)
    try:
        call_id = 1
        msg = {"id": call_id, "method": method, "params": params or {}}
        if session_id:
            msg["sessionId"] = session_id
        ws.send(json.dumps(msg))
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            sett = getattr(ws, "settimeout", None)
            if callable(sett):
                try:
                    sett(max(0.05, remaining))
                except Exception:
                    pass
            try:
                data = json.loads(ws.recv())
            except Exception:
                break
            # 与 main.cdp_command 同口径：非对象帧直接跳过，避免 AttributeError
            # 变成一次莫名其妙的 502。
            if not isinstance(data, dict):
                continue
            if data.get("id") == call_id:
                if "error" in data:
                    raise RuntimeError(str(data["error"]))
                return data.get("result", {})
        raise RuntimeError("CDP 命令响应超时")
    finally:
        try:
            ws.close()
        except Exception:
            pass


# ===========================================================================
# 页面级常驻 CDP 会话（new_document 注入专用）
#
# Page.addScriptToEvaluateOnNewDocument 的注册与 identifier 都绑定在「注册它的
# 那条 WebSocket 连接」上：连接一关注册随即失效（真实 Chrome 实测：换一条连接
# 撤销报 `Script not found`，脚本也不再随后续导航执行）。所以 new_document 注入
# 必须复用常驻连接，撤销时回到同一条连接 remove —— 不能走每次新建连接的
# cdp_command，否则注入「看起来成功」实际从未生效、撤销必然 502。
# ===========================================================================
class _CdpError(RuntimeError):
    """CDP 协议层返回的 error（会话本身仍可用），与连接断开区分开。"""


class _InjectSession:
    """单条页面级 WS 连接上的串行 CDP 调用。"""

    def __init__(self, url: str):
        import websocket as ws_client

        self.ws = ws_client.create_connection(url, timeout=6, suppress_origin=True)
        # 会话唯一标识：注入记录的 identifier 只在注册它的这条连接上有效，
        # 撤销时必须确认当前会话仍是同一条，避免 identifier 在新连接上复用误删别的脚本。
        self.uid = uuid.uuid4().hex
        self.lock = threading.Lock()
        self.seq = 0
        # 实测：不先开 Page 域时 addScriptToEvaluateOnNewDocument 会被接受并返回
        # identifier，但脚本永远不会在新文档里执行（注册静默不生效）。
        try:
            self.call("Page.enable")
        except Exception:
            self.close()
            raise

    def alive(self) -> bool:
        return bool(getattr(self.ws, "connected", False))

    def call(self, method: str, params: dict = None, timeout: float = 6) -> dict:
        import websocket as ws_client

        with self.lock:
            self.seq += 1
            call_id = self.seq
            try:
                self.ws.send(json.dumps({
                    "id": call_id, "method": method, "params": params or {},
                }))
            except Exception as e:
                raise RuntimeError(f"CDP 会话已断开: {e}")
            deadline = time.monotonic() + timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                sett = getattr(getattr(self, "ws", None), "settimeout", None)
                if callable(sett):
                    try:
                        sett(max(0.05, remaining))
                    except Exception:
                        pass
                try:
                    raw = self.ws.recv()
                except ws_client.WebSocketTimeoutException:
                    continue
                except Exception as e:
                    raise RuntimeError(f"CDP 会话已断开: {e}")
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue
                if not isinstance(msg, dict):
                    continue
                if msg.get("id") == call_id:
                    if "error" in msg:
                        raise _CdpError(str(msg["error"]))
                    return msg.get("result", {})
            raise RuntimeError("CDP 命令响应超时")

    def close(self):
        try:
            self.ws.close()
        except Exception:
            pass


_INJECT_SESSIONS = {}  # (sid, tid) -> _InjectSession
_INJECT_GEN = {}       # sid -> 清理代次：close_inject_sessions 后，在途调用不得再重建会话
_INJECT_SESSIONS_LOCK = threading.Lock()


def _page_ws_url(sid: str, tid: str) -> str:
    if not _m().valid_target_id(tid):
        raise ValueError("非法的标签 ID")
    item = _m().get_instance(sid)
    ip = _m().container_ip_for_sid(item.get("sid") or sid, item)
    if not ip:
        raise RuntimeError("容器网络未就绪")
    return f"ws://{ip}:9222/devtools/page/{tid}"


def _get_inject_session(sid: str, tid: str, expect_gen=None) -> _InjectSession:
    key = (sid, tid)
    with _INJECT_SESSIONS_LOCK:
        # 代次校验与取/建会话必须在同一临界区：否则清理操作插在两步之间时，
        # 已取到旧代次的在途调用仍会建出一条清理后无人管理的常驻连接。
        if expect_gen is not None and _INJECT_GEN.get(sid, 0) != expect_gen:
            raise RuntimeError("实例已关闭，注入会话不再重建")
        sess = _INJECT_SESSIONS.get(key)
        if sess is not None and not sess.alive():
            _INJECT_SESSIONS.pop(key, None)
            sess.close()
            sess = None
        if sess is None:
            sess = _InjectSession(_page_ws_url(sid, tid))
            _INJECT_SESSIONS[key] = sess
        return sess


def _drop_inject_session(sid: str, tid: str, sess: _InjectSession = None) -> None:
    key = (sid, tid)
    with _INJECT_SESSIONS_LOCK:
        cur = _INJECT_SESSIONS.get(key)
        if cur is not None and (sess is None or cur is sess):
            _INJECT_SESSIONS.pop(key, None)
            cur.close()


def close_inject_sessions(sid: str = None) -> int:
    """关闭常驻注入会话（实例销毁时调用；不传 sid 则全部关闭）。

    同时推进对应 sid 的清理代次：已经取到旧代次的在途调用（如断线重试）不得再重建会话，
    否则实例销毁后又会留下一条与新进程无关的常驻连接。"""
    with _INJECT_SESSIONS_LOCK:
        if sid is None:
            keys = list(_INJECT_SESSIONS)
            for k in list(_INJECT_GEN):
                _INJECT_GEN[k] = _INJECT_GEN[k] + 1
        else:
            keys = [k for k in _INJECT_SESSIONS if k[0] == sid]
            _INJECT_GEN[sid] = _INJECT_GEN.get(sid, 0) + 1
        sessions = [_INJECT_SESSIONS.pop(k) for k in keys]
    for sess in sessions:
        sess.close()
    return len(sessions)


def inject_session_call(sid: str, tid: str, method: str, params: dict = None,
                        return_session: bool = False) -> dict:
    """在常驻页面会话上执行 CDP 命令；仅连接类失败时换新连接重试一次。

    CDP 业务错误（_CdpError，如 `Script not found`）原样抛出，不重试：
    新连接上结果只会一样，还会连带丢掉旧会话里已注册的脚本。
    调用期间若实例被清理（代次变化），不再重建会话。
    """
    with _INJECT_SESSIONS_LOCK:
        gen = _INJECT_GEN.get(sid, 0)
    last = None
    for _attempt in range(2):
        # 代次校验与取会话在 _get_inject_session 的同一次加锁内完成。
        sess = _get_inject_session(sid, tid, gen)
        try:
            res = sess.call(method, params)
            return (res, sess.uid) if return_session else res
        except _CdpError:
            raise
        except Exception as e:
            last = e
            _drop_inject_session(sid, tid, sess)
            with _INJECT_SESSIONS_LOCK:
                if _INJECT_GEN.get(sid, 0) != gen:
                    raise RuntimeError("实例已关闭，注入会话不再重建")
    raise last


def apply_inject_script(sid: str, tid: str, script: dict, mode: str) -> dict:
    if script.get("kind") == "cdp":
        method = str(script.get("method") or "")
        # CDP 白名单统一（M-11）：脚本通道与 /api/cdp 主端点共用同一边界
        if method not in _m().ALLOWED_CDP_METHODS:
            raise RuntimeError("脚本使用了未授权的 CDP 命令: " + (method or "(空)"))
        result = _m().cdp_command(sid, tid, method, script.get("params") or {})
        return {"identifier": "", "result": result, "mode": "cdp"}
    source = script.get("code", "")
    if not source.strip():
        raise RuntimeError("脚本内容为空")
    if mode == "new_document":
        # 注册绑定在连接上：必须走常驻会话，撤销才能在同一条连接上找到 identifier
        result, sess_uid = inject_session_call(
            sid, tid, "Page.addScriptToEvaluateOnNewDocument", {"source": source},
            return_session=True,
        )
        # result 正常是对象；代理/桩返回标量时 .get 会 AttributeError → 500
        ident = result.get("identifier", "") if isinstance(result, dict) else ""
        return {"identifier": ident, "result": result, "mode": mode, "session_uid": sess_uid}
    result = _m().cdp_command(
        sid, tid, "Runtime.evaluate",
        {"expression": source, "awaitPromise": False, "returnByValue": False},
    )
    if isinstance(result, dict) and "exceptionDetails" in result:
        raise RuntimeError("页面脚本执行异常: " + str(result["exceptionDetails"])[:200])
    return {"identifier": "", "result": result, "mode": mode}


def inject_watch_loop(sid: str, script_ids: list, stop_event: threading.Event):
    """browser 级守护：新标签出现时自动 attach 并注入脚本。

    注意 JS 脚本注册的是 addScriptToEvaluateOnNewDocument，只对后续导航生效；
    守护开启时已加载的页面需要手动刷新或单独执行「立即注入」。CDP 命令类脚本
    （如 Emulation.*）在 attach 后立即下发，无此限制。
    """
    import websocket as ws_client

    while not stop_event.is_set():
        ws = None
        try:
            url = cdp_browser_ws_url(sid)
            ws = ws_client.create_connection(url, timeout=2, suppress_origin=True)
            call_id = 0
            pending = {}

            def send(method, params=None, session_id=None, callback=None):
                nonlocal call_id
                call_id += 1
                msg = {"id": call_id, "method": method, "params": params or {}}
                if session_id:
                    msg["sessionId"] = session_id
                ws.send(json.dumps(msg))
                pending[call_id] = callback
                return call_id

            def install_scripts(session):
                # Page.enable 成功后再注册脚本：失败时不再下发并记告警。
                for script_id in script_ids:
                    script = resolve_inject_script(script_id)
                    if not script:
                        continue
                    try:
                        if script.get("kind") == "cdp":
                            method = str(script.get("method") or "")
                            if method not in _m().ALLOWED_CDP_METHODS:
                                _m().log.warning(
                                    "守护注入跳过未授权 CDP 命令 %s: %s", script_id, method
                                )
                                continue
                            send(method, script.get("params") or {}, session_id=session)
                        else:
                            send("Page.addScriptToEvaluateOnNewDocument",
                                 {"source": script.get("code", "")}, session_id=session)
                    except Exception as e:
                        _m().log.warning("守护注入 %s 失败: %s", script_id, e)

            def on_attach(result):
                session = (result or {}).get("sessionId")
                if not session:
                    return
                # 必须先在会话上开 Page 域，否则下面的 addScriptToEvaluateOnNewDocument
                # 只是被接受、脚本不会在新文档里执行（见 _InjectSession.__init__ 注释）。
                pid = send("Page.enable", {}, session_id=session)
                pending[pid] = lambda _res, _sess=session: install_scripts(_sess)

            def attach(target_id):
                send("Target.attachToTarget",
                     {"targetId": target_id, "flatten": True}, callback=on_attach)

            def on_targets(result):
                for target in (result or {}).get("targetInfos", []):
                    if target.get("type") == "page":
                        attach(target["targetId"])

            send("Target.setDiscoverTargets", {"discover": True})
            send("Target.getTargets", callback=on_targets)

            while not stop_event.is_set():
                try:
                    raw = ws.recv()
                except ws_client.WebSocketTimeoutException:
                    continue
                except Exception:
                    break
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue
                # 注入守护是长跑线程：非对象帧让 msg.get 抛 AttributeError 会打断
                # 整条接收循环，触发无谓重连并重新 attach 所有页面。
                if not isinstance(msg, dict):
                    continue
                if msg.get("id") in pending:
                    cb = pending.pop(msg["id"])
                    if "error" in msg:
                        # 丢弃 CDP error 会让注入失败被当成成功（面板仍显示守护运行中）。
                        _m().log.warning("守护注入 CDP 命令失败: %s",
                                         str(msg.get("error"))[:200])
                    elif cb:
                        try:
                            cb(msg.get("result", {}))
                        except Exception as e:
                            _m().log.warning("注入守护回调异常: %s", e)
                elif msg.get("method") == "Target.targetCreated":
                    target = msg.get("params", {}).get("targetInfo", {})
                    if target.get("type") == "page":
                        attach(target["targetId"])
        except Exception as e:
            _m().log.debug("注入守护 %s 暂时失败: %s", sid[:8], e)
        finally:
            if ws is not None:
                try:
                    ws.close()
                except Exception:
                    pass
        if not stop_event.is_set():
            stop_event.wait(2)


_WATCHER_LOCK = threading.Lock()


def _stop_watcher_locked(sid: str):
    old = _m().WATCHERS.pop(sid, None)
    if old:
        old["stop"].set()
        try:
            old["thread"].join(timeout=3)
        except Exception:
            pass


def start_inject_watcher(sid: str, script_ids: list) -> dict:
    # 同一 sid 的启停串行化：否则并发两次启动会各自停掉旧线程后互相覆盖登记，
    # 先起的那个线程再也拿不到 stop 事件，成为无法停止的遗留守护。
    with _WATCHER_LOCK:
        _stop_watcher_locked(sid)
        stop = threading.Event()
        thread = threading.Thread(
            target=inject_watch_loop, args=(sid, list(script_ids), stop),
            name=f"inject-watch-{sid[:8]}", daemon=True,
        )
        _m().WATCHERS[sid] = {"stop": stop, "thread": thread, "scripts": list(script_ids)}
        thread.start()
    return {"sid": sid, "scripts": list(script_ids), "running": True}


def stop_inject_watcher(sid: str):
    with _WATCHER_LOCK:
        _stop_watcher_locked(sid)


async def api_inject_scripts_list(request: Request):
    # 面板每次打开/切换主机都会拉脚本库，这里不写审计，避免无意义地膨胀审计日志。
    return {"items": all_inject_scripts()}


async def api_inject_scripts_save(request: Request):
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="无效的 JSON")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")
    script_id = str(payload.get("id", "") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", script_id):
        raise HTTPException(status_code=400, detail="脚本 ID 只能包含字母数字、下划线、点和连字符")
    if script_id in BUILTIN_MAP:
        raise HTTPException(status_code=400, detail="内置脚本不可覆盖")
    name = str(payload.get("name", "") or "").strip()
    code = str(payload.get("code", "") or "")
    kind = str(payload.get("kind", "js") or "js")
    if kind not in ("js", "cdp"):
        raise HTTPException(status_code=400, detail="脚本类型只能是 js 或 cdp")
    if not name:
        raise HTTPException(status_code=400, detail="缺少脚本名称")
    if kind == "js" and not code.strip():
        raise HTTPException(status_code=400, detail="脚本内容为空")
    item = {
        "id": script_id, "name": name,
        "category": str(payload.get("category", "自定义") or "自定义"),
        "kind": kind,
        "description": str(payload.get("description", "") or ""),
    }
    if kind == "js":
        item["code"] = code
    else:
        method = str(payload.get("method", "") or "").strip()
        # 存自定义脚本时校验 method 格式与域（M-11）：执行时还会按精确 method 校验
        domain = method.split(".", 1)[0] if "." in method else ""
        if not method or "." not in method or domain not in _m().ALLOWED_CDP_DOMAINS:
            raise HTTPException(status_code=400, detail="CDP 命令格式不合法或域未授权")
        item["method"] = method
        params = payload.get("params", {})
        if not isinstance(params, dict):
            raise HTTPException(status_code=400, detail="CDP params 必须是 JSON 对象")
        item["params"] = params
    data = load_inject_scripts()
    data[script_id] = item
    if not _m().store_save("inject_scripts", data):
        raise HTTPException(status_code=500, detail="脚本保存失败（检查 DATA_DIR 挂载）")
    _m().audit("scripts_save", detail=script_id)
    return {"ok": True, "script": item}


async def api_inject_scripts_delete(script_id: str):
    if script_id in BUILTIN_MAP:
        raise HTTPException(status_code=400, detail="内置脚本不可删除")
    data = load_inject_scripts()
    if script_id not in data:
        raise HTTPException(status_code=404, detail="脚本不存在")
    del data[script_id]
    # 与保存口径一致：写盘失败不能返回 ok —— 用户会以为脚本删掉了，
    # 重启后它又回来（其余存储端点都已改成 500）。
    if not _m().store_save("inject_scripts", data):
        raise HTTPException(status_code=500, detail="脚本删除失败（检查 DATA_DIR 挂载）")
    _m().audit("scripts_delete", detail=script_id)
    return {"ok": True}


# 每实例注入记录上限：持续下发/不断换标签时不能无限增长。
INJECT_MAX_PER_SID = 200


def _trim_injections(lst: list) -> list:
    """超出上限时优先保留带撤销凭据（identifier）的记录，其余按新旧淘汰最旧。"""
    if len(lst) <= INJECT_MAX_PER_SID:
        return lst
    keep = []
    for r in reversed(lst):
        if len(keep) >= INJECT_MAX_PER_SID:
            break
        if isinstance(r, dict) and r.get("identifier"):
            keep.append(r)
    if len(keep) < INJECT_MAX_PER_SID:
        have = {id(r) for r in keep}
        for r in reversed(lst):
            if len(keep) >= INJECT_MAX_PER_SID:
                break
            if id(r) not in have:
                keep.append(r)
                have.add(id(r))
    keep.reverse()
    return keep


async def api_inject(sid: str, request: Request):
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="无效的 JSON")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")
    script_id = str(payload.get("script_id", "") or "").strip()
    code = str(payload.get("code", "") or "")
    script = resolve_inject_script(script_id) if script_id else None
    if script:
        # 编辑框内容优先：允许改完直接注入，但不写回脚本库。
        if script.get("kind") == "cdp":
            if "params" in payload:
                if not isinstance(payload["params"], dict):
                    raise HTTPException(status_code=400, detail="CDP params 必须是 JSON 对象")
                script = {**script, "params": payload["params"]}
        elif code.strip():
            script = {**script, "code": code}
    elif code.strip():
        script = {"id": "custom-inline", "name": "临时脚本", "kind": "js", "code": code}
    elif payload.get("method") and payload.get("kind") == "cdp":
        # 远程主机场景下脚本库可能不在目标 manager 上，前端会随请求带上完整定义。
        inline_method = str(payload["method"])
        # 内联 CDP 命令同样过统一白名单（M-11），不再直通
        if inline_method not in _m().ALLOWED_CDP_METHODS:
            raise HTTPException(status_code=400, detail="不支持的 CDP 命令: " + inline_method)
        inline_params = payload.get("params", {})
        if not isinstance(inline_params, dict):
            raise HTTPException(status_code=400, detail="CDP params 必须是 JSON 对象")
        script = {
            "id": script_id or "custom-inline",
            "name": str(payload.get("name") or "临时 CDP 命令"),
            "kind": "cdp",
            "method": inline_method,
            "params": inline_params,
        }
    if not script:
        raise HTTPException(status_code=400, detail="未找到脚本，且未提供脚本内容")
    if script.get("kind") == "cdp" and not isinstance(script.get("params", {}), dict):
        raise HTTPException(status_code=400, detail="CDP params 必须是 JSON 对象")

    mode = str(payload.get("mode", "new_document") or "new_document")
    if mode not in ("new_document", "immediate"):
        raise HTTPException(status_code=400, detail="注入模式不合法")

    target_id = str(payload.get("target_id", "") or "").strip()
    raw_all = payload.get("all_targets", None)
    if raw_all is None:
        # 缺省行为保留：未显式给出 all_targets 且未给 target_id 时注入全部标签
        all_targets = not target_id
    elif isinstance(raw_all, bool):
        all_targets = raw_all
    else:
        raise HTTPException(status_code=400, detail="all_targets 必须是布尔值")
    if not all_targets and not target_id:
        raise HTTPException(status_code=400, detail="请指定 target_id，或将 all_targets 设为 true")
    if all_targets:
        try:
            targets = await _m().run_in_threadpool(_m().cdp_http, sid, "/json/list")
        except Exception as e:
            raise HTTPException(status_code=502, detail=str(e))
        tids = [t.get("id", "") for t in (targets if isinstance(targets, list) else [])
                if isinstance(t, dict) and t.get("type") == "page"
                and _m().valid_target_id(t.get("id", ""))]
        if not tids:
            raise HTTPException(status_code=404, detail="实例内没有可注入的页面标签")
    else:
        if not _m().valid_target_id(target_id):
            raise HTTPException(status_code=400, detail="非法的标签 ID")
        tids = [target_id]

    results = []
    for tid in tids:
        try:
            info = await _m().run_in_threadpool(apply_inject_script, sid, tid, script, mode)
            rec = {
                "id": uuid.uuid4().hex[:12], "tid": tid,
                "script_id": script.get("id", ""), "name": script.get("name", ""),
                "mode": info["mode"], "identifier": info.get("identifier", ""),
                "session_uid": info.get("session_uid", ""),
                "ts": time.time(),
            }
            with _m().LOCK:
                cur = _m().INJECTIONS.setdefault(sid, [])
                if not isinstance(cur, list):
                    cur = []
                    _m().INJECTIONS[sid] = cur
                cur.append(rec)
                if len(cur) > INJECT_MAX_PER_SID:
                    _m().INJECTIONS[sid] = _trim_injections(cur)
            results.append({"tid": tid, "ok": True, "injection_id": rec["id"]})
        except Exception as e:
            results.append({"tid": tid, "ok": False, "error": str(e)[:200]})
    _m().audit("scripts_inject", sid=sid,
          detail=f"{script.get('id')} mode={mode} ok={sum(1 for r in results if r['ok'])}/{len(results)}")
    return {"ok": all(r["ok"] for r in results), "results": results}


async def api_injections_list(sid: str):
    with _m().LOCK:
        # 注入记录是运行态数据，仍按对象过滤一次：任何来源的脏元素都不该
        # 让前端拿到非对象条目后自己崩掉。
        items = [r for r in _m().INJECTIONS.get(sid, []) if isinstance(r, dict)]
        return {"items": list(items)}


async def api_injections_delete(sid: str, injection_id: str):
    with _m().LOCK:
        rec = next((r for r in _m().INJECTIONS.get(sid, [])
                    if isinstance(r, dict) and r.get("id") == injection_id), None)
    if not rec:
        raise HTTPException(status_code=404, detail="注入记录不存在")
    already_gone = False
    if rec.get("identifier") and rec.get("tid"):
        try:
            uid = str(rec.get("session_uid") or "")
            if uid:
                # 新记录：identifier 只对注册它的那条连接有效。当前会话已不是原会话
                # （曾断开重建/被清理）时，原注册已随之失效，不能再拿旧 identifier
                # 到新会话上 remove（新会话里同号 identifier 可能是别的脚本）。
                with _INJECT_SESSIONS_LOCK:
                    sess = _INJECT_SESSIONS.get((sid, rec["tid"]))
                if sess is None or not sess.alive() or getattr(sess, "uid", "") != uid:
                    already_gone = True
                else:
                    await _m().run_in_threadpool(
                        sess.call, "Page.removeScriptToEvaluateOnNewDocument",
                        {"identifier": rec["identifier"]},
                    )
            else:
                # 兼容旧记录（无 session_uid）：沿用按当前会话撤销的原逻辑
                await _m().run_in_threadpool(
                    inject_session_call, sid, rec["tid"],
                    "Page.removeScriptToEvaluateOnNewDocument",
                    {"identifier": rec["identifier"]},
                )
        except HTTPException:
            raise
        except Exception as e:
            # 常驻会话曾断开重建 / 标签已关闭时，原注册已随旧连接一起失效，
            # 「脚本不再生效」这一目标状态已经达成：清掉残留记录即可，不报 502。
            if "Script not found" in str(e):
                already_gone = True
            else:
                raise HTTPException(status_code=502, detail="撤销注入失败: " + str(e)[:200])
    with _m().LOCK:
        _m().INJECTIONS[sid] = [r for r in _m().INJECTIONS.get(sid, [])
                                if not isinstance(r, dict) or r.get("id") != injection_id]
    _m().audit("scripts_inject_undo", sid=sid, detail=injection_id)
    return {"ok": True} if not already_gone else {"ok": True, "already_gone": True}


async def api_inject_watch_start(sid: str, request: Request):
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="无效的 JSON")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")
    script_ids = payload.get("scripts") or []
    if not isinstance(script_ids, list) or not script_ids:
        raise HTTPException(status_code=400, detail="scripts 必须是非空数组")
    for script_id in script_ids:
        if not resolve_inject_script(str(script_id)):
            raise HTTPException(status_code=404, detail="脚本不存在: " + str(script_id))
    result = await _m().run_in_threadpool(start_inject_watcher, sid, [str(x) for x in script_ids])
    _m().audit("scripts_watch_start", sid=sid, detail=",".join(result["scripts"]))
    return result


async def api_inject_watch_status(sid: str):
    watcher = _m().WATCHERS.get(sid)
    return {"running": bool(watcher), "scripts": watcher["scripts"] if watcher else []}


async def api_inject_watch_stop(sid: str):
    await _m().run_in_threadpool(stop_inject_watcher, sid)
    _m().audit("scripts_watch_stop", sid=sid)
    return {"ok": True}


def register(app):
    """把本模块的路由注册到给定 app 实例。

    原装饰器声明（拆分前在 main.py，保留于此便于检索与源码自检）：
    @app.get("/api/scripts")
    @app.post("/api/scripts")
    @app.delete("/api/scripts/{script_id}")
    @app.post("/api/instance/{sid}/inject")
    @app.get("/api/instance/{sid}/injections")
    @app.delete("/api/instance/{sid}/injections/{injection_id}")
    @app.post("/api/instance/{sid}/watch")
    @app.get("/api/instance/{sid}/watch")
    @app.delete("/api/instance/{sid}/watch")
    """
    app.add_api_route('/api/scripts', api_inject_scripts_list, methods=["GET"])
    app.add_api_route('/api/scripts', api_inject_scripts_save, methods=["POST"])
    app.add_api_route('/api/scripts/{script_id}', api_inject_scripts_delete, methods=["DELETE"])
    app.add_api_route('/api/instance/{sid}/inject', api_inject, methods=["POST"])
    app.add_api_route('/api/instance/{sid}/injections', api_injections_list, methods=["GET"])
    app.add_api_route('/api/instance/{sid}/injections/{injection_id}', api_injections_delete, methods=["DELETE"])
    app.add_api_route('/api/instance/{sid}/watch', api_inject_watch_start, methods=["POST"])
    app.add_api_route('/api/instance/{sid}/watch', api_inject_watch_status, methods=["GET"])
    app.add_api_route('/api/instance/{sid}/watch', api_inject_watch_stop, methods=["DELETE"])
