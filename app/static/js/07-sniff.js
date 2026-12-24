/* 全局抓包页：订阅 /ws/sniff 汇总流，多维筛选 + 过滤计数 + 详情按需拉取。 */
(function () {
    "use strict";
    const $ = (id) => document.getElementById(id);
    // 本脚本可能随 loadPanelScripts 被灌进 index.html（测试环境），
    // 此时没有抓包页元素，直接跳过初始化，避免 null.onclick 报错。
    if (!$("reqBody") || !$("btnToggle")) return;
    const QS = new URLSearchParams(location.search);
    const SHARED = window.CDMP_SHARED;
    let apiKey = QS.get("key") || "";
    try { if (!apiKey) apiKey = localStorage.getItem(window.CDMP_CONST.STORAGE.apiKey) || ""; } catch (e) {}
    let uiTicket = { v: QS.get("ticket") || "", exp: QS.get("ticket") ? Date.now() + 60000 : 0, ttl: 60 };

    function keyQuery(url) { return SHARED.keyQuery(url, apiKey, uiTicket); }
    function authHeaders() { return SHARED.authHeaders(apiKey); }
    function esc(s) { return SHARED.esc(s == null ? "" : String(s)); }
    function jsArg(s) { return SHARED.jsArg(s); }
    function tr(key) { return (typeof T === "function") ? T(key) : key; }
    async function api(url, options, timeoutMs) {
        return SHARED.requestJson(url, options, timeoutMs, {
            apiKey: apiKey, keyQuery: keyQuery,
            on401: async function () {
                if (!apiKey) return false;
                try {
                    const res = await fetch("/api/ticket", { method: "POST", headers: authHeaders() });
                    if (res.ok) {
                        const d = await res.json();
                        if (d.ticket) uiTicket = { v: d.ticket, exp: Date.now() + (parseInt(d.ttl, 10) || 60) * 1000, ttl: 60 };
                        return SHARED.ticketValid(uiTicket);
                    }
                } catch (e) {}
                return false;
            }
        });
    }

    const RES_TYPES = ["document", "stylesheet", "script", "image", "font", "xhr", "fetch", "websocket", "media", "manifest", "other"];
    let allRows = [];        // 服务端已按过滤规则处理过的当前视图集合（含隐藏标记在 stats 里）
    let statsNow = { total: 0, filtered: 0, matched: 0 };
    let lastSnapshot = null; // 最近一次 stats/filters 快照
    let filters = {};
    let selectedSeq = null;
    let detailTab = "overview";
    let ws = null, retryTimer = null;
    let limit = 200;
    let hiddenSeqs = new Set(); // 实时推送中已计入「已隐藏」计数的 seq（避免重复计数）
    let detailText = "";      // 当前详情面板文本（复制/下载用）
    let renderScheduled = false; // WS 突发帧合并：16ms 内的多条 row/row_update 只渲染一次

    // ---------- 状态 ----------
    function setEngine(on, detail) {
        const el = $("engineState");
        el.textContent = on ? "● " + tr("采集中") + (detail ? " · " + detail : "")
                            : "○ " + tr("已暂停") + (detail ? " · " + detail : "");
        el.className = "state " + (on ? "on" : "off");
        $("btnToggle").textContent = on ? tr("暂停采集") : tr("开始采集");
    }

    // ---------- WS ----------
    function connect() {
        const proto = location.protocol === "https:" ? "wss:" : "ws:";
        const url = keyQuery(proto + "//" + location.host + "/ws/sniff");
        try { ws = new WebSocket(url); } catch (e) { scheduleReconnect(); return; }
        ws.onmessage = function (ev) {
            let m; try { m = JSON.parse(ev.data); } catch (e) { return; }
            if (m.type === "snapshot") {
                lastSnapshot = m.data || {};
                filters = lastSnapshot.filters || filters;
                applySnapshot(lastSnapshot);
            } else if (m.type === "row") {
                onRow(m.data);
            } else if (m.type === "row_update") {
                onRowUpdate(m.data);
            } else if (m.type === "cleared") {
                allRows = []; hiddenSeqs.clear(); render();
            } else if (m.type === "filters") {
                filters = (m.data && m.data.filters) || filters;
                refreshFromServer();
            }
        };
        ws.onclose = function () { scheduleReconnect(); };
        ws.onerror = function () { try { ws.close(); } catch (e) {} };
    }
    function scheduleReconnect() {
        if (retryTimer) return;
        retryTimer = setTimeout(function () { retryTimer = null; connect(); }, 2000);
    }

    function applySnapshot(snap) {
        allRows = Array.isArray(snap.rows) ? snap.rows.slice() : [];
        hiddenSeqs.clear(); // 快照行已由服务端按规则过滤，实时计数基线重置
        statsNow = { total: snap.total || 0, filtered: snap.filtered || 0, matched: snap.matched || 0 };
        buildFilterOptions();
        render();
        renderStats();
    }
    function upsertRow(row) {
        if (!row) return;
        const i = allRows.findIndex(function (r) { return r.seq === row.seq; });
        const isNew = i < 0;
        const wasHidden = hiddenSeqs.has(row.seq);
        if (isNew) {
            allRows.push(row);
            if (allRows.length > limit + 400) allRows.splice(0, allRows.length - (limit + 400));
            statsNow.total += 1;
        } else {
            // 同 seq 到达（重定向骨架 / 完成帧 / 重连重复帧）：合并，不重复计数
            allRows[i] = row;
        }
        // 与 rows 查询保持一致：被规则隐藏的行计入「已隐藏」，默认不进列表。
        // hidden 状态可能随响应到达而变化（如按 4xx 隐藏），据此同步计数。
        if (row.hidden && !wasHidden) { statsNow.filtered += 1; hiddenSeqs.add(row.seq); }
        else if (!row.hidden && wasHidden) { statsNow.filtered = Math.max(0, statsNow.filtered - 1); hiddenSeqs.delete(row.seq); }
        scheduleRender();
    }
    function onRow(row) { upsertRow(row); }
    function onRowUpdate(row) { upsertRow(row); }

    // ---------- 筛选构建 ----------
    function buildFilterOptions() {
        // 从当前数据 + tabs 列表汇聚实例与标签候选
        const insts = {}, tabs = {};
        allRows.forEach(function (r) {
            if (r.inst) insts[r.inst] = 1;
            if (r.sid && r.tid) tabs[r.sid + "|" + r.tid] = (r.tab_title || r.tab_url || r.tid);
        });
        const instSel = $("fInst"), tabSel = $("fTab");
        const curInst = instSel.value, curTab = tabSel.value;
        instSel.innerHTML = '<option value="">' + esc(tr("全部浏览器")) + "</option>" +
            Object.keys(insts).sort().map(function (x) { return '<option value="' + esc(x) + '">' + esc(x) + "</option>"; }).join("");
        tabSel.innerHTML = '<option value="">' + esc(tr("全部页面")) + "</option>" +
            Object.keys(tabs).sort().map(function (k) {
                const p = k.split("|");
                return '<option value="' + esc(k) + '">' + esc(String(tabs[k]).slice(0, 40)) + " · " + esc(p[1].slice(0, 8)) + "</option>";
            }).join("");
        instSel.value = curInst; tabSel.value = curTab;
        const tySel = $("fType");
        if (tySel.options.length <= 1) {
            tySel.innerHTML = '<option value="">' + esc(tr("全部类型")) + "</option>" +
                RES_TYPES.map(function (t) { return '<option value="' + t + '">' + t + "</option>"; }).join("");
        }
    }

    function clientParams() {
        const tabVal = $("fTab").value;
        const p = {
            inst: $("fInst").value, // 按实例显示名筛选（客户端），服务端按 sid 筛选另计
            tid: tabVal ? tabVal.split("|")[1] : "",
            type: $("fType").value,
            status: $("fStatus").value,
            method: $("fMethod").value,
            q: $("fKw").value.trim().toLowerCase(),
            include_hidden: $("fHidden").checked ? 1 : 0,
            limit: limit, offset: 0,
        };
        return p;
    }

    function filterLocal(row, p) {
        // 实时推送的隐藏行：未勾选「显示已隐藏」时不进列表（统计仍计入）
        if (row.hidden && !p.include_hidden) return false;
        if (p.inst && row.inst !== p.inst) return false;
        if (p.tid && row.tid !== p.tid) return false;
        if (p.type && row.type !== p.type) return false;
        if (p.method && String(row.method).toUpperCase() !== p.method) return false;
        if (p.status) {
            const s = String(row.status || 0);
            if (p.status.endsWith("xx")) { if (s[0] !== p.status[0]) return false; }
            else if (s !== p.status) return false;
        }
        if (p.q) {
            const hay = ((row.url || "") + " " + (row.tab_title || "")).toLowerCase();
            if (hay.indexOf(p.q) < 0) return false;
        }
        return true;
    }

    // ---------- 渲染 ----------
    // 批处理：突发 3000 条 row/row_update 时只合并成每 16ms 一次 DOM 重建，降低主线程与 WS 接收竞争
    function scheduleRender() {
        if (renderScheduled) return;
        renderScheduled = true;
        setTimeout(function () { renderScheduled = false; render(); }, 16);
    }
    function render() {
        const p = clientParams();
        const shown = allRows.filter(function (r) { return filterLocal(r, p); });
        const tbody = $("reqBody");
        tbody.innerHTML = shown.map(function (r) {
            const st = r.status || (r.failed ? "×" : "…");
            const sc = st >= 500 ? "st-5" : st >= 400 ? "st-4" : st >= 300 ? "st-3" : st >= 200 ? "st-2" : "";
            const sz = r.size ? fmtSize(r.size) : "—";
            const dur = r.duration_ms ? r.duration_ms + "ms" : "—";
            return '<tr data-seq="' + r.seq + '" class="' + (r.seq === selectedSeq ? "sel" : "") + '" onclick="window.__sniff.select(' + r.seq + ')">' +
                '<td class="t" title="' + esc(new Date(r.ts).toLocaleTimeString()) + '">' + esc(hhmmss(r.ts)) + "</td>" +
                '<td class="ins" title="' + esc(r.inst) + '">' + esc(r.inst || "—") + "</td>" +
                '<td class="tabx" title="' + esc(r.tab_title || r.tab_url) + '">' + esc(r.tab_title || (r.tab_url || "").slice(0, 30)) + "</td>" +
                '<td class="m">' + esc(r.method) + "</td>" +
                '<td title="' + esc(r.url) + '">' + esc(r.url) + "</td>" +
                '<td class="s ' + sc + '">' + esc(st) + "</td>" +
                '<td class="ty ' + (r.type === "image" ? "ty-img" : "") + '">' + esc(r.type) + "</td>" +
                '<td class="sz">' + esc(sz) + "</td>" +
                '<td class="dur">' + esc(dur) + "</td>" +
                "</tr>";
        }).join("");
        $("empty").style.display = shown.length ? "none" : "block";
        $("rowInfo").textContent = shown.length + " / " + allRows.length;
        renderStats();
    }

    function renderStats() {
        const s = lastSnapshot && lastSnapshot.stats ? lastSnapshot.stats : {};
        const byType = s.by_type || {};
        const p = clientParams();
        const visible = allRows.filter(function (r) { return filterLocal(r, p); }).length;
        const parts = [
            chip(tr("总请求"), statsNow.total),
            chip(tr("当前显示"), visible),
            chip(tr("已隐藏"), statsNow.filtered, "hidden-chip"),
        ];
        Object.keys(byType).sort(function (a, b) { return byType[b] - byType[a]; }).slice(0, 6).forEach(function (t) {
            parts.push('<span class="chip">' + esc(t) + "<b>" + byType[t] + "</b></span>");
        });
        $("stats").innerHTML = parts.join("");
    }
    function chip(label, val, cls) {
        return '<span class="chip' + (cls ? " " + cls : "") + '">' + esc(label) + "<b>" + esc(val) + "</b></span>";
    }
    function hhmmss(ms) {
        const d = new Date(ms);
        const p = (n) => (n < 10 ? "0" : "") + n;
        return p(d.getHours()) + ":" + p(d.getMinutes()) + ":" + p(d.getSeconds());
    }
    function fmtSize(n) {
        if (n < 1024) return n + "B";
        if (n < 1048576) return Math.round(n / 1024) + "KB";
        return (n / 1048576).toFixed(1) + "MB";
    }

    // ---------- 详情 ----------
    function select(seq) {
        selectedSeq = seq;
        const r = allRows.find(function (x) { return x.seq === seq; });
        document.querySelectorAll("#reqBody tr").forEach(function (tr) {
            tr.classList.toggle("sel", Number(tr.getAttribute("data-seq")) === seq);
        });
        if (!r) return;
        $("detailPanel").classList.add("open");
        $("detailUrl").textContent = r.url;
        renderDetail(r);
    }
    function setDetail(text) {
        detailText = text;
        $("detailBody").textContent = text;
    }
    function prettyMaybe(text) {
        // JSON 响应自动缩进展示（解析失败原样返回，不影响非 JSON / 截断内容）
        const t = String(text || "").trim();
        if (t.length < 2 || (t[0] !== "{" && t[0] !== "[")) return text;
        try { return JSON.stringify(JSON.parse(t), null, 2); } catch (e) { return text; }
    }
    function renderDetail(r) {
        if (detailTab === "overview") {
            const lines = [
                ["URL", r.url],
                [tr("方法"), r.method],
                [tr("状态"), (r.status || "—") + (r.status_text ? " " + r.status_text : "")],
                [tr("类型"), r.type + (r.mime ? " (" + r.mime + ")" : "")],
                [tr("浏览器"), r.inst],
                [tr("页面"), r.tab_title + " · " + r.tab_url],
                [tr("大小"), r.size ? fmtSize(r.size) : "—"],
                [tr("耗时"), r.duration_ms ? r.duration_ms + "ms" : "—"],
                [tr("时间"), new Date(r.ts).toLocaleString()],
                [tr("SID"), r.sid], [tr("标签 ID"), r.tid],
            ];
            if (r.failed) lines.push([tr("失败"), r.failed]);
            setDetail(lines.map(function (x) { return x[0] + ": " + x[1]; }).join("\n"));
        } else if (detailTab === "reqh") {
            setDetail(headersText(r.req_headers));
        } else if (detailTab === "resh") {
            setDetail(headersText(r.resp_headers));
        } else if (detailTab === "body") {
            setDetail(tr("加载中…"));
            api("/api/sniff/body/" + r.seq, {}, 15000).then(function (d) {
                if (selectedSeq !== r.seq || detailTab !== "body") return;
                let out = "";
                if (d.error) out += "[error] " + d.error + "\n";
                out += "----- REQUEST -----\n" + (d.request ? prettyMaybe(d.request) : "[empty]");
                out += "\n----- RESPONSE -----\n" + (d.response ? prettyMaybe(d.response) : "[empty]");
                setDetail(out.slice(0, 200000));
            }).catch(function (e) { setDetail(tr("加载失败: ") + e.message); });
        }
    }
    function headersText(h) {
        h = h || {};
        const keys = Object.keys(h);
        return keys.length ? keys.map(function (k) { return k + ": " + h[k]; }).join("\n") : tr("（无）");
    }
    function closeDetail() {
        $("detailPanel").classList.remove("open");
        selectedSeq = null;
    }

    // ---------- 过滤规则 ----------
    function parseList(s) {
        return String(s || "").split(/[,，]/).map(function (x) { return x.trim(); }).filter(Boolean);
    }
    function renderHideTypes() {
        const box = $("hideTypesChips");
        box.innerHTML = RES_TYPES.map(function (t) {
            const on = (filters.hide_types || []).indexOf(t) >= 0;
            return '<span class="tag"><input type="checkbox" class="ht" value="' + t + '"' + (on ? " checked" : "") + '><b>' + t + "</b></span>";
        }).join("");
    }
    async function saveFilters() {
        const f = {
            hide_types: Array.prototype.slice.call(document.querySelectorAll(".ht:checked")).map(function (x) { return x.value; }),
            hide_status: parseList($("hideStatus").value),
            hide_keywords: parseList($("hideKw").value),
            hide_regex: $("hideRegex").value.trim(),
            only_keywords: parseList($("onlyKw").value),
            redact_headers: $("fRedact") ? !!$("fRedact").checked : true,
        };
        const d = await api("/api/sniff/filters", { method: "POST", headers: Object.assign({ "Content-Type": "application/json" }, authHeaders()), body: JSON.stringify({ filters: f }) });
        if (d && d.filters) { filters = d.filters; fillFilterInputs(); refreshFromServer(); }
        $("filterBox").style.display = "none";
    }
    function fillFilterInputs() {
        renderHideTypes();
        $("hideStatus").value = (filters.hide_status || []).join(",");
        $("hideKw").value = (filters.hide_keywords || []).join(",");
        $("hideRegex").value = filters.hide_regex || "";
        $("onlyKw").value = (filters.only_keywords || []).join(",");
        if ($("fRedact")) $("fRedact").checked = filters.redact_headers !== false;
    }

    // ---------- 服务端查询（用于过滤规则变更后重新取带统计的数据） ----------
    async function refreshFromServer() {
        const p = clientParams();
        const qs = new URLSearchParams();
        Object.keys(p).forEach(function (k) { if (p[k] !== "" && p[k] != null) qs.set(k, p[k]); });
        try {
            const d = await api("/api/sniff/rows?" + qs.toString(), {}, 15000);
            lastSnapshot = d;
            allRows = Array.isArray(d.rows) ? d.rows.slice() : [];
            hiddenSeqs.clear(); // 以服务端数据为新基线，实时计数重新累积
            statsNow = { total: d.total || 0, filtered: d.filtered || 0, matched: d.matched || 0 };
            buildFilterOptions(); render(); renderStats();
        } catch (e) {}
    }

    // ---------- 导出 ----------
    function downloadText(name, text, mime) {
        const blob = new Blob([text], { type: mime || "text/plain;charset=utf-8" });
        const a = document.createElement("a");
        a.href = URL.createObjectURL(blob);
        a.download = name;
        a.click();
        setTimeout(function () { URL.revokeObjectURL(a.href); }, 1000);
    }
    function fallbackCopy(text) {
        try {
            const ta = document.createElement("textarea");
            ta.value = text;
            ta.style.position = "fixed";
            ta.style.left = "-9999px";
            document.body.appendChild(ta);
            ta.select();
            const ok = document.execCommand && document.execCommand("copy");
            document.body.removeChild(ta);
            return !!ok;
        } catch (e) { return false; }
    }
    function copyDetail() {
        const b = $("btnCopyDetail");
        const text = detailText || "";
        const old = tr("复制");
        function done(okFlag) {
            if (!b) return;
            b.textContent = okFlag ? tr("已复制") : tr("复制失败");
            setTimeout(function () { b.textContent = old; }, 1200);
        }
        try {
            if (navigator.clipboard && navigator.clipboard.writeText) {
                navigator.clipboard.writeText(text).then(function () { done(true); }, function () { done(fallbackCopy(text)); });
            } else {
                done(fallbackCopy(text));
            }
        } catch (e) { done(false); }
    }
    function downloadDetail() {
        const r = allRows.find(function (x) { return x.seq === selectedSeq; });
        const seq = r ? r.seq : "detail";
        downloadText("sniff-detail-" + seq + ".txt", detailText || "");
    }
    async function exportHar() {
        // HAR 1.2：复用当前筛选条件（与服务端 /api/sniff/har 同参），由后端统一脱敏后返回 JSON
        const p = clientParams();
        const qs = new URLSearchParams();
        Object.keys(p).forEach(function (k) { if (p[k] !== "" && p[k] != null) qs.set(k, p[k]); });
        // P1-4 第二阶段：勾选「含响应体」时请求内联请求体/响应体（服务端受限流与预算约束）
        const withBodies = !!($("harBodies") && $("harBodies").checked);
        if (withBodies) qs.set("bodies", "1");
        try {
            const har = await api("/api/sniff/har?" + qs.toString(), {}, withBodies ? 60000 : 30000);
            downloadText("sniff-" + Date.now() + ".har", JSON.stringify(har, null, 2), "application/json");
        } catch (e) { alert(tr("导出 HAR 失败: ") + e.message); }
    }
    function exportCsv() {
        const p = clientParams();
        const shown = allRows.filter(function (r) { return filterLocal(r, p); });
        const cols = ["ts", "inst", "tab_title", "method", "url", "status", "type", "mime", "size", "duration_ms", "sid", "tid"];
        const head = cols.join(",");
        const lines = shown.map(function (r) {
            return cols.map(function (c) {
                let v = r[c]; if (c === "ts") v = new Date(r.ts).toISOString();
                return '"' + String(v == null ? "" : v).replace(/"/g, '""') + '"';
            }).join(",");
        });
        const blob = new Blob(["\ufeff" + head + "\n" + lines.join("\n")], { type: "text/csv;charset=utf-8" });
        const a = document.createElement("a");
        a.href = URL.createObjectURL(blob);
        a.download = "sniff-" + Date.now() + ".csv";
        a.click();
        setTimeout(function () { URL.revokeObjectURL(a.href); }, 1000);
    }

    // ---------- 事件绑定 ----------
    async function refreshStatus() {
        // 后台标签页不轮询，恢复可见时由 visibilitychange 立即补一次
        if (document.visibilityState === "hidden") return;
        try {
            const d = await api("/api/sniff/status", {}, 8000);
            let detail = "";
            if (d.shared_enabled && d.shared_links != null && d.shared_links > 0) {
                // 共享模式：强调「多标签共用少量连接」
                detail = (d.shared_sessions || 0) + " " + tr("标签") + " / " +
                         (d.cdp_connections != null ? d.cdp_connections : d.shared_links) + " " + tr("条连接");
            } else {
                detail = (d.subscriptions != null ? d.subscriptions : "") + " " + tr("个订阅");
            }
            if (d.enum_backoff > 0) detail += " · " + d.enum_backoff + " " + tr("个实例退避中");
            setEngine(!!d.enabled, detail);
        } catch (e) { setEngine(false, tr("连接失败")); }
    }
    let clearArmed = false, clearArmTimer = null;
    function disarmClear() {
        clearArmed = false;
        if (clearArmTimer) { clearTimeout(clearArmTimer); clearArmTimer = null; }
        const b = $("btnClear");
        if (b) { b.classList.remove("danger"); b.textContent = tr("清空"); }
    }
    async function doClear() {
        await api("/api/sniff/clear", { method: "POST", headers: authHeaders() });
        allRows = []; render(); refreshFromServer();
    }
    function bind() {
        $("btnToggle").onclick = async function () {
            const d = await api("/api/sniff/status", {}, 8000);
            await api("/api/sniff/enable", { method: "POST", headers: Object.assign({ "Content-Type": "application/json" }, authHeaders()), body: JSON.stringify({ enabled: !d.enabled }) });
            refreshStatus();
        };
        // 清空二次确认：首次点击仅进入待确认态（3 秒内再次点击才真正清空），避免误触丢数据
        $("btnClear").onclick = async function () {
            const b = $("btnClear");
            if (!clearArmed) {
                clearArmed = true;
                b.classList.add("danger");
                b.textContent = tr("再点一次确认清空");
                if (clearArmTimer) clearTimeout(clearArmTimer);
                clearArmTimer = setTimeout(disarmClear, 3000);
                return;
            }
            disarmClear();
            await doClear();
        };
        $("btnExport").onclick = exportCsv;
        if ($("btnExportHar")) $("btnExportHar").onclick = exportHar;
        if ($("btnCopyDetail")) $("btnCopyDetail").onclick = copyDetail;
        if ($("btnDownloadDetail")) $("btnDownloadDetail").onclick = downloadDetail;
        // 筛选即时生效（本地 render），后台再刷新一次服务端统计与数据。
        $("btnApply").onclick = function () { render(); refreshFromServer(); };
        $("btnReset").onclick = function () {
            $("fInst").value = ""; $("fTab").value = ""; $("fType").value = "";
            $("fStatus").value = ""; $("fMethod").value = ""; $("fKw").value = ""; $("fHidden").checked = false;
            render(); refreshFromServer();
        };
        $("fKw").addEventListener("keydown", function (e) { if (e.key === "Enter") { render(); refreshFromServer(); } });
        $("btnFilter").onclick = function () {
            const box = $("filterBox");
            const show = box.style.display === "none";
            box.style.display = show ? "block" : "none";
            if (show) fillFilterInputs();
        };
        $("btnCloseFilter").onclick = function () { $("filterBox").style.display = "none"; };
        $("btnSaveFilter").onclick = saveFilters;
        $("btnLoadMore").onclick = function () { limit += 200; refreshFromServer(); };
        $("btnDetailClose").onclick = closeDetail;
        document.querySelectorAll(".detail-tabs button").forEach(function (b) {
            b.onclick = function () {
                document.querySelectorAll(".detail-tabs button").forEach(function (x) { x.classList.remove("on"); });
                b.classList.add("on"); detailTab = b.getAttribute("data-tab");
                const r = allRows.find(function (x) { return x.seq === selectedSeq; });
                if (r) renderDetail(r);
            };
        });
        $("btnLocate").onclick = function () {
            const r = allRows.find(function (x) { return x.seq === selectedSeq; });
            if (!r || !r.tid) { alert(tr("请先选中一条请求")); return; }
            let url = "/devtools?sid=" + encodeURIComponent(r.sid) + "&tid=" + encodeURIComponent(r.tid);
            url = keyQuery(url);
            window.open(url, "_blank", "noopener");
        };
        $("btnBack").onclick = function () { location.href = keyQuery("/"); };
    }

    // 暴露给内联 onclick
    window.__sniff = { select: select };

    // ---------- 启动 ----------
    bind();
    refreshStatus();
    connect();
    setInterval(refreshStatus, 10000);
    document.addEventListener("visibilitychange", function () { if (document.visibilityState !== "hidden") refreshStatus(); });
})();
