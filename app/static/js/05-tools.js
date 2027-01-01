        // ---------------- 后台省流 ----------------
        // M-57：低频轮询统一登记句柄，后台/卸载时清理，回前台重建；
        // 先 clear 再 set，保证重复初始化不会叠加定时器。
        let bgPollTimers = [];
        function stopBgPollTimers() {
            for (const t of bgPollTimers) clearInterval(t);
            bgPollTimers = [];
            if (monitorPullTimer) { clearInterval(monitorPullTimer); monitorPullTimer = null; }
            if (window.CDMP_SHARED && CDMP_SHARED.clearTimers) CDMP_SHARED.clearTimers("toolsCheckImage");
        }
        function startBgPollTimers() {
            stopBgPollTimers();
            bgPollTimers.push(setInterval(() => { if (!document.hidden && !bgEcoMode) load(true); }, 10000));
            monitorPullTimer = setInterval(() => {
                if (!document.hidden && !bgEcoMode && (!authRequired || apiKey)) {
                    pullMonitorSids();
                    pullPrefs();
                }
            }, 5000);
            bgPollTimers.push(monitorPullTimer);
            bgPollTimers.push(setInterval(() => { if (!document.hidden && !bgEcoMode) loadRemoteProfiles(); }, 60000));
            bgPollTimers.push(setInterval(() => { if (!document.hidden && !bgEcoMode) pollCastTargets(); }, 2500));
            if (window.CDMP_SHARED && CDMP_SHARED.onVisibleInterval) CDMP_SHARED.onVisibleInterval("toolsCheckImage", checkImageStatus, 300000);
            else bgPollTimers.push(setInterval(() => { if (!document.hidden) checkImageStatus(); }, 300000));
        }
        // 标签页切走/窗口失焦时断开所有画面通道（含 iframe 内的 VNC），回前台
        // 立即重挂，不等待 10 秒轮询，既省流量又不牺牲切回来的第一响应。
        function enterBgEco() {
            if (bgEcoMode) return;
            bgEcoMode = true;
            stopBgPollTimers();
            document.body.classList.add("bg-eco");
            if (castWs) { try { castWs.close(); } catch (e) {} castWs = null; }
            if (frameTimer) { clearTimeout(frameTimer); frameTimer = null; }
            // VNC 的 WebSocket 活在 iframe 里，移除 iframe 才能真正断流。
            const host = $("frameHost");
            if (host) while (host.firstChild) host.removeChild(host.firstChild);
            frameSid = null;
            for (const sid of Object.keys(monitorCards)) {
                const c = monitorCards[sid];
                if (c.ws) { try { c.ws.close(); } catch (e) {} c.ws = null; }
                const st = c.el && c.el.querySelector(".mstatus");
                if (st) { st.textContent = "后台省流"; st.className = "mstatus"; }
            }
        }
        function leaveBgEco() {
            if (!bgEcoMode) return;
            bgEcoMode = false;
            startBgPollTimers();
            document.body.classList.remove("bg-eco");
            // 监控视图：用已保存的 tid 立刻重连每张卡片。
            for (const sid of Object.keys(monitorCards)) {
                const c = monitorCards[sid];
                if (!c.ws && c.tid && c.connect) c.connect(0);
            }
            // 普通视图：立即重挂当前实例，不等下一轮定时刷新。
            if (!monitorViewOpen && selectedSid && instances[selectedSid]) {
                mountFrame(instances[selectedSid]);
            }
            load(true);
        }
        // 只在浏览器标签真正隐藏时进入后台省流。不能用 window blur：
        // 点击 VNC / 抓屏 iframe 内的画面会让父窗口触发 blur，若据此移除
        // iframe 并停掉轮询，用户点百度热搜等 target=_blank 链接后画面会
        // 直接消失、标签轮询停止，看起来就像「没有打开对应的 tab」。
        document.addEventListener("visibilitychange", () => {
            if (document.hidden) enterBgEco(); else leaveBgEco();
        });
        window.addEventListener("focus", () => { if (!document.hidden) leaveBgEco(); });

        async function pollCastTargets() {
            if (monitorViewOpen) return;  // 监控面板打开时不维护普通视图的抓屏通道
            const sel = currentSel();
            if (!sel || !castState || castState.sid !== sel.sid) return;
            // 异步等待期间用户可能切换实例；旧轮询响应必须丢弃，避免覆盖新会话状态。
            const isSameSession = () =>
                currentSel()?.sid === sel.sid && castState?.sid === sel.sid;
            const vncMode = effectiveMode(sel) === CDMP_CONST.PREVIEW_VNC;
            try {
                let targets = await fetchTargets(sel);
                if (!isSameSession()) return;
                if (!targets.length) {
                    // 标签被外部关光时自动补一个空白页，避免画面断连（与 VNC 行为一致）。
                    const tid = await ensureBlankTarget(sel);
                    if (!isSameSession() || !tid) return;
                    targets = await fetchTargets(sel);
                    if (!isSameSession() || !targets.length) return;
                    setPreferredTid(tid);
                    castState.targets = targets;
                    castState.tid = tid;
                    if (vncMode) {
                        renderCastBar(sel, true);
                    } else {
                        await remountCurrent();
                        if (!isSameSession()) return;
                    }
                    return;
                }
                // 新标签（含页面脚本 window.open 弹出）是否自动切过去由开关决定：
                // VNC 模式默认关，脚本控制浏览器时不激活标签、不抢焦点；
                // 抓屏模式只是管理页画面重连，不影响浏览器前台，保持原行为。
                // 后端已按打开顺序排列，末尾即最新打开的；只在确实新增了标签时切换，
                // 避免重连/轮询把用户手动选中的标签抢走。
                const knownIds = new Set((castState.targets || []).map(t => t.id));
                const added = targets.filter(t => !knownIds.has(t.id));
                castState.targets = targets;
                if (added.length) {
                    // 开关关闭或屏幕锁挂起：绝不主动激活后台新标签、不抢焦点。
                    // 但 VNC 下用户点百度热搜这类 target=_blank 链接时，Chrome 已经
                    // 把新标签切到前台；此时导航条选中态/地址栏必须跟着浏览器真实前台
                    // （active）走，否则画面显示新页、导航条却停在旧页，重挂 VNC 时
                    // 还会把旧标签激活回来，表现为「热点点了却没打开对应 tab」。
                    if (vncMode && !autoSwitchEnabled()) {
                        const active = targets.find(t => t.active);
                        // 只有「新打开的标签」同时成为浏览器前台，才认定是用户点击
                        // 画面里的链接弹出的页；active 仍在旧标签说明只是后台脚本弹窗。
                        if (active && added.some(t => t.id === active.id) &&
                            castState.tid !== active.id) {
                            castState.tid = active.id;
                            setPreferredTid(active.id);
                            updateCastHistory(sel, active.id);
                        }
                        renderCastBar(sel, true);
                        return;
                    }
                    const newest = added[added.length - 1].id;
                    setPreferredTid(newest);
                    castState.tid = newest;
                    if (vncMode) {
                        if (!isSameSession()) return;
                        renderCastBar(sel, true);
                        noteCastActivate(sel.sid);
                        try {
                            await api(
                                "/api/instance/" + encodeURIComponent(sel.sid) +
                                    "/targets/" + encodeURIComponent(newest) + "/activate",
                                { method: "POST" }
                            );
                        } catch (e) {}
                    } else {
                        await remountCurrent();
                        if (!isSameSession()) return;
                    }
                    return;
                }
                // 用户在 VNC 画面内直接点 Chrome 自带标签栏时，标签集合不变但浏览器前台
                // active 会变化；同步导航条选中态/地址栏，避免下一次点导航条或重挂 VNC
                // 又把画面切回旧标签。屏幕锁与刚主动 /activate 的窗口内不校正，避免竞态。
                if (vncMode && !screenLocked && !castActivatePendingFor(sel.sid)) {
                    const active = targets.find(t => t.active);
                    if (active && active.id !== castState.tid) {
                        castState.tid = active.id;
                        setPreferredTid(active.id);
                        updateCastHistory(sel, active.id);
                        renderCastBar(sel, true);
                        return;
                    }
                }
                if (!targets.some(t => t.id === castState.tid)) {
                    setPreferredTid(targets[0].id);
                    castState.tid = targets[0].id;
                    if (vncMode) {
                        // VNC 模式：重载 iframe 会闪屏，只更新导航条并激活新标签。
                        // 当前标签被外部关掉属于必要兜底，不受自动切换开关限制；
                        // 但屏幕锁期间仍不激活，避免打断脚本。
                        renderCastBar(sel, true);
                        if (!isSameSession()) return;
                        if (!screenLocked) {
                            noteCastActivate(sel.sid);
                            try {
                                await api(
                                    "/api/instance/" + encodeURIComponent(sel.sid) +
                                        "/targets/" + encodeURIComponent(castState.tid) + "/activate",
                                    { method: "POST" }
                                );
                            } catch (e) {}
                        }
                    } else {
                        await remountCurrent();
                        if (!isSameSession()) return;
                    }
                    return;
                }
                renderCastBar(sel);
                await updateCastHistory(sel, castState.tid);
            } catch (e) { /* 轮询失败静默忽略，避免打扰 */ }
        }

        function retryFrame() {
            const sel = currentSel();
            if (sel) mountFrame(sel);
        }

        // 主机筛选：全部 / 本机 / 各远端主机；选项从当前实例动态生成并持久化。
        function loadHostFilter() {
            try { hostFilter = localStorage.getItem(HOST_FILTER_KEY) || "all"; } catch (e) { hostFilter = "all"; }
        }
        function saveHostFilter() {
            try { localStorage.setItem(HOST_FILTER_KEY, hostFilter); } catch (e) {}
        }
        function setHostFilter(id) {
            hostFilter = id || "all";
            saveHostFilter();
            render();
            pushPrefs();
        }
        // 实例搜索：按名称/sid/标签/主机/端口过滤左侧列表。空格分隔多关键字取交集。
        // 纯前端临时筛选，不写 localStorage、不进跨主机偏好同步，刷新即清空。
        function setInstanceSearch(value) {
            instanceSearch = String(value == null ? "" : value);
            const box = $("instanceSearch");
            const clear = $("instanceSearchClear");
            if (box && box.value !== instanceSearch) box.value = instanceSearch;
            if (clear) clear.style.display = instanceSearch ? "block" : "none";
            render();
        }
        // 提取一个实例可搜索的文本字段合集，供搜索过滤使用。
        function instanceSearchText(i) {
            const parts = [i.sid, i.profile_name, i.host_name, i.host,
                i.debug_port, i.label, i.name, i.note];
            // 标签：后端可能在 tags 字段给出字符串数组。
            if (Array.isArray(i.tags)) parts.push(i.tags.join(" "));
            else if (i.tags && typeof i.tags === "object") parts.push(Object.keys(i.tags).join(" "));
            return parts.filter(x => x != null && x !== "").join(" ").toLowerCase();
        }
        // 关键字是否全部命中（AND）。空串视为不匹配任何关键字 → 全部通过。
        function matchesInstanceSearch(i) {
            const q = String(instanceSearch || "").trim().toLowerCase();
            if (!q) return true;
            const hay = instanceSearchText(i);
            return q.split(/\s+/).every(token => hay.includes(token));
        }
        // ---- 实例重命名 / 备注 ----
        let metaEditSid = null;
        function openMetaEdit(sid) {
            const it = instances[sid];
            if (!it) return;
            metaEditSid = sid;
            $("metaName").value = it.name || "";
            $("metaNote").value = it.note || "";
            $("metaMask").classList.add("open");
            setTimeout(() => { try { $("metaName").focus(); } catch (e) {} }, 0);
        }
        function closeMetaEdit() { $("metaMask").classList.remove("open"); metaEditSid = null; }
        function saveMetaEdit() {
            const sid = metaEditSid;
            if (!sid) { closeMetaEdit(); return; }
            const name = $("metaName").value.trim();
            const note = $("metaNote").value.trim();
            api("/api/instance/" + encodeURIComponent(sid) + "/meta", {
                method: "PUT", headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ name: name, note: note })
            }).then(r => {
                if (instances[sid]) {
                    instances[sid].name = (r && r.name) || "";
                    instances[sid].note = (r && r.note) || "";
                }
                closeMetaEdit();
                render();
                toast("已保存显示名/备注", "ok");
            }).catch(e => toast("保存失败: " + e.message, "error"));
        }
        // 主机分组折叠（清单 25）：点分组芯片收起/展开该组的主机芯片，状态随 UI 偏好同步。
        function toggleHostGroup(group) {
            const key = String(group || "").trim();
            if (!key) return;
            hostGroupsCollapsed = Object.assign({}, hostGroupsCollapsed || {});
            const collapsing = !hostGroupsCollapsed[key];
            hostGroupsCollapsed[key] = collapsing;
            if (typeof saveHostGroups === "function") saveHostGroups();
            // 正在筛选的主机被收起后不可见：回落到「全部」，避免列表被隐藏条件锁住。
            if (collapsing && (hosts || []).some(h =>
                h.id === hostFilter && String(h.group || "").trim() === key)) {
                hostFilter = "all";
                saveHostFilter();
            }
            render();
            pushPrefs();
        }

        // 主机分组/标签编辑（清单 25）：普通输入弹窗，保存走 PUT /api/hosts/{id}/meta。
        let hostMetaEditId = "";
        function openHostMetaEdit(id) {
            const h = (hosts || []).find(x => x.id === id);
            if (!h) { toast("主机不存在或已移除", "error"); return; }
            hostMetaEditId = id;
            if ($("hostMetaTitle")) $("hostMetaTitle").textContent = "主机分组与标签 · " + (h.name || h.id);
            if ($("hostMetaGroup")) $("hostMetaGroup").value = h.group || "";
            if ($("hostMetaTags")) $("hostMetaTags").value = (Array.isArray(h.tags) ? h.tags : []).join(", ");
            const mask = $("hostMetaMask");
            if (mask) mask.classList.add("open");
            setTimeout(() => { try { $("hostMetaGroup").focus(); } catch (e) {} }, 0);
        }
        function closeHostMetaEdit() {
            const mask = $("hostMetaMask");
            if (mask) mask.classList.remove("open");
            hostMetaEditId = "";
        }
        function saveHostMetaEdit() {
            const id = hostMetaEditId;
            if (!id) { closeHostMetaEdit(); return; }
            const group = ($("hostMetaGroup") ? $("hostMetaGroup").value : "").trim();
            const tags = ($("hostMetaTags") ? $("hostMetaTags").value : "").trim();
            api("/api/hosts/" + encodeURIComponent(id) + "/meta", {
                method: "PUT", headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ group: group, tags: tags }),
            }).then(r => {
                const h = (hosts || []).find(x => x.id === id);
                if (h) {
                    h.group = (r && typeof r.group === "string") ? r.group : "";
                    h.tags = (r && Array.isArray(r.tags)) ? r.tags : [];
                }
                closeHostMetaEdit();
                render();
                if ($("remoteMask") && $("remoteMask").classList.contains("open") &&
                    typeof refreshRemotePanel === "function") {
                    refreshRemotePanel();
                }
                toast("已保存主机分组/标签", "ok");
            }).catch(e => toast("保存失败: " + e.message, "error"));
        }

        function renderHostFilter(all) {
            // 统计各主机实例数（本机永远在第一个，远端按 hosts 顺序）。
            const counts = {};
            for (const i of all) {
                const key = (i.host && i.host !== CDMP_CONST.HOST_LOCAL) ? i.host : CDMP_CONST.HOST_LOCAL;
                counts[key] = (counts[key] || 0) + 1;
            }
            // R3-06：key 字段仅给静态项；远端主机名是用户数据，不参与翻译。
            const opts = [{ id: "all", name: "全部", n: all.length, key: "全部" }];
            opts.push({ id: CDMP_CONST.HOST_LOCAL, name: "本机", n: counts.local || 0, key: "本机" });
            const remotes = (hosts || []).filter(h => h.id !== CDMP_CONST.HOST_LOCAL).map(h => ({
                id: h.id, name: h.name || h.id, n: counts[h.id] || 0,
                group: String(h.group || "").trim(),
                tags: Array.isArray(h.tags) ? h.tags : [],
            }));
            for (const r of remotes) opts.push(r);
            // 选中项已不存在（主机被删/实例清空）时回落到全部，避免空白列表。
            if (hostFilter !== "all" && !opts.some(o => o.id === hostFilter)) {
                hostFilter = "all"; saveHostFilter();
            }
            const chip = o => {
                let title = "只看" + o.name + "的实例";
                if (!o.key) {
                    const extra = [];
                    if (o.group) extra.push("分组: " + o.group);
                    if (o.tags && o.tags.length) extra.push("标签: " + o.tags.join(", "));
                    if (extra.length) title += " · " + extra.join(" · ");
                }
                return '<button class="host-chip' + (hostFilter === o.id ? ' on' : '') + '"' +
                    (o.key ? ' data-i18n="' + esc(o.key) + '"'
                        + ' data-i18n-title="只看' + esc(o.key) + '的实例"' : '') +
                    ' title="' + esc(title) + '"' +
                    ' onclick="setHostFilter(' + jsArg(o.id) + ')">' +
                    esc(o.name) + ' ' + o.n + '</button>';
            };
            // 有分组的远端主机按组折叠；未分组主机平铺在后（保持既有 全部/本机/远端 顺序）。
            const groupOrder = [];
            const byGroup = {};
            for (const r of remotes) {
                if (!r.group) continue;
                if (!byGroup[r.group]) { byGroup[r.group] = []; groupOrder.push(r.group); }
                byGroup[r.group].push(r);
            }
            const ungrouped = remotes.filter(r => !r.group);
            const parts = [chip(opts[0]), chip(opts[1])];
            for (const g of groupOrder) {
                const collapsed = !!hostGroupsCollapsed[g];
                const total = byGroup[g].reduce((n, r) => n + r.n, 0);
                parts.push('<span class="host-group-wrap">' +
                    '<button class="host-group-chip' + (collapsed ? ' collapsed' : '') + '"' +
                        ' data-host-group="' + esc(g) + '"' +
                        ' aria-expanded="' + (collapsed ? 'false' : 'true') + '"' +
                        ' title="' + esc((collapsed ? "展开" : "收起") + "分组「" + g + "」") + '"' +
                        ' onclick="toggleHostGroup(' + jsArg(g) + ')">' +
                        '<span class="chev">' + (collapsed ? '▸' : '▾') + '</span>' +
                        esc(g) + ' ' + total + '</button>' +
                    (collapsed ? '' : byGroup[g].map(chip).join("")) +
                '</span>');
            }
            parts.push(ungrouped.map(chip).join(""));
            $("hostFilter").innerHTML = parts.join("");
        }

        // 临时 / 持久分组的折叠状态：刷新后保持用户上次的展开选择。
        function loadGroups() {
            try {
                const v = JSON.parse(localStorage.getItem(GROUP_STATE_KEY) || "{}");
                groupsCollapsed = {
                    temp: v.temp === true, persist: v.persist === true,
                    profiles: v.profiles === true,
                };
            } catch (e) { groupsCollapsed = { temp: false, persist: false, profiles: false }; }
        }
        function saveGroups() {
            try { localStorage.setItem(GROUP_STATE_KEY, JSON.stringify(groupsCollapsed)); } catch (e) {}
        }
        function toggleGroup(key) {
            groupsCollapsed[key] = !groupsCollapsed[key];
            saveGroups();
            const sec = $("group-" + key);
            if (sec) sec.classList.toggle("collapsed", !!groupsCollapsed[key]);
            pushPrefs();
        }
        // 「持久目录」区独立于实例分组的折叠，状态同样持久化。
        function toggleProfiles() {
            groupsCollapsed.profiles = !groupsCollapsed.profiles;
            saveGroups();
            applyProfilesCollapse();
            pushPrefs();
        }
        function applyProfilesCollapse() {
            const head = $("profileHead");
            const list = $("profileList");
            if (head) head.classList.toggle("collapsed", !!groupsCollapsed.profiles);
            if (list) list.classList.toggle("collapsed", !!groupsCollapsed.profiles);
        }
        function renderInstGroup(key, name, items, actionBtn, emptyText) {
            const row = i => {
                const cdpInfoUrl = cdpVersionUrl(i);
                return '<div class="item' + (i.sid === selectedSid ? ' active' : '') + '" draggable="true"' +
                    ' data-sid="' + esc(i.sid) + '"' +
                    ' ondragstart="dragStart(event,' + jsArg(i.sid) + ')" ondragend="dragEnd(event)"' +
                    ' onclick="selectSid(' + jsArg(i.sid) + ')">' +
                    '<div class="sid-row"><div class="sid" title="' + esc(i.sid) + '">' +
                        (i.name
                            ? '<span class="inst-name">' + esc(i.name) + '</span>' +
                              '<span class="sid-short">' + esc(i.sid.slice(0, 8)) + '</span>'
                            : esc(i.sid.slice(0, 8))) +
                    '</div>' +
                        '<label class="mon-toggle switch-wrap" title="加入/移出监控主面板"' +
                            ' data-i18n-title="加入/移出监控主面板" onclick="event.stopPropagation()">' +
                            '<span data-i18n="预览">预览</span>' +
                            '<input type="checkbox"' + (monitorSids.includes(i.sid) ? ' checked' : '') +
                                ' onchange="toggleMonitorSid(' + jsArg(i.sid) + ', this.checked)">' +
                            '<span class="switch"></span>' +
                        '</label>' +
                        // 红框位置：sid 行右端的 CDP 信息入口，点它不切换当前实例。
                        (cdpInfoUrl
                            ? '<button class="inst-cdp-link"' +
                                ' title="浏览器版本、UA、WS 地址等 CDP 信息"' +
                                ' data-i18n-title="浏览器版本、UA、WS 地址等 CDP 信息"' +
                                ' onclick="event.stopPropagation(); openCdpInfo(' + jsArg(i.sid) + ')">' +
                                '<span data-i18n="CDP 信息 ↗">CDP 信息 ↗</span></button>'
                            : '') +
                    '</div>' +
                    '<div class="meta">' + statusBadge(i) + kernelBadge(i) + profileBadge(i) +
                        (i.host && i.host !== CDMP_CONST.HOST_LOCAL
                            ? (instancePanelBase(i)
                                ? '<a class="badge host badge-host-link"' +
                                    ' href="' + esc(instancePanelBase(i) + "/") + '"' +
                                    ' target="_blank" rel="noopener"' +
                                    ' title="在新标签页打开 ' + esc(i.host_name || i.host) +
                                    ' 的面板" onclick="event.stopPropagation()">' +
                                    esc(i.host_name || i.host) + ' ↗</a>'
                                : '<span class="badge host">' + esc(i.host_name || i.host) + '</span>')
                            : '') +
                        '<span>CDP ' + esc(i.debug_port || "-") + '</span>' +
                    '</div>' +
                '</div>';
            };
            return '<section class="inst-group' + (groupsCollapsed[key] ? ' collapsed' : '') + '"' +
                    ' id="group-' + key + '">' +
                '<div class="group-head" onclick="toggleGroup(\'' + key + '\')" title="点击折叠/展开" data-i18n-title="点击折叠/展开">' +
                    '<span class="chev">▾</span>' +
                    // 容器是 data-i18n-raw（防止实例名等用户数据被误翻），静态文案用 data-i18n 显式标记按语言翻译
                    '<span class="gname" data-i18n="' + esc(name) + '">' + esc(name) + '</span>' +
                    '<span class="gcount">' + items.length + '</span>' +
                    '<span class="gspacer"></span>' +
                    actionBtn +
                '</div>' +
                '<div class="group-body">' +
                    (items.length ? items.map(row).join("")
                        : '<div class="side-empty" data-i18n="' + esc(emptyText) + '">' + esc(emptyText) + '</div>') +
                '</div>' +
            '</section>';
        }

        // 详情栏位于 data-i18n-raw 容器（含实例名 / 备注 / 地址等运行时数据），
        // 其中静态文案不会自动翻译，需逐个挂 data-i18n / data-i18n-title 显式标记。
        // 返回可直接拼进标签属性的字符串；label / tip 为中文原文，同时用作词典 key。
        function i18nA(label, tip) {
            return (label ? ' data-i18n="' + esc(label) + '"' : '') +
                (tip ? ' data-i18n-title="' + esc(tip) + '"' : '');
        }

        function render() {
            // 排序：本机在前、远端主机在后，各自按创建时间倒序（最新在前）。
            const all = Object.values(instances).sort((a, b) => {
                const ha = (a.host && a.host !== CDMP_CONST.HOST_LOCAL) ? 1 : 0;
                const hb = (b.host && b.host !== CDMP_CONST.HOST_LOCAL) ? 1 : 0;
                if (ha !== hb) return ha - hb;
                return (b.created_at || 0) - (a.created_at || 0);
            });
            // 标签页标题带运行中数量：切去别的标签时也能看出还有浏览器在跑。
            try {
                const runningN = all.filter(i => i.status === CDMP_CONST.STATUS_RUNNING).length;
                document.title = (runningN ? "(" + runningN + ") " : "") + "CDP Browser Manager";
            } catch (e) {}
            renderHostFilter(all);
            const list = all.filter(i =>
                (hostFilter === "all" ||
                 (hostFilter === CDMP_CONST.HOST_LOCAL
                     ? (!i.host || i.host === CDMP_CONST.HOST_LOCAL)
                     : i.host === hostFilter)) &&
                matchesInstanceSearch(i)
            );
            $("sideStat").textContent = hostFilter === "all"
                ? list.length
                : list.length + "/" + all.length;

            if (!list.some(i => i.sid === selectedSid)) {
                const first = list.find(i => i.status === CDMP_CONST.STATUS_RUNNING) || list[0];
                selectedSid = first ? first.sid : null;
                saveLastView();
            }

            // 按用户目录模式分两组：临时实例 / 持久目录实例。筛选后各自独立计数。
            const tempList = list.filter(i => i.profile_mode !== "persistent");
            const persistList = list.filter(i => i.profile_mode === "persistent");
            const busyAttr = busy ? ' disabled' : '';
            // 每组都放「新建 + 停止」两个图标，且只作用于本组：临时组不碰持久实例，反之亦然。
            const groupBtns = (key, name) => {
                // 图标按钮没有可见文字：aria-label / title 都要按当前语言翻译（data-i18n-* 显式标记）
                const createLabel = "新建" + name;
                const stopLabel = "停止" + name;
                const stopTitle = stopLabel + "（默认全选，可勾选）";
                return '<button class="grp-btn btn-primary" data-grp-action="create"' + busyAttr +
                    ' aria-label="' + esc(createLabel) + '" data-i18n-aria-label="' + esc(createLabel) + '"' +
                    ' title="' + esc(createLabel) + '" data-i18n-title="' + esc(createLabel) + '"' +
                    ' onclick="event.stopPropagation(); openCreate(\'' + key + '\')">' +
                    '<svg class="ico"><use href="#i-plus"/></svg></button>' +
                '<button class="grp-btn btn-danger" data-grp-action="stop"' + busyAttr +
                    ' aria-label="' + esc(stopLabel) + '" data-i18n-aria-label="' + esc(stopLabel) + '"' +
                    ' title="' + esc(stopTitle) + '" data-i18n-title="' + esc(stopTitle) + '"' +
                    ' onclick="event.stopPropagation(); openStopDialog(\'' + key + '\')">' +
                    '<svg class="ico"><use href="#i-stop"/></svg></button>';
            };
            // 远端主机拉取失败 / 本机目录读取失败必须显式可见，不能静默少一批实例。
            const listErrors = (typeof hostErrors !== "undefined" ? hostErrors : []) || [];
            const listErrorHtml = listErrors.map(h =>
                '<div class="side-empty host-error" title="' + esc(h.error || "") + '">⚠ 主机「' +
                esc(h.name || h.host || "未知") + '」的实例列表无法获取：' +
                esc(String(h.error || "未知错误").slice(0, 120)) + '（该主机实例未显示）</div>').join("");
            const profilesErrorHtml = (typeof profilesError !== "undefined" && profilesError)
                ? '<div class="side-empty host-error" title="' + esc(profilesError) +
                  '">⚠ 持久目录读取失败：' + esc(String(profilesError).slice(0, 120)) + '</div>'
                : '';
            $("instanceList").innerHTML =
                listErrorHtml + profilesErrorHtml +
                renderInstGroup("temp", "临时实例", tempList,
                    groupBtns("temp", "临时实例"),
                    hostFilter === "all" ? "暂无临时实例 · 点 + 新建" : "该主机暂无临时实例") +
                renderInstGroup("persist", "持久实例", persistList,
                    groupBtns("persist", "持久实例"),
                    hostFilter === "all" ? "暂无持久实例 · 点 + 新建" : "该主机暂无持久实例");
            // #instanceList 是 data-i18n-raw 容器，observer 对新插入节点整体跳过；
            // 这里显式走一遍，把分组标题/空态/按钮的 data-i18n* 标记按当前语言翻译。
            if (typeof i18nWalk === "function") i18nWalk($("instanceList"));

            // 持久目录：本机 + 各远端主机合并展示。排序与实例一致——本机在前、
            // 远端在后，各自按创建时间倒序；同样受顶部主机筛选器约束。
            const allProfiles = profiles.map(p => Object.assign({}, p, { host: CDMP_CONST.HOST_LOCAL }))
                .concat(remoteProfiles);
            const shownProfiles = allProfiles.filter(p =>
                hostFilter === "all" ||
                (hostFilter === CDMP_CONST.HOST_LOCAL ? p.host === CDMP_CONST.HOST_LOCAL : p.host === hostFilter)
            ).sort((a, b) => {
                const ha = a.host === CDMP_CONST.HOST_LOCAL ? 0 : 1;
                const hb = b.host === CDMP_CONST.HOST_LOCAL ? 0 : 1;
                if (ha !== hb) return ha - hb;
                return String(b.created || "").localeCompare(String(a.created || ""));
            });
            $("profileStat").textContent = hostFilter === "all"
                ? shownProfiles.length
                : shownProfiles.length + "/" + allProfiles.length;
            // 拉取失败的远端主机单独标注，别让用户把「离线/未授权」误当成「没目录」。
            const offlineHosts = (hosts || []).filter(h =>
                h.id !== CDMP_CONST.HOST_LOCAL && remoteProfileFail[h.id] &&
                (hostFilter === "all" || hostFilter === h.id));
            const offlineHint = offlineHosts.length
                ? '<div class="side-empty profile-offline" title="' +
                    esc(offlineHosts.map(h => h.name || h.id).join("、")) + '">⚠ ' +
                    offlineHosts.length + ' 台主机目录无法获取（离线/未授权）</div>'
                : '';
            if (!shownProfiles.length) {
                const emptyTxt = offlineHosts.length
                    ? esc(offlineHosts[0].name || offlineHosts[0].id) + ' 目录无法获取（主机离线/未授权）'
                    : (hostFilter === "all" ? "暂无持久目录" : "该主机暂无持久目录");
                $("profileList").innerHTML =
                    '<div class="side-empty"' +
                    (offlineHosts.length ? '' : ' data-i18n="' + esc(emptyTxt) + '"') + '>' +
                    emptyTxt + '</div>';
            } else {
                $("profileList").innerHTML = shownProfiles.map(p =>
                    '<div class="profile-item">' +
                        '<span class="pname" title="' + esc(p.volume) + '">' + esc(p.name) + '</span>' +
                        (p.host === CDMP_CONST.HOST_LOCAL
                            ? ''
                            : '<span class="badge host" title="' + esc(p.volume) + '">' +
                                esc(p.host_name || p.host) + '</span>') +
                        (p.used_by
                            ? '<span class="badge running badge-jump" title="点击定位到占用该目录的实例 ' +
                                esc(p.used_by) + '" onclick="jumpToInstance(' + jsArg(p.used_by) + ')">' +
                                '<span data-i18n="使用中 ↗">使用中 ↗</span></span>'
                            : '<button class="btn-danger btn-mini" onclick="deleteProfile(' +
                                jsArg(p.name) + ', ' + jsArg(p.host) + ')" data-i18n="删除">删除</button>') +
                        (p.host !== CDMP_CONST.HOST_LOCAL
                            ? '<button class="btn-mini" title="复制该目录到本机" onclick="openImportProfile(' +
                                jsArg(p.host) + ', ' + jsArg(p.name) + ')" data-i18n="导入">导入</button>'
                            : '') +
                    '</div>'
                ).join("") + offlineHint;
            }
            if (typeof i18nWalk === "function") i18nWalk($("profileList"));

            const sel = selectedSid ? instances[selectedSid] : null;
            if (!sel) {
                $("detail").innerHTML = "";
            } else {
                const cdp = sel.cdp_addr_proxy || sel.cdp_addr ||
                    (location.hostname + "/" + sel.debug_port);
                // 新后端同时给出同源代理与旧直连字段时，两种地址都列出来，方便分别复制
                const cdpProxyFull = sel.cdp_http_proxy || "";
                const cdpDirectFull = sel.cdp_http || "";
                const mode = effectiveMode(sel);
                const headless = isHeadless(sel);
                // CDP 端点统一基于对应主机的代理地址（远端实例也走代理，不暴露容器内网）。
                // 同源地址优先；旧后端无 proxy 字段时回退到旧字段（直连格式）。
                const cdpRoot = (sel.cdp_http_proxy || sel.cdp_http ||
                    (location.origin + "/" + sel.debug_port)).replace(/\/$/, "");
                const versionUrl = cdpRoot + "/json/version";
                const pinfo = sel.profile_mode === "persistent"
                    ? '<span class="kv"><span' + i18nA("目录") + '>目录</span> <b>' + esc(sel.profile_name) + '</b></span>'
                    : '';
                const noteInfo = sel.note
                    ? '<span class="kv" title="' + esc(sel.note) + '"><span' + i18nA("备注") + '>备注</span> <b>' + esc(sel.note) + '</b></span>'
                    : '';
                // 启动层时区（创建时指定，非默认时展示，便于核对 JS Date / 日志时间）。
                const tzInfo = sel.timezone
                    ? '<span class="kv" title="启动层注入的 TZ 环境变量，创建后不可更改"' +
                        ' data-i18n-title="启动层注入的 TZ 环境变量，创建后不可更改"' +
                        '><span' + i18nA("时区") + '>时区</span> <b>' + esc(sel.timezone) + '</b></span>'
                    : '';
                // 点档位即全局热改：对所有主机所有运行实例生效，服务端记住选择。
                const vncInfo = !headless
                    ? '<span class="kv"><span' + i18nA("VNC 刷新") + '>VNC 刷新</span> ' +
                        '<select class="vnc-sel" title="全局档位，对所有实例生效；切换即刻热改，无需重建"' +
                        ' data-i18n-title="全局档位，对所有实例生效；切换即刻热改，无需重建"' +
                        ' onchange="setVncRefresh(this.value)">' +
                        Object.keys(VNC_REFRESH_LABELS).map(k =>
                            '<option value="' + k + '"' + (k === vncRefresh ? ' selected' : '') +
                            ' data-i18n="' + esc(VNC_REFRESH_LABELS[k]) + '">' +
                            VNC_REFRESH_LABELS[k] + '</option>'
                        ).join('') + '</select></span>'
                    : '';
                const qseg =
                    '<span class="seg qseg" title="全局画质档位，对所有实例生效"' +
                        ' data-i18n-title="全局画质档位，对所有实例生效">' +
                        CDMP_CONST.QUALITY_VALUES.map(k =>
                            '<button class="' + (settings.quality === k ? "on" : "") + '"' +
                            ' title="' + QUALITY_LABELS[k] + '"' +
                            ' data-i18n-title="' + esc(QUALITY_LABELS[k]) + '"' +
                            ' data-i18n="' + esc(QUALITY_LABELS[k]) + '"' +
                            ' onclick="setQuality(\'' + k + '\')">' + QUALITY_LABELS[k] + '</button>'
                        ).join('') +
                    '</span>';
                // 抓屏方式只在「抓屏」模式下有意义：Cast 变化推帧 / Snap 定时截图。
                const cm = settings.captureMode === CDMP_CONST.CAPTURE_SNAP ? CDMP_CONST.CAPTURE_SNAP : CDMP_CONST.CAPTURE_CAST;
                const capseg = mode !== CDMP_CONST.PREVIEW_CAST ? '' :
                    '<span class="seg qseg" title="全局抓屏方式：Cast 变化推帧，Snap 定时截图"' +
                        ' data-i18n-title="全局抓屏方式：Cast 变化推帧，Snap 定时截图">' +
                        CDMP_CONST.CAPTURE_VALUES.map(k => {
                            const capTip = k === CDMP_CONST.CAPTURE_CAST ? "变化推帧 + 定时保底，最跟手" : "纯定时截图，帧率固定";
                            return '<button class="' + (cm === k ? "on" : "") + '"' +
                                ' title="' + capTip + '" data-i18n-title="' + esc(capTip) + '"' +
                                ' onclick="setCaptureMode(\'' + k + '\')">' + CAPTURE_LABELS[k] + '</button>';
                        }).join('') +
                    '</span>' +
                    // 两模式共用定时节奏：Snap 是抓帧间隔，Cast 是保底心跳（变化推帧更快）。
                    '<span class="seg qseg" title="定时抓帧节奏：Snap 的抓图间隔 / Cast 的保底心跳，全局生效"' +
                        ' data-i18n-title="定时抓帧节奏：Snap 的抓图间隔 / Cast 的保底心跳，全局生效">' +
                        CDMP_CONST.SNAP_RATES.map(k => {
                            const rateTip = "每 " + ({ fast: "0.2", normal: "0.5", eco: "1" }[k]) + " 秒抓一帧";
                            return '<button class="' + (settings.snapRate === k ? "on" : "") + '"' +
                                ' title="' + rateTip + '" data-i18n-title="' + esc(rateTip) + '"' +
                                ' data-i18n="' + esc(SNAP_RATE_LABELS[k]) + '"' +
                                ' onclick="setSnapRate(\'' + k + '\')">' + SNAP_RATE_LABELS[k] + '</button>';
                        }).join('') + '</span>';
                const qhintText = qualityHint(mode, settings.quality, cm, settings.snapRate);
                const seg =
                    '<span class="seg">' +
                        '<button class="' + (mode === CDMP_CONST.PREVIEW_VNC ? "on" : "") + '"' +
                            (headless ? ' disabled title="无头实例无 VNC" data-i18n-title="无头实例无 VNC"' : '') +
                            ' data-i18n="完整浏览器"' +
                            ' onclick="setPreview(\'vnc\')">完整浏览器</button>' +
                        '<button class="' + (mode === CDMP_CONST.PREVIEW_CAST ? "on" : "") + '"' +
                            ' data-i18n="抓屏"' +
                            ' onclick="setPreview(\'cast\')">抓屏</button>' +
                    '</span>' + qseg + capseg +
                    '<span class="qhint"' + i18nA(qhintText) + '>' + esc(qhintText) + '</span>';
                // 常用 CDP 端点快捷链接：版本 / 标签 / 协议 / 文档。
                // VNC 直达与 noVNC 画面两个链接已移除——VNC 画面入口由详情栏那个
                // 随模式变化的「VNC画面 ↗」按钮承担，不在快捷链接区重复。
                const cdpLinks = [
                    { label: "版本信息 ↗", url: versionUrl,
                      tip: "浏览器版本与浏览器级 webSocketDebuggerUrl，脚本连接入口" },
                    { label: "标签列表 ↗", url: cdpRoot + "/json/list",
                      tip: "所有标签的 id / url / 页面级 webSocketDebuggerUrl" },
                    { label: "协议定义 ↗", url: cdpRoot + "/json/protocol",
                      tip: "完整 CDP 协议 JSON，文件较大，打开会慢" },
                ];
                cdpLinks.push({ label: "协议文档 ↗",
                    url: "https://chromedevtools.github.io/devtools-protocol/",
                    tip: "Chrome DevTools Protocol 官方文档（新窗口）" });
                const endpointLinks = cdpLinks.filter(l => l.url).map(l =>
                    '<a class="lk" href="' + esc(l.url) + '" target="_blank" rel="noopener"' +
                    i18nA(l.label, l.tip) + '>' + esc(l.label) + '</a>'
                ).join('');
                const toolLinkDefs = [
                    { label: "复制浏览器 WS", tip: "读取版本信息并复制浏览器级 webSocketDebuggerUrl，脚本连接常用",
                      fn: "copyBrowserWs()" },
                    { label: "复制当前页 WS", tip: "复制当前选中标签的页面级 webSocketDebuggerUrl，操作具体页面用",
                      fn: "copyCurrentPageWs()" },
                    { label: "Python 代码", tip: "打开脚本代码生成面板：pydoll / websocket-client / Playwright / nodriver / DrissionPage，自动附带 API_KEY",
                      fn: "openSnippet()" },
                    { label: "开发者工具", tip: "打开同屏开发者工具：左侧浏览器画面 + 右侧原生 DevTools（F12 同款，支持复制 cURL / Python）",
                      fn: "openDev()" },
                    { label: "低暴露抓包", tip: "打开低暴露抓包：只订阅 Network 域，不启用 Runtime / Console，附带暴露度体检",
                      fn: "openQuiet()" },
                ];
                const toolLinks = toolLinkDefs.map(l =>
                    '<button class="lk" onclick="' + l.fn + '"' + i18nA(l.label, l.tip) + '>' +
                    esc(l.label) + '</button>'
                ).join('');
                const linksHtml = '<div class="detail-links">' +
                    '<span class="lk-group"><span class="lk-label"' + i18nA("CDP 端点") + '>CDP 端点</span>' + endpointLinks + '</span>' +
                    '<span class="lk-group"><span class="lk-label"' + i18nA("工具") + '>工具</span>' + toolLinks + '</span>' +
                    '</div>';
                // 手机端默认收起 CDP 端点与工具链接，画面区不被挤到首屏外；点「端点与工具」再展开。
                // 桌面端 CSS 隐藏该按钮、始终全展开。
                const detailEl = $("detail");
                detailEl.classList.toggle("mobile-compact", !detailMoreOpen);
                $("detail").innerHTML =
                    '<div class="detail-main">' +
                        '<span class="detail-identity">' +
                            (sel.name
                                ? '<span class="inst-name" title="' + esc(sel.sid) + '">' + esc(sel.name) + '</span>' +
                                  '<span class="sid sid-short">' + esc(sel.sid.slice(0, 8)) + '</span>'
                                : '<span class="sid">' + esc(sel.sid.slice(0, 8)) + '</span>') +
                            '<button class="lk meta-edit-btn" onclick="openMetaEdit(' + jsArg(sel.sid) + ')"' +
                                i18nA("重命名", "修改实例的显示名与备注") + '>重命名</button>' +
                            statusBadge(sel) + kernelBadge(sel) + profileBadge(sel) +
                        '</span>' +
                        '<span class="detail-connection">' +
                            '<span class="kv"><span' + i18nA(cdpProxyFull ? "CDP(域名)" : "CDP") + '>' +
                                (cdpProxyFull ? "CDP(域名)" : "CDP") + '</span>' +
                                ' <b id="cdpVal">' + esc(cdp) + '</b>' +
                                '<button class="copy" onclick="copyCdp(\'domain\')"' + i18nA("复制") + '>复制</button></span>' +
                            (cdpProxyFull && cdpDirectFull
                                ? '<span class="kv"><span' + i18nA("CDP(直连)") + '>CDP(直连)</span>' +
                                    ' <b>' + esc(sel.cdp_addr || cdpDirectFull) + '</b>' +
                                    '<button class="copy" onclick="copyCdp(\'direct\')"' + i18nA("复制") + '>复制</button></span>'
                                : '') +
                        '</span>' +
                        '<span class="spacer"></span>' +
                        seg +
                        // 只留一个画面按钮：文字与点击都跟当前模式走（VNC / 抓屏），不再有下拉。
                        (mode === CDMP_CONST.PREVIEW_VNC && vncUrl(sel)
                            ? '<button class="btn-mini" onclick="openVncPage()"' +
                                i18nA("VNC画面 ↗", "在新窗口打开该实例的 VNC 画面") + '>VNC画面 ↗</button>'
                            : '<button class="btn-mini" onclick="openCastPage()"' +
                                i18nA("抓屏画面 ↗", "在新窗口打开该实例的抓屏画面") + '>抓屏画面 ↗</button>') +
                        '<button class="btn-mini detail-more-btn" onclick="toggleDetailMore()"' +
                            ' aria-expanded="' + (detailMoreOpen ? "true" : "false") + '"' +
                            i18nA(detailMoreOpen ? "收起详情" : "展开详情", "展开/收起 CDP 地址、画质、抓屏方式与端点工具") + '>' +
                            (detailMoreOpen ? "收起详情" : "展开详情") + '</button>' +
                        '<button class="btn-danger" onclick="stop(' + jsArg(sel.sid) + ')"' + i18nA("停止") + '>停止</button>' +
                    '</div>' +
                    ((pinfo || vncInfo || noteInfo || tzInfo) ? '<div class="detail-meta">' + pinfo + vncInfo + noteInfo + tzInfo + '</div>' : '') +
                    linksHtml;
                // 详情栏整体在 data-i18n-raw 里，重绘后同步翻译显式标记的静态文案
                // （不等 MutationObserver 微任务，也保证测试里 render 后立即可见）。
                if (typeof i18nWalk === "function") i18nWalk($("detail"));
            }

            // 右侧日志抽屉与画面并存：开关决定抽屉是否滑出，画面区独立按实例状态渲染。
            $("logToggle").checked = logsOpen;
            $("logDrawer").classList.toggle("open", logsOpen);
            if (logsOpen) loadLogs();

            // 监控主面板打开时，普通视图整块隐藏，不挂载/重连画面 WS，省资源。
            if (monitorViewOpen) return;
            if (!sel || sel.status !== CDMP_CONST.STATUS_RUNNING) {
                clearFrame();
                $("frameWrap").style.display = "none";
                $("viewerEmpty").style.display = "flex";
            } else {
                $("viewerEmpty").style.display = "none";
                if (frameSid !== sel.sid) mountFrame(sel);
            }
        }

        function selectSid(sid) {
            if (selectedSid === sid) return;
            selectedSid = sid;
            saveLastView();
            render();
        }

        // 手机端详情栏「端点与工具」展开/收起。详情栏每次 render 都会重绘，
        // 状态记在全局变量里；展开后切实例、刷新列表都保持展开，直到用户再次收起。
        function toggleDetailMore() {
            detailMoreOpen = !detailMoreOpen;
            render();
        }

        // 从持久目录的「使用中」徽标跳到占用它的实例：实例可能属于别的主机、
        // 当前筛选/折叠状态会把它藏起来，这里一次性切好筛选、展开分组、选中并滚动定位。
        function jumpToInstance(sid) {
            const inst = (instances || {})[sid];
            if (!inst) { toast("该实例已不存在或尚未加载", "error"); return; }
            const owner = (inst.host && inst.host !== CDMP_CONST.HOST_LOCAL) ? inst.host : CDMP_CONST.HOST_LOCAL;
            if (hostFilter !== "all" && hostFilter !== owner) {
                hostFilter = owner; saveHostFilter();
            }
            const gkey = inst.profile_mode === "persistent" ? "persist" : "temp";
            if (groupsCollapsed[gkey]) { groupsCollapsed[gkey] = false; saveGroups(); }
            selectedSid = sid;
            saveLastView();
            render();
            const el = document.querySelector('.item[data-sid="' + sid + '"]');
            if (el && el.scrollIntoView) el.scrollIntoView({ block: "nearest", behavior: "smooth" });
        }

        // 实例的 CDP 根地址：代理优先，远端实例也走代理。
        function cdpRootOf(i) {
            return ((i && (i.cdp_http_proxy || i.cdp_http ||
                (location.origin + "/" + i.debug_port))) || "").replace(/\/$/, "");
        }
        // 统一复制入口：剪贴板不可用时退回 textarea 选中复制。
        async function copyTextValue(text, label) {
            if (!text) return;
            try { await navigator.clipboard.writeText(text); }
            catch (e) {
                const ta = document.createElement("textarea");
                ta.value = text; document.body.appendChild(ta); ta.select();
                let ok = false;
                try { ok = document.execCommand("copy"); } catch (_) { ok = false; }
                document.body.removeChild(ta);
                if (!ok) { toast("复制失败，请手动选中复制", "error"); return; }
            }
            toast("已复制" + (label ? " " + label : ""), "ok");
        }

        async function copyCdp(kind) {
            const sel = selectedSid ? instances[selectedSid] : null;
            if (!sel) return;
            // domain: 完整同源 URL（https://域名/端口），域名访问下可直接连接；
            // direct: 旧格式 http://主机:端口，给老项目/局域网直连用。
            const text = kind === "direct"
                ? (sel.cdp_http || "")
                : (sel.cdp_http_proxy || (location.origin + "/" + sel.debug_port));
            if (!text || (!sel.cdp_http_proxy && !sel.debug_port)) {
                toast("该实例暂无可用连接地址", "error"); return;
            }
            const label = kind === "direct" ? "CDP 直连地址" : "CDP 域名地址";
            try {
                await navigator.clipboard.writeText(text);
                toast("已复制 " + label + ": " + text, "ok");
            } catch (e) {
                const ta = document.createElement("textarea");
                ta.value = text;
                document.body.appendChild(ta);
                ta.select();
                let ok = false;
                try { ok = document.execCommand("copy"); } catch (e) { ok = false; }
                document.body.removeChild(ta);
                if (!ok) { toast("复制失败，请手动选中复制", "error"); return; }
                toast("已复制 " + label, "ok");
            }
        }

        // 详情栏「VNC 画面」：在新窗口打开当前实例的 noVNC 画面地址，
        // 跟随当前画质/缩放设置；无头实例没有 VNC 服务，按钮不渲染。
        function openVncPage() {
            const sel = currentSel();
            if (!sel || isHeadless(sel)) return;
            const url = vncUrl(sel);
            if (!url) { toast("该实例没有可用的 VNC 地址"); return; }
            window.open(url, "_blank", "noopener");
        }
        // 「抓屏画面」打开独立抓屏页 /cast?sid=..&tid=..（纯画面 + 简易导航条，像 vnc_lite 一样直接访问）。
        // 远端实例跳到那台主机自己的面板（跟「远程」列表的地址跳转一致，不经本机代理）。
        function openCastPage() {
            const sel = currentSel();
            if (!sel) return;
            const q = "?sid=" + encodeURIComponent(sel.sid) +
                (castState && castState.sid === sel.sid && castState.tid
                    ? "&tid=" + encodeURIComponent(castState.tid) : "");
            const base = instancePanelBase(sel) || location.origin;
            window.open(base + "/cast" + q, "_blank", "noopener");
        }

        // 从版本信息读取浏览器级 webSocketDebuggerUrl 并复制（脚本连接常用入口）。
        async function copyBrowserWs() {
            const sel = currentSel();
            if (!sel) return;
            const base = (sel.cdp_http_proxy || sel.cdp_http || "").replace(/\/$/, "");
            if (!base) { toast("没有可用的 CDP 地址"); return; }
            try {
                const data = await cdpFetch(base + "/json/version");
                const ws = data.webSocketDebuggerUrl || "";
                if (!ws) throw new Error("版本信息里没有 webSocketDebuggerUrl");
                try { await navigator.clipboard.writeText(ws); }
                catch (e2) {
                    const ta = document.createElement("textarea");
                    ta.value = ws; document.body.appendChild(ta); ta.select();
                    document.execCommand("copy"); document.body.removeChild(ta);
                }
                toast("已复制浏览器 WS 地址", "ok");
            } catch (e) {
                // 远端主机跨源代理可能取不到；引导从「版本信息」页手动复制。
                toast("自动复制失败（" + e.message + "），可在「版本信息」页手动复制", "error");
            }
        }

        // ---- CDP 信息弹窗：结构化展示版本信息，不必读原始 JSON ----
        let cdpInfoSid = "";
        let cdpInfoGen = 0;   // 刷新代数：异步补页面 UA 时防止写回已过期的弹窗内容
        async function openCdpInfo(sid) {
            const i = instances[sid || selectedSid];
            if (!i) return;
            cdpInfoSid = i.sid;
            const host = i.host && i.host !== CDMP_CONST.HOST_LOCAL ? " · " + (i.host_name || i.host) : "";
            $("cdpInfoSid").textContent = i.sid.slice(0, 8) + host;
            $("cdpInfoMask").classList.add("open");
            await refreshCdpInfo();
        }
        function closeCdpInfo() { $("cdpInfoMask").classList.remove("open"); }
        async function refreshCdpInfo() {
            const i = instances[cdpInfoSid];
            if (!i) return;
            const gen = ++cdpInfoGen;
            const body = $("cdpInfoBody");
            body.textContent = "加载中…";
            try {
                const d = await cdpFetch(cdpRootOf(i) + "/json/version");
                // Browser / User-Agent 是浏览器进程级原始值（/json/version 写死，
                // 没有 CDP 命令能覆盖），页面伪装改不到它——标注「原始」避免误读成
                // 伪装失败。真正反映反爬所见的是下面异步读的「页面 UA」。
                const rows = [
                    ["浏览器·原始", d.Browser, "浏览器进程原始身份，CDP 写死、网站读不到"],
                    ["协议版本", d["Protocol-Version"], ""],
                    ["UA·原始", d["User-Agent"], "浏览器进程原始 User-Agent，网站读不到"],
                    ["V8 版本", d["V8-Version"], ""],
                    ["Blink", d["WebKit-Version"], ""],
                    ["浏览器 WS", d.webSocketDebuggerUrl, ""],
                ];
                body.innerHTML = rows.map(([k, v, tip]) =>
                    '<div class="cdp-info-row"><span class="k"' + (tip ? ' title="' + esc(tip) + '"' : '') + '>' + esc(k) + '</span>' +
                    '<span class="v">' + esc(v || "—") + '</span>' +
                    (v ? '<button class="btn-mini" onclick="copyTextValue(' + jsArg(v) + ',' + jsArg(k) + ')">复制</button>' : '') +
                    '</div>'
                ).join("") +
                '<div class="cdp-info-row"><span class="k" title="网站 JS 读到的 navigator.userAgent，身份伪装作用在这里">' +
                '页面 UA</span><span class="v" id="cdpPageUa">读取中…</span></div>';
                // 页面 UA 走实例级 API（/cmd 的 Runtime.evaluate 已在后端白名单），
                // scopeUrl 自动给远端实例加 /remote/<host> 前缀，同源继承密钥。
                refreshPageUa(i.sid, gen);
            } catch (e) {
                body.innerHTML = '<div class="hint">读取失败：' + esc(e.message) +
                    '。远端主机跨源时可能取不到，可到「版本信息」页手动复制。</div>';
            }
        }
        // 用任一 page 标签读 navigator.userAgent，标出伪装是否真的生效。
        async function refreshPageUa(sid, gen) {
            const set = (text) => {
                if (gen !== cdpInfoGen) return;
                const el = $("cdpPageUa");
                if (el) el.textContent = text;
            };
            try {
                const tl = await api("/api/instance/" + encodeURIComponent(sid) + "/targets");
                if (gen !== cdpInfoGen) return;
                const pages = (tl.targets || []).filter(t => t.type === "page");
                const tid = pages[0] && pages[0].id;
                if (!tid) { set("（该实例没有可用标签页）"); return; }
                const r = await api("/api/instance/" + encodeURIComponent(sid) + "/cmd", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({
                        target_id: tid,
                        method: "Runtime.evaluate",
                        params: { expression: "navigator.userAgent", returnByValue: true },
                    }),
                }, 20000);
                if (gen !== cdpInfoGen) return;
                const ua = r && r.result && r.result.result && r.result.result.value;
                if (!ua || typeof ua !== "string") { set("（读取失败，守护可能未连上 CDP）"); return; }
                const masked = !/HeadlessChrome/i.test(ua);
                set(ua + (masked ? "  [已伪装]" : "  [未伪装]"));
                if (gen !== cdpInfoGen) return;
                const row = $("cdpPageUa") && $("cdpPageUa").parentNode;
                if (row && !row.querySelector("button")) {
                    const btn = document.createElement("button");
                    btn.className = "btn-mini";
                    btn.textContent = "复制";
                    btn.onclick = () => copyTextValue(ua, "页面 UA");
                    row.appendChild(btn);
                }
            } catch (e) {
                set("（读取失败：" + e.message + "）");
            }
        }

        // 当前标签的页面级 WS：代理返回的 /json/list 里 WS 已被后端重写成外网可连地址。
        async function copyCurrentPageWs() {
            const sel = currentSel();
            if (!sel) return;
            const tid = castState && castState.sid === sel.sid ? castState.tid : "";
            if (!tid) { toast("请先选中一个标签"); return; }
            try {
                const list = await cdpFetch(cdpRootOf(sel) + "/json/list");
                const t = (Array.isArray(list) ? list : []).find(x => x.id === tid);
                const ws = t && (t.webSocketDebuggerUrl || t.wssUrl || t.wsUrl);
                if (!ws) throw new Error("没找到当前标签的 WS 地址");
                await copyTextValue(ws, "当前页 WS 地址");
            } catch (e) {
                toast("复制失败（" + e.message + "），可在「标签列表」页手动复制", "error");
            }
        }

        // ---- 脚本代码生成弹窗（类 curlconverter）：选库实时生成连接代码 ----
        // 各库的 code(ws) 都基于「浏览器级 WS + 已附 API_KEY」，粘贴即可连当前实例。
        const SNIPPET_LIBS = [
            {
                key: "pydoll", label: "pydoll", sub: "纯 Python · 无 Node",
                install: "pip install pydoll-python",
                note: "✅ 已验证：connect(ws) 直接吃带 key 的完整 WS 地址，无需 WebDriver/Node。close() 只断开连接、不关浏览器（别用 stop()）。它的 Playwright 兼容层支持改一行 import 复用你现有的 Playwright 脚本。",
                code: function (ws) {
                    return '# ' + this.install + '\nfrom pydoll.sync import Chrome\n\nWS = ' + JSON.stringify(ws) + '\n\nbrowser = Chrome()\ntab = browser.connect(WS)   # 返回第一个已打开的标签\nprint(tab.title)\ntab.go_to("https://example.com")\nbrowser.close()   # 只断开连接，不要 stop()\n';
                }
            },
            {
                key: "websocket", label: "websocket-client", sub: "零依赖 · 裸 CDP",
                install: "pip install websocket-client",
                note: "✅ 零依赖、最稳：裸 WebSocket + 手写 CDP，唯一确定能直接连带 key 的地址。命令 id / 事件队列要自己管理。",
                code: function (ws) {
                    return '# ' + this.install + '\nimport json, websocket\n\nWS = ' + JSON.stringify(ws) + '\n\nws = websocket.create_connection(WS)\nws.send(json.dumps({"id": 1, "method": "Target.getTargets"}))\nprint(ws.recv())\nws.close()\n';
                }
            },
            {
                key: "playwright", label: "Playwright Python", sub: "主流 · 跨平台",
                install: "pip install playwright",
                note: "⚠️ 需实测：官方 connect_over_cdp 通常吃 http://host:port（它会自己去拉 /json/version）。这里喂的是带 key 的路径式 wss，可能要改成 CDP(域名) 根地址再试；CDP 附加模式的部分 API（如 console、pdf）保真度低于原生连接。",
                code: function (ws) {
                    return '# ' + this.install + '\nfrom playwright.sync_api import sync_playwright\n\nWS = ' + JSON.stringify(ws) + '\n\nwith sync_playwright() as p:\n    browser = p.chromium.connect_over_cdp(WS)\n    ctx = browser.contexts[0]\n    page = ctx.pages[0]\n    print(page.title())\n    page.goto("https://example.com")\n    browser.close()   # 只断开连接，不关浏览器\n';
                }
            },
            {
                key: "nodriver", label: "nodriver", sub: "异步 · 反检测",
                install: "pip install nodriver",
                note: "⚠️ 需实测：nodriver 主要设计给自己启动浏览器，也能连已有调试会话，但连「带 key 的路径式 wss」没有可靠先例。若 connect 不支持该地址，需改用 SSH 隧道把远端 9222 转到本地再连。",
                code: function (ws) {
                    return '# ' + this.install + '\nimport nodriver as uc\n\nWS = ' + JSON.stringify(ws) + '\n\nasync def main():\n    browser = await uc.connect(WS)   # ⚠️ 若报错，改用本地端口转发后的地址\n    page = await browser.get("https://example.com")\n    print(await page.get_content())\n    browser.stop()\n\nuc.loop().run_until_complete(main())\n';
                }
            },
            {
                key: "drission", label: "DrissionPage", sub: "国产 · 语法极简",
                install: "pip install DrissionPage",
                note: "⚠️ 需实测：DrissionPage 用 addr=host:port 连浏览器，不认带 key 的路径式 wss，也没有 key 参数。要连本面板的实例，需先把 CDP 端口通过 SSH 隧道转到本地（且不启用 API_KEY）。商用需作者授权。",
                code: function (ws) {
                    return '# ' + this.install + '\nfrom DrissionPage import Chromium\n\n# ⚠️ DrissionPage 只认 host:port，不认带 key 的 wss；\n# 请先做端口转发：ssh -L 9222:127.0.0.1:9222 user@host\nbrowser = Chromium(addr="127.0.0.1:9222")\ntab = browser.latest_tab\nprint(tab.title)\n';
                }
            }
        ];
        let snippetLibKey = "pydoll";
        let snippetSid = "";
        // 代码区占位文本（与真实生成代码区分；真实代码首行是 "# pip install ..."，
        // 不能用 startsWith("# ") 判断"未生成"，否则永远复制不了生成的代码）。
        const SNIPPET_PLACEHOLDER =
            "# 正在读取 WS 地址，或读取失败——可手动粘贴 webSocketDebuggerUrl 到上方";

        function openSnippet() {
            const sel = currentSel();
            if (!sel) { toast("请先选中一个实例"); return; }
            snippetSid = sel.sid;
            const host = sel.host && sel.host !== CDMP_CONST.HOST_LOCAL ? " · " + (sel.host_name || sel.host) : "";
            $("snippetSid").textContent = sel.sid.slice(0, 8) + host;
            $("snippetMask").classList.add("open");
            $("snippetWs").value = "读取中…";
            renderSnippetLibs();
            selectSnippetLib(snippetLibKey);
            loadSnippetWs();
        }
        function closeSnippet() { $("snippetMask").classList.remove("open"); }

        // 读取当前实例浏览器级 WS，并附上面板保存的 API_KEY。
        async function loadSnippetWs() {
            const sel = instances[snippetSid];
            if (!sel) return;
            try {
                const d = await cdpFetch(cdpRootOf(sel) + "/json/version");
                let ws = d.webSocketDebuggerUrl || "";
                if (!ws) throw new Error("版本信息里没有 webSocketDebuggerUrl");
                $("snippetWs").value = keyQuery(ws);
                renderSnippetCode();
            } catch (e) {
                $("snippetWs").value = "";
                $("snippetWsHint").textContent = "读取失败：" + e.message +
                    "。可到「版本信息」页手动复制 webSocketDebuggerUrl 粘贴到上方。";
                renderSnippetCode();
            }
        }
        async function copySnippetWs() {
            const ws = $("snippetWs").value.trim();
            if (!ws || ws === "读取中…") { toast("WS 地址还没准备好"); return; }
            await copyTextValue(ws, "WS 地址");
        }
        function renderSnippetLibs() {
            $("snippetLibs").innerHTML = SNIPPET_LIBS.map(l =>
                '<button class="snippet-lib' + (l.key === snippetLibKey ? ' on' : '') + '"' +
                ' onclick="selectSnippetLib(' + jsArg(l.key) + ')">' +
                esc(l.label) + '<small>' + esc(l.sub) + '</small></button>'
            ).join("");
        }
        function selectSnippetLib(key) {
            snippetLibKey = key;
            const lib = SNIPPET_LIBS.find(l => l.key === key) || SNIPPET_LIBS[0];
            $("snippetLibName").textContent = lib.label + " · " + lib.install;
            $("snippetNote").textContent = lib.note;
            renderSnippetLibs();
            renderSnippetCode();
        }
        function renderSnippetCode() {
            const lib = SNIPPET_LIBS.find(l => l.key === snippetLibKey) || SNIPPET_LIBS[0];
            const ws = $("snippetWs").value.trim();
            $("snippetCode").textContent = (ws && ws !== "读取中…")
                ? lib.code(ws)
                : SNIPPET_PLACEHOLDER;
        }
        async function copySnippetCode() {
            const code = $("snippetCode").textContent || "";
            if (!code || code === SNIPPET_PLACEHOLDER) {
                toast("代码还没生成，请先看 WS 地址是否读取成功");
                return;
            }
            await copyTextValue(code, libLabel() + " 连接代码");
        }
        function libLabel() {
            const lib = SNIPPET_LIBS.find(l => l.key === snippetLibKey);
            return lib ? lib.label : "脚本";
        }

        async function deleteProfile(name, host) {
            if (busy) return;
            const isRemote = host && host !== CDMP_CONST.HOST_LOCAL;
            const hostName = isRemote
                ? ((remoteProfiles.find(p => p.host === host && p.name === name) || {}).host_name || host)
                : "";
            const where = isRemote
                ? "（远端主机 " + hostName + " — 删除的是那台主机上的目录）"
                : "";
            if (!await ask("确定删除持久目录「" + name + "」" + where + "？\n其中的登录态、Cookie、浏览数据将永久丢失，无法恢复。", {
                title: "删除持久目录", danger: true, okText: "删除",
            })) return;
            setBusy(true);
            try {
                // 删除前实时复核 used_by：列表里的占用状态是 60 秒前的缓存，远端可能
                // 刚好启动了占用该目录的实例。远端走 /remote/<host>/api/profiles 读
                // 那台主机自己的实例表，本机走 /api/profiles，确保检查的是对应主机。
                const listUrl = isRemote
                    ? "/remote/" + encodeURIComponent(host) + "/api/profiles"
                    : "/api/profiles";
                try {
                    const check = await api(listUrl, {}, 10000);
                    const cur = (check.profiles || []).find(p => p.name === name);
                    if (cur && cur.used_by) {
                        toast((isRemote ? "远端主机 " + hostName + " 的" : "") +
                            "实例 " + String(cur.used_by).slice(0, 8) +
                            " 正在使用该目录，请先停止实例再删除", "error");
                        return;   // 有占用直接拦下，不发 DELETE
                    }
                } catch (e) {
                    // 复核失败（主机离线/鉴权）不阻止删除：后端 remove_profile 仍会
                    // 用实例表挡 409，作为最后一道防线。
                }
                const url = isRemote
                    ? "/remote/" + encodeURIComponent(host) + "/profile/" + encodeURIComponent(name)
                    : "/profile/" + encodeURIComponent(name);
                await api(url, { method: "DELETE" });
                toast(isRemote
                    ? "远端主机 " + hostName + " 的目录「" + name + "」已删除"
                    : "目录「" + name + "」已删除", "ok");
                await load();
                // force：若此刻 60 秒定时器那轮正在跑，排队等它落地后再刷一遍，
                // 避免刚删的目录残留在列表里直到下个刷新周期。只刷对应主机。
                await loadRemoteProfiles(true, isRemote ? host : null);
            } catch (e) {
                toast("删除失败: " + e.message, "error");
            } finally {
                setBusy(false);
            }
        }

        // 导入远端持久目录到本机：默认沿用远端名字，本机同名则提示改名。
        let importCtx = { host: "", source: "" };
        function openImportProfile(host, source) {
            importCtx = { host: host, source: source };
            const hName = ((hosts || []).find(h => h.id === host) || {}).name || host;
            $("importSource").textContent = "远端主机 " + hName + " / 目录「" + source + "」";
            $("importName").value = source;
            checkImportName();
            $("importMask").classList.add("open");
        }
        function closeImportProfile() { $("importMask").classList.remove("open"); }
        function checkImportName() {
            const name = $("importName").value.trim();
            const hint = $("importNameHint");
            const btn = $("btnConfirmImport");
            if (!name) { hint.textContent = "请填写本机目录名。"; hint.className = "hint error"; btn.disabled = true; return; }
            if (!/^[A-Za-z0-9_.-]{1,48}$/.test(name)) {
                hint.textContent = "目录名只能包含字母、数字、下划线、点和短横线（1-48 位）。";
                hint.className = "hint error"; btn.disabled = true; return;
            }
            const dup = (profiles || []).some(p => p.name === name);
            if (dup) {
                hint.textContent = "⚠ 本机已存在同名目录「" + name + "」，导入会失败，请换一个名字。";
                hint.className = "hint error"; btn.disabled = true;
            } else {
                hint.textContent = "可导入为新目录「" + name + "」。";
                hint.className = "hint"; btn.disabled = false;
            }
        }
        async function confirmImportProfile() {
            if (busy) return;
            const name = $("importName").value.trim();
            checkImportName();
            if ($("btnConfirmImport").disabled) return;
            setBusy(true);
            const btn = $("btnConfirmImport");
            const original = btn.textContent;
            btn.textContent = "导入中…";
            try {
                await api("/profile/import", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({
                        host: importCtx.host, source_name: importCtx.source, name: name,
                    }),
                }, 300000);
                closeImportProfile();
                toast("目录「" + name + "」已导入本机", "ok");
                await load();
            } catch (e) {
                toast("导入失败: " + e.message, "error");
            } finally {
                btn.textContent = original;
                setBusy(false);
            }
        }

        async function stop(sid) {
            if (busy) return;
            // 在弹窗抢走焦点之前记住原按钮，结束后恢复它。
            const btn = document.activeElement && document.activeElement.tagName === "BUTTON"
                ? document.activeElement : null;
            const btnHtml = btn ? btn.innerHTML : "";
            const item = instances[sid] || {};
            const isTemp = item.profile_mode !== "persistent";
            const msg = isTemp
                ? "确定停止该实例？临时实例的临时目录会立即清理，无法恢复。"
                : "确定停止该实例？持久目录会保留，不会被删除。";
            if (!await ask(msg, { title: "停止实例", okText: "停止", danger: true })) return;
            if (busy) return;
            // 视觉反馈：按钮进入 loading，避免点了像没反应而重复点击。
            if (btn) { btn.disabled = true; btn.textContent = "停止中…"; }
            setBusy(true);
            try {
                const stoppedHost = (instances[sid] || {}).host || CDMP_CONST.HOST_LOCAL;
                await api("/instance/" + encodeURIComponent(sid) + "/stop", { method: "POST" });
                if (selectedSid === sid) { selectedSid = null; resetFrameState(true); }
                toast("实例已停止", "ok");
                await load();
                // 停止远端实例后，它占用的持久目录应立即从「使用中」变回可删除。
                if (stoppedHost !== CDMP_CONST.HOST_LOCAL) await loadRemoteProfiles(true, stoppedHost);
            } catch (e) {
                toast("停止失败: " + e.message + "；实例可能仍在运行、端口仍被占用，请检查 Docker", "error");
            } finally {
                if (btn) { btn.disabled = false; btn.innerHTML = btnHtml; }
                setBusy(false);
            }
        }

        // ---- 停止实例确认弹窗：默认全选，逐条展示完整浏览器信息供勾选 ----
        function stopItemHtml(i) {
            const isLocal = !i.host || i.host === CDMP_CONST.HOST_LOCAL;
            const host = isLocal ? "本机" : (i.host_name || i.host);
            const dir = i.profile_mode === "persistent"
                ? "持久目录 " + (i.profile_name || "-") : "临时目录";
            const created = i.created_at ? new Date(i.created_at * 1000).toLocaleString() : "-";
            return '<label class="stop-item">' +
                '<input type="checkbox" data-sid="' + esc(i.sid) + '" checked onchange="syncStopAllCheck()">' +
                '<div class="sbody">' +
                    '<div class="sid-full">' + esc(i.sid) + '</div>' +
                    '<div class="srow">' + statusBadge(i) + kernelBadge(i) + profileBadge(i) +
                        (isLocal
                            ? '<span class="badge">本机</span>'
                            : '<span class="badge host">' + esc(host) + '</span>') +
                        '<span>CDP <b>' + esc(i.debug_port || "-") + '</b></span>' +
                        '<span>VNC <b>' + esc(i.vnc_port || "-") + '</b></span>' +
                        '<span>noVNC <b>' + esc(i.novnc_port || "-") + '</b></span>' +
                    '</div>' +
                    '<div class="srow">' +
                        '<span>持久目录 <b>' + esc(dir) + '</b></span>' +
                        '<span>刷新档 <b>' + esc(i.vnc_refresh || "-") + '</b></span>' +
                        '<span>创建于 <b>' + esc(created) + '</b></span>' +
                    '</div>' +
                    '<div class="srow"><span class="url">CDP 地址 <b>' +
                        esc(i.cdp_http_proxy || i.cdp_http || "-") + '</b></span></div>' +
                    '<div class="srow"><span class="url">VNC 地址 <b>' +
                        esc(i.vnc_url_proxy || i.vnc_url || "-") + '</b></span></div>' +
                    '<div class="srow"><span>容器 <b>' + esc(i.container_name || "-") + '</b></span></div>' +
                '</div>' +
            '</label>';
        }
        // 只列当前分组的实例：临时组的停止按钮不碰持久实例，持久组同理。
        function openStopDialog(group) {
            const persist = group === "persist";
            const all = Object.values(instances)
                .filter(i => persist ? i.profile_mode === "persistent" : i.profile_mode !== "persistent")
                .sort((a, b) => {
                    const ha = (a.host && a.host !== CDMP_CONST.HOST_LOCAL) ? 1 : 0;
                    const hb = (b.host && b.host !== CDMP_CONST.HOST_LOCAL) ? 1 : 0;
                    if (ha !== hb) return ha - hb;
                    return (b.created_at || 0) - (a.created_at || 0);
                });
            if (!all.length) { toast(persist ? "当前没有持久实例可停止" : "当前没有临时实例可停止"); return; }
            $("stopTitle").textContent = persist ? "停止持久实例" : "停止临时实例";
            $("stopHint").textContent = persist
                ? "默认全选本组全部持久实例；持久目录会保留，下次新建可复用登录态。"
                : "默认全选本组全部临时实例；停止后临时目录自动清理。";
            $("stopList").innerHTML = all.map(stopItemHtml).join("");
            $("stopSelectAll").checked = true;
            $("stopMask").classList.add("open");
        }
        function closeStopDialog() { $("stopMask").classList.remove("open"); }
        function toggleStopAll(checked) {
            $("stopList").querySelectorAll("input[data-sid]").forEach(el => { el.checked = !!checked; });
        }
        function syncStopAllCheck() {
            const boxes = Array.from($("stopList").querySelectorAll("input[data-sid]"));
            $("stopSelectAll").checked = boxes.length > 0 && boxes.every(el => el.checked);
        }
        async function confirmStopSelected() {
            if (busy) return;
            const sids = Array.from($("stopList").querySelectorAll("input[data-sid]:checked"))
                .map(el => el.dataset.sid);
            if (!sids.length) { toast("请至少勾选一个实例"); return; }
            closeStopDialog();
            setBusy(true);
            toast("正在停止 " + sids.length + " 个实例…", "ok");
            try {
                // 停止前先记下涉及的远端主机：load() 后实例会被移除，到时候再取 host 就是 local。
                const remoteHosts = new Set(
                    sids.map(sid => (instances[sid] || {}).host || CDMP_CONST.HOST_LOCAL)
                        .filter(h => h !== CDMP_CONST.HOST_LOCAL)
                );
                // scopeUrl 按实例所属主机自动加 /remote/<host> 前缀，本机与远端一起停。
                const results = await Promise.allSettled(sids.map(sid =>
                    api("/instance/" + encodeURIComponent(sid) + "/stop", { method: "POST" })
                ));
                const failed = results.map((r, idx) => r.status === "rejected"
                    ? { sid: sids[idx], reason: r.reason } : null).filter(Boolean);
                if (sids.some(sid => sid === selectedSid)) {
                    selectedSid = null;
                    resetFrameState(true);
                }
                if (failed.length) {
                    // 只报 sid 前缀等于没报：用户不知道是主机离线、502 还是权限问题。
                    const detail = failed.map(f => {
                        const raw = f.reason && (f.reason.detail || f.reason.message || f.reason);
                        return f.sid.slice(0, 8) + "：" + String(raw || "未知错误").slice(0, 60);
                    }).join("；");
                    toast("已停止 " + (sids.length - failed.length) + " 个；失败 " + failed.length +
                        " 个（" + detail + "）。失败的实例仍保留，可重试", "error");
                } else {
                    const hasPersist = sids.some(sid =>
                        (instances[sid] || {}).profile_mode === "persistent");
                    toast("已停止 " + sids.length + " 个实例" +
                        (hasPersist ? "，持久目录已保留" : ""), "ok");
                }
                await load();
                // 批量停止可能涉及多台远端主机：用停止前记下的主机集合，逐台精确刷新。
                for (const h of remoteHosts) await loadRemoteProfiles(true, h);
            } finally {
                setBusy(false);
            }
        }

        // ---- 只读分享：拖动实例加入观看列表，生成带有效期的链接 ----
        function openShare() {
            $("shareMask").classList.add("open");
            loadShareConfig();
        }
        function closeShare() { $("shareMask").classList.remove("open"); }
        async function loadShareConfig() {
            try {
                const r = await api("/api/share");
                shareConfig = r;
                shareDirty = false;
                $("shareTtl").value = String(r.ttl || 86400);
                renderSharePanel();
            } catch (e) { toast("读取分享配置失败: " + e.message, "error"); }
        }
        function renderSharePanel() {
            const all = Object.values(instances).sort((a, b) => {
                const ha = (a.host && a.host !== CDMP_CONST.HOST_LOCAL) ? 1 : 0;
                const hb = (b.host && b.host !== CDMP_CONST.HOST_LOCAL) ? 1 : 0;
                if (ha !== hb) return ha - hb;
                return (b.created_at || 0) - (a.created_at || 0);
            });
            const chosen = Array.isArray(shareConfig.sids) ? shareConfig.sids : [];
            // 左侧只列「可分享」实例：已加入分享的立即从左侧消失（拖回左侧会重新出现）。
            const pending = all.filter(i => !chosen.includes(i.sid));
            $("shareAllCount").textContent = pending.length;
            $("shareAllList").innerHTML = pending.length
                ? pending.map(i => shareItemHtml(i, false, false)).join("")
                : '<div class="drop-hint">' +
                    (all.length ? '全部实例已加入分享<br>拖回左侧可移出' : '暂无实例') + '</div>';
            const selected = chosen.map(sid => instances[sid]).filter(Boolean);
            $("shareCount").textContent = selected.length;
            $("shareList").innerHTML = selected.map(i => shareItemHtml(i, true, true)).join("");
            $("shareDropHint").style.display = selected.length ? "none" : "block";
            const box = $("shareLinkBox");
            box.style.display = shareConfig.token ? "block" : "none";
            if (shareConfig.token) $("shareUrl").textContent = shareConfig.url || "";
        }
        function shareItemHtml(i, inShare, removable) {
            // 与左侧实例列表一致：完整信息才便于区分多个实例（状态/内核/目录/端口/主机）。
            const host = (i.host && i.host !== CDMP_CONST.HOST_LOCAL) ? (i.host_name || i.host) : "本机";
            return '<div class="share-item" draggable="true" data-sid="' + esc(i.sid) + '"' +
                ' title="' + esc(i.sid) + '"' +
                ' ondragstart="dragStart(event,' + jsArg(i.sid) + ')" ondragend="dragEnd(event)"' +
                (removable
                    ? ' ondragover="allowDrop(event)" ondrop="dropOnShareItem(event,' + jsArg(i.sid) + ')"'
                    : '') +
                '>' +
                '<svg class="ico"><use href="#i-grid"/></svg>' +
                '<div class="grow">' +
                    '<div class="share-top">' +
                        '<span class="share-sid">' + esc(i.sid.slice(0, 8)) + '</span>' +
                        '<span class="share-host">' + esc(host) + '</span>' +
                        (inShare ? '<span class="badge host">已分享</span>' : '') +
                    '</div>' +
                    '<div class="share-meta">' +
                        statusBadge(i) + kernelBadge(i) + profileBadge(i) +
                        '<span>CDP ' + esc(i.debug_port || "-") + '</span>' +
                    '</div>' +
                '</div>' +
                (removable ? '<button title="移出分享" onclick="removeFromShare(' + jsArg(i.sid) + ')">×</button>' : '') +
                '</div>';
        }
        function dragStart(ev, sid) {
            dragSid = sid || "";
            if (ev.dataTransfer) {
                ev.dataTransfer.setData("text/plain", dragSid);
                ev.dataTransfer.effectAllowed = "move";
            }
            if (ev.currentTarget && ev.currentTarget.classList) ev.currentTarget.classList.add("dragging");
        }
        function dragEnd() {
            dragSid = "";
            document.querySelectorAll(".dragging").forEach(el => el.classList.remove("dragging"));
            document.querySelectorAll(".over").forEach(el => el.classList.remove("over"));
        }
        function allowDrop(ev) {
            ev.preventDefault();
            if (ev.dataTransfer) ev.dataTransfer.dropEffect = "move";
            const t = ev.currentTarget;
            if (t && t.classList) t.classList.add("over");
        }
        function dropToShare(ev) {
            ev.preventDefault(); ev.stopPropagation();
            const sid = (ev.dataTransfer && ev.dataTransfer.getData("text/plain")) || dragSid;
            if (!sid || !instances[sid]) return;
            const list = Array.isArray(shareConfig.sids) ? shareConfig.sids.slice() : [];
            if (!list.includes(sid)) list.push(sid);
            shareConfig.sids = list;
            shareDirty = true;
            renderSharePanel();
        }
        function dropToShareAll(ev) {
            ev.preventDefault();
            const sid = (ev.dataTransfer && ev.dataTransfer.getData("text/plain")) || dragSid;
            if (sid) removeFromShare(sid);
        }
        function removeFromShare(sid) {
            shareConfig.sids = (shareConfig.sids || []).filter(x => x !== sid);
            shareDirty = true;
            renderSharePanel();
        }
        function dropOnShareItem(ev, targetSid) {
            ev.preventDefault(); ev.stopPropagation();
            const sid = (ev.dataTransfer && ev.dataTransfer.getData("text/plain")) || dragSid;
            if (!sid || sid === targetSid) return;
            const list = (shareConfig.sids || []).filter(x => x !== sid);
            const at = list.indexOf(targetSid);
            if (at < 0) return;
            list.splice(at, 0, sid);
            shareConfig.sids = list;
            shareDirty = true;
            renderSharePanel();
        }
        function dropToMonitor(ev) {
            ev.preventDefault();
            const sid = (ev.dataTransfer && ev.dataTransfer.getData("text/plain")) || dragSid;
            // 无效 sid 不能进监控清单：否则 "" 或已消失的 sid 会被 push 并同步到所有主机。
            if (!sid || !instances[sid]) return;
            if (!monitorSids.includes(sid)) toggleMonitorSid(sid, true);
            if (ev.currentTarget) ev.currentTarget.classList.remove("over");
        }
        function dropOnMonitorCard(ev, targetSid) {
            ev.preventDefault(); ev.stopPropagation();
            const sid = (ev.dataTransfer && ev.dataTransfer.getData("text/plain")) || dragSid;
            if (!sid || sid === targetSid) return;
            const list = monitorSids.filter(x => x !== sid);
            const at = list.indexOf(targetSid);
            if (at < 0) return;
            list.splice(at, 0, sid);
            monitorSids = list;
            saveMonitorSids();
            syncMonitorOrder();
        }
        function syncMonitorOrder() {
            const grid = $("monitorGrid");
            if (!grid) return;
            for (const sid of monitorSids) {
                const c = monitorCards[sid];
                if (c && c.el) grid.appendChild(c.el);
            }
        }
        async function saveShareConfig() {
            const btn = $("btnSaveShare");
            btn.disabled = true;
            try {
                const r = await api("/api/share", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({
                        sids: shareConfig.sids || [],
                        ttl: Number($("shareTtl").value) || 86400,
                    }),
                });
                shareConfig = r;
                shareDirty = false;
                $("shareTtl").value = String(r.ttl || 86400);
                renderSharePanel();
                toast("分享设置已保存，观看链接已续期", "ok");
            } catch (e) { toast("分享保存失败: " + e.message, "error"); }
            finally { btn.disabled = false; }
        }
        async function renewShareToken() {
            if (!await ask("重置后旧链接立即失效，确定继续？", { title: "重置分享链接", danger: true, okText: "重置" })) return;
            try {
                shareConfig = await api("/api/share/renew", { method: "POST" });
                renderSharePanel();
                toast("已生成新的观看链接，旧链接已失效", "ok");
            } catch (e) { toast("重置失败: " + e.message, "error"); }
        }
        async function copyShareUrl() {
            const text = shareConfig.url || "";
            if (!text) { toast("请先保存分享设置生成链接"); return; }
            try { await writeClipboard(text); toast("观看链接已复制", "ok"); }
            catch (e) { toast("复制失败，请手动选中链接复制", "error"); }
        }
        function openShareInNewTab() {
            if (shareConfig.url) window.open(shareConfig.url, "_blank", "noopener");
        }

        // 顶栏滑动开关：打开右侧日志抽屉 / 收起后画面占满。
        function toggleLogs(open) {
            logsOpen = !!open;
            if (!logsOpen) { switchSideView("log"); $("logDrawer").style.width = ""; }
            if (logsOpen) { logsLoadedAt = 0; loadLogs(true); }
            render();
        }

        // 日志抽屉过滤：原始日志整份保存在 logsRawText，按关键字客户端逐行筛选。
        // 自动刷新只更新原始日志再重放过滤，不会把用户输入的关键字冲掉。
        let logsRawText = "";
        let logFilterText = "";
        let logInfoBase = "全局 · manager";
        let logMatchInfo = "";

        // 把 logsRawText 按当前过滤词重绘到 #logBody，并同步「匹配 N/M 行」提示。
        function applyLogFilter() {
            const body = $("logBody");
            if (!body) return;
            const raw = logsRawText || "";
            if (logFilterText) {
                const lines = raw ? raw.split("\n") : [];
                const kw = logFilterText.toLowerCase();
                const hit = lines.filter(l => l.toLowerCase().indexOf(kw) !== -1);
                body.textContent = hit.length ? hit.join("\n") : "没有匹配「" + logFilterText + "」的日志行";
                logMatchInfo = raw ? hit.length + "/" + lines.length : "";
            } else {
                body.textContent = raw || "(无日志输出)";
                logMatchInfo = "";
            }
            const info = $("logInfo");
            if (info) {
                info.textContent = logInfoBase + (logMatchInfo ? " · 匹配 " + logMatchInfo + " 行" : "")
                    + " · 每 10 秒自动刷新";
            }
            const clr = $("logFilterClear");
            if (clr) clr.hidden = !logFilterText;
        }
        // 输入框 oninput：更新过滤词并滚到最新一条匹配（最新日志在末尾）
        function setLogFilter(v) {
            logFilterText = String(v == null ? "" : v).trim();
            applyLogFilter();
            const body = $("logBody");
            if (body) body.scrollTop = body.scrollHeight;
        }

        // 只加载 manager 全局运行日志。轮询自动调用，3 秒节流；force 用于手动刷新/刚打开。
        async function loadLogs(force = false) {
            if (!logsOpen) return;
            const now = Date.now();
            if (!force && now - logsLoadedAt < 3000) return;
            logsLoadedAt = now;
            const body = $("logBody");
            if (force) body.textContent = "刷新中...";
            try {
                const data = await api("/api/logs/global?tail=300", {}, 15000);
                if (!logsOpen) return; // 期间抽屉被收起，丢弃结果
                logInfoBase = "来源: " + (data.source || "-");
                // 静默异常计数：后端按位置键名汇总，无异常时不返回该字段。
                const swBox = $("logSwallowed");
                const sw = data.swallowed || null;
                const swKeys = sw ? Object.keys(sw) : [];
                if (swBox) {
                    if (swKeys.length) {
                        swBox.textContent = "已忽略的异常（按位置）: " +
                            swKeys.map(k => k + "×" + sw[k]).join(" · ");
                        swBox.hidden = false;
                    } else {
                        swBox.hidden = true;
                    }
                }
                const atBottom = body.scrollTop + body.clientHeight >= body.scrollHeight - 40;
                logsRawText = data.logs || "";
                applyLogFilter();
                if (atBottom || force) body.scrollTop = body.scrollHeight;
            } catch (e) {
                if (!logsOpen) return;
                logsRawText = "";
                body.textContent = "读取日志失败: " + (e.message || e);
            }
        }

        // 写入剪贴板：HTTP 页面（如 http://IP:8000）下 navigator.clipboard 不可用，
        // 需用隐藏 textarea + execCommand 兜底，保证复制按钮在公网部署也能用。
        function writeClipboard(text) {
            if (navigator.clipboard && window.isSecureContext) {
                return navigator.clipboard.writeText(text);
            }
            return new Promise(function (resolve, reject) {
                const ta = document.createElement("textarea");
                ta.value = text;
                ta.setAttribute("readonly", "");
                ta.style.cssText = "position:fixed;left:-9999px;top:0;opacity:0";
                document.body.appendChild(ta);
                ta.focus();
                ta.select();
                let ok = false;
                try { ok = document.execCommand("copy"); } catch (e) { ok = false; }
                document.body.removeChild(ta);
                ok ? resolve() : reject(new Error("copy failed"));
            });
        }

        // 复制日志：优先复制屏幕上正在显示的内容（过滤中即复制筛出的行）；
        // 若为占位/错误文本则重新拉取完整日志兜底。
        async function copyLogs() {
            let text = ($("logBody").textContent || "").trim();
            if (!text || text.indexOf("刷新中") === 0 || text.indexOf("读取日志失败") === 0 ||
                text.indexOf("没有匹配") === 0 || text === "(无日志输出)") {
                try {
                    const data = await api("/api/logs/global?tail=300", {}, 15000);
                    text = (data.logs || "").trim();
                } catch (e) { /* 拉取失败则用当前内容兜底 */ }
            }
            if (!text) { toast("没有可复制的日志", "error"); return; }
            try {
                await writeClipboard(text);
                toast("已复制 " + text.split("\n").length + " 行日志", "ok");
            } catch (e) {
                toast("复制失败，请手动选中日志复制", "error");
            }
        }

        applyScreenLock();
        loadClosedTabs();
        monitorSids = loadMonitorSids();
        monitorRev = loadMonitorRev();
        pendingMonitorRestore = loadMonitorView();
        sidebarHidden = loadSidebarHidden();
        applySidebar();
        loadHostFilter();
        loadGroups();
        applyProfilesCollapse();
        initHosts().then(() => {
            if (!authRequired || apiKey) {
                load();
                loadVncRefresh();
                loadRemoteProfiles();
                // 先换好短期票据再连 /ws/state：首连 URL 就带 ticket 而非长期密钥
                // （此前两者并列未 await，WS 首连必带 key，是确定性泄漏窗口）。
                // refreshTicket 内部已兜错（api 5 秒超时 + catch），失败也会 resolve，
                // connectStateWs 的 keyQuery 回退保证票据失败时仍可用 key 连上。
                refreshTicket().then(connectStateWs); // 状态实时广播；5 秒 pull 仅作断线兜底
                // 监控勾选跨主机同步：首轮拉取所有主机，取 rev 最大者为准。
                // 若所有主机都还没有记录（rev=0 且空清单）而本机 localStorage 有
                // 历史勾选，则把本地清单作为种子 push 上去，避免被空清单冲掉。
                (async () => {
                    const candidates = [];
                    let anyData = false;
                    await Promise.all(monitorHostBases().map(async base => {
                        try {
                            const r = await api(base + "/api/monitor/sids", {}, 8000);
                            if (r && Array.isArray(r.sids) && typeof r.rev === "number") {
                                if (r.rev > 0 || r.sids.length) anyData = true;
                                candidates.push({ sids: r.sids, rev: r.rev, host: r.host || base });
                            }
                        } catch (e) {}
                    }));
                    // R3-13：同 rev 时按稳定键选唯一胜者，与响应先后无关。
                    let best = null;
                    if (candidates.length) {
                        const maxRev = Math.max.apply(null, candidates.map(x => x.rev));
                        best = candidates.filter(x => x.rev === maxRev).sort((a, b) =>
                            monitorTieKey(a.sids, a.host).localeCompare(monitorTieKey(b.sids, b.host)))[0];
                    }
                    if (best && anyData) applyRemoteSids(best.sids, best.rev, best.host);
                    else if (monitorSids.length) pushMonitorSids();
                    // UI 偏好首轮：同样取 rev 最大者；服务端全空时用本地偏好做种子。
                    let bestPrefs = null, prefsAnyData = false;
                    await Promise.all(monitorHostBases().map(async base => {
                        try {
                            const r = await api(base + "/api/prefs", {}, 8000);
                            if (r && r.prefs && typeof r.rev === "number") {
                                if (r.rev > 0) prefsAnyData = true;
                                if (!bestPrefs || r.rev > bestPrefs.rev) bestPrefs = r;
                            }
                        } catch (e) {}
                    }));
                    if (bestPrefs && prefsAnyData) applyRemotePrefs(bestPrefs.prefs, bestPrefs.rev);
                    else if (uiPrefsRev === 0) pushPrefs();
                })();
            }
        });
        checkImageStatus();
        // 应用界面语言：从 localStorage 恢复，并即时翻译已渲染的静态 DOM。
        applyLang();
        // 页面在后台时轮询由 enterBgEco/stopBgPollTimers 统一清理，
        // 回前台由 leaveBgEco/startBgPollTimers 重建（M-57）。
        startBgPollTimers();
        window.addEventListener("beforeunload", stopBgPollTimers);
