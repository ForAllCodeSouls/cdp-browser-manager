        // ---------------- 全局侧栏显隐 ----------------
        function loadSidebarHidden() {
            try { return localStorage.getItem(SIDEBAR_KEY) === "1"; } catch (e) { return false; }
        }
        function saveSidebarHidden() {
            try { localStorage.setItem(SIDEBAR_KEY, sidebarHidden ? "1" : "0"); } catch (e) {}
        }
        function applySidebar() {
            document.querySelector(".layout").classList.toggle("sidebar-hidden", sidebarHidden);
            const btn = $("btnSidebar");
            if (btn) {
                // 波浪纹无方向概念，只切换 title 提示；图标始终为三叠波浪。
                btn.title = sidebarHidden ? "展开左侧实例列表" : "收起左侧实例列表（画面占满）";
            }
        }
        // 供页面初始化恢复与顶栏按钮点击共用；force 为布尔时强制设为该值。
        function toggleSidebar(force) {
            sidebarHidden = (typeof force === "boolean") ? force : !sidebarHidden;
            saveSidebarHidden();
            applySidebar();
            // 宽度变化后普通视图的画面需要重挂一次，让 canvas 按新尺寸重绘。
            // render() 内部在监控模式下会提前返回，不会有副作用。
            render();
        }

        // ---------------- 监控主面板 ----------------
        // 每个勾选实例一条抓屏 WS，用后端 monitor 档（640×360 / 低码率 / 约 1 帧/秒）。
        // 多路同屏时只收关键帧节奏，避免 N 路全速推帧把 CPU/带宽打满。
        function loadMonitorSids() {
            try {
                const v = JSON.parse(localStorage.getItem(MONITOR_KEY) || "[]");
                return Array.isArray(v) ? v.filter(x => typeof x === "string") : [];
            } catch (e) { return []; }
        }
        function saveMonitorSids() {
            try { localStorage.setItem(MONITOR_KEY, JSON.stringify(monitorSids)); } catch (e) {}
        }
        // ---- 监控勾选跨主机双向同步 ----
        // 目标主机集合：本机（空前缀）+ 所有已配置的远端（/remote/<id> 前缀）。
        // 连接关系单向（本机配了远端，远端未必配本机），所以由打开面板的一端
        // 主动 push 到它知道的所有主机，并主动 pull 所有主机，最终收敛。
        function monitorHostBases() {
            const bases = [""];
            for (const h of (hosts || [])) {
                if (h && h.id && h.id !== CDMP_CONST.HOST_LOCAL) bases.push("/remote/" + encodeURIComponent(h.id));
            }
            return bases;
        }
        const MONITOR_REV_KEY = CDMP_CONST.STORAGE.monitorRev;
        function loadMonitorRev() {
            try { return Math.max(0, Number(localStorage.getItem(MONITOR_REV_KEY)) || 0); } catch (e) { return 0; }
        }
        function saveMonitorRev() {
            try { localStorage.setItem(MONITOR_REV_KEY, String(monitorRev)); } catch (e) {}
        }
        // 应用一份来自服务端的清单：只在 rev 更新时采纳，且只更新数据 + 重绘，
        // 不回推（回推交给正常勾选路径），这样多台主机间不会来回抖动。
        // R3-13：rev 相等时按 host 标识 + 稳定内容摘要做字典序裁决，先到后到都收敛到同一结果。
        function applyRemoteSids(sids, rev, host) {
            if (rev < monitorRev) return false;
            const norm = (Array.isArray(sids) ? sids : []).filter(x => typeof x === "string");
            const tie = monitorTieKey(norm, host);
            if (rev === monitorRev && (monitorRevTiebreak === null || tie >= monitorRevTiebreak)) return false;
            const changed = norm.length !== monitorSids.length || norm.some((s, i) => s !== monitorSids[i]);
            monitorRev = rev;
            monitorRevTiebreak = tie;
            saveMonitorRev();
            monitorSids = norm;
            saveMonitorSids();
            if (changed) {
                render();
                if (monitorViewOpen) syncMonitorCards();
            }
            return changed;
        }
        // 把当前清单 push 到所有主机；每台主机返回的 rev 可能更大（别的端刚写过），
        // 取最大值收敛本地时钟，避免下次 pull 把自己刚写的当成旧状态。
        async function pushMonitorSids(change) {
            if (monitorPushing) {
                // 排队所有细粒度变更（不能只留最后一个，否则快速连勾会丢中间的）。
                if (change && change.sid) monitorChangeQueue.push(change);
                else monitorPushAgain = true;
                return;
            }
            monitorPushing = true;
            if (change && change.sid) monitorChangeQueue.push(change);
            try {
                do {
                    const pendingChange = monitorChangeQueue.shift() || null;
                    const fullSync = monitorPushAgain;
                    monitorPushAgain = false;
                    // 细粒度变更（勾选/取消单个 sid）用 op 推送，服务端按 sid 合并，
                    // 两人同时操作不同 sid 时不会互相覆盖；无变更时用整清单兜底。
                    const body = (pendingChange && pendingChange.sid)
                        ? { op: pendingChange.on ? "add" : "remove", sid: pendingChange.sid,
                            rev: Math.max(monitorRev, 0) + 1 }
                        : { sids: monitorSids.slice(), rev: Math.max(monitorRev, 0) + 1 };
                    let maxRev = body.rev;
                    await Promise.all(monitorHostBases().map(async base => {
                        try {
                            const r = await api(base + "/api/monitor/sids", {
                                method: "POST",
                                headers: { "Content-Type": "application/json" },
                                body: JSON.stringify(body),
                            }, 8000);
                            if (r && typeof r.rev === "number") maxRev = Math.max(maxRev, r.rev);
                        } catch (e) { /* 某台主机离线不影响其它主机 */ }
                    }));
                    monitorRev = Math.max(monitorRev, maxRev);
                    monitorRevTiebreak = null;  // R3-13：本地刚写入，同 rev 远端不得覆盖
                    saveMonitorRev();
                } while (monitorChangeQueue.length || monitorPushAgain);
            } finally {
                monitorPushing = false;
            }
        }
        // 从所有主机 pull，取 rev 最大的那份应用。单台失败跳过。
        async function pullMonitorSids() {
            if (monitorPulling) return;
            monitorPulling = true;
            // R3-13：先收集全部候选，再按 rev + 稳定键排序，避免 Promise.all 的响应顺序
            // （由网络快慢决定）在 rev 相等时改变最终结果。
            const candidates = [];
            try {
                await Promise.all(monitorHostBases().map(async base => {
                    try {
                        // 带本地 rev 做增量查询：服务端无变化只回 {unchanged,rev}，省传输。
                        const r = await api(base + "/api/monitor/sids?rev=" + Math.max(monitorRev, 0), {}, 8000);
                        if (r && r.unchanged) return;
                        if (r && Array.isArray(r.sids) && typeof r.rev === "number") {
                            candidates.push({ sids: r.sids, rev: r.rev, host: r.host || base });
                        }
                    } catch (e) {}
                }));
                if (candidates.length) {
                    const maxRev = Math.max.apply(null, candidates.map(x => x.rev));
                    const best = candidates.filter(x => x.rev === maxRev).sort((a, b) =>
                        monitorTieKey(a.sids, a.host).localeCompare(monitorTieKey(b.sids, b.host)))[0];
                    applyRemoteSids(best.sids, best.rev, best.host);
                }
            } finally {
                monitorPulling = false;
            }
        }
        // ---- UI 偏好跨主机同步 ----
        // 收集当前面板的可同步偏好。只读 localStorage 的规范值，避免把未初始化的
        // 内存变量当权威；调用方在变更函数里即时写入后再 collect。
        function collectPrefs() {
            let groups = {};
            try { groups = JSON.parse(localStorage.getItem(GROUP_STATE_KEY) || "{}") || {}; } catch (e) {}
            let hGroups = {};
            try { hGroups = JSON.parse(localStorage.getItem(CDMP_CONST.STORAGE.hostGroups) || "{}") || {}; } catch (e) {}
            let hPrefs = {};
            try { hPrefs = JSON.parse(localStorage.getItem(CDMP_CONST.STORAGE.hostPrefs) || "{}") || {}; } catch (e) {}
            return {
                theme: (typeof uiTheme === "string" ? uiTheme : "dark"),
                lang: (typeof currentLang === "string" ? currentLang : "zh"),
                hostFilter: (typeof hostFilter === "string" ? hostFilter : "all"),
                groupsCollapsed: {
                    temp: !!groups.temp, persist: !!groups.persist, profiles: !!groups.profiles,
                },
                // 主机分组折叠与按主机差异化偏好（清单 25/30）：与其它 UI 偏好同版同步。
                hostGroupsCollapsed: typeof normalizeHostGroups === "function"
                    ? normalizeHostGroups(hGroups) : hGroups,
                hostPrefs: typeof normalizeHostPrefs === "function"
                    ? normalizeHostPrefs(hPrefs) : hPrefs,
            };
        }
        function saveUiPrefsRev() {
            try { localStorage.setItem(UI_PREFS_REV_KEY, String(uiPrefsRev)); } catch (e) {}
        }
        // 应用远端偏好：只改数据 + 重绘，不回推（回推交给正常变更路径）。
        // applyingRemotePrefs 标记让 applyTheme/applyLang/setHostFilter/saveGroups
        // 内部的 pushPrefs 调用直接跳过，避免 A→B→A 回环。
        function applyRemotePrefs(prefs, rev) {
            if (!prefs || typeof prefs !== "object" || rev < uiPrefsRev) return false;
            uiPrefsRev = rev;
            saveUiPrefsRev();
            applyingRemotePrefs = true;
            try {
                if (typeof prefs.theme === "string" && typeof THEME_IDS !== "undefined" && THEME_IDS.indexOf(prefs.theme) >= 0) {
                    applyTheme(prefs.theme);
                }
                if (typeof prefs.lang === "string" && /^(zh|en|ja)$/.test(prefs.lang)) {
                    applyLang(prefs.lang);
                }
                if (typeof prefs.hostFilter === "string") {
                    hostFilter = prefs.hostFilter;
                    saveHostFilter();
                    render();
                }
                if (prefs.groupsCollapsed && typeof prefs.groupsCollapsed === "object") {
                    const g = prefs.groupsCollapsed;
                    groupsCollapsed = { temp: !!g.temp, persist: !!g.persist, profiles: !!g.profiles };
                    saveGroups();
                    applyProfilesCollapse();
                    for (const k of ["temp", "persist"]) {
                        const sec = $("group-" + k);
                        if (sec) sec.classList.toggle("collapsed", !!groupsCollapsed[k]);
                    }
                }
                if (prefs.hostGroupsCollapsed && typeof prefs.hostGroupsCollapsed === "object") {
                    hostGroupsCollapsed = typeof normalizeHostGroups === "function"
                        ? normalizeHostGroups(prefs.hostGroupsCollapsed)
                        : prefs.hostGroupsCollapsed;
                    if (typeof saveHostGroups === "function") saveHostGroups();
                    render();
                }
                if (prefs.hostPrefs && typeof prefs.hostPrefs === "object") {
                    hostPrefs = typeof normalizeHostPrefs === "function"
                        ? normalizeHostPrefs(prefs.hostPrefs)
                        : prefs.hostPrefs;
                    if (typeof saveHostPrefs === "function") saveHostPrefs();
                }
            } finally {
                applyingRemotePrefs = false;
            }
            return true;
        }
        // 把当前偏好 push 到所有主机；带防抖与补推标记，快速连续变更不丢。
        async function pushPrefs() {
            if (applyingRemotePrefs) return;
            if (prefsPushing) { prefsPushAgain = true; return; }
            prefsPushing = true;
            try {
                do {
                    prefsPushAgain = false;
                    const body = { prefs: collectPrefs(), rev: Math.max(uiPrefsRev, 0) + 1 };
                    let maxRev = body.rev;
                    await Promise.all(monitorHostBases().map(async base => {
                        try {
                            const r = await api(base + "/api/prefs", {
                                method: "POST",
                                headers: { "Content-Type": "application/json" },
                                body: JSON.stringify(body),
                            }, 8000);
                            if (r && typeof r.rev === "number") maxRev = Math.max(maxRev, r.rev);
                        } catch (e) { /* 某台主机离线不影响其它主机 */ }
                    }));
                    uiPrefsRev = Math.max(uiPrefsRev, maxRev);
                    saveUiPrefsRev();
                } while (prefsPushAgain);
            } finally {
                prefsPushing = false;
            }
        }
        // 从所有主机 pull 偏好，取 rev 最大者应用（断线兜底，WS 为主）。
        async function pullPrefs() {
            if (applyingRemotePrefs) return;
            let best = null;
            try {
                await Promise.all(monitorHostBases().map(async base => {
                    try {
                        const r = await api(base + "/api/prefs?rev=" + Math.max(uiPrefsRev, 0), {}, 8000);
                        if (r && r.unchanged) return;
                        if (r && r.prefs && typeof r.rev === "number") {
                            if (!best || r.rev > best.rev) best = r;
                        }
                    } catch (e) {}
                }));
                if (best) applyRemotePrefs(best.prefs, best.rev);
            } catch (e) {}
        }
        // 连本机 /ws/state：任一台 manager 清单写入后立即收到，无需等 5 秒轮询。
        // M-52：断线重连指数退避 1s→2s→4s→8s…（上限 30s），连上后重置。
        // M-52：断线重连指数退避 1s→2s→4s→8s…（上限 30s），连接稳定 5 秒后才重置。
        let stateWsRetryDelay = 1000;
        let stateWsBackoffResetTimer = null;
        function clearStateWsBackoffResetTimer() {
            clearTimeout(stateWsBackoffResetTimer);
            stateWsBackoffResetTimer = null;
        }
        function connectStateWs() {
            if (stateWs && (stateWs.readyState === 0 || stateWs.readyState === 1)) return;
            if (authRequired && !apiKey) return;
            stateWsManualClose = false;
            const proto = location.protocol === "https:" ? "wss:" : "ws:";
            let url = proto + "//" + location.host + "/ws/state";
            url = keyQuery(url);
            let ws;
            try { ws = new WebSocket(url); } catch (e) { scheduleStateWsRetry(); return; }
            stateWs = ws;
            ws.onopen = () => {
                clearStateWsBackoffResetTimer();
                stateWsBackoffResetTimer = setTimeout(() => {
                    stateWsBackoffResetTimer = null;
                    if (stateWs === ws && ws.readyState === WebSocket.OPEN) {
                        stateWsRetryDelay = 1000;
                    }
                }, 5000);
            };
            ws.onmessage = ev => {
                let msg;
                try { msg = JSON.parse(ev.data); } catch (e) { return; }
                // 服务端心跳：回 pong 证明链路存活，避免被当作僵尸连接清理。
                if (msg && msg.type === "ping") {
                    try { ws.send(JSON.stringify({ type: "pong" })); } catch (e) {}
                    return;
                }
                if (msg && msg.type === "monitor_sids") {
                    if (Array.isArray(msg.sids) && typeof msg.rev === "number") {
                        applyRemoteSids(msg.sids, msg.rev, msg.host || "");
                    }
                    // 同一条通道携带 UI 偏好；字段名 prefs/prefsRev 与后端 payload 对应。
                    if (msg.prefs && typeof msg.prefsRev === "number") {
                        applyRemotePrefs(msg.prefs, msg.prefsRev);
                    }
                }
            };
            ws.onclose = () => { if (stateWs === ws) stateWs = null; if (!stateWsManualClose) scheduleStateWsRetry(); };
            ws.onerror = () => { try { ws.close(); } catch (e) {} };
        }
        function scheduleStateWsRetry() {
            clearStateWsBackoffResetTimer();
            if (stateWsManualClose || stateWsRetry) return;
            const delay = stateWsRetryDelay;
            stateWsRetryDelay = Math.min(30000, delay * 2);
            stateWsRetry = setTimeout(() => { stateWsRetry = null; connectStateWs(); }, delay);
        }
        function loadMonitorView() {
            try { return localStorage.getItem(MONITOR_VIEW_KEY) === "1"; } catch (e) { return false; }
        }
        function saveMonitorView() {
            try { localStorage.setItem(MONITOR_VIEW_KEY, monitorViewOpen ? "1" : "0"); } catch (e) {}
        }
        // forceOpen 供页面刷新后恢复用（onclick 传的是 MouseEvent，不会误触发强制切换）；
        // skipLoad 避免恢复时和首轮 load() 重复拉数据。
        function toggleMonitorView(forceOpen, skipLoad) {
            const wantOpen = (typeof forceOpen === "boolean") ? forceOpen : !monitorViewOpen;
            if (wantOpen === monitorViewOpen) return;
            monitorViewOpen = wantOpen;
            saveMonitorView();
            $("monitorView").classList.toggle("show", monitorViewOpen);
            $("btnMonitor").classList.toggle("btn-primary", monitorViewOpen);
            // 只给 .layout 加标记隐藏普通画面区（.viewer），侧栏保留；监控面板本身是
            // .layout 的子元素，绝不能整体 display:none，否则面板一起被藏、看起来「没反应」。
            document.querySelector(".layout").classList.toggle("monitor-mode", monitorViewOpen);
            if (monitorViewOpen) {
                // 打开时先确保实例数据已加载，再渲染卡片（首次可能在 load 完成前点了按钮）。
                renderMonitor();
                if (!skipLoad && !Object.keys(monitorCards).length && !$("monitorGrid").children.length) load();
                // 面板打开时无需普通视图的画面 WS，断开省资源；关闭后由 render 重挂。
                if (castWs) { try { castWs.close(); } catch (e) {} castWs = null; }
            } else {
                resetFrameState();
                render();
                // 关闭时断开所有监控 WS，避免后台仍占带宽。
                for (const sid of Object.keys(monitorCards)) destroyMonitorCard(sid);
            }
        }
        function toggleMonitorSid(sid, forceOn) {
            const at = monitorSids.indexOf(sid);
            // 滑块 onchange 传布尔值；「移除」按钮仍走无参取反，保持兼容。
            const wantOn = (typeof forceOn === "boolean") ? forceOn : at < 0;
            if (wantOn && at < 0) monitorSids.push(sid);
            else if (!wantOn && at >= 0) monitorSids.splice(at, 1);
            else return; // 状态没变化，不产生无谓的同步写入
            saveMonitorSids();
            render();
            if (monitorViewOpen) syncMonitorCards();
            // 推送到本机 + 所有已连接远端，让另一端也勾选同一个 sid。
            pushMonitorSids({ sid: sid, on: wantOn });
        }
        function monitorWsUrl(inst, tid) {
            let tpl = inst.cast_ws || ("/ws/cast/" + inst.sid + "/{tid}");
            const proto = location.protocol === "https:" ? "wss:" : "ws:";
            tpl = keyQuery(tpl.replace("{tid}", encodeURIComponent(tid)));
            tpl += (tpl.includes("?") ? "&" : "?") + "quality=monitor&mode=cast";
            return proto + "//" + location.host + tpl;
        }
        function destroyMonitorCard(sid) {
            const c = monitorCards[sid];
            if (!c) return;
            c.gen++;
            if (c.ws) { try { c.ws.close(); } catch (e) {} }
            if (c.el && c.el.parentNode) c.el.parentNode.removeChild(c.el);
            delete monitorCards[sid];
        }
        // 按 monitorSids 与当前实例状态增删卡片；已存在的卡片不重建（避免闪屏）。
        function syncMonitorCards() {
            if (!monitorViewOpen) return;
            for (const sid of Object.keys(monitorCards)) {
                if (!monitorSids.includes(sid) || !instances[sid] || instances[sid].status !== CDMP_CONST.STATUS_RUNNING) {
                    destroyMonitorCard(sid);
                }
            }
            for (const sid of monitorSids) {
                const inst = instances[sid];
                if (!inst || inst.status !== CDMP_CONST.STATUS_RUNNING) continue;
                if (monitorCards[sid]) continue;
                createMonitorCard(sid, inst);
            }
            const empty = $("monitorGrid").querySelector(".mon-empty");
            if (empty) empty.remove();
            if (!$("monitorGrid").children.length) {
                const d = document.createElement("div");
                d.className = "mon-empty";
                d.style.cssText = "color:var(--muted);font-size:12px;padding:24px;text-align:center;grid-column:1/-1";
                d.textContent = "尚未勾选实例。到左侧实例列表点 sid 旁的「预览」按钮加入画面。";
                $("monitorGrid").appendChild(d);
            }
        }
        function createMonitorCard(sid, inst) {
            const card = document.createElement("div");
            card.className = "mon-card";
            card.draggable = true;
            card.addEventListener("dragstart", e => dragStart(e, sid));
            card.addEventListener("dragend", dragEnd);
            card.addEventListener("dragover", allowDrop);
            card.addEventListener("drop", e => dropOnMonitorCard(e, sid));
            card.innerHTML =
                '<div class="mon-card-head">' +
                    '<span class="msid">' + esc(sid.slice(0, 8)) + '</span>' +
                    (inst.host && inst.host !== CDMP_CONST.HOST_LOCAL ? '<span class="badge host">' + esc(inst.host_name || inst.host) + '</span>' : '') +
                    '<span class="mstatus">连接中…</span>' +
                    '<button title="从监控面板移除" onclick="toggleMonitorSid(' + jsArg(sid) + ')">移除</button>' +
                '</div>' +
                '<div class="mon-stage"><div class="mempty">正在读取标签页…</div></div>';
            $("monitorGrid").appendChild(card);
            const state = { el: card, ws: null, gen: ++monitorGen, tid: "", stage: card.querySelector(".mon-stage"), frameSeq: 0, drawnSeq: 0 };
            monitorCards[sid] = state;
            const status = card.querySelector(".mstatus");
            const connect = (attempt) => {
                if (monitorCards[sid] !== state || !monitorViewOpen) return;
                const ws = new WebSocket(monitorWsUrl(inst, state.tid));
                state.ws = ws;
                ws.onmessage = (ev) => {
                    let msg;
                    try { msg = JSON.parse(ev.data); } catch (e) { return; }
                    if (msg.type === "error") {
                        status.textContent = msg.message || "出错";
                        status.className = "mstatus";
                        return;
                    }
                    if (msg.type === "frame" && msg.data) {
                        // 与抓屏画面同一套防闪逻辑：序号丢弃过期帧，画布只在
                        // 宽高比真正变化时重设，其余帧缩放绘制。
                        const seq = ++state.frameSeq;
                        const img = new Image();
                        img.onload = () => {
                            if (monitorCards[sid] !== state || seq <= state.drawnSeq) return;
                            state.drawnSeq = seq;
                            let canvas = state.stage.querySelector("canvas");
                            if (!canvas) {
                                state.stage.innerHTML = "";
                                canvas = document.createElement("canvas");
                                state.stage.appendChild(canvas);
                            }
                            const cw = canvas.width, ch = canvas.height;
                            const ratio = img.width / (img.height || 1);
                            if (!cw || !ch || Math.abs(ratio - cw / ch) > 0.02) {
                                canvas.width = img.width; canvas.height = img.height;
                            }
                            canvas.getContext("2d").drawImage(img, 0, 0, canvas.width, canvas.height);
                            status.textContent = "实时";
                            status.className = "mstatus live";
                        };
                        img.src = "data:image/jpeg;base64," + msg.data;
                    }
                };
                ws.onerror = () => {};
                ws.onclose = () => {
                    if (state.ws === ws) state.ws = null;
                    if (monitorCards[sid] !== state || !monitorViewOpen) return;
                    if (attempt < 2) { setTimeout(() => connect(attempt + 1), 700 * (attempt + 1)); return; }
                    status.textContent = "已断开";
                    status.className = "mstatus";
                };
            };
            // 保存重连入口：后台省流时只关 WS 不销毁卡片，回前台直接复用它恢复。
            state.connect = connect;
            // 取第一个页面标签作为监控画面；无标签时提示去实例里新建。
            fetchTargets(inst).then(targets => {
                if (monitorCards[sid] !== state) return;
                const pages = targets.filter(t => t.type === "page");
                if (!pages.length) {
                    status.textContent = "无标签";
                    status.className = "mstatus";
                    state.stage.querySelector(".mempty").textContent = "该实例暂无可抓屏标签";
                    return;
                }
                state.tid = pages[0].id;
                connect(0);
            }).catch(e => {
                if (monitorCards[sid] !== state) return;
                status.textContent = "读取标签失败";
                status.className = "mstatus";
                state.stage.querySelector(".mempty").textContent = e.message;
            });
        }
        function renderMonitor() {
            syncMonitorCards();
            for (const sid of Object.keys(monitorCards)) {
                const inst = instances[sid];
                if (!inst) continue;
                const card = monitorCards[sid].el;
                card.classList.toggle("gone", inst.status !== CDMP_CONST.STATUS_RUNNING);
            }
        }
