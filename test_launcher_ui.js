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
async function submitNew(launcher, mode) {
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

  console.log(`\n${passed} passed, ${failed} failed`);
  if (failed) process.exitCode = 1;
})();
