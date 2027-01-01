        // CDP HTTP 端点读取：同源代理（/<port>/json/*、/remote/<host>/<port>/json/*）
        // 不在鉴权白名单，必须带 X-API-Key；旧字段的跨源直连不带（自定义头会触发
        // CORS，且浏览器自带 CDP 不需要面板密钥）。三处弹窗读取统一走这里，避免
        // 密钥模式下「页面 UA」正常而「原始值」全部 401。
        async function cdpFetch(url) {
            let sameOrigin = true;
            try { sameOrigin = new URL(url, location.href).origin === location.origin; }
            catch (e) {}
            const res = await fetch(url, sameOrigin ? { headers: authHeaders() } : {});
            if (!res.ok) throw new Error("HTTP " + res.status);
            return await res.json();
        }
        // 密钥票据：URL（WS / iframe / 弹窗）里不再拼长期 API key，改拼短期票据
        // （服务端签发，默认 60 秒、TTL 内可重用以支持 WS 重连），密钥因此不会
        // 进入浏览器历史、服务器访问日志或 Referer。票据由 refreshTicket 提前
        // 换好并定时续期，keyQuery 同步取用取不到时回退 key（不阻塞 UI）。
        let uiTicket = { v: "", exp: 0, ttl: 60 };
        let uiTicketTimer = null;
        let uiTicketPending = null;
        let authExpiredNotified = false;
        // M-62：票据判定/写入/守卫与续期时机统一在 CDMP_SHARED，这里只保留页面变量。
        function ticketValid() { return CDMP_SHARED.ticketValid(uiTicket); }
        function scheduleTicketRenewal() {
            uiTicketTimer = CDMP_SHARED.scheduleRenewal(
                uiTicket, !!(authRequired && apiKey), refreshTicket, uiTicketTimer);
        }
        async function refreshTicket() {
            if (!authRequired || !apiKey) return;
            if (uiTicketPending) return uiTicketPending;  // in-flight 守卫，避免旧票覆盖新票
            uiTicketPending = CDMP_SHARED.refreshTicket(
                uiTicket, apiKey, function () { return api("/api/ticket", { method: "POST" }, 5000); },
                { onFinally: scheduleTicketRenewal }
            ).finally(function () { uiTicketPending = null; });
            return uiTicketPending;
        }
        // 重载 iframe / 重连 WS 前确认票据还有效，落在 TTL 末段就先续期。
        async function ensureTicket() {
            if (!authRequired || !apiKey) return;
            if (!ticketValid() || (uiTicket.exp - Date.now()) <= 5000) await refreshTicket();
        }
        // 401 且换票也失败：明确提示刷新，不再静默失败（三页文案一致）。
        function notifyTicketExpired() {
            if (authExpiredNotified) return;
            authExpiredNotified = true;
            toast("凭证已过期，请刷新页面", "error");
        }
        window.addEventListener("beforeunload", function () {
            if (uiTicketTimer) { clearTimeout(uiTicketTimer); uiTicketTimer = null; }
            if (remotePollTimer) { clearInterval(remotePollTimer); remotePollTimer = null; }
            if (selftestPollTimer) { clearInterval(selftestPollTimer); selftestPollTimer = null; }
        });
        document.addEventListener("visibilitychange", function () {
            if (document.hidden) {
                // 后台页面不空转；回前台立即续期并重新安排定时器。
                if (uiTicketTimer) { clearTimeout(uiTicketTimer); uiTicketTimer = null; }
                if (remotePollTimer) { clearInterval(remotePollTimer); remotePollTimer = null; }
            } else {
                refreshTicket();
                if ($("remoteMask") && $("remoteMask").classList.contains("open")) openRemote();
            }
        });
        function keyQuery(url) { return CDMP_SHARED.keyQuery(url, apiKey, uiTicket); }
        function updateKeyLabel() {
            const btn = $("btnKey");
            // 服务端没设 API_KEY 时按钮没有任何作用，直接隐藏；401 时由 api() 强制显示。
            if (btn) btn.style.display = authRequired ? "" : "none";
            const el = $("keyLabel");
            if (el) el.textContent = (apiKey ? "已设置" : "需设置");
        }
        let keySaving = false;
        function setKeyError(msg) {
            const el = $("keyError");
            if (!el) return;
            el.textContent = msg || "";
            el.style.display = msg ? "block" : "none";
        }
        function openKey() {
            setKeyError("");
            $("keyMask").classList.add("open");
            const inp = $("keyInput");
            if (inp) { try { inp.focus(); inp.select(); } catch (e) { try { inp.focus(); } catch (e2) {} } }
        }
        function closeKey() { $("keyMask").classList.remove("open"); }
        // 保存前先向免鉴权接口验证一次：错密钥不写入本地、不关闭弹窗，
        // 也就不会出现「点了保存→弹窗闪退→401 又弹出来」的反复。
        async function saveKey() {
            if (keySaving) return;
            const key = ($("keyInput").value || "").trim();
            if (!key) {
                setKeyError("请输入访问密钥");
                try { $("keyInput").focus(); } catch (e) {}
                return;
            }
            const btn = $("btnSaveKey");
            const oldTxt = btn ? btn.textContent : "";
            keySaving = true;
            if (btn) { btn.disabled = true; btn.textContent = "验证中…"; }
            setKeyError("");
            let ok = false, failMsg = "";
            try {
                const res = await fetch("/api/hosts", {
                    headers: { "X-API-Key": key }, signal: AbortSignal.timeout(10000)
                });
                if (res.status === 429) {
                    failMsg = "尝试次数过多，请稍等片刻再试";
                } else if (!res.ok) {
                    failMsg = "无法验证密钥（HTTP " + res.status + "），请稍后重试";
                } else {
                    const data = await res.json();
                    if (data && data.needs_key === false) ok = true;
                    else failMsg = "密钥不正确，请检查后重试";
                }
            } catch (e) {
                failMsg = "无法连接服务，请检查网络后重试";
            } finally {
                keySaving = false;
                if (btn) { btn.disabled = false; btn.textContent = oldTxt; }
            }
            if (!ok) {
                setKeyError(failMsg);
                const inp = $("keyInput");
                if (inp) { try { inp.focus(); inp.select(); } catch (e) {} }
                return;
            }
            apiKey = key;
            try { localStorage.setItem(API_KEY_STORAGE, apiKey); } catch (e) {}
            closeKey();
            updateKeyLabel();
            // 密钥变更后原 /ws/state 带的还是旧 key（或无 key 被拒），断开重连。
            if (stateWs) { stateWsManualClose = true; try { stateWs.close(); } catch (e) {} stateWs = null; }
            if (stateWsRetry) { clearTimeout(stateWsRetry); stateWsRetry = null; }
            stateWsRetryDelay = 1000;  // 新密钥重连从最短退避开始
            authExpiredNotified = false;
            toast("密钥已保存，已连接", "ok");
            initHosts().then(() => {
                load(); loadRemoteProfiles(); refreshTicket(); connectStateWs();
                if (typeof loadWhoami === "function") loadWhoami();
            });
        }
        function showKeyMask(msg) {
            $("keyHint").textContent = msg || "服务端设置了 API_KEY 时，所有管理请求都需要它。密钥只保存在当前浏览器。";
            openKey();
        }

        // ---- 远程接入：控制端添加远端主机 / 被控端生成本机接入令牌 ----
        let latestLinkToken = "";
        function addQuery(url, k, v) {
            return url + (url.includes("?") ? "&" : "?") + k + "=" + encodeURIComponent(v);
        }
        let remotePollTimer = null;
        function openRemote() {
            $("remoteMask").classList.add("open");
            refreshRemotePanel();
            // 弹窗打开期间定时同步主机/令牌；关闭时清掉，避免后台空转。
            if (remotePollTimer) clearInterval(remotePollTimer);
            remotePollTimer = setInterval(() => {
                if ($("remoteMask").classList.contains("open")) refreshRemotePanel();
                else { clearInterval(remotePollTimer); remotePollTimer = null; }
            }, 3000);
        }
        function closeRemote() {
            $("remoteMask").classList.remove("open");
            if (remotePollTimer) { clearInterval(remotePollTimer); remotePollTimer = null; }
        }

        let remoteRefreshBusy = false;  // 3s 轮询在途守卫，避免慢请求叠加覆盖
        async function refreshRemotePanel() {
            if (remoteRefreshBusy) return;
            remoteRefreshBusy = true;
            try {
                try {
                    const res = await fetch("/api/hosts", { headers: authHeaders() });
                    const data = await res.json();
                    renderRemoteHosts((data && data.hosts) || []);
                } catch (e) {
                    $("remoteHostList").textContent = "主机列表加载失败：" + e.message;
                }
                try {
                    const res = await fetch("/api/link/token", { headers: authHeaders() });
                    if (res.status === 401) {
                        $("linkTokenList").textContent = "本机启用了密钥，请先在「密钥」里输入后再管理令牌。";
                        return;
                    }
                    const data = await res.json();
                    renderLinkTokens((data && data.tokens) || []);
                } catch (e) {
                    $("linkTokenList").textContent = "令牌信息加载失败：" + e.message;
                }
            } finally {
                remoteRefreshBusy = false;
            }
        }

        // 只允许 http(s) 地址跳转，避免连接串里混入 javascript: 等危险协议。
        function safeHostUrl(base) {
            const s = String(base || "").trim().replace(/\/+$/, "");
            return /^https?:\/\//i.test(s) ? s : "";
        }

        // 实例所在主机的面板地址：远端实例跳到那台主机自己的面板（跟「远程」列表一致），
        // 本机实例用当前面板。hosts 由 initHosts() 在 load() 前加载好。
        function instancePanelBase(i) {
            if (!i || !i.host || i.host === CDMP_CONST.HOST_LOCAL) return "";
            const h = (hosts || []).find(x => x.id === i.host);
            return h ? safeHostUrl(h.base) : "";
        }

        function renderRemoteHosts(list) {
            const remotes = list.filter(h => h.id !== CDMP_CONST.HOST_LOCAL);
            $("remoteHostStat").textContent = remotes.length ? remotes.length + " 台" : "";
            const box = $("remoteHostList");
            if (!remotes.length) {
                box.textContent = "暂无远程主机，粘贴上方连接串添加。";
                return;
            }
            box.innerHTML = remotes.map(h => {
                const url = safeHostUrl(h.base);
                // 点地址新标签页打开对端面板；对端若自己的浏览器存过密钥会自动带上。
                const addr = url
                    ? '<a href="' + esc(url) + '" target="_blank" rel="noopener" title="在新标签页打开该主机面板">' +
                        esc(h.base) + '</a>'
                    : esc(h.base);
                // 分组与标签（清单 25）：徽标展示，编辑入口打开统一弹窗。
                const metaBadges = (h.group
                        ? '<span class="badge host-group-badge" title="主机分组">' + esc(h.group) + '</span>' : '') +
                    (Array.isArray(h.tags) ? h.tags.map(t =>
                        '<span class="badge host-tag-badge" title="主机标签">#' + esc(t) + '</span>').join("") : '');
                return '<div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;padding:4px 0;border-bottom:1px solid var(--border)">' +
                    '<span class="badge host">' + esc(h.id) + '</span>' + metaBadges +
                    '<span style="flex:1;word-break:break-all">' + esc(h.name) + ' · ' + addr + '</span>' +
                    '<button onclick="openHostMetaEdit(' + jsArg(h.id) + ')" title="设置该主机的分组与标签">分组/标签</button>' +
                    (h.removable ? '<button onclick="delRemoteHost(' + jsArg(h.id) + ')">删除</button>' : '') +
                    '</div>';
            }).join("");
        }

        async function addRemoteHost() {
            const link = ($("remoteLinkInput").value || "").trim();
            if (!link) { toast("请先粘贴连接串（地址|令牌）"); return; }
            const btn = $("btnAddRemote");
            btn.disabled = true; btn.textContent = "正在连接…";
            try {
                const data = await api("/api/hosts", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ link: link })
                });
                $("remoteLinkInput").value = "";
                toast("已添加远程主机：" + ((data.host && (data.host.name || data.host.id)) || ""), "ok");
                await initHosts();
                await load();
                await loadRemoteProfiles();
                await refreshRemotePanel();
            } catch (e) {
                toast("添加失败：" + e.message);
            } finally {
                btn.disabled = false; btn.textContent = "添加远程主机";
            }
        }

        async function delRemoteHost(id) {
            if (!await ask("删除远程主机 " + id + "？只移除接入关系，远端实例不受影响。", { title: "删除远程主机", danger: true })) return;
            try {
                // 走统一 api()：默认高危策略下删除主机需二次审批（428 → 确认 → 自动带审批码重试）。
                await api("/api/hosts/" + encodeURIComponent(id), { method: "DELETE" });
                toast("已删除远程主机 " + id, "ok");
                await initHosts();
                await load();
                await loadRemoteProfiles();
                await refreshRemotePanel();
            } catch (e) {
                toast(e && e.cancelled ? "已取消删除" : ("删除失败：" + e.message), e && e.cancelled ? "" : "error");
            }
        }

        async function genLinkToken() {
            const btn = $("btnGenToken");
            btn.disabled = true;
            try {
                const roleSel = $("linkTokenRole");
                const nameEl = $("linkTokenName");
                const role = roleSel ? String(roleSel.value || "admin") : "admin";
                const name = nameEl ? String(nameEl.value || "").trim().slice(0, 40) : "";
                const data = await api("/api/link/token", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ role: role, name: name }),
                });
                latestLinkToken = (data && data.token) || "";
                if (nameEl) nameEl.value = "";
                updateSelfConn();
                // 立即刷新令牌列表，不用重新打开弹窗或点「刷新」才看到新令牌。
                await refreshRemotePanel();
                toast("接入令牌已生成（" + (ROLE_LABELS[role] || role) + "），复制连接串发给要接入你的主机", "ok");
            } catch (e) {
                toast("生成失败：" + e.message, "error");
            } finally {
                btn.disabled = false;
            }
        }

        // 角色显示名（与后端 ROLE_LABELS 同口径）；独立定义避免脚本加载顺序依赖。
        const ROLE_LABELS = { admin: "管理员", operator: "操作员", viewer: "观察员" };

        function renderLinkTokens(tokens) {
            const box = $("linkTokenList");
            if (!tokens.length) {
                latestLinkToken = "";
                $("linkTokenBox").style.display = "none";
                box.textContent = "还没有令牌。生成后把「本机对外地址|令牌」连接串发给要接入你的那台主机。";
                return;
            }
            box.innerHTML = tokens.map(t => {
                const role = ROLE_LABELS[t.role] || ROLE_LABELS.admin;
                return '<div style="display:flex;align-items:center;gap:8px;padding:4px 0;border-bottom:1px solid var(--border)">' +
                    '<span class="badge role-' + esc(t.role || "admin") + '" title="令牌权限">' + esc(role) + '</span>' +
                    (t.name ? '<span class="hint" style="max-width:96px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="' +
                        esc(t.name) + '">' + esc(t.name) + '</span>' : '') +
                    '<span style="flex:1;font-family:monospace;word-break:break-all">' + esc(t.masked || t.token) + '</span>' +
                    '<button onclick="revokeLinkToken(' + jsArg(t.token) + ')">吊销</button>' +
                    '</div>';
            }).join("");
            $("linkTokenBox").style.display = "block";
            if (!$("linkSelfBase").value) $("linkSelfBase").value = location.origin;
            if (!latestLinkToken) latestLinkToken = tokens[tokens.length - 1].token || "";
            updateSelfConn();
        }

        function updateSelfConn() {
            if (!latestLinkToken) return;
            const base = (($("linkSelfBase").value || location.origin) + "").trim().replace(/\/+$/, "");
            $("linkSelfConn").textContent = base + "|" + latestLinkToken;
        }

        async function revokeLinkToken(token) {
            if (!await ask("吊销该令牌？使用它的连接串会立即失效。", { title: "吊销令牌", danger: true })) return;
            try {
                // M-50：令牌改走请求体，不再拼进 URL query（避免泄漏进访问日志/Referer）。
                await api("/api/link/token", {
                    method: "DELETE", headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ token: token })
                });
                latestLinkToken = "";
                toast("令牌已吊销", "ok");
                await refreshRemotePanel();
            } catch (e) {
                toast("吊销失败：" + e.message);
            }
        }

        async function copyLinkConn() {
            const text = $("linkSelfConn").textContent || "";
            if (!text) { toast("先生成接入令牌"); return; }
            try {
                await navigator.clipboard.writeText(text);
                toast("连接串已复制", "ok");
            } catch (e) {
                // 剪贴板 API 不可用（非 HTTPS 等）时退回选中复制
                const range = document.createRange();
                range.selectNodeContents($("linkSelfConn"));
                const sel = window.getSelection();
                sel.removeAllRanges();
                sel.addRange(range);
                document.execCommand("copy");
                sel.removeAllRanges();
                toast("连接串已复制", "ok");
            }
        }
        $("linkSelfBase").addEventListener("input", updateSelfConn);

        function fillHostSelect() {
            const sel = $("createHost");
            if (!sel) return;
            sel.innerHTML = hosts.map(h =>
                // R3-06：本机项是静态文案，用显式 key 翻译；远端主机名是用户数据，原样保留。
                h.id === CDMP_CONST.HOST_LOCAL
                    ? '<option value="' + esc(h.id) + '" data-i18n="本机">本机</option>'
                    : '<option value="' + esc(h.id) + '">' + esc(h.name) + '</option>'
            ).join("");
            const row = $("hostRow");
            if (row) row.style.display = hosts.length > 1 ? "" : "none";
        }
        async function initHosts() {
            try {
                const res = await fetch("/api/hosts", {
                    headers: authHeaders(), signal: AbortSignal.timeout(10000)
                });
                const data = await res.json();
                authRequired = !!data.auth_required;
                hosts = data.hosts || [];
                fillHostSelect();
                updateKeyLabel();
                if (data.needs_key) showKeyMask("服务端启用了 API_KEY，请输入后再操作。密钥只保存在当前浏览器。");
            } catch (e) {
                // 面板仍可用：主机列表失败只影响多主机创建入口。
            }
        }
        // 按实例所属主机给管理 API 加路由前缀；单主机时行为与原来完全一致。
        function scopeUrl(url) {
            const s = String(url);
            // 覆盖 /api/instance/{sid}/... 与 /instance/{sid}/stop 两类实例级接口。
            const m = s.match(/^\/(?:api\/)?instance\/([^/?]+)/);
            if (!m) return s;
            const inst = instances[decodeURIComponent(m[1])];
            if (inst && inst.host && inst.host !== CDMP_CONST.HOST_LOCAL) {
                return "/remote/" + encodeURIComponent(inst.host) + s;
            }
            return s;
        }

        const SETTINGS_KEY = CDMP_CONST.STORAGE.settings;
        const QUALITY_KEY = CDMP_CONST.STORAGE.qualitySuggested;
        // 按浏览器报告的网络自动建议画质档位；仅首次访问、用户未手动保存时生效。
        function suggestQuality() {
            try {
                const c = navigator.connection || navigator.mozConnection || navigator.webkitConnection;
                if (!c) return "medium";
                if (c.saveData === true) return "low";
                const eff = String(c.effectiveType || "");
                if (eff === "slow-2g" || eff === "2g") return "low";
                if (eff === "3g") return "medium";
                if (typeof c.downlink === "number" && c.downlink < 1.5) return "low";
                return "high";
            } catch (e) { return "medium"; }
        }
        function loadSettings() {
            try {
                const s = JSON.parse(localStorage.getItem(SETTINGS_KEY) || "{}");
                let q = CDMP_CONST.QUALITY_VALUES.includes(s.quality) ? s.quality : "";
                if (!q) {
                    // 没有手动保存过画质：用自动建议，并记住"已建议"，之后仍允许手动覆盖。
                    if (!localStorage.getItem(QUALITY_KEY)) {
                        q = suggestQuality();
                        try { localStorage.setItem(QUALITY_KEY, q); } catch (e) {}
                    } else {
                        q = "medium";
                    }
                }
                return {
                    preview: s.preview === CDMP_CONST.PREVIEW_CAST ? CDMP_CONST.PREVIEW_CAST : CDMP_CONST.PREVIEW_VNC,
                    page: s.page === "vnc.html" ? "vnc.html" : "vnc_lite.html",
                    scale: s.scale === "0" ? "0" : "1",
                    screenLocked: s.screenLocked === true,
                    // VNC 新标签自动切换默认关闭：脚本控制浏览器时不要抢焦点/激活标签。
                    autoSwitchTab: s.autoSwitchTab === true,
                    quality: q,
                    captureMode: s.captureMode === CDMP_CONST.CAPTURE_SNAP ? CDMP_CONST.CAPTURE_SNAP : CDMP_CONST.CAPTURE_CAST,
                    snapRate: CDMP_CONST.SNAP_RATES.includes(s.snapRate) ? s.snapRate : "normal",
                };
            } catch (e) {
                return { preview: CDMP_CONST.PREVIEW_VNC, page: "vnc_lite.html", scale: "1", screenLocked: false,
                    autoSwitchTab: false, quality: suggestQuality(),
                    captureMode: CDMP_CONST.CAPTURE_CAST, snapRate: "normal" };
            }
        }
        let settings = loadSettings();
        screenLocked = settings.screenLocked === true;

        // 记住当前所在的实例与标签：管理页面刷新后回到原来的画面，而不是跳回列表第一个。
        const LAST_VIEW_KEY = CDMP_CONST.STORAGE.lastView;
        let restoreView = null;
        try {
            const lv = JSON.parse(localStorage.getItem(LAST_VIEW_KEY) || "null");
            if (lv && typeof lv === "object") {
                restoreView = { sid: String(lv.sid || ""), tid: String(lv.tid || "") };
            }
        } catch (e) {}
        function saveLastView() {
            try {
                localStorage.setItem(LAST_VIEW_KEY, JSON.stringify({
                    sid: selectedSid || "",
                    tid: castPreferredTid || "",
                }));
            } catch (e) {}
        }
        function setPreferredTid(tid) {
            castPreferredTid = tid || "";
            saveLastView();
        }

        // ---- VNC 新标签自动切换开关 ----
        // 用户设置存在 settings.autoSwitchTab（默认关），避免脚本弹新标签时被抢焦点。
        // 屏幕锁打开期间临时挂起：记下锁定前的用户状态，解锁后恢复，
        // 临时挂起不写回用户设置（导航条/设置里看到的始终是用户自己的选择）。
        let autoSwitchBeforeLock = null;
        function autoSwitchEnabled() {
            return settings.autoSwitchTab === true && !screenLocked;
        }
        function toggleAutoSwitchTab() {
            settings.autoSwitchTab = settings.autoSwitchTab !== true;
            try { localStorage.setItem(SETTINGS_KEY, JSON.stringify(settings)); } catch (e) {}
            if (screenLocked) autoSwitchBeforeLock = settings.autoSwitchTab;
            const sel = currentSel();
            if (sel && castState && castState.sid === sel.sid) renderCastBar(sel, true);
            toast(settings.autoSwitchTab
                ? "已开启 VNC 新标签自动切换：新标签会切到前台，可能干扰脚本"
                : "已关闭 VNC 新标签自动切换：新标签不再抢焦点", "ok");
        }

        function openSettings() {
            $("setPreview").value = settings.preview;
            $("setPage").value = settings.page;
            $("setScale").value = settings.scale;
            $("setAutoSwitchTab").checked = settings.autoSwitchTab === true;
            $("settingsMask").classList.add("open");
            // 统一使用缓存数据源，避免与红点轮询结果不一致造成「误报有更新」。
            checkImageStatus();
            loadAutoStatus();
        }
        function closeSettings() { $("settingsMask").classList.remove("open"); }
        function saveSettings() {
            settings = {
                preview: $("setPreview").value,
                page: $("setPage").value,
                scale: $("setScale").value,
                screenLocked: screenLocked,
                autoSwitchTab: $("setAutoSwitchTab").checked,
                // 画质由详情栏的全局快捷切换维护，saveSettings 不要覆盖它。
                quality: settings.quality,
                // 抓屏方式（Cast/Snap）与 Snap 间隔同样由详情栏维护，设置弹窗里
                // 没有这两个控件；重建对象时必须原样保留，否则保存设置会静默
                // 把用户选的 Snap/省档退回 Cast/标准（castWsUrl 读取这两个字段）。
                captureMode: settings.captureMode,
                snapRate: settings.snapRate,
            };
            // 锁定期间改了设置，就把它当作新的「锁定前状态」，解锁后按它恢复。
            if (screenLocked) autoSwitchBeforeLock = settings.autoSwitchTab;
            try { localStorage.setItem(SETTINGS_KEY, JSON.stringify(settings)); } catch (e) {}
            resetFrameState();
            closeSettings();
            render();
            toast("设置已保存，画面重新连接", "ok");
        }

        // ---- 屏幕锁：拦截画面输入，避免脚本执行期间被误点击打断 ----
        function applyScreenLock() {
            const el = $("screenLock");
            if (el) {
                el.classList.toggle("show", screenLocked && frameSid !== null);
                // 锁定时把焦点吸到蒙版本身：键盘事件就不会进入 canvas / VNC iframe。
                if (screenLocked && frameSid !== null) {
                    try { el.focus({ preventScroll: true }); } catch (e) { try { el.focus(); } catch (e2) {} }
                }
            }
            const btn = $("btnScreenLock");
            if (btn) {
                btn.innerHTML = screenLocked
                    ? '<svg class="ico"><use href="#i-lock"/></svg><span data-i18n="已锁定">已锁定</span>'
                    : '<svg class="ico"><use href="#i-unlock"/></svg><span data-i18n="屏幕锁">屏幕锁</span>';
                btn.classList.toggle("btn-locked", screenLocked);
                // 直接赋 title 会盖掉 i18n 译文且切语言不跟随；改挂显式标记并清缓存重译。
                const lockTitle = screenLocked
                    ? "画面输入已锁定，点击解锁"
                    : "锁定画面输入，防止脚本执行时误点击";
                btn.title = lockTitle;
                btn.setAttribute("data-i18n-title", lockTitle);
                if (typeof _i18nAttr === "object" && _i18nAttr.delete) _i18nAttr.delete(btn);
                // 文字标签用 data-i18n 显式标记；i18nWalk(btn) 处理 title 并下钻到显式标记的 span
                if (typeof i18nWalk === "function") i18nWalk(btn);
            }
            // 导航条在锁定时禁用，防止通过地址栏/标签操作干扰脚本
            const bar = $("castBar");
            if (bar) bar.classList.toggle("locked", screenLocked);
        }

        function toggleScreenLock() {
            screenLocked = !screenLocked;
            settings.screenLocked = screenLocked;
            // 屏幕锁期间挂起 VNC 新标签自动切换：记下锁定前的用户状态，
            // 解锁后恢复。临时挂起不写进用户设置，设置面板仍显示用户的选择。
            if (screenLocked) {
                if (autoSwitchBeforeLock === null) autoSwitchBeforeLock = settings.autoSwitchTab === true;
            } else if (autoSwitchBeforeLock !== null) {
                settings.autoSwitchTab = autoSwitchBeforeLock;
                autoSwitchBeforeLock = null;
            }
            try { localStorage.setItem(SETTINGS_KEY, JSON.stringify(settings)); } catch (e) {}
            if (screenLocked) {
                // 让可能持有焦点的 iframe/canvas/input 失焦，避免锁定后键盘仍进入画面。
                try {
                    const ae = document.activeElement;
                    if (ae && typeof ae.blur === "function") ae.blur();
                    const f = $("mainFrame");
                    if (f && f.contentWindow) f.contentWindow.blur();
                } catch (e) {}
            }
            applyScreenLock();
            const sel = currentSel();
            if (sel && castState && castState.sid === sel.sid) renderCastBar(sel, true);
            if (screenLocked) {
                toast(settings.autoSwitchTab
                    ? "画面已锁定：输入与 VNC 新标签自动切换均已暂停，解锁后恢复"
                    : "画面已锁定：鼠标/键盘/导航输入均已拦截", "warn");
            } else {
                toast(settings.autoSwitchTab
                    ? "画面已解锁，VNC 新标签自动切换已恢复"
                    : "画面已解锁，可正常操作", "ok");
            }
        }

        // 展示定时自动更新的计划与上次结果（下次检查时间是后端按固定间隔算出的）。
        function fmtAutoTime(ts) {
            if (!ts) return "—";
            const d = new Date(ts * 1000);
            return isNaN(d.getTime()) ? "—" : d.toLocaleString("zh-CN", { hour12: false });
        }
        async function loadAutoStatus() {
            const el = $("autoUpdateInfo");
            if (!el) return;
            try {
                const s = await api("/api/images/auto-status", {}, 10000);
                const hours = s.interval_hours || 6;
                const intervalText = hours >= 24 && hours % 24 === 0
                    ? (hours / 24) + " 天" : hours + " 小时";
                let head = '<svg class="ico" style="margin-right:4px"><use href="#i-refresh"/></svg>自动更新：每 ' + intervalText + " 检查一次";
                head += (s.enabled === false) ? "（当前已关闭）" : "（已开启）";
                let body = "";
                const status = s.last_status || "";
                const detail = s.last_detail || "";
                const statusColor = {
                    updated: "var(--success)", up_to_date: "var(--success)",
                    skipped: "var(--warn)", pending: "var(--warn)",
                    error: "var(--danger)", disabled: "var(--muted)"
                }[status] || "var(--muted)";
                body = "上次检查：" + fmtAutoTime(s.last_check) + " · " +
                    "<span style=\"color:" + statusColor + "\">" + (detail || status) + "</span>";
                if (s.enabled !== false) {
                    body += "<br>下次检查：" + fmtAutoTime(s.next_check) +
                        (s.running > 0 ? "（当前有 " + s.running + " 个实例，届时若无实例会自动更新）" : "（届时无实例将自动更新）");
                }
                el.innerHTML = head + "<br>" + body;
            } catch (e) {
                el.textContent = "自动更新计划暂不可用（不影响手动更新）";
            }
        }

        // 检测本地浏览器镜像是否落后于 GHCR 远端，落后则在「设置」按钮显示红点。
        // 只有一个数据源：后端带三次采样确认 + 缓存。force 仅在手动更新后使用。
        // 红点铁律：只有后台「确认有更新」才亮；检测中 / 失败 / 超时 / 数据为空一律熄灭，
        // 宁可晚一轮询亮，也不拿不确定或过期的结果误导用户。
        async function checkImageStatus(force = false) {
            const dot = $("updateDot");
            const badge = $("imageStatusBadge");
            try {
                const data = await api("/api/images/status" + (force ? "?force=true" : ""), {}, 20000);
                const entries = Object.entries(data || {});
                if (!entries.length) throw new Error("检测结果为空");
                // 严格口径：必须后端三次采样确认、状态明确为 update_available 才算有更新。
                // local_missing（本地还没镜像）与 remote_unknown（远端查不到）都不算，避免误报。
                const outdated = entries.filter(([k, v]) =>
                    v && v.confirmed === true && v.status === "update_available" && v.update_available === true);
                const checking = entries.filter(([k, v]) =>
                    v && (v.status === "checking" || v.unstable === true ||
                          v.remote_unknown === true || v.local_missing === true));
                if (dot) dot.style.display = outdated.length ? "block" : "none";
                if (badge) {
                    if (outdated.length) {
                        const names = outdated.map(([k]) => (k === "full" ? "完整内核" : "无头内核"));
                        badge.innerHTML = '<svg class="ico ico-sm" style="margin-right:4px"><use href="#i-warn"/></svg>有更新: ' + names.join("、");
                        badge.style.color = "var(--danger)";
                    } else if (checking.length) {
                        // 检测未确认时绝不显示「已是最新」，避免状态反复横跳造成误判。
                        badge.innerHTML = '<svg class="ico ico-sm" style="margin-right:4px"><use href="#i-refresh"/></svg>检测中（远端暂不稳定，稍后自动重试）';
                        badge.style.color = "var(--warn)";
                    } else {
                        badge.innerHTML = '<svg class="ico ico-sm" style="margin-right:4px"><use href="#i-check"/></svg>已是最新';
                        badge.style.color = "var(--success)";
                    }
                }
            } catch (e) {
                // 后台检测失败 / 超时：立刻熄灭红点，徽标如实提示，下一轮轮询会自动重试。
                // 绝不让上一次的旧红点继续挂着——那正是「刷新一下就有更新、再刷又没了」的来源。
                if (dot) dot.style.display = "none";
                if (badge) {
                    badge.innerHTML = '<svg class="ico ico-sm" style="margin-right:4px"><use href="#i-refresh"/></svg>检测失败，稍后自动重试';
                    badge.style.color = "var(--warn)";
                }
            }
        }

        // 更新前先查运行实例数：有实例则提醒用户关闭，拒绝直接更新。
        async function confirmNoRunningInstance() {
            try {
                const d = await api("/api/instances/count", {}, 10000);
                if (d && d.running > 0) {
                    toast("请先停止全部浏览器实例（当前 " + d.running + " 个）再更新镜像", "error");
                    return false;
                }
                return true;
            } catch (e) {
                return false;
            }
        }

        // 自动更新：仅当无实例运行时由后端执行，双保险（前端提醒 + 后端 409 拦截）。
        async function updateAuto() {
            const btn = $("btnUpdateAuto");
            const hint = $("pullImagesHint");
            if (btn.disabled) return;
            if (!(await confirmNoRunningInstance())) return;
            btn.disabled = true;
            const original = btn.textContent;
            btn.textContent = "正在更新…";
            hint.textContent = "正在自动拉取最新浏览器镜像，请稍候，可打开「运行日志」查看进度。";
            try {
                const data = await api("/api/images/update-auto", { method: "POST" }, 600000);
                showPullResult(data, hint);
            } catch (e) {
                hint.textContent = "自动更新失败: " + (e.message || e);
                toast("自动更新失败: " + (e.message || e), "error");
            } finally {
                btn.disabled = false;
                btn.textContent = original;
                checkImageStatus(true);
                loadAutoStatus();
            }
        }

        function showPullResult(data, hint) {
            const vals = Object.values(data || {});
            const parts = Object.entries(data || {}).map(([k, v]) =>
                (k === "full" ? "完整内核" : "无头内核") + ": " +
                (!v.ok ? "失败（" + (v.error || "未知错误") + "）" :
                 v.stale ? "拉到旧版本，CI 可能仍在构建，请稍后再点" : "已更新")
            );
            const anyStale = vals.some(v => v.stale);
            const allOk = vals.length > 0 && vals.every(v => v.ok);
            hint.textContent = parts.join(" · ");
            if (anyStale) {
                toast("拉到的仍是旧镜像，请等 CI 构建完成后重新拉取", "error");
            } else {
                toast(allOk ? "浏览器镜像已更新，请重建实例生效" : "部分镜像拉取失败，详见运行日志", allOk ? "ok" : "error");
            }
        }

        async function pullImages() {
            const btn = $("btnPullImages");
            const hint = $("pullImagesHint");
            if (btn.disabled) return;
            // 手动更新：提醒用户先关闭正在运行的实例（更新后需重建才生效）。
            let proceed = true;
            try {
                const d = await api("/api/instances/count", {}, 10000);
                if (d && d.running > 0) {
                    proceed = await ask(
                        "检测到 " + d.running + " 个浏览器实例正在运行。\n\n" +
                        "更新镜像不会自动应用到已运行的实例，且可能影响当前画面。\n" +
                        "建议先在首页点「停止全部」关闭实例后再更新。\n\n" +
                        "仍要继续更新镜像吗？",
                        { title: "更新镜像", okText: "继续更新" }
                    );
                }
            } catch (e) {}
            if (!proceed) return;
            btn.disabled = true;
            btn.textContent = "正在拉取…（大镜像可能需几分钟）";
            hint.textContent = "正在从仓库拉取 full / headless 两份镜像，请耐心等待，可打开「运行日志」查看进度。";
            try {
                const data = await api("/api/images/pull", { method: "POST" }, 600000);
                showPullResult(data, hint);
            } catch (e) {
                hint.textContent = "拉取失败: " + (e.message || e);
                toast("拉取镜像失败: " + (e.message || e), "error");
            } finally {
                btn.disabled = false;
                btn.textContent = "强制拉取镜像（手动，可跨运行中实例）";
                checkImageStatus(true);
                loadAutoStatus();
            }
        }

        // 内置 CDP 自测：后台临时开有头+无头实例跑测试，日志写入运行日志。
        let selftestPollTimer = null;
        let selftestPrevSid = null;      // 自测前选中的实例，结束后恢复
        let selftestFollowedSid = null;  // 当前画面正在跟随的临时实例

        // 把自测结果渲染成「有头 / 老无头 / 新无头」三栏卡片；后端每跑完一种就发布一次，
        // 因此这里会被反复调用，逐卡填充，不必等全部结束。
        function renderSelftestCards(r, running) {
            const defs = [
                ["full", "完整内核（有头）", "stCardFull"],
                ["headless", "老无头（shell）", "stCardHeadless"],
                ["headless-new", "新无头（--headless=new）", "stCardHeadlessNew"],
            ];
            for (const [mode, label, id] of defs) {
                const card = $(id);
                if (!card) continue;
                const mr = (r && r.modes && r.modes[mode]) || {};
                const has = mr.passed !== undefined || mr.failed !== undefined || (mr.cases || []).length;
                if (!has) {
                    card.innerHTML = '<h4>' + esc(label) +
                        '<span class="st-sum st-wait">' + (running ? "测试中…" : "未运行") + '</span></h4>' +
                        '<div class="st-wait" style="font-size:11px">' +
                        (running ? "正在准备该内核的临时实例，请稍候" : "—") + '</div>';
                    continue;
                }
                const p = mr.passed || 0, f = mr.failed || 0;
                const icoCheck = '<svg class="ico ico-sm"><use href="#i-check"/></svg>';
                const icoCross = '<svg class="ico ico-sm"><use href="#i-cross"/></svg>';
                let html = '<h4>' + esc(label) +
                    '<span class="st-sum"><span class="st-ok">' + icoCheck + p + '</span> · ' +
                    '<span class="' + (f ? "st-bad" : "st-wait") + '">' + icoCross + f + '</span></span></h4>' +
                    '<div class="st-cases">';
                for (const c of (mr.cases || [])) {
                    html += '<div class="st-case ' + (c.ok ? "pass" : "fail") + '">' +
                        '<span class="st-m">' + (c.ok ? icoCheck : icoCross) + '</span><span>' + esc(c.name) +
                        (c.detail ? ' <span class="st-detail">— ' + esc(c.detail) + '</span>' : '') + '</span></div>';
                }
                if (mr.error) html += '<div class="st-case fail"><span class="st-m">' + icoCross + '</span><span>错误: ' + esc(mr.error) + '</span></div>';
                card.innerHTML = html + '</div>';
            }
        }

        // 把画面临时挂到当前被测的临时实例上（临时实例也在 /api/list 里）。
        async function followSelftestInstance(cur) {
            if (selftestFollowedSid === cur.sid) return;
            // 只刷新实例表、不 render，避免画面先挂回旧实例又切走造成抖动。
            try {
                const data = await api("/api/list", {}, 10000);
                instances = data.instances || {};
                profiles = data.profiles || [];
            } catch (e) { return; }                  // 拉取失败，下一轮重试
            if (!instances[cur.sid]) return;          // 容器可能刚被销毁，等下一轮
            selectedSid = cur.sid;
            render();
            selftestFollowedSid = cur.sid;            // 挂载成功后再标记，避免失败被永久跳过
        }

        function restoreAfterSelftest() {
            selftestFollowedSid = null;
            const back = (selftestPrevSid && instances[selftestPrevSid])
                ? selftestPrevSid : (Object.keys(instances)[0] || null);
            selectedSid = back;
            render();
        }

        async function runSelftest() {
            const btn = $("btnSelftest");
            const grid = $("selftestResult");
            const tip = $("selftestViewTip");
            const logsBtn = $("btnSelftestLogs");
            if (btn.disabled) return;
            btn.disabled = true;
            const original = btn.textContent;
            grid.style.display = "grid";
            tip.textContent = "画面区正在依次展示被测浏览器（有头 → 老无头 → 新无头），结束后自动切回你原来的实例。";
            tip.style.color = "var(--accent)";
            tip.style.display = "block";
            logsBtn.style.display = "block";
            selftestPrevSid = selectedSid;
            selftestFollowedSid = null;
            renderSelftestCards({ modes: { full: {}, headless: {}, "headless-new": {} } }, true);
            try {
                await api("/api/selftest/run", { method: "POST" }, 20000);
                // 三栏结果卡片就在设置弹窗里，保持弹窗打开让用户实时看到逐卡填充；
                // 日志抽屉由下方「查看完整运行日志」按钮主动打开，不再自动 closeSettings()。
                toast("自测已启动，结果卡片在下方实时更新，画面将依次展示被测浏览器", "ok");
                if (selftestPollTimer) clearInterval(selftestPollTimer);
                selftestPollTimer = setInterval(async () => {
                    if (document.hidden) return;  // 后台暂停，回前台下一轮继续收集结果
                    try {
                        const s = await api("/api/selftest/status", {}, 10000);
                        if (s.result && s.result.modes) renderSelftestCards(s.result, s.running);
                        if (s.current && s.current.sid) {
                            await followSelftestInstance(s.current);
                        }
                        if (!s.running) {
                            clearInterval(selftestPollTimer);
                            selftestPollTimer = null;
                            tip.style.display = "none";
                            if (s.result && s.result.modes) renderSelftestCards(s.result, false);
                            restoreAfterSelftest();
                            toast("自测完成：通过 " + ((s.result && s.result.passed) || 0) +
                                " / 失败 " + ((s.result && s.result.failed) || 0), "ok");
                        }
                    } catch (e) { /* 单次轮询失败不中断结果收集，下一轮再试 */ }
                }, 1000);
            } catch (e) {
                // 只更新提示文字，绝不覆盖 grid —— 否则三张卡片节点被销毁，
                // 后续再自测将永远无法渲染结果。
                renderSelftestCards(null, false);
                tip.textContent = "自测启动失败: " + (e.message || e);
                tip.style.color = "var(--danger)";
                tip.style.display = "block";
                toast("自测启动失败: " + (e.message || e), "error");
            } finally {
                btn.disabled = false;
                btn.textContent = original;
            }
        }

        function openLogsForSelftest() {
            closeSettings();
            logsOpen = true;
            $("logToggle").checked = true;
            $("logDrawer").classList.add("open");
            switchSideView("log");
            logsLoadedAt = 0;
            loadLogs(true);
        }
