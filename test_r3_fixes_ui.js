/**
 * 第 3 轮修复回归：Toast 播报优先级、密钥输入组合态、拓扑数值格式化、解锁按钮可见性。
 * 运行：node test_r3_fixes_ui.js
 */
const fs = require("fs");
const path = require("path");
const { JSDOM, VirtualConsole } = require("jsdom");
const { loadPanelScripts } = require("./test_support");

const html = fs.readFileSync(path.join(__dirname, "app", "templates", "index.html"), "utf8");
const read = (p) => fs.readFileSync(path.join(__dirname, p), "utf8");
const shared = read("app/static/js/00-shared.js");
const access = read("app/static/js/10-access.js");
const security = read("app/static/js/11-security.js");

let passed = 0, failed = 0;
function ok(cond, msg) {
  if (cond) { passed++; console.log("  ok  -", msg); }
  else { failed++; console.log("  FAIL-", msg); }
}

console.log("[第3轮] 源码约束");
ok(/aria-live", \(t === "error" \|\| t === "warn"\) \? "assertive" : "polite"/.test(shared), "Toast 按类型设置播报优先级");
ok(/!event\.isComposing/.test(html) && /btnSaveKey.*disabled/.test(html), "密钥回车跳过输入法组合态与禁用态");
ok(/function fmt\(v, unit\)/.test(access) && /Number\.isFinite\(n\)/.test(access), "拓扑数值校验有限性");
ok(/\(r\.locked \? '<button class="btn-mini" onclick="unlockClient/.test(security), "仅锁定行渲染解锁按钮");

console.log("[第3轮] 行为验证");
{
  const vc = new VirtualConsole();
  const dom = new JSDOM(html, {
    runScripts: "dangerously", url: "https://example.test/", virtualConsole: vc,
    beforeParse(w) {
      w.setTimeout = () => 0; w.clearTimeout = () => {};
      w.setInterval = () => 0; w.clearInterval = () => {};
      w.fetch = async () => ({ ok: true, status: 200, json: async () => ({}) });
      w.WebSocket = class { close() {} send() {} };
    }
  });
  loadPanelScripts(dom.window);
  const w = dom.window;
  w.toast("出错了", "error");
  ok(w.document.getElementById("toast").getAttribute("aria-live") === "assertive",
    "页面 error Toast 使用 assertive 立即播报");
  w.toast("已保存", "ok");
  ok(w.document.getElementById("toast").getAttribute("aria-live") === "polite",
    "页面 ok Toast 回落 polite");
  w.CDMP_SHARED.toast("共享错误", "error");
  ok(w.document.getElementById("cdmpSharedToast").getAttribute("aria-live") === "assertive",
    "共享 Toast 同样按类型播报");
  w.renderLockouts({ rows: [
    { host: "1.2.3.4", locked: false, fails: 2 },
    { host: "5.6.7.8", locked: true, fails: 5, retry_after: 30 }
  ] });
  const unlockBtns = w.document.querySelectorAll("#lockoutBody button");
  ok(unlockBtns.length === 1, "观察中行无解锁按钮，仅锁定行有 1 个");
  ok(unlockBtns[0] && unlockBtns[0].getAttribute("onclick").includes("5.6.7.8"),
    "解锁按钮对应已锁定客户端");
  console.log(`\n结果: ${passed} passed, ${failed} failed`);
  process.exit(failed ? 1 : 0);
}
