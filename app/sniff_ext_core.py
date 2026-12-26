"""抓包扩展能力（清单 9-17 的持久化与操作部分）。

- 请求标签 / 备注（sniff_tags.json，有界 2000 条）
- 抓包会话快照（sniff_snapshots/<id>.json，包数/字节上限、原子落盘）
- 单条请求重放（经原标签 Runtime.evaluate 执行 fetch，不改页面状态）
- 请求差异对比（标量/头/请求体或响应体，输出一致性与差异摘要）

依赖经 REQUIRED_DEPS 显式注入；内存与磁盘上限保持有界。
"""

import difflib
import hashlib
import json
import os
import re
import secrets
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from fastapi import HTTPException, Request

if __package__:
    from .deps import get_deps, fallback_main
else:
    from deps import get_deps, fallback_main

REQUIRED_DEPS = ("DATA_DIR", "audit", "log", "parse_json_body", "cdp_command", "INSTANCES", "LOCK")


def _m():
    deps = get_deps(sys.modules[__name__])
    if deps is not None:
        return deps
    return fallback_main(__name__)


def _cap():
    if __package__:
        from . import global_capture_core as mod
    else:
        import global_capture_core as mod
    return mod


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(os.environ.get(name, str(default)))))
    except (TypeError, ValueError):
        return default


TAGS_FILE = "sniff_tags.json"
TAGS_MAX = _env_int("SNIFF_TAGS_MAX", 2000, 50, 20000)
SNAP_DIR = "sniff_snapshots"
SNAP_MAX = _env_int("SNIFF_SNAP_MAX", 20, 1, 200)
SNAP_BYTES = _env_int("SNIFF_SNAP_BYTES", 8 * 1024 * 1024, 64 * 1024, 256 * 1024 * 1024)
SNAP_RECORDS = _env_int("SNIFF_SNAP_RECORDS", 1000, 10, 5000)
SNAP_ID_RE = re.compile(r"^s[0-9a-f]{16}$")
REPLAY_PREVIEW = _env_int("SNIFF_REPLAY_PREVIEW", 64 * 1024, 1024, 1024 * 1024)
REPLAY_BODY_MAX = _env_int("SNIFF_REPLAY_BODY_MAX", 256 * 1024, 1024, 1024 * 1024)
COMPARE_BODY_MAX = _env_int("SNIFF_COMPARE_BODY_MAX", 64 * 1024, 1024, 1024 * 1024)

_tags_lock = threading.RLock()
_snap_lock = threading.RLock()


def _data_dir() -> Path:
    return Path(_m().DATA_DIR)


# ---------------------------------------------------------------------------
# 请求标签 / 备注 / 星标
# ---------------------------------------------------------------------------

def _tags_path() -> Path:
    return _data_dir() / TAGS_FILE


def _clean_tag(v) -> str:
    s = re.sub(r"[\r\n\t]+", " ", str(v or "")).strip()
    return s[:24]


def _clean_note(v) -> str:
    return str(v or "").replace("\x00", "").strip()[:500]


def load_tags() -> dict:
    p = _tags_path()
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        items = raw.get("items") if isinstance(raw, dict) else None
        if not isinstance(items, dict):
            return {}
        out = {}
        for k, v in items.items():
            if not str(k).isdigit() or not isinstance(v, dict):
                continue
            item = {"tag": _clean_tag(v.get("tag")), "note": _clean_note(v.get("note")),
                    "star": bool(v.get("star")), "updated": int(v.get("updated") or 0)}
            if item["tag"] or item["note"] or item["star"]:
                out[str(k)] = item
        return out
    except Exception:
        return {}


def _save_tags(items: dict) -> None:
    p = _tags_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps({"items": items}, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, p)


def set_tag(body: dict) -> dict:
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="请求体必须是对象")
    try:
        seq = int(body.get("seq"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="seq 必须是数字")
    if seq <= 0:
        raise HTTPException(status_code=400, detail="seq 不合法")
    with _tags_lock:
        items = load_tags()
        key = str(seq)
        cur = items.get(key, {"tag": "", "note": "", "star": False, "updated": 0})
        if "tag" in body:
            cur["tag"] = _clean_tag(body.get("tag"))
        if "note" in body:
            cur["note"] = _clean_note(body.get("note"))
        if "star" in body:
            cur["star"] = bool(body.get("star"))
        cur["updated"] = int(time.time())
        if not (cur["tag"] or cur["note"] or cur["star"]):
            items.pop(key, None)
        else:
            items[key] = cur
        # 有界：超出上限按更新时间淘汰最旧
        if len(items) > TAGS_MAX:
            ordered = sorted(items.items(), key=lambda kv: int(kv[1].get("updated") or 0))
            for k, _ in ordered[:len(items) - TAGS_MAX]:
                items.pop(k, None)
        _save_tags(items)
        return {"ok": True, "seq": seq, "item": items.get(key)}


def delete_tag(seq: int) -> dict:
    with _tags_lock:
        items = load_tags()
        existed = items.pop(str(int(seq)), None)
        if existed is not None:
            _save_tags(items)
        return {"ok": True, "removed": existed is not None}


# ---------------------------------------------------------------------------
# 抓包会话快照
# ---------------------------------------------------------------------------

def _snap_dir() -> Path:
    return _data_dir() / SNAP_DIR


def _valid_snap_id(sid: str) -> bool:
    return bool(isinstance(sid, str) and SNAP_ID_RE.match(sid))


def _snap_files():
    d = _snap_dir()
    if not d.exists():
        return []
    out = []
    for p in d.glob("*.json"):
        if _valid_snap_id(p.stem) and not p.is_symlink():
            try:
                st = p.stat()
                out.append((st.st_mtime, st.st_size, p))
            except OSError:
                continue
    out.sort(key=lambda x: x[0])
    return out


def list_snapshots() -> dict:
    rows = []
    for _, size, p in reversed(_snap_files()):
        try:
            meta = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            meta = {}
        rows.append({"id": p.stem, "name": str(meta.get("name") or "")[:60],
                     "created_ts": meta.get("created_ts", 0),
                     "created_iso": str(meta.get("created_iso") or ""),
                     "count": int(meta.get("count") or 0),
                     "total": int(meta.get("total") or 0),
                     "bytes": size})
    return {"snapshots": rows, "limits": {"max": SNAP_MAX, "bytes": SNAP_BYTES}}


def create_snapshot(body: dict) -> dict:
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="请求体必须是对象")
    name = str(body.get("name") or "").strip()[:60] or "未命名快照"
    q = body.get("q") if isinstance(body.get("q"), dict) else {}
    q = dict(q)
    q["limit"] = SNAP_RECORDS
    q["offset"] = 0
    data = _cap().query_rows(q)
    rows = data.get("rows") or []
    tags = load_tags()
    for r in rows:
        t = tags.get(str(r.get("seq")))
        if t:
            r["tag"], r["note"], r["star"] = t["tag"], t["note"], t["star"]
    snap_id = "s" + secrets.token_hex(8)
    now = time.time()
    pack = {
        "id": snap_id, "name": name, "created_ts": now,
        "created_iso": datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="seconds"),
        "count": len(rows), "total": int(data.get("total") or 0),
        "query": {k: v for k, v in q.items() if k not in ("limit", "offset")},
        "rows": rows,
    }
    raw = json.dumps(pack, ensure_ascii=False).encode("utf-8")
    if len(raw) > SNAP_BYTES:
        raise HTTPException(status_code=413, detail="快照超过单包体积上限，请先缩小筛选范围")
    d = _snap_dir()
    d.mkdir(parents=True, exist_ok=True)
    with _snap_lock:
        tmp = d / (snap_id + ".tmp")
        tmp.write_bytes(raw)
        os.replace(tmp, d / (snap_id + ".json"))
        _enforce_snap_limits()
    _m().audit("sniff.snapshot", detail=f"{snap_id} {len(rows)} 条")
    return {"ok": True, "id": snap_id, "name": name, "count": len(rows), "bytes": len(raw)}


def _enforce_snap_limits() -> None:
    files = _snap_files()
    # 单文件超限直接删除（防御异常大包）
    files = [f for f in files if f[1] <= SNAP_BYTES] or files
    while len(files) > SNAP_MAX or (files and sum(f[1] for f in files) > SNAP_BYTES):
        _, _, oldest = files.pop(0)
        try:
            oldest.unlink()
        except OSError:
            pass


def load_snapshot(snap_id: str) -> dict:
    if not _valid_snap_id(snap_id):
        raise HTTPException(status_code=400, detail="快照 ID 不合法")
    p = _snap_dir() / (snap_id + ".json")
    if not p.exists():
        raise HTTPException(status_code=404, detail="快照不存在")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        raise HTTPException(status_code=500, detail="快照文件已损坏")
    if not isinstance(data, dict):
        raise HTTPException(status_code=500, detail="快照文件已损坏")
    return data


def delete_snapshot(snap_id: str) -> dict:
    if not _valid_snap_id(snap_id):
        raise HTTPException(status_code=400, detail="快照 ID 不合法")
    p = _snap_dir() / (snap_id + ".json")
    with _snap_lock:
        existed = p.exists()
        if existed:
            try:
                p.unlink()
            except OSError:
                raise HTTPException(status_code=500, detail="删除快照失败")
    if existed:
        _m().audit("sniff.snapshot.delete", detail=snap_id)
    return {"ok": True, "removed": existed}


# ---------------------------------------------------------------------------
# 单条请求重放
# ---------------------------------------------------------------------------

_SKIP_REPLAY_HEADERS = frozenset((
    "host", "content-length", "connection", "accept-encoding", "keep-alive",
    "transfer-encoding", "upgrade", "te", "trailer", "proxy-connection", "cookie",
))


def _replay_expression(method: str, url: str, headers: dict, body: str) -> str:
    # 所有变量以 JSON 字面量嵌入，避免拼接注入；在页面上下文 fetch 自动携带同源 Cookie
    hdrs = {k: v for k, v in (headers or {}).items()
            if isinstance(k, str) and isinstance(v, (str, int, float))
            and not k.startswith(":") and k.lower() not in _SKIP_REPLAY_HEADERS
            and str(v) != "***"}
    hdrs = {k: str(v)[:1024] for k, v in list(hdrs.items())[:40]}
    body_js = json.dumps(body if body else None)
    return (
        "(async () => {"
        "const t0 = performance.now();"
        "try {"
        f"const h = {json.dumps(hdrs, ensure_ascii=False)};"
        f"const m = {json.dumps(method)};"
        f"const b = {body_js};"
        "const opt = {method: m, headers: h, credentials: 'include', redirect: 'follow'};"
        "if (b !== null && m !== 'GET' && m !== 'HEAD') opt.body = b;"
        f"const r = await fetch({json.dumps(url)}, opt);"
        "const buf = await r.arrayBuffer();"
        "const bytes = new Uint8Array(buf);"
        f"const lim = {int(REPLAY_PREVIEW)};"
        "const part = bytes.length > lim ? bytes.subarray(0, lim) : bytes;"
        "let text = ''; try { text = new TextDecoder('utf-8').decode(part); } catch (e) {}"
        "const hs = {}; let n = 0; r.headers.forEach((v, k) => { if (n++ < 40) hs[k] = String(v).slice(0, 512); });"
        "return {ok: true, status: r.status, statusText: r.statusText, url: r.url, headers: hs,"
        " bytes: bytes.length, text: text, truncated: bytes.length > lim,"
        " duration_ms: Math.round(performance.now() - t0)};"
        "} catch (e) { return {ok: false, error: String((e && e.message) || e)}; }"
        "})()"
    )


def build_replay_plan(rec: dict, body: dict | None = None) -> dict:
    """从原始记录构造重放请求参数（纯函数，便于单测）。"""
    body = body if isinstance(body, dict) else {}
    method = str(body.get("method") or rec.get("method") or "GET").strip().upper()[:12]
    if method not in ("GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"):
        raise HTTPException(status_code=400, detail="不支持重放的请求方法")
    url = str(body.get("url") or rec.get("url") or "").strip()
    if not re.match(r"^https?://", url, re.I) or len(url) > 8192:
        raise HTTPException(status_code=400, detail="重放地址仅支持 http/https")
    headers = rec.get("req_headers") if isinstance(rec.get("req_headers"), dict) else {}
    if isinstance(body.get("headers"), dict):
        merged = dict(headers)
        for k, v in list(body["headers"].items())[:20]:
            if isinstance(k, str) and isinstance(v, str):
                merged[k] = v
        headers = merged
    req_body = rec.get("post_data") or ""
    if isinstance(body.get("body"), str):
        req_body = body["body"]
    req_body = str(req_body or "")
    if len(req_body) > REPLAY_BODY_MAX:
        raise HTTPException(status_code=413, detail="请求体超过重放上限")
    return {"method": method, "url": url, "headers": headers, "body": req_body}


def replay_record(seq: int, body: dict | None = None) -> dict:
    rec = _cap().get_record(seq)
    if rec is None:
        raise HTTPException(status_code=404, detail="请求记录不存在（可能已被新流量挤出缓冲）")
    plan = build_replay_plan(rec, body)
    sid, tid = str(rec.get("sid") or ""), str(rec.get("tid") or "")
    if not sid or not tid:
        raise HTTPException(status_code=400, detail="记录缺少实例或标签信息")
    expr = _replay_expression(plan["method"], plan["url"], plan["headers"], plan["body"])
    started = time.time()
    try:
        raw = _m().cdp_command(sid, tid, "Runtime.evaluate", {
            "expression": expr, "awaitPromise": True, "returnByValue": True,
        })
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"重放失败: {e}")
    # cdp_command 返回 {"result": {"result": {"value": {...}}}} 或直接 {"result": {...}}
    val = None
    if isinstance(raw, dict):
        inner = ((raw.get("result") or {}).get("result") or {})
        val = inner.get("value") if isinstance(inner, dict) else None
        if val is None and isinstance(raw.get("result"), dict) and "result" not in raw["result"]:
            val = raw["result"].get("value")
    if not isinstance(val, dict):
        raise HTTPException(status_code=502, detail="页面未返回可解析的重放结果")
    if val.get("text") and isinstance(val["text"], str) and len(val["text"]) > REPLAY_PREVIEW:
        val["text"] = val["text"][:REPLAY_PREVIEW]
    _m().audit("sniff.replay", sid=sid, detail=f"seq={seq} {plan['method']} {plan['url'][:120]}")
    return {"ok": bool(val.get("ok")), "seq": seq, "method": plan["method"],
            "url": plan["url"], "result": val, "elapsed_ms": int((time.time() - started) * 1000)}


# ---------------------------------------------------------------------------
# 请求差异对比
# ---------------------------------------------------------------------------

def _norm_headers(h) -> dict:
    if not isinstance(h, dict):
        return {}
    out = {}
    for k, v in h.items():
        kk = str(k).strip().lower()
        if kk.startswith(":"):
            continue
        out[kk] = str(v)[:2048]
    return out


def _resolve_body(rec: dict, prefer: str = "response") -> tuple:
    """尽力取回文本体：显式字段优先，其次 post_data，再次按 seq 向浏览器取。"""
    for key in ("body_text", "text", "response_text"):
        if isinstance(rec.get(key), str) and rec[key]:
            return rec[key][:COMPARE_BODY_MAX], key
    if isinstance(rec.get("post_data"), str) and rec["post_data"]:
        return rec["post_data"][:COMPARE_BODY_MAX], "post_data"
    seq = rec.get("seq")
    if seq:
        try:
            b = _cap().get_body(int(seq))
            which = "response" if prefer == "response" else "request"
            txt = (b.get(which) or "") if isinstance(b, dict) else ""
            if isinstance(txt, str) and txt:
                return txt[:COMPARE_BODY_MAX], which
        except Exception:
            pass
    return "", ""


def diff_records(a: dict, b: dict, with_body: bool = True) -> dict:
    """结构化对比两条请求（纯函数）。"""
    a_red = _cap()._public(a, redact=True)
    b_red = _cap()._public(b, redact=True)
    scalar_fields = ("method", "url", "status", "mime", "type", "duration_ms", "size",
                     "origin", "failed")
    scalars = []
    same = True
    for f in scalar_fields:
        va, vb = a_red.get(f), b_red.get(f)
        eq = va == vb
        if not eq:
            same = False
        scalars.append({"field": f, "a": va, "b": vb, "same": eq})
    ha, hb = _norm_headers(a_red.get("req_headers")), _norm_headers(b_red.get("req_headers"))
    headers = {"only_a": sorted(k for k in ha if k not in hb),
               "only_b": sorted(k for k in hb if k not in ha),
               "changed": [], "same": True}
    for k in sorted(set(ha) & set(hb)):
        if ha[k] != hb[k]:
            headers["changed"].append({"name": k, "a": ha[k][:400], "b": hb[k][:400]})
    headers["same"] = not (headers["only_a"] or headers["only_b"] or headers["changed"])
    if not headers["same"]:
        same = False
    out = {"same": same, "scalars": scalars, "headers": headers}
    if with_body:
        ta, sa = _resolve_body(a)
        tb, sb = _resolve_body(b)
        bh_a = hashlib.sha256(ta.encode("utf-8", "replace")).hexdigest()[:16]
        bh_b = hashlib.sha256(tb.encode("utf-8", "replace")).hexdigest()[:16]
        diff_lines = []
        if ta != tb:
            same = False
            al, bl = ta.splitlines(), tb.splitlines()
            n = 0
            for line in difflib.unified_diff(al, bl, lineterm="", n=1):
                if line.startswith(("---", "+++", "@@")):
                    continue
                diff_lines.append(line[:300])
                n += 1
                if n >= 60:
                    diff_lines.append("…（差异过长，已截断）")
                    break
        out["body"] = {
            "a_source": sa, "b_source": sb, "a_len": len(ta), "b_len": len(tb),
            "a_sha": bh_a, "b_sha": bh_b, "same": ta == tb,
            "diff": diff_lines, "truncated": len(ta) >= COMPARE_BODY_MAX or len(tb) >= COMPARE_BODY_MAX,
        }
        out["same"] = same
    return out


def compare_records(body: dict) -> dict:
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="请求体必须是对象")
    def pick(prefix):
        if isinstance(body.get(prefix), dict):
            return body[prefix]
        seq = body.get(prefix + "_seq")
        if seq is None:
            return None
        try:
            seq = int(seq)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail=f"{prefix}_seq 不合法")
        rec = _cap().get_record(seq)
        if rec is None:
            raise HTTPException(status_code=404, detail=f"请求 {seq} 不存在（可能已被挤出缓冲）")
        return rec
    a, b = pick("a"), pick("b")
    if a is None or b is None:
        raise HTTPException(status_code=400, detail="需要 a_seq / b_seq 或 a / b 两个请求对象")
    with_body = body.get("with_body", True) is not False and str(body.get("with_body", "")).lower() not in ("0", "false")
    res = diff_records(a, b, with_body=with_body)
    res["a_label"] = _label(a)
    res["b_label"] = _label(b)
    return res


def _label(rec: dict) -> str:
    return f"#{rec.get('seq', '?')} {rec.get('method', '')} {str(rec.get('url') or '')[:80]}"


def register(app):
    @app.get("/api/sniff/tags")
    async def api_sniff_tags():
        with _tags_lock:
            return {"items": load_tags()}

    @app.post("/api/sniff/tags")
    async def api_sniff_tags_set(request: Request):
        body = await _m().parse_json_body(request)
        return set_tag(body)

    @app.delete("/api/sniff/tags/{seq}")
    async def api_sniff_tags_del(seq: int):
        return delete_tag(seq)

    @app.get("/api/sniff/snapshots")
    async def api_sniff_snapshots():
        return list_snapshots()

    @app.post("/api/sniff/snapshots")
    async def api_sniff_snapshots_create(request: Request):
        body = await _m().parse_json_body(request)
        return create_snapshot(body)

    @app.get("/api/sniff/snapshots/{snap_id}")
    async def api_sniff_snapshot_get(snap_id: str):
        return load_snapshot(snap_id)

    @app.delete("/api/sniff/snapshots/{snap_id}")
    async def api_sniff_snapshot_del(snap_id: str):
        return delete_snapshot(snap_id)

    @app.post("/api/sniff/replay")
    async def api_sniff_replay(request: Request):
        from starlette.concurrency import run_in_threadpool
        body = await _m().parse_json_body(request)
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="请求体必须是对象")
        try:
            seq = int(body.get("seq"))
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="seq 必须是数字")
        return await run_in_threadpool(replay_record, seq, body)

    @app.post("/api/sniff/compare")
    async def api_sniff_compare(request: Request):
        from starlette.concurrency import run_in_threadpool
        body = await _m().parse_json_body(request)
        return await run_in_threadpool(compare_records, body)
