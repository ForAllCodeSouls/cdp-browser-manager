/**
 * API 密钥弹窗与空状态主操作的交互测试（jsdom）。
 * 覆盖：
 *   - 空输入：就地提示，不关闭弹窗、不发请求、不写本地存储
 *   - 错误密钥：请求 /api/hosts 带 X-API-Key，needs_key=true → 就地提示、不关闭、不覆盖旧密钥
 *   - 正确密钥：needs_key=false → 保存到 localStorage、关闭弹窗、Toast 成功、刷新数据
 *   - 429：提示尝试次数过多；网络异常：提示网络失败
 *   - 输入框回车 = 点保存并连接
 *   - 空状态有「新建临时实例」主按钮，点击打开新建弹窗
 * 运行：node test_key_dialog_ui.js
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

function makeDom(fetchImpl) {
  const vc = new VirtualConsole();
  vc.on("jsdomError", () => {});
  const dom = new JSDOM(html, {
    runScripts: "dangerously", url: "https://example.test/", virtualConsole: vc,
    beforeParse(w) {
      w.fetch = fetchImpl || (async () => ({ ok: true, status: 200, json: async () => ({}) }));
      w.WebSocket = class { constructor() {} close() {} send() {} };
      if (w.AbortSignal && !w.AbortSignal.timeout) {
        w.AbortSignal.timeout = () => { try { return new w.AbortController().signal; } catch (e) { return undefined; } };
      }
    }
  });
  loadPanelScripts(dom.window);
  return dom.window;
}

function jsonRes(body, status) {
  return { ok: (status || 200) < 400, status: status || 200, json: async () => body };
}

function stubSideEffects(w) {
  w.__toasts = [];
  w.toast = (msg, type) => { w.__toasts.push([msg, type || ""]); };
  w.initHosts = async () => {};
  w.load = () => { w.__loaded = (w.__loaded || 0) + 1; };
  w.loadRemoteProfiles = () => {};
  w.refreshTicket = () => { w.__ticket = (w.__ticket || 0) + 1; };
  w.connectStateWs = () => { w.__ws = (w.__ws || 0) + 1; };
}

async function main() {
  // 1. 空输入不发请求、不关闭弹窗、就地报错
  {
    let calls = 0;
    const w = makeDom(async () => { calls++; return jsonRes({}); });
    stubSideEffects(w);
    calls = 0;  // 忽略页面加载阶段自身发的请求，只统计 saveKey 触发的
    w.eval('apiKey = ""; openKey();');
    w.document.getElementById("keyInput").value = "   ";
    await w.saveKey();
    ok(w.document.getElementById("keyMask").classList.contains("open"), "空输入不关闭弹窗");
    const err = w.document.getElementById("keyError");
    ok(err.style.display !== "none" && err.textContent.indexOf("请输入访问密钥") !== -1, "空输入就地提示：" + err.textContent);
    eq(calls, 0, "空输入不发请求");
    eq(w.localStorage.getItem("cdpManagerApiKey"), null, "空输入不写本地存储");
    w.close();
  }

  // 2. 错误密钥：请求带 X-API-Key、就地报错、不覆盖旧密钥、不关闭
  {
    const seen = [];
    const w = makeDom(async (url, opts) => {
      seen.push({ url: String(url), key: opts && opts.headers && opts.headers["X-API-Key"] });
      return jsonRes({ auth_required: true, needs_key: true, hosts: [] });
    });
    stubSideEffects(w);
    seen.length = 0;  // 忽略页面加载阶段自身发的请求
    w.eval('apiKey = "old-key"; localStorage.setItem("cdpManagerApiKey", "old-key"); openKey();');
    w.document.getElementById("keyInput").value = "wrong-key";
    await w.saveKey();
    // 页面加载阶段还会发别的请求（如 /api/vnc-refresh），只统计带本次输入密钥的
    const mine = seen.filter(x => x.key === "wrong-key");
    eq(mine.length, 1, "只发一次验证请求");
    eq(mine[0].url, "/api/hosts", "校验用免鉴权 /api/hosts");
    eq(mine[0].key, "wrong-key", "请求头带输入的密钥");
    ok(w.document.getElementById("keyMask").classList.contains("open"), "错误密钥不关闭弹窗");
    const err = w.document.getElementById("keyError");
    ok(err.style.display !== "none" && err.textContent.indexOf("密钥不正确") !== -1, "错误密钥就地提示：" + err.textContent);
    eq(w.eval("apiKey"), "old-key", "错误密钥不覆盖内存里的旧密钥");
    eq(w.localStorage.getItem("cdpManagerApiKey"), "old-key", "错误密钥不覆盖本地存储");
    eq(w.document.getElementById("btnSaveKey").disabled, false, "失败后按钮恢复可用");
    w.close();
  }

  // 3. 正确密钥：保存、关闭、Toast、重连数据
  {
    const w = makeDom(async (url) => {
      if (String(url) === "/api/hosts") return jsonRes({ auth_required: true, needs_key: false, hosts: [] });
      return jsonRes({});
    });
    stubSideEffects(w);
    w.eval('apiKey = ""; openKey();');
    w.document.getElementById("keyInput").value = "  good-key  ";
    await w.saveKey();
    ok(!w.document.getElementById("keyMask").classList.contains("open"), "正确密钥关闭弹窗");
    eq(w.eval("apiKey"), "good-key", "去空格后保存到内存");
    eq(w.localStorage.getItem("cdpManagerApiKey"), "good-key", "保存到 localStorage");
    eq(w.__toasts.length, 1, "弹一次成功 Toast");
    ok(w.__toasts[0][0].indexOf("密钥已保存") !== -1 && w.__toasts[0][1] === "ok", "成功 Toast 文案与类型：" + w.__toasts[0].join("/"));
    eq(w.document.getElementById("keyError").style.display, "none", "成功后错误提示隐藏");
    ok(w.__loaded >= 1 && w.__ticket >= 1 && w.__ws >= 1, "成功后触发重新拉数据 / 换票 / 重连");
    w.close();
  }

  // 4. 429 与网络异常
  {
    const w = makeDom(async () => jsonRes({ detail: "locked" }, 429));
    stubSideEffects(w);
    w.eval('apiKey = ""; openKey();');
    w.document.getElementById("keyInput").value = "k";
    await w.saveKey();
    ok(w.document.getElementById("keyError").textContent.indexOf("尝试次数过多") !== -1, "429 提示尝试次数过多");
    ok(w.document.getElementById("keyMask").classList.contains("open"), "429 不关闭弹窗");
    w.close();
  }
  {
    const w = makeDom(async () => { throw new TypeError("Failed to fetch"); });
    stubSideEffects(w);
    w.eval('apiKey = ""; openKey();');
    w.document.getElementById("keyInput").value = "k";
    await w.saveKey();
    ok(w.document.getElementById("keyError").textContent.indexOf("无法连接服务") !== -1, "网络异常提示连接失败");
    eq(w.localStorage.getItem("cdpManagerApiKey"), null, "网络异常不写本地存储");
    w.close();
  }

  // 5. 输入框回车提交
  {
    const w = makeDom(async () => jsonRes({ needs_key: false, hosts: [] }));
    stubSideEffects(w);
    w.eval('apiKey = ""; openKey();');
    let called = 0;
    const orig = w.saveKey;
    w.saveKey = function () { called++; };
    const ev = new w.KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true });
    w.document.getElementById("keyInput").dispatchEvent(ev);
    eq(called, 1, "输入框按回车触发保存");
    ok(ev.defaultPrevented, "回车阻止默认行为");
    w.saveKey = orig;
    w.close();
  }

  // 6. 空状态主按钮存在且可打开新建弹窗
  {
    const w = makeDom();
    stubSideEffects(w);
    const btn = w.document.querySelector("#viewerEmpty .empty-cta");
    ok(!!btn, "空状态存在主操作按钮");
    ok(btn && btn.textContent.indexOf("新建临时实例") !== -1, "按钮文案为新建临时实例");
    if (btn) {
      btn.click();
      ok(w.document.getElementById("createMask").classList.contains("open"), "点击空状态按钮打开新建弹窗");
      eq(w.document.getElementById("createTitle").textContent, "新建临时实例", "新建弹窗标题为临时实例");
    }
    w.close();
  }

  console.log(`\n结果: ${passed} passed, ${failed} failed`);
  process.exit(failed ? 1 : 0);
}

main().catch((e) => { console.error(e); process.exit(1); });
