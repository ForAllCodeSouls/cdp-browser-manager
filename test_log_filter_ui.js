/**
 * 运行日志抽屉过滤（jsdom + CSS 规则检查）。
 * 覆盖：
 *   - 原始日志整份保留在 logsRawText；按关键字客户端逐行筛选（不区分大小写）
 *   - 命中行数/总行数写入 logInfo，无匹配给出明确提示，× 按钮显隐随过滤状态
 *   - 10 秒自动刷新（loadLogs）只替换原始日志并重放过滤，不冲掉用户输入的关键字
 *   - 过滤中「复制」复制的是当前筛出的行；清空过滤恢复全部日志
 *   - 读取失败仍显示错误文案
 * 运行：node test_log_filter_ui.js
 */
const fs = require("fs");
const path = require("path");
const { JSDOM, VirtualConsole } = require("jsdom");
const { loadPanelScripts } = require("./test_support");

const html = fs.readFileSync(path.join(__dirname, "app", "templates", "index.html"), "utf8");
const css = fs.readFileSync(path.join(__dirname, "app", "static", "panel.css"), "utf8");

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
      w.setInterval = () => 0; w.clearInterval = () => {};
    }
  });
  loadPanelScripts(dom.window);
  dom.window.__jsErrors = jsErrors;
  return dom.window;
}

const RAW1 = "2026-12-30 01:00:00 INFO 启动 manager\n2026-12-30 01:00:01 ERROR 连接超时\n2026-12-30 01:00:02 WARN 重试中\n2026-12-30 01:00:03 error 第二次失败";

(async () => {
  console.log("[日志过滤] DOM 结构");
  {
    const w = makeDom();
    const d = w.document;
    const inp = d.getElementById("logFilter");
    ok(!!inp, "#logFilter 输入框存在");
    ok(!!d.getElementById("logFilterClear"), "#logFilterClear 清除按钮存在");
    eq(d.getElementById("logFilterClear").hidden, true, "清除按钮默认隐藏");
    ok((inp.getAttribute("oninput") || "").indexOf("setLogFilter") >= 0, "输入即触发 setLogFilter");
    w.close();
  }

  console.log("[日志过滤] 加载 → 过滤 → 刷新保留过滤 → 无匹配 → 清空");
  {
    const w = makeDom();
    const d = w.document;
    w.eval(`logsOpen = true;
      api = async function(){ return { source: "manager", logs: __raw }; };`);
    w.eval("__raw = " + JSON.stringify(RAW1));
    await w.eval("loadLogs(true)");
    const body = () => d.getElementById("logBody").textContent;
    const info = () => d.getElementById("logInfo").textContent;
    ok(body().indexOf("INFO 启动 manager") >= 0 && body().split("\n").length === 4, "未过滤时显示全部 4 行");
    ok(info().indexOf("来源: manager") >= 0 && info().indexOf("每 10 秒自动刷新") >= 0, "logInfo 显示来源与自动刷新");
    ok(info().indexOf("匹配") < 0, "未过滤时不显示匹配数");

    w.eval("setLogFilter('ERROR')");
    eq(body().split("\n").length, 2, "过滤 ERROR（大写）命中 2 行");
    ok(body().indexOf("INFO 启动 manager") < 0, "未命中行被隐藏");
    ok(info().indexOf("匹配 2/4 行") >= 0, "logInfo 显示 匹配 2/4 行");
    eq(d.getElementById("logFilterClear").hidden, false, "有过滤词时显示清除按钮");

    w.eval("setLogFilter('error')");
    eq(body().split("\n").length, 2, "过滤不区分大小写（小写 error 同样命中 2 行）");

    // 自动刷新：新日志到达，过滤词仍在 → 继续按 error 筛
    w.eval("__raw = " + JSON.stringify(RAW1 + "\n2026-12-30 01:00:10 ERROR 第三次失败"));
    await w.eval("loadLogs(true)");
    eq(w.eval("logFilterText"), "error", "刷新后过滤词未被冲掉");
    eq(body().split("\n").length, 3, "刷新后仍按 error 过滤（3 行）");
    ok(info().indexOf("匹配 3/5 行") >= 0, "刷新后匹配数更新为 3/5");

    w.eval("setLogFilter('zzz-不存在')");
    ok(body().indexOf("没有匹配「zzz-不存在」的日志行") === 0, "无匹配时给出明确提示");
    ok(info().indexOf("匹配 0/5 行") >= 0, "无匹配时匹配数为 0/5");

    w.eval("setLogFilter('')");
    eq(body().split("\n").length, 5, "清空过滤后恢复全部 5 行");
    ok(info().indexOf("匹配") < 0, "清空后不再显示匹配数");
    eq(d.getElementById("logFilterClear").hidden, true, "清空后清除按钮隐藏");
    eq(w.__jsErrors.length, 0, "全程无 JS 异常");
    w.close();
  }

  console.log("[日志过滤] 复制：过滤中复制筛出的行，未过滤复制全部");
  {
    const w = makeDom();
    const d = w.document;
    w.eval(`logsOpen = true; __copied = "";
      api = async function(){ return { source: "manager", logs: __raw }; };
      writeClipboard = async function(t){ __copied = t; };`);
    w.eval("__raw = " + JSON.stringify(RAW1));
    await w.eval("loadLogs(true)");
    w.eval("setLogFilter('ERROR')");
    await w.eval("copyLogs()");
    const copied = w.eval("__copied");
    eq(copied.split("\n").length, 2, "过滤中复制只包含 2 行命中日志");
    ok(copied.indexOf("INFO 启动 manager") < 0, "复制内容不含未命中行");
    w.eval("setLogFilter('')");
    await w.eval("copyLogs()");
    eq(w.eval("__copied").split("\n").length, 4, "清空过滤后复制全部 4 行");
    w.close();
  }

  console.log("[日志过滤] 无日志与读取失败");
  {
    const w = makeDom();
    const d = w.document;
    w.eval(`logsOpen = true;
      api = async function(){ return { source: "manager", logs: "" }; };`);
    await w.eval("loadLogs(true)");
    eq(d.getElementById("logBody").textContent, "(无日志输出)", "空日志显示占位文案");

    w.eval("api = async function(){ throw new Error('boom'); };");
    await w.eval("loadLogs(true)");
    ok(d.getElementById("logBody").textContent.indexOf("读取日志失败: boom") === 0, "读取失败显示错误文案");
    w.close();
  }

  console.log("[日志过滤] CSS 规则");
  {
    ok(/\.log-filter\s*\{[^}]*display:\s*flex/.test(css), ".log-filter 横向布局");
    ok(/\.log-filter input\s*\{[^}]*min-width:\s*0/.test(css), "输入框可收缩不撑破抽屉");
    ok(/\.log-filter button\[hidden\]\s*\{\s*display:\s*none/.test(css), "hidden 时清除按钮不可见");
    const m = css.match(/@media \(max-width: 640px\)\s*\{([\s\S]*?)\n        \}/);
    const mobile = m ? m[1] : "";
    ok(/\.log-drawer\.open\s*\{[^}]*width:\s*100%[^}]*height:\s*min\(260px,\s*34vh\)/.test(mobile),
      "手机端日志抽屉占满宽并限高，避免过窄导致按钮竖排");
  }

  console.log(`\n结果: ${passed} passed, ${failed} failed`);
  process.exit(failed ? 1 : 0);
})().catch((e) => { console.error("FATAL", e); process.exit(1); });
