/**
 * 主题覆盖回归：4 个独立页面 + favicon + exe 图标（node test_theme_pages.js）。
 * 覆盖：
 *   1. cast / devtools / quiet / share 都引入 theme-vars.css 与 theme-init.js；
 *   2. theme-vars.css 覆盖 light + 4 角色主题的变量（含各页面特有的 --bar/--on/--ok 等）；
 *   3. theme-init.js 读 localStorage 白名单校验、写 data-theme、favicon 换色、storage 跟随；
 *   4. 页面里原先写死的深色块已改为主题变量；
 *   5. PyInstaller spec 带深色 exe 图标与新增静态资源。
 * 运行：node test_theme_pages.js
 */
const fs = require("fs");
const path = require("path");
const { JSDOM, VirtualConsole } = require("jsdom");

const ROOT = __dirname;
const PAGES = ["cast", "devtools", "quiet", "share"];
const ART = ["sakura", "nocturne", "crimson", "mint"];
const ALL = ["dark", "light"].concat(ART);

let passed = 0, failed = 0;
function ok(cond, msg) {
  if (cond) { passed++; console.log("  ok  -", msg); }
  else { failed++; console.log("  FAIL-", msg); }
}
function eq(a, b, msg) { ok(a === b, `${msg} (期望 ${JSON.stringify(b)}, 实际 ${JSON.stringify(a)})`); }
function read(p) { return fs.readFileSync(path.join(ROOT, p), "utf8"); }

const varsCss = read("app/static/theme-vars.css");
const themeInitJs = read("app/static/js/theme-init.js");

console.log("[模板] 独立页面接入主题资源");
PAGES.forEach(name => {
  const html = read("app/templates/" + name + ".html");
  ok(html.indexOf('href="/static/theme-vars.css"') >= 0, name + ".html 引入 theme-vars.css");
  ok(html.indexOf('src="/static/js/theme-init.js"') >= 0, name + ".html 引入 theme-init.js");
  // 原先写死的深色块必须已语义化
  ok(html.indexOf("background: #0c0e14") < 0, name + ".html 无写死的舞台深色背景");
  ok(html.indexOf("background: #303134") < 0, name + ".html 无写死的药丸深色背景");
});

console.log("[样式] 主题变量覆盖全 six 主题");
["light"].concat(ART).forEach(id => {
  const block = new RegExp('html\\[data-theme="' + id + '"\\]\\s*\\{[^}]*\\}');
  const m = varsCss.match(block);
  ok(!!m, "theme-vars.css 定义主题 " + id);
  if (m) {
    ok(m[0].indexOf("--bg:") >= 0 && m[0].indexOf("--accent:") >= 0,
      "主题 " + id + " 含基础变量 --bg/--accent");
    ok(m[0].indexOf("--bar:") >= 0 && m[0].indexOf("--on:") >= 0 && m[0].indexOf("--ok:") >= 0,
      "主题 " + id + " 含 devtools/quiet 特有变量 --bar/--on/--ok");
    ok(m[0].indexOf("color-scheme:") >= 0, "主题 " + id + " 声明 color-scheme");
  }
});
ok(varsCss.indexOf("html[data-theme=\"dark\"]") < 0, "dark 用各页面默认 :root，无冗余覆盖块");

console.log("[脚本] theme-init.js 主题应用与 favicon 换色");
function makeInitDom(themeValue) {
  const vc = new VirtualConsole();
  const errs = [];
  vc.on("jsdomError", e => errs.push(e.message));
  const dom = new JSDOM('<!DOCTYPE html><html><head><link rel="icon" href="/old.ico"></head><body></body></html>', {
    runScripts: "dangerously", url: "https://example.test/", virtualConsole: vc,
    beforeParse(w) {
      if (themeValue !== undefined) w.localStorage.setItem("uiTheme", themeValue);
    }
  });
  const s = dom.window.document.createElement("script");
  s.textContent = themeInitJs;
  dom.window.document.head.appendChild(s);
  return { w: dom.window, errs };
}
{
  const { w, errs } = makeInitDom("sakura");
  eq(w.document.documentElement.getAttribute("data-theme"), "sakura", "读 uiTheme=sakura 写 data-theme");
  const href = decodeURIComponent(w.document.querySelector('link[rel="icon"]').href);
  ok(href.indexOf("stroke=\"#ff7eb6\"") >= 0, "favicon 用 sakura 强调色 #ff7eb6");
  ok(typeof w.CDMP_THEME_INIT === "object" && w.CDMP_THEME_INIT.ids.length === 6,
    "暴露 CDMP_THEME_INIT 且含 6 个主题 id");
  // 切到 dark：移除 data-theme，favicon 回退蓝色
  w.CDMP_THEME_INIT.apply("dark", false);
  eq(w.document.documentElement.getAttribute("data-theme"), null, "dark 移除 data-theme");
  ok(decodeURIComponent(w.document.querySelector('link[rel="icon"]').href).indexOf("#5b8cff") >= 0,
    "dark favicon 回退默认蓝色");
  eq(errs.length, 0, "theme-init.js 无 JS 异常");
  w.close();
}
{
  const { w } = makeInitDom("not-a-theme");
  eq(w.document.documentElement.getAttribute("data-theme"), null, "脏 localStorage 值回退 dark");
  w.close();
}
{
  const { w } = makeInitDom(undefined);
  eq(w.document.documentElement.getAttribute("data-theme"), null, "无 uiTheme 默认 dark");
  w.close();
}
{
  const { w } = makeInitDom("light");
  // storage 事件：跟随其它标签页切换，不写回 localStorage（避免 ping-pong）
  const ev = new w.StorageEvent("storage", { key: "uiTheme", newValue: "crimson" });
  w.dispatchEvent(ev);
  eq(w.document.documentElement.getAttribute("data-theme"), "crimson", "storage 事件跟随 crimson");
  eq(w.localStorage.getItem("uiTheme"), "light", "storage 事件不写回 localStorage");
  w.close();
}

console.log("[资源] 深色 exe 图标与打包配置");
{
  const ico = path.join(ROOT, "app/static/favicon.ico");
  ok(fs.existsSync(ico) && fs.statSync(ico).size > 4096, "favicon.ico 存在且非空");
  const header = fs.readFileSync(ico).subarray(0, 4);
  eq(Array.from(header).join(","), "0,0,1,0", "favicon.ico 是有效 ICO 格式");
  const spec = read("cdp-manager.spec");
  ok(spec.indexOf("icon='app/static/favicon.ico'") >= 0, "spec 用深色图标打包 exe");
  ok(spec.indexOf("'static/theme-vars.css'") >= 0 && spec.indexOf("'static/js/theme-init.js'") >= 0,
    "spec 显式包含主题资源");
  ok(spec.indexOf("'static/themes/*'") >= 0, "spec 包含暗色立绘 webp");
  const index = read("app/templates/index.html");
  ok(index.indexOf('src="/static/js/theme-init.js"') >= 0, "管理页引入主题引导脚本（favicon 换色）");
  const boot = read("app/static/js/06-boot.js");
  ok(boot.indexOf("window.CDMP_THEME_INIT.apply(t, false)") >= 0, "管理页 applyTheme 同步 favicon 换色");
  ok(ALL.length === 6, "主题清单 6 套一致");
}

console.log(`\n主题覆盖测试：${passed} 通过 / ${failed} 失败`);
process.exit(failed ? 1 : 0);
