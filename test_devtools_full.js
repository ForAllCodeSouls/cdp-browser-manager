/**
 * 自研九面板移除验证（静态）。
 * 原自研九面板 CDP 复刻已彻底删除，改由浏览器原生 DevTools 承担。
 * 本测试断言：九面板 DOM/函数确实不存在；原生 DevTools 代理链与 Python 注入保留。
 * 运行：node test_devtools_full.js
 */
const fs = require("fs");
const path = require("path");
const { readMainSource, readIndexSource } = require("./test_support");

// index.html 的 JS 已拆到 app/static/js/，DOM 断言用模板壳、JS 断言用完整视图
const html = fs.readFileSync(path.join(__dirname, "app", "templates", "index.html"), "utf8");
const indexSrc = readIndexSource();
const main = readMainSource();

let passed = 0, failed = 0;
function ok(cond, msg) {
  if (cond) { passed++; console.log("  ok  -", msg); }
  else { failed++; console.log("  FAIL-", msg); }
}

console.log("== 自研九面板移除验证 ==");

// 1. 自研九面板 DOM 全部移除；抽屉内嵌 iframe 也已移除
const domTokens = ["dtTabbar", "capWrap", "capCtxMenu", "dtPanelElements", "dtPanelSources",
  "dtPanelPerformance", "dtFlameSvg", "dtPanelApplication", "devMask",
  "sideTabDev", "sideViewDev", "devToolsFrame"];
domTokens.forEach(t => ok(!html.includes('id="' + t + '"'), "DOM 移除: " + t));

// 2. 九面板 JS 函数全部移除
const fnTokens = ["dtSwitch", "dtCmd", "dtDispatch", "dtPerfToggle", "dtLoadProfile",
  "dtFlameRender", "dtHeapSnapshot", "dtScanSecrets", "dtExport", "capConnect", "capGenCurl"];
fnTokens.forEach(fn => ok(!html.includes("function " + fn + "("), "函数移除: " + fn));

// 3. 开发者工具入口改为同屏整合页；原生入口与代理链保留
ok(indexSrc.includes("async function openDev()"), "openDev 入口保留");
ok(indexSrc.includes('"/devtools?sid="'), "openDev 打开同屏整合页 /devtools");
ok(indexSrc.includes('window.open(url, "_blank", "noopener")'), "openDev 用独立窗口打开整合页");
ok(indexSrc.includes("async function openNativeDevTools()"), "原生入口函数保留供直链/兼容");
ok(!html.includes('switchSideView("dev")'), "不再切抽屉 dev 视图");
ok(!html.includes("frame.src = t.url"), "主应用不再内嵌 iframe");
ok(indexSrc.includes("/devtools/inspector.html?ws="), "inspector.html 代理保留");
ok(main.includes('@app.api_route("/{port:int}/devtools/{rest:path}"'), "后端 DevTools 代理保留");
ok(main.includes("def inject_devtools_ws_normalizer("), "ws 参数修正保留");
ok(main.includes("DEVTOOLS_PY_SNIPPET"), "原生右键 Python 注入保留");

// 4. 语言热切换保留、无刷新
ok(indexSrc.includes("function applyLang(lang)"), "i18n 应用函数保留");
ok(indexSrc.includes("const I18N"), "i18n 字典保留");
ok(!html.includes("location.reload"), "无强制刷新");

// 5. R3-14：分享页也接共享转义层，不再保留本地副本
const shareHtml = fs.readFileSync(path.join(__dirname, "app", "templates", "share.html"), "utf8");
ok(shareHtml.includes('<script src="/static/js/00-shared.js"></script>'), "share 页引入共享层");
ok(shareHtml.includes("function esc(s) { return CDMP_SHARED.esc(s); }"), "share 页 esc 走共享层");
ok(shareHtml.includes("function jsArg(s) { return CDMP_SHARED.jsArg(s); }"), "share 页 jsArg 走共享层");
ok(!/return String\(s == null \? "" : s\)\.replace\(/.test(shareHtml), "share 页无本地转义副本");
ok(shareHtml.includes("openLarge(' + jsArg(i.sid) + ')"), "分享卡片 sid 仍走 jsArg");

console.log(`\n结果: ${passed} 通过, ${failed} 失败`);
if (failed) process.exit(1);
