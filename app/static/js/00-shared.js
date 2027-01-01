/* 前端共享安全/鉴权原语（M-62）。
   四个页面（index / cast / devtools / share）都有独立的脚本作用域，无法互相引用；
   这里把 HTML 转义、密钥请求头、票据选择与续期、HTTP JSON 请求收敛到单点实现，
   页面只保留同名薄包装。任何安全策略调整只改此文件，避免 M-04/12/13 类再犯。
   本文件不依赖 DOM，可在 classic script / jsdom 中直接执行。 */
/* M-63：跨页面/跨模块重复字面量集中定义。localStorage key 的字符串值刻意保持不变，
   保证老用户本地存储（密钥/语言/分组/监控清单）升级后仍可读。 */
window.CDMP_CONST = Object.freeze({
    HOST_LOCAL: "local",
    STATUS_RUNNING: "running",
    LANG_ZH: "zh",
    LANG_EN: "en",
    LANG_JA: "ja",
    CAPTURE_CAST: "cast",
    CAPTURE_SNAP: "snap",
    // 画面预览模式（VNC 整窗 / CDP 抓屏）与抓屏方式（变化推帧 / 定时截图）取值相同，
    // 但语义不同，分别定义，避免将来改一侧误伤另一侧。
    PREVIEW_CAST: "cast",
    PREVIEW_VNC: "vnc",
    CAPTURE_VALUES: Object.freeze(["cast", "snap"]),
    QUALITY_VALUES: Object.freeze(["low", "medium", "high"]),
    SNAP_RATES: Object.freeze(["fast", "normal", "eco"]),
    STORAGE: Object.freeze({
        apiKey: "cdpManagerApiKey",
        settings: "cdpManagerSettings",
        lang: "cdpLang",
        closedTabs: "cdpManagerClosedTabs",
        hostFilter: "cdpManagerHostFilter",
        // 实例列表搜索关键字：不持久化到远端偏好，纯本地临时筛选，刷新可清空。
        instanceSearch: "cdpManagerInstanceSearch",
        monitorSids: "cdpManagerMonitorSids",
        monitorView: "cdpManagerMonitorView",
        monitorRev: "cdpManagerMonitorRev",
        uiPrefsRev: "cdpManagerUiPrefsRev",
        groups: "cdpManagerGroups",
        // 主机分组折叠（第 11 轮清单 25）：{组名: true/false}，随 UI 偏好跨主机同步。
        hostGroups: "cdpManagerHostGroups",
        // 按主机差异化偏好（第 11 轮清单 30）：{host_id: {engine,launcher,stealth,timezone}}。
        hostPrefs: "cdpManagerHostPrefs",
        sidebarHidden: "cdpManagerSidebarHidden",
        lastView: "cdpManagerLastView",
        qualitySuggested: "cdpManagerQualitySuggested",
        // 新建弹窗里「pydoll 伪装」复选框上次的勾选状态（"1"/"0"）。
        launcherStealth: "cdpManagerLauncherStealth",
        // 新建弹窗里上次选择的时区（IANA 名，空串 = 跟随容器默认）。
        createTimezone: "cdpManagerCreateTimezone",
        // 全局抓包页列表密度（"compact" / "comfort"）
        sniffDensity: "cdpManagerSniffDensity",
    }),
});

window.CDMP_SHARED = (function () {
    "use strict";
    function esc(s) {
        return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
            return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
        });
    }
    // 内联 onclick 参数：先 JSON 序列化成 JS 字面量，再按 HTML 属性转义。
    function jsArg(s) { return esc(JSON.stringify(String(s == null ? "" : s))); }
    function authHeaders(apiKey) { return apiKey ? { "X-API-Key": apiKey } : {}; }

    // R4-03：断网 / DNS / CORS 失败时 fetch 抛 TypeError("Failed to fetch")，
    // 浏览器英文原文会被 toast 直接显示给用户。这里把网络层英文标记归一化成中文，
    // 业务错误的 detail 与其它文案原样保留，不触碰 i18n 文案字典。
    // 既接受 Error 对象，也接受已拼好的字符串（toast 入口统一拦截用）。
    const NET_ERR_TEXT = "网络连接失败，请检查网络后重试";
    const _netErrTest = /Failed to fetch|NetworkError(?: when attempting to fetch resource)?|Load failed/i;
    const _netErrReplace = /Failed to fetch|NetworkError(?: when attempting to fetch resource)?|Load failed/gi;
    function errText(e) {
        const s = e && e.message ? String(e.message) : String(e == null ? "" : e);
        // TypeError + 网络标记才整体替换；字符串只替换命中的子串，保留「加载失败: 」等前缀。
        if (e && typeof e === "object" && e.name === "TypeError" && _netErrTest.test(s)) return NET_ERR_TEXT;
        return s.replace(_netErrReplace, NET_ERR_TEXT);
    }

    // 票据状态由调用方持有（页面里的 uiTicket 对象），共享层只操作字段，不替换对象，
    // 这样测试/页面直接改 uiTicket.v/exp 仍然生效。
    function ticketValid(t) { return !!(t && t.v && Date.now() < t.exp); }
    function keyQuery(url, apiKey, ticket) {
        // R3-04：票据与密钥是两条独立凭据。服务端 query_key_ok 单独接受 ticket=，
        // 因此「浏览器没存 key、但 URL 带了有效票据」也必须把票据带上，否则会 401
        // 且 on401 因无 key 无法自愈。两者都没有才原样返回。
        let k, v;
        if (ticketValid(ticket)) { k = "ticket"; v = ticket.v; }
        else if (apiKey) { k = "key"; v = apiKey; }
        else return url;
        // R17：URL 可能带 #fragment，凭据必须插在片段之前才会发给服务端。
        const i = url.indexOf("#");
        const base = i < 0 ? url : url.slice(0, i);
        return base + (base.includes("?") ? "&" : "?") + k + "=" + encodeURIComponent(v) +
            (i < 0 ? "" : url.slice(i));
    }
    // 独立页从 URL 拿到 key 时先验证再持久化，避免错误 key 覆盖已保存的有效密钥。
    async function verifyAndPersistKey(key, storageKey) {
        if (!key) return false;
        try {
            const res = await fetch("/api/list", {
                headers: authHeaders(key), cache: "no-store", redirect: "error",
            });
            if (res.status !== 200) return false;
            localStorage.setItem(storageKey, key);
            return true;
        } catch (e) {
            return false;
        }
    }
    // 换票：requester 由页面提供（面板走 api()，独立页走 fetch 包装），
    // 便于测试继续用既有 mock，同时把 in-flight 守卫/字段写入/TTL 计算集中在共享层。
    async function refreshTicket(t, apiKey, requester, hooks) {
        if (!apiKey) return;
        if (t.pending) return t.pending;
        hooks = hooks || {};
        t.pending = (async function () {
            try {
                const r = await requester();
                if (r && r.ticket) {
                    t.v = r.ticket;
                    t.ttl = Math.max(10, parseInt(r.ttl, 10) || 60);
                    t.exp = Date.now() + t.ttl * 1000;
                    if (hooks.onSuccess) hooks.onSuccess(r);
                }
            } catch (e) {
                if (hooks.onError) hooks.onError(e);
            } finally {
                t.pending = null;
                if (hooks.onFinally) hooks.onFinally();
            }
        })();
        return t.pending;
    }
    // TTL 过半续期；失败时 30 秒后再试。先清旧句柄，避免重复初始化叠加。
    function scheduleRenewal(t, enabled, renew, oldTimer) {
        if (oldTimer) clearTimeout(oldTimer);
        if (!enabled) return null;
        const wait = ticketValid(t)
            ? Math.max(5000, Math.floor((t.exp - Date.now()) / 2))
            : 30000;
        return setTimeout(renew, wait);
    }

    // 统一的 HTTP JSON 请求：scopeUrl（远端前缀）、keyQuery（仅独立页）、
    // 鉴权头、超时中断、401 回调与错误信息归一化都在此处。
    async function requestJson(url, options, timeoutMs, ctx) {
        ctx = ctx || {};
        // R4-08：ctrl/timer 必须可重建——401 换票可能耗时接近总超时，第一跳的 timer
        // 已把 ctrl abort，重试若复用它会立即失败。onExternalAbort 闭包引用可变的 ctrl，
        // 重建后自动指向新 controller，externalSignal 的 once 监听器无需重绑。
        let ctrl = new AbortController();
        const externalSignal = (options || {}).signal;
        const onExternalAbort = function () { ctrl.abort(); };
        if (externalSignal) {
            if (externalSignal.aborted) ctrl.abort();
            else externalSignal.addEventListener("abort", onExternalAbort, { once: true });
        }
        const budget = timeoutMs || 15000;
        let timer = setTimeout(function () { ctrl.abort(); }, budget);
        // R3-05：重试时必须重新计算 URL/鉴权头（换票后 ticket 已变），
        // 不能复用第一次的 full，否则重试仍带旧票据。
        function doFetch() {
            let full = ctx.scopeUrl ? ctx.scopeUrl(url) : url;
            if (ctx.keyQuery) full = ctx.keyQuery(full);
            return fetch(full, {
                ...(options || {}),
                headers: { ...((options || {}).headers || {}), ...authHeaders(ctx.apiKey) },
                signal: ctrl.signal,
            });
        }
        async function failure(res) {
            let detail = "";
            let body = null;
            try {
                body = await res.json();
                detail = typeof body.detail === "string" ? body.detail
                    : (body.detail ? JSON.stringify(body.detail) : "");
            } catch (e) {}
            if (ctx.formatDetail) detail = ctx.formatDetail(detail, res.statusText);
            // 保留结构化错误字段：上层据此统一处理 403 角色越权（code=role_forbidden）
            // 与 428 高危审批（approval_required + action/label/target）。message 保持原样，
            // 既有只读 e.message 的调用点与测试不受影响。
            const err = new Error(detail || ("HTTP " + res.status));
            err.status = res.status;
            if (body && typeof body === "object") {
                if (body.code) err.code = String(body.code);
                if (body.approval_required) {
                    err.approval = {
                        action: String(body.action || ""),
                        label: String(body.label || ""),
                        target: String(body.target || ""),
                        detail: detail || "",
                    };
                }
            }
            return err;
        }
        try {
            let res = await doFetch();
            if (res.status === 401 && ctx.on401) {
                // on401 返回 true 表示已换到有效票；只重试一次，避免换票失败时循环。
                const refreshed = await ctx.on401(url);
                if (refreshed === true && !(externalSignal && externalSignal.aborted)) {
                    // R4-08：换票期间总超时计时可能已把第一跳 ctrl abort。若已 abort，
                    // 重建 controller 并给重试一段全新的超时预算，保证重试能真实发出；
                    // 外部主动取消（externalSignal.aborted）时不重试（上方守卫已拦）。
                    if (ctrl.signal.aborted) {
                        clearTimeout(timer);
                        ctrl = new AbortController();
                        timer = setTimeout(function () { ctrl.abort(); }, budget);
                    }
                    res = await doFetch();
                }
            }
            if (!res.ok) throw await failure(res);
            return await res.json();
        } catch (e) {
            if (e.name === "AbortError") {
                // 调用方主动取消（如切标签）与超时区分开，便于上层忽略旧请求。
                const cancelled = !!(externalSignal && externalSignal.aborted);
                const err = new Error(cancelled ? "请求已取消" : "请求超时（服务器可能正忙），请稍后重试");
                if (cancelled) err.name = "AbortError";
                throw err;
            }
            // R4-03：断网时 fetch 抛 TypeError("Failed to fetch")，浏览器英文原文不该
            // 暴露给用户。归一化成中文，保留 name="TypeError" 供上层识别网络层错误；
            // 后端结构化 detail 走的是 new Error(detail)（name="Error"），原样保留。
            if (e && e.name === "TypeError") {
                const netErr = new Error(errText(e));
                netErr.name = "TypeError";
                throw netErr;
            }
            throw e;
        } finally {
            clearTimeout(timer);
            if (externalSignal) externalSignal.removeEventListener("abort", onExternalAbort);
        }
    }

    // P1-1：统一定时器登记与可见性感知轮询。
    // 同一 id 重复注册先清除旧句柄与旧监听，避免页面局部重载残留定时器叠加。
    // registerTimer / clearTimers 不依赖 DOM；onVisibleInterval 仅在调用时访问 document。
    const _TIMERS = Object.create(null);
    function registerTimer(id, handle) {
        const key = String(id);
        clearTimers(key); // 复用统一清理，避免与 clearTimers 重复维护句柄/监听器
        _TIMERS[key] = { handle: handle, visHandler: null };
        return handle;
    }
    function clearTimers(id) {
        if (id == null) {
            Object.keys(_TIMERS).forEach(function (k) { clearTimers(k); });
            return;
        }
        const key = String(id);
        const rec = _TIMERS[key];
        if (!rec) return;
        if (rec.handle) clearInterval(rec.handle);
        if (rec.visHandler && typeof document !== "undefined") {
            document.removeEventListener("visibilitychange", rec.visHandler);
        }
        delete _TIMERS[key];
    }
    function onVisibleInterval(id, fn, ms) {
        const key = String(id);
        clearTimers(key);
        const rec = { handle: null, visHandler: null };
        rec.handle = setInterval(function () {
            if (document.visibilityState === "hidden") return;
            fn();
        }, ms);
        rec.visHandler = function () {
            if (document.visibilityState !== "hidden") fn();
        };
        document.addEventListener("visibilitychange", rec.visHandler);
        _TIMERS[key] = rec;
        return rec.handle;
    }

    // ===== 统一反馈原语：Toast 与轻量确认/输入弹窗 =====
    // 独立页面（cast / devtools / quiet / share / sniff）没有 index.html 的 #toast 与 .mask/.panel，
    // 此前各自用原生 alert / prompt / confirm，风格割裂。这里提供单点实现：
    //   - 样式只注入一次（颜色全部走主题变量，深浅主题自动跟随），不新增外部依赖；
    //   - toast：ok 绿 / warn 黄 / error 红 / 默认主色，错误类停留更久并立即播报；
    //   - ask：返回 Promise，确认类 resolve(true/false)，输入类 resolve(string/null)。
    const UI_STYLE_ID = "cdmp-shared-ui-style";
    const UI_CSS = [
        ".cdmp-toast{position:fixed;right:22px;bottom:22px;z-index:9999;max-width:min(380px,calc(100vw - 24px));",
        "padding:11px 16px;border-radius:8px;font-size:13px;line-height:1.5;color:var(--text,#e6e8ef);",
        "background:var(--surface-2,var(--surface,#1f2330));border:1px solid var(--border,#2a3042);",
        "border-left:3px solid var(--accent,#5b8cff);box-shadow:0 10px 30px rgba(0,0,0,.28);",
        "opacity:0;transform:translateY(10px);transition:opacity .2s,transform .2s;pointer-events:none;overflow-wrap:anywhere}",
        ".cdmp-toast.show{opacity:1;transform:translateY(0)}",
        ".cdmp-toast.ok{border-left-color:var(--success,var(--ok,#4ade80))}",
        ".cdmp-toast.warn{border-left-color:var(--warn,#e0b341)}",
        ".cdmp-toast.error{border-left-color:var(--danger,#ff6b6b)}",
        "@media(max-width:560px){.cdmp-toast{left:12px;right:12px;bottom:12px;max-width:none}}",
        ".cdmp-dlg-mask{position:fixed;inset:0;z-index:9998;background:rgba(4,6,12,.62);display:flex;align-items:center;",
        "justify-content:center;padding:16px;animation:cdmpFade .14s ease-out}",
        "@keyframes cdmpFade{from{opacity:0}to{opacity:1}}",
        ".cdmp-dlg{width:min(420px,100%);background:var(--surface,#1c2030);color:var(--text,#e6e8ef);",
        "border:1px solid var(--border,#2a3042);border-radius:12px;padding:18px 18px 14px;",
        "box-shadow:0 18px 48px rgba(0,0,0,.42);font-size:13px;line-height:1.6;font-family:inherit}",
        ".cdmp-dlg h4{margin:0 0 8px;font-size:15px;font-weight:600}",
        ".cdmp-dlg p{margin:0 0 12px;color:var(--muted,#9aa3b5);white-space:pre-wrap;overflow-wrap:anywhere}",
        ".cdmp-dlg input{width:100%;box-sizing:border-box;font:inherit;padding:8px 10px;margin:0 0 14px;",
        "border-radius:8px;border:1px solid var(--border,#2a3042);background:var(--bg,#0f1117);",
        "color:var(--text,#e6e8ef);outline:none}",
        ".cdmp-dlg input:focus{border-color:var(--accent,#5b8cff);box-shadow:0 0 0 2px var(--accent-soft,rgba(91,140,255,.16))}",
        ".cdmp-dlg-ops{display:flex;justify-content:flex-end;gap:8px}",
        ".cdmp-dlg-ops button{font:inherit;font-size:12.5px;cursor:pointer;padding:7px 14px;border-radius:8px;",
        "border:1px solid var(--border,#2a3042);background:var(--surface-2,var(--on,#2d3140));color:var(--text,#e6e8ef);",
        "transition:border-color .16s,background-color .16s,filter .16s}",
        ".cdmp-dlg-ops button:hover{border-color:var(--accent,#5b8cff)}",
        ".cdmp-dlg-ops button:focus-visible{outline:2px solid var(--accent,#5b8cff);outline-offset:2px}",
        ".cdmp-dlg-ops button.ok{background:var(--accent,#5b8cff);border-color:var(--accent,#5b8cff);color:#fff;font-weight:600}",
        ".cdmp-dlg-ops button.ok:hover{filter:brightness(1.08)}",
        ".cdmp-dlg-ops button.danger{background:var(--danger,#d64545);border-color:var(--danger,#d64545);color:#fff;font-weight:600}",
        ".cdmp-dlg-ops button.danger:hover{filter:brightness(1.08)}"
    ].join("");
    function ensureUiStyle() {
        if (typeof document === "undefined") return;
        if (document.getElementById(UI_STYLE_ID)) return;
        const st = document.createElement("style");
        st.id = UI_STYLE_ID;
        st.textContent = UI_CSS;
        (document.head || document.documentElement).appendChild(st);
    }
    // 停留时长：成功短、警告中、错误最长，保证用户来得及读完错误。
    const TOAST_MS = { ok: 2600, warn: 3600, error: 4600, "": 2600 };
    function toast(msg, type, opts) {
        if (typeof document === "undefined") return null;
        ensureUiStyle();
        const t = (type === "ok" || type === "warn" || type === "error") ? type : "";
        let el = document.getElementById("cdmpSharedToast");
        if (!el) {
            el = document.createElement("div");
            el.id = "cdmpSharedToast";
            document.body.appendChild(el);
        }
        el.setAttribute("aria-live", (t === "error" || t === "warn") ? "assertive" : "polite");
        el.textContent = errText(msg == null ? "" : msg);
        el.className = "cdmp-toast show" + (t ? " " + t : "");
        // error / warn 用 alert 让读屏软件立即播报；成功等回落 polite status。
        el.setAttribute("role", (t === "error" || t === "warn") ? "alert" : "status");
        clearTimeout(el._cdmpTimer);
        const dur = (opts && opts.duration) || TOAST_MS[t] || 2600;
        el._cdmpTimer = setTimeout(function () { el.className = "cdmp-toast" + (t ? " " + t : ""); }, dur);
        return el;
    }
    // 统一确认 / 输入弹窗。opts: {title, message, input, defaultValue, placeholder,
    // okText, cancelText, danger}；返回 Promise，取消时输入类得 null、确认类得 false。
    // R18：共享弹窗键盘栈，保证叠开时只有栈顶响应 Esc/Enter/Tab。
    const askStack = [];
    let askTitleSeq = 0;

    function ask(opts) {
        opts = opts || {};
        return new Promise(function (resolve) {
            if (typeof document === "undefined") { resolve(null); return; }
            const prevFocus = document.activeElement;
            ensureUiStyle();
            const isInput = !!opts.input;
            const mask = document.createElement("div");
            mask.className = "cdmp-dlg-mask";
            mask.setAttribute("role", "dialog");
            mask.setAttribute("aria-modal", "true");
            const box = document.createElement("div");
            box.className = "cdmp-dlg";
            const h = document.createElement("h4");
            h.textContent = opts.title || "请确认";
            do { h.id = "cdmp-dlg-title-" + (++askTitleSeq); }
            while (document.getElementById(h.id));
            mask.setAttribute("aria-labelledby", h.id);
            box.appendChild(h);
            if (opts.message) {
                const p = document.createElement("p");
                p.textContent = opts.message;
                box.appendChild(p);
            }
            let input = null;
            if (isInput) {
                input = document.createElement("input");
                input.type = "text";
                input.autocomplete = "off";
                input.spellcheck = false;
                input.value = opts.defaultValue == null ? "" : String(opts.defaultValue);
                if (opts.placeholder) input.placeholder = opts.placeholder;
                input.setAttribute("aria-label", opts.title || "输入");
                box.appendChild(input);
            }
            const ops = document.createElement("div");
            ops.className = "cdmp-dlg-ops";
            const cancel = document.createElement("button");
            cancel.type = "button";
            cancel.textContent = opts.cancelText || "取消";
            const ok = document.createElement("button");
            ok.type = "button";
            ok.className = opts.danger ? "danger" : "ok";
            ok.textContent = opts.okText || "确定";
            ops.appendChild(cancel);
            ops.appendChild(ok);
            box.appendChild(ops);
            mask.appendChild(box);
            let done = false;
            function finish(val) {
                if (done) return;
                done = true;
                document.removeEventListener("keydown", onKey, true);
                const si = askStack.indexOf(onKey);
                if (si >= 0) askStack.splice(si, 1);
                if (mask.parentNode) mask.parentNode.removeChild(mask);
                // 还原打开前的焦点，键盘用户不会丢失上下文。
                if (prevFocus && prevFocus.isConnected && prevFocus.focus) {
                    try { prevFocus.focus(); } catch (e) {}
                }
                resolve(val);
            }
            function submit() { finish(isInput ? input.value : true); }
            function cancelFn() { finish(isInput ? null : false); }
            // Esc 取消；Enter 确认（危险确认默认聚焦取消键，回车不会误执行删除）。
            function onKey(e) {
                // 只在栈顶响应；输入法组字期不误确认；阻止同层其它捕获监听叠加处理。
                if (askStack[askStack.length - 1] !== onKey ||
                    e.isComposing || e.keyCode === 229) return;
                if (e.key !== "Escape" && e.key !== "Enter" && e.key !== "Tab") return;
                e.stopImmediatePropagation();
                if (e.key === "Escape") { e.preventDefault(); cancelFn(); return; }
                if (e.key === "Enter") {
                    // 焦点在取消键时回车取消（危险确认默认聚焦取消，避免误操作）
                    e.preventDefault();
                    if (e.target === cancel) cancelFn(); else submit();
                    return;
                }
                if (e.key === "Tab") {
                    const list = input ? [input, cancel, ok] : [cancel, ok];
                    const i = list.indexOf(document.activeElement);
                    const n = list.length;
                    e.preventDefault();
                    list[i < 0 ? (e.shiftKey ? n - 1 : 0)
                        : (i + (e.shiftKey ? -1 : 1) + n) % n].focus();
                }
            }
            cancel.onclick = cancelFn;
            ok.onclick = submit;
            mask.addEventListener("mousedown", function (e) { if (e.target === mask) cancelFn(); });
            askStack.push(onKey);
            document.addEventListener("keydown", onKey, true);
            document.body.appendChild(mask);
            try { (input || (opts.danger ? cancel : ok)).focus(); } catch (e) {}
            if (input) { try { input.select(); } catch (e) {} }
        });
    }

    return {
        esc: esc, jsArg: jsArg, authHeaders: authHeaders, errText: errText,
        ticketValid: ticketValid, keyQuery: keyQuery, verifyAndPersistKey: verifyAndPersistKey,
        refreshTicket: refreshTicket, scheduleRenewal: scheduleRenewal,
        requestJson: requestJson,
        registerTimer: registerTimer, clearTimers: clearTimers,
        onVisibleInterval: onVisibleInterval,
        toast: toast, ask: ask,
    };
})();
