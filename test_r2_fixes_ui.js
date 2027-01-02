/**
 * 第 2 轮修复回归：抓包 WS 空消息、片段/模板错误捕获、健康面板编辑时轮询不丢输入。
 * 运行：node test_r2_fixes_ui.js
 */
const fs = require("fs");
const path = require("path");
const { JSDOM } = require("jsdom");

let passed = 0, failed = 0;
function ok(cond, msg) {
  if (cond) { passed++; console.log("  ok  -", msg); }
  else { failed++; console.log("  FAIL-", msg); }
}
const root = (p) => fs.readFileSync(path.join(__dirname, p), "utf8");
const sniff = root("app/static/js/07-sniff.js");
const boot = root("app/static/js/06-boot.js");
const res = root("app/static/js/08-resilience.js");

console.log("[第2轮] 源码约束与语法");
ok(/if \(m === null \|\| typeof m !== "object"\) return;/.test(sniff), "抓包 WS 消息先判空再读 type");
const useSnippetBody = boot.slice(boot.indexOf("function useSnippet"), boot.indexOf("async function deleteSnippet"));
ok(/\.catch\(e => toast\("加载片段失败: "/.test(useSnippetBody), "useSnippet 有错误捕获");
ok((boot.match(/\.catch\(e => toast\("应用模板失败: "/g) || []).length === 1, "applyTpl 有错误捕获");
let syntaxBootOk = true;
try { new Function(boot); } catch (e) { syntaxBootOk = false; console.log("  boot syntax:", e.message); }
ok(syntaxBootOk, "06-boot.js 语法完整（无多余闭合括号）");

console.log("[第2轮] 健康面板轮询保留正在编辑的输入");
{
  // 面板打开态外壳：loadResilience 只在面板打开时回写（关闭后丢弃迟到响应）
  const dom = new JSDOM('<div id="resilienceMask" class="mask open"><div id="resilienceBody"></div></div>',
    { url: "https://example.test/", runScripts: "outside-only" });
  const w = dom.window;
  w.api = async () => ({
    memory: {}, disk: {}, health: { counts: {}, instances: [] },
    config: { mem_warn_pct: 80, mem_drain_pct: 92, mem_reject_pct: 97,
      idle_ttl_sec: 0, disk_max_mb: 512, batch_concurrency: 4 },
    last_check: 0, last_action: "无需处理"
  });
  w.esc = (s) => String(s == null ? "" : s);
  w.toast = () => {};
  w.eval(res);
  (async () => {
    await w.loadResilience(true);
    const input = w.document.getElementById("rsWarn");
    input.focus();
    input.value = "88";
    await w.loadResilience(true);
    const after = w.document.getElementById("rsWarn");
    ok(after.value === "88", "轮询重绘后保留用户输入的 88");
    ok(w.document.activeElement === after, "轮询重绘后焦点仍在 rsWarn");
    console.log(`\n结果: ${passed} passed, ${failed} failed`);
    process.exit(failed ? 1 : 0);
  })();
}
