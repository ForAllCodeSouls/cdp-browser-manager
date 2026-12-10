/**
 * 启动器下拉的用户可见链路测试（jsdom，真跑 DOM + 真跑 confirmCreate）。
 *
 * 源码断言只能证明「字段写进去了」，证明不了「用户选 pydoll 后请求里真带上了」。
 * 本测试把面板脚本按真实 <script> 顺序灌进 jsdom，操作新建弹窗的下拉，
 * 拦截 fetch 层（api）捕获实际发出的请求体，验证整条链路。
 *
 * 覆盖：
 *   1. 下拉选 pydoll → /instance/new 请求体 browser_launcher="pydoll"
 *   2. 下拉保持默认 chrome → 请求体 browser_launcher="chrome"
 *   3. 内核下拉与启动器下拉互不干扰（headless + pydoll 一起提交）
 *   4. 模板保存把 browser_launcher 写进 config；应用模板回填下拉
 *   5. 实例徽章：pydoll 多一枚，chrome 不多
 *
 * 运行：node test_launcher_ui.js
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
  vc.on("jsdomError", (e) => jsErrors.push(e.message));
  const dom = new JSDOM(html, {
    runScripts: "dangerously", url: "https://example.test/", virtualConsole: vc,
    beforeParse(w) {
      w.fetch = async () => ({ ok: true, json: async () => ({}) });
      w.WebSocket = class { constructor() {} close() {} send() {} };
      w.alert = () => {}; w.confirm = () => true;
      // 创建成功后面板会起一个 2.5s × 8 次的就绪轮询，测试里掐掉，避免挂住。
      w.setInterval = () => 0;
      w.clearInterval = () => {};
    }
  });
  loadPanelScripts(dom.window);
  dom.window.__jsErrors = jsErrors;
  return dom.window;
}

/** 真跑一次新建实例提交，返回拦截到的 /instance/new 请求体。 */
async function submitNew(launcher, mode, stealth) {
  const w = makeDom();
  const seen = [];
  w.api = async (url, options) => {
    const body = options && options.body ? JSON.parse(options.body) : null;
    seen.push({ url, body });
    if (url.indexOf("/instance/new") >= 0) {
      return { sid: "sid-test", debug_port: 9222, browser_mode: mode || "headless",
               browser_launcher: launcher, cdp_ready: false };
    }
    return { profiles: [] };
  };
  w.load = async () => {};
  w.resetFrameState = () => {};
  w.eval(`
    apiKey = ""; authRequired = false;
    instances = {}; profiles = []; remoteProfiles = []; hosts = [];
    $("createMode").value = "ephemeral";
    $("createBrowser").value = ${JSON.stringify(mode || "headless")};
    $("createLauncher").value = ${JSON.stringify(launcher)};
  `);
  if (stealth) w.document.getElementById("createStealth").checked = true;
  await w.confirmCreate();
  const post = seen.find(x => x.url.indexOf("/instance/new") >= 0);
  const errors = w.__jsErrors.slice();
  w.close();
  return { body: post && post.body, errors, seen };
}

(async () => {
  console.log("[1] 下拉选 pydoll → 请求体真的带上 launcher");
  {
    const r = await submitNew("pydoll", "headless");
    eq(r.errors.length, 0, "提交全程无 JS 异常");
    ok(!!r.body, "确实发出了 /instance/new 请求");
    eq(r.body && r.body.browser_launcher, "pydoll", "请求体 browser_launcher=pydoll");
    eq(r.body && r.body.browser_mode, "headless", "内核字段仍是 headless，互不影响");
    eq(r.body && r.body.profile_mode, "ephemeral", "目录模式字段不受影响");
  }

  console.log("[2] 默认 chrome → 请求体是 chrome");
  {
    const r = await submitNew("chrome", "full");
    eq(r.errors.length, 0, "提交全程无 JS 异常");
    eq(r.body && r.body.browser_launcher, "chrome", "请求体 browser_launcher=chrome");
    eq(r.body && r.body.browser_mode, "full", "内核字段仍是 full");
  }

  console.log("[3] 新建弹窗的下拉在页面里真实存在且两个选项都在");
  {
    const w = makeDom();
    const sel = w.document.getElementById("createLauncher");
    ok(!!sel, "#createLauncher 存在");
    eq(sel && sel.tagName, "SELECT", "是 select 元素");
    eq(sel && sel.options.length, 2, "恰好 chrome / pydoll 两个选项");
    eq(sel && sel.options[0].value, "chrome", "第一项是默认 chrome");
    eq(sel && sel.options[1].value, "pydoll", "第二项是 pydoll");
    eq(sel && sel.value, "chrome", "默认选中 chrome（老行为不变）");
    w.close();
  }

  console.log("[4] 模板保存/回填启动器");
  {
    const w = makeDom();
    let saved = null;
    let applied = null;
    w.api = async (url, options) => {
      if (url.indexOf("/api/templates") >= 0 && options && options.method === "POST") {
        saved = JSON.parse(options.body);
        return { ok: true };
      }
      if (url.indexOf("/api/templates") >= 0) {
        return { templates: [{ id: "t1", name: "pydoll 模板", config: applied }] };
      }
      return {};
    };
    w.loadTpls = () => {};
    w.eval(`
      apiKey = ""; authRequired = false;
      $("tplName").value = "pydoll 模板";
      $("createMode").value = "ephemeral";
      $("createBrowser").value = "headless-new";
      $("createLauncher").value = "pydoll";
      $("createProxy").value = "http://1.2.3.4:8080";
    `);
    w.saveCurrentAsTemplate();
    await new Promise(r => setTimeout(r, 30));
    ok(!!saved, "模板保存请求发出");
    eq(saved && saved.config.browser_launcher, "pydoll", "config 里写入 browser_launcher=pydoll");

    applied = saved.config;
    w.eval(`$("createLauncher").value = "chrome";`);
    await w.applyTpl("t1");
    await new Promise(r => setTimeout(r, 30));
    eq(w.document.getElementById("createLauncher").value, "pydoll", "应用模板后回填为 pydoll");
    eq(w.document.getElementById("createBrowser").value, "headless-new", "内核字段同样回填");
    eq(w.__jsErrors.length, 0, "模板链路无 JS 异常");
    w.close();
  }

  console.log("[5] 实例徽章只在 pydoll 时出现");
  {
    const w = makeDom();
    const forPydoll = w.kernelBadge({ browser_mode: "headless", browser_launcher: "pydoll" });
    const forChrome = w.kernelBadge({ browser_mode: "headless", browser_launcher: "chrome" });
    const forOld = w.kernelBadge({ browser_mode: "headless" });
    ok(forPydoll.indexOf("badge pydoll") >= 0, "pydoll 实例多一枚徽章");
    ok(forChrome.indexOf("badge pydoll") < 0, "chrome 实例不加徽章");
    ok(forOld.indexOf("badge pydoll") < 0, "老实例（无字段）不加徽章");
    ok(forPydoll.indexOf("badge headless") >= 0, "内核徽章仍在");
    w.close();
  }

  console.log("[6] 伪装复选框：勾了才提交，两种启动器都生效");
  {
    const on = await submitNew("pydoll", "headless", true);
    eq(on.errors.length, 0, "勾选提交全程无 JS 异常");
    eq(on.body && on.body.browser_stealth, true, "pydoll + 勾选 → browser_stealth=true");

    const off = await submitNew("pydoll", "headless", false);
    eq(off.body && off.body.browser_stealth, false, "pydoll + 未勾选 → browser_stealth=false");

    // chrome 直接启动同样支持伪装：勾了就发 true，不能被启动器过滤掉
    const chrome = await submitNew("chrome", "full", true);
    eq(chrome.errors.length, 0, "chrome 勾选提交无 JS 异常");
    eq(chrome.body && chrome.body.browser_stealth, true, "chrome + 勾选 → browser_stealth=true");
    eq(chrome.body && chrome.body.browser_launcher, "chrome", "启动器字段不受影响");

    const chromeOff = await submitNew("chrome", "full", false);
    eq(chromeOff.body && chromeOff.body.browser_stealth, false, "chrome + 未勾选 → false");
  }

  console.log("[7] 复选框与启动器解耦（不再按 launcher 禁用）");
  {
    const w = makeDom();
    const box = w.document.getElementById("createStealth");
    ok(!!box, "#createStealth 存在");
    eq(box && box.type, "checkbox", "是复选框");
    eq(box.disabled, false, "默认可用（chrome 也是默认启动器）");

    // 切换启动器不应影响勾选状态与可用性
    const sel = w.document.getElementById("createLauncher");
    box.checked = true;
    sel.value = "chrome";
    sel.dispatchEvent(new w.Event("change"));
    eq(box.disabled, false, "切到 chrome 仍可用");
    eq(box.checked, true, "切启动器不清空勾选");
    sel.value = "pydoll";
    sel.dispatchEvent(new w.Event("change"));
    eq(box.checked, true, "切回 pydoll 勾选还在");
    eq(w.__jsErrors.length, 0, "切换链路无 JS 异常");
    w.close();
  }

  console.log("[8] 记住上次选过的状态（localStorage）");
  {
    const w = makeDom();
    const box = w.document.getElementById("createStealth");
    const key = w.CDMP_CONST.STORAGE.launcherStealth;
    eq(w.localStorage.getItem(key), null, "初始没有记录");

    box.checked = true;
    box.dispatchEvent(new w.Event("change"));
    eq(w.localStorage.getItem(key), "1", "勾选后写入 localStorage=1");

    // 关掉再打开：应从 localStorage 回填
    w.closeCreate();
    box.checked = false;
    w.openCreate();
    eq(box.checked, true, "重新打开弹窗回填上次勾选");

    box.checked = false;
    box.dispatchEvent(new w.Event("change"));
    eq(w.localStorage.getItem(key), "0", "取消勾选写入 0");
    w.closeCreate();
    box.checked = true;
    w.openCreate();
    eq(box.checked, false, "上次取消过就保持不勾选");
    eq(w.__jsErrors.length, 0, "记忆链路无 JS 异常");
    w.close();
  }

  console.log("[9] 模板保存/回填伪装");
  {
    const w = makeDom();
    let saved = null;
    let applied = null;
    w.api = async (url, options) => {
      if (url.indexOf("/api/templates") >= 0 && options && options.method === "POST") {
        saved = JSON.parse(options.body);
        return { ok: true };
      }
      if (url.indexOf("/api/templates") >= 0) {
        return { templates: [{ id: "t1", name: "伪装模板", config: applied }] };
      }
      return {};
    };
    w.loadTpls = () => {};
    w.eval(`
      apiKey = ""; authRequired = false;
      $("tplName").value = "伪装模板";
      $("createMode").value = "ephemeral";
      $("createLauncher").value = "pydoll";
    `);
    w.document.getElementById("createStealth").checked = true;
    w.saveCurrentAsTemplate();
    await new Promise(r => setTimeout(r, 30));
    eq(saved && saved.config.browser_stealth, true, "config 里写入 browser_stealth=true");

    applied = saved.config;
    // 先把当前勾选和 localStorage 都改成「不勾」，验证确实是模板把它改回来的
    w.document.getElementById("createStealth").checked = false;
    w.document.getElementById("createStealth").dispatchEvent(new w.Event("change"));
    await w.applyTpl("t1");
    await new Promise(r => setTimeout(r, 30));
    eq(w.document.getElementById("createStealth").checked, true,
      "应用模板后勾选被模板值覆盖（不会被 localStorage 回填盖掉）");
    eq(w.__jsErrors.length, 0, "模板伪装链路无 JS 异常");
    w.close();
  }

  console.log("[10] 伪装徽章只看 browser_stealth，与启动器无关");
  {
    const w = makeDom();
    const pydollStealth = w.kernelBadge({ browser_mode: "headless", browser_launcher: "pydoll",
                                          browser_stealth: true });
    const chromeStealth = w.kernelBadge({ browser_mode: "full", browser_launcher: "chrome",
                                          browser_stealth: true });
    const pydollOnly = w.kernelBadge({ browser_mode: "headless", browser_launcher: "pydoll",
                                       browser_stealth: false });
    const old = w.kernelBadge({ browser_mode: "headless" });
    ok(pydollStealth.indexOf("badge stealth") >= 0, "pydoll + 伪装 → 多一枚伪装徽章");
    ok(chromeStealth.indexOf("badge stealth") >= 0, "chrome 直接启动 + 伪装也挂伪装徽章");
    ok(pydollOnly.indexOf("badge stealth") < 0, "只开 pydoll 不加伪装徽章");
    ok(old.indexOf("badge stealth") < 0, "老实例（无字段）不加伪装徽章");
    ok(pydollStealth.indexOf("badge pydoll") >= 0, "pydoll 徽章仍在");
    w.close();
  }

  console.log(`\n${passed} passed, ${failed} failed`);
  if (failed) process.exitCode = 1;
})();