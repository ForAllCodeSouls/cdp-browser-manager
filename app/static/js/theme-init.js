/* ============================================================================
 * 主题引导（独立页面 cast / devtools / quiet / share 用，管理页不需要）。
 *
 * 作用：
 *   1. 启动时读 localStorage 的 uiTheme（白名单校验），给 <html> 设置 data-theme，
 *      从而激活 theme-vars.css 里对应主题的配色变量（dark 则不设属性，用页面默认深色）。
 *   2. 按当前主题给浏览器标签页 favicon 换色（深色主题的蓝色描边换成该主题的强调色），
 *      桌面图标（exe 的 .ico）为固定的深色主题样式，不随页面切换。
 *   3. 监听 storage 事件，同浏览器内其它标签页切换主题时实时跟随；不写回 localStorage，
 *      避免多标签页 ping-pong。
 *
 * 不依赖任何其它脚本，可安全放在页面 <head> 的任意位置（在 CSS 之后引入即可）。
 * ============================================================================ */
(function () {
    "use strict";
    var IDS = ["dark", "light", "sakura", "nocturne", "crimson", "mint"];
    // 每个主题 favicon 的窗口底色 / 描边强调色 / 标签圆点色
    var PALETTE = {
        dark:     { bg: "#1a1d27", accent: "#5b8cff", dot: "#f7b955" },
        light:    { bg: "#f4f6fb", accent: "#3b6fe0", dot: "#c47f10" },
        sakura:   { bg: "#170f1f", accent: "#ff7eb6", dot: "#ffc56b" },
        nocturne: { bg: "#070d1e", accent: "#4fc8ff", dot: "#ffd166" },
        crimson:  { bg: "#120a0e", accent: "#e2495c", dot: "#e8b45c" },
        mint:     { bg: "#eefaf6", accent: "#16a88a", dot: "#c47f10" }
    };
    function readTheme() {
        var t = "dark";
        try { t = window.localStorage.getItem("uiTheme") || "dark"; } catch (e) {}
        return IDS.indexOf(t) >= 0 ? t : "dark";
    }
    function faviconHref(theme) {
        var p = PALETTE[theme] || PALETTE.dark;
        var svg = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
            + '<rect x="5" y="11" width="54" height="43" rx="9" fill="' + p.bg
            + '" stroke="' + p.accent + '" stroke-width="4"/>'
            + '<path d="M5 24h54" stroke="' + p.accent + '" stroke-width="4"/>'
            + '<circle cx="16" cy="17.5" r="2.8" fill="' + p.dot + '"/>'
            + '<circle cx="25" cy="17.5" r="2.8" fill="' + p.dot + '"/>'
            + '<circle cx="34" cy="17.5" r="2.8" fill="' + p.dot + '"/>'
            + '<rect x="24" y="31" width="16" height="14" rx="3" fill="' + p.dot + '"/>'
            + '<path d="M28 31v-4a4 4 0 0 1 8 0v4" fill="none" stroke="' + p.dot
            + '" stroke-width="3" stroke-linecap="round"/></svg>';
        return "data:image/svg+xml," + encodeURIComponent(svg);
    }
    let animTimer = null;
    function apply(theme, persist) {
        var t = IDS.indexOf(theme) >= 0 ? theme : "dark";
        var html = document.documentElement;
        if (t === "dark") html.removeAttribute("data-theme");
        else html.setAttribute("data-theme", t);
        // 切换瞬间短暂开启全局颜色过渡（约 260ms），避免主题硬切闪变；首屏不需要动画。
        if (persist && html && document.body) {
            html.classList.add("theme-anim");
            clearTimeout(animTimer);
            animTimer = setTimeout(function () { html.classList.remove("theme-anim"); }, 280);
        }
        // 换 favicon 颜色：优先改已有 <link rel=icon>，否则新建一个
        var link = document.querySelector('link[rel="icon"]');
        if (!link) {
            link = document.createElement("link");
            link.rel = "icon";
            document.head.appendChild(link);
        }
        link.type = "image/svg+xml";
        link.href = faviconHref(t);
        if (persist) { try { window.localStorage.setItem("uiTheme", t); } catch (e) {} }
        syncToggleButtons(t);
    }
    function current() {
        var t = document.documentElement.getAttribute("data-theme");
        return IDS.indexOf(t) >= 0 ? t : "dark";
    }
    function isLight(theme) { return theme === "light" || theme === "mint"; }
    // 页面顶部的「一键深/浅」按钮：同步 aria-pressed 状态。
    function syncToggleButtons(t) {
        try {
            var list = document.querySelectorAll("[data-theme-toggle]");
            for (var i = 0; i < list.length; i++) {
                list[i].setAttribute("aria-pressed", isLight(t) ? "true" : "false");
            }
        } catch (e) {}
    }
    // 一键在深色 / 浅色之间切换（角色主题视为深色系，点一下回到浅色）。
    // 写入 localStorage 后，其它独立页面与主应用通过 storage 事件自动跟随。
    function toggleDarkLight() {
        var next = isLight(current()) ? "dark" : "light";
        apply(next, true);
        return next;
    }
    // 暴露给页面按需调用（例如独立页面将来加主题切换按钮时）
    window.CDMP_THEME_INIT = {
        ids: IDS, apply: apply, read: readTheme, faviconHref: faviconHref,
        current: current, isLight: isLight, toggleDarkLight: toggleDarkLight,
    };
    apply(readTheme(), false);
    // 头部脚本先于按钮解析：DOM 就绪后再同步一次一键切换按钮的状态。
    try {
        if (document.readyState === "loading") {
            document.addEventListener("DOMContentLoaded", function () { syncToggleButtons(current()); });
        }
        // DOM 已就绪时上方 apply() 已同步过按钮，无需重复调用。
    } catch (e) {}
    try {
        window.addEventListener("storage", function (e) {
            // 只跟随 localStorage；忽略同源 iframe 的 sessionStorage 改动，避免误同步主题。
            if (e.storageArea && e.storageArea !== window.localStorage) return;
            // localStorage.clear() 的 storage 事件 key 为 null，也要同步回退默认主题。
            if (e.key === "uiTheme") apply(e.newValue || "dark", false);
            else if (!e.key) apply(readTheme(), false);
        });
    } catch (e) {}
}());
