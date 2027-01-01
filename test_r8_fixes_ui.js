/** 第 8 轮体验回归：复制失败提示、内存单位自动换算。 */
const fs = require("fs");
const path = require("path");
const { JSDOM, VirtualConsole } = require("jsdom");
const { loadPanelScripts } = require("./test_support");
const read = (p) => fs.readFileSync(path.join(__dirname, p), "utf8");
const tools = read("app/static/js/05-tools.js");
const boot = read("app/static/js/06-boot.js");
let passed = 0, failed = 0;
function ok(cond, msg) {
  if (cond) { passed++; console.log("  ok  -", msg); }
  else { failed++; console.log("  FAIL-", msg); }
}

console.log("[第8轮] 源码约束");
ok((tools.match(/if \(!ok\) \{ toast\("复制失败，请手动选中复制", "error"\); return; \}/g) || []).length === 2,
  "copyTextValue 与 copyCdp 失败时均提示复制失败");
ok(/fmtMem\(m\.mem_used\) \+ '\/' \+ fmtMem\(m\.mem_limit\)/.test(boot) &&
   /typeof _resFmtBytes === "function"/.test(boot),
  "loadMetrics 使用 KB/MB/GB 自动换算");

(async () => {
  const html = read("app/templates/index.html");
  const dom = new JSDOM(html, {
    runScripts: "dangerously", url: "https://example.test/", virtualConsole: new VirtualConsole(),
    beforeParse(w) {
      w.setTimeout = (cb) => { w.__timers.push(cb); return w.__timers.length; };
      w.clearTimeout = () => {};
      w.setInterval = () => 0; w.clearInterval = () => {};
      w.__timers = [];
      w.fetch = () => new Promise(() => {});
      w.WebSocket = class { close() {} send() {} };
      w.document.execCommand = () => false;
    }
  });
  loadPanelScripts(dom.window);
  const w = dom.window;
  const toasts = [];
  w.toast = (msg, type) => toasts.push({ msg, type });
  Object.defineProperty(w.navigator, "clipboard", {
    configurable: true,
    value: { writeText: () => Promise.reject(new Error("denied")) }
  });

  await w.copyTextValue("hello", "测试文本");
  ok(toasts.length === 1 && toasts[0].type === "error" && toasts[0].msg.indexOf("复制失败") >= 0,
    "execCommand 返回 false 时不误报「已复制」");

  toasts.length = 0;
  w.document.execCommand = () => true;
  await w.copyTextValue("hello", "测试文本");
  ok(toasts.length === 1 && toasts[0].type === "ok" && toasts[0].msg.indexOf("已复制") >= 0,
    "execCommand 成功时正常提示已复制");

  toasts.length = 0;
  w.api = () => Promise.resolve({ metrics: [
    { sid: "abcdef123456", cpu_pct: 1.2, mem_used: 1048576, mem_limit: 2147483648, mem_pct: 0.05 }
  ] });
  await w.loadMetrics();
  const text = w.document.getElementById("resList").textContent;
  ok(text.indexOf("1.0 MB/2.00 GB") >= 0, "内存按 KB/MB/GB 自动换算：" + text.trim());

  // 第 10 轮残留收口
  toasts.length = 0;
  w.eval('instances = { "no-port": { sid: "no-port" } }; selectedSid = "no-port";');
  await w.copyCdp("domain");
  ok(toasts.some(t => t.type === "error" && t.msg.indexOf("暂无可用连接地址") >= 0),
    "无调试端口时不复制 /undefined 地址");

  w.api = () => Promise.resolve({ metrics: [
    { sid: null, cpu_pct: 0, mem_used: 0, mem_limit: 0, mem_pct: 0 },
    { sid: "abcdef123456", cpu_pct: 1.2, mem_used: 1048576, mem_limit: 2147483648, mem_pct: 0.05 }
  ] });
  await w.loadMetrics();
  ok(w.document.getElementById("resList").textContent.indexOf("abcdef12") >= 0,
    "sid 为 null 不影响其余监控卡片渲染");

  const themeInit = read("app/static/js/theme-init.js");
  ok(/e\.key === "uiTheme"\) apply\(e\.newValue \|\| "dark", false\);\s*else if \(!e\.key\) apply\(readTheme\(\), false\)/.test(themeInit),
    "localStorage.clear() 时主题回退默认且 uiTheme 事件仍用 newValue");

  console.log(`\n结果: ${passed} passed, ${failed} failed`);
  process.exit(failed ? 1 : 0);
})();
