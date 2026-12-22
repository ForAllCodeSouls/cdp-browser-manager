/**
 * 05-tools.js 回归（jsdom）。
 * 契约：
 *   - copySnippetCode：生成的代码首行是 "# pip install ..."（注释），
 *     必须能正常复制，不能被误判为"代码还没生成"；只有占位文本才提示未生成；
 *   - dropToMonitor：空 sid / 不存在的 sid 不得写入监控清单并同步，
 *     合法 sid 才调用 toggleMonitorSid。
 * 运行：node test_tools_ui.js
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
  vc.on("jsdomError", () => {});
  const dom = new JSDOM(html, {
    runScripts: "dangerously", url: "https://example.test/", virtualConsole: vc,
    beforeParse(w) {
      w.fetch = async () => ({ ok: true, json: async () => ({}) });
      w.WebSocket = class { constructor() {} close() {} send() {} };
      w.alert = () => {}; w.confirm = () => true;
    }
  });
  loadPanelScripts(dom.window);
  return dom.window;
}

(async () => {
  console.log("[复制连接代码] 生成代码可复制，占位才拦截");
  {
    const w = makeDom();
    w.eval(`
      window.__copied = [];
      window.__toasts = [];
      copyTextValue = async (text, label) => { window.__copied.push([text, label]); };
      toast = (msg, cls) => { window.__toasts.push(msg); };
      snippetLibKey = "pydoll";
      $("snippetWs").value = "ws://127.0.0.1:9222/devtools/browser/abc?key=k";
      renderSnippetCode();
    `);
    const code = w.document.getElementById("snippetCode").textContent;
    ok(code.startsWith("# pip install pydoll-python\n"), "生成代码首行是安装注释（以 # 开头）");
    await w.copySnippetCode();
    eq(w.__copied.length, 1, "生成代码被正常复制");
    eq(w.__copied[0][0], code, "复制内容与生成代码一致");
    eq(w.__toasts.length, 0, "无误报「代码还没生成」");
    w.close();
  }
  {
    const w = makeDom();
    w.eval(`
      window.__copied = [];
      window.__toasts = [];
      copyTextValue = async (text, label) => { window.__copied.push([text, label]); };
      toast = (msg, cls) => { window.__toasts.push(msg); };
      $("snippetWs").value = "读取中…";
      renderSnippetCode();
    `);
    await w.copySnippetCode();
    eq(w.__copied.length, 0, "占位文本不复制");
    ok(w.__toasts.some(m => m.includes("代码还没生成")), "占位文本提示代码还没生成");
    w.close();
  }

  console.log("[拖入监控] 无效 sid 不污染监控清单");
  {
    const w = makeDom();
    w.eval(`
      window.__toggled = [];
      instances = { "sid-1": { sid: "sid-1", status: "running" } };
      monitorSids = [];
      toggleMonitorSid = (sid, forceOn) => { window.__toggled.push([sid, forceOn]); };
      dragSid = "";
    `);
    const ev = (sid) => ({ preventDefault() {}, currentTarget: null, dataTransfer: { getData: () => sid } });
    w.dropToMonitor(ev(""));
    w.dropToMonitor(ev("nonexistent-sid"));
    eq(w.__toggled.length, 0, "空 sid / 不存在的 sid 不触发勾选");
    w.dropToMonitor(ev("sid-1"));
    eq(w.__toggled.length, 1, "合法 sid 触发勾选");
    eq(w.__toggled[0][0], "sid-1", "传入正确的 sid");
    eq(w.__toggled[0][1], true, "forceOn 为 true");
    w.close();
  }

  console.log(`\n结果: ${passed} 通过, ${failed} 失败`);
  process.exit(failed ? 1 : 0);
})().catch(e => { console.error(e); process.exit(1); });
