/** 第 13 轮抓包前端回归：数值安全与请求序号守卫。 */
const fs = require("fs");
const path = require("path");
const { JSDOM, VirtualConsole } = require("jsdom");
const read = (p) => fs.readFileSync(path.join(__dirname, p), "utf8");
let passed = 0, failed = 0;
function ok(cond, msg) {
  if (cond) { passed++; console.log("  ok  -", msg); }
  else { failed++; console.log("  FAIL-", msg); }
}

const html = read("app/templates/sniff.html");
const vc = new VirtualConsole();
vc.on("jsdomError", () => {});
const resolvers = [];
const dom = new JSDOM(html, {
  runScripts: "outside-only", url: "https://example.test/", virtualConsole: vc,
  beforeParse(w) {
    w.WebSocket = class { close() {} send() {} };
    w.fetch = (url) => new Promise(res => resolvers.push({ url: String(url), res }));
    w.URL.createObjectURL = () => "blob:test";
    w.URL.revokeObjectURL = () => {};
  }
});
const w = dom.window;
w.eval(read("app/static/js/00-shared.js"));
const sniffJs = read("app/static/js/07-sniff.js");
w.eval(sniffJs.replace(/\}\)\(\);\s*$/,
  "window.__sniffTest = { sniffNum, sniffSeqAttr, renderForensics, loadAnalyze }; })();"));
const T = w.__sniffTest;
const reply = (payload) => ({ ok: true, status: 200, json: async () => payload });

(async () => {
  // 页面初始化会请求 status/tags，先释放并清空队列，保证后续索引稳定
  const reply0 = { ok: true, status: 200, json: async () => ({}) };
  for (const r of resolvers) r.res(reply0);
  resolvers.length = 0;
  console.log("[第13轮] 前端行为");
  ok(T.sniffNum("<img src=x onerror=1>", 7) === 7 && T.sniffNum("42") === 42,
    "sniffNum 对恶意/非法数值回落且接受合法数字");
  ok(T.sniffSeqAttr("data-an-seq", "<img onerror=1>") === "" &&
     T.sniffSeqAttr("data-an-seq", 12) === ' data-an-seq="12"',
    "sniffSeqAttr 仅输出有限数值属性");

  const forensics = w.document.getElementById("forensicsList");
  const first = T.renderForensics();
  const second = T.renderForensics();
  resolvers[1].res(reply({ packs: [{ id: "new", title: "新结果", counts: { requests: 2 }, bytes: 10 }] }));
  await second;
  resolvers[0].res(reply({ packs: [{ id: "old", title: "旧结果", counts: { requests: 1 }, bytes: 1 }] }));
  await first;
  ok(forensics.innerHTML.includes("新结果") && !forensics.innerHTML.includes("旧结果"),
    "renderForensics 丢弃迟到的旧响应");

  const box = w.document.getElementById("analyzeBody");
  const a1 = T.loadAnalyze();
  const a2 = T.loadAnalyze();
  // a1 占用索引 2/3，a2 占用索引 4/5；先完成较新的 a2
  resolvers[4].res(reply({ groups: [], total: 0 }));
  resolvers[5].res(reply({ rows: [], total: 0, threshold_ms: 500 }));
  await a2;
  resolvers[2].res(reply({ groups: [], total: 0 }));
  resolvers[3].res(reply({ rows: [], total: 0, threshold_ms: 1 }));
  await a1;
  ok(box.innerHTML.includes("阈值 500 ms"), "loadAnalyze 丢弃旧响应并保留最新阈值");

  console.log(`\n结果: ${passed} passed, ${failed} failed`);
  process.exit(failed ? 1 : 0);
})();
