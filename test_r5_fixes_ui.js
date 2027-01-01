/** 第 5 轮回归：审计锚点未知态、试运行纯文本、日文译文与 mint 主题对比度。 */
const fs = require("fs");
const path = require("path");
const { JSDOM, VirtualConsole } = require("jsdom");
const { loadPanelScripts } = require("./test_support");

const html = fs.readFileSync(path.join(__dirname, "app", "templates", "index.html"), "utf8");
const read = (p) => fs.readFileSync(path.join(__dirname, p), "utf8");
const sec = read("app/static/js/11-security.js");
const i18n = read("app/static/js/01-i18n.js");
const css = read("app/static/panel.css");
let passed = 0, failed = 0;
function ok(cond, msg) {
  if (cond) { passed++; console.log("  ok  -", msg); }
  else { failed++; console.log("  FAIL-", msg); }
}

console.log("[第5轮] 源码约束");
ok(!/命中规则：" \+ esc\(desc\)/.test(sec), "试运行描述用 textContent 不二次转义");
ok(!/双眼/.test(i18n) && /デュアルエンジン/.test(i18n), "日文双内核译文已修正");
ok(/html\[data-theme="light"\] \.side-empty\.host-error,\s*\n\s*html\[data-theme="mint"\] \.side-empty\.host-error/.test(css),
  "mint 浅底主题复用高对比错误色");

console.log("[第5轮] 行为验证");
{
  const dom = new JSDOM(html, {
    runScripts: "dangerously", url: "https://example.test/", virtualConsole: new VirtualConsole(),
    beforeParse(w) {
      w.setTimeout = () => 0; w.clearTimeout = () => {};
      w.setInterval = () => 0; w.clearInterval = () => {};
      w.fetch = async () => ({ ok: true, status: 200, json: async () => ({}) });
      w.WebSocket = class { close() {} send() {} };
    }
  });
  loadPanelScripts(dom.window);
  const w = dom.window;
  w.renderAuditVerify({ count: 3, algo: "sha256" });
  ok(w.document.getElementById("auditChainBody").textContent.includes("校验结果未知"),
    "响应缺 anchor_ok 时显示未知而非锚点一致");
  w.renderAuditVerify({ count: 3, anchor_ok: true });
  ok(w.document.getElementById("auditChainBody").textContent.includes("锚点一致"),
    "anchor_ok=true 时显示锚点一致");
  console.log(`\n结果: ${passed} passed, ${failed} failed`);
  process.exit(failed ? 1 : 0);
}
