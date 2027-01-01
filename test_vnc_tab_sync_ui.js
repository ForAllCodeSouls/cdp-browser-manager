/**
 * VNC 模式新标签同步与后台省流边界（jsdom）。
 * 复现场景：面板里打开百度，点热搜（target="_blank"）后「没有打开对应的 tab」。
 * 覆盖：
 *   - 焦点进入 VNC/cast iframe 不再触发 enterBgEco（否则 iframe 被移除、轮询停止）
 *   - 真正隐藏标签页（visibilitychange）仍进入省流，回前台恢复
 *   - VNC +「自动切:关」：热搜弹出的新标签成为浏览器前台（active）时，
 *     导航条选中态与地址栏同步到该标签，且不调用 /activate 抢焦点
 *   - VNC +「自动切:关」：脚本在后台打开的新标签（active 不变）不抢选中态
 *   - 首次挂载 VNC 导航条时以浏览器真实前台标签为准
 * 运行：node test_vnc_tab_sync_ui.js
 */
const fs = require("fs");
const path = require("path");
const { JSDOM, VirtualConsole } = require("jsdom");
const { loadPanelScripts } = require("./test_support");

const html = fs.readFileSync(path.join(__dirname, "app", "templates", "index.html"), "utf8");
const toolsJs = fs.readFileSync(path.join(__dirname, "app", "static", "js", "05-tools.js"), "utf8");
const instancesJs = fs.readFileSync(path.join(__dirname, "app", "static", "js", "03-instances.js"), "utf8");
const mainPy = fs.readFileSync(path.join(__dirname, "app", "main.py"), "utf8");

let passed = 0, failed = 0;
function ok(cond, msg) {
  if (cond) { passed++; console.log("  ok  -", msg); }
  else { failed++; console.log("  FAIL-", msg); }
}
function eq(a, b, msg) { ok(a === b, `${msg} (期望 ${JSON.stringify(b)}, 实际 ${JSON.stringify(a)})`); }

function makeDom(targets) {
  const calls = [];
  const vc = new VirtualConsole();
  const jsErrors = [];
  vc.on("jsdomError", e => jsErrors.push(e.message));
  const dom = new JSDOM(html, {
    runScripts: "dangerously", url: "https://example.test/", virtualConsole: vc,
    beforeParse(w) {
      w.fetch = async (url, options = {}) => {
        const method = (options.method || "GET").toUpperCase();
        calls.push(method + " " + url);
        if (String(url).indexOf("/api/instance/s1/targets") === 0 && method === "GET") {
          return { ok: true, status: 200, json: async () => ({ targets }) };
        }
        return { ok: true, status: 200, json: async () => ({}) };
      };
      w.WebSocket = class { constructor() {} close() {} send() {} };
      w.alert = () => {}; w.confirm = () => true;
      w.setInterval = () => 0; w.clearInterval = () => {};
      w.setTimeout = () => 0; w.clearTimeout = () => {};
    }
  });
  loadPanelScripts(dom.window);
  dom.window.__calls = calls;
  dom.window.__jsErrors = jsErrors;
  return dom.window;
}

const old = [
  { id: "t_home", title: "百度一下，你就知道", url: "https://www.baidu.com/", active: false },
  { id: "t_a", title: "旧热点_百度搜索", url: "https://www.baidu.com/s?wd=a", active: true },
];
const addedActive = [
  { id: "t_a", title: "旧热点_百度搜索", url: "https://www.baidu.com/s?wd=a", active: false },
  { id: "t_home", title: "百度一下，你就知道", url: "https://www.baidu.com/", active: false },
  { id: "t_hot", title: "热搜热点_百度搜索", url: "https://www.baidu.com/s?wd=hot", active: true },
];
const addedBackground = [
  { id: "t_a", title: "旧热点_百度搜索", url: "https://www.baidu.com/s?wd=a", active: true },
  { id: "t_home", title: "百度一下，你就知道", url: "https://www.baidu.com/", active: false },
  { id: "t_bg", title: "后台弹窗", url: "https://example.test/popup", active: false },
];

function setupPoll(w, targets) {
  w.__targets = targets;
  w.fetch = async (url, options = {}) => {
    const method = (options.method || "GET").toUpperCase();
    w.__calls.push(method + " " + url);
    if (String(url).indexOf("/api/instance/s1/targets") === 0 && method === "GET") {
      return { ok: true, status: 200, json: async () => ({ targets: w.__targets }) };
    }
    return { ok: true, status: 200, json: async () => ({}) };
  };
  try { w.eval(`
    monitorViewOpen = false;
    selectedSid = "s1";
    instances = { s1: { sid: "s1", status: "running", profile_mode: "ephemeral",
      browser_mode: "full", name: "百度测试" } };
    settings.autoSwitchTab = false;
    screenLocked = false;
    castState = { sid: "s1", tid: "t_home", targets: ${JSON.stringify(old)}, sig: "" };
    setPreferredTid("t_home");
  `); } catch(e) { console.log("SETUP ERR", e.message); }
}

console.log("[省流边界] 焦点进入画面 iframe 不再误判为离开");
{
  ok(!/'window\.addEventListener\("blur",\s*enterBgEco\)'/.test(toolsJs),
    "05-tools.js 不再监听 window blur 进入省流");
  ok(/document\.addEventListener\("visibilitychange"/.test(toolsJs) && /!document\.hidden && !bgEcoMode/.test(toolsJs),
    "仍按标签页可见性进入/退出省流");
  ok(/window\.addEventListener\("focus"/.test(toolsJs), "窗口获得焦点时仍恢复省流");
  ok(/不能用 window blur/.test(toolsJs), "注释说明 iframe 焦点陷阱");
}

console.log("[VNC 同步] target=_blank 新标签成为前台时同步选中态，不主动 activate");
{
  const w = makeDom(addedActive);
  setupPoll(w, addedActive);
  // 直接替换 fetch 以读取动态 targets
  return (async () => {
    await new Promise(r => setImmediate(r)); // 等启动时的首轮 load() 完成，再注入测试状态
    setupPoll(w, addedActive);
    await w.eval("pollCastTargets()");
    eq(w.eval("castState.tid"), "t_hot", "导航条选中态切到浏览器前台新标签");
    eq(w.eval("castPreferredTid"), "t_hot", "首选标签同步，避免重挂 VNC 时激活回旧页");
    eq(w.document.querySelectorAll("#castBar .chip.on").length, 1, "仅一个高亮标签");
    eq(w.document.querySelector("#castBar .chip.on .chip-label").textContent, "热搜热点_百度搜索", "高亮的是新热点");
    ok(!w.__calls.some(x => x.indexOf("/activate") !== -1), "未调用 /activate（不抢焦点）");
    w.close();

    const w2 = makeDom(addedBackground);
    await new Promise(r => setImmediate(r));
    setupPoll(w2, addedBackground);
    await w2.eval("pollCastTargets()");
    eq(w2.eval("castState.tid"), "t_home", "后台脚本弹窗不抢走当前选中态");
    eq(w2.document.querySelectorAll("#castBar .chip").length, 3, "后台新标签仍出现在导航条上");
    ok(!w2.__calls.some(x => x.indexOf("/activate") !== -1), "后台弹窗同样不调用 /activate");
    w2.close();

    // 首次挂载 VNC 导航条：上次视图记住旧 tid，但浏览器前台已是新热点
    const w3 = makeDom(addedActive);
    await new Promise(r => setImmediate(r));
    w3.eval(`monitorViewOpen = false; selectedSid = "s1"; frameSid = "s1";
      instances = { s1: { sid: "s1", status: "running", profile_mode: "ephemeral",
        browser_mode: "full", name: "百度测试" } };
      settings.autoSwitchTab = false; screenLocked = false; castState = null;
      setPreferredTid("t_home");`);
    await w3.eval("mountVncNav(instances.s1, true)");
    eq(w3.eval("castState.tid"), "t_hot", "首次挂载跟随浏览器真实前台标签");
    eq(w3.eval("castPreferredTid"), "t_hot", "同步首选标签");
    w3.close();

    console.log("[VNC 同步] Chrome 原生标签栏切换与主动激活竞态");
    {
      const nativeSwitch = [
        { id: "t_home", title: "百度一下，你就知道", url: "https://www.baidu.com/", active: false },
        { id: "t_a", title: "旧热点_百度搜索", url: "https://www.baidu.com/s?wd=a", active: true },
      ];
      const w4 = makeDom(nativeSwitch);
      await new Promise(r => setImmediate(r));
      setupPoll(w4, nativeSwitch);
      w4.eval(`settings.preview = "vnc"; castState = { sid: "s1", tid: "t_home",
        targets: ${JSON.stringify(nativeSwitch)}, sig: "" }; setPreferredTid("t_home");`);
      await w4.eval("pollCastTargets()");
      eq(w4.eval("castState.tid"), "t_a", "Chrome 自带标签栏切换后导航条跟随真实前台");
      eq(w4.eval("castPreferredTid"), "t_a", "首选标签同步，避免重挂 VNC 切回旧页");
      eq(w4.document.querySelector("#castBar .chip.on .chip-label").textContent, "旧热点_百度搜索", "高亮标签与画面一致");
      ok(!w4.__calls.some(x => x.indexOf("/activate") !== -1), "原生切换同步不调用 /activate");
      w4.close();
    }
    {
      // UI 刚主动 /activate 后，轮询中已在途的旧 active 响应不能把选择抢回去
      const w5 = makeDom(old);
      await new Promise(r => setImmediate(r));
      setupPoll(w5, old);
      w5.eval(`settings.preview = "vnc"; castState = { sid: "s1", tid: "t_home",
        targets: ${JSON.stringify(old)}, sig: "" }; setPreferredTid("t_home");
        noteCastActivate("s1");`);
      await w5.eval("pollCastTargets()");
      eq(w5.eval("castState.tid"), "t_home", "主动激活的 3s 保护窗口内不被旧 active 抢回");
      w5.close();
    }
    {
      const w6 = makeDom(old);
      await new Promise(r => setImmediate(r));
      setupPoll(w6, old);
      w6.eval(`settings.preview = "vnc"; screenLocked = true; castState = { sid: "s1", tid: "t_home",
        targets: ${JSON.stringify(old)}, sig: "" }; setPreferredTid("t_home");`);
      await w6.eval("pollCastTargets()");
      eq(w6.eval("castState.tid"), "t_home", "屏幕锁期间不因脚本切换前台而改动选中态");
      w6.close();
    }

    {
      const w7 = makeDom(addedActive);
      await new Promise(r => setImmediate(r));
      setupPoll(w7, addedActive);
      const origFetch = w7.fetch;
      w7.fetch = async (...a) => {
        const r = await origFetch(...a);
        // 模拟 fetchTargets 在途期间用户切换实例
        w7.eval('selectedSid = "s2"; castState = { sid: "s2", tid: "s2_tab", targets: [], sig: "" };');
        return r;
      };
      await w7.eval("pollCastTargets()");
      eq(w7.eval("castState.sid"), "s2", "轮询 await 后切换实例，旧响应不覆盖新会话 sid");
      eq(w7.eval("castState.tid"), "s2_tab", "轮询 await 后切换实例，旧响应不覆盖新会话标签");
      w7.close();
    }

    console.log("[后端] /api/instance/{sid}/targets 标记前台 active");
    const fn = mainPy.slice(mainPy.indexOf("async def api_targets("), mainPy.indexOf("def normalize_target_url("));
    ok(/"active": idx == 0/.test(fn), "CDP /json/list 第一个页面标记 active=True");
    ok(/sort_targets_by_open_order\(sid, pages\)/.test(fn), "返回仍按打开顺序排列");
    ok(/const active = targets\.find\(t => t\.active\)/.test(toolsJs), "pollCastTargets 读取 active 标记");
    ok(/if \(firstMount && active && active\.id !== tid\)/.test(instancesJs), "mountVncNav 首次挂载采用 active");

    console.log(`\n结果: ${passed} passed, ${failed} failed`);
    if (failed) process.exitCode = 1;
  })();
}
