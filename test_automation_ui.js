/**
 * 第十轮：自动化与脚本扩展前端回归（node test_automation_ui.js）。
 * 覆盖：事件触发器、组合动作模板、执行历史、批量执行文件载入、片段库导入导出、
 *       录制脚本编辑、定时任务 cron 展示与立即执行。
 */
const fs = require("fs");
const path = require("path");
const { JSDOM, VirtualConsole } = require("jsdom");
const { loadPanelScripts } = require("./test_support");

const html = fs.readFileSync(path.join(__dirname, "app/templates/index.html"), "utf8");
let pass = 0, fail = 0;
function ok(cond, msg) { if (cond) { pass++; console.log("  ok  -", msg); } else { fail++; console.log("  FAIL-", msg); } }
const sleep = ms => new Promise(r => setTimeout(r, ms));

const TRIGGERS = {
  triggers: [
    { id: "tr1", name: "退出即停", event: "instance.exited", action: "stop", enabled: true, cooldown_sec: 30,
      fire_count: 3, last_status: "ok", last_error: "", cooldown_left: 0, sid: "", tid: "", match_sid: "", match_keyword: "" },
    { id: "tr2", name: "任务失败告警", event: "schedule.fail", action: "webhook", enabled: true, cooldown_sec: 60,
      fire_count: 1, last_status: "error", last_error: "webhook 返回 HTTP 500", cooldown_left: 12,
      url: "https://hook.example/x", match_keyword: "夜间", sid: "", tid: "", match_sid: "", expression: "" },
  ],
  events: [
    { key: "instance.exited", label: "实例意外退出", desc: "d1" },
    { key: "schedule.ok", label: "定时任务成功", desc: "d2" },
    { key: "schedule.fail", label: "定时任务失败", desc: "d3" },
  ],
  actions: ["eval", "stop", "webhook"],
};
const ACT_TPL = {
  templates: [{ id: "a1", name: "打开首页", steps: [{ type: "navigate", url: "https://example.com" }, { type: "wait", ms: 500 }] }],
  step_types: ["eval", "navigate", "wait"], max_steps: 20,
};
const HISTORY = {
  rows: [
    { id: "h1", ts: 1700000000, kind: "batch", name: "批量注入", status: "ok", ok: 3, fail: 0, duration_ms: 120, detail: "3 个实例", error: "" },
    { id: "h2", ts: 1700000100, kind: "trigger", name: "退出即停", status: "error", ok: 0, fail: 1, duration_ms: 5, detail: "instance.exited → stop", error: "eval 失败" },
  ],
  total: 2, kinds: ["batch", "schedule", "action", "trigger"],
};
const RECORDING = {
  recordings: [{
    id: "r1", name: "登录流程",
    events: [
      { t: "click", x: 10, y: 20, vw: 1000, vh: 800, nx: 0.01, ny: 0.025, delay: 200 },
      { t: "key", key: "a", delay: 50 },
    ],
  }],
};
const SNIPPETS = { snippets: [{ id: "n1", name: "清缓存", group: "运维", code: "sessionStorage.clear()" }] };
const SCHEDULES = {
  schedules: [
    { id: "s1", name: "夜间巡检", action: "stop", interval_sec: 3600, cron: "0 2 * * *", enabled: true,
      last_run: 1700000000, next_run: 1700086400, last_status: "fail" },
    { id: "s2", name: "循环等待", action: "stop", interval_sec: 60, enabled: false, last_run: 0, next_run: 0 },
  ],
};

(async function run() {
  const vc = new VirtualConsole();
  const errs = [];
  vc.on("jsdomError", e => errs.push(e.message));
  const calls = [];
  let anchorClicks = 0;
  let historyHits = 0;

  const dom = new JSDOM(html, {
    runScripts: "dangerously", url: "https://example.test/", virtualConsole: vc,
    beforeParse(w) {
      w.fetch = async (url, opts) => {
        const u = String(url);
        const method = (opts && opts.method) || "GET";
        calls.push({ url: u, method, opts: opts || {} });
        let body = {};
        if (u.indexOf("/api/triggers") >= 0) {
          if (u.indexOf("/test") >= 0) body = { ok: true, error: "" };
          else if (method === "POST") body = { ok: true, item: { id: "tr-new" } };
          else if (method === "DELETE") body = { ok: true, removed: true };
          else body = TRIGGERS;
        } else if (u.indexOf("/api/action-templates/run") >= 0) {
          body = { results: [
            { sid: "s1", tid: "t1", ok: true, error: "", steps: [] },
            { sid: "s2", tid: "t2", ok: false, error: "第 1 步失败: boom", steps: [] },
          ], ok: 1, fail: 1, duration_ms: 12 };
        } else if (u.indexOf("/api/action-templates") >= 0) {
          if (method === "POST") body = { ok: true, item: { id: "a-new" } };
          else if (method === "DELETE") body = { ok: true, removed: true };
          else body = ACT_TPL;
        } else if (u.indexOf("/api/exec-history") >= 0) {
          if (method === "DELETE") body = { ok: true, removed: 2 };
          else { historyHits++; body = HISTORY; }
        } else if (u.indexOf("/api/snippets/export") >= 0) {
          body = { format: "cdp-snippets", version: 1, snippets: [{ name: "清缓存", group: "运维", code: "x" }] };
        } else if (u.indexOf("/api/snippets/import") >= 0) {
          body = { ok: true, added: 1, updated: 0, skipped: 0, total: 2 };
        } else if (u.indexOf("/api/snippets") >= 0) {
          if (method === "POST") body = { ok: true };
          else body = SNIPPETS;
        } else if (u.indexOf("/api/recordings") >= 0) {
          if (method === "POST") body = { ok: true, item: { id: "r1" } };
          else body = RECORDING;
        } else if (u.indexOf("/api/schedules/s1/run") >= 0) {
          body = { ok: true, started: true };
        } else if (u.indexOf("/api/schedules") >= 0) {
          if (method === "POST") body = { ok: true };
          else body = SCHEDULES;
        } else if (u.indexOf("/api/list") >= 0) {
          body = { instances: {
            s1: { sid: "s1", name: "A", status: "running", debug_port: 9222, novnc_port: 6080, host: "local", browser_mode: "full" },
            s2: { sid: "s2", name: "B", status: "running", debug_port: 9223, novnc_port: 6081, host: "local", browser_mode: "full" },
          }, profiles: [], host_errors: [] };
        }
        return { ok: true, status: 200, json: async () => body };
      };
      w.WebSocket = class { constructor() {} close() {} send() {} };
      w.URL.createObjectURL = () => "blob:mock";
      w.URL.revokeObjectURL = () => {};
    },
  });
  const w = dom.window;
  const doc = w.document;
  loadPanelScripts(w);
  w.HTMLAnchorElement.prototype.click = function () { anchorClicks++; };
  await sleep(60);   // 等首屏 /api/list 落定，再放标签缓存与选中态
  w.eval('selectedSid = "s1";'
    + 'sessionStorage.setItem("tabs_s1", JSON.stringify([{ id: "t1" }]));'
    + 'sessionStorage.setItem("tabs_s2", JSON.stringify([{ id: "t2" }]));');

  // ---- 页面接线 ----
  ok(typeof w.openTrig === "function" && typeof w.closeTrig === "function", "触发器开关函数可用");
  ok(typeof w.openAct === "function" && typeof w.openHist === "function", "组合动作 / 执行历史入口函数可用");
  ok(typeof w.loadBatchFile === "function" && typeof w.exportSnippets === "function" && typeof w.importSnippetsFile === "function",
    "批量文件与片段导入导出函数可用");
  ok(typeof w.editRecording === "function" && typeof w.saveRecEdit === "function" && typeof w.recEditAdd === "function",
    "录制编辑函数可用");
  ok(html.indexOf('onclick="openTrig()"') >= 0 && html.indexOf('onclick="openAct()"') >= 0 &&
     html.indexOf('onclick="openHist()"') >= 0, "工具菜单三个新入口已接线");
  ok(html.indexOf('id="batchFile"') >= 0 && html.indexOf('id="snipGroup"') >= 0 && html.indexOf('id="schedCron"') >= 0,
    "批量上传 / 片段分组 / cron 输入框存在");

  // ---- 事件触发器 ----
  w.openTrig();
  await sleep(60);
  const trigMask = doc.getElementById("trigMask");
  ok(trigMask.classList.contains("open"), "打开触发器弹窗");
  ok(doc.querySelectorAll("#trigEvent option").length === 3, "事件下拉按后端事件表填充 3 项");
  const trigCards = doc.querySelectorAll("#trigList .dev-card");
  ok(trigCards.length === 2, "渲染 2 条触发规则");
  ok(trigCards[0].textContent.indexOf("实例意外退出") >= 0 && trigCards[0].textContent.indexOf("已触发 3 次") >= 0,
    "规则卡片显示事件中文名与触发次数");
  ok(trigCards[1].textContent.indexOf("动作失败") >= 0 && trigCards[1].textContent.indexOf("冷却剩余 12 秒") >= 0 &&
     trigCards[1].textContent.indexOf("HTTP 500") >= 0, "失败规则标记并显示冷却剩余与最近错误");

  // 编辑回填
  w.editTrigger("tr2");
  ok(doc.getElementById("trigName").value === "任务失败告警" && doc.getElementById("trigAction").value === "webhook" &&
     doc.getElementById("trigUrl").value === "https://hook.example/x" && doc.getElementById("trigMatchKw").value === "夜间",
    "编辑触发器回填全部字段");
  ok(doc.getElementById("trigHint").textContent.indexOf("正在编辑") >= 0, "编辑态提示可见");

  // 校验：名称为空 / eval 无表达式 / webhook 非 http 不发请求
  const postCount = () => calls.filter(c => c.method === "POST" && /\/api\/triggers$/.test(c.url)).length;
  let before = postCount();
  doc.getElementById("trigName").value = "";
  w.saveTrigger();
  await sleep(20);
  ok(postCount() === before, "空名称不提交");
  w.closeTrig();
  ok(!trigMask.classList.contains("open"), "关闭触发器弹窗");
  w.openTrig();
  await sleep(50);
  doc.getElementById("trigName").value = "新规则";
  doc.getElementById("trigAction").value = "eval";
  doc.getElementById("trigExpr").value = "   ";
  w.saveTrigger();
  await sleep(20);
  ok(postCount() === before, "eval 动作为空表达式不提交");
  doc.getElementById("trigAction").value = "webhook";
  doc.getElementById("trigUrl").value = "ftp://bad";
  w.saveTrigger();
  await sleep(20);
  ok(postCount() === before, "webhook 非 http(s) 地址不提交");

  // 新建保存
  doc.getElementById("trigEvent").value = "schedule.fail";
  doc.getElementById("trigUrl").value = "https://hook.example/ok";
  doc.getElementById("trigSid").value = "s9";
  doc.getElementById("trigTid").value = "t9";
  doc.getElementById("trigCool").value = "45";
  doc.getElementById("trigMatchKw").value = "BOOM";
  w.saveTrigger();
  await sleep(50);
  const tPost = calls.filter(c => c.method === "POST" && /\/api\/triggers$/.test(c.url)).pop();
  const tBody = tPost ? JSON.parse(tPost.opts.body) : {};
  ok(!!tPost && tBody.cooldown_sec === 45 && tBody.url === "https://hook.example/ok" && tBody.sid === "s9" &&
     tBody.match_keyword === "BOOM" && !("id" in tBody), "新建规则提交完整字段且不带 id");
  ok(doc.getElementById("trigName").value === "" && doc.getElementById("trigHint").textContent.indexOf("保存后") >= 0,
    "保存成功后表单与提示复位");

  // 编辑保存带 id
  w.editTrigger("tr1");
  doc.getElementById("trigCool").value = "10";
  w.saveTrigger();
  await sleep(50);
  const ePost = calls.filter(c => c.method === "POST" && /\/api\/triggers$/.test(c.url)).pop();
  const eBody = ePost ? JSON.parse(ePost.opts.body) : {};
  ok(!!ePost && eBody.id === "tr1" && eBody.cooldown_sec === 10, "编辑保存携带规则 id");

  // 测试
  w.testTrigger("tr1");
  await sleep(50);
  const testCall = calls.find(c => /\/api\/triggers\/tr1\/test$/.test(c.url));
  ok(!!testCall && JSON.parse(testCall.opts.body).sid === "s1", "测试触发器带上当前选中 sid");

  // 删除（二次确认）
  w.deleteTrigger("tr2");
  await sleep(30);
  ok(doc.getElementById("askMask").classList.contains("open"), "删除触发器前弹出确认");
  doc.getElementById("askOk").click();
  await sleep(50);
  ok(calls.some(c => c.method === "DELETE" && /\/api\/triggers\/tr2$/.test(c.url)), "确认后删除对应触发器");

  // ---- 组合动作模板 ----
  w.openAct();
  await sleep(60);
  ok(doc.getElementById("actMask").classList.contains("open"), "打开组合动作弹窗");
  ok(doc.querySelectorAll("#actList .dev-card").length === 1 &&
     doc.getElementById("actList").textContent.indexOf("navigate → wait(500ms)") >= 0, "模板卡片显示步骤摘要");

  const actPostCount = () => calls.filter(c => c.method === "POST" && /\/api\/action-templates$/.test(c.url)).length;
  before = actPostCount();
  doc.getElementById("actName").value = "坏模板";
  doc.getElementById("actSteps").value = "{not json";
  w.saveActTemplate();
  await sleep(20);
  ok(actPostCount() === before, "非法 JSON 不提交");
  doc.getElementById("actSteps").value = "[]";
  w.saveActTemplate();
  await sleep(20);
  ok(actPostCount() === before, "空数组不提交");
  doc.getElementById("actName").value = "";
  doc.getElementById("actSteps").value = '[{"type":"wait","ms":100}]';
  w.saveActTemplate();
  await sleep(20);
  ok(actPostCount() === before, "空名称不提交");

  w.editActTpl("a1");
  ok(doc.getElementById("actName").value === "打开首页" && doc.getElementById("actSteps").value.indexOf("navigate") >= 0,
    "编辑模板回填名称与步骤 JSON");
  doc.getElementById("actSteps").value = '[{"type":"wait","ms":300},{"type":"eval","expression":"document.title"}]';
  w.saveActTemplate();
  await sleep(50);
  const aPost = calls.filter(c => c.method === "POST" && /\/api\/action-templates$/.test(c.url)).pop();
  const aBody = aPost ? JSON.parse(aPost.opts.body) : {};
  ok(!!aPost && aBody.id === "a1" && aBody.steps.length === 2 && aBody.steps[0].ms === 300, "编辑保存模板带 id 与新步骤");

  // 执行
  doc.getElementById("actSteps").value = '[{"type":"wait","ms":100}]';
  w.runAct();
  await sleep(60);
  const runCall = calls.find(c => /\/api\/action-templates\/run$/.test(c.url));
  const runBody = runCall ? JSON.parse(runCall.opts.body) : {};
  ok(!!runCall && Array.isArray(runBody.targets) && runBody.targets.length === 2 &&
     runBody.targets[0].sid === "s1" && runBody.targets[0].tid === "t1" && runBody.targets[1].tid === "t2",
    "执行时收集已打开标签作为目标");
  const actRes = doc.getElementById("actResult");
  ok(actRes.style.display === "block" && actRes.textContent.indexOf("完成 1 / 2") >= 0 &&
     actRes.textContent.indexOf("第 1 步失败") >= 0, "执行结果展示成功数与失败原因");

  w.deleteActTpl("a1");
  await sleep(30);
  doc.getElementById("askOk").click();
  await sleep(50);
  ok(calls.some(c => c.method === "DELETE" && /\/api\/action-templates\/a1$/.test(c.url)), "确认后删除动作模板");

  // ---- 执行历史 ----
  w.openHist();
  await sleep(60);
  ok(doc.getElementById("histMask").classList.contains("open"), "打开执行历史弹窗");
  ok(doc.querySelectorAll("#histList .dev-card").length === 2, "渲染 2 条历史卡片");
  ok(doc.getElementById("histCount").textContent.indexOf("2 / 2") >= 0, "显示条数统计");
  ok(doc.getElementById("histList").textContent.indexOf("批量执行") >= 0 &&
     doc.getElementById("histList").textContent.indexOf("事件触发器") >= 0, "历史卡片显示类型中文名");
  const histErrCard = doc.querySelectorAll("#histList .dev-card")[1];
  ok(histErrCard.querySelector(".badge[style]") !== null && histErrCard.textContent.indexOf("eval 失败") >= 0,
    "非成功记录标红并显示错误");

  // 类型筛选 + 关键字（防抖）
  doc.getElementById("histKind").value = "trigger";
  w.loadHistory();
  await sleep(40);
  const lastHist = calls.filter(c => c.url.indexOf("/api/exec-history") >= 0 && c.method === "GET").pop();
  ok(lastHist && lastHist.url.indexOf("kind=trigger") >= 0, "类型筛选带上 kind 参数");

  historyHits = 0;
  doc.getElementById("histQ").value = "注入";
  w.onHistSearch();
  w.onHistSearch();
  w.onHistSearch();
  await sleep(60);
  ok(historyHits === 0, "搜索防抖期内不发请求");
  await sleep(300);
  ok(historyHits === 1, "防抖结束只发一次请求");
  const qCall = calls.filter(c => c.url.indexOf("/api/exec-history") >= 0 && c.method === "GET").pop();
  ok(qCall.url.indexOf("q=") >= 0, "搜索请求携带关键字");

  w.clearHistory();
  await sleep(30);
  ok(doc.getElementById("askMask").classList.contains("open"), "清空历史前二次确认");
  doc.getElementById("askOk").click();
  await sleep(50);
  ok(calls.some(c => c.url.indexOf("/api/exec-history") >= 0 && c.method === "DELETE"), "确认后清空历史");

  // ---- 批量执行文件载入 ----
  const batchInput = doc.getElementById("batchFile");
  const big = new w.File([new Uint8Array(200 * 1024 + 1)], "big.js", { type: "text/javascript" });
  Object.defineProperty(batchInput, "files", { value: [big], configurable: true });
  doc.getElementById("batchCode").value = "";
  w.loadBatchFile(batchInput);
  await sleep(30);
  ok(doc.getElementById("batchCode").value === "" && doc.getElementById("batchFileName").textContent.indexOf("过大") >= 0,
    "超过 200KB 的文件不载入");

  const good = new w.File(['console.log("hi");'], "demo.js", { type: "text/javascript" });
  Object.defineProperty(batchInput, "files", { value: [good], configurable: true });
  w.loadBatchFile(batchInput);
  await sleep(60);
  ok(doc.getElementById("batchCode").value.indexOf("console.log") >= 0, "正常文件内容填入代码框");
  ok(doc.getElementById("batchFileName").textContent.indexOf("demo.js") >= 0, "提示显示文件名");

  // ---- 片段库分组 / 导出 / 导入 ----
  w.openSnipLib();
  await sleep(60);
  ok(doc.getElementById("snipList").textContent.indexOf("运维") >= 0, "片段卡片显示分组标签");
  w.useSnippet("n1");
  await sleep(50);
  ok(doc.getElementById("snipGroup").value === "运维", "载入片段回填分组");
  doc.getElementById("snipGroup").value = "巡检";
  doc.getElementById("snipName").value = "巡检脚本";
  doc.getElementById("snipCode").value = "1";
  w.saveSnippet();
  await sleep(50);
  const snipPost = calls.filter(c => c.method === "POST" && /\/api\/snippets$/.test(c.url)).pop();
  ok(snipPost && JSON.parse(snipPost.opts.body).group === "巡检", "保存片段携带分组字段");

  w.exportSnippets();
  await sleep(60);
  ok(anchorClicks === 1, "导出触发下载");

  const impInput = doc.getElementById("snipImport");
  const badJson = new w.File(["not-json"], "bad.json", { type: "application/json" });
  Object.defineProperty(impInput, "files", { value: [badJson], configurable: true });
  const impBefore = calls.filter(c => c.url.indexOf("/api/snippets/import") >= 0).length;
  w.importSnippetsFile(impInput);
  await sleep(60);
  ok(calls.filter(c => c.url.indexOf("/api/snippets/import") >= 0).length === impBefore, "非法 JSON 不发起导入");

  const goodJson = new w.File([JSON.stringify({ format: "cdp-snippets", version: 1, snippets: [{ name: "A", group: "g", code: "1" }] })],
    "snips.json", { type: "application/json" });
  Object.defineProperty(impInput, "files", { value: [goodJson], configurable: true });
  w.importSnippetsFile(impInput);
  await sleep(80);
  const impCall = calls.filter(c => c.url.indexOf("/api/snippets/import") >= 0).pop();
  ok(!!impCall && JSON.parse(impCall.opts.body).snippets.length === 1, "导入提交 JSON 中的 snippets");

  // ---- 录制脚本编辑 ----
  w.loadRecordings();
  await sleep(60);
  ok(doc.getElementById("recList").innerHTML.indexOf("editRecording(") >= 0, "录制卡片新增编辑按钮");

  w.editRecording("r1");
  await sleep(60);
  ok(doc.getElementById("recEditMask").classList.contains("open"), "打开录制编辑弹窗");
  ok(doc.getElementById("recEditList").innerHTML.indexOf("点击") >= 0 &&
     doc.getElementById("recEditList").innerHTML.indexOf("按键") >= 0, "渲染点击与按键两类步骤");
  ok(doc.getElementById("recEditHint").textContent.indexOf("共 2 步") >= 0 &&
     doc.getElementById("recEditHint").textContent.indexOf("点击 1 次、按键 1 次") >= 0, "步骤统计提示正确");

  // 修改等待毫秒：超界收敛
  w._autoRecSet(0, "delay", "999999");
  ok(doc.getElementById("recEditHint").textContent.indexOf("共 2 步") >= 0 &&
     doc.getElementById("recEditList").innerHTML.indexOf('value="60000"') >= 0, "等待毫秒超上限收敛到 60000");
  w._autoRecSet(0, "delay", "300");
  // 修改坐标：按视口重算归一化比例
  w._autoRecSet(0, "x", "250");
  ok(doc.getElementById("recEditList").innerHTML.indexOf('value="250"') >= 0, "点击 x 坐标修改生效");
  // 按键为空被拒绝
  w._autoRecSet(1, "key", "   ");
  ok(doc.getElementById("recEditList").innerHTML.indexOf('value="a"') >= 0, "空按键被拒绝并还原");
  w._autoRecSet(1, "key", "Enter");
  ok(doc.getElementById("recEditList").innerHTML.indexOf('value="Enter"') >= 0, "按键内容可修改");

  // 添加 / 排序 / 删除
  doc.getElementById("recEditDelay").value = "120";
  w.recEditAdd("key");
  ok(doc.getElementById("recEditHint").textContent.indexOf("共 3 步") >= 0 &&
     doc.getElementById("recEditHint").textContent.indexOf("按键 2 次") >= 0, "新增按键步骤");
  w._autoRecMove(2, -1);
  ok(doc.getElementById("recEditHint").textContent.indexOf("按键 2 次") >= 0, "上移步骤不改变统计");
  w._autoRecDel(0);
  ok(doc.getElementById("recEditHint").textContent.indexOf("共 2 步") >= 0 &&
     doc.getElementById("recEditHint").textContent.indexOf("点击 0 次") >= 0, "删除点击步骤后统计更新");

  w.saveRecEdit();
  await sleep(60);
  const recPost = calls.filter(c => c.method === "POST" && /\/api\/recordings$/.test(c.url)).pop();
  const recBody = recPost ? JSON.parse(recPost.opts.body) : {};
  ok(!!recPost && recBody.id === "r1" && recBody.name === "登录流程" && recBody.events.length === 2,
    "保存录制回存 id 与事件列表");
  const savedKeys = (recBody.events || []).map(e => e.t + ":" + (e.key || ""));
  ok(savedKeys.every(k => k.indexOf("click") !== 0), "删除点击后剩余步骤均为按键");
  ok(!doc.getElementById("recEditMask").classList.contains("open"), "保存后关闭编辑弹窗");

  // 录制名可改
  w.editRecording("r1");
  await sleep(60);
  doc.getElementById("recEditName").value = "登录流程 v2";
  w.saveRecEdit();
  await sleep(60);
  const recPost2 = calls.filter(c => c.method === "POST" && /\/api\/recordings$/.test(c.url)).pop();
  ok(recPost2 && JSON.parse(recPost2.opts.body).name === "登录流程 v2", "录制名称可修改并回存");

  // ---- 定时任务：cron / 失败标记 / 立即执行 ----
  w.openSched();
  await sleep(60);
  const schedList = doc.getElementById("schedList");
  ok(schedList.textContent.indexOf("cron 0 2 * * *") >= 0, "cron 任务展示表达式");
  ok(schedList.textContent.indexOf("每 60 秒") >= 0, "间隔任务仍展示间隔秒");
  ok(schedList.textContent.indexOf("失败") >= 0, "上次失败的任务显示失败标记");
  ok(schedList.innerHTML.indexOf("runSchedNow(") >= 0, "任务卡片提供立即执行按钮");
  w.runSchedNow("s1");
  await sleep(40);
  ok(calls.some(c => c.method === "POST" && /\/api\/schedules\/s1\/run$/.test(c.url)), "立即执行调用 run 接口");

  doc.getElementById("schedName").value = "cron 任务";
  doc.getElementById("schedAction").value = "stop";
  doc.getElementById("schedCron").value = "*/5 * * * *";
  w.eval('selectedSid = "s1";');
  w.saveSchedule();
  await sleep(50);
  const schedPost = calls.filter(c => c.method === "POST" && /\/api\/schedules$/.test(c.url)).pop();
  ok(schedPost && JSON.parse(schedPost.opts.body).cron === "*/5 * * * *", "保存定时任务携带 cron 字段");

  before = calls.filter(c => c.method === "POST" && /\/api\/schedules$/.test(c.url)).length;
  doc.getElementById("schedName").value = "坏 cron";
  doc.getElementById("schedCron").value = "*/5 * *";
  w.saveSchedule();
  await sleep(30);
  ok(calls.filter(c => c.method === "POST" && /\/api\/schedules$/.test(c.url)).length === before, "非 5 段 cron 不提交");

  ok(errs.length === 0, `交互无 JS 异常 (期望 0, 实际 ${errs.length})${errs.length ? "：" + errs[0] : ""}`);
  console.log(`\n自动化与脚本面板测试：${pass} 通过 / ${fail} 失败`);
  process.exit(fail ? 1 : 0);
})();
