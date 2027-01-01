        // ===================================================================
        // 扩展功能：开发者工具 / 批量执行 / 脚本库 / 模板 / 定时任务 / 审计 / 监控
        // ===================================================================
        // 工具菜单：约 30 项分 5 组，装在可滚动面板里。
        // 1) 开合与定位：按视口剩余空间决定向下/向上展开，并把 max-height 限制到该侧
        //    可用高度——手机上菜单比屏幕高，旧逻辑「放不下就翻到上方」会把菜单顶出视口。
        // 2) 搜索过滤：吸顶输入框，按中文原文或当前译文匹配，回车打开第一项。
        // 3) 选中任一工具后菜单立即收起（弹窗在菜单之上，菜单不该留在背后），Esc 也能关。
        function closeToolMenu() {
            const m = $("toolMenu");
            if (!m) return;
            m.classList.remove("open", "up", "left");
            m.style.maxHeight = "";
            m.style.left = "";
            m.style.right = "";
            const inp = $("toolMenuSearch");
            if (inp) inp.value = "";
            filterToolMenu("");
        }
        function positionToolMenu() {
            const m = $("toolMenu"), wrap = $("toolMore");
            if (!m || !wrap || !m.classList.contains("open")) return;
            const vw = window.innerWidth || document.documentElement.clientWidth || 0;
            const vh = window.innerHeight || document.documentElement.clientHeight || 0;
            if (!vw || !vh) return;
            const btn = wrap.querySelector("button") || wrap;
            const br = btn.getBoundingClientRect();
            // 先清掉上一轮的限高/方向，量出内容自然高度
            m.classList.remove("up");
            m.style.maxHeight = "";
            m.style.left = "";
            m.style.right = "";
            const natural = m.offsetHeight || 0;
            const below = vh - br.bottom - 12;
            const above = br.top - 12;
            // 默认向下展开；只有下方放不下且上方更宽裕时才向上翻
            const useUp = natural > below && above > below;
            if (useUp) m.classList.add("up");
            if (natural > 0) {
                const room = Math.max(120, useUp ? above : below);
                m.style.maxHeight = Math.min(natural, room) + "px";
            }
            // 水平避让：默认右对齐触发按钮，贴到视口边缘时用内联偏移夹回 8px 边距内
            const wr = wrap.getBoundingClientRect();
            let r = m.getBoundingClientRect();
            if (r.left < 8) {
                m.style.left = Math.round(8 - wr.left) + "px";
                m.style.right = "auto";
            }
            r = m.getBoundingClientRect();
            if (r.right > vw - 8) {
                m.style.right = Math.round(8 - (vw - wr.right)) + "px";
                m.style.left = "auto";
            }
        }
        // 工具项的中文原文（i18n 切换语言后 textContent 变成译文，原文存在 _i18nText 里）
        function toolOriginalText(btn) {
            let s = "";
            Array.prototype.forEach.call(btn.childNodes, function (n) {
                if (n.nodeType === 3) {
                    s += (typeof _i18nText !== "undefined" && _i18nText.has(n)) ? _i18nText.get(n) : n.nodeValue;
                }
            });
            return s;
        }
        function filterToolMenu(q) {
            const m = $("toolMenu");
            if (!m) return;
            const kw = String(q || "").trim().toLowerCase();
            let total = 0;
            Array.prototype.forEach.call(m.querySelectorAll(".tool-group"), function (g) {
                let shown = 0;
                Array.prototype.forEach.call(g.querySelectorAll("button"), function (b) {
                    const hay = (toolOriginalText(b) + " " + b.textContent).toLowerCase();
                    const hit = !kw || hay.indexOf(kw) !== -1;
                    b.style.display = hit ? "" : "none";
                    if (hit) shown++;
                });
                g.style.display = shown ? "" : "none";
                total += shown;
            });
            const empty = $("toolMenuEmpty");
            if (empty) empty.hidden = total > 0;
        }
        function selectFirstTool() {
            const m = $("toolMenu");
            if (!m) return;
            const first = Array.prototype.filter.call(
                m.querySelectorAll(".tool-group button"), b => b.style.display !== "none")[0];
            if (first) first.click();
        }
        function toggleToolMenu() {
            const m = $("toolMenu");
            if (!m) return;
            if (m.classList.contains("open")) { closeToolMenu(); return; }
            m.classList.remove("up", "left");
            m.classList.add("open");
            const inp = $("toolMenuSearch");
            if (inp) inp.value = "";
            filterToolMenu("");
            positionToolMenu();
            // 桌面端打开即聚焦搜索框可直接输入；手机端不自动聚焦，避免软键盘顶起遮挡菜单
            const narrow = !!(window.matchMedia && !window.matchMedia("(min-width: 641px)").matches);
            if (inp && !narrow) {
                try { inp.focus(); } catch (e) {}
            }
        }
        document.addEventListener("click", e => {
            const m = $("toolMenu"), wrap = $("toolMore");
            if (!m || !wrap || !m.classList.contains("open")) return;
            const t = e.target;
            if (t && t.closest && t.closest("#toolMenu button")) { closeToolMenu(); return; }
            if (!wrap.contains(t)) closeToolMenu();
        });
        window.addEventListener("resize", function () { positionToolMenu(); });

        // ---- 开发者工具：打开同屏整合页（/devtools），左侧画面 + 右侧原生 DevTools ----
        // 该页是套皮壳，内部仍是 CDP 原生 DevTools，本体不改；「开发者工具」按钮与 D 键
        // 均走 openDev() 打开该页。右侧抽屉只承载运行日志。
        // openNativeDevTools/devToolsTarget 保留供直链与兼容调用使用。
        let devSid = null, devTid = null;
        let devToolsUrlCache = "";

        // 兼容旧调用：抽屉视图切换已废弃，统一回到日志视图。
        function switchSideView(which) {
            if ($("sideViewLog")) $("sideViewLog").classList.add("on");
            if ($("sideTabLog")) $("sideTabLog").classList.add("on");
            logsLoadedAt = 0;
            loadLogs(true);
        }

        function devHasSelection() {
            if (!devSid || !instances[devSid]) { toast("请先选中一个运行中的实例"); return false; }
            return true;
        }

        // 标签 ID：以实时 targets 为准校验，避免用已关闭的缓存/期望标签连出
        // 「No such target id」导致原生 DevTools/抓包 WS 一开就断。
        // 优先级：当前 devTid → 画面区标签 → 缓存首项，但都必须出现在实时列表里；
        // 实时接口失败时才降级信任 devTid，保证断网时仍可用。
        async function devResolveTid() {
            const preferred = devTid || castPreferredTid ||
                (castState && castState.sid === devSid ? castState.tid : "") || "";
            let cachedFirst = "";
            try {
                const cached = JSON.parse(sessionStorage.getItem("tabs_" + devSid) || "[]");
                if (cached.length && cached[0].id) cachedFirst = cached[0].id;
            } catch (e) {}
            try {
                const list = await api("/api/instance/" + encodeURIComponent(devSid) + "/targets");
                const pages = (list.targets || []).filter(t => t.type === "page");
                const ids = pages.map(t => t.id);
                const pick = [preferred, cachedFirst].find(id => id && ids.includes(id)) ||
                    (pages[0] && pages[0].id) || "";
                if (pick) { devTid = pick; return pick; }
                devTid = "";
                return "";
            } catch (e) {
                if (devTid) return devTid;
                if (preferred) { devTid = preferred; return preferred; }
                if (cachedFirst) { devTid = cachedFirst; return cachedFirst; }
                return "";
            }
        }

        // 开发者工具主入口：打开同屏整合页（/devtools?sid=&tid=）。
        // 该页是套皮壳：内部仍是 CDP 原生 DevTools（inspector.html?ws=），
        // 左侧并排浏览器画面，视觉与有头模式按 F12 同屏一致；DevTools 本体不改。
        // 按钮与 D 键统一走这里；新页面负责 activate 标签与两侧 URL 构造。
        async function openDev() {
            const sel = instances[selectedSid];
            if (!sel || sel.status !== CDMP_CONST.STATUS_RUNNING) { toast("请先选中一个运行中的实例"); return; }
            devSid = sel.sid;
            devTid = null;
            const tid = castPreferredTid || (castState && castState.sid === sel.sid ? castState.tid : "");
            if (tid) devTid = tid;
            const resolved = await devResolveTid();
            const base = instancePanelBase(sel) || location.origin;
            let url = base + "/devtools?sid=" + encodeURIComponent(sel.sid);
            if (resolved) url += "&tid=" + encodeURIComponent(resolved);
            // 本机（或走本机代理）用短期票据；直连远端 origin 时票据不被对方
            // 认可，回退 key（与拆分前一致）。
            if (apiKey) {
                const local = base === location.origin;
                url += "&" + (local && ticketValid() ? "ticket=" + encodeURIComponent(uiTicket.v)
                                                     : "key=" + encodeURIComponent(apiKey));
            }
            const w = window.open(url, "_blank", "noopener");
            if (!w) toast("弹窗被拦截，请允许本站点打开新窗口");
            else toast("已打开同屏开发者工具", "ok");
        }

        // 兼容旧调用：增强抽屉入口现等价于开发者工具主入口。
        function openEnhanceDrawer() { openDev(); }

        function closeDev() { switchSideView("log"); }

        // 新增并列模式入口：低暴露抓包 / 暴露度体检页 /quiet。
        // 与 openDev 相同的实例选择、票据/密钥回填，只换目标路径；
        // 不调用 devResolveTid、不改 devSid/devTid，对原有 openDev 与 D 键零副作用。
        async function openQuiet() {
            const sel = instances[selectedSid];
            if (!sel || sel.status !== CDMP_CONST.STATUS_RUNNING) { toast("请先选中一个运行中的实例"); return; }
            const base = instancePanelBase(sel) || location.origin;
            let url = base + "/quiet?sid=" + encodeURIComponent(sel.sid);
            const tid = castPreferredTid || (castState && castState.sid === sel.sid ? castState.tid : "");
            if (tid) url += "&tid=" + encodeURIComponent(tid);
            if (apiKey) {
                const local = base === location.origin;
                url += "&" + (local && ticketValid() ? "ticket=" + encodeURIComponent(uiTicket.v)
                                                     : "key=" + encodeURIComponent(apiKey));
            }
            const w = window.open(url, "_blank", "noopener");
            if (!w) toast("弹窗被拦截，请允许本站点打开新窗口");
            else toast("已打开低暴露抓包", "ok");
        }

        // 全局抓包：常驻订阅所有实例所有标签的请求，汇总到 /sniff 展示。
        // 入口不需要选中实例（抓取范围是全局），只需回填票据/密钥。
        function openSniff() {
            $("toolMenu").classList.remove("open");
            const base = location.origin;
            let url = base + "/sniff";
            if (apiKey) {
                url += "&" + (ticketValid() ? "ticket=" + encodeURIComponent(uiTicket.v)
                                             : "key=" + encodeURIComponent(apiKey));
            }
            const w = window.open(url, "_blank", "noopener");
            if (!w) toast("弹窗被拦截，请允许本站点打开新窗口");
            else toast("已打开全局抓包", "ok");
        }

        // 原生 DevTools：复用同源代理的 inspector.html + CDP WS。
        // 本机路径 /<port>/devtools/...；远端主机路径 /remote/<host>/<port>/devtools/...。
        // 远端静态前端由通用远端 HTTP 代理转发，WS 由 remote_ws_proxy 注入远端密钥。
        async function devToolsTarget() {
            if (!devHasSelection()) return null;
            const sel = instances[devSid];
            const tid = await devResolveTid();
            if (!tid) {
                toast("未获取到当前标签，请先在画面区打开一个页面");
                return null;
            }
            const port = sel.debug_port;
            if (!port) { toast("该实例未暴露 CDP 端口"); return null; }
            // 关键：必须先把目标标签切到前台再连 DevTools。Chrome 会冻结后台标签
            // （页面显示「此标签页不活跃」），此时 DevTools 能连上 CDP，但 Network
            // 面板显示「正在录制网络活动」却抓不到任何请求，等同于不可用。
            // 画面区 VNC 模式本来就会 activate 当前标签，直接打开 inspector.html
            // 或从详情栏进 DevTools 时没有这一步，故在此补齐。屏幕锁期间不抢前台。
            if (!screenLocked) {
                try {
                    await api(
                        "/api/instance/" + encodeURIComponent(devSid) +
                            "/targets/" + encodeURIComponent(tid) + "/activate",
                        { method: "POST" }
                    );
                    // 等待浏览器把标签切到前台、解除冻结后再让 iframe 建连，
                    // 否则 DevTools 可能在标签仍冻结时就完成握手而抓不到活动。
                    await new Promise(r => setTimeout(r, 250));
                } catch (e) { /* 激活失败不阻断 DevTools，headless 下可能不支持 */ }
            }
            const prefix = (sel.host && sel.host !== CDMP_CONST.HOST_LOCAL)
                ? "/remote/" + encodeURIComponent(sel.host) : "";
            // 关键：Chrome DevTools frontend 的 ?ws= 参数只接受 "主机:端口/路径"，
            // 它会自行补 ws:// 或 wss:// 前缀。若这里传完整 ws://... URL，frontend
            // 会拼成 ws://ws//host...，DNS 解析失败并弹「Debugging connection was
            // closed」（提示 --remote-allow-origins 同样是误导性通用文案）。
            // 故此处只给 host + 路径；wss 由 frontend 依据页面 https 协议自动选择。
            // prefix 为空或 /remote/<host> 都由本机 guard 校验——带短期票据即可。
            const authQ = !apiKey ? "" : (ticketValid()
                ? "?ticket=" + encodeURIComponent(uiTicket.v)
                : "?key=" + encodeURIComponent(apiKey));
            const wsPath = location.host + prefix + "/" + port +
                "/devtools/page/" + tid + authQ;
            const url = location.origin + prefix + "/" + port +
                "/devtools/inspector.html?ws=" + encodeURIComponent(wsPath);
            return { url: url, ws: wsPath, tid: tid, port: port, prefix: prefix };
        }

        async function openNativeDevTools() {
            const t = await devToolsTarget();
            if (!t) return;
            devToolsUrlCache = t.url;
            const w = window.open(t.url, "_blank", "noopener");
            if (!w) toast("弹窗被拦截，请允许本站点打开新窗口");
            else toast("已在新窗口打开原生 DevTools", "ok");
        }

        // ---- 批量执行 ----
        // 收集当前已打开画面的实例标签作为批量目标（批量执行 / 批量打开网址共用）。
        function collectBatchTargets() {
            const targets = [];
            for (const i of Object.values(instances || {})) {
                if (!i || typeof i !== "object") continue;
                let tids = [];
                try { tids = JSON.parse(sessionStorage.getItem("tabs_" + i.sid) || "[]"); } catch (e) {}
                const tid = (tids[0] || {}).id;
                if (tid) targets.push({ sid: i.sid, tid: tid });
            }
            return targets;
        }
        function openBatch() { $("toolMenu").classList.remove("open"); $("batchMask").classList.add("open"); }
        function closeBatch() { $("batchMask").classList.remove("open"); }
        function runBatch() {
            const expr = $("batchCode").value.trim();
            if (!expr) { toast("请输入 JS 代码"); return; }
            const targets = collectBatchTargets();
            if (!targets.length) { toast("暂无可用标签页，请先打开实例画面"); return; }
            $("batchResult").style.display = "block";
            $("batchResult").textContent = "执行中…";
            api("/api/batch/exec", {
                method: "POST", headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ targets: targets, method: "Runtime.evaluate",
                    params: { expression: expr, returnByValue: true } })
            }).then(d => {
                $("batchResult").textContent = (d.results || []).map(r =>
                    (r.ok ? "✓ " : "✗ ") + r.sid.slice(0, 8) + " " +
                    (r.ok ? JSON.stringify(r.result && r.result.result && r.result.result.value) : r.error)
                ).join("\n");
                toast("批量执行完成", "ok");
            }).catch(e => { $("batchResult").textContent = "失败: " + e.message; });
        }
        function openBatchUrl() { $("toolMenu").classList.remove("open"); $("batchUrlMask").classList.add("open"); }
        function closeBatchUrl() { $("batchUrlMask").classList.remove("open"); }
        function runBatchUrl() {
            const url = $("batchUrlInput").value.trim();
            if (!url) { toast("请输入要打开的网址"); return; }
            const targets = collectBatchTargets();
            if (!targets.length) { toast("暂无可用标签页，请先打开实例画面"); return; }
            $("batchUrlResult").style.display = "block";
            $("batchUrlResult").textContent = "执行中…";
            api("/api/batch/exec", {
                method: "POST", headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ targets: targets, method: "Page.navigate",
                    params: { url: url } })
            }).then(d => {
                const results = d.results || [];
                if (!results.length) {
                    $("batchUrlResult").textContent = "未返回执行结果";
                    toast("批量打开未返回结果", "warn");
                    return;
                }
                const okCount = results.filter(r => r.ok).length;
                $("batchUrlResult").textContent = results.map(r =>
                    (r.ok ? "✓ " : "✗ ") + String(r.sid || "").slice(0, 8) + " " +
                    (r.ok ? "已跳转" : (r.error || "失败"))
                ).join("\n");
                toast("批量打开完成：" + okCount + "/" + results.length + " 成功", okCount === results.length ? "ok" : "error");
            }).catch(e => { $("batchUrlResult").textContent = "失败: " + e.message; });
        }

        // ---- 脚本片段库 ----
        function openSnipLib() { $("toolMenu").classList.remove("open"); $("snipLibMask").classList.add("open"); loadSnippets(); }
        function closeSnipLib() { $("snipLibMask").classList.remove("open"); }
        function loadSnippets() {
            api("/api/snippets").then(d => {
                const el = $("snipList");
                el.innerHTML = (d.snippets || []).length ? d.snippets.map(s =>
                    '<div class="dev-card"><div class="t">' + esc(s.name) +
                    (s.group ? ' <span class="badge">' + esc(s.group) + '</span>' : '') + '</div>' +
                    '<div class="m">' + esc((s.code || "").slice(0, 80)) + '</div>' +
                    '<div class="dev-toolbar" style="margin-top:8px">' +
                    '<button class="btn-mini" onclick="useSnippet(' + jsArg(s.id) + ')">载入</button>' +
                    '<button class="btn-mini" onclick="deleteSnippet(' + jsArg(s.id) + ')">删除</button></div></div>'
                ).join("") : '<div class="dev-empty">暂无片段，输入代码后点「保存当前」</div>';
            }).catch(e => toast("加载片段失败: " + e.message, "error"));
        }
        function saveSnippet() {
            const name = $("snipName").value.trim(), code = $("snipCode").value;
            if (!name) { toast("请输入片段名称"); return; }
            api("/api/snippets", { method: "POST", headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ name: name, code: code,
                    group: ($("snipGroup") || {}).value ? $("snipGroup").value.trim() : "" }) })
                .then(() => { $("snipName").value = ""; toast("片段已保存", "ok"); loadSnippets(); })
                .catch(e => toast("保存失败: " + e.message, "error"));
        }
        function useSnippet(id) {
            api("/api/snippets").then(d => {
                const s = (d.snippets || []).find(x => x.id === id);
                if (s) {
                    $("snipCode").value = s.code; $("snipName").value = s.name;
                    const g = $("snipGroup"); if (g) g.value = s.group || "";
                }
            }).catch(e => toast("加载片段失败: " + e.message, "error"));
        }
        async function deleteSnippet(id) {
            if (!await ask("确定删除这个脚本片段？删除后无法恢复。", { title: "删除片段", okText: "删除", danger: true })) return;
            api("/api/snippets/" + encodeURIComponent(id), { method: "DELETE" })
                .then(() => { toast("片段已删除", "ok"); loadSnippets(); })
                .catch(e => toast("删除失败: " + e.message, "error"));
        }

        // ---- 实例配置模板 ----
        function openTpl() { $("toolMenu").classList.remove("open"); $("tplMask").classList.add("open"); loadTpls(); }
        function closeTpl() { $("tplMask").classList.remove("open"); }
        function loadTpls() {
            api("/api/templates").then(d => {
                const el = $("tplList");
                el.innerHTML = (d.templates || []).length ? d.templates.map(t =>
                    '<div class="dev-card"><div class="t">' + esc(t.name) + '</div>' +
                    '<div class="m">' + esc(JSON.stringify(t.config || {}).slice(0, 90)) + '</div>' +
                    '<div class="dev-toolbar" style="margin-top:8px">' +
                    '<button class="btn-mini" onclick="applyTpl(' + jsArg(t.id) + ')">应用</button>' +
                    '<button class="btn-mini" onclick="deleteTpl(' + jsArg(t.id) + ')">删除</button></div></div>'
                ).join("") : '<div class="dev-empty">暂无模板</div>';
            }).catch(e => toast("加载模板失败: " + e.message, "error"));
        }
        function saveCurrentAsTemplate() {
            const name = $("tplName").value.trim();
            if (!name) { toast("请输入模板名称"); return; }
            const config = {
                profile_mode: $("createMode") ? $("createMode").value : "new",
                browser_mode: $("createBrowser") ? $("createBrowser").value : "full",
                browser_launcher: $("createLauncher") ? $("createLauncher").value : "chrome",
                browser_stealth: !!($("createStealth") && $("createStealth").checked),
                timezone: $("createTimezone") ? $("createTimezone").value : "",
                quality: settings.quality, snapRate: settings.snapRate,
                captureMode: settings.captureMode, proxy: $("createProxy") ? $("createProxy").value : "",
            };
            api("/api/templates", { method: "POST", headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ name: name, config: config }) })
                .then(() => { $("tplName").value = ""; toast("模板已保存", "ok"); loadTpls(); })
                .catch(e => toast("保存失败: " + e.message, "error"));
        }
        let tplCache = [];
        function applyTpl(id) {
            api("/api/templates").then(d => {
                const t = (d.templates || []).find(x => x.id === id);
                if (!t) return;
                const c = t.config || {};
                if ($("createMode") && c.profile_mode) $("createMode").value = c.profile_mode;
                if ($("createBrowser") && c.browser_mode) $("createBrowser").value = c.browser_mode;
                if ($("createLauncher") && c.browser_launcher) $("createLauncher").value = c.browser_launcher;
                if ($("createProxy") && c.proxy != null) $("createProxy").value = c.proxy;
                if (c.quality) setQuality(c.quality);
                if (c.snapRate) setSnapRate(c.snapRate);
                if (c.captureMode) setCaptureMode(c.captureMode);
                closeTpl(); openCreate();
                // 伪装勾选必须放在 openCreate() 之后：那里会用 localStorage 回填
                // 「上次的选择」，先写会被它盖掉。模板里没这一项时保持回填结果。
                if ($("createStealth") && c.browser_stealth != null) {
                    $("createStealth").checked = !!c.browser_stealth;
                }
                // 时区同样放在 openCreate() 之后，否则会被「上次选择」回填覆盖。
                if ($("createTimezone") && c.timezone != null && tzValid(c.timezone)) {
                    $("createTimezone").value = String(c.timezone || "").trim();
                }
                toast("模板已应用到新建弹窗", "ok");
            }).catch(e => toast("应用模板失败: " + e.message, "error"));
        }
        async function deleteTpl(id) {
            if (!await ask("确定删除这个实例配置模板？删除后无法恢复。", { title: "删除模板", okText: "删除", danger: true })) return;
            api("/api/templates/" + encodeURIComponent(id), { method: "DELETE" })
                .then(() => { toast("模板已删除", "ok"); loadTpls(); })
                .catch(e => toast("删除失败: " + e.message, "error"));
        }

        // ---- 定时任务 ----
        function openSched() { $("toolMenu").classList.remove("open"); $("schedMask").classList.add("open"); loadScheds(); }
        function closeSched() { $("schedMask").classList.remove("open"); }
        function loadScheds() {
            api("/api/schedules").then(d => {
                const el = $("schedList");
                el.innerHTML = (d.schedules || []).length ? d.schedules.map(s =>
                    '<div class="dev-card"><div class="t">' + esc(s.name) + (s.enabled ? '' : ' (停用)') +
                    (s.last_status === "fail" ? ' <span class="badge" style="color:var(--danger)">失败</span>' : '') + '</div>' +
                    '<div class="m">' + esc(s.action) + ' · ' + (s.cron ? 'cron ' + esc(s.cron) : '每 ' + s.interval_sec + ' 秒') + '<br>' +
                    (s.last_run ? '上次: ' + new Date(s.last_run * 1000).toLocaleString() : '尚未运行') +
                    (s.next_run ? ' · 下次: ' + new Date(s.next_run * 1000).toLocaleString() : '') + '</div>' +
                    '<div class="dev-toolbar" style="margin-top:8px">' +
                    '<button class="btn-mini" onclick="runSchedNow(' + jsArg(s.id) + ')">立即执行</button>' +
                    '<button class="btn-mini" onclick="toggleSched(' + jsArg(s.id) + ',' + !s.enabled + ')">' +
                    (s.enabled ? '停用' : '启用') + '</button>' +
                    '<button class="btn-mini" onclick="deleteSched(' + jsArg(s.id) + ')">删除</button></div></div>'
                ).join("") : '<div class="dev-empty">暂无定时任务</div>';
            }).catch(e => toast("加载任务失败: " + e.message, "error"));
        }
        function saveSchedule() {
            const name = $("schedName").value.trim();
            if (!name) { toast("请输入任务名称"); return; }
            const action = $("schedAction").value;
            const body = { name: name, action: action,
                interval_sec: parseInt($("schedInterval").value, 10) || 3600, enabled: true };
            const cronEl = $("schedCron");
            const cron = cronEl ? cronEl.value.trim() : "";
            if (cron) {
                // 5 段 cron：分 时 日 月 周；后端仍会再校验一次
                if (cron.split(/\s+/).length !== 5) { toast("cron 需为 5 段：分 时 日 月 周"); return; }
                body.cron = cron;
            }
            if (action === "eval") {
                body.expression = $("schedExpr").value.trim();
                if (!body.expression) { toast("请输入要执行的 JS"); return; }
                const targets = [];
                for (const i of Object.values(instances)) {
                    let tids = []; try { tids = JSON.parse(sessionStorage.getItem("tabs_" + i.sid) || "[]"); } catch (e) {}
                    const tid = (tids[0] || {}).id || (i.sid === selectedSid ? castPreferredTid : "");
                    if (tid) targets.push({ sid: i.sid, tid: tid });
                }
                body.targets = targets.slice(0, 50);
            } else {
                body.sid = selectedSid || "";
                if (!body.sid) { toast("请先选中一个实例"); return; }
            }
            api("/api/schedules", { method: "POST", headers: { "Content-Type": "application/json" },
                body: JSON.stringify(body) })
                .then(() => { $("schedName").value = ""; toast("任务已添加", "ok"); loadScheds(); })
                .catch(e => toast("添加失败: " + e.message, "error"));
        }
        function runSchedNow(id) {
            api("/api/schedules/" + encodeURIComponent(id) + "/run", { method: "POST" })
                .then(() => { toast("已立即执行，稍后查看执行历史", "ok"); setTimeout(loadScheds, 800); })
                .catch(e => toast("执行失败: " + e.message, "error"));
        }
        function toggleSched(id, enabled) {
            api("/api/schedules").then(d => {
                const s = (d.schedules || []).find(x => x.id === id);
                if (!s) { toast("任务不存在，可能已被删除", "error"); return; }
                s.enabled = enabled;
                return api("/api/schedules", { method: "POST", headers: { "Content-Type": "application/json" },
                    body: JSON.stringify(s) }).then(() => { toast(enabled ? "任务已启用" : "任务已停用", "ok"); loadScheds(); });
            }).catch(e => toast((enabled ? "启用" : "停用") + "失败: " + e.message, "error"));
        }
        async function deleteSched(id) {
            if (!await ask("确定删除这个定时任务？删除后不再自动执行。", { title: "删除定时任务", okText: "删除", danger: true })) return;
            api("/api/schedules/" + encodeURIComponent(id), { method: "DELETE" })
                .then(() => { toast("任务已删除", "ok"); loadScheds(); })
                .catch(e => toast("删除失败: " + e.message, "error"));
        }

        // ---- 操作审计 ----
        let auditRows = [];        // 最近一次拉取的全部审计行
        let auditQuery = "";       // 搜索关键字（动作 / sid / 主机 / 详情，忽略大小写）
        let auditSearchTimer = null;
        function auditLine(r) {
            return "[" + new Date(r.ts * 1000).toLocaleString() + "] " +
                esc(r.action) + (r.sid ? " " + esc(r.sid.slice(0, 8)) : "") +
                (r.host && r.host !== CDMP_CONST.HOST_LOCAL ? " @" + esc(r.host) : "") +
                (r.detail ? " — " + esc(r.detail) : "");
        }
        function auditMatched() {
            const q = auditQuery.trim().toLowerCase();
            if (!q) return auditRows;
            return auditRows.filter(r => {
                const hay = [r.action, r.sid, r.host, r.detail, new Date(r.ts * 1000).toLocaleString()]
                    .filter(Boolean).join(" ").toLowerCase();
                return hay.indexOf(q) >= 0;
            });
        }
        function renderAudit() {
            const el = $("auditList");
            if (!el) return;
            const rows = auditMatched();
            const cnt = $("auditCount");
            if (cnt) {
                cnt.textContent = auditQuery.trim()
                    ? "匹配 " + rows.length + " / " + auditRows.length + " 条"
                    : "最近 " + auditRows.length + " 条语义化操作记录";
            }
            el.innerHTML = rows.length ? rows.map(r =>
                '<div class="lvl-info">' + auditLine(r) + "</div>"
            ).join("") : '<div class="dev-empty">' +
                (auditQuery.trim() ? "没有匹配「" + esc(auditQuery.trim()) + "」的记录，换个关键字试试" : "暂无操作记录") + "</div>";
        }
        function openAudit() {
            $("toolMenu").classList.remove("open");
            $("auditMask").classList.add("open");
            if ($("auditSearch")) $("auditSearch").value = "";
            auditQuery = "";
            loadAudit();
        }
        function closeAudit() { $("auditMask").classList.remove("open"); }
        function loadAudit() {
            api("/api/audit").then(d => {
                auditRows = Array.isArray(d.rows) ? d.rows : [];
                renderAudit();
            }).catch(e => {
                const el = $("auditList");
                if (el) el.innerHTML = '<div class="dev-empty">加载审计失败：' + esc(CDMP_SHARED.errText(e)) + "</div>";
                toast("加载审计失败: " + e.message, "error");
            });
        }
        // 审计搜索：输入防抖 160ms，纯前端过滤，不再发接口
        function onAuditSearch() {
            if (auditSearchTimer) clearTimeout(auditSearchTimer);
            auditSearchTimer = setTimeout(() => {
                auditSearchTimer = null;
                auditQuery = $("auditSearch") ? $("auditSearch").value : "";
                renderAudit();
            }, 160);
        }
        async function copyAudit() {
            const rows = auditMatched();
            if (!rows.length) { toast("当前没有可复制的审计记录", "warn"); return; }
            const text = rows.map(r => {
                const plain = "[" + new Date(r.ts * 1000).toLocaleString() + "] " + r.action +
                    (r.sid ? " " + r.sid.slice(0, 8) : "") +
                    (r.host && r.host !== CDMP_CONST.HOST_LOCAL ? " @" + r.host : "") +
                    (r.detail ? " — " + r.detail : "");
                return plain;
            }).join("\n");
            try {
                await writeClipboard(text);
                toast("已复制 " + rows.length + " 条审计记录", "ok");
            } catch (e) {
                toast("复制失败，请手动选中日志复制", "error");
            }
        }
        async function clearAudit() {
            if (!await ask("清空全部审计记录？删除后无法恢复，请确认已留存需要的证据。",
                { title: "清空审计", okText: "清空", danger: true })) return;
            try {
                await api("/api/audit", { method: "DELETE" });
                toast("审计已清空", "ok");
                loadAudit();
            } catch (e) {
                toast("清空审计失败: " + e.message + "，记录可能仍在，请重试", "error");
            }
        }

        // ---- 资源监控 ----
        function openRes() { $("toolMenu").classList.remove("open"); $("resMask").classList.add("open"); loadMetrics(); }
        function closeRes() { $("resMask").classList.remove("open"); }
        function loadMetrics() {
            api("/api/metrics").then(d => {
                const el = $("resList");
                // 内存按 KB/MB/GB 自动换算（_resFmtBytes 在 08-resilience.js 中定义）
                const fmtMem = function (n) {
                    return typeof _resFmtBytes === "function"
                        ? _resFmtBytes(n) : Math.round((Number(n) || 0) / 1048576) + " MB";
                };
                el.innerHTML = (d.metrics || []).length ? d.metrics.map(m =>
                    '<div class="dev-card"><div class="t">' + esc(String(m.sid || "").slice(0, 8)) + '</div>' +
                    '<div class="m">CPU ' + m.cpu_pct + '% · 内存 ' +
                    fmtMem(m.mem_used) + '/' + fmtMem(m.mem_limit) + '</div>' +
                    '<div class="dev-meter"><i style="width:' + Math.min(100, m.mem_pct) + '%"></i></div></div>'
                ).join("") : '<div class="dev-empty">暂无运行实例</div>';
            }).catch(e => toast("加载监控失败: " + e.message, "error"));
        }

        // ---- 快捷键与主题 ----
        // 主题清单：dark / light 为基础主题；其余为角色主题（配色变量 + 右下角立绘装饰，
        // 立绘为项目自制生成的原创角色插画，见 app/static/themes/）。
        const THEMES = [
            { id: "dark", name: "深色", desc: "默认暗色", swatches: ["#0e1016", "#5b8cff"], art: "",
              preview: { bg: "#0e1016", surface: "#1c2030", accent: "#5b8cff", muted: "#8b90a5" } },
            { id: "light", name: "浅色", desc: "明亮清爽", swatches: ["#f4f6fb", "#3b6fe0"], art: "",
              preview: { bg: "#eef1f8", surface: "#ffffff", accent: "#3b6fe0", muted: "#6b7390" } },
            { id: "sakura", name: "樱·初雪", desc: "和风樱色 · 原创立绘", swatches: ["#170f1f", "#ff7eb6"], art: "sakura" },
            { id: "nocturne", name: "星野·夜曲", desc: "星夜霓虹 · 原创立绘", swatches: ["#070d1e", "#4fc8ff"], art: "nocturne" },
            { id: "crimson", name: "绯月·夜宴", desc: "哥特暗红 · 原创立绘", swatches: ["#120a0e", "#e2495c"], art: "crimson" },
            { id: "mint", name: "青柠·夏日", desc: "清新薄荷 · 原创立绘", swatches: ["#eefaf6", "#16a88a"], art: "mint" },
        ];
        const THEME_IDS = THEMES.map(t => t.id);
        function themeInfo(id) {
            for (const t of THEMES) if (t.id === id) return t;
            return THEMES[0];
        }
        let uiTheme = "dark";
        // 存储被禁用时（沙箱 iframe / 隐私模式）getItem 会抛 SecurityError，必须兜住，
        // 否则会中断本文件后续的 MASK_CLOSE / 焦点观察器 / 快捷键等全部初始化。
        try { uiTheme = localStorage.getItem("uiTheme") || "dark"; } catch (e) {}
        if (THEME_IDS.indexOf(uiTheme) < 0) uiTheme = "dark";
        // persist=false 用于响应其它标签页的 storage 事件：只改本页 DOM，绝不写回
        // localStorage（否则脏值被规范化后写回，会在标签页之间来回触发 storage 事件）。
        function applyTheme(t, persist) {
            // 白名单校验：脏数据（旧版本/手改 localStorage）一律回退深色
            if (THEME_IDS.indexOf(t) < 0) t = "dark";
            uiTheme = t;
            const html = document.documentElement;
            if (t === "dark") html.removeAttribute("data-theme");
            else html.setAttribute("data-theme", t);
            // 浏览器标签 favicon 跟随主题换色（桌面 exe 图标为固定深色，不随页面切换）
            if (window.CDMP_THEME_INIT) window.CDMP_THEME_INIT.apply(t, false);
            if (persist !== false) {
                try { localStorage.setItem("uiTheme", t); } catch (e) {}
            }
            // 切换瞬间开启约 280ms 颜色过渡，避免深浅主题硬切闪变（首屏 applyTheme 无 body 不触发）
            const _html = document.documentElement;
            if (persist !== false && document.body && _html) {
                _html.classList.add("theme-anim");
                clearTimeout(applyTheme._animTimer);
                applyTheme._animTimer = setTimeout(() => _html.classList.remove("theme-anim"), 300);
            }
            syncThemeQuick(t);
            // 主题中心开着时（例如远端主机同步过来新主题）同步刷新卡片高亮
            const _tm = document.getElementById("themeMask");
            if (_tm && _tm.classList.contains("open")) renderThemeGrid();
        }
        applyTheme(uiTheme);
        // 顶栏一键深/浅按钮：显示当前明暗（图标 + 文案），点击调用 setTheme 同步偏好到各主机。
        function syncThemeQuick(t) {
            const ico = $("themeQuickIco"), lab = $("themeQuickLabel");
            const light = (t === "light" || t === "mint");
            if (ico) ico.setAttribute("href", light ? "#i-sun" : "#i-moon");
            if (lab) {
                const key = light ? "浅色" : "深色";
                lab.setAttribute("data-i18n", key);
                lab.textContent = (typeof T === "function") ? T(key) : key;
            }
        }
        function toggleThemeQuick() {
            setTheme((uiTheme === "light" || uiTheme === "mint") ? "dark" : "light");
        }
        function closeTheme() { $("themeMask").classList.remove("open"); }
        function themeCardPreview(t) {
            if (t.art) {
                return '<div class="theme-card-art" style="background-image:url(/static/themes/' + t.art + '-thumb.webp)"></div>';
            }
            // 深色 / 浅色：用主题配色画一个迷你界面（顶栏按钮 + 侧栏列表 + 主区域）
            const p = t.preview || { bg: t.swatches[0], surface: t.swatches[0], accent: t.swatches[1], muted: t.swatches[1] };
            return '<div class="theme-card-art base" style="--p-bg:' + p.bg + ';--p-surface:' + p.surface + ';--p-accent:' + p.accent + ';--p-muted:' + p.muted + '">'
                + '<div class="t-mock"><div class="t-side"><i></i><i></i><i></i><i></i></div>'
                + '<div class="t-main"><b></b><span></span><span></span><span></span></div></div></div>';
        }
        function renderThemeGrid() {
            const grid = $("themeGrid");
            if (!grid) return;
            grid.innerHTML = THEMES.map(t => {
                const on = t.id === uiTheme;
                // data-i18n 显式标记：卡片在 data-i18n-raw 容器内（防止用户数据被误翻），
                // 但主题名/描述/「使用中」是静态文案，要按当前语言翻译。
                return '<button type="button" class="theme-card' + (on ? ' on' : '') + '" data-theme-id="' + t.id + '" aria-pressed="' + (on ? 'true' : 'false')
                    + '" onclick="setTheme(' + jsArg(t.id) + ')" title="' + esc(t.name) + '">'
                    + themeCardPreview(t)
                    + '<div class="theme-card-meta"><span class="theme-card-name" data-i18n="' + esc(t.name) + '">' + esc(t.name) + '</span>'
                    + '<span class="theme-card-desc" data-i18n="' + esc(t.desc) + '">' + esc(t.desc) + '</span>'
                    + '<span class="theme-dots"><i style="background:' + t.swatches[0] + '"></i><i style="background:' + t.swatches[1] + '"></i></span></div>'
                    + (on ? '<span class="theme-card-on" data-i18n="使用中">使用中</span>' : '')
                    + '</button>';
            }).join("");
            // observer 对 data-i18n-raw 容器内的新增节点整体跳过，这里显式翻译一次
            if (typeof i18nWalk === "function") i18nWalk(grid);
        }
        function openTheme() {
            $("toolMenu").classList.remove("open");
            renderThemeGrid();
            $("themeMask").classList.add("open");
            const cur = document.querySelector("#themeGrid .theme-card.on");
            if (cur) { try { cur.focus(); } catch (e) {} }
        }
        function setTheme(id) {
            applyTheme(id);
            pushPrefs();
            renderThemeGrid();
            // 重绘后原按钮已销毁，把焦点还给当前选中的卡片（键盘用户不丢焦点）
            const cur = document.querySelector("#themeGrid .theme-card.on");
            if (cur) { try { cur.focus(); } catch (e) {} }
            toast("已切换到「" + themeInfo(uiTheme).name + "」主题", "ok");
        }
        // R4-05：mask id → 关闭函数显式映射，覆盖全部弹窗，Esc 不再只认其中 7 个。
        // 用箭头函数延迟到调用时才解析函数名，避免脚本尚未加载完成时取值报错。
        const MASK_CLOSE = {
            stopMask: () => closeStopDialog(), shareMask: () => closeShare(),
            createMask: () => closeCreate(), askMask: () => resolveAsk(false),
            importMask: () => closeImportProfile(), settingsMask: () => closeSettings(),
            keyMask: () => closeKey(), cdpInfoMask: () => closeCdpInfo(),
            snippetMask: () => closeSnippet(), batchMask: () => closeBatch(),
            snipLibMask: () => closeSnipLib(), tplMask: () => closeTpl(),
            schedMask: () => closeSched(), auditMask: () => closeAudit(),
            resMask: () => closeRes(), recMask: () => closeRec(),
            remoteMask: () => closeRemote(), injectMask: () => closeInject(),
            themeMask: () => closeTheme(),
            resilienceMask: () => closeResilience(),
            trigMask: () => closeTrig(), actMask: () => closeAct(),
            histMask: () => closeHist(), recEditMask: () => closeRecEdit(),
            // 第 11 轮（清单 25–29）：跨主机搜索 / 主机拓扑 / 高危审批策略 / 主机分组标签。
            searchMask: () => closeGlobalSearch(), topoMask: () => closeTopo(),
            riskMask: () => closeRiskPolicy(), hostMetaMask: () => closeHostMetaEdit(),
            // 第 12 轮（清单 31–36）：拦截策略 / 泄漏扫描 / 登录锁定 / TLS 证书 / 审计链 / 脱敏规则。
            interceptMask: () => closeIntercept(), leakMask: () => closeLeakScan(),
            lockoutMask: () => closeLockouts(), tlsMask: () => closeTls(),
            auditChainMask: () => closeAuditChain(), redactMask: () => closeRedactRules(),
        };
        // R4-05 焦点管理：集中观察 .mask 的 open 切换，不逐个改 18 个 open 函数。
        // 打开时记住触发元素、聚焦弹窗内首个可交互项（若 open 函数已聚焦内部则不强抢）；
        // 关闭时把焦点归还触发元素。MutationObserver 回调为微任务，属性过滤限制开销。
        const _maskFocus = new WeakMap();
        function focusFirstInMask(el) {
            if (el.contains(document.activeElement)) return;  // open 函数已自行聚焦则不覆盖
            const cands = el.querySelectorAll('button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), a[href], [tabindex]:not([tabindex="-1"])');
            if (cands.length) { try { cands[0].focus(); } catch (e) {} }
        }
        try {
            new MutationObserver(muts => {
                muts.forEach(m => {
                    if (m.attributeName !== "class") return;
                    const el = m.target;
                    if (!el.classList || !el.classList.contains("mask")) return;
                    const prev = _maskFocus.get(el) || {};
                    const nowOpen = el.classList.contains("open");
                    if (nowOpen && !prev.open) {
                        _maskFocus.set(el, { open: true, opener: document.activeElement });
                        focusFirstInMask(el);
                    } else if (!nowOpen && prev.open) {
                        _maskFocus.set(el, { open: false, opener: null });
                        const op = prev.opener;
                        if (op && op.isConnected && typeof op.focus === "function") {
                            try { op.focus(); } catch (e) {}
                        }
                    }
                });
            }).observe(document.body, { attributes: true, attributeFilter: ["class"], subtree: true });
        } catch (e) {}
        document.addEventListener("keydown", e => {
            // R4-05：Escape 判定必须在 INPUT guard 之前——否则在密钥框/新建框等
            // 输入框内按 Esc 会被下面这行吞掉，弹窗关不掉。其它快捷键仍遵守 guard。
            if (e.key === "Escape") {
                const openMasks = document.querySelectorAll(".mask.open");
                if (openMasks.length) {
                    e.preventDefault();
                    // 只关最上层：DOM 中最后一个 open 的 mask 位于最前。
                    const top = openMasks[openMasks.length - 1];
                    const close = MASK_CLOSE[top.id];
                    if (close) close(); else top.classList.remove("open");
                    return;
                }
                // 没有弹窗时 Esc 收起工具菜单，焦点还给「工具」按钮
                const tm = $("toolMenu");
                if (tm && tm.classList.contains("open")) {
                    e.preventDefault();
                    closeToolMenu();
                    const tb = $("toolMore") && $("toolMore").querySelector("button");
                    if (tb) { try { tb.focus(); } catch (err) {} }
                    return;
                }
            }
            if (e.target && /INPUT|TEXTAREA|SELECT/.test(e.target.tagName)) return;
            if (e.ctrlKey || e.metaKey || e.altKey) return;
            if (e.key === "l" || e.key === "L") toggleScreenLock();
            else if (e.key === "d" || e.key === "D") openDev();
        });
        function toggleTheme() {
            // 兼容旧入口：原「切换主题」按钮现打开主题中心（深/浅/角色主题可选）
            openTheme();
        }

        // ---- 操作录制与回放 ----
        let recording = false, recEvents = [];
        function openRec() { $("toolMenu").classList.remove("open"); $("recMask").classList.add("open"); loadRecordings(); }
        function closeRec() {
            $("recMask").classList.remove("open");
            if (recording) toggleRecord();
        }
        function toggleRecord() {
            recording = !recording;
            const btn = $("recToggle");
            btn.innerHTML = recording
                ? '<span class="rec-dot live"></span>停止录制'
                : '<span class="rec-dot"></span>开始录制';
            if (recording) {
                recEvents = [];
                $("frameHost").addEventListener("click", recOnClick, true);
                $("frameHost").addEventListener("keydown", recOnKey, true);
                toast("开始录制，请在画面上操作；Ctrl+V/IME 组合输入无法完整录制", "ok");
            } else {
                $("frameHost").removeEventListener("click", recOnClick, true);
                $("frameHost").removeEventListener("keydown", recOnKey, true);
                toast("已停止录制，共 " + recEvents.length + " 个事件", "ok");
            }
            $("recCount").textContent = recEvents.length + " 个事件";
        }
        function recOnClick(e) {
            const host = $("frameHost").getBoundingClientRect();
            // R3-12：像素坐标会随回放时的窗口/画面尺寸变化而失准，额外记归一化比例
            // 与录制时视口尺寸；老录制没有这些字段，回放时仍按原像素坐标处理。
            recEvents.push({
                t: "click",
                x: e.clientX - host.left, y: e.clientY - host.top,
                nx: host.width ? (e.clientX - host.left) / host.width : 0,
                ny: host.height ? (e.clientY - host.top) / host.height : 0,
                vw: window.innerWidth, vh: window.innerHeight,
            });
            $("recCount").textContent = recEvents.length + " 个事件";
        }
        function recOnKey(e) {
            const ev = { t: "key", key: e.key };
            // 记录修饰键与 code：回放时用 modifiers 位掩码 + code 精确还原组合键。
            // shiftKey 此前漏记，导致 Shift+字母 被当成小写单键回放（R-新增）。
            if (e.ctrlKey) ev.ctrlKey = true;
            if (e.metaKey) ev.metaKey = true;
            if (e.altKey) ev.altKey = true;
            if (e.shiftKey) ev.shiftKey = true;
            // code 是物理键位（KeyA/Digit1/…），组合键回放时比 key 更可靠。
            if (e.code) ev.code = e.code;
            recEvents.push(ev);
            $("recCount").textContent = recEvents.length + " 个事件";
        }
        // 由修饰键布尔值生成 CDP Input.dispatchKeyEvent 的 modifiers 位掩码。
        // CDP 约定：Alt=1, Ctrl=2, Meta=4, Shift=8。
        function keyModifiers(ev) {
            let m = 0;
            if (ev && ev.altKey) m |= 1;
            if (ev && ev.ctrlKey) m |= 2;
            if (ev && ev.metaKey) m |= 4;
            if (ev && ev.shiftKey) m |= 8;
            return m;
        }
        // 剪贴板/系统级组合：CDP 派发 keyDown 不会访问系统剪贴板，粘贴不会真的发生；
        // 这类组合宁可跳过并计数，也不静默变成普通打字。其余组合键（Ctrl+A 等）
        // 页面 JS 能收到 keydown，可用 modifiers 精确回放。
        function clipboardCombo(ev) {
            const k = String((ev && ev.key) || "").toLowerCase();
            const mod = ev && (ev.ctrlKey || ev.metaKey);
            return !!(mod && (k === "v" || k === "c" || k === "x" || k === "insert"));
        }
        // 无法按原语义还原的按键：IME 组合（Process）、修饰键本身、带修饰键的组合、
        // 以及老数据里 Ctrl+V 退化成的单按 'v'（整段录制只有这一个按键时）。
        // 这些键宁可跳过并计数，也不能静默变成普通打字。
        function unreplayableKey(ev, prevKey, soloV) {
            const key = String((ev && ev.key) || "");
            if (key === "Process" || key === "Dead" || key === "Unidentified") return true;
            // 修饰键本身作为独立事件跳过（它们已并入后续按键的 modifiers 位掩码）。
            if (key === "Control" || key === "Meta" || key === "Alt" || key === "Shift") return true;
            // 剪贴板 / 系统级组合无法经 CDP 精确还原，跳过。
            if (clipboardCombo(ev)) return true;
            // 老数据里 Ctrl+V 退化成的单按 'v'（整段录制只有这一个按键）仍跳过。
            if (key === "v" && (prevKey === "Control" || soloV)) return true;
            return false;
        }
        // 由录制到的 ev.key 推导 CDP Input.dispatchKeyEvent 参数（keyDown 用）。
        // 老录制数据只记了 e.key、没有修饰键：按键按单键回放，组合键暂不支持精确
        // 还原（见 README）；能推导 code / windowsVirtualKeyCode 的常见键推导之，
        // 推导不出的省略这两个字段，交给 DevTools/CDP 按 key/text 兜底。
        function keyDispatchParams(ev, down) {
            const key = String(ev.key || "");
            const params = { type: down ? "keyDown" : "keyUp", key: key };
            // 修饰键位掩码：组合键（Ctrl+A 等）精确还原的关键（老数据无修饰键 → 0）。
            const mods = keyModifiers(ev);
            if (mods) params.modifiers = mods;
            // 优先使用录制时记下的物理 code（组合键更可靠），否则按 key 推导。
            if (ev.code) params.code = ev.code;
            const special = {
                "Enter": ["Enter", 13], "Backspace": ["Backspace", 8], "Tab": ["Tab", 9],
                "Escape": ["Escape", 27], " ": ["Space", 32],
                "ArrowUp": ["ArrowUp", 38], "ArrowDown": ["ArrowDown", 40],
                "ArrowLeft": ["ArrowLeft", 37], "ArrowRight": ["ArrowRight", 39],
                "Delete": ["Delete", 46], "Home": ["Home", 36], "End": ["End", 35],
                "PageUp": ["PageUp", 33], "PageDown": ["PageDown", 34],
            }[key];
            if (special) {
                if (!params.code) params.code = special[0];
                params.windowsVirtualKeyCode = special[1];
            } else if (!params.code && /^[a-zA-Z]$/.test(key)) {
                const up = key.toUpperCase();
                params.code = "Key" + up;
                params.windowsVirtualKeyCode = up.charCodeAt(0);
            } else if (!params.code && /^[0-9]$/.test(key)) {
                params.code = "Digit" + key;
                params.windowsVirtualKeyCode = key.charCodeAt(0);
            } else if (!params.windowsVirtualKeyCode && ev.code) {
                // 有录制 code 但推不出虚拟键码时，从常见 code 兜底推导。
                const m = /^Key([A-Z])$/.exec(ev.code);
                if (m) params.windowsVirtualKeyCode = m[1].charCodeAt(0);
                else if (/^Digit\d$/.test(ev.code)) params.windowsVirtualKeyCode = ev.code.charCodeAt(5);
            }
            // 可打印字符由 keyDown 的 text 触发实际输入；keyUp 不带 text，避免重复输入。
            // 带 Ctrl/Meta/Alt 时不带 text（组合键不应插入字符）。
            if (down && key.length === 1 && key >= " " && !(ev.ctrlKey || ev.metaKey || ev.altKey)) {
                params.text = key;
            }
            return params;
        }
        function saveRecording() {
            const name = $("recName").value.trim() || ("录制 " + new Date().toLocaleString());
            if (!recEvents.length) { toast("还没有录到事件"); return; }
            api("/api/recordings", { method: "POST", headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ name: name, events: recEvents }) })
                .then(() => { $("recName").value = ""; toast("录制已保存", "ok"); loadRecordings(); })
                .catch(e => toast("保存失败: " + e.message, "error"));
        }
        function loadRecordings() {
            api("/api/recordings").then(d => {
                const el = $("recList");
                el.innerHTML = (d.recordings || []).length ? d.recordings.map(r =>
                    '<div class="dev-card"><div class="t">' + esc(r.name) + '</div>' +
                    '<div class="m">' + (r.events || []).length + ' 个事件</div>' +
                    '<div class="dev-toolbar" style="margin-top:8px">' +
                    '<button class="btn-mini" onclick="replayRecording(' + jsArg(r.id) + ')">回放</button>' +
                    '<button class="btn-mini" onclick="editRecording(' + jsArg(r.id) + ')">编辑</button>' +
                    '<button class="btn-mini" onclick="deleteRecording(' + jsArg(r.id) + ')">删除</button></div></div>'
                ).join("") : '<div class="dev-empty">暂无录制</div>';
            }).catch(e => toast("加载录制失败: " + e.message, "error"));
        }
        function replayRecording(id) {
            // 屏幕锁期间禁止回放：与画面输入拦截同一语义，防止误触发自动化操作。
            if (screenLocked) { toast("屏幕锁定期间禁止回放，请先解锁"); return; }
            // R11：固定本次回放的实例与标签；中途切换实例或上锁立即中止，
            // 避免旧标签事件落到新实例上。
            const sid = selectedSid;
            if (!sid) { toast("请先选中一个实例"); return; }
            let tids = []; try { tids = JSON.parse(sessionStorage.getItem("tabs_" + sid) || "[]"); } catch (e) {}
            const tid = (tids[0] || {}).id || castPreferredTid || (castState && castState.tid);
            if (!tid) { toast("未获取到当前标签"); return; }
            const instUrl = "/api/instance/" + encodeURIComponent(sid);
            const aborted = {};
            const checkReplay = () => {
                if (screenLocked || selectedSid !== sid) {
                    toast(screenLocked ? "屏幕已锁定，回放已中止" : "选中的实例已切换，回放已中止", "warn");
                    throw aborted;
                }
            };
            api("/api/recordings").then(d => {
                checkReplay();
                const r = (d.recordings || []).find(x => x.id === id);
                if (!r) { toast("未找到该录制", "error"); return; }
                const keyEvents = (r.events || []).filter(e => e && e.t === "key");
                const soloV = keyEvents.length === 1 && keyEvents[0].key === "v";
                let skippedKeys = 0;
                let prevKey = "";
                let chain = Promise.resolve();
                (r.events || []).forEach(ev => {
                    chain = chain.then(() => {
                        checkReplay();
                        if (ev.t === "click") {
                            // R3-12：按当前画面容器尺寸把归一化比例换回像素；
                            // 老数据没有 nx/ny，或容器尺寸读不到时退回原始像素坐标。
                            const box = $("frameHost").getBoundingClientRect();
                            const px = (typeof ev.nx === "number" && box.width)
                                ? Math.round(ev.nx * box.width) : Math.round(ev.x);
                            const py = (typeof ev.ny === "number" && box.height)
                                ? Math.round(ev.ny * box.height) : Math.round(ev.y);
                            return api(instUrl + "/targets/" + encodeURIComponent(tid) + "/activate",
                                { method: "POST" }).then(() => {
                                checkReplay();
                                // 用 Runtime.evaluate 在坐标处派发点击（浏览器内 DOM 坐标近似）
                                return api(instUrl + "/cmd", {
                                    method: "POST", headers: { "Content-Type": "application/json" },
                                    body: JSON.stringify({ target_id: tid, method: "Runtime.evaluate",
                                        params: { expression:
                                            "document.elementFromPoint(" + px + "," + py +
                                            ") && document.elementFromPoint(" + px + "," + py + ").click()" } })
                                });
                            });
                        }
                        // 按键：keyDown → keyUp 两条 Input.dispatchKeyEvent 按序下发，
                        // 不再静默丢弃（此前回放只处理 click，按键被空 Promise 吞掉）。
                        if (ev.t === "key") {
                            // R2-04：无法还原的组合键跳过并计数，不静默变成普通打字。
                            const skip = unreplayableKey(ev, prevKey, soloV);
                            prevKey = ev.key;
                            if (skip) { skippedKeys++; return Promise.resolve(); }
                            const send = (params) => api(instUrl + "/cmd", {
                                method: "POST", headers: { "Content-Type": "application/json" },
                                body: JSON.stringify({ target_id: tid, method: "Input.dispatchKeyEvent", params: params })
                            });
                            return send(keyDispatchParams(ev, true)).then(() => send(keyDispatchParams(ev, false)));
                        }
                        return Promise.resolve();
                    }).then(() => new Promise(res => {
                        // 每步等待：老录制没有 delay 字段时按 150ms 兜底，范围 0–60000ms
                        const d = (typeof ev.delay === "number" && isFinite(ev.delay)) ? ev.delay : 150;
                        setTimeout(res, Math.max(0, Math.min(60000, d)));
                    }));
                });
                return chain.then(() => skippedKeys);
            }).then(skipped => toast(skipped
                ? "回放完成，已跳过 " + skipped + " 个无法回放的按键"
                : "回放完成", "ok")).catch(e => {
                if (e !== aborted) toast("回放失败: " + e.message, "error");
            });
        }
        async function deleteRecording(id) {
            if (!await ask("确定删除这段录制？删除后无法回放。", { title: "删除录制", okText: "删除", danger: true })) return;
            api("/api/recordings/" + encodeURIComponent(id), { method: "DELETE" })
                .then(() => { toast("录制已删除", "ok"); loadRecordings(); })
                .catch(e => toast("删除失败: " + e.message, "error"));
        }

        // ---- CDP 脚本注入 --------------------------------------------------
        let injectScripts = [];
        let injectSelected = null;
        let injectCategory = "全部";

        function injectLog(msg, err) {
            const box = $("injectLog");
            const line = document.createElement("div");
            line.className = err ? "err" : "ok";
            line.textContent = (err ? "✗ " : "• ") + msg;
            box.appendChild(line);
            box.scrollTop = box.scrollHeight;
        }

        // 脚本库跟随目标实例所在主机：远端走 /remote/<host>/api/scripts，
        // 通用代理会注入远端 API_KEY；本机则直接读 /api/scripts。
        function injectScriptsUrl() {
            const sid = $("injectSid").value;
            const inst = instances[sid];
            if (inst && inst.host && inst.host !== CDMP_CONST.HOST_LOCAL) {
                return "/remote/" + encodeURIComponent(inst.host) + "/api/scripts";
            }
            return "/api/scripts";
        }

        async function loadInjectScripts() {
            const data = await api(injectScriptsUrl());
            const prevId = injectSelected && injectSelected.id;
            injectScripts = data.items || [];
            injectSelected = injectScripts.find(s => s.id === prevId) || null;
            renderInjectCats();
            renderInjectList();
            if (injectSelected) selectInjectScript(injectSelected.id);
            return injectScripts.length;
        }

        async function openInject() {
            $("toolMenu").classList.remove("open");
            $("injectMask").classList.add("open");
            $("injectLog").innerHTML = "";
            try {
                await refreshInjectSids();
                const n = await loadInjectScripts();
                await loadInjections();
                await loadInjectWatchState();
                const sid = $("injectSid").value;
                const inst = instances[sid];
                const host = inst && inst.host && inst.host !== CDMP_CONST.HOST_LOCAL ? inst.host : "本机";
                injectLog("已加载 " + n + " 个脚本（来源：" + host + "）");
            } catch (e) {
                injectLog("加载脚本库失败: " + e.message, true);
            }
        }

        function closeInject() { $("injectMask").classList.remove("open"); }

        function renderInjectCats() {
            const cats = ["全部"];
            injectScripts.forEach(s => { if (cats.indexOf(s.category) < 0) cats.push(s.category); });
            $("injectCats").innerHTML = cats.map(c =>
                '<button class="' + (c === injectCategory ? "on" : "") + '" onclick="setInjectCat(' + jsArg(c) + ')">' + esc(c) + '</button>'
            ).join("");
        }

        function setInjectCat(c) { injectCategory = c; renderInjectCats(); renderInjectList(); }

        function renderInjectList() {
            const q = ($("injectSearch").value || "").toLowerCase();
            const items = injectScripts.filter(s =>
                (injectCategory === "全部" || s.category === injectCategory) &&
                (!q || (s.name + " " + (s.description || "")).toLowerCase().indexOf(q) >= 0)
            );
            $("injectList").innerHTML = items.map(s =>
                '<div class="inject-item' + (injectSelected && injectSelected.id === s.id ? " active" : "") +
                '" onclick="selectInjectScript(' + jsArg(s.id) + ')">' +
                '<span class="n">' + esc(s.name) + '</span><span class="c">' + esc(s.category) +
                (s.origin === "custom" ? " · 自定义" : "") + '</span>' +
                '<div class="d">' + esc(s.description || "") + '</div></div>'
            ).join("") || '<div class="inject-item" style="cursor:default">无匹配脚本</div>';
        }

        function selectInjectScript(id) {
            injectSelected = injectScripts.find(s => s.id === id) || null;
            if (!injectSelected) return;
            renderInjectList();
            const s = injectSelected;
            const isCdp = s.kind === "cdp";
            $("injectCodeLabel").textContent = isCdp ? "CDP 命令（只读）" : "脚本内容（JavaScript）";
            $("injectCode").value = isCdp ? (s.method || "") : (s.code || "");
            $("injectCode").readOnly = isCdp;
            $("injectParamsRow").style.display = isCdp ? "block" : "none";
            if (isCdp) $("injectParams").value = JSON.stringify(s.params || {}, null, 2);
            $("customId").value = s.origin === "custom" ? s.id : "";
            $("customName").value = s.origin === "custom" ? s.name : "";
            $("customCategory").value = s.category || "自定义";
        }

        async function refreshInjectSids() {
            const running = Object.values(instances).filter(i => i.status === CDMP_CONST.STATUS_RUNNING);
            $("injectSid").innerHTML = running.map(i =>
                '<option value="' + esc(i.sid) + '">' + esc(i.sid.slice(0, 8)) +
                (i.profile_name ? " · " + esc(i.profile_name) : "") + '</option>'
            ).join("");
            if (selectedSid && running.some(i => i.sid === selectedSid)) $("injectSid").value = selectedSid;
            if (!running.length) injectLog("暂无运行中的实例，请先创建实例", true);
            await refreshInjectTids();
        }

        async function refreshInjectTids() {
            const sid = $("injectSid").value;
            if (!sid) { $("injectTid").innerHTML = ""; return; }
            try {
                const data = await api("/api/instance/" + encodeURIComponent(sid) + "/targets");
                $("injectTid").innerHTML = (data.targets || []).map(t =>
                    '<option value="' + esc(t.id) + '">' + esc(t.title || t.url || t.id.slice(0, 8)) + '</option>'
                ).join("");
            } catch (e) { injectLog("读取标签失败: " + e.message, true); }
        }

        function onInjectSidChange() {
            refreshInjectTids();
            loadInjectScripts().then(n => injectLog("已切换脚本库：" + n + " 个脚本")).catch(e => injectLog("切换脚本库失败: " + e.message, true));
            loadInjections();
            loadInjectWatchState();
        }

        async function doInject() {
            if (!injectSelected) { injectLog("请先选择一个脚本", true); return; }
            const currentSid = $("injectSid").value;
            if (!currentSid) { injectLog("没有运行中的实例", true); return; }
            const batch = $("injectHostScope").value === "all";
            const running = Object.values(instances).filter(i => i.status === CDMP_CONST.STATUS_RUNNING);
            const sids = batch ? running.map(i => i.sid) : [currentSid];
            if (!sids.length) { injectLog("没有运行中的实例", true); return; }
            const payload = {
                script_id: injectSelected.id,
                name: injectSelected.name,
                kind: injectSelected.kind,
                mode: $("injectMode").value
            };
            // 批量跨实例时目标标签 ID 不通用，逐个实例注入其全部标签。
            if ($("injectScope").value === "all" || batch) payload.all_targets = true;
            else payload.target_id = $("injectTid").value;
            if (injectSelected.kind === "js") payload.code = $("injectCode").value;
            else {
                payload.method = $("injectCode").value.trim() || injectSelected.method;
                try { payload.params = JSON.parse($("injectParams").value); }
                catch (e) { injectLog("CDP 参数不是合法 JSON", true); return; }
            }
            let okCount = 0, failCount = 0;
            for (const sid of sids) {
                const inst = instances[sid];
                const label = (inst && inst.host && inst.host !== CDMP_CONST.HOST_LOCAL ? inst.host + "/" : "") + sid.slice(0, 8);
                try {
                    const res = await api("/api/instance/" + encodeURIComponent(sid) + "/inject", {
                        method: "POST", headers: { "Content-Type": "application/json" },
                        body: JSON.stringify(payload)
                    });
                    (res.results || []).forEach(r => {
                        injectLog(label + " " + (r.ok ? "注入成功 " : "注入失败 ") + r.tid.slice(0, 8) + (r.error ? ": " + r.error : ""), !r.ok);
                        if (r.ok) okCount++; else failCount++;
                    });
                } catch (e) {
                    injectLog(label + " 注入失败: " + e.message, true);
                    failCount++;
                }
            }
            injectLog((batch ? "批量完成：" : "") + okCount + " 成功，" + failCount + " 失败");
            await loadInjections();
        }

        async function loadInjections() {
            const sid = $("injectSid").value;
            if (!sid) { $("injectRecords").innerHTML = ""; return; }
            try {
                const data = await api("/api/instance/" + encodeURIComponent(sid) + "/injections");
                $("injectRecords").innerHTML = (data.items || []).map(r =>
                    '<div class="inject-rec"><span>' + esc(r.name || r.script_id) + '</span>' +
                    '<span>' + esc((r.tid || "").slice(0, 8)) + '</span><span>' + esc(r.mode) + '</span>' +
                    '<span class="spacer"></span><button class="btn-mini btn-danger" onclick="removeInjection(' +
                    jsArg(r.id) + ')">撤销</button></div>'
                ).join("") || '<div class="hint">暂无注入记录</div>';
            } catch (e) { injectLog("读取注入记录失败: " + e.message, true); }
        }

        async function removeInjection(id) {
            const sid = $("injectSid").value;
            try {
                await api("/api/instance/" + encodeURIComponent(sid) + "/injections/" + encodeURIComponent(id), { method: "DELETE" });
                injectLog("已撤销注入 " + id);
                await loadInjections();
            } catch (e) { injectLog("撤销失败: " + e.message, true); }
        }

        async function loadInjectWatchState() {
            const sid = $("injectSid").value;
            if (!sid) return;
            try {
                const d = await api("/api/instance/" + encodeURIComponent(sid) + "/watch");
                $("watchState").textContent = d.running ? ("运行中：" + (d.scripts || []).join(", ")) : "未开启";
            } catch (e) { $("watchState").textContent = "读取失败"; }
        }

        async function toggleInjectWatch() {
            const sid = $("injectSid").value;
            if (!sid) { injectLog("没有运行中的实例", true); return; }
            const url = "/api/instance/" + encodeURIComponent(sid) + "/watch";
            try {
                const d = await api(url);
                if (d.running) {
                    await api(url, { method: "DELETE" });
                    injectLog("已关闭自动跟随");
                } else {
                    if (!injectSelected) { injectLog("请先选择要跟随的脚本", true); return; }
                    await api(url, {
                        method: "POST", headers: { "Content-Type": "application/json" },
                        body: JSON.stringify({ scripts: [injectSelected.id] })
                    });
                    injectLog("已开启自动跟随：" + injectSelected.name + "（仅对新开标签生效，已打开的标签需刷新或单独注入）");
                }
                await loadInjectWatchState();
            } catch (e) { injectLog("切换自动跟随失败: " + e.message, true); }
        }

        async function saveCustomScript() {
            const id = $("customId").value.trim();
            const name = $("customName").value.trim();
            if (!id || !name) { injectLog("请填写脚本 ID 和名称", true); return; }
            const isCdp = injectSelected && injectSelected.kind === "cdp";
            const payload = {
                id: id, name: name,
                category: $("customCategory").value.trim() || "自定义",
                kind: isCdp ? "cdp" : "js",
                description: injectSelected ? (injectSelected.description || "") : ""
            };
            if (isCdp) {
                payload.method = $("injectCode").value.trim() || injectSelected.method;
                try { payload.params = JSON.parse($("injectParams").value); }
                catch (e) { injectLog("CDP 参数不是合法 JSON", true); return; }
            } else {
                payload.code = $("injectCode").value;
            }
            try {
                await api(injectScriptsUrl(), {
                    method: "POST", headers: { "Content-Type": "application/json" },
                    body: JSON.stringify(payload)
                });
                injectLog("已保存自定义脚本 " + id + " 到目标主机");
                await loadInjectScripts();
                injectSelected = injectScripts.find(s => s.id === id) || null;
                renderInjectList();
            } catch (e) { injectLog("保存失败: " + e.message, true); }
        }

        async function deleteCustomScript() {
            const id = $("customId").value.trim();
            if (!id) { injectLog("请填写要删除的脚本 ID", true); return; }
            const ok = await ask("确定删除自定义脚本「" + id + "」？", { title: "删除脚本", okText: "删除", danger: true });
            if (!ok) return;
            try {
                await api(injectScriptsUrl() + "/" + encodeURIComponent(id), { method: "DELETE" });
                injectLog("已删除自定义脚本 " + id);
                await loadInjectScripts();
                injectSelected = null;
                renderInjectList();
                $("injectCode").value = "";
                $("customId").value = ""; $("customName").value = "";
            } catch (e) { injectLog("删除失败: " + e.message, true); }
        }

        // ===================================================================
        // R4-09：同源多标签页 localStorage 同步。
        // storage 事件只会在「其它」标签页写入时触发（本页写入不会收到），天然不回环；
        // 本处理器只把新值灌进内存态 + 纯 DOM 重绘，绝不调用 setItem/save*，从根上
        // 杜绝 A→B→A ping-pong。apiKey 属敏感凭据，外部变更只提示刷新，不静默替换
        // （避免票据/鉴权状态与内存 key 不一致）。
        // ===================================================================
        window.addEventListener("storage", function (e) {
            if (!e || !e.key) return;  // key 为 null 是 localStorage.clear()，保守忽略
            if (e.storageArea && e.storageArea !== window.localStorage) return;
            const K = CDMP_CONST.STORAGE;
            const val = e.newValue;
            try {
                if (e.key === K.settings) {
                    // 按 loadSettings 的规范化规则同步字段，但不走 loadSettings（它可能写回画质建议）。
                    const s = JSON.parse(val || "{}") || {};
                    settings.preview = s.preview === CDMP_CONST.PREVIEW_CAST ? CDMP_CONST.PREVIEW_CAST : CDMP_CONST.PREVIEW_VNC;
                    settings.page = s.page === "vnc.html" ? "vnc.html" : "vnc_lite.html";
                    settings.scale = s.scale === "0" ? "0" : "1";
                    settings.screenLocked = s.screenLocked === true;
                    settings.autoSwitchTab = s.autoSwitchTab === true;
                    if (CDMP_CONST.QUALITY_VALUES.includes(s.quality)) settings.quality = s.quality;
                    settings.captureMode = s.captureMode === CDMP_CONST.CAPTURE_SNAP ? CDMP_CONST.CAPTURE_SNAP : CDMP_CONST.CAPTURE_CAST;
                    if (CDMP_CONST.SNAP_RATES.includes(s.snapRate)) settings.snapRate = s.snapRate;
                } else if (e.key === K.monitorSids) {
                    const v = JSON.parse(val || "[]");
                    monitorSids = Array.isArray(v) ? v.filter(x => typeof x === "string") : [];
                    renderMonitor();  // 纯 DOM，不写回
                } else if (e.key === K.groups) {
                    const g = JSON.parse(val || "{}") || {};
                    groupsCollapsed = { temp: !!g.temp, persist: !!g.persist, profiles: !!g.profiles };
                    applyProfilesCollapse();
                    for (const grp of ["temp", "persist"]) {
                        const sec = $("group-" + grp);
                        if (sec) sec.classList.toggle("collapsed", !!groupsCollapsed[grp]);
                    }
                } else if (e.key === K.lastView) {
                    const lv = JSON.parse(val || "null");
                    restoreView = (lv && typeof lv === "object")
                        ? { sid: String(lv.sid || ""), tid: String(lv.tid || "") } : null;
                } else if (e.key === K.lang) {
                    // 不调 applyLang（它会 setItem）。手动同步内存 + DOM，保持零写回。
                    currentLang = (val === CDMP_CONST.LANG_EN || val === CDMP_CONST.LANG_JA) ? val : CDMP_CONST.LANG_ZH;
                    document.documentElement.setAttribute("lang", currentLang === CDMP_CONST.LANG_ZH ? "zh-CN" : currentLang);
                    const sel = $("langSelect"); if (sel) sel.value = currentLang;
                    _i18nApplying = true;
                    try { i18nWalk(document.body); } finally { _i18nApplying = false; }
                } else if (e.key === K.hostFilter) {
                    hostFilter = val || "all";
                    // 只更新按钮高亮，不调 renderHostFilter（它在筛选失效时会 saveHostFilter）。
                    document.querySelectorAll("#hostFilter button").forEach(b => {
                        b.classList.toggle("on", b.getAttribute("onclick") === "setHostFilter(" + jsArg(hostFilter) + ")");
                    });
                } else if (e.key === K.sidebarHidden) {
                    sidebarHidden = val === "1";
                    applySidebar();  // 纯 DOM，不写回
                } else if (e.key === K.monitorView) {
                    monitorViewOpen = val === "1";
                    renderMonitor();
                } else if (e.key === "uiTheme") {
                    applyTheme(val, false);
                } else if (e.key === K.apiKey) {
                    // 敏感：不静默替换在途密钥，提示用户刷新本页使新凭据生效。
                    if (val && val !== apiKey && typeof toast === "function") {
                        toast("API 密钥已在其它标签页更新，请刷新本页以生效", "error");
                    }
                }
                // monitorRev / uiPrefsRev / qualitySuggested / closedTabs 由各自的
                // 跨主机 WS 同步或页面自身流程管理，不在 storage 事件里处理，避免回环。
            } catch (err) { /* 外部写入脏数据不影响本页 */ }
        });

        // ---- 配置备份 / 恢复 ----
        let backupSeq = 0;
        function openBackup() {
            backupSeq++;
            $("toolMenu").classList.remove("open");
            $("backupMask").classList.add("open");
            const msg = $("backupMsg"); if (msg) { msg.style.display = "none"; msg.textContent = ""; }
        }
        function closeBackup() { backupSeq++; $("backupMask").classList.remove("open"); }
        function exportConfigBackup() {
            const msg = $("backupMsg");
            const seq = ++backupSeq;
            msg.style.display = "block";
            msg.textContent = "正在导出…";
            api("/api/config/export").then(data => {
                if (seq !== backupSeq) return;
                if (!data || typeof data !== "object" || !data.data) throw new Error("导出结果为空");
                const blob = new Blob([JSON.stringify(data, null, 2)], { type: "application/json" });
                const url = URL.createObjectURL(blob);
                const a = document.createElement("a");
                a.href = url;
                a.download = "cdp-manager-backup-" + new Date().toISOString().slice(0, 10) + ".json";
                document.body.appendChild(a); a.click(); document.body.removeChild(a);
                setTimeout(() => URL.revokeObjectURL(url), 1000);
                const failed = (data.failed || []).length;
                msg.textContent = "已导出备份文件（含 " + Object.keys(data.data).length + " 类配置" +
                    (failed ? "，" + failed + " 类读取失败" : "") + "）";
            }).catch(e => { if (seq === backupSeq) msg.textContent = "导出失败: " + e.message; });
        }
        function importConfigBackup(input) {
            const msg = $("backupMsg");
            msg.style.display = "block";
            const file = input && input.files && input.files[0];
            if (!file) { msg.textContent = "请先选择备份文件"; return; }
            const seq = ++backupSeq;
            const reader = new FileReader();
            reader.onload = () => {
                if (seq !== backupSeq) return;
                let parsed;
                try { parsed = JSON.parse(reader.result); }
                catch (e) { msg.textContent = "文件不是合法 JSON"; return; }
                if (!parsed || parsed.format !== "cdp-manager-backup") {
                    msg.textContent = "不是有效的配置备份文件";
                    return;
                }
                msg.textContent = "正在导入…";
                api("/api/config/import", { method: "POST", headers: { "Content-Type": "application/json" },
                    body: JSON.stringify(parsed) }).then(r => {
                    if (seq !== backupSeq) return;
                    if (!r || typeof r !== "object") throw new Error("导入结果为空");
                    const skipped = (r.skipped) || [];
                    msg.textContent = "导入完成，已恢复: " + ((r.restored || []).join(", ") || "无") +
                        (skipped.length ? "；已跳过格式异常项: " + skipped.join(", ") : "") +
                        "（刷新页面生效）";
                    toast("配置已恢复，请刷新页面", "ok");
                }).catch(e => { if (seq === backupSeq) msg.textContent = "导入失败: " + e.message; });
            };
            reader.onerror = () => { if (seq === backupSeq) msg.textContent = "读取文件失败"; };
            reader.onabort = () => { if (seq === backupSeq) msg.textContent = "读取文件已取消"; };
            reader.readAsText(file);
            if (input) input.value = "";
        }

        // ---- 异常主动通知配置 ----
        let notifyCfgSeq = 0;
        function openNotifyCfg() {
            $("toolMenu").classList.remove("open");
            $("notifyMask").classList.add("open");
            const seq = ++notifyCfgSeq;
            api("/api/notify/config").then(cfg => {
                if (seq !== notifyCfgSeq) return; // 弹窗已重开/关闭，丢弃迟到响应
                $("notifyEnabled").checked = !!(cfg && cfg.enabled);
                $("notifyUrl").value = (cfg && cfg.url) || "";
                const evs = (cfg && cfg.events) || [];
                $("notifyOom").checked = evs.indexOf("oom") >= 0;
                $("notifyExit").checked = evs.indexOf("exit") >= 0;
                $("notifyOffline").checked = evs.indexOf("offline") >= 0;
            }).catch(e => toast("读取通知配置失败: " + e.message, "error"));
        }
        function closeNotifyCfg() { notifyCfgSeq++; $("notifyMask").classList.remove("open"); }
        function saveNotifyCfg() {
            const events = [];
            if ($("notifyOom").checked) events.push("oom");
            if ($("notifyExit").checked) events.push("exit");
            if ($("notifyOffline").checked) events.push("offline");
            const payload = { enabled: $("notifyEnabled").checked, url: $("notifyUrl").value.trim(), events: events };
            api("/api/notify/config", { method: "PUT", headers: { "Content-Type": "application/json" },
                body: JSON.stringify(payload) }).then(() => {
                closeNotifyCfg();
                toast("通知配置已保存", "ok");
            }).catch(e => toast("保存通知配置失败: " + e.message, "error"));
        }

        // ===================================================================
        // 扩展功能二：环境指纹自检 / Cookies / 代理池 / 保险库
        // ===================================================================

        // ---- 环境指纹自检：多实例并排对比页面可见层与哈希 ----
        function openFingerprint() {
            $("toolMenu").classList.remove("open");
            $("fpMask").classList.add("open");
            $("fpResult").style.display = "none";
            $("fpResult").innerHTML = "";
            updateFpTargetCount();
        }
        function closeFingerprint() { $("fpMask").classList.remove("open"); }
        function updateFpTargetCount() {
            const el = $("fpTargetCount");
            if (!el) return;
            const targets = collectBatchTargets();
            el.textContent = "已选择 " + targets.length + " 个实例";
            if (!targets.length) el.style.color = "var(--warn)";
            else el.style.color = "";
        }
        function fpField(row, key) {
            if (!row || !row.fingerprint) return null;
            return row.fingerprint[key];
        }
        function runFingerprint() {
            const targets = collectBatchTargets();
            if (!targets.length) { toast("暂无可用标签页，请先打开实例画面", "error"); return; }
            const result = $("fpResult");
            result.style.display = "block";
            result.innerHTML = '<div class="fp-loading">正在采集 ' + targets.length + ' 个实例的指纹…</div>';
            api("/api/fingerprint/probe", {
                method: "POST", headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ targets: targets })
            }).then(d => {
                const rows = d.results || [];
                if (!rows.length) { result.innerHTML = '<div class="fp-loading">没有返回任何结果</div>'; return; }
                // 两两对比：以第一个成功实例为基准，标出与基准不同的字段。
                const base = rows.find(r => r.ok) || null;
                const baseFp = base ? base.fingerprint : {};
                const keyFields = ["ua", "language", "timezone", "timezoneOffset", "screen",
                    "canvasHash", "canvasHash2", "webgl", "audioHash", "platform",
                    "hardwareConcurrency", "devicePixelRatio", "webdriver"];
                function shortSid(s) { return String(s || "").slice(0, 8); }
                let html = '<div class="fp-table" style="--fp-cols:' + rows.length + '">';
                // 表头
                html += '<div class="fp-head"><span class="fp-k">字段</span>';
                rows.forEach(r => {
                    const name = (instances[r.sid] && instances[r.sid].name) || shortSid(r.sid);
                    html += '<span class="fp-v" title="' + esc(r.sid) + '">' + esc(name) + '</span>';
                });
                html += '</div>';
                // 状态行
                html += '<div class="fp-row"><span class="fp-k">采集状态</span>';
                rows.forEach(r => {
                    html += '<span class="fp-v ' + (r.ok ? "fp-ok" : "fp-bad") + '">' +
                        (r.ok ? "✓ 成功" : "✗ " + esc(r.error || "失败")) + '</span>';
                });
                html += '</div>';
                // 各字段行：多列并排，与基准不同的做高亮
                keyFields.forEach(key => {
                    let vals = rows.map(r => fpField(r, key));
                    let display = vals.map(v => {
                        if (v === null || v === undefined) return "—";
                        if (typeof v === "object") {
                            return [v.unmaskedRenderer || v.renderer || v.vendor || JSON.stringify(v)].join(" ").slice(0, 60);
                        }
                        return String(v).slice(0, 60);
                    });
                    const baseVal = display[0];
                    const diff = display.some(x => x !== baseVal);
                    const cls = diff && key !== "采集状态" ? " fp-diff" : "";
                    html += '<div class="fp-row' + cls + '"><span class="fp-k">' + esc(key) + '</span>';
                    display.forEach(x => { html += '<span class="fp-v" title="' + esc(x) + '">' + esc(x) + '</span>'; });
                    html += '</div>';
                });
                html += '</div>';
                // 判定提示
                const okRows = rows.filter(r => r.ok);
                if (okRows.length >= 2) {
                    const hashesOk = keyFields.filter(k => k === "canvasHash" || k === "webgl" || k === "audioHash")
                        .every(k => {
                            const vals = okRows.map(r => JSON.stringify(fpField(r, k)));
                            return new Set(vals).size === vals.length;
                        });
                    html += '<div class="fp-verdict ' + (hashesOk ? "good" : "bad") + '">' +
                        (hashesOk
                            ? "✓ 各实例 Canvas / WebGL / Audio 指纹互不相同，隔离看起来生效（仍需人工逐行核对）"
                            : "⚠ 检测到两个实例的 Canvas / WebGL / Audio 指纹相同，伪装可能未生效，请检查配置") +
                        '</div>';
                } else {
                    html += '<div class="fp-verdict">至少需要 2 个采集成功的实例才能对比。只采集单个实例时，可连续采集两次验证 Canvas 哈希是否稳定。</div>';
                }
                result.innerHTML = html;
                toast("指纹采集完成", "ok");
            }).catch(e => {
                result.innerHTML = '<div class="fp-loading fp-bad">采集失败: ' + esc(e.message) + '</div>';
            });
        }

        // ---- Cookies 导出 / 注入 ----
        function openCookies() {
            $("toolMenu").classList.remove("open");
            $("cookiesMask").classList.add("open");
            $("cookiesMsg").textContent = "";
            const sel = $("cookiesSid");
            if (!sel) return;
            const prev = sel.value;
            sel.innerHTML = Object.values(instances || {}).map(i =>
                '<option value="' + esc(i.sid) + '">' + esc((i.name || i.sid).slice(0, 24)) + '</option>'
            ).join("");
            if (prev && instances[prev]) sel.value = prev;
            else if (selectedSid && instances[selectedSid]) sel.value = selectedSid;
        }
        function closeCookies() { $("cookiesMask").classList.remove("open"); }
        function exportCookies() {
            const sid = $("cookiesSid").value;
            if (!sid) { toast("请选择实例", "error"); return; }
            $("cookiesMsg").textContent = "正在导出…";
            api("/api/cookies/export", {
                method: "POST", headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ sid: sid })
            }).then(d => {
                $("cookiesOut").value = JSON.stringify(d.cookies || [], null, 2);
                $("cookiesMsg").textContent = "已导出 " + d.count + " 条 Cookies（可复制保存）";
            }).catch(e => { $("cookiesMsg").textContent = "导出失败: " + e.message; });
        }
        function importCookies() {
            const sid = $("cookiesSid").value;
            if (!sid) { toast("请选择实例", "error"); return; }
            let parsed;
            try {
                parsed = JSON.parse($("cookiesIn").value);
            } catch (e) { $("cookiesMsg").textContent = "不是合法 JSON"; return; }
            const cookies = Array.isArray(parsed) ? parsed : (parsed && parsed.cookies);
            if (!Array.isArray(cookies)) { $("cookiesMsg").textContent = "需要 Cookies 数组"; return; }
            $("cookiesMsg").textContent = "正在注入…";
            api("/api/cookies/import", {
                method: "POST", headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ sid: sid, cookies: cookies })
            }).then(d => {
                $("cookiesMsg").textContent = "已注入 " + d.imported + " 条，跳过 " + d.skipped + " 条" +
                    (d.errors && d.errors.length ? "（错误：" + d.errors[0] + "）" : "");
                toast("Cookies 注入完成", "ok");
            }).catch(e => { $("cookiesMsg").textContent = "注入失败: " + e.message; });
        }

        // ---- 代理池批量创建 ----
        function openProxyPool() {
            $("toolMenu").classList.remove("open");
            $("proxyPoolMask").classList.add("open");
            $("proxyPoolPreview").textContent = "";
        }
        function closeProxyPool() { $("proxyPoolMask").classList.remove("open"); }
        function parseProxyPoolText(text) {
            const seen = {};
            const proxies = [];
            let skipped = 0;
            const re = /^(http|https|socks4|socks5):\/\/[^\s/]+(:\d+)?(\/.*)?$/i;
            String(text || "").split(/\r?\n/).forEach(line => {
                const s = line.trim();
                if (!s || s.charAt(0) === "#") return;
                if (!re.test(s) || seen[s]) { skipped++; return; }
                seen[s] = true;
                proxies.push(s);
            });
            return { proxies: proxies, skipped: skipped };
        }
        function onProxyPoolInput() {
            const el = $("proxyPoolPreview");
            if (!el) return;
            const r = parseProxyPoolText($("proxyPoolText").value);
            el.textContent = "解析到 " + r.proxies.length + " 个代理" + (r.skipped ? "，跳过 " + r.skipped + " 行（重复/非法）" : "");
            el.style.color = r.proxies.length ? "var(--success)" : "var(--muted)";
        }
        async function runProxyPool() {
            const r = parseProxyPoolText($("proxyPoolText").value);
            if (!r.proxies.length) { toast("请先粘贴有效代理", "error"); return; }
            const launcher = $("createLauncher") ? $("createLauncher").value : "chrome";
            const browserMode = $("createBrowser") ? $("createBrowser").value : "full";
            const wantStealth = !!($("createStealth") && $("createStealth").checked);
            const tzRaw = $("createTimezone") ? $("createTimezone").value : "";
            const btn = $("proxyPoolMask").querySelector(".btn-primary");
            const original = btn.textContent;
            btn.disabled = true;
            const stamp = Date.now();
            let ok = 0, fail = 0;
            try {
                for (let idx = 0; idx < r.proxies.length; idx++) {
                    btn.textContent = "创建中 " + (idx + 1) + "/" + r.proxies.length;
                    try {
                        await api("/instance/new", {
                            method: "POST", headers: { "Content-Type": "application/json" },
                            body: JSON.stringify({
                                profile_mode: "ephemeral", profile_name: "",
                                browser_mode: browserMode, browser_launcher: launcher,
                                browser_stealth: wantStealth, timezone: tzRaw,
                                host: CDMP_CONST.HOST_LOCAL, proxy: r.proxies[idx]
                            })
                        }, 30000);
                        ok++;
                    } catch (e) { fail++; }
                }
                closeProxyPool();
                await load();
                toast("代理池创建完成：" + ok + " 成功" + (fail ? "，" + fail + " 失败" : ""), fail ? "error" : "ok");
            } finally {
                btn.textContent = original;
                btn.disabled = false;
            }
        }

        // ---- 保险库 ----
        function openVault() {
            $("toolMenu").classList.remove("open");
            $("vaultMask").classList.add("open");
            $("vaultPassword").value = "";
            refreshVaultStatus();
        }
        function closeVault() { $("vaultMask").classList.remove("open"); }
        function refreshVaultStatus() {
            api("/api/vault/status").then(s => {
                const el = $("vaultStatus");
                el.className = "vault-status " + (s.unlocked ? "unlocked" : (s.initialized ? "locked" : "empty"));
                el.textContent = !s.initialized
                    ? "尚未创建保险库 · 请设置主密码"
                    : (s.unlocked ? "已解锁 · 保存了 " + s.count + " 个密钥" : "已锁定 · 输入主密码解锁");
                $("vaultSecrets").style.display = s.unlocked ? "" : "none";
                $("vaultForm").style.display = s.unlocked ? "none" : "";
                $("vaultPrimaryBtn").textContent = s.initialized ? "解锁" : "创建保险库";
                if (s.unlocked) vaultRefreshSecrets();
            }).catch(e => { $("vaultStatus").textContent = "读取状态失败: " + e.message; });
        }
        function vaultSetupOrUnlock() {
            const password = $("vaultPassword").value;
            if (!password) { toast("请输入主密码", "error"); return; }
            api("/api/vault/status").then(s => {
                const url = s.initialized ? "/api/vault/unlock" : "/api/vault/init";
                return api(url, { method: "POST", headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({ password: password }) });
            }).then(() => {
                $("vaultPassword").value = "";
                toast("保险库已就绪", "ok");
                refreshVaultStatus();
            }).catch(e => toast("操作失败: " + e.message, "error"));
        }
        function vaultLock() {
            api("/api/vault/lock", { method: "POST" }).then(() => {
                toast("保险库已锁定", "ok");
                refreshVaultStatus();
            }).catch(e => toast("锁定失败: " + e.message, "error"));
        }
        function vaultRefreshSecrets() {
            api("/api/vault/secrets").then(d => {
                const el = $("vaultSecretList");
                const names = d.names || [];
                el.innerHTML = names.length
                    ? names.map(n => '<div class="vault-secret-item"><span>' + esc(n) +
                      '</span><button class="btn-mini btn-danger" onclick="vaultDeleteSecret(\'' +
                      encodeURIComponent(n).replace(/'/g, "%27") + '\')">删除</button></div>').join("")
                    : '<div class="vault-empty">还没有保存任何密钥</div>';
            }).catch(() => {});
        }
        function vaultSaveSecret() {
            const name = $("vaultSecretName").value.trim();
            const value = $("vaultSecretValue").value;
            if (!name) { toast("请输入键名", "error"); return; }
            api("/api/vault/secrets", { method: "PUT", headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ name: name, value: value }) }).then(() => {
                $("vaultSecretName").value = ""; $("vaultSecretValue").value = "";
                toast("密钥已加密保存", "ok");
                vaultRefreshSecrets();
            }).catch(e => toast("保存失败: " + e.message, "error"));
        }
        async function vaultDeleteSecret(enc) {
            let name;
            try { name = decodeURIComponent(enc); } catch (e) { name = enc; }
            if (!await ask("确定删除保险库中的「" + name + "」？删除后需要重新录入。", { title: "删除密钥", okText: "删除", danger: true })) return;
            api("/api/vault/secrets", { method: "DELETE", headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ name: name }) }).then(() => {
                toast("密钥已删除", "ok"); vaultRefreshSecrets();
            }).catch(e => toast("删除失败: " + e.message, "error"));
        }
