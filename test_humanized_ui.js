/**
 * 人性化护栏的真实 DOM 链路测试（jsdom）：危险确认、失败可见、即时校验。
 *
 * 与只查源码字符串不同，这里把面板脚本按真实顺序灌进 jsdom，真跑 ask() /
 * stop() / clearAudit() / load() / checkCreateName()，断言用户实际看到什么。
 *
 * 运行：node test_humanized_ui.js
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
      w.setInterval = () => 0;
      w.clearInterval = () => {};
    }
  });
  loadPanelScripts(dom.window);
  dom.window.__jsErrors = jsErrors;
  return dom.window;
}
function click(w, id) {
  w.document.getElementById(id).dispatchEvent(new w.MouseEvent("click", { bubbles: true }));
}
function key(w, name) {
  w.document.dispatchEvent(new w.KeyboardEvent("keydown", { key: name, bubbles: true }));
}
const tick = () => new Promise(r => setTimeout(r, 0));

(async () => {
  console.log("[1] 危险确认默认聚焦取消，Enter 不执行");
  {
    const w = makeDom();
    let resolved = "pending";
    w.ask("删目录？", { title: "删除", danger: true }).then(v => { resolved = v; });
    eq(w.document.activeElement.id, "askCancel", "danger 确认焦点在取消");
    key(w, "Enter");
    await tick();
    eq(resolved, "pending", "Enter 不能确认危险操作");
    click(w, "askCancel");
    await tick();
    eq(resolved, false, "点取消正常关闭");
    eq(w.__jsErrors.length, 0, "无 JS 异常");
    w.close();
  }

  console.log("[2] 普通确认仍是确定 + 回车");
  {
    const w = makeDom();
    let resolved = "pending";
    w.ask("继续？", { title: "普通" }).then(v => { resolved = v; });
    eq(w.document.activeElement.id, "askOk", "普通确认焦点在确定");
    key(w, "Enter");
    await tick();
    eq(resolved, true, "普通确认 Enter 生效");
    w.close();
  }

  console.log("[3] 单实例停止必须先确认，临时实例说清不可恢复");
  {
    const w = makeDom();
    const calls = [];
    w.api = async (url, opts) => { calls.push({ url, opts }); return {}; };
    w.load = async () => {};
    w.eval('instances = { sid1: { sid: "sid1", profile_mode: "ephemeral", host: "local" } };');
    const stops = () => calls.filter(c => c.url.indexOf("/instance/sid1/stop") >= 0);
    const p = w.stop("sid1");
    await tick();
    eq(stops().length, 0, "未确认前不发停止请求");
    ok(w.document.getElementById("askMask").classList.contains("open"), "确认框已打开");
    ok(w.document.getElementById("askBody").textContent.indexOf("无法恢复") >= 0,
       "临时实例明确提示不可恢复");
    click(w, "askOk");
    await p;
    eq(stops().length, 1, "确认后才真正停止");
    w.close();
  }

  console.log("[4] 清空审计有确认，失败时不静默");
  {
    const w = makeDom();
    const calls = [];
    const toasts = [];
    w.api = async (url, opts) => {
      calls.push({ url, opts });
      throw new Error("boom");
    };
    w.toast = (msg, type) => toasts.push({ msg, type });
    w.loadAudit = () => {};
    const deletes = () => calls.filter(c => c.url.indexOf("/api/audit") >= 0);
    const p = w.clearAudit();
    await tick();
    eq(deletes().length, 0, "未确认前不发删除请求");
    click(w, "askOk");
    await p;
    eq(deletes().length, 1, "确认后发删除请求");
    eq(deletes()[0].opts.method, "DELETE", "请求方法是 DELETE");
    ok(toasts.some(t => t.type === "error" && t.msg.indexOf("boom") >= 0),
       "失败时显示原因，不再静默");
    w.close();
  }

  console.log("[5] 主机错误 / 目录错误渲染成可见错误条");
  {
    const w = makeDom();
    w.api = async () => ({
      instances: {}, profiles: [],
      host_errors: [{ host: "h1", name: "主机A", error: "401 Unauthorized" }],
      profiles_error: "docker down",
    });
    w.renderMonitor = () => {};
    await w.load();
    const htmlOut = w.document.getElementById("instanceList").innerHTML;
    ok(htmlOut.indexOf("主机A") >= 0, "离线主机名字出现在列表里");
    ok(htmlOut.indexOf("401") >= 0, "失败原因出现");
    ok(htmlOut.indexOf("持久目录读取失败") >= 0, "profiles_error 也被显示");
    eq(w.__jsErrors.length, 0, "渲染无 JS 异常");
    w.close();
  }

  console.log("[6] 新建持久目录名即时校验");
  {
    const w = makeDom();
    w.eval('instances = {}; profiles = []; remoteProfiles = []; hosts = [];');
    w.openCreate();
    w.eval('$("createMode").value = "new"; onModeChange();');
    const input = w.document.getElementById("createName");
    input.value = "坏 名字!";
    w.checkCreateName();
    ok(w.document.getElementById("createNameHint").classList.contains("error"),
       "非法名有行内红字");
    eq(w.document.getElementById("btnConfirmCreate").disabled, true, "非法名禁用创建按钮");
    input.value = "shop-account";
    w.checkCreateName();
    ok(w.document.getElementById("createNameHint").classList.contains("ok"),
       "合法名显示可用");
    eq(w.document.getElementById("btnConfirmCreate").disabled, false, "合法名可创建");
    w.close();
  }

  console.log(`\n结果: ${passed} 通过, ${failed} 失败`);
  process.exit(failed ? 1 : 0);
})();
