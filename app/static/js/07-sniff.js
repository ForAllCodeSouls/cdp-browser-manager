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
    // 统一反馈：Toast（ok / warn / error 分色）与确认弹窗走共享层，不再用原生 alert / confirm。
    function toast(msg, type) { if (SHARED && SHARED.toast) SHARED.toast(msg, type); }
    function errT(e) { return SHARED.errText(e); }
    function askBox(opts) {
        // 共享层一定先于本脚本加载；极端情况下也不回退原生 confirm（风格不统一且被回归测试禁止）。
        if (SHARED && SHARED.ask) return SHARED.ask(opts);
        return Promise.resolve(false);
    }
    let kwTimer = null;       // 关键字输入防抖句柄
    let errToastAt = 0;       // 列表刷新失败 Toast 限频时间戳
    let redactBusy = false;   // 脱敏开关保存中：防连点导致请求乱序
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
    let retryDelay = 1000;      // 指数退避（R29）：1s 起，翻倍至 30s 封顶，带随机抖动
    const RETRY_MAX = 30000;
    let retriedStreak = 0;      // 连续失败次数；连接成功后归零
    const RETRY_STREAK_MAX = 10; // 连续失败达到上限后暂停自动重连，改为手动点「开始采集」
    let limit = 200;
    let hiddenSeqs = new Set(); // 实时推送中已计入「已隐藏」计数的 seq（避免重复计数）
    let detailText = "";      // 当前详情面板文本（复制/下载用）
    let renderScheduled = false; // WS 突发帧合并：16ms 内的多条 row/row_update 只渲染一次
    // 第九轮：标签/备注、服务端分页、对比基准、WS 帧、慢请求阈值与快照模式
    let tagMap = {};
    let page = 1, pageSize = 200, serverMatched = 0, serverTotal = 0, pageBusy = false;
    let compareSeq = null;
    let wsFrames = [], wsTotal = 0;
    let slowMs = 1000;
    let snapMode = null;            // {id, name} 正在离线查看快照时忽略实时流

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
        ws.onopen = function () {
            retryDelay = 1000;   // 连接稳定后重置退避与失败计数
            retriedStreak = 0;
        };
        ws.onmessage = function (ev) {
            let m; try { m = JSON.parse(ev.data); } catch (e) { return; }
            // 服务端可能发送 null 或非对象帧，直接读 m.type 会抛 TypeError 中断消息处理。
            if (m === null || typeof m !== "object") return;
            if (m.type === "snapshot") {
                // 离线查看快照期间不被实时快照（如断线重连后的全量快照）覆盖
                if (snapMode) return;
                lastSnapshot = m.data || {};
                filters = lastSnapshot.filters || filters;
                applySnapshot(lastSnapshot);
            } else if (m.type === "row") {
                onRow(m.data);
            } else if (m.type === "row_update") {
                onRowUpdate(m.data);
            } else if (m.type === "ws_frame") {
                if ($("wsBox") && $("wsBox").style.display !== "none" && wsFrames.length < 500) {
                    wsFrames.unshift(m.data); wsTotal += 1; renderWsFrames();
                }
            } else if (m.type === "cleared") {
                if (snapMode) return;  // 离线快照不因实时缓冲被清空而消失
                allRows = []; hiddenSeqs.clear(); render();
            } else if (m.type === "filters") {
                filters = (m.data && m.data.filters) || filters;
                if (!snapMode) refreshFromServer();
            }
        };
        ws.onclose = function () { scheduleReconnect(); };
        ws.onerror = function () { try { ws.close(); } catch (e) {} };
    }
    function scheduleReconnect() {
        if (retryTimer) return;
        // 指数退避 + 随机抖动：服务重启时多页同时断线，固定 2s 会形成重连风暴；
        // 连续失败达到上限后暂停自动重连，用户点「开始采集」手动恢复。
        retriedStreak += 1;
        if (retriedStreak > RETRY_STREAK_MAX) {
            setEngine(false, tr("重连失败次数过多，已暂停自动重连；手动切换采集开关可恢复"));
            return;
        }
        const jitter = Math.floor(Math.random() * 500);
        retryTimer = setTimeout(function () {
            retryTimer = null;
            retryDelay = Math.min(RETRY_MAX, retryDelay * 2);
            connect();
        }, retryDelay + jitter);
    }

    function applySnapshot(snap) {
        allRows = Array.isArray(snap.rows) ? snap.rows.slice(0, limit + 400) : [];
        hiddenSeqs.clear(); // 快照行已由服务端按规则过滤，实时计数基线重置
        statsNow = { total: snap.total || 0, filtered: snap.filtered || 0, matched: snap.matched || 0 };
        buildFilterOptions();
        render();
        renderStats();
    }
    function upsertRow(row) {
        if (!row || snapMode) return;
        const i = allRows.findIndex(function (r) { return r.seq === row.seq; });
        if (i < 0 && page > 1) { statsNow.total += 1; return; }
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
            origin: $("fOrigin") ? $("fOrigin").value : "",
            tag: $("fTag") ? $("fTag").value.trim() : "",
            include_hidden: $("fHidden").checked ? 1 : 0,
            limit: pageSize, offset: (page - 1) * pageSize,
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
        if (p.origin && (row.origin || "page") !== p.origin) return false;
        if (p.tag) {
            const t = tagMap[String(row.seq)] || {};
            const hay = ((t.tag || "") + " " + (t.note || "") + (t.star ? " ★" : "")).toLowerCase();
            if (hay.indexOf(p.tag.toLowerCase()) < 0) return false;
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
    // P1-2：状态色块附文字标签（色盲友好，深浅主题一致）
    function statusLabel(st, failed) {
        if (!st) return failed ? tr("失败") : "";
        const n = Number(st);
        if (n >= 500) return tr("服务错");
        if (n >= 400) return tr("请求错");
        if (n >= 300) return tr("跳转");
        if (n >= 200) return tr("成功");
        return "";
    }

    // P1-2：当前生效的筛选条件 chip 条 + 一键重置
    function activeFilterChips() {
        const p = clientParams();
        const out = [];
        function add(key, label, val, clearable) {
            out.push({ key: key, label: label, val: val, clearable: clearable !== false });
        }
        if (p.inst) add("inst", tr("浏览器"), p.inst);
        if (p.tid) {
            const opt = $("fTab").selectedOptions && $("fTab").selectedOptions[0];
            add("tid", tr("页面"), opt ? opt.textContent : p.tid);
        }
        if (p.type) add("type", tr("类型"), p.type);
        if (p.status) add("status", tr("状态"), p.status);
        if (p.method) add("method", tr("方法"), p.method);
        if (p.q) add("q", tr("关键字"), p.q);
        if (p.include_hidden) add("include_hidden", tr("显示已隐藏"), "");
        const fr = (filters.hide_types || []).length + (filters.hide_status || []).length +
                   (filters.hide_keywords || []).length + (filters.only_keywords || []).length +
                   (filters.hide_regex ? 1 : 0);
        if (fr) add("filters", tr("过滤规则"), String(fr), false);
        if (filters.redact_headers === false) add("redact", tr("未脱敏"), "", false);
        return out;
    }
    function renderActiveFilters() {
        const box = $("activeFilters");
        if (!box) return;
        const chips = activeFilterChips();
        if (!chips.length) { box.innerHTML = ""; return; }
        box.innerHTML = '<span class="af-title">' + esc(tr("筛选条件")) + '</span>' +
            chips.map(function (c) {
                const txt = esc(c.label) + (c.val ? ": " + esc(c.val) : "");
                const btn = c.clearable
                    ? '<button type="button" data-cf="' + esc(c.key) + '" aria-label="' + esc(tr("移除")) + '">×</button>'
                    : "";
                return '<span class="fchip' + (c.clearable ? "" : " ro") + '"' +
                       (c.key === "filters" || c.key === "redact" ? ' data-open-filters="1"' : "") + '>' +
                       txt + btn + "</span>";
            }).join("") +
            '<button class="reset" id="btnClearFilters" type="button">' + esc(tr("一键重置")) + "</button>";
    }

    // P1-2：列表密度（紧凑 / 舒适），偏好持久化到 localStorage
    function applyDensity() {
        let mode = "comfort";
        try { mode = localStorage.getItem(window.CDMP_CONST.STORAGE.sniffDensity) || "comfort"; } catch (e) {}
        if (mode !== "compact") mode = "comfort";
        document.body.classList.toggle("density-compact", mode === "compact");
        document.body.classList.toggle("density-comfort", mode === "comfort");
        const b = $("btnDensity");
        if (b) {
            b.textContent = tr(mode === "compact" ? "紧凑" : "舒适");
            b.setAttribute("aria-pressed", mode === "compact" ? "true" : "false");
        }
    }

    function render() {
        const p = clientParams();
        const shown = allRows.filter(function (r) { return filterLocal(r, p); });
        const tbody = $("reqBody");
        const rowHtml = function (r) {
            // seq 必须是有限数字才拼进属性与内联 onclick，杜绝脏数据注入 HTML/脚本。
            const seqOk = sniffNum(r && r.seq, null);
            if (seqOk === null) return "";
            const seq = String(seqOk);
            const st = r.status || (r.failed ? "×" : "…");
            const sc = st >= 500 ? "st-5" : st >= 400 ? "st-4" : st >= 300 ? "st-3" : st >= 200 ? "st-2" : "";
            const sz = r.size ? fmtSize(r.size) : "—";
            const dur = r.duration_ms ? r.duration_ms + "ms" : "—";
            const tg = tagMap[String(r.seq)] || {};
            const origin = r.origin && r.origin !== "page"
                ? '<span class="src-badge" title="' + esc(r.frame_url || r.origin) + '">' + esc(r.origin) + "</span>" : "";
            return '<tr data-seq="' + seq + '" class="' + (seqOk === selectedSeq ? "sel" : "") + '" onclick="window.__sniff.select(' + seq + ')">' +
                '<td class="t" title="' + esc(new Date(r.ts).toLocaleTimeString()) + '">' + esc(hhmmss(r.ts)) + "</td>" +
                '<td class="ins" title="' + esc(r.inst) + '">' + esc(r.inst || "—") + "</td>" +
                '<td class="tabx" title="' + esc(r.tab_title || r.tab_url) + '">' + esc(r.tab_title || (r.tab_url || "").slice(0, 30)) + "</td>" +
                '<td class="m">' + esc(r.method) + "</td>" +
                '<td title="' + esc(r.url) + '">' + origin +
                (tg.star ? '<span class="tag-star" title="已加星标">★</span>' : "") +
                (tg.tag ? '<span class="tag-badge" title="' + esc(tg.tag) + '">' + esc(tg.tag) + "</span>" : "") +
                esc(r.url) + "</td>" +
                '<td class="s ' + sc + '" title="' + esc(st + " " + statusLabel(st, r.failed)) + '">' +
                esc(st) + (statusLabel(st, r.failed) ? '<span class="st-label">' + esc(statusLabel(st, r.failed)) + "</span>" : "") + "</td>" +
                '<td class="ty ' + (r.type === "image" ? "ty-img" : "") + '">' + esc(r.type) + "</td>" +
                '<td class="sz">' + esc(sz) + "</td>" +
                '<td class="dur">' + esc(dur) + "</td>" +
                "</tr>";
        };
        // 第九轮：大于 160 行且滚动容器有高度时启用窗口化渲染（只画可视区 ± 8 行），避免大列表卡顿
        const scroller = $("listWrap");
        const totalRows = shown.length;
        if (totalRows > 160 && scroller && scroller.clientHeight > 0 && !window.__sniffNoVirtual) {
            const rowH = 29;
            const viewH = scroller.clientHeight;
            const stTop = scroller.scrollTop;
            const start = Math.max(0, Math.floor(stTop / rowH) - 8);
            const end = Math.min(totalRows, Math.ceil((stTop + viewH) / rowH) + 8);
            const padTop = start * rowH;
            const padBot = Math.max(0, (totalRows - end) * rowH);
            tbody.innerHTML =
                (padTop ? '<tr class="vpad"><td colspan="9" style="height:' + padTop + 'px;padding:0;border:0"></td></tr>' : "") +
                shown.slice(start, end).map(rowHtml).join("") +
                (padBot ? '<tr class="vpad"><td colspan="9" style="height:' + padBot + 'px;padding:0;border:0"></td></tr>' : "");
        } else {
            tbody.innerHTML = shown.map(rowHtml).join("");
        }
        $("empty").style.display = shown.length ? "none" : "block";
        $("rowInfo").textContent = shown.length + " / " + (serverMatched || allRows.length) +
            (snapMode ? " · 快照 " + snapMode.name : "");
        renderStats();
        renderActiveFilters();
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
        n = Number(n) || 0;
        if (n < 1024) return n + "B";
        if (n < 1048576) return Math.round(n / 1024) + "KB";
        if (n < 1073741824) return (n / 1048576).toFixed(1) + "MB";
        return (n / 1073741824).toFixed(2) + "GB";
    }
    // 本地时间友好展示：YYYY-MM-DD HH:mm:ss（取证包 created_iso 是 UTC，必须转本地）
    function fmtClock(ms) {
        const d = new Date(ms);
        if (isNaN(d.getTime())) return "—";
        const p = (n) => (n < 10 ? "0" : "") + n;
        return d.getFullYear() + "-" + p(d.getMonth() + 1) + "-" + p(d.getDate()) + " " +
            p(d.getHours()) + ":" + p(d.getMinutes()) + ":" + p(d.getSeconds());
    }
    // 相对时间（悬停提示用）：刚刚 / N 分钟前 / N 小时前 / N 天前
    function fmtAgo(ms) {
        const d = new Date(ms).getTime();
        if (!d) return "";
        const diff = Date.now() - d;
        if (diff < 0) return "刚刚";
        if (diff < 60000) return Math.max(1, Math.round(diff / 1000)) + " 秒前";
        if (diff < 3600000) return Math.floor(diff / 60000) + " 分钟前";
        if (diff < 86400000) return Math.floor(diff / 3600000) + " 小时前";
        return Math.floor(diff / 86400000) + " 天前";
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
        syncTagEditor();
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
            if (r.origin && r.origin !== "page") lines.push([tr("来源"), r.origin + (r.frame_url ? " · " + r.frame_url : "")]);
            if (r.post_data) lines.push([tr("请求体"), r.post_data.length > 300 ? r.post_data.slice(0, 300) + "…" : r.post_data]);
            const tg = tagMap[String(r.seq)] || {};
            if (tg.tag || tg.note || tg.star) lines.push([tr("标签"), (tg.star ? "★ " : "") + (tg.tag || "") + (tg.note ? " · " + tg.note : "")]);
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
        } else if (detailTab === "timeline") {
            setDetail(timelineText(r));
        }
    }
    // 耗时瀑布（文本条形）：DNS / 连接 / TLS / 发送 / 等待(TTFB) / 接收
    function timelineText(r) {
        const t = (r.timings && typeof r.timings === "object") ? r.timings : {};
        const total = Number(t.total || r.duration_ms || 0);
        const phases = [
            ["DNS", t.dns], ["连接", t.connect], ["TLS", t.ssl],
            ["发送", t.send], ["等待(TTFB)", t.wait], ["接收", t.receive],
        ];
        const lines = ["耗时瀑布（毫秒）", "总耗时: " + (total ? total + " ms" : "—") + (r.from_cache ? " · 来自缓存" : ""), ""];
        if (!total && !Object.keys(t).length) {
            lines.push("（该请求尚未返回分阶段计时，暂只有总耗时；响应完成后自动补齐）");
        } else {
            phases.forEach(function (ph) {
                const v = Math.max(0, Number(ph[1]) || 0);
                const pct = total > 0 ? Math.min(100, Math.round(v * 100 / total)) : 0;
                const fill = total > 0 ? Math.round(v / total * 24) : 0;
                lines.push(ph[0].padEnd(10, " ") + " " + String(v).padStart(8, " ") + " ms  " +
                    "█".repeat(fill) + "░".repeat(Math.max(0, 24 - fill)) + "  " + pct + "%");
            });
            if (t.ttfb) lines.push("\n首字节(TTFB): " + t.ttfb + " ms");
        }
        if (r.origin && r.origin !== "page") lines.push("来源: " + r.origin + (r.frame_url ? " · " + r.frame_url : ""));
        return lines.join("\n");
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
    // 过滤规则写入串行队列：整表保存与脱敏开关即时保存共用，防止两者并发提交整份
    // 配置、后到者用旧表单/旧内存值把对方刚写入的字段覆盖掉。
    let filterWriteChain = Promise.resolve();
    function queueFilterWrite(task) {
        const run = filterWriteChain.then(task, task);
        filterWriteChain = run.then(function () {}, function () {});
        return run;
    }
    async function saveFilters() {
        const btn = $("btnSaveFilter");
        if (btn && btn.disabled) return;
        const old = btn ? btn.textContent : "";
        if (btn) { btn.disabled = true; btn.textContent = tr("保存中…"); }
        try {
            // 与脱敏开关的即时保存串行执行，表单在真正写入时才读取，避免两边各提交整份配置互相覆盖。
            await queueFilterWrite(async function () {
                const f = {
                    hide_types: Array.prototype.slice.call(document.querySelectorAll(".ht:checked")).map(function (x) { return x.value; }),
                    hide_status: parseList($("hideStatus").value),
                    hide_keywords: parseList($("hideKw").value),
                    hide_regex: $("hideRegex").value.trim(),
                    only_keywords: parseList($("onlyKw").value),
                    redact_headers: $("fRedact") ? !!$("fRedact").checked : true,
                };
                const d = await api("/api/sniff/filters", { method: "POST", headers: Object.assign({ "Content-Type": "application/json" }, authHeaders()), body: JSON.stringify({ filters: f }) });
                if (d && d.filters) { filters = d.filters; fillFilterInputs(); }
                else { filters = Object.assign({}, filters, f); }
                await refreshFromServer();
                $("filterBox").style.display = "none";
                toast(tr("过滤规则已保存"), "ok");
            });
        } catch (e) {
            toast(tr("保存过滤规则失败: ") + errT(e), "error");
        } finally {
            if (btn) { btn.disabled = false; btn.textContent = old; }
        }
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
    let refreshSeq = 0;   // 查询代次：后发先至的旧响应不得覆盖新结果
    async function refreshFromServer() {
        const mySeq = ++refreshSeq;
        snapMode = null; // 主动刷新退出快照离线模式
        const p = clientParams();
        const qs = new URLSearchParams();
        Object.keys(p).forEach(function (k) { if (p[k] !== "" && p[k] != null) qs.set(k, p[k]); });
        try {
            const d = await api("/api/sniff/rows?" + qs.toString(), {}, 15000);
            if (mySeq !== refreshSeq) return;  // 期间又发起了更新的查询，丢弃这次旧响应
            lastSnapshot = d;
            allRows = Array.isArray(d.rows) ? d.rows.slice(0, limit + 400) : [];
            hiddenSeqs.clear(); // 以服务端数据为新基线，实时计数重新累积
            statsNow = { total: d.total || 0, filtered: d.filtered || 0, matched: d.matched || 0 };
            serverMatched = d.matched || 0;
            serverTotal = d.total || 0;
            buildFilterOptions(); render(); renderStats(); renderPager();
        } catch (e) {
            if (mySeq !== refreshSeq) return;
            // 静默失败会让用户误以为筛选没生效：限频提示（5 秒内只弹一次），不打断重试
            const now = Date.now();
            if (now - errToastAt > 5000) {
                errToastAt = now;
                toast(tr("刷新列表失败: ") + errT(e), "error");
            }
        }
    }

    // 脱敏开关即时生效：此前改动复选框要等「过滤规则 → 保存」才写入，用户以为没反应。
    // 立即保存 redact_headers（保留其它规则不变），失败回滚勾选状态并提示。
    async function onRedactChange() {
        const cb = $("fRedact");
        if (!cb || redactBusy) return;
        const want = !!cb.checked;
        redactBusy = true; cb.disabled = true;
        try {
            // 排队执行；真正发请求时才取当前 filters，避免拿着旧快照把刚保存的规则覆盖回去。
            await queueFilterWrite(async function () {
                const next = Object.assign({}, filters, { redact_headers: want });
                const d = await api("/api/sniff/filters", {
                    method: "POST",
                    headers: Object.assign({ "Content-Type": "application/json" }, authHeaders()),
                    body: JSON.stringify({ filters: next }),
                });
                filters = Object.assign({}, next, (d && d.filters) || {});
                cb.checked = filters.redact_headers !== false;
                await refreshFromServer();
                if (filters.redact_headers !== false) toast(tr("已开启敏感头脱敏"), "ok");
                else toast(tr("已关闭脱敏：界面将显示原始 Cookie / Authorization，截图与分享前请留意"), "warn");
            });
        } catch (e) {
            cb.checked = !want; // 回滚到实际生效的旧值
            toast(tr("保存脱敏设置失败: ") + errT(e), "error");
        } finally {
            redactBusy = false; cb.disabled = false;
        }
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
        const btn = $("btnExportHar");
        if (btn && btn.disabled) return;
        // HAR 1.2：复用当前筛选条件（与服务端 /api/sniff/har 同参），由后端统一脱敏后返回 JSON
        const p = clientParams();
        const qs = new URLSearchParams();
        Object.keys(p).forEach(function (k) { if (p[k] !== "" && p[k] != null) qs.set(k, p[k]); });
        // P1-4 第二阶段：勾选「含响应体」时请求内联请求体/响应体（服务端受限流与预算约束）
        const withBodies = !!($("harBodies") && $("harBodies").checked);
        if (withBodies) qs.set("bodies", "1");
        const old = btn ? btn.textContent : "";
        if (btn) { btn.disabled = true; btn.textContent = tr("导出中…"); }
        try {
            const har = await api("/api/sniff/har?" + qs.toString(), {}, withBodies ? 60000 : 30000);
            downloadText("sniff-" + Date.now() + ".har", JSON.stringify(har, null, 2), "application/json");
            toast(withBodies ? tr("HAR 已导出（含响应体）") : tr("HAR 已导出"), "ok");
        } catch (e) {
            toast(tr("导出 HAR 失败: ") + errT(e), "error");
        } finally {
            if (btn) { btn.disabled = false; btn.textContent = old; }
        }
    }
    // CSV 单元格：防公式注入（= + - @ 制表符/回车开头会被表格软件当公式执行）
    // 先加前导单引号使其按纯文本处理，再按 RFC 4180 双引号转义。
    function csvCell(v) {
        let s = String(v == null ? "" : v);
        if (/^[=+\-@\t\r]/.test(s)) s = "'" + s;
        return '"' + s.replace(/"/g, '""') + '"';
    }
    function exportCsv() {
        const p = clientParams();
        const shown = allRows.filter(function (r) { return filterLocal(r, p); });
        const cols = ["ts", "inst", "tab_title", "method", "url", "status", "type", "mime", "size", "duration_ms", "sid", "tid"];
        const head = cols.join(",");
        const lines = shown.map(function (r) {
            return cols.map(function (c) {
                let v = r[c]; if (c === "ts") v = new Date(r.ts).toISOString();
                return csvCell(v);
            }).join(",");
        });
        const blob = new Blob(["\ufeff" + head + "\n" + lines.join("\n")], { type: "text/csv;charset=utf-8" });
        const a = document.createElement("a");
        a.href = URL.createObjectURL(blob);
        a.download = "sniff-" + Date.now() + ".csv";
        a.click();
        setTimeout(function () { URL.revokeObjectURL(a.href); }, 1000);
    }

    // ---------- P1-3 会话取证包 ----------
    function openForensics() {
        const box = $("forensicsBox");
        if (!box) return;
        const show = box.style.display === "none";
        box.style.display = show ? "block" : "none";
        if (show) {
            renderForensics();
            try { $("btnCloseForensics").focus(); } catch (e) {}
        } else {
            try { $("btnForensics").focus(); } catch (e) {}
        }
    }
    function closeForensics() {
        const box = $("forensicsBox");
        if (!box || box.style.display === "none") return;
        box.style.display = "none";
        try { $("btnForensics").focus(); } catch (e) {}
    }
    let forensicsRequestId = 0;
    let analyzeRequestId = 0;
    function sniffNum(value, fallback = 0) {
        if (typeof value !== "number" &&
            (typeof value !== "string" || value.trim() === "")) return fallback;
        const n = Number(value);
        return Number.isFinite(n) ? n : fallback;
    }
    function sniffSeqAttr(name, value) {
        const seq = sniffNum(value, null);
        return seq === null ? "" : " " + name + '="' + seq + '"';
    }
    async function renderForensics() {
        const requestId = ++forensicsRequestId;
        const list = $("forensicsList");
        if (!list) return;
        list.innerHTML = '<div class="fm-empty">' + esc(tr("加载中…")) + "</div>";
        try {
            const d = await api("/api/forensics", {}, 8000);
            if (requestId !== forensicsRequestId) return;
            const packs = (d && d.packs) || [];
            if (!packs.length) {
                list.innerHTML = '<div class="fm-empty">' + esc(tr("暂无取证包：定时任务失败会自动保留，也可以点上方「采集当前筛选」手动生成")) + "</div>";
                return;
            }
            list.innerHTML = packs.map(function (pk) {
                const c = pk.counts || {};
                const badge = pk.level === "sample" ? tr("成功采样") : tr("失败全量");
                // created_iso 是 UTC，unix 毫秒用于转本地时间与相对时间，避免直接截字符串显示错时区
                const ms = pk.created || (pk.created_iso ? Date.parse(pk.created_iso) : 0);
                const clock = ms ? fmtClock(ms) : (pk.created_iso || "—");
                const ago = ms ? fmtAgo(ms) : "";
                const meta = '<span title="' + esc(ago) + '">' + esc(clock) + "</span>" +
                    " · " + sniffNum(c.requests) + " " + esc(tr("请求")) +
                    " · " + esc(fmtSize(sniffNum(pk.bytes)));
                const sub = [pk.reason, pk.title, pk.error].filter(Boolean).map(esc).join(" · ");
                return '<div class="fm-item"><div class="fm-line">' +
                    '<span class="fm-badge ' + (pk.level === "sample" ? "sample" : "incident") + '">' + esc(badge) + "</span>" +
                    "<b>" + esc(pk.title || pk.reason || pk.id) + "</b>" +
                    '<span class="fm-meta">' + meta + "</span></div>" +
                    (sub ? '<div class="fm-sub" title="' + sub + '">' + sub + "</div>" : "") +
                    '<div class="fm-ops"><button type="button" data-f-download="' + esc(pk.id) + '">' + esc(tr("下载")) + "</button>" +
                    '<button type="button" class="danger" data-f-delete="' + esc(pk.id) + '">' + esc(tr("删除")) + "</button></div></div>";
            }).join("");
        } catch (e) {
            if (requestId !== forensicsRequestId) return;
            list.innerHTML = '<div class="fm-empty">' + esc(tr("加载失败: ") + errT(e)) + "</div>";
        }
    }
    async function collectForensics() {
        const btn = $("btnForensicsCollect");
        if (btn && btn.disabled) return;
        const old = btn ? btn.textContent : "";
        if (btn) { btn.disabled = true; btn.textContent = tr("采集中…"); }
        try {
            const p = clientParams();
            const shown = allRows.filter(function (r) { return filterLocal(r, p); });
            const sids = Array.from(new Set(shown.map(function (r) { return r.sid; }).filter(Boolean)));
            const tids = p.tid ? [p.tid] : Array.from(new Set(shown.map(function (r) { return r.tid; }).filter(Boolean)));
            await api("/api/forensics/collect", {
                method: "POST",
                headers: Object.assign({ "Content-Type": "application/json" }, authHeaders()),
                body: JSON.stringify({
                    level: "incident", reason: "manual",
                    title: "手动取证（" + (sids.length || "全部") + " 实例 / " + shown.length + " 请求）",
                    sids: sids, tids: tids,
                }),
            }, 30000);
            toast(tr("已采集当前筛选为取证包"), "ok");
            await renderForensics();
        } catch (e) {
            toast(tr("采集失败: ") + errT(e), "error");
        } finally {
            if (btn) { btn.disabled = false; btn.textContent = old; }
        }
    }
    async function forensicsAction(el) {
        const dl = el.getAttribute("data-f-download");
        if (dl) {
            if (el.disabled) return;
            const old = el.textContent;
            el.disabled = true; el.textContent = tr("下载中…");
            try {
                const pack = await api("/api/forensics/" + encodeURIComponent(dl), {}, 15000);
                downloadText(dl + ".json", JSON.stringify(pack, null, 2), "application/json");
                toast(tr("取证包已开始下载"), "ok");
            } catch (e) {
                toast(tr("下载失败: ") + errT(e), "error");
            } finally {
                el.disabled = false; el.textContent = old;
            }
            return;
        }
        const del = el.getAttribute("data-f-delete");
        if (del) {
            if (el.disabled) return;
            // 高危删除二次确认：弹窗风格与全站一致，默认焦点在取消键，回车不会误删
            const yes = await askBox({
                title: tr("删除取证包"),
                message: tr("删除后无法恢复，包内抓包记录、审计与调用信息会一起清除。"),
                okText: tr("删除"), cancelText: tr("取消"), danger: true,
            });
            if (!yes) return;
            el.disabled = true;
            try {
                await api("/api/forensics/" + encodeURIComponent(del), {
                    method: "DELETE", headers: authHeaders(),
                }, 10000);
                toast(tr("取证包已删除"), "ok");
                await renderForensics();
            } catch (e) {
                el.disabled = false;
                toast(tr("删除失败: ") + errT(e), "error");
            }
        }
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
        const b = $("btnClear");
        if (b && b.disabled) return;
        if (b) b.disabled = true;
        try {
            await api("/api/sniff/clear", { method: "POST", headers: authHeaders() });
            allRows = []; hiddenSeqs.clear(); render();
            if (b) b.textContent = tr("清空中…");
            await refreshFromServer();
            toast(tr("已清空抓包记录"), "ok");
        } catch (e) {
            toast(tr("清空失败: ") + errT(e), "error");
        } finally {
            if (b) { b.disabled = false; b.textContent = tr("清空"); }
        }
    }
    // ---------- 第九轮：标签 / 重放 / 对比 / 快照 / WS 帧 / 分析 / 分页 ----------
    async function loadTags() {
        try {
            const d = await api("/api/sniff/tags", {}, 8000);
            tagMap = (d && d.items) || {};
            render();
            syncTagEditor();
        } catch (e) { /* 标签加载失败不阻断抓包主流程 */ }
    }
    function syncTagEditor() {
        if (!$("tagInput")) return;
        const r = allRows.find(function (x) { return x.seq === selectedSeq; });
        if (!r) { $("tagInput").value = ""; $("noteInput").value = ""; $("tagStar").checked = false; return; }
        const t = tagMap[String(r.seq)] || {};
        $("tagInput").value = t.tag || "";
        $("noteInput").value = t.note || "";
        $("tagStar").checked = !!t.star;
    }
    async function saveTagForSelected() {
        if (!selectedSeq) { toast(tr("请先选中一条请求"), "warn"); return; }
        const payload = { seq: selectedSeq, tag: $("tagInput").value.trim(), note: $("noteInput").value.trim(),
            star: !!($("tagStar") && $("tagStar").checked) };
        try {
            const d = await api("/api/sniff/tags", { method: "POST",
                headers: Object.assign({ "Content-Type": "application/json" }, authHeaders()),
                body: JSON.stringify(payload) }, 8000);
            if (d && d.item) tagMap[String(selectedSeq)] = d.item;
            else delete tagMap[String(selectedSeq)];
            toast(tr("标签已保存"), "ok");
            render();
            if (detailTab === "overview") { const r = allRows.find(function (x) { return x.seq === selectedSeq; }); if (r) renderDetail(r); }
        } catch (e) { toast(tr("保存标签失败: ") + errT(e), "error"); }
    }
    async function replaySelected() {
        if (!selectedSeq) { toast(tr("请先选中一条请求"), "warn"); return; }
        // 离线快照里的请求是历史数据，服务端实时缓冲里可能已不存在同 seq 的记录：
        // 重放会打到别的请求上，因此快照模式下禁用重放并明确提示。
        if (snapMode) { toast(tr("当前为离线快照，不能重放请求；请先点筛选刷新回到实时数据"), "warn"); return; }
        const b = $("btnReplay");
        if (b && b.disabled) return;
        if (b) b.disabled = true;
        setDetail(tr("正在重放请求，请稍候…"));
        try {
            const d = await api("/api/sniff/replay", { method: "POST",
                headers: Object.assign({ "Content-Type": "application/json" }, authHeaders()),
                body: JSON.stringify({ seq: selectedSeq }) }, 40000);
            const res = (d && d.result) || {};
            detailTab = "body";
            document.querySelectorAll(".detail-tabs button").forEach(function (x) {
                x.classList.toggle("on", x.getAttribute("data-tab") === "body");
            });
            if (!res.ok) {
                setDetail(tr("重放失败: ") + (res.error || tr("未知错误")));
                toast(tr("重放失败"), "error");
                return;
            }
            const head = tr("重放") + " " + d.method + " " + d.url + "\nHTTP " + res.status + " " + (res.statusText || "") +
                " · " + fmtSize(res.bytes || 0) + (res.truncated ? tr("（内容已截断）") : "") +
                " · " + (res.duration_ms || 0) + " ms\n\n";
            setDetail(head + prettyMaybe(res.text || ""));
            toast(tr("重放完成: HTTP ") + res.status, "ok");
        } catch (e) {
            setDetail(tr("重放失败: ") + errT(e));
            toast(tr("重放失败: ") + errT(e), "error");
        } finally { if (b) b.disabled = false; }
    }
    function updateCompareHint() {
        const b = $("btnCompare"), h = $("compareHint");
        if (b) b.textContent = compareSeq ? tr("与基准对比") : tr("设为对比基准");
        if (h) h.textContent = compareSeq ? tr("基准 #") + compareSeq : "";
    }
    function compareWithSelected() {
        if (!selectedSeq) { toast(tr("请先选中一条请求"), "warn"); return; }
        if (!compareSeq) {
            compareSeq = selectedSeq; updateCompareHint();
            toast(tr("已设为对比基准 #") + compareSeq + tr("，再选另一条请求点「与基准对比」"), "ok");
            return;
        }
        if (compareSeq === selectedSeq) {
            compareSeq = null; updateCompareHint();
            toast(tr("已取消对比基准"), "ok");
            return;
        }
        runCompare(compareSeq, selectedSeq);
    }
    async function runCompare(a, b) {
        try {
            const d = await api("/api/sniff/compare", { method: "POST",
                headers: Object.assign({ "Content-Type": "application/json" }, authHeaders()),
                body: JSON.stringify({ a_seq: a, b_seq: b, with_body: true }) }, 40000);
            renderCompare(d);
            if ($("compareBox")) $("compareBox").style.display = "flex";
        } catch (e) { toast(tr("对比失败: ") + errT(e), "error"); }
    }
    function renderCompare(d) {
        const body = $("compareBody");
        if (!body) return;
        const tag = d.same ? '<span class="fm-badge sample">' + esc(tr("完全一致")) + "</span>"
                           : '<span class="fm-badge incident">' + esc(tr("存在差异")) + "</span>";
        let html = '<div class="fm-line" style="margin-bottom:8px">' + tag +
            '<span class="fm-meta">' + esc(d.a_label || "") + "  ↔  " + esc(d.b_label || "") + "</span></div>";
        html += '<div class="cmp-grid">';
        html += '<div class="cmp-card"><h4>' + esc(tr("基础字段")) + '</h4>';
        (d.scalars || []).forEach(function (sc) {
            const color = sc.same ? "var(--muted)" : "var(--warn)";
            html += '<div style="font-size:11px;color:' + color + ';word-break:break-all">' + esc(sc.field) + ": " +
                esc(String(sc.a == null ? "—" : sc.a)) + (sc.same ? "" : "  →  " + esc(String(sc.b == null ? "—" : sc.b))) + "</div>";
        });
        html += "</div>";
        const h = d.headers || {};
        html += '<div class="cmp-card"><h4>' + esc(tr("请求头差异")) + '</h4>';
        if (h.same) html += '<div class="fm-empty" style="padding:8px">' + esc(tr("请求头一致")) + "</div>";
        (h.only_a || []).forEach(function (k) { html += '<div class="cmp-diff del">- ' + esc(k) + "</div>"; });
        (h.only_b || []).forEach(function (k) { html += '<div class="cmp-diff add">+ ' + esc(k) + "</div>"; });
        (h.changed || []).forEach(function (c) {
            html += '<div class="cmp-diff"><b>' + esc(c.name) + '</b><br><span class="del">- ' + esc(c.a) +
                '</span><br><span class="add">+ ' + esc(c.b) + "</span></div>";
        });
        html += "</div>";
        const bd = d.body || {};
        html += '<div class="cmp-card" style="grid-column:1/-1"><h4>' + esc(tr("正文差异")) + '</h4>';
        html += '<div class="fm-meta">A: ' + fmtSize(bd.a_len || 0) + " · " + esc(bd.a_source || "—") +
            " &nbsp; B: " + fmtSize(bd.b_len || 0) + " · " + esc(bd.b_source || "—") +
            (bd.same ? " · " + esc(tr("正文一致")) : "") + (bd.truncated ? " · " + esc(tr("已截断比较窗口")) : "") + "</div>";
        if ((bd.diff || []).length) {
            html += '<pre class="cmp-diff" style="margin:6px 0 0">' + bd.diff.map(function (l) {
                const cls = l[0] === "+" ? "add" : l[0] === "-" ? "del" : "";
                return '<span class="' + cls + '">' + esc(l) + "</span>";
            }).join("\n") + "</pre>";
        } else if (!bd.same) {
            html += '<div class="fm-empty" style="padding:8px">' + esc(tr("二进制或无法按行展示的差异")) + "</div>";
        }
        html += "</div></div>";
        body.innerHTML = html;
    }

    // ---- 快照 ----
    function openSnapBox() {
        if (!$("snapBox")) return;
        $("snapBox").style.display = "flex";
        loadSnapList();
    }
    function closeSnapBox() { if ($("snapBox")) $("snapBox").style.display = "none"; }
    async function loadSnapList() {
        const list = $("snapList");
        if (!list) return;
        list.innerHTML = '<div class="fm-empty">' + esc(tr("加载中…")) + "</div>";
        try {
            const d = await api("/api/sniff/snapshots", {}, 8000);
            const rows = d.snapshots || [];
            if (!rows.length) { list.innerHTML = '<div class="fm-empty">' + esc(tr("暂无快照；点右上角「保存当前筛选」创建")) + "</div>"; return; }
            list.innerHTML = rows.map(function (s) {
                const when = s.created_ts ? new Date(s.created_ts * 1000).toLocaleString() : "";
                return '<div class="fm-item"><div class="fm-line"><b>' + esc(s.name || s.id) + "</b>" +
                    '<span class="fm-meta">' + esc(when) + " · " + (s.count || 0) + " " + esc(tr("条")) +
                    " · " + fmtSize(s.bytes || 0) + "</span></div>" +
                    '<div class="fm-ops"><button type="button" data-snap-load="' + esc(s.id) + '">' + esc(tr("加载")) + "</button>" +
                    '<button type="button" data-snap-dl="' + esc(s.id) + '">' + esc(tr("下载")) + "</button>" +
                    '<button type="button" class="danger" data-snap-del="' + esc(s.id) + '">' + esc(tr("删除")) + "</button></div></div>";
            }).join("");
        } catch (e) { list.innerHTML = '<div class="fm-empty">' + esc(tr("加载失败: ") + errT(e)) + "</div>"; }
    }
    async function saveSnapshot() {
        const name = ($("snapName") && $("snapName").value.trim()) || (tr("快照 ") + new Date().toLocaleString());
        const p = clientParams();
        const q = {};
        ["tid", "type", "status", "method", "q", "origin", "include_hidden"].forEach(function (k) {
            if (p[k] !== "" && p[k] != null) q[k] = p[k];
        });
        const b = $("snapSave");
        if (b && b.disabled) return;
        if (b) b.disabled = true;
        try {
            const d = await api("/api/sniff/snapshots", { method: "POST",
                headers: Object.assign({ "Content-Type": "application/json" }, authHeaders()),
                body: JSON.stringify({ name: name, q: q }) }, 20000);
            if ($("snapName")) $("snapName").value = "";
            toast(tr("已保存快照：") + (d.count || 0) + " " + tr("条"), "ok");
            loadSnapList();
        } catch (e) { toast(tr("保存快照失败: ") + errT(e), "error"); }
        finally { if (b) b.disabled = false; }
    }
    async function loadSnapshotToView(snapId) {
        try {
            const d = await api("/api/sniff/snapshots/" + encodeURIComponent(snapId), {}, 15000);
            const rows = Array.isArray(d.rows) ? d.rows.slice() : [];
            rows.forEach(function (r) {
                if (r.tag || r.note || r.star) tagMap[String(r.seq)] = { tag: r.tag || "", note: r.note || "", star: !!r.star, updated: 0 };
            });
            refreshSeq += 1;  // 作废进行中的实时查询，避免其回包覆盖刚加载的快照
            snapMode = { id: d.id, name: d.name || d.id };
            allRows = rows;
            hiddenSeqs.clear();
            page = 1;
            serverMatched = rows.length;
            serverTotal = d.total || rows.length;
            statsNow = { total: d.total || rows.length, filtered: 0, matched: rows.length };
            buildFilterOptions(); render(); renderStats(); renderPager();
            closeSnapBox();
            toast(tr("已加载快照（实时流暂停显示，点筛选刷新回到实时）"), "ok");
        } catch (e) { toast(tr("加载快照失败: ") + errT(e), "error"); }
    }
    async function snapshotAction(el) {
        const loadId = el.getAttribute("data-snap-load");
        if (loadId) { loadSnapshotToView(loadId); return; }
        const dl = el.getAttribute("data-snap-dl");
        if (dl) {
            try {
                const d = await api("/api/sniff/snapshots/" + encodeURIComponent(dl), {}, 15000);
                downloadText((d.name || dl) + ".json", JSON.stringify(d, null, 2), "application/json");
            } catch (e) { toast(tr("下载快照失败: ") + errT(e), "error"); }
            return;
        }
        const del = el.getAttribute("data-snap-del");
        if (del) {
            const yes = await askBox({ title: tr("删除快照"), message: tr("删除后无法恢复，确定删除这个快照？"), okText: tr("删除"), danger: true });
            if (!yes) return;
            try {
                await api("/api/sniff/snapshots/" + encodeURIComponent(del), { method: "DELETE", headers: authHeaders() }, 10000);
                toast(tr("快照已删除"), "ok");
                if (snapMode && snapMode.id === del) snapMode = null;
                loadSnapList();
            } catch (e) { toast(tr("删除快照失败: ") + errT(e), "error"); }
        }
    }

    // ---- WS 帧详情 ----
    function openWsBox() {
        if (!$("wsBox")) return;
        $("wsBox").style.display = "flex";
        wsFrames = []; wsTotal = 0;
        loadWsFrames(false);
    }
    function closeWsBox() { if ($("wsBox")) $("wsBox").style.display = "none"; }
    async function loadWsFrames(more) {
        try {
            const qs = new URLSearchParams();
            if ($("wsDir") && $("wsDir").value) qs.set("dir", $("wsDir").value);
            if ($("wsKw") && $("wsKw").value.trim()) qs.set("q", $("wsKw").value.trim());
            qs.set("limit", "200");
            qs.set("offset", more ? String(wsFrames.length) : "0");
            const d = await api("/api/sniff/ws?" + qs.toString(), {}, 10000);
            const frames = d.frames || [];
            wsFrames = more ? wsFrames.concat(frames) : frames;
            wsTotal = d.matched != null ? d.matched : (d.total || frames.length);
            const st = d.stats || {};
            if ($("wsHint")) $("wsHint").textContent = tr("总帧 ") + (st.total || 0) + " · " + tr("发送 ") + (st.sent || 0) +
                " · " + tr("接收 ") + (st.recv || 0) + " · " + tr("连接 ") + (st.connections || 0) +
                " · " + tr("载荷超长会截断并自动脱敏敏感令牌");
            renderWsFrames();
        } catch (e) {
            if ($("wsList")) $("wsList").innerHTML = '<div class="fm-empty">' + esc(tr("加载失败: ") + errT(e)) + "</div>";
        }
    }
    function renderWsFrames() {
        const list = $("wsList");
        if (!list) return;
        if (!wsFrames.length) { list.innerHTML = '<div class="fm-empty">' + esc(tr("暂无 WebSocket 帧；有 WS 连接流量后自动出现")) + "</div>"; return; }
        let html = wsFrames.map(function (f) {
            const dir = f.dir === "sent" ? "sent" : "recv";
            const tm = new Date(f.ts);
            const ms = ("00" + sniffNum(tm.getMilliseconds())).slice(-3);
            return '<div class="ws-frame"' + sniffSeqAttr("data-ws-seq", f.seq) + '><div class="wf-head">' +
                '<span class="wf-dir ' + dir + '">' + (dir === "sent" ? "↑ " + esc(tr("发送")) : "↓ " + esc(tr("接收"))) + "</span>" +
                "<span>" + esc(tm.toLocaleTimeString()) + "." + ms + "</span>" +
                "<span>" + esc(tr("标签")) + " " + esc((f.tid || "").slice(0, 8)) + "</span>" +
                "<span>" + esc(fmtSize(sniffNum(f.len))) + "</span>" +
                (f.opcode ? "<span>op:" + esc(f.opcode) + "</span>" : "") +
                (f.truncated ? "<span>" + esc(tr("已截断")) + "</span>" : "") +
                (f.error ? '<span style="color:var(--danger)">' + esc(f.error) + "</span>" : "") +
                "</div><pre>" + esc(f.payload || (f.error ? "[" + f.error + "]" : "")) + "</pre></div>";
        }).join("");
        if (wsFrames.length < wsTotal) html += '<div style="text-align:center;padding:8px"><button type="button" data-ws-more="1">' + esc(tr("加载更多")) + "</button></div>";
        list.innerHTML = html;
    }
    async function clearWsFrames() {
        const yes = await askBox({ title: tr("清空 WS 帧"), message: tr("清空已缓冲的 WebSocket 帧（不影响正在进行的连接与其它抓包记录）。"), okText: tr("清空"), danger: true });
        if (!yes) return;
        try {
            const d = await api("/api/sniff/ws/clear", { method: "POST", headers: authHeaders() }, 10000);
            wsFrames = []; wsTotal = 0;
            toast(tr("已清空 ") + (d.cleared || 0) + " " + tr("帧"), "ok");
            renderWsFrames();
        } catch (e) { toast(tr("清空失败: ") + errT(e), "error"); }
    }

    // ---- 错误聚合与慢请求 ----
    function openAnalyze() {
        if (!$("analyzeBox")) return;
        $("analyzeBox").style.display = "flex";
        if ($("slowMsInput")) $("slowMsInput").value = slowMs;
        loadAnalyze();
    }
    function closeAnalyze() { if ($("analyzeBox")) $("analyzeBox").style.display = "none"; }
    async function loadAnalyze() {
        const requestId = ++analyzeRequestId;
        const box = $("analyzeBody");
        if (!box) return;
        box.innerHTML = '<div class="fm-empty">' + esc(tr("加载中…")) + "</div>";
        try {
            const [errD, slowD] = await Promise.all([
                api("/api/sniff/errors?limit=20", {}, 10000),
                api("/api/sniff/slow?ms=" + encodeURIComponent(String(slowMs)) + "&limit=10", {}, 10000),
            ]);
            if (requestId !== analyzeRequestId) return;
            const groups = (errD && errD.groups) || [];
            const slows = (slowD && slowD.rows) || [];
            const threshold = sniffNum(slowD && slowD.threshold_ms, sniffNum(slowMs));
            let html = '<div class="fm-card" style="border:0;box-shadow:none;background:none;padding:0;margin-bottom:10px">' +
                "<h4>" + esc(tr("错误聚合")) + ' <span class="fm-meta">' + esc(tr("共 ")) + sniffNum(errD && errD.total) + " " + esc(tr("条错误请求")) + "</span></h4>";
            if (!groups.length) html += '<div class="fm-empty" style="padding:12px">' + esc(tr("暂无错误请求（4xx/5xx 或失败）")) + "</div>";
            else {
                const max = groups.reduce(function (m, g) { return Math.max(m, sniffNum(g.count)); }, 1);
                groups.forEach(function (g) {
                    const count = sniffNum(g.count);
                    const w = Math.max(4, Math.round((count / max) * 120));
                    const seqAttr = sniffSeqAttr("data-an-seq", g.sample && g.sample.seq);
                    html += '<div class="an-row"><span class="an-bar" style="width:' + w + 'px"></span>' +
                        "<b>" + esc(g.label) + "</b><span>" + count + " " + esc(tr("次")) + "</span>" +
                        '<span class="fm-meta">' + esc(fmtSize(sniffNum(g.bytes))) + " · " +
                        esc(Object.keys(g.methods || {}).map(function (k) { return k + "×" + sniffNum(g.methods[k]); }).join(" ")) + "</span>" +
                        (g.sample ? '<span class="fm-meta" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:260px">' + esc(g.sample.url || "") + "</span>" : "") +
                        (seqAttr ? '<button type="button"' + seqAttr + ">" + esc(tr("查看")) + "</button>" : "") + "</div>";
                });
            }
            html += "</div>";
            html += '<div class="fm-card" style="border:0;box-shadow:none;background:none;padding:0">' +
                "<h4>" + esc(tr("慢请求 Top 10")) + ' <span class="fm-meta">' + esc(tr("阈值 ")) + threshold + " ms · " + esc(tr("共 ")) + sniffNum(slowD && slowD.total) + " " + esc(tr("条")) + "</span></h4>";
            if (!slows.length) html += '<div class="fm-empty" style="padding:12px">' + esc(tr("暂无超过阈值的慢请求")) + "</div>";
            else {
                const maxD = slows.reduce(function (m, r) { return Math.max(m, sniffNum(r.duration_ms)); }, 1);
                slows.forEach(function (r) {
                    const duration = sniffNum(r.duration_ms);
                    const w = Math.max(4, Math.round((duration / maxD) * 140));
                    const seqAttr = sniffSeqAttr("data-an-seq", r.seq);
                    html += '<div class="an-row"><span class="an-bar" style="width:' + w + 'px;background:var(--warn)"></span>' +
                        "<b>" + esc(r.method) + " " + esc(r.status || "…") + "</b><span>" + duration + " ms</span>" +
                        '<span class="fm-meta" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:300px">' + esc(r.url || "") + "</span>" +
                        (seqAttr ? '<button type="button"' + seqAttr + ">" + esc(tr("查看")) + "</button>" : "") + "</div>";
                });
            }
            html += "</div>";
            box.innerHTML = html;
        } catch (e) {
            if (requestId !== analyzeRequestId) return;
            box.innerHTML = '<div class="fm-empty">' + esc(tr("加载失败: ") + errT(e)) + "</div>";
        }
    }

    // ---- 服务端分页 ----
    function renderPager() {
        const total = serverMatched || 0;
        const pages = Math.max(1, Math.ceil(total / pageSize));
        if (page > pages) page = pages;
        if ($("pgInfo")) $("pgInfo").textContent = page + " / " + pages;
        if ($("pgPrev")) $("pgPrev").disabled = page <= 1;
        if ($("pgNext")) $("pgNext").disabled = page >= pages;
        if ($("pgJump")) {
            $("pgJump").max = pages;
            if (document.activeElement !== $("pgJump")) $("pgJump").value = page;
        }
    }
    async function goPage(target) {
        if (pageBusy) return;
        const total = serverMatched || 0;
        const pages = Math.max(1, Math.ceil(total / pageSize));
        target = Math.min(pages, Math.max(1, parseInt(target, 10) || 1));
        if (target === page) return;
        page = target;
        pageBusy = true;
        cancelKwTimerGlobal();
        try { await refreshFromServer(); } finally { pageBusy = false; }
    }
    function cancelKwTimerGlobal() { if (kwTimer) { clearTimeout(kwTimer); kwTimer = null; } }

    function bind() {
        $("btnToggle").onclick = async function () {
            const b = $("btnToggle");
            if (b.disabled) return;
            const old = b.textContent;
            b.disabled = true; b.textContent = tr("切换中…");
            let ok = false;
            try {
                const d = await api("/api/sniff/status", {}, 8000);
                await api("/api/sniff/enable", { method: "POST", headers: Object.assign({ "Content-Type": "application/json" }, authHeaders()), body: JSON.stringify({ enabled: !d.enabled }) });
                await refreshStatus();
                ok = true;
                toast(d.enabled ? tr("已暂停采集") : tr("已开始采集"), "ok");
                // 手动恢复采集时顺带重置重连计数并补连（暂停重连后的恢复入口）
                if (!d.enabled && (!ws || ws.readyState > 1)) {
                    retriedStreak = 0;
                    retryDelay = 1000;
                    connect();
                }
            } catch (e) {
                toast(tr("切换采集状态失败: ") + errT(e), "error");
            } finally {
                b.disabled = false;
                // 成功时 setEngine 已写好新按钮文案，失败才恢复旧文案
                if (!ok) b.textContent = old;
            }
        };
        // 清空二次确认：首次点击仅进入待确认态（3 秒内再次点击才真正清空），避免误触丢数据
        $("btnClear").onclick = async function () {
            const b = $("btnClear");
            if (b.disabled) return;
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
        // 关键字输入 260ms 防抖，停顿后自动刷新，无需每次敲键都打接口；回车立即生效。
        const cancelKwTimer = function () { if (kwTimer) { clearTimeout(kwTimer); kwTimer = null; } };
        const applyNow = function () { cancelKwTimer(); page = 1; render(); refreshFromServer(); };
        $("btnApply").onclick = applyNow;
        $("btnReset").onclick = function () {
            cancelKwTimer();
            $("fInst").value = ""; $("fTab").value = ""; $("fType").value = "";
            $("fStatus").value = ""; $("fMethod").value = ""; $("fKw").value = ""; $("fHidden").checked = false;
            if ($("fOrigin")) $("fOrigin").value = "";
            if ($("fTag")) $("fTag").value = "";
            if ($("fRedact")) $("fRedact").checked = filters.redact_headers !== false;
            page = 1; render(); refreshFromServer();
        };
        $("fKw").addEventListener("input", function () {
            cancelKwTimer();
            kwTimer = setTimeout(function () { kwTimer = null; page = 1; render(); refreshFromServer(); }, 260);
        });
        if ($("fOrigin")) $("fOrigin").addEventListener("change", function () { page = 1; render(); refreshFromServer(); });
        if ($("fTag")) $("fTag").addEventListener("input", function () {
            page = 1; render();
            if (kwTimer) clearTimeout(kwTimer);
            kwTimer = setTimeout(function () { kwTimer = null; render(); }, 160);
        });
        $("fKw").addEventListener("keydown", function (e) { if (e.key === "Enter") applyNow(); });
        if ($("fRedact")) $("fRedact").addEventListener("change", onRedactChange);
        if ($("btnDensity")) $("btnDensity").onclick = function () {
            const compact = !document.body.classList.contains("density-compact");
            try { localStorage.setItem(window.CDMP_CONST.STORAGE.sniffDensity, compact ? "compact" : "comfort"); } catch (e) {}
            applyDensity();
        };
        const af = $("activeFilters");
        if (af) af.addEventListener("click", function (e) {
            const rm = e.target.closest("button[data-cf]");
            if (rm) {
                const k = rm.getAttribute("data-cf");
                if (k === "inst") $("fInst").value = "";
                else if (k === "tid") $("fTab").value = "";
                else if (k === "type") $("fType").value = "";
                else if (k === "status") $("fStatus").value = "";
                else if (k === "method") $("fMethod").value = "";
                else if (k === "q") $("fKw").value = "";
                else if (k === "include_hidden") $("fHidden").checked = false;
                render(); refreshFromServer();
                return;
            }
            if (e.target.closest("[data-open-filters]")) {
                $("filterBox").style.display = "block"; fillFilterInputs();
                return;
            }
            if (e.target.id === "btnClearFilters") $("btnReset").click();
        });
        $("btnFilter").onclick = function () {
            const box = $("filterBox");
            const show = box.style.display === "none";
            box.style.display = show ? "block" : "none";
            if (show) fillFilterInputs();
        };
        $("btnCloseFilter").onclick = function () { $("filterBox").style.display = "none"; };
        $("btnSaveFilter").onclick = saveFilters;
        $("btnLoadMore").onclick = function () { goPage(page + 1); };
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
            if (!r || !r.tid) { toast(tr("请先在列表里选中一条请求"), "warn"); return; }
            let url = "/devtools?sid=" + encodeURIComponent(r.sid) + "&tid=" + encodeURIComponent(r.tid);
            url = keyQuery(url);
            window.open(url, "_blank", "noopener");
        };
        $("btnBack").onclick = function () { location.href = keyQuery("/"); };
        // 分页与滚动（窗口化渲染）
        if ($("pgPrev")) $("pgPrev").onclick = function () { goPage(page - 1); };
        if ($("pgNext")) $("pgNext").onclick = function () { goPage(page + 1); };
        if ($("pgGo")) $("pgGo").onclick = function () { goPage($("pgJump") ? $("pgJump").value : page); };
        if ($("pgJump")) $("pgJump").addEventListener("keydown", function (e) {
            if (e.key === "Enter") { e.preventDefault(); goPage($("pgJump").value); }
        });
        if ($("pgSize")) $("pgSize").onchange = function () {
            pageSize = parseInt($("pgSize").value, 10) || 200;
            page = 1; refreshFromServer();
        };
        if ($("listWrap")) $("listWrap").addEventListener("scroll", function () {
            if (allRows.length > 160) scheduleRender();
        });
        // 详情操作：标签 / 重放 / 对比
        if ($("btnSaveTag")) $("btnSaveTag").onclick = saveTagForSelected;
        if ($("btnReplay")) $("btnReplay").onclick = replaySelected;
        if ($("btnCompare")) $("btnCompare").onclick = compareWithSelected;
        if ($("btnWs")) {
            $("btnWs").onclick = openWsBox;
            $("wsClose").onclick = closeWsBox;
            $("wsSearch").onclick = function () { loadWsFrames(false); };
            $("wsClear").onclick = clearWsFrames;
            $("wsDir").onchange = function () { loadWsFrames(false); };
            $("wsKw").addEventListener("keydown", function (e) { if (e.key === "Enter") loadWsFrames(false); });
            $("wsList").addEventListener("click", function (e) {
                if (e.target.closest("[data-ws-more]")) loadWsFrames(true);
            });
        }
        if ($("btnSnapshots")) {
            $("btnSnapshots").onclick = openSnapBox;
            $("snapClose").onclick = closeSnapBox;
            $("snapSave").onclick = saveSnapshot;
            $("snapList").addEventListener("click", function (e) {
                const el = e.target.closest("[data-snap-load],[data-snap-dl],[data-snap-del]");
                if (el) snapshotAction(el);
            });
        }
        if ($("btnAnalyze")) {
            $("btnAnalyze").onclick = openAnalyze;
            $("analyzeClose").onclick = closeAnalyze;
            $("slowApply").onclick = function () {
                slowMs = Math.max(1, parseInt($("slowMsInput").value, 10) || 1000);
                loadAnalyze();
            };
            $("analyzeBody").addEventListener("click", function (e) {
                const b = e.target.closest("[data-an-seq]");
                if (!b) return;
                select(Number(b.getAttribute("data-an-seq")));
                closeAnalyze();
            });
        }
        ["wsBox", "snapBox", "analyzeBox", "compareBox"].forEach(function (id) {
            const el = $(id);
            if (el) el.addEventListener("mousedown", function (e) { if (e.target === el) el.style.display = "none"; });
        });
        if ($("compareClose")) $("compareClose").onclick = function () { $("compareBox").style.display = "none"; };
        if ($("btnForensics")) {
            $("btnForensics").onclick = openForensics;
            $("btnCloseForensics").onclick = closeForensics;
            $("btnForensicsCollect").onclick = collectForensics;
            $("forensicsList").addEventListener("click", function (e) {
                const el = e.target.closest("[data-f-download],[data-f-delete]");
                if (el) forensicsAction(el);
            });
            // 点遮罩关闭 + Esc 关闭，键盘用户不被困在弹窗里
            $("forensicsBox").addEventListener("mousedown", function (e) {
                if (e.target === $("forensicsBox")) closeForensics();
            });
            document.addEventListener("keydown", function (e) {
                // 共享弹窗显示或上层已消费 Esc 时不关闭下层取证框（R18）。
                if (e.key !== "Escape" || e.defaultPrevented ||
                    document.querySelector(".cdmp-dlg-mask")) return;
                if ($("forensicsBox").style.display !== "none") closeForensics();
            });
        }
    }

    // 暴露给内联 onclick
    window.__sniff = { select: select, replay: replaySelected, compare: compareWithSelected };

    // ---------- 启动 ----------
    function startSniffPage() {
        bind();
        applyDensity();
        renderPager();
        refreshStatus();
        connect();
        loadTags();
        updateCompareHint();
        // P1-1：统一登记到共享层，后台跳过轮询、恢复可见立即补刷，重复初始化不叠加
        if (SHARED && SHARED.onVisibleInterval) {
            SHARED.onVisibleInterval("sniffStatus", refreshStatus, 10000);
        } else {
            setInterval(refreshStatus, 10000);
            document.addEventListener("visibilitychange", function () { if (document.visibilityState !== "hidden") refreshStatus(); });
        }
    }
    // 修正：脚本位于弹窗 DOM 之前时需等解析完成再绑定，否则弹窗与详情按钮绑定不上
    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", startSniffPage);
    else startSniffPage();
})();
