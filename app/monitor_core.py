"""监控勾选 / 面板偏好跨主机同步域（M-48：从 main.py 拆出）。

状态、revision 合并与 /ws/state 广播全部在此实现；对 main 全局的依赖走
_m() 兼容层显式声明，测试对 main.X 的 patch 仍生效。
"""

import asyncio
import json
import os
import sys
from pathlib import Path

from fastapi import HTTPException, Request, WebSocket, WebSocketDisconnect
from starlette.concurrency import run_in_threadpool

if __package__:
    from .deps import get_deps, fallback_main
else:
    from deps import get_deps, fallback_main

# 数据目录按 main 同一公式自持，import 期不访问 main。
DATA_DIR = Path(os.environ.get("DATA_DIR", str(Path(__file__).resolve().parent / "data")))

# M-46：本域真正使用的 main 全局。
REQUIRED_DEPS = (
    "_STORE_LOCK", "_WS_SEND_LOCKS", "_load_json", "_save_json",
    "broadcast_state_event", "log", "parse_json_body", "query_key_ok",
    "require_manager_key", "run_in_threadpool",
    "STATE_WS_CLIENTS", "STATE_WS_HEARTBEAT_SEC", "STATE_WS_LOCK",
    "STATE_WS_MISSED_MAX", "STATE_WS_PING", "STATE_WS_SEND_TIMEOUT",
    # R3-13：/ws/state 套全局 WS 连接上限装饰器（main.py:ws_limited，functools.wraps
    # 保留签名，FastAPI 注册不受影响）。运行期值以 main 为准，patch main.ws_limited 生效。
    "ws_limited",
    # R3-13-backend：monitor sids 响应补本机 host 标识，供前端同 rev 冲突时确定性排序。
    "MANAGER_ID",
)


def _m():
    deps = get_deps(sys.modules[__name__])
    if deps is not None:
        return deps
    return fallback_main(__name__)


# M-47：静默吞异常计数 + debug 留痕（不改变控制流）。
SWALLOWED_ERRORS: "dict[str, int]" = {}


def _note_swallowed(where: str, exc=None) -> None:
    SWALLOWED_ERRORS[where] = SWALLOWED_ERRORS.get(where, 0) + 1
    try:
        _m().log.debug("已忽略异常 [%s]: %s", where, exc)
    except Exception:
        pass


# ---------- 监控主面板预览勾选：跨主机双向同步 ----------
# monitorSids 原本只存浏览器 localStorage，多主机下各端不一致。这里把它提升到
# 服务端：一份持久化的 sid 清单 + 单调递增的 rev（逻辑时钟）。任一端勾选时把
# 清单 POST 到本机及所有已连接远端；各端周期性 GET 所有主机，取 rev 最大者为准。
# sid 是 uuid4、远端聚合不加前缀，因此一份清单即可跨主机标识，不需要 host 前缀。
MONITOR_SIDS_FILE = DATA_DIR / "monitor_sids.json"
# sids: 当前勾选清单；rev: 全局逻辑时钟；ops: 每个 sid 最后操作的 rev（并发合并用）。
MONITOR_SIDS_STATE = {"sids": [], "rev": 0, "ops": {}}

# ---------- 面板偏好跨主机同步 ----------
# 主题 / 语言 / 主机筛选 / 分组折叠等 UI 偏好，原本只在各面板的 localStorage，
# 多主机下割裂。提升到服务端一份 JSON，用独立 rev 做 last-write-wins；
# 与 monitor sids 共用 /ws/state 广播通道与 5 秒 pull 兜底。
UI_PREFS_FILE = DATA_DIR / "ui_prefs.json"
UI_PREFS_STATE = {"prefs": {}, "rev": 0}


def load_ui_prefs():
    raw = _m()._load_json(UI_PREFS_FILE, {})
    if not isinstance(raw, dict):
        return
    prefs = raw.get("prefs")
    UI_PREFS_STATE["prefs"] = {str(k): v for k, v in prefs.items()} if isinstance(prefs, dict) else {}
    try:
        UI_PREFS_STATE["rev"] = max(0, int(raw.get("rev") or 0))
    except Exception:
        UI_PREFS_STATE["rev"] = 0


def save_ui_prefs() -> bool:
    return _m()._save_json(UI_PREFS_FILE, UI_PREFS_STATE)


def ui_prefs_payload() -> dict:
    with _m()._STORE_LOCK:
        return {"prefs": dict(UI_PREFS_STATE["prefs"]), "rev": _safe_rev(UI_PREFS_STATE["rev"])}


def load_monitor_sids():
    raw = _m()._load_json(MONITOR_SIDS_FILE, {})
    if not isinstance(raw, dict):
        return
    try:
        rev = int(raw.get("rev") or 0)
    except Exception:
        rev = 0
    MONITOR_SIDS_STATE["rev"] = max(0, rev)
    # load_monitor_sids() 在模块 import 期无条件调用；存量文件里 sids 若被
    # 篡改成非数组（如 int），直接迭代会抛 TypeError 导致服务无法启动。
    sids = raw.get("sids")
    if not isinstance(sids, list):
        sids = []
    MONITOR_SIDS_STATE["sids"] = [str(x) for x in sids if x]
    # 老数据没有 ops：把当前清单当作同一批写入，ops 全记为当前 rev，向后兼容。
    ops = raw.get("ops")
    if isinstance(ops, dict):
        # 逐条转换：JSON 标准只允许数字，但 json.loads 默认接受 NaN/Infinity，
        # 而 int(float("nan")) 会抛 ValueError、int(float("inf")) 会抛 OverflowError。
        # 本函数在 import 期无条件执行，一条畸形 ops 值就能让服务起不来，
        # 因此非有限值一律丢弃（等价于「该 sid 没有操作时钟」）。
        clean_ops = {}
        for k, v in ops.items():
            if not isinstance(k, str) or not isinstance(v, (int, float)):
                continue
            try:
                clean_ops[k] = int(v)
            except (ValueError, OverflowError):
                continue
        MONITOR_SIDS_STATE["ops"] = clean_ops
    else:
        MONITOR_SIDS_STATE["ops"] = {s: int(rev) for s in MONITOR_SIDS_STATE["sids"]}


def save_monitor_sids() -> bool:
    return _m()._save_json(MONITOR_SIDS_FILE, MONITOR_SIDS_STATE)


def monitor_sids_payload() -> dict:
    with _m()._STORE_LOCK:
        return {"sids": list(MONITOR_SIDS_STATE["sids"]),
                "rev": _safe_rev(MONITOR_SIDS_STATE["rev"])}


# 独立 import 本模块（无 main）时跳过加载：状态保持空，工具/边界测试可用。
if sys.modules.get("app.main") or sys.modules.get("main"):
    load_monitor_sids()
    load_ui_prefs()


# ---------- 监控勾选实时广播 ----------
# 面板打开时连一条 /ws/state；任一台 manager 的清单发生有效写入后，立即把新
# 清单推给连在它自己身上的所有面板。多主机场景下，A 勾选会 push 到 B，B 的
# manager 收到写入后广播给 B 面板，因此另一端不再需要等 5 秒轮询。
# 5 秒 pull 保留作为 WS 断开/错过消息时的兜底。
STATE_WS_CLIENTS = set()
# 广播发送超时与每连接发送锁（M-40）：同一连接的并发广播不交错，慢连接 2s 判死
STATE_WS_SEND_TIMEOUT = float(os.environ.get("STATE_WS_SEND_TIMEOUT", "2"))
_WS_SEND_LOCKS: "dict" = {}


def _ws_send_lock(ws):
    lock = _m()._WS_SEND_LOCKS.get(ws)
    if lock is None:
        lock = _m()._WS_SEND_LOCKS[ws] = asyncio.Lock()
    return lock


_MAX_SAFE_REV = (1 << 53) - 1


def _safe_rev(value) -> int:
    """容错解析逻辑时钟，钳制到非负安全整数，杜绝脏值 500。"""
    try:
        n = int(value or 0)
    except (TypeError, ValueError, OverflowError):
        return 0
    return min(max(n, 0), _MAX_SAFE_REV)


def _next_rev(current: int, incoming_rev: int) -> int:
    return min(max(current, incoming_rev) + 1, _MAX_SAFE_REV)


async def _ws_send_text(ws, payload: str):
    """单连接发送锁 + 超时覆盖等锁与发送，防止慢连接拖死广播。"""
    async def send_locked():
        async with _ws_send_lock(ws):
            await ws.send_text(payload)
    await asyncio.wait_for(send_locked(), timeout=_m().STATE_WS_SEND_TIMEOUT)
STATE_WS_LOCK = asyncio.Lock()
# 心跳：服务端每 HEARTBEAT 秒发一次应用层 ping，前端回 pong。客户端静默断连
# （网络切换/系统休眠）时 TCP 不会立刻报错，靠 receive 超时计数探测，连续
# MISSED_MAX 次未收到任何消息才判定死亡并清理，避免误杀偶发延迟的链接。
STATE_WS_HEARTBEAT_SEC = max(5, int(os.environ.get("STATE_WS_HEARTBEAT_SEC", "25")))
STATE_WS_MISSED_MAX = max(2, int(os.environ.get("STATE_WS_MISSED_MAX", "3")))
STATE_WS_PING = json.dumps({"type": "ping"}, ensure_ascii=False)


def state_event_payload() -> dict:
    # 同一条 WS 通道承载两类状态：监控勾选（细粒度 sid 合并）与 UI 偏好（整份 LWW）。
    # 保留 type="monitor_sids" 与原有字段，老面板只消费 sids 不受影响；
    # 新面板额外读 prefs/prefsRev。
    payload = monitor_sids_payload()
    payload["type"] = "monitor_sids"
    prefs = ui_prefs_payload()
    payload["prefs"] = prefs["prefs"]
    payload["prefsRev"] = prefs["rev"]
    return payload


async def broadcast_state_event():
    """向所有已连接的面板广播当前监控清单。

    M-40：每个客户端 send 带 2 秒超时 + 每连接发送锁——慢客户端（TCP 窗口满）
    只拖死自己，不阻塞其他客户端的广播，也不长时间占住调用方（prefs/monitor
    写路径 await 本函数）。超时/异常的客户端直接移除，交给下一轮 pull 兜底。
    """
    async with _m().STATE_WS_LOCK:
        clients = list(_m().STATE_WS_CLIENTS)
    if not clients:
        return
    payload = json.dumps(state_event_payload(), ensure_ascii=False)

    async def send_one(ws):
        try:
            await _ws_send_text(ws, payload)
        except Exception:
            return ws
        return None

    dead = [ws for ws in await asyncio.gather(*(send_one(ws) for ws in clients))
            if ws is not None]
    if dead:
        async with _m().STATE_WS_LOCK:
            for ws in dead:
                _m().STATE_WS_CLIENTS.discard(ws)
                _m()._WS_SEND_LOCKS.pop(ws, None)


async def ws_state(websocket: WebSocket):
    """面板状态广播通道。WS 不走 HTTP 中间件，单独校验密钥。"""
    if not _m().query_key_ok(websocket.query_params):
        await websocket.close(code=4401)
        return
    await websocket.accept()
    async with _m().STATE_WS_LOCK:
        _m().STATE_WS_CLIENTS.add(websocket)
    try:
        # 连上后立即补发一份当前状态，避免"连接建立到首次广播之间"的空窗。
        await _ws_send_text(websocket, json.dumps(state_event_payload(), ensure_ascii=False))
        missed = 0
        while True:
            try:
                msg = await asyncio.wait_for(websocket.receive_text(),
                                             timeout=_m().STATE_WS_HEARTBEAT_SEC)
                missed = 0  # 收到任何消息（含 pong）都说明链路存活
                # pong 仅用于重置心跳计数（上面的 missed = 0 已完成），
                # 这里只是把它识别出来、跳过后续解析，不再触发状态补发。
                # 重连后的状态空窗由连上时的首帧 state_event_payload() 覆盖。
                if msg:
                    try:
                        pong = json.loads(msg)
                        if isinstance(pong, dict) and pong.get("type") == "pong":
                            continue
                    except Exception as e:
                        _note_swallowed("ws_state.pong_parse", e)
            except asyncio.TimeoutError:
                # 超时先发 ping 探活；连续多次无响应才判死，避免误杀慢网络。
                missed += 1
                if missed >= _m().STATE_WS_MISSED_MAX:
                    _m().log.info("状态通道心跳超时，清理僵尸连接")
                    break
                try:
                    await _ws_send_text(websocket, _m().STATE_WS_PING)
                except Exception as e:
                    _note_swallowed("ws_state.ping_send", e)
                    break
    except WebSocketDisconnect:
        pass
    except Exception as e:
        _note_swallowed("ws_state.receive_loop", e)
    finally:
        async with _m().STATE_WS_LOCK:
            _m().STATE_WS_CLIENTS.discard(websocket)
        _m()._WS_SEND_LOCKS.pop(websocket, None)  # M-40：连接退出时回收发送锁
        try:
            await websocket.close()
        except Exception as e:
            _note_swallowed("ws_state.close", e)


async def api_ui_prefs_get(request: Request, rev: int = 0):
    """面板偏好快照（主题/语言/主机筛选/分组折叠），供跨主机同步与断线恢复。

    带 rev 时做增量查询：服务端 rev 未前进则只回 {"unchanged":true, rev}，
    省去多主机轮询时反复传输整份偏好。
    """
    _m().require_manager_key(request)
    payload = ui_prefs_payload()
    if rev > 0 and payload["rev"] <= rev:
        return {"unchanged": True, "rev": payload["rev"]}
    return payload


def _prefs_commit_sync(clean: dict, incoming_rev: int) -> dict:
    """rev 决策 + 内存修改 + 落盘的单临界区同步函数（B-13）。

    决策与写盘必须在同一临界区内原样保留旧语义（旧写入被拒、rev 单调递增、
    落盘失败报 500），只是整体挪进池线程，磁盘 IO 不再卡事件循环。
    返回 {"accepted": bool, "saved": bool, "payload": dict}。

    注意：本函数持 _STORE_LOCK 期间不再调用 ui_prefs_payload()（它会再次拿
    锁）——payload 直接在临界区内手工构造。当前 _STORE_LOCK 是 RLock
    （main.py 定义处有说明）重入无害，但依赖这个前提是隐患，故显式内联。
    """
    with _m()._STORE_LOCK:
        old_prefs = UI_PREFS_STATE["prefs"]
        old_rev = UI_PREFS_STATE["rev"]
        current = _safe_rev(old_rev)
        if incoming_rev < current:
            # 旧写入被拒，返回当前状态让调用方收敛时钟。
            return {"accepted": False, "saved": True,
                    "payload": {"prefs": dict(old_prefs), "rev": current}}
        saved = False
        try:
            UI_PREFS_STATE["prefs"] = clean
            UI_PREFS_STATE["rev"] = _next_rev(current, incoming_rev)
            saved = save_ui_prefs()
        finally:
            if not saved:
                UI_PREFS_STATE["prefs"] = old_prefs
                UI_PREFS_STATE["rev"] = old_rev
        return {"accepted": True, "saved": saved,
                "payload": {"prefs": dict(UI_PREFS_STATE["prefs"]),
                            "rev": int(UI_PREFS_STATE["rev"])}}


async def api_ui_prefs_set(request: Request):
    """更新面板偏好（整份 LWW）。

    rev 是逻辑时钟：仅当传入 rev >= 当前 rev 才接受写入并递增，避免多端互推时
    旧偏好覆盖新偏好。偏好是整份字典（不像 monitor sids 需要按 sid 合并），
    因为各字段由同一次用户操作批量产生，整份写入语义更清晰。
    """
    _m().require_manager_key(request)
    body = await _m().parse_json_body(request)
    prefs = body.get("prefs")
    if not isinstance(prefs, dict):
        raise HTTPException(status_code=400, detail="prefs 必须是对象")
    # 只保留白名单字段与可控大小，避免前端被诱导写入任意结构。
    # 清单 25/30：新增 hostGroupsCollapsed（主机分组折叠）与 hostPrefs（按主机差异化偏好）。
    allowed = ("theme", "lang", "hostFilter", "groupsCollapsed",
               "hostGroupsCollapsed", "hostPrefs")
    clean = {}
    for k in allowed:
        if k not in prefs:
            continue
        v = prefs[k]
        if k == "groupsCollapsed":
            # 内层同样白名单，避免前端被诱导写入任意键。
            clean[k] = {str(a): bool(b) for a, b in v.items()
                        if a in ("temp", "persist", "profiles")} if isinstance(v, dict) else {}
        elif k == "hostGroupsCollapsed":
            # 主机分组折叠：键是用户自定的组名（≤40 字、最多 100 组）。
            clean[k] = {str(a)[:40]: bool(b) for a, b in list(v.items())[:100]
                        if isinstance(a, str) and a.strip()} if isinstance(v, dict) else {}
        elif k == "hostPrefs":
            # 按主机差异化偏好：只收白名单键（新建实例默认 内核/启动器/伪装/时区），
            # 主机 id ≤32 位、最多 200 台；畸形条目直接丢弃而不是整份 400。
            hp = {}
            if isinstance(v, dict):
                for hid, o in list(v.items())[:200]:
                    if not isinstance(hid, str) or not hid or len(hid) > 32 or not isinstance(o, dict):
                        continue
                    item = {}
                    if isinstance(o.get("engine"), str):
                        item["engine"] = o["engine"][:30]
                    if isinstance(o.get("launcher"), str):
                        item["launcher"] = o["launcher"][:30]
                    if isinstance(o.get("stealth"), bool):
                        item["stealth"] = o["stealth"]
                    if (isinstance(o.get("timezone"), str) and len(o["timezone"]) <= 48
                            and ".." not in o["timezone"]):
                        item["timezone"] = o["timezone"]
                    if item:
                        hp[hid] = item
            clean[k] = hp
        else:
            clean[k] = str(v)[:120]
    incoming_rev = _safe_rev(body.get("rev"))
    result = await _m().run_in_threadpool(_prefs_commit_sync, clean, incoming_rev)
    if not result["accepted"]:
        return result["payload"]
    if not result["saved"]:
        raise HTTPException(status_code=500, detail="面板偏好保存失败（数据目录不可写）")
    await _m().broadcast_state_event()
    return result["payload"]


def _with_host(payload: dict) -> dict:
    """R3-13：HTTP 响应补本机 host 标识，供前端同 rev 冲突时确定性排序。

    只作用于 /api/monitor/sids 的 HTTP 响应；monitor_sids_payload()（WS 广播
    与内部合并）的结构保持不变，避免改动既有 payload 契约。
    """
    out = dict(payload)
    out["host"] = str(_m().MANAGER_ID)
    return out


async def api_monitor_sids_get(request: Request, rev: int = 0):
    _m().require_manager_key(request)
    payload = monitor_sids_payload()
    if rev > 0 and payload["rev"] <= rev:
        # 增量查询：无变化只回标记，避免多主机 N×M 轮询反复传整份清单。
        return {"unchanged": True, "rev": payload["rev"], "host": str(_m().MANAGER_ID)}
    return _with_host(payload)


def _monitor_sids_commit_sync(op: str, sid: str, incoming_rev: int, sids) -> dict:
    """rev 决策 + 内存合并 + 落盘的单临界区同步函数（B-13）。

    与旧实现逐行等价：全局时钟与 sid 级时钟的拒绝规则不变，只是整体挪进
    池线程执行，磁盘 IO 不再卡事件循环。
    返回 {"accepted": bool, "saved": bool, "payload": dict}。

    payload 在临界区内手工构造（不调 monitor_sids_payload()，避免再入锁）；
    _STORE_LOCK 虽是 RLock 重入无害，但不依赖这个前提更稳（R2-08）。
    """
    def _payload():
        # 与 monitor_sids_payload() 的返回结构保持一致（sids + rev，无 ops）
        return {"sids": list(MONITOR_SIDS_STATE["sids"]),
                "rev": int(MONITOR_SIDS_STATE["rev"])}
    with _m()._STORE_LOCK:
        old_rev = MONITOR_SIDS_STATE["rev"]
        old_sids = list(MONITOR_SIDS_STATE["sids"])
        had_ops = "ops" in MONITOR_SIDS_STATE
        old_ops = MONITOR_SIDS_STATE.get("ops")
        current = _safe_rev(old_rev)
        if incoming_rev < current:
            # 全局时钟更旧：整清单写入直接拒绝。细粒度操作还要看 sid 级时钟，
            # 因为另一台主机的全局时钟可能更高，但没操作过这个 sid。
            if op not in ("add", "remove"):
                return {"accepted": False, "saved": True, "payload": _payload()}
        ops = dict(old_ops or {})
        new_rev = _next_rev(current, incoming_rev)
        if op == "add" or op == "remove":
            sid_rev = _safe_rev(ops.get(sid) or 0)
            # sid 级时钟更旧说明是迟到的操作，忽略，避免取消勾选被旧勾选复活。
            if incoming_rev < sid_rev:
                return {"accepted": False, "saved": True, "payload": _payload()}
            ops[sid] = new_rev
            cur = list(old_sids)
            if op == "add" and sid not in cur:
                cur.append(sid)
            elif op == "remove" and sid in cur:
                cur.remove(sid)
        else:
            # 整清单写入（首启种子/兼容旧客户端）：去重覆盖，并刷新所有已知 sid
            # 的时钟，避免另一台主机的旧细粒度操作撤销这份新快照。
            cur = list(dict.fromkeys(sids))[:1000]
            for known_sid in set(ops).union(old_sids, cur):
                ops[known_sid] = new_rev
        saved = False
        try:
            MONITOR_SIDS_STATE["sids"] = cur
            MONITOR_SIDS_STATE["ops"] = ops
            MONITOR_SIDS_STATE["rev"] = new_rev
            saved = save_monitor_sids()
        finally:
            if not saved:
                MONITOR_SIDS_STATE["sids"] = old_sids
                MONITOR_SIDS_STATE["rev"] = old_rev
                if had_ops:
                    MONITOR_SIDS_STATE["ops"] = old_ops
                else:
                    MONITOR_SIDS_STATE.pop("ops", None)
        return {"accepted": True, "saved": saved, "payload": _payload()}


async def api_monitor_sids_set(request: Request):
    """更新监控预览勾选清单。

    rev 是逻辑时钟：只有当传入 rev >= 当前 rev 才接受写入，并递增 rev。
    这样多端互相 push 时，旧状态不会覆盖新状态（last-write-wins），
    回复里带回最新 rev，调用方据此收敛本地时钟。
    """
    _m().require_manager_key(request)
    body = await _m().parse_json_body(request)
    incoming_rev = _safe_rev(body.get("rev"))
    # 细粒度操作：{op:"add"|"remove", sid:"...", rev:N}。按 sid 独立版本合并，
    # 两人同时勾选不同 sid 时互不覆盖（旧版整清单 LWW 会丢掉先写的那个）。
    op = body.get("op")
    sid = str(body.get("sid") or "") if op in ("add", "remove") else ""
    if op in ("add", "remove") and not sid:
        raise HTTPException(status_code=400, detail="细粒度操作必须带 sid")
    sids = None
    if op not in ("add", "remove"):
        sids = body.get("sids")
        if not isinstance(sids, list):
            raise HTTPException(status_code=400, detail="sids 必须是数组")
        sids = [str(x) for x in sids if x][:1000]
    result = await _m().run_in_threadpool(_monitor_sids_commit_sync, op, sid, incoming_rev, sids)
    if not result["accepted"]:
        # 真正写入后才广播；被 rev 拒绝的迟到写入直接返回当前状态，不惊动其它面板。
        return _with_host(result["payload"])
    if not result["saved"]:
        raise HTTPException(status_code=500, detail="监控勾选保存失败（数据目录不可写）")
    await _m().broadcast_state_event()
    return _with_host(result["payload"])




def register(app):
    """注册本域路由（迁移前用装饰器声明）。"""
    # R3-03：/ws/state 与 main.py 其余 5 条 WS 路由一样套全局连接上限；
    # 满员握手前 1013 拒绝，finally 释放名额（main.py:ws_limited 内保证）。
    app.add_websocket_route("/ws/state", _m().ws_limited(ws_state))
    app.add_api_route("/api/prefs", api_ui_prefs_get, methods=["GET"])
    app.add_api_route("/api/prefs", api_ui_prefs_set, methods=["POST"])
    app.add_api_route("/api/monitor/sids", api_monitor_sids_get, methods=["GET"])
    app.add_api_route("/api/monitor/sids", api_monitor_sids_set, methods=["POST"])
