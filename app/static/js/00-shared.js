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
        return url + (url.includes("?") ? "&" : "?") + k + "=" + encodeURIComponent(v);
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
            try {
                const body = await res.json();
                detail = typeof body.detail === "string" ? body.detail
                    : (body.detail ? JSON.stringify(body.detail) : "");
            } catch (e) {}
            if (ctx.formatDetail) detail = ctx.formatDetail(detail, res.statusText);
            return new Error(detail || ("HTTP " + res.status));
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
        const prev = _TIMERS[key];
        if (prev && prev.handle) clearInterval(prev.handle);
        if (prev && prev.visHandler && typeof document !== "undefined") {
            document.removeEventListener("visibilitychange", prev.visHandler);
        }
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

    return {
        esc: esc, jsArg: jsArg, authHeaders: authHeaders, errText: errText,
        ticketValid: ticketValid, keyQuery: keyQuery,
        refreshTicket: refreshTicket, scheduleRenewal: scheduleRenewal,
        requestJson: requestJson,
        registerTimer: registerTimer, clearTimers: clearTimers,
        onVisibleInterval: onVisibleInterval,
    };
})();
