/* 第八轮：系统健康与资源治理面板（对应 resilience_core.py） */
let _resLoadSeq = 0;    // 状态查询代次：并发/轮询的迟到响应不覆盖新状态
const _resBusy = {};    // 操作防重入：保存/清理/排空/探测各自独立
function openResilience() {
    const m = document.getElementById("toolMenu");
    if (m) m.classList.remove("open");
    const el = document.getElementById("resilienceMask");
    if (!el) return;
    el.classList.add("open");
    loadResilience();
    if (window.CDMP_SHARED && CDMP_SHARED.onVisibleInterval) {
        CDMP_SHARED.onVisibleInterval("resilience", function () {
            const box = document.getElementById("resilienceMask");
            if (box && box.classList.contains("open")) loadResilience(true);
        }, 8000);
    }
}
function closeResilience() {
    const el = document.getElementById("resilienceMask");
    if (el) el.classList.remove("open");
    _resLoadSeq += 1;   // 关闭后不再接受在途响应写入面板
    if (window.CDMP_SHARED && CDMP_SHARED.clearTimers) CDMP_SHARED.clearTimers("resilience");
}
function _resStateClass(level) {
    return (level === "ok" || level === "warn" || level === "drain" || level === "reject" ||
            level === "full") ? level : "ok";
}
function _resNum(v, def) {
    // null / 空串 / 布尔 / 对象都会被 Number() 悄悄转成 0 或 1，这里显式回落默认值。
    if (v === null || v === undefined) return def;
    if (typeof v === "boolean" || typeof v === "object") return def;
    if (typeof v === "string" && v.trim() === "") return def;
    const n = Number(v);
    return Number.isFinite(n) ? n : def;
}
function _resFmtBytes(n) {
    n = Number(n) || 0;
    if (n < 1024) return n + " B";
    if (n < 1048576) return (n / 1024).toFixed(1) + " KB";
    if (n < 1073741824) return (n / 1048576).toFixed(1) + " MB";
    return (n / 1073741824).toFixed(2) + " GB";
}
function _resBar(label, info, extra) {
    const pct = Math.min(100, Math.max(0, _resNum(info && info.pct, 0)));
    return '<div class="res-row"><div class="res-row-head"><b>' + esc(label) + '</b>' +
        '<span>' + esc(_resFmtBytes(info && info.used_bytes)) + ' / ' + esc(_resFmtBytes((info && (info.limit_bytes || info.max_bytes)) || 0)) +
        ' · ' + pct + '%' + (extra ? ' · ' + esc(extra) : '') + '</span></div>' +
        '<div class="res-bar ' + _resStateClass(info && info.level) + '"><i style="width:' + pct + '%"></i></div></div>';
}
async function loadResilience(silent) {
    const seq = ++_resLoadSeq;
    try {
        const d = await api("/api/resilience/status", {}, 8000);
        if (seq !== _resLoadSeq) return;            // 已有更新的查询发出，丢弃这次旧响应
        const mask = document.getElementById("resilienceMask");
        if (!mask || !mask.classList.contains("open")) return;  // 面板已关：不再回写
        const body = document.getElementById("resilienceBody");
        if (!body) return;
        const mem = (d && d.memory) || {}, disk = (d && d.disk) || {};
        const health = (d && d.health) || {}, cfg = (d && d.config) || {};
        const cnt = health.counts || {};
        const cWarn = _resNum(cfg.mem_warn_pct, 80);
        const cDrain = _resNum(cfg.mem_drain_pct, 92);
        const cReject = _resNum(cfg.mem_reject_pct, 97);
        const cIdle = _resNum(cfg.idle_ttl_sec, 0);
        const cDisk = _resNum(cfg.disk_max_mb, 512);
        const cBatch = _resNum(cfg.batch_concurrency, 4);
        const cAutoMax = _resNum(cfg.auto_restart_max, 3);
        const cAutoWin = Math.round(_resNum(cfg.auto_restart_window_sec, 600) / 60);
        let html = '<div class="res-grid">' +
            '<div class="res-card"><h4>内存水位</h4>' +
            _resBar("当前占用", mem, mem.source || "unknown") +
            '<div class="res-hint">告警 ' + cWarn + '% · 排空 ' +
            cDrain + '% · 限新建 ' + cReject + '%</div></div>' +
            '<div class="res-card"><h4>数据目录</h4>' +
            _resBar("磁盘占用", disk, "可清理 " + _resFmtBytes(disk.disposable_bytes)) +
            '<div class="res-hint">上限 ' + cDisk + ' MB · 超出后按最旧优先清理缓存与旧包</div></div>' +
            '</div>';
        html += '<div class="res-stat"><span class="res-badge ok">正常 ' + _resNum(cnt.healthy, 0) + '</span>' +
            '<span class="res-badge warn">降级 ' + _resNum(cnt.degraded, 0) + '</span>' +
            '<span class="res-badge err">异常 ' + _resNum(cnt.unhealthy, 0) + '</span>' +
            '<span class="hint">共 ' + _resNum(health.total, 0) + ' 个实例 · 并发批量 ' + _resNum(d.batch_active, 0) +
            ' / ' + cBatch + '</span></div>';
        const rows = Array.isArray(health.instances) ? health.instances : [];
        html += '<div class="res-list">' + (rows.length ? rows.map(function (r) {
            const st = r && r.state === "healthy" ? "ok" : (r && r.state === "degraded" ? "warn" : "err");
            return '<div class="res-item"><span class="res-badge ' + st + '">' +
                esc(st === "ok" ? "正常" : st === "warn" ? "降级" : "异常") + '</span>' +
                '<b>' + esc(r && r.name) + '</b><span class="hint">' + esc(r && r.reason) + '</span>' +
                '<span class="spacer"></span><button class="btn-mini" data-res-probe="' + esc((r && r.sid) || "") + '">探测 CDP</button></div>';
        }).join("") : '<div class="dev-empty">暂无实例</div>') + '</div>';
        const lastCheck = _resNum(d && d.last_check, 0);
        html += '<div class="res-cfg"><h4>治理设置</h4><div class="res-cfg-grid">' +
            '<label>内存告警 %<input id="rsWarn" type="number" min="10" max="99" value="' + cWarn + '"></label>' +
            '<label>排空阈值 %<input id="rsDrain" type="number" min="20" max="100" value="' + cDrain + '"></label>' +
            '<label>限制新建 %<input id="rsReject" type="number" min="30" max="100" value="' + cReject + '"></label>' +
            '<label>空闲回收（秒，0=关闭）<input id="rsIdle" type="number" min="0" max="86400" value="' + cIdle + '"></label>' +
            '<label>磁盘上限 MB<input id="rsDisk" type="number" min="16" max="65536" value="' + cDisk + '"></label>' +
            '<label>批量并发<input id="rsBatch" type="number" min="1" max="32" value="' + cBatch + '"></label>' +
            '<label class="res-chk"><input id="rsAuto" type="checkbox" ' + (cfg.auto_restart ? "checked" : "") + '> 崩溃自动拉起（最多 ' + cAutoMax + ' 次 / ' + cAutoWin + ' 分钟）</label>' +
            '</div><div class="actions"><button class="btn-primary" onclick="saveResilienceConfig()">保存设置</button>' +
            '<button class="btn-mini" onclick="resiliencePrune()">清理旧文件</button>' +
            '<button class="btn-mini btn-danger" onclick="resilienceDrain()">排空空闲实例</button></div></div>';
        html += '<div class="res-hint">上次巡检：' + (lastCheck ? new Date(lastCheck * 1000).toLocaleTimeString() : "尚未执行") +
            ' · ' + esc((d && d.last_action) || "无需处理") + '</div>';
        // 重绘前保存全部输入框草稿：轮询刷新时不只保留当前焦点框，用户改了一半的其它字段也不丢。
        const draft = {};
        Array.prototype.forEach.call(body.querySelectorAll("input[id]"), function (el) {
            draft[el.id] = el.type === "checkbox" ? el.checked : el.value;
        });
        const active = document.activeElement;
        const edit = active instanceof HTMLInputElement && active.id && body.contains(active)
            ? { id: active.id, start: active.selectionStart, end: active.selectionEnd }
            : null;
        body.innerHTML = html;
        Object.keys(draft).forEach(function (id) {
            const el = document.getElementById(id);
            if (!el || !body.contains(el)) return;
            if (el.type === "checkbox") el.checked = draft[id];
            else el.value = draft[id];
        });
        if (edit) {
            const input = document.getElementById(edit.id);
            if (input instanceof HTMLInputElement && body.contains(input)) {
                input.focus({ preventScroll: true });
                if (edit.start !== null && edit.end !== null) {
                    try { input.setSelectionRange(edit.start, edit.end); } catch (e) {}
                }
            }
        }
        const list = body.querySelector(".res-list");
        if (list) list.addEventListener("click", function (e) {
            const btn = e.target.closest("[data-res-probe]");
            if (btn) resilienceProbe(btn.getAttribute("data-res-probe"));
        });
    } catch (e) {
        if (seq !== _resLoadSeq) return;
        if (silent) return;   // 后台轮询失败不清空面板，保留上次可用状态
        const body = document.getElementById("resilienceBody");
        if (body) body.innerHTML = '<div class="dev-empty">加载失败，请稍后重试：' + esc(e.message || e) + "</div>";
    }
}
function _resIntField(el, name, lo, hi) {
    const raw = el ? String(el.value).trim() : "";
    if (!/^-?\d+$/.test(raw)) throw new Error(name + " 需要填写整数");
    const n = Number(raw);
    if (!Number.isSafeInteger(n) || n < lo || n > hi) throw new Error(name + " 超出允许范围（" + lo + " ~ " + hi + "）");
    return n;
}
async function saveResilienceConfig() {
    if (_resBusy.save) return;
    const g = id => document.getElementById(id);
    if (!g("rsWarn")) return;
    let payload;
    try {
        const warn = _resIntField(g("rsWarn"), "内存告警阈值", 10, 99);
        const drain = _resIntField(g("rsDrain"), "排空阈值", 20, 100);
        const reject = _resIntField(g("rsReject"), "限制新建阈值", 30, 100);
        if (warn > drain || drain > reject) throw new Error("阈值需满足：内存告警 ≤ 排空阈值 ≤ 限制新建");
        payload = {
            mem_warn_pct: warn, mem_drain_pct: drain, mem_reject_pct: reject,
            idle_ttl_sec: _resIntField(g("rsIdle"), "空闲回收时间", 0, 86400),
            disk_max_mb: _resIntField(g("rsDisk"), "磁盘上限", 16, 65536),
            batch_concurrency: _resIntField(g("rsBatch"), "批量并发", 1, 32),
            auto_restart: !!g("rsAuto").checked,
        };
    } catch (e) {
        toast("无法保存：" + (e.message || e), "warn");
        return;
    }
    _resBusy.save = true;
    const btn = g("resilienceBody") && g("resilienceBody").querySelector(".btn-primary");
    if (btn) btn.disabled = true;
    try {
        await api("/api/resilience/config", {
            method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
        });
        toast("治理设置已保存", "ok");
        loadResilience(true);
    } catch (e) { toast("保存失败: " + (e.message || e), "error"); }
    finally { _resBusy.save = false; if (btn) btn.disabled = false; }
}
async function resiliencePrune() {
    if (_resBusy.prune) return;
    _resBusy.prune = true;
    try {
        const d = await api("/api/resilience/prune", { method: "POST" });
        toast("已清理 " + (d.removed_count || 0) + " 个旧文件，释放 " + _resFmtBytes(d.freed_bytes), "ok");
        loadResilience(true);
    } catch (e) { toast("清理失败: " + (e.message || e), "error"); }
    finally { _resBusy.prune = false; }
}
async function resilienceDrain() {
    if (_resBusy.drain) return;
    const yes = await ask("停止空闲实例会影响其当前标签页，确定按空闲时长排空？",
        { title: "排空空闲实例", message: "仅回收超过空闲阈值的实例；未开启空闲回收时不会执行。", okText: "排空", danger: true });
    if (!yes) return;
    _resBusy.drain = true;
    try {
        const d = await api("/api/resilience/drain", {
            method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ force: false }),
        });
        if (d.reason) toast(d.reason, "warn");
        else toast("已排空 " + ((d.stopped || []).length) + " 个空闲实例", "ok");
        loadResilience(true);
    } catch (e) { toast("排空失败: " + (e.message || e), "error"); }
    finally { _resBusy.drain = false; }
}
async function resilienceProbe(sid) {
    if (_resBusy.probe) return;
    _resBusy.probe = true;
    try {
        const d = await api("/api/instance/" + encodeURIComponent(sid) + "/cdp-probe", {
            method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ timeout: 5 }),
        });
        toast(d.ok ? "CDP 已就绪" : "CDP 仍未就绪，请稍后再试", d.ok ? "ok" : "warn");
        loadResilience(true);
    } catch (e) { toast("探测失败: " + (e.message || e), "error"); }
    finally { _resBusy.probe = false; }
}
