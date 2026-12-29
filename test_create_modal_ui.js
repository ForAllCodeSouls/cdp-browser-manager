/**
 * 新建实例弹窗的布局与提交反馈测试（jsdom）。
 * 覆盖：
 *   - 高级项（启动器 / 启动层伪装 / 时区 / 主机默认 / 代理）收进 <details#createAdvanced>，
 *     默认收起；内核与目录相关行留在折叠区之外
 *   - 标题右侧状态摘要：默认「默认」，改过高级项后列出改动项，并随 change/input 实时刷新
 *   - 每次打开弹窗重新收起高级区
 *   - 提交期间「创建」按钮置灰并显示「启动中…」，结束后恢复
 * 运行：node test_create_modal_ui.js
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

function stubSideEffects(w) {
  w.__toasts = [];
  w.toast = (msg, type) => { w.__toasts.push([msg, type || ""]); };
  w.load = () => { w.__loaded = (w.__loaded || 0) + 1; };
  w.loadRemoteProfiles = () => {};
  w.setInterval = () => 0;  // confirmCreate 成功后会起 2.5s 轮询，测试里不需要
}

async function main() {
  // 1. 结构：高级项在 details 内且默认收起；主流程行在 details 外
  {
    const w = makeDom();
    stubSideEffects(w);
    const d = w.document;
    const det = d.getElementById("createAdvanced");
    ok(!!det && det.tagName === "DETAILS", "#createAdvanced 是 details 折叠区");
    ok(det && det.parentElement === d.querySelector("#createMask .panel"), "折叠区是弹窗面板的直接子元素");
    eq(det ? det.open : null, false, "折叠区默认收起");
    for (const id of ["createLauncher", "createStealth", "createTimezone", "hostPrefRow", "createProxy"]) {
      ok(!!det && det.contains(d.getElementById(id)), "#" + id + " 在折叠区内");
    }
    for (const id of ["createBrowser", "createMode", "createName", "btnConfirmCreate"]) {
      ok(!!d.getElementById(id) && (!det || !det.contains(d.getElementById(id))), "#" + id + " 不在折叠区内");
    }
    const actions = d.querySelector("#createMask .panel > .actions");
    ok(!!actions, "操作区是弹窗面板的直接子元素（用于吸底）");
    eq(actions && actions.parentElement && actions.parentElement.lastElementChild, actions, "操作区是面板最后一个子元素");
    eq(w.eval("typeof updateCreateAdvState"), "function", "updateCreateAdvState 已定义");
    w.close();
  }

  // 2. 打开弹窗：收起高级区、摘要显示默认
  {
    const w = makeDom();
    stubSideEffects(w);
    w.openCreate("temp");
    const d = w.document;
    ok(d.getElementById("createMask").classList.contains("open"), "弹窗打开");
    eq(d.getElementById("createAdvanced").open, false, "打开后高级区收起");
    eq(d.getElementById("createAdvState").textContent, "默认", "无改动时摘要显示默认");
    ok(!d.getElementById("createAdvState").classList.contains("on"), "默认态不高亮摘要");
    w.close();
  }

  // 3. 记忆的偏好会体现在摘要里（启动层伪装 + 时区）
  {
    const w = makeDom();
    stubSideEffects(w);
    w.eval(`
      localStorage.setItem(CDMP_CONST.STORAGE.launcherStealth, "1");
      localStorage.setItem(CDMP_CONST.STORAGE.createTimezone, "Asia/Tokyo");
    `);
    w.openCreate("temp");
    const txt = w.document.getElementById("createAdvState").textContent;
    eq(txt, "已设：启动层伪装 · Asia/Tokyo", "摘要列出已记忆的高级项");
    ok(w.document.getElementById("createAdvState").classList.contains("on"), "有改动时摘要高亮");
    w.close();
  }

  // 4. 高级项变化实时刷新摘要；全部恢复默认后回到「默认」
  {
    const w = makeDom();
    stubSideEffects(w);
    const d = w.document;
    w.openCreate("temp");
    const state = () => d.getElementById("createAdvState").textContent;
    const fire = (el, type) => el.dispatchEvent(new w.Event(type, { bubbles: true }));

    d.getElementById("createLauncher").value = "pydoll";
    fire(d.getElementById("createLauncher"), "change");
    ok(state().indexOf("pydoll") !== -1, "切到 pydoll 后摘要出现 pydoll：" + state());

    d.getElementById("createProxy").value = "http://1.2.3.4:8080";
    fire(d.getElementById("createProxy"), "input");
    ok(state().indexOf("代理") !== -1, "填写代理后摘要出现代理：" + state());

    d.getElementById("createTimezone").value = "Europe/Berlin";
    fire(d.getElementById("createTimezone"), "change");
    ok(state().indexOf("Europe/Berlin") !== -1, "选时区后摘要出现时区：" + state());

    d.getElementById("createStealth").checked = true;
    fire(d.getElementById("createStealth"), "change");
    ok(state().indexOf("启动层伪装") !== -1, "勾选伪装后摘要出现启动层伪装：" + state());

    d.getElementById("createLauncher").value = "chrome";
    d.getElementById("createProxy").value = "  ";
    d.getElementById("createTimezone").value = "";
    d.getElementById("createStealth").checked = false;
    fire(d.getElementById("createLauncher"), "change");
    eq(state(), "默认", "全部改回默认后摘要回到默认");
    w.close();
  }

  // 5. 再次打开会重新收起高级区
  {
    const w = makeDom();
    stubSideEffects(w);
    w.openCreate("temp");
    w.document.getElementById("createAdvanced").open = true;
    w.closeCreate();
    w.openCreate("temp");
    eq(w.document.getElementById("createAdvanced").open, false, "重新打开弹窗时高级区再次收起");
    w.close();
  }

  // 6. 提交期间按钮置灰 + 「启动中…」，结束后恢复
  {
    let release = null;
    const w = makeDom();
    stubSideEffects(w);
    w.api = (url, opts) => {
      if (String(url) === "/instance/new") {
        return new Promise((resolve) => { release = () => resolve({ sid: "sid-new" }); });
      }
      return Promise.resolve({});
    };
    w.openCreate("temp");
    const btn = w.document.getElementById("btnConfirmCreate");
    eq(btn.disabled, false, "提交前按钮可用");
    const p = w.confirmCreate();
    await new Promise(r => setTimeout(r, 0));
    eq(btn.disabled, true, "提交期间按钮置灰");
    eq(btn.textContent, "启动中…", "提交期间按钮文案为启动中…");
    ok(!!release, "已发出创建请求");
    if (release) release();
    await p;
    eq(btn.textContent, "创建", "结束后按钮文案恢复");
    eq(btn.disabled, false, "结束后按钮恢复可用");
    ok(!w.document.getElementById("createMask").classList.contains("open"), "成功后关闭弹窗");
    ok(w.__toasts.some(t => t[0].indexOf("正在创建实例") !== -1), "提示正在创建");
    ok(w.__toasts.some(t => t[0].indexOf("实例已创建") !== -1 && t[1] === "ok"), "成功后提示实例已创建");
    w.close();
  }

  console.log(`\n结果: ${passed} passed, ${failed} failed`);
  process.exit(failed ? 1 : 0);
}

main().catch((e) => { console.error(e); process.exit(1); });
