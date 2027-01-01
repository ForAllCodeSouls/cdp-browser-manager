/* 第八轮：系统健康与资源治理面板（对应 resilience_core.py） */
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
    if (window.CDMP_SHARED && CDMP_SHARED.clearTimers) CDMP_SHARED.clearTimers("resilience");
}
function _resStateClass(level) {
    return (level === "ok" || level === "warn" || level === "drain" || level === "reject" ||
            level === "full") ? level : "ok";
}
function _resFmtBytes(n) {
    n = Number(n) || 0;
    if (n < 1024) return n + " B";
    if (n < 1048576) return (n / 1024).toFixed(1) + " KB";
    if (n < 1073741824) return (n / 1048576).toFixed(1) + " MB";
    return (n / 1073741824).toFixed(2) + " GB";
}
function _resBar(label, info, extra) {
    const pct = Math.min(100, Math.max(0, Number(info.pct) || 0));
    return '<div class="res-row"><div class="res-row-head"><b>' + esc(label) + '</b>' +
        '<span>' + esc(_resFmtBytes(info.used_bytes)) + ' / ' + esc(_resFmtBytes(info.limit_bytes || info.max_bytes || 0)) +
        ' · ' + pct + '%' + (extra ? ' · ' + esc(extra) : '') + '</span></div>' +
        '<div class="res-bar ' + _resStateClass(info.level) + '"><i style="width:' + pct + '%"></i></div></div>';
}
async function loadResilience(silent) {
    try {
        const d = await api("/api/resilience/status", {}, 8000);
        const body = document.getElementById("resilienceBody");
        if (!body) return;
        const mem = d.memory || {}, disk = d.disk || {}, health = d.health || {}, cfg = d.config || {};
        const cnt = health.counts || {};
        let html = '<div class="res-grid">' +
            '<div class="res-card"><h4>内存水位</h4>' +
            _resBar("当前占用", mem, mem.source || "unknown") +
            '<div class="res-hint">告警 ' + (cfg.mem_warn_pct || 80) + '% · 排空 ' +
            (cfg.mem_drain_pct || 92) + '% · 限新建 ' + (cfg.mem_reject_pct || 97) + '%</div></div>' +
            '<div class="res-card"><h4>数据目录</h4>' +
            _resBar("磁盘占用", disk, "可清理 " + _resFmtBytes(disk.disposable_bytes)) +
            '<div class="res-hint">上限 ' + (cfg.disk_max_mb || 512) + ' MB · 超出后按最旧优先清理缓存与旧包</div></div>' +
            '</div>';
        html += '<div class="res-stat"><span class="res-badge ok">正常 ' + (cnt.healthy || 0) + '</span>' +
            '<span class="res-badge warn">降级 ' + (cnt.degraded || 0) + '</span>' +
            '<span class="res-badge err">异常 ' + (cnt.unhealthy || 0) + '</span>' +
            '<span class="hint">共 ' + (health.total || 0) + ' 个实例 · 并发批量 ' + (d.batch_active || 0) +
            ' / ' + (cfg.batch_concurrency || 4) + '</span></div>';
        const rows = health.instances || [];
        html += '<div class="res-list">' + (rows.length ? rows.map(function (r) {
            return '<div class="res-item"><span class="res-badge ' +
                (r.state === "healthy" ? "ok" : r.state === "degraded" ? "warn" : "err") + '">' +
                esc(r.state === "healthy" ? "正常" : r.state === "degraded" ? "降级" : "异常") + '</span>' +
                '<b>' + esc(r.name) + '</b><span class="hint">' + esc(r.reason) + '</span>' +
                '<span class="spacer"></span><button class="btn-mini" data-res-probe="' + esc(r.sid) + '">探测 CDP</button></div>';
        }).join("") : '<div class="dev-empty">暂无实例</div>') + '</div>';
        html += '<div class="res-cfg"><h4>治理设置</h4><div class="res-cfg-grid">' +
            '<label>内存告警 %<input id="rsWarn" type="number" min="10" max="99" value="' + (cfg.mem_warn_pct || 80) + '"></label>' +
            '<label>排空阈值 %<input id="rsDrain" type="number" min="20" max="100" value="' + (cfg.mem_drain_pct || 92) + '"></label>' +
            '<label>限制新建 %<input id="rsReject" type="number" min="30" max="100" value="' + (cfg.mem_reject_pct || 97) + '"></label>' +
            '<label>空闲回收（秒，0=关闭）<input id="rsIdle" type="number" min="0" max="86400" value="' + (cfg.idle_ttl_sec || 0) + '"></label>' +
            '<label>磁盘上限 MB<input id="rsDisk" type="number" min="16" max="65536" value="' + (cfg.disk_max_mb || 512) + '"></label>' +
            '<label>批量并发<input id="rsBatch" type="number" min="1" max="32" value="' + (cfg.batch_concurrency || 4) + '"></label>' +
            '<label class="res-chk"><input id="rsAuto" type="checkbox" ' + (cfg.auto_restart ? "checked" : "") + '> 崩溃自动拉起（最多 ' + (cfg.auto_restart_max || 3) + ' 次 / ' + Math.round((cfg.auto_restart_window_sec || 600) / 60) + ' 分钟）</label>' +
            '</div><div class="actions"><button class="btn-primary" onclick="saveResilienceConfig()">保存设置</button>' +
            '<button class="btn-mini" onclick="resiliencePrune()">清理旧文件</button>' +
            '<button class="btn-mini btn-danger" onclick="resilienceDrain()">排空空闲实例</button></div></div>';
        html += '<div class="res-hint">上次巡检：' + (d.last_check ? new Date(d.last_check * 1000).toLocaleTimeString() : "尚未执行") +
            ' · ' + esc(d.last_action || "无需处理") + '</div>';
        // 轮询刷新前记住正在编辑的输入框，避免整块重绘清空用户未保存的设置。
        const active = document.activeElement;
        const edit = active instanceof HTMLInputElement && active.id && body.contains(active)
            ? { id: active.id, value: active.value, checked: active.checked,
                start: active.selectionStart, end: active.selectionEnd }
            : null;
        body.innerHTML = html;
        if (edit) {
            const input = document.getElementById(edit.id);
            if (input instanceof HTMLInputElement && body.contains(input)) {
                input.value = edit.value;
                input.checked = edit.checked;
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
        if (!silent) toast("加载系统健康失败: " + (e.message || e), "error");
        const body = document.getElementById("resilienceBody");
        if (body) body.innerHTML = '<div class="dev-empty">加载失败，请稍后重试：' + esc(e.message || e) + "</div>";
    }
}
async function saveResilienceConfig() {
    const g = id => document.getElementById(id);
    if (!g("rsWarn")) return;
    try {
        await api("/api/resilience/config", {
            method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                mem_warn_pct: Number(g("rsWarn").value), mem_drain_pct: Number(g("rsDrain").value),
                mem_reject_pct: Number(g("rsReject").value), idle_ttl_sec: Number(g("rsIdle").value),
                disk_max_mb: Number(g("rsDisk").value), batch_concurrency: Number(g("rsBatch").value),
                auto_restart: !!g("rsAuto").checked,
            }),
        });
        toast("治理设置已保存", "ok");
        loadResilience(true);
    } catch (e) { toast("保存失败: " + (e.message || e), "error"); }
}
async function resiliencePrune() {
    try {
        const d = await api("/api/resilience/prune", { method: "POST" });
        toast("已清理 " + (d.removed_count || 0) + " 个旧文件，释放 " + _resFmtBytes(d.freed_bytes), "ok");
        loadResilience(true);
    } catch (e) { toast("清理失败: " + (e.message || e), "error"); }
}
async function resilienceDrain() {
    const yes = await ask("停止空闲实例会影响其当前标签页，确定按空闲时长排空？",
        { title: "排空空闲实例", message: "仅回收超过空闲阈值的实例；未开启空闲回收时不会执行。", okText: "排空", danger: true });
    if (!yes) return;
    try {
        const d = await api("/api/resilience/drain", {
            method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ force: false }),
        });
        if (d.reason) toast(d.reason, "warn");
        else toast("已排空 " + ((d.stopped || []).length) + " 个空闲实例", "ok");
        loadResilience(true);
    } catch (e) { toast("排空失败: " + (e.message || e), "error"); }
}
async function resilienceProbe(sid) {
    try {
        const d = await api("/api/instance/" + encodeURIComponent(sid) + "/cdp-probe", {
            method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ timeout: 5 }),
        });
        toast(d.ok ? "CDP 已就绪" : "CDP 仍未就绪，请稍后再试", d.ok ? "ok" : "warn");
        loadResilience(true);
    } catch (e) { toast("探测失败: " + (e.message || e), "error"); }
}
