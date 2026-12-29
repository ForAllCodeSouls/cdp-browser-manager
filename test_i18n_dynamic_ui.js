/**
 * 动态侧栏多语言（jsdom）。
 * #instanceList 是 data-i18n-raw 容器（防止实例名等用户数据被误翻），此前动态生成的
 * 分组标题/空态/按钮/徽标即使在英文界面也一直是中文。本测试覆盖：
 *   - 英文 / 日文界面下分组标题、空态文案、图标按钮的 title 与 aria-label 均按当前语言翻译
 *   - 运行中实例的徽标（CDP 已就绪、老无头、临时目录、持久目录…）同样翻译
 *   - 用户数据（实例名恰好叫「工具」）不被翻译
 * 运行：node test_i18n_dynamic_ui.js
 */
const fs = require("fs");
const path = require("path");
const { JSDOM, VirtualConsole } = require("jsdom");
const { loadPanelScripts } = require("./test_support");

const html = fs.readFileSync(path.join(__dirname, "app", "templates", "index.html"), "utf8");

let passed = 0, failed = 0;
function ok(cond, msg) {
  if (cond) { passed++; console.log("  ok  -", msg); }
  else { failed++; console.log("  FAIL-", msg); }
}
function eq(a, b, msg) { ok(a === b, `${msg} (期望 ${JSON.stringify(b)}, 实际 ${JSON.stringify(a)})`); }

function makeDom() {
  const vc = new VirtualConsole();
  const jsErrors = [];
  vc.on("jsdomError", e => jsErrors.push(e.message));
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
  dom.window.__jsErrors = jsErrors;
  return dom.window;
}

const FAKE = {
  "sid-dyn-1": { sid: "sid-dyn-1", name: "工具", status: "running", cdp_ready: true,
    host: "local", debug_port: 9222, browser_mode: "headless",
    profile_mode: "ephemeral", cdp_http_proxy: "/9222" },
};
// 有实例时 cdpVersionUrl() 需要 cdp_http_proxy；没实例的断言只看分组与空态

(async () => {
  console.log("[动态侧栏 i18n] 英文：分组标题 / 空态 / 按钮 title 与 aria-label");
  {
    const w = makeDom();
    const d = w.document;
    w.eval("instances = {}; applyLang('en'); render();");
    const list = d.getElementById("instanceList");
    const txt = list.textContent;
    ok(/Temporary instance/.test(txt), "分组标题「临时实例」译为英文");
    ok(/No temporary instances yet · press \+ to create/.test(txt), "临时实例空态译为英文");
    ok(/No persistent instances yet · press \+ to create/.test(txt), "持久实例空态译为英文");
    ok(txt.indexOf("暂无临时实例") < 0 && txt.indexOf("暂无持久实例") < 0, "不再残留中文空态文案");

    const tempCreate = d.querySelector('#group-temp .grp-btn[data-grp-action="create"]');
    const tempStop = d.querySelector('#group-temp .grp-btn[data-grp-action="stop"]');
    const pCreate = d.querySelector('#group-persist .grp-btn[data-grp-action="create"]');
    ok(!!tempCreate && !!tempStop && !!pCreate, "两组的新建 / 停止按钮都在");
    eq(tempCreate.title, "New temporary instance", "临时组新建按钮 title 英文");
    eq(tempCreate.getAttribute("aria-label"), "New temporary instance", "临时组新建按钮 aria-label 英文");
    eq(tempStop.getAttribute("aria-label"), "Stop temporary instances", "临时组停止按钮 aria-label 英文");
    eq(tempStop.title, "Stop temporary instances (all selected by default, can uncheck)", "临时组停止按钮 title 英文");
    eq(pCreate.title, "New persistent instance", "持久组新建按钮 title 英文");
    eq(d.querySelector("#group-temp .group-head").title, "Click to collapse/expand",
      "分组头 title 英文（若词典未收录该译文则保留原文）");
    ok(d.getElementById("group-temp").querySelector(".gname").textContent === "Temporary instance", "gname 文本英文");
    eq(w.__jsErrors.length, 0, "无 JS 异常");
    w.close();
  }

  console.log("[动态侧栏 i18n] 日文：分组标题与空态");
  {
    const w = makeDom();
    w.eval("instances = {}; applyLang('ja'); render();");
    const txt = w.document.getElementById("instanceList").textContent;
    ok(/一時インスタンス/.test(txt), "日文分组标题「一時インスタンス」");
    ok(/一時インスタンスはまだありません/.test(txt), "日文空态文案");
    w.close();
  }

  console.log("[动态侧栏 i18n] 实例徽标翻译，实例名等用户数据不翻译");
  {
    const w = makeDom();
    const d = w.document;
    w.eval("instances = " + JSON.stringify(FAKE) + "; selectedSid = 'sid-dyn-1'; applyLang('en'); render();");
    const txt = d.getElementById("instanceList").textContent;
    ok(txt.indexOf("CDP ready") >= 0, "状态徽标「CDP 已就绪」译英文");
    ok(txt.indexOf("Old headless") >= 0, "内核徽标「老无头」译英文");
    ok(txt.indexOf("Temporary profile") >= 0, "目录徽标「临时目录」译英文");
    ok(txt.indexOf("Preview") >= 0, "监控开关「预览」译英文");
    const nameEl = d.querySelector("#instanceList .inst-name");
    eq(nameEl ? nameEl.textContent : null, "工具", "实例名恰好叫「工具」时不被翻译成 Tools");
    ok(txt.indexOf("CDP 已就绪") < 0 && txt.indexOf("老无头") < 0, "实例列表不再残留中文徽标");
    w.close();
  }

  console.log("[动态侧栏 i18n] 持久目录空态与操作按钮");
  {
    const w = makeDom();
    const d = w.document;
    w.eval("profiles = []; remoteProfiles = []; applyLang('en'); render();");
    eq(d.getElementById("profileList").textContent.trim(), "No persistent profiles", "持久目录空态译英文");
    w.eval("applyLang('zh'); render();");
    eq(d.getElementById("profileList").textContent.trim(), "暂无持久目录", "切回中文恢复原文");
    w.close();
  }

  console.log("[动态侧栏 i18n] 切语言后重绘仍保持译法（applyExplicit 幂等）");
  {
    const w = makeDom();
    const d = w.document;
    w.eval("instances = {}; render(); applyLang('en'); render();");
    const g = d.querySelector("#group-temp .gname").textContent;
    w.eval("render();");
    eq(d.querySelector("#group-temp .gname").textContent, g, "英文状态下再次 render 重绘结果一致");
    ok(g === "Temporary instance", "gname 为英文");
    w.eval("applyLang('zh'); render();");
    eq(d.querySelector("#group-temp .gname").textContent, "临时实例", "切回中文恢复「临时实例」");
    eq(d.querySelector("#group-temp .grp-btn[data-grp-action=\"create\"]").title, "新建临时实例", "切回中文 title 恢复");
    w.close();
  }

  console.log("[顶栏角色徽标] 英/日界面翻译，角色切换不沿用旧原文");
  {
    const w = makeDom();
    const el = w.document.getElementById("roleBadge");
    w.eval("authKnown = true; authInfo = { role: 'admin', kind: 'apikey' }; applyLang('en'); updateRoleBadge();");
    eq(el.textContent, "Admin", "英文界面管理员显示 Admin");
    w.eval("authInfo = { role: 'viewer', kind: 'apikey' }; updateRoleBadge();");
    eq(el.textContent, "Viewer (read-only)", "切换到观察员后显示 Viewer (read-only)，不沿用 Admin");
    w.eval("applyLang('ja')");
    eq(el.textContent, "閲覧者（読み取り専用）", "切到日文后徽标跟着翻译");
    w.eval("applyLang('zh')");
    eq(el.textContent, "观察员（只读）", "切回中文恢复原文");
    w.close();
  }

  console.log(`\n结果: ${passed} passed, ${failed} failed`);
  process.exit(failed ? 1 : 0);
})().catch((e) => { console.error("FATAL", e); process.exit(1); });
