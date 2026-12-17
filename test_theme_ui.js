/**
 * 主题中心 / 角色立绘主题回归（jsdom）。
 * 契约：
 *   - 主题中心弹窗与 6 个主题卡片（深色 / 浅色 / 4 个角色主题），当前主题高亮；
 *   - setTheme/applyTheme 写 data-theme、uiTheme、localStorage，脏值回退深色；
 *   - 旧入口 toggleTheme() 仍保留（打开主题中心）；
 *   - 跨主机偏好同步接受角色主题、拒绝未知主题；
 *   - panel.css 含每个主题的变量块与立绘 url，立绘文件实际存在；
 *   - i18n 字典含主题中心文案；加载无 JS 异常。
 * 运行：node test_theme_ui.js
 */
const fs = require("fs");
const path = require("path");
const { JSDOM, VirtualConsole } = require("jsdom");
const { loadPanelScripts } = require("./test_support");

const html = fs.readFileSync(path.join(__dirname, "app", "templates", "index.html"), "utf8");
const css = fs.readFileSync(path.join(__dirname, "app", "static", "panel.css"), "utf8");

let passed = 0, failed = 0;
function ok(cond, msg) {
  if (cond) { passed++; console.log("  ok  -", msg); }
  else { failed++; console.log("  FAIL-", msg); }
}
function eq(a, b, msg) { ok(a === b, `${msg} (期望 ${JSON.stringify(b)}, 实际 ${JSON.stringify(a)})`); }

const ART_THEMES = ["sakura", "nocturne", "crimson", "mint"];
const ALL_THEMES = ["dark", "light"].concat(ART_THEMES);

function makeDom() {
  const vc = new VirtualConsole();
  const errs = [];
  vc.on("jsdomError", e => errs.push(e.message));
  const dom = new JSDOM(html, {
    runScripts: "dangerously", url: "https://example.test/", virtualConsole: vc,
    beforeParse(w) {
      w.fetch = async () => ({ ok: true, json: async () => ({}) });
      w.WebSocket = class { constructor() {} close() {} send() {} };
      w.alert = () => {}; w.confirm = () => true;
      w.setInterval = () => 0; w.clearInterval = () => {};
    }
  });
  loadPanelScripts(dom.window);
  dom.window.__errs = errs;
  return dom.window;
}

console.log("[DOM] 主题中心元素");
{
  const w = makeDom();
  ok(!!w.document.getElementById("themeMask"), "存在弹窗 #themeMask");
  ok(!!w.document.getElementById("themeGrid"), "存在卡片容器 #themeGrid");
  ok(!!w.document.getElementById("themeArt"), "存在立绘装饰层 #themeArt");
  ok(html.indexOf('onclick="toggleTheme()"') >= 0, "工具菜单仍保留 toggleTheme() 入口");
  ok(typeof w.toggleTheme === "function", "toggleTheme 仍为可调用函数");
  eq(w.__errs.length, 0, "加载无 JS 异常");
  w.close();
}

console.log("[渲染] 主题卡片");
{
  const w = makeDom();
  w.openTheme();
  ok(w.document.getElementById("themeMask").classList.contains("open"), "openTheme 打开主题中心");
  const cards = Array.from(w.document.querySelectorAll("#themeGrid .theme-card"));
  eq(cards.length, ALL_THEMES.length, "卡片数量与主题清单一致");
  cards.forEach((c, i) => {
    eq(c.getAttribute("data-theme-id"), ALL_THEMES[i], `第 ${i + 1} 张卡片为主题 ${ALL_THEMES[i]}`);
    ok(!!c.querySelector(".theme-card-name"), "卡片含名称 " + ALL_THEMES[i]);
  });
  ok(cards[0].classList.contains("on"), "默认深色卡片高亮");
  ok(cards[0].querySelector(".theme-card-on"), "当前主题显示「使用中」角标");
  ART_THEMES.forEach(id => {
    const card = w.document.querySelector('.theme-card[data-theme-id="' + id + '"]');
    const art = card.querySelector(".theme-card-art");
    ok((art.getAttribute("style") || "").indexOf("/static/themes/" + id + "-thumb.webp") >= 0,
      "角色主题 " + id + " 卡片使用立绘缩略图");
  });
  // 深/浅色基础主题：迷你界面预览（用主题自身配色变量绘制），不再是单色渐变
  ["dark", "light"].forEach(id => {
    const card = w.document.querySelector('.theme-card[data-theme-id="' + id + '"]');
    const art = card.querySelector(".theme-card-art.base");
    ok(!!art, id + " 卡片使用 base 预览容器");
    ok(/--p-bg:#[0-9a-f]{6}/.test(art.getAttribute("style") || ""), id + " 预览带 --p-bg 配色变量");
    ok(!!art.querySelector(".t-mock .t-side") && !!art.querySelector(".t-mock .t-main"),
      id + " 预览含迷你侧栏与主区域");
  });
  // 无障碍：当前卡片 aria-pressed=true，其余 false
  eq(cards[0].getAttribute("aria-pressed"), "true", "当前主题 aria-pressed=true");
  eq(cards[1].getAttribute("aria-pressed"), "false", "非当前主题 aria-pressed=false");
  eq(w.__errs.length, 0, "渲染无 JS 异常");
  w.close();
}

console.log("[切换] setTheme / applyTheme");
{
  const w = makeDom();
  w.openTheme();
  w.eval('setTheme("sakura")');
  eq(w.document.documentElement.getAttribute("data-theme"), "sakura", "data-theme 设为 sakura");
  eq(w.eval("uiTheme"), "sakura", "uiTheme = sakura");
  eq(w.localStorage.getItem("uiTheme"), "sakura", "localStorage 持久化 uiTheme");
  eq(w.eval("collectPrefs().theme"), "sakura", "collectPrefs 上报 sakura 供跨主机同步");
  ok(w.document.querySelector('.theme-card[data-theme-id="sakura"]').classList.contains("on"),
    "切换后 sakura 卡片高亮");
  ok(!w.document.querySelector('.theme-card[data-theme-id="dark"]').classList.contains("on"),
    "旧主题卡片取消高亮");
  eq(w.document.activeElement && w.document.activeElement.getAttribute("data-theme-id"), "sakura",
    "切换后焦点留在选中的卡片上（重绘不丢焦点）");
  eq(w.document.querySelector('.theme-card[data-theme-id="sakura"]').getAttribute("aria-pressed"), "true",
    "切换后 aria-pressed 同步为 true");
  w.eval('setTheme("mint")');
  eq(w.document.documentElement.getAttribute("data-theme"), "mint", "切到 mint 主题");
  w.eval('applyTheme("light")');
  eq(w.document.documentElement.getAttribute("data-theme"), "light", "light 仍可正常切换");
  w.eval('applyTheme("dark")');
  eq(w.document.documentElement.getAttribute("data-theme"), null, "dark 移除 data-theme 属性");
  w.eval('applyTheme("<script>alert(1)</script>")');
  eq(w.eval("uiTheme"), "dark", "未知主题回退 dark");
  eq(w.document.documentElement.getAttribute("data-theme"), null, "未知主题不写入 DOM 属性");
  eq(w.localStorage.getItem("uiTheme"), "dark", "未知主题回退后写回 dark");
  w.close();
}

console.log("[兼容] 旧入口与脏数据");
{
  const w = makeDom();
  w.openTheme();
  w.toggleTheme();
  ok(w.document.getElementById("themeMask").classList.contains("open"), "toggleTheme 打开主题中心");
  ok(!w.document.getElementById("toolMenu").classList.contains("open"), "打开主题中心时收起工具菜单");
  w.eval('closeTheme()');
  ok(!w.document.getElementById("themeMask").classList.contains("open"), "closeTheme 关闭弹窗");
  // 脏 localStorage 值（旧版本/手改）启动时不生效
  w.localStorage.setItem("uiTheme", "not-a-theme");
  const w2 = makeDom();
  eq(w2.eval("uiTheme"), "dark", "启动时脏 uiTheme 回退 dark");
  ok(!w2.document.documentElement.getAttribute("data-theme"), "脏值不写入 data-theme");
  w2.close();
  w.close();
}

console.log("[同步] applyRemotePrefs 白名单");
{
  const w = makeDom();
  w.eval("uiPrefsRev = 0");
  w.eval('applyRemotePrefs({theme: "crimson"}, 10)');
  eq(w.document.documentElement.getAttribute("data-theme"), "crimson", "远端角色主题 crimson 生效");
  w.eval('applyRemotePrefs({theme: "evil-theme"}, 11)');
  eq(w.eval("uiTheme"), "crimson", "远端未知主题被忽略，保持当前主题");
  eq(w.document.documentElement.getAttribute("data-theme"), "crimson", "未知远端主题不改 DOM");
  w.close();
}

console.log("[样式与资源] 主题变量块与立绘文件");
{
  ALL_THEMES.slice(2).forEach(id => {
    ok(css.indexOf('html[data-theme="' + id + '"] {') >= 0, "panel.css 存在主题变量块 " + id);
    ok(css.indexOf('html[data-theme="' + id + '"] .theme-art') >= 0, "panel.css 存在立绘规则 " + id);
    ok(css.indexOf("/static/themes/" + id + ".webp") >= 0, "panel.css 引用立绘 " + id + ".webp");
  });
  ok(css.indexOf(".theme-art {") >= 0, "panel.css 定义了立绘装饰层 .theme-art");
  ok(/\.theme-art\s*\{[^}]*z-index:\s*2/.test(css), "立绘层 z-index 高于内容、低于弹窗(100)");
  ok(/\.theme-art\s*\{[^}]*pointer-events:\s*none/.test(css), "立绘层不拦截指针事件");
  ok(/header\s*\{\s*z-index:\s*3;\s*\}/.test(css), "顶栏位于立绘层之上");
  ok(css.indexOf('body:has(#frameWrap[style*="block"]) .theme-art') >= 0, "有画面显示时立绘自动淡出");
  ok(css.indexOf('body:has(#logDrawer.open) .theme-art') >= 0, "日志抽屉打开时立绘自动淡出");
  ok(css.indexOf('body:has(.layout.monitor-mode) .theme-art') >= 0, "监控主面板打开时立绘自动淡出");
  ok(css.indexOf(".theme-card:hover:not(:disabled)") >= 0, "卡片 hover 规则特异性足够，不被全局 button:hover 覆盖");
  ok(css.indexOf(".t-mock .t-side") >= 0 && css.indexOf(".t-mock .t-main") >= 0, "panel.css 含迷你界面预览样式");
  const bootJs = fs.readFileSync(path.join(__dirname, "app", "static", "js", "06-boot.js"), "utf8");
  ok(bootJs.indexOf("function themeCardPreview(") >= 0, "06-boot.js 定义 themeCardPreview 预览生成函数");
  ART_THEMES.forEach(id => {
    ["", "-thumb"].forEach(suffix => {
      const f = path.join(__dirname, "app", "static", "themes", id + suffix + ".webp");
      ok(fs.existsSync(f) && fs.statSync(f).size > 2048, "立绘文件存在：" + id + suffix + ".webp");
    });
  });
  ok(html.indexOf('id="themeMask"') >= 0, "index.html 含主题中心弹窗");
  ok(html.indexOf('id="themeArt"') >= 0, "index.html 含立绘装饰层");
}

console.log("[i18n] 主题中心文案");
{
  const dict = fs.readFileSync(path.join(__dirname, "app", "static", "js", "01b-i18n-extra.js"), "utf8");
  ["主题中心", "使用中"].forEach(k => ok(dict.indexOf('"' + k + '":') >= 0, "字典含词条：" + k));
  const w = makeDom();
  w.applyLang("en");
  const h3 = w.document.querySelector("#themeMask h3");
  eq(h3.textContent.trim(), "Theme Center", "英文下主题中心标题生效");
  w.applyLang("zh");
  eq(h3.textContent.trim(), "主题中心", "切回中文标题还原");
  w.close();
}

console.log("[i18n] 卡片静态文案按当前语言翻译");
{
  const w = makeDom();
  w.applyLang("en");
  w.openTheme();
  eq(w.document.querySelector('.theme-card[data-theme-id="dark"] .theme-card-name').textContent, "Dark",
    "英文下深色主题名翻译");
  eq(w.document.querySelector('.theme-card[data-theme-id="dark"] .theme-card-desc').textContent, "Default dark",
    "英文下深色主题描述翻译");
  eq(w.document.querySelector('.theme-card[data-theme-id="dark"] .theme-card-on').textContent, "In use",
    "英文下「使用中」角标翻译");
  eq(w.document.querySelector('.theme-card[data-theme-id="sakura"] .theme-card-name').textContent, "Sakura · First Snow",
    "英文下角色主题名翻译");
  w.applyLang("zh");
  eq(w.document.querySelector('.theme-card[data-theme-id="dark"] .theme-card-name').textContent, "深色",
    "切回中文主题名还原");
  eq(w.document.querySelector('.theme-card[data-theme-id="sakura"] .theme-card-desc').textContent, "和风樱色 · 原创立绘",
    "切回中文角色主题描述还原");
  eq(w.__errs.length, 0, "翻译过程无 JS 异常");
  w.close();
}

console.log("[样式] color-scheme 与原生控件");
{
  ok(/:root\s*\{[^}]*color-scheme:\s*dark/.test(css), "深色为默认 color-scheme: dark");
  ok(/html\[data-theme="light"\]\s*\{[^}]*color-scheme:\s*light/.test(css), "light 主题 color-scheme: light");
  ok(/html\[data-theme="mint"\]\s*\{[^}]*color-scheme:\s*light/.test(css), "mint 主题 color-scheme: light");
}

console.log("[交互] 弹窗打开时远端同步 / 初始焦点");
{
  const w = makeDom();
  w.openTheme();
  eq(w.document.activeElement && w.document.activeElement.getAttribute("data-theme-id"), "dark",
    "打开主题中心时焦点落在当前选中的卡片");
  w.eval('uiPrefsRev = 0; applyRemotePrefs({theme: "crimson"}, 5)');
  eq(w.document.querySelector("#themeGrid .theme-card.on").getAttribute("data-theme-id"), "crimson",
    "弹窗打开时远端同步改主题，卡片高亮同步刷新");
  w.close();
}

console.log("[健壮性] localStorage 被禁用（沙箱 iframe / 隐私模式）");
{
  const vc = new VirtualConsole();
  const errs = [];
  vc.on("jsdomError", e => errs.push(e.message));
  const dom = new JSDOM(html, {
    runScripts: "dangerously", url: "https://example.test/", virtualConsole: vc,
    beforeParse(w) {
      w.fetch = async () => ({ ok: true, json: async () => ({}) });
      w.WebSocket = class { constructor() {} close() {} send() {} };
      w.alert = () => {}; w.setInterval = () => 0; w.clearInterval = () => {};
      Object.defineProperty(w, "localStorage", { get() { throw new Error("SecurityError"); } });
    }
  });
  loadPanelScripts(dom.window);
  const w = dom.window;
  eq(w.eval("uiTheme"), "dark", "存储不可读时默认深色");
  w.openTheme();
  eq(w.document.querySelectorAll("#themeGrid .theme-card").length, ALL_THEMES.length,
    "存储被禁时主题中心仍能正常渲染");
  w.eval('setTheme("sakura")');
  eq(w.document.documentElement.getAttribute("data-theme"), "sakura", "存储被禁时切换主题仍生效");
  eq(errs.length, 0, "存储被禁时加载与切换无 JS 异常");
  w.close();
}

console.log(`\n主题中心/角色主题测试：${passed} 通过 / ${failed} 失败`);
process.exit(failed ? 1 : 0);
