        /* 第 11 轮：多主机与权限（清单 25–30）前端模块。
           - 25 主机分组折叠 + 分组/标签编辑（编辑弹窗与筛选渲染在 05-tools.js）
           - 26 跨主机统一搜索（/api/search，远端实例由面板已聚合列表补齐）
           - 27 主机延迟与拓扑（/api/hosts/topology）
           - 28 分级角色展示与只读拦截（/api/auth/whoami）
           - 29 高危操作二次确认 + 审批码申请/重试（/api/approval/request、/api/risk-policy）
           - 30 按主机差异化默认偏好的本地存储与同步（hostPrefs） */

        // ---- 偏好本地存储（主机分组折叠 / 按主机默认）----
        const HOST_GROUPS_STORAGE = CDMP_CONST.STORAGE.hostGroups;
        const HOST_PREFS_STORAGE = CDMP_CONST.STORAGE.hostPrefs;
        const AUTH_KIND_LABELS = {
            open: "未启用鉴权", api_key: "API 密钥", operator_key: "操作员密钥",
            viewer_key: "观察员密钥", link_token: "接入令牌", ticket: "短期票据",
        };
        const HOST_PREF_CHOICES = {
            engine: ["full", "headless", "headless-new"],
            launcher: ["chrome", "pydoll"],
        };
        const TZ_PREF_RE = /^[A-Za-z0-9_+-]+(\/[A-Za-z0-9_+-]+){0,2}$/;

        function normalizeHostGroups(obj) {
            const out = {};
            if (!obj || typeof obj !== "object") return out;
            let n = 0;
            for (const k of Object.keys(obj)) {
                if (n >= 100) break;
                const key = String(k || "").trim().slice(0, 40);
                if (!key) continue;
                out[key] = !!obj[k];
                n++;
            }
            return out;
        }
        function normalizeHostPrefs(obj) {
            const out = {};
            if (!obj || typeof obj !== "object") return out;
            let n = 0;
            for (const id of Object.keys(obj)) {
                if (n >= 200) break;
                const hid = String(id || "");
                const src = obj[id];
                if (!hid || hid.length > 32 || !src || typeof src !== "object") continue;
                const item = {};
                if (typeof src.engine === "string" && HOST_PREF_CHOICES.engine.includes(src.engine)) {
                    item.engine = src.engine;
                }
                if (typeof src.launcher === "string" && HOST_PREF_CHOICES.launcher.includes(src.launcher)) {
                    item.launcher = src.launcher;
                }
                if (typeof src.stealth === "boolean") item.stealth = src.stealth;
                if (typeof src.timezone === "string" && src.timezone.length <= 48 &&
                    src.timezone.indexOf("..") < 0 && (!src.timezone || TZ_PREF_RE.test(src.timezone))) {
                    item.timezone = src.timezone;
                }
                if (Object.keys(item).length) { out[hid] = item; n++; }
            }
            return out;
        }
        function loadHostGroups() {
            try {
                hostGroupsCollapsed = normalizeHostGroups(
                    JSON.parse(localStorage.getItem(HOST_GROUPS_STORAGE) || "{}"));
            } catch (e) { hostGroupsCollapsed = {}; }
        }
        function saveHostGroups() {
            try {
                localStorage.setItem(HOST_GROUPS_STORAGE,
                    JSON.stringify(normalizeHostGroups(hostGroupsCollapsed)));
            } catch (e) {}
        }
        function loadHostPrefs() {
            try {
                hostPrefs = normalizeHostPrefs(
                    JSON.parse(localStorage.getItem(HOST_PREFS_STORAGE) || "{}"));
            } catch (e) { hostPrefs = {}; }
        }
        function saveHostPrefs() {
            try {
                localStorage.setItem(HOST_PREFS_STORAGE,
                    JSON.stringify(normalizeHostPrefs(hostPrefs)));
            } catch (e) {}
        }

        // ---- 28 角色：只读拦截与顶栏角色徽标 ----
        let authKnown = false;
        function roleWriteDenied(url) {
            const role = (authInfo && authInfo.role) || "admin";
            if (role !== "viewer") return "";
            // 观察员也需要换票才能打开只读画面（票据继承 viewer 角色）。
            if (String(url || "").split("?")[0] === "/api/ticket") return "";
            return "当前凭据为只读角色（观察员），不能执行写操作";
        }
        function updateRoleBadge() {
            const el = $("roleBadge");
            if (!el) return;
            if (!authKnown) { el.style.display = "none"; return; }
            const role = (authInfo && authInfo.role) || "admin";
            const label = (typeof ROLE_LABELS === "object" && ROLE_LABELS[role]) || role;
            // 角色徽标是静态文案：data-i18n 显式标记 + i18nWalk 让它在英/日界面也翻译；
            // 角色变化时清掉显式缓存，避免沿用上一个角色的原文。
            const rawText = label + (role === "viewer" ? "（只读）" : "");
            el.setAttribute("data-i18n", rawText);
            if (typeof _i18nExplicit === "object" && _i18nExplicit.delete) _i18nExplicit.delete(el);
            el.textContent = rawText;
            if (typeof i18nWalk === "function") i18nWalk(el);
            el.className = "badge role-badge role-" + role;
            const kind = authInfo && AUTH_KIND_LABELS[authInfo.kind];
            // 悬浮提示是拼接串（角色 + 来源），字典按整句查不到，按当前语言直接拼。
            // 角色名与来源名本身仍在词典里（管理员 / API 密钥 等），走 i18nLookup。
            const tr = (s) => (typeof i18nLookup === "function" && i18nLookup(s)) || s;
            if (typeof currentLang !== "undefined" && currentLang === CDMP_CONST.LANG_EN) {
                el.title = "Credential role: " + tr(label) +
                    (role === "viewer" ? " (read-only, writes disabled)" : "") +
                    (kind ? " · Source: " + tr(kind) : "");
            } else if (typeof currentLang !== "undefined" && currentLang === CDMP_CONST.LANG_JA) {
                el.title = "認証ロール：" + tr(label) +
                    (role === "viewer" ? "（読み取り専用、書き込み無効）" : "") +
                    (kind ? " · 認証方法：" + tr(kind) : "");
            } else {
                el.title = "当前凭据角色：" + label +
                    (role === "viewer" ? "（只读，写操作已禁用）" : "") +
                    (kind ? " · 凭据来源：" + kind : "");
            }
            el.style.display = "";
            if (role === "viewer") document.body.classList.add("role-viewer");
            else document.body.classList.remove("role-viewer");
        }
        async function loadWhoami() {
            try {
                const r = await api("/api/auth/whoami", {}, 8000);
                if (r && typeof r === "object") {
                    const role = ["admin", "operator", "viewer"].includes(r.role) ? r.role : "admin";
                    authInfo = {
                        role: role, kind: String(r.kind || ""),
                        auth_required: !!r.auth_required,
                        is_admin: role === "admin", can_write: role !== "viewer",
                    };
                    authKnown = true;
                }
            } catch (e) {
                // whoami 不可用（旧后端/网络抖动）：保持默认管理员，写权限由后端 403 兜底。
                authKnown = false;
            }
            updateRoleBadge();
        }

        // ---- 29 高危操作二次确认与审批码 ----
        async function confirmHighRisk(info) {
            const label = (info && (info.label || info.action)) || "高危操作";
            const targetText = (info && info.target) ? ("\n作用对象：" + info.target) : "";
            const msg = "即将执行「" + label + "」。" + targetText +
                "\n\n确认后将申请一次性审批码并立即执行；此类操作可能无法撤销，取消不会产生任何变更。";
            return !!(await CDMP_SHARED.ask({
                title: "高危操作二次确认",
                message: msg,
                okText: "确认执行",
                cancelText: "取消",
                danger: true,
            }));
        }
        async function requestApprovalCode(info) {
            const action = (info && info.action) || "";
            if (!action) throw new Error("缺少审批动作标识，无法申请审批码");
            const r = await CDMP_SHARED.requestJson("/api/approval/request", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ action: action, target: (info && info.target) || "" }),
            }, 10000, {
                apiKey: apiKey,
                scopeUrl: scopeUrl,
                formatDetail: function (detail, statusText) { return detail || statusText; },
            });
            if (r && r.required === false) return { id: "", code: "" };
            if (!r || !r.id || !r.code) throw new Error("服务端未返回有效审批码");
            return { id: String(r.id), code: String(r.code) };
        }

        // ---- 26 跨主机统一搜索 ----
        let searchSeq = 0;
        let searchTimer = null;
        let searchLastResult = null;
        const SEARCH_GROUP_META = [
            ["hosts", "主机"], ["instances", "实例"], ["capture", "抓包"],
            ["audit", "审计"], ["snippets", "片段"],
        ];

        function openGlobalSearch() {
            const menu = $("toolMenu");
            if (menu) menu.classList.remove("open");
            const mask = $("searchMask");
            if (!mask) return;
            mask.classList.add("open");
            const q = $("searchInput");
            if (q) {
                q.value = (searchLastResult && searchLastResult.q) || "";
                setTimeout(function () { try { q.focus(); q.select(); } catch (e) {} }, 0);
            }
            if (q && q.value.trim()) runGlobalSearch();
            else renderSearchIdle();
        }
        function closeGlobalSearch() {
            const mask = $("searchMask");
            if (mask) mask.classList.remove("open");
            if (searchTimer) { clearTimeout(searchTimer); searchTimer = null; }
        }
        function renderSearchIdle() {
            const box = $("searchResults");
            if (!box) return;
            const meta = $("searchMeta");
            if (meta) meta.textContent = "";
            box.innerHTML = '<div class="dev-empty">输入关键字搜索：主机、实例（名称 / sid / 标签 / 备注）、抓包记录、操作审计与脚本片段。多个关键字用空格分隔，取交集。</div>';
        }
        function onGlobalSearchInput() {
            if (searchTimer) clearTimeout(searchTimer);
            searchTimer = setTimeout(function () { searchTimer = null; runGlobalSearch(); }, 220);
        }
        function onGlobalSearchKey(e) {
            if (e && e.key === "Enter") {
                e.preventDefault();
                if (searchTimer) { clearTimeout(searchTimer); searchTimer = null; }
                runGlobalSearch();
            }
        }
        function searchTokens(q, tokens) {
            if (Array.isArray(tokens) && tokens.length) return tokens;
            return String(q || "").toLowerCase().split(/\s+/).filter(Boolean);
        }
        // 远端实例不在本机 /api/search 数据源里：用面板已聚合的 instances 按同一 AND 口径补齐，
        // 保证「一次搜索覆盖所有已接入主机」与左侧列表口径一致。
        function mergeRemoteSearchInstances(data) {
            if (!data || !data.groups) return;
            const tokens = searchTokens(data.q, data.tokens);
            if (!tokens.length) return;
            data.groups.instances = Array.isArray(data.groups.instances) ? data.groups.instances : [];
            data.counts = data.counts || {};
            const seen = {};
            data.groups.instances.forEach(function (h) {
                if (!h || typeof h !== "object") return;
                seen[String(h.sid || h.id)] = true;
            });
            for (const inst of Object.values(instances || {})) {
                if (!inst || typeof inst !== "object") continue;
                const host = inst.host || CDMP_CONST.HOST_LOCAL;
                if (host === CDMP_CONST.HOST_LOCAL) continue; // 本机实例由服务端搜索覆盖
                if (seen[String(inst.sid)]) continue;
                const tags = Array.isArray(inst.tags) ? inst.tags
                    : (inst.tags && typeof inst.tags === "object" ? Object.keys(inst.tags) : []);
                // 只按实例自身字段匹配；主机名/主机 id 的命中由 hosts 类别承担，避免把该主机全部实例带出
                const hay = [inst.sid, inst.name, inst.label, inst.profile_name,
                    inst.note, tags.join(" ")].join(" ").toLowerCase();
                if (!tokens.every(function (t) { return hay.includes(t); })) continue;
                data.groups.instances.push({
                    type: "instance", id: inst.sid, sid: inst.sid,
                    title: String(inst.name || inst.label || inst.sid).slice(0, 80),
                    sub: (inst.host_name || host) + " · " + (inst.status || "-") +
                        (inst.profile_name ? " · " + inst.profile_name : ""),
                    host: host, host_name: inst.host_name || host,
                    status: inst.status || "", tags: tags, note: inst.note || "",
                });
                data.counts.instances = (Number(data.counts.instances) || 0) + 1;
            }
        }
        function fmtSearchTime(ts) {
            const n = Number(ts);
            if (!n) return "";
            const d = new Date(n * 1000);
            return isNaN(d.getTime()) ? "" : d.toLocaleString("zh-CN", { hour12: false });
        }
        function searchHitHtml(h) {
            const type = h.type || "";
            const title = String(h.title || h.id || "");
            const sub = String(h.sub || "");
            let badges = "";
            if (h.group) badges += '<span class="badge host-group-badge">' + esc(h.group) + '</span>';
            if (Array.isArray(h.tags) && h.tags.length) {
                badges += h.tags.slice(0, 6).map(function (t) {
                    return '<span class="badge host-tag-badge">#' + esc(t) + '</span>';
                }).join("");
            }
            if (h.note) badges += '<span class="hintsearch">' + esc(h.note) + '</span>';
            let click = "";
            if (type === "host") click = "pickSearchHost(" + jsArg(h.id) + ")";
            else if (type === "instance") click = "pickSearchInstance(" + jsArg(h.sid || h.id) + ")";
            else if (type === "capture") click = "pickSearchPanel('capture')";
            else if (type === "audit") click = "pickSearchPanel('audit')";
            else if (type === "snippet") click = "pickSearchPanel('snippets')";
            const ts = type === "audit" ? fmtSearchTime(h.ts) : "";
            return '<button type="button" class="search-row search-' + esc(type) + '"' +
                ' onclick="' + click + '" title="点击定位/打开">' +
                '<span class="search-title">' + esc(title.slice(0, 140)) + '</span>' +
                (sub ? '<span class="search-sub">' + esc(sub.slice(0, 180)) +
                    (ts ? ' · ' + esc(ts) : '') + '</span>' : "") +
                badges +
            '</button>';
        }
        function renderSearchResult(data) {
            searchLastResult = data;
            const box = $("searchResults");
            if (!box) return;
            const meta = $("searchMeta");
            const limit = Math.max(1, Math.min(20, Number(data.limit) || 8));
            const counts = data.counts || {};
            const groups = data.groups || {};
            let total = 0;
            SEARCH_GROUP_META.forEach(function (pair) { total += Number(counts[pair[0]] || 0); });
            if (meta) {
                meta.textContent = "共命中 " + total + " 条（每类最多显示 " + limit + " 条）";
            }
            const errorHint = Array.isArray(data.errors) && data.errors.length
                ? '<div class="res-hint topo-err">部分数据源读取失败：' + esc(data.errors.join("；")) + '</div>'
                : "";
            if (!total) {
                box.innerHTML = '<div class="dev-empty">没有找到与「' + esc(String(data.q || "")) +
                    '」匹配的主机、实例、抓包、审计或片段。</div>' + errorHint;
                return;
            }
            let html = "";
            SEARCH_GROUP_META.forEach(function (pair) {
                const key = pair[0], label = pair[1];
                const rows = Array.isArray(groups[key]) ? groups[key] : [];
                const cnt = Number(counts[key] || rows.length || 0);
                if (!rows.length && !cnt) return;
                const shown = rows.slice(0, limit);
                html += '<div class="search-group" data-search-group="' + esc(key) + '">' +
                    '<div class="search-group-head"><span data-i18n="' + esc(label) + '">' + esc(label) + '</span>' +
                    '<span class="search-count">' + cnt + (cnt > shown.length ? '（显示前 ' + shown.length + ' 条）' : '') + '</span></div>' +
                    (shown.length ? shown.map(function (h) { return searchHitHtml(h); }).join("")
                        : '<div class="dev-empty">该类暂无更多结果</div>') +
                '</div>';
            });
            box.innerHTML = html + errorHint;
        }
        async function runGlobalSearch() {
            const qEl = $("searchInput");
            const q = (qEl ? qEl.value : "").trim();
            const typeEl = $("searchType");
            const types = typeEl && typeEl.value ? typeEl.value : "";
            if (!q) { searchLastResult = null; renderSearchIdle(); return; }
            const mySeq = ++searchSeq;
            const box = $("searchResults");
            if (box) box.innerHTML = '<div class="dev-empty">正在搜索…</div>';
            try {
                const url = "/api/search?q=" + encodeURIComponent(q) + "&limit=8" +
                    (types ? "&types=" + encodeURIComponent(types) : "");
                const data = await api(url, {}, 12000);
                if (mySeq !== searchSeq) return; // 输入更快时丢弃旧响应
                mergeRemoteSearchInstances(data);
                renderSearchResult(data);
            } catch (e) {
                if (mySeq !== searchSeq) return;
                if (box) box.innerHTML = '<div class="dev-empty">搜索失败：' + esc(e.message || e) + '</div>';
            }
        }
        function pickSearchHost(id) {
            closeGlobalSearch();
            if (typeof setHostFilter === "function") setHostFilter(id || "all");
        }
        function pickSearchInstance(sid) {
            closeGlobalSearch();
            if (typeof jumpToInstance === "function") jumpToInstance(sid);
        }
        function pickSearchPanel(which) {
            closeGlobalSearch();
            try {
                if (which === "capture" && typeof openSniff === "function") openSniff();
                else if (which === "audit" && typeof openAudit === "function") openAudit();
                else if (which === "snippets" && typeof openSnipLib === "function") openSnipLib();
            } catch (e) {}
        }

        // ---- 27 主机延迟与拓扑 ----
        let topoLoading = false;
        function openTopo() {
            const menu = $("toolMenu");
            if (menu) menu.classList.remove("open");
            const mask = $("topoMask");
            if (!mask) return;
            mask.classList.add("open");
            loadTopo(false);
            if (CDMP_SHARED.onVisibleInterval) {
                CDMP_SHARED.onVisibleInterval("hostTopo", function () {
                    const m = $("topoMask");
                    if (m && m.classList.contains("open")) loadTopo(true);
                }, 8000);
            }
        }
        function closeTopo() {
            const mask = $("topoMask");
            if (mask) mask.classList.remove("open");
            if (CDMP_SHARED.clearTimers) CDMP_SHARED.clearTimers("hostTopo");
        }
        function topoMetric(label, value) {
            return '<div class="topo-metric"><span class="hint">' + esc(label) + '</span><b>' + value + '</b></div>';
        }
        function renderTopo(d) {
            function fmt(v, unit) {
                if (v == null || v === "") return "—";
                const n = Number(v);
                return Number.isFinite(n) ? n.toFixed(1) + unit : "—";
            }
            const box = $("topoBody");
            if (!box) return;
            const rows = Array.isArray(d && d.hosts) ? d.hosts : [];
            if (!rows.length) {
                box.innerHTML = '<div class="dev-empty">暂无主机可探测</div>';
                return;
            }
            let html = '<div class="topo-grid">' + rows.map(function (h) {
                const local = !!h.local;
                const online = local || !!h.online;
                const stateCls = online ? "ok" : "err";
                const stateTxt = local ? "本机" : (h.online ? "在线" : "离线");
                const rtt = fmt(h.rtt_ms, " ms");
                const avg = fmt(h.avg_rtt_ms, " ms");
                const max = fmt(h.max_rtt_ms, " ms");
                const rate = fmt(h.online_rate, "%");
                const samples = Number(h.samples || 0);
                const dist = (h.running == null && h.instances == null) ? "—"
                    : (Number(h.running || 0) + " / " + (h.instances == null ? "?" : Number(h.instances)));
                const badges = (h.group
                        ? '<span class="badge host-group-badge" title="主机分组">' + esc(h.group) + '</span>' : '') +
                    (Array.isArray(h.tags) ? h.tags.map(function (t) {
                        return '<span class="badge host-tag-badge" title="主机标签">#' + esc(t) + '</span>';
                    }).join("") : "");
                return '<div class="res-card topo-card">' +
                    '<div class="topo-head">' +
                        '<span class="res-badge ' + stateCls + '">' + esc(stateTxt) + '</span>' +
                        '<b>' + esc(h.name || h.id) + '</b>' +
                        (h.local ? '' : '<span class="badge host">' + esc(h.id) + '</span>') +
                        badges +
                    '</div>' +
                    '<div class="topo-metrics">' +
                        topoMetric("往返延迟", esc(rtt)) +
                        topoMetric("平均 / 最大", esc(avg) + ' / ' + esc(max)) +
                        topoMetric("在线率", esc(rate) + (samples ? ' <span class="hint">(' + samples + ' 次采样)</span>' : "")) +
                        topoMetric("运行 / 总实例", esc(dist)) +
                    '</div>' +
                    (h.base ? '<div class="res-hint">' + esc(h.base) + '</div>' : '') +
                    (h.error ? '<div class="res-hint topo-err">' + esc(String(h.error).slice(0, 160)) + '</div>' : '') +
                '</div>';
            }).join("") + '</div>';
            const checked = d && d.checked_at ? new Date(d.checked_at * 1000).toLocaleTimeString("zh-CN", { hour12: false }) : "—";
            html += '<div class="res-hint topo-foot">采样时间：' + esc(checked) +
                ' · 缓存 ' + esc(String((d && d.ttl) == null ? 5 : d.ttl)) + ' 秒' +
                (d && d.cached ? "（本次命中缓存）" : "") +
                ' · 延迟为面板到各远端 /api/health 的往返耗时；在线率取最近 20 次采样。</div>';
            box.innerHTML = html;
        }
        async function loadTopo(force) {
            if (topoLoading) return;
            topoLoading = true;
            const box = $("topoBody");
            const hint = $("topoHint");
            if (hint) hint.textContent = "正在探测各主机…";
            try {
                const d = await api("/api/hosts/topology" + (force ? "?force=1" : ""), {}, 15000);
                renderTopo(d || {});
                if (hint) hint.textContent = "";
            } catch (e) {
                if (box) box.innerHTML = '<div class="dev-empty">拓扑探测失败：' + esc(e.message || e) + '</div>';
                if (hint) hint.textContent = "";
            } finally {
                topoLoading = false;
            }
        }

        // ---- 29 高危审批策略（管理员可改）----
        let riskActionIds = [];
        function openRiskPolicy() {
            const menu = $("toolMenu");
            if (menu) menu.classList.remove("open");
            const mask = $("riskMask");
            if (!mask) return;
            mask.classList.add("open");
            loadRiskPolicy();
        }
        function closeRiskPolicy() {
            const mask = $("riskMask");
            if (mask) mask.classList.remove("open");
        }
        async function loadRiskPolicy() {
            const box = $("riskPolicyBody");
            if (box) box.innerHTML = '<div class="dev-empty">加载中…</div>';
            try {
                const d = await api("/api/risk-policy", {}, 8000);
                renderRiskPolicy(d || {});
            } catch (e) {
                if (box) box.innerHTML = '<div class="dev-empty">读取策略失败：' + esc(e.message || e) + '</div>';
            }
        }
        function renderRiskPolicy(d) {
            const box = $("riskPolicyBody");
            if (!box) return;
            const actions = Array.isArray(d.actions) ? d.actions : [];
            riskActionIds = actions.map(function (a) { return a.id; });
            const canEdit = !!(authInfo && authInfo.is_admin);
            let html = '<div class="res-hint" style="margin-bottom:8px">勾选的高危操作在执行前需要二次确认：' +
                '前端弹出风险确认框，确认后向服务端申请一次性审批码（' +
                esc(String(d.ttl == null ? 120 : d.ttl)) + ' 秒有效、绑定操作与目标、最多尝试 5 次）并自动重试。' +
                '未勾选的操作直接执行。</div>';
            html += '<div class="risk-list">' + actions.map(function (a, i) {
                return '<label class="risk-item' + (a.require ? ' on' : '') + '">' +
                    '<input type="checkbox" id="riskChk' + i + '"' + (a.require ? ' checked' : '') +
                        (canEdit ? '' : ' disabled') + '>' +
                    '<span class="risk-main"><b>' + esc(a.label || a.id) + '</b>' +
                    '<span class="badge">' + (a.default ? "默认开启" : "默认关闭") + '</span>' +
                    '<span class="hint">' + esc(a.desc || a.id) + '</span></span></label>';
            }).join("") + '</div>';
            if (!canEdit) {
                const role = (authInfo && authInfo.role) || "admin";
                html += '<div class="res-hint topo-err">当前凭据角色为「' +
                    esc((typeof ROLE_LABELS === "object" && ROLE_LABELS[role]) || role) +
                    '」，只能查看策略；修改需要管理员角色。</div>';
            }
            box.innerHTML = html;
            const btn = $("btnSaveRiskPolicy");
            if (btn) btn.disabled = !canEdit;
        }
        async function saveRiskPolicy() {
            if (!(authInfo && authInfo.is_admin)) {
                toast("该操作需要管理员角色", "error");
                return;
            }
            const require = [];
            riskActionIds.forEach(function (id, i) {
                const el = $("riskChk" + i);
                if (el && el.checked) require.push(id);
            });
            const btn = $("btnSaveRiskPolicy");
            if (btn) btn.disabled = true;
            try {
                const d = await api("/api/risk-policy", {
                    method: "POST", headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ require: require }),
                });
                renderRiskPolicy(d || {});
                toast("高危审批策略已保存", "ok");
            } catch (e) {
                toast("保存失败：" + e.message, "error");
            } finally {
                const b = $("btnSaveRiskPolicy");
                if (b) b.disabled = !(authInfo && authInfo.is_admin);
            }
        }

        // ---- 启动：恢复本地偏好并确认当前角色 ----
        loadHostGroups();
        loadHostPrefs();
        loadWhoami();
