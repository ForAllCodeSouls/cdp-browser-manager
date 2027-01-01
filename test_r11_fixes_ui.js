/** 第 11 轮产品化功能链路回归：搜索空值/错误、通知竞态、批量空结果、回放会话固定。 */
const fs = require("fs");
const path = require("path");
const { JSDOM, VirtualConsole } = require("jsdom");
const { loadPanelScripts } = require("./test_support");
const read = (p) => fs.readFileSync(path.join(__dirname, p), "utf8");
let passed = 0, failed = 0;
function ok(cond, msg) {
  if (cond) { passed++; console.log("  ok  -", msg); }
  else { failed++; console.log("  FAIL-", msg); }
}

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
    }
  });
  loadPanelScripts(dom.window);
  const w = dom.window;
  const toasts = [];
  w.toast = (msg, type) => toasts.push({ msg, type });
  w.sessionStorage.setItem("tabs_sidA", JSON.stringify([{ id: "tidA" }]));
  w.sessionStorage.setItem("tabs_remote-1", JSON.stringify([{ id: "tidR" }]));
  w.eval('instances = { r1: null, r2: { sid: "remote-1", host: "h1", host_name: "h1", status: "running" } };');

  console.log("[第11轮] 前端行为");
  const data1 = { q: "remote", tokens: ["remote"], groups: { instances: [null, { sid: "x" }] }, counts: {} };
  let thrown = false;
  try { w.mergeRemoteSearchInstances(data1); } catch (e) { thrown = true; }
  ok(!thrown && data1.truncated !== true && data1.counts.instances === 1,
    "mergeRemoteSearchInstances 跳过 null 条目且不误标 truncated");

  w.renderSearchResult({ q: "nothing", counts: {}, groups: {}, errors: ["审计读取失败"] });
  ok(w.document.getElementById("searchResults").innerHTML.includes("部分数据源读取失败"),
    "零命中时仍展示数据源失败提示");

  toasts.length = 0;
  w.document.getElementById("batchUrlInput").value = "https://example.com";
  w.api = () => Promise.resolve({ results: [] });
  await w.runBatchUrl();
  ok(toasts.some(t => t.msg.includes("未返回结果")), "批量打开空结果时提示未返回结果");

  // 回放期间切换实例：应中止且不把旧标签事件发往新实例
  toasts.length = 0;
  const calls = [];
  const rec = { id: "r1", events: [{ t: "click", x: 10, y: 10, delay: 0, nx: 0.1, ny: 0.1 }] };
  w.eval('selectedSid = "sidA";');
  w.api = (url, opt) => {
    calls.push(url);
    if (url === "/api/recordings") return Promise.resolve({ recordings: [rec] });
    if (calls.length === 2) w.eval('selectedSid = "sidB";'); // 首步执行中切换实例
    return Promise.resolve({ ok: true });
  };
  w.replayRecording("r1");
  await new Promise(r => setImmediate(r));
  await new Promise(r => setImmediate(r));
  ok(!calls.some(u => u.includes("/cmd")) && toasts.some(t => t.msg.includes("实例已切换")),
    "回放中切换实例立即中止，不向新实例发送事件");

  // 通知配置迟到响应：关闭后重开，旧响应不覆盖
  w.document.getElementById("notifyEnabled").checked = true;
  const resolvers = [];
  w.api = () => new Promise(res => resolvers.push(res));
  w.openNotifyCfg();
  w.closeNotifyCfg();
  w.openNotifyCfg();
  resolvers[1]({ enabled: false, url: "https://new.example", events: ["oom"] });
  resolvers[0]({ enabled: true, url: "https://old.example", events: [] });
  await new Promise(r => setImmediate(r));
  ok(w.document.getElementById("notifyUrl").value === "https://new.example" &&
     w.document.getElementById("notifyEnabled").checked === false,
    "通知配置重开后，迟到的旧响应不覆盖新状态");

  console.log(`\n结果: ${passed} passed, ${failed} failed`);
  if (failed) process.exitCode = 1;
})();
