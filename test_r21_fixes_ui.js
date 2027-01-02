/** 第 21 轮：自动化前端竞态与交互回归（触发器/动作/历史/批量/录制编辑）。 */
const fs = require("fs");
const path = require("path");
const { JSDOM, VirtualConsole } = require("jsdom");
const read = (p) => fs.readFileSync(path.join(__dirname, p), "utf8");
let passed = 0, failed = 0;
function ok(cond, msg) {
  if (cond) { passed++; console.log("  ok  -", msg); }
  else { failed++; console.log("  FAIL-", msg); }
}
const flush = () => new Promise(r => setTimeout(r, 0));

function makeEnv() {
  const html = `<!doctype html><html><body>
    <input id="trigName"><select id="trigEvent"><option value="schedule.fail">x</option></select>
    <select id="trigAction"><option value="stop">stop</option></select>
    <input id="trigSid"><input id="trigTid"><input id="trigCool"><input id="trigMatchSid">
    <input id="trigMatchKw"><textarea id="trigExpr"></textarea><input id="trigUrl">
    <input id="actName"><textarea id="actSteps"></textarea><div id="actResult"></div>
    <select id="histKind"><option value="">全部</option></select><input id="histQ">
    <div id="histList"></div><span id="histCount"></span>
    <textarea id="batchCode"></textarea><div id="batchFileName"></div>
    <div id="recEditMask"></div><input id="recEditName"><input id="recEditDelay">
    <div id="recEditList"></div><div id="recEditHint"></div>
  </body></html>`;
  const dom = new JSDOM(html, {
    runScripts: "dangerously", url: "https://example.test/", virtualConsole: new VirtualConsole(),
    beforeParse(w) {
      w.fetch = () => new Promise(() => {});
      w.WebSocket = class { close() {} send() {} };
    },
  });
  const w = dom.window;
  const calls = [];
  const toasts = [];
  w.$ = (id) => w.document.getElementById(id);
  w.toast = (msg, kind) => { toasts.push([msg, kind]); };
  w.esc = (s) => String(s == null ? "" : s).replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  w.jsArg = (v) => JSON.stringify(v);
  w.api = (url, opts) => new Promise((res, rej) => calls.push({ url, opts, res, rej }));
  // 顶层 let 在 eval 作用域内，测试通过同一作用域暴露的小工具读写闭包状态
  w.eval(read("app/static/js/09-automation.js") + `
    window.__t = {
      setTrigEdit(v) { _autoTrigEdit = v; },
      setActEdit(v) { _autoActEdit = v; },
      loadRec(v) { _autoRec = v; _autoRecRender(); },
      getRec() { return _autoRec; },
      recSet(i, f, el) { _autoRecSet(i, f, el); }
    };`);
  return { w, calls, toasts };
}

(async () => {
  // 1) 保存回包不得清空已切换的新草稿；未变化时正常清空
  {
    const { w, calls } = makeEnv();
    const name = w.document.getElementById("trigName");
    name.value = "规则A";
    w.document.getElementById("trigExpr").value = "1";
    w.eval("saveTrigger()");
    ok(calls.length === 1 && calls[0].url === "/api/triggers", "保存触发规则发出请求");
    w.__t.setTrigEdit("other");
    name.value = "正在编辑的规则B草稿";
    calls[0].res({ ok: true });
    await flush();
    ok(name.value === "正在编辑的规则B草稿", "旧保存回包不重置已切换的草稿");
    // 切回「无编辑」草稿场景：回包时内容不变才清空
    w.__t.setTrigEdit("");
    name.value = "规则C";
    w.document.getElementById("trigExpr").value = "2";
    w.eval("saveTrigger()");
    const c2 = calls[calls.length - 1];
    c2.res({ ok: true });
    await flush();
    ok(name.value === "", "表单未变化时保存成功照常清空");
  }

  // 2) 动作模板同样不被旧回包清空
  {
    const { w, calls } = makeEnv();
    const n = w.document.getElementById("actName");
    n.value = "模板A";
    w.document.getElementById("actSteps").value = '[{"type":"wait","ms":1}]';
    w.eval("saveActTemplate()");
    w.__t.setActEdit("b");
    n.value = "模板B草稿";
    calls[0].res({ ok: true });
    await flush();
    ok(n.value === "模板B草稿", "动作模板旧保存回包不重置新草稿");
  }

  // 3) runAct 执行中互斥：重复点击只发一次请求
  {
    const { w, calls, toasts } = makeEnv();
    w.instances = { s1: { sid: "s1", status: "running" } };
    w.sessionStorage.setItem("tabs_s1", JSON.stringify([{ id: "t1" }]));
    w.document.getElementById("actSteps").value = '[{"type":"wait","ms":1}]';
    w.eval("runAct()");
    w.eval("runAct()");
    ok(calls.length === 1, "执行中重复点击不重复发请求");
    ok(toasts.some(t => /正在执行/.test(t[0])), "重复点击给出正在执行提示");
    calls[0].res({ ok: 1, fail: 0, results: [{ ok: true }], duration_ms: 5 });
    await flush(); await flush();
    w.eval("runAct()");
    ok(calls.length === 2, "上一次执行结束后可再次执行");
    calls[1].res({ ok: 1, fail: 0, results: [{ ok: true }] });
    await flush();
  }

  // 4) 执行历史：旧响应不得覆盖新查询结果
  {
    const { w, calls } = makeEnv();
    w.document.getElementById("histKind").value = "batch";
    w.eval("loadHistory()");
    w.document.getElementById("histQ").value = "新条件";
    w.eval("loadHistory()");
    ok(calls.length === 2, "两次历史查询都已发出");
    calls[1].res({ rows: [{ id: "new", kind: "batch", name: "新结果", status: "ok", ts: 1 }], total: 1 });
    await flush();
    calls[0].res({ rows: [{ id: "old", kind: "batch", name: "旧结果", status: "ok", ts: 1 }], total: 1 });
    await flush();
    const txt = w.document.getElementById("histList").textContent;
    ok(txt.includes("新结果") && !txt.includes("旧结果"), "先发的旧响应被丢弃，列表保持新结果");
    ok(w.document.getElementById("histCount").textContent.includes("1 / 1"), "计数同步为新查询");
  }

  // 5) 批量文件：后选文件优先，先选文件晚读完不覆盖；读取失败保留原脚本
  {
    const { w } = makeEnv();
    const readers = [];
    w.FileReader = class {
      readAsText(f) { this.f = f; readers.push(this); }
    };
    const code = w.document.getElementById("batchCode");
    const input1 = { files: [{ name: "a.js", size: 10 }], value: "a.js" };
    const input2 = { files: [{ name: "b.js", size: 10 }], value: "b.js" };
    w.loadBatchFile(input1);
    w.loadBatchFile(input2);
    readers[1].result = "B_CODE"; readers[1].onload();
    ok(code.value === "B_CODE", "后选文件读取结果生效");
    readers[0].result = "A_CODE"; readers[0].onload();
    ok(code.value === "B_CODE", "先选文件晚到的读取结果被忽略");
    // 读取失败保留原内容并提示
    const input3 = { files: [{ name: "c.js", size: 10 }], value: "c.js" };
    w.loadBatchFile(input3);
    readers[2].onerror();
    ok(code.value === "B_CODE", "读取失败不覆盖已载入脚本");
    ok(w.document.getElementById("batchFileName").textContent.includes("保留原脚本"), "读取失败提示保留原脚本");
  }

  // 6) 录制编辑：改值原地更新不重建 DOM，空键还原
  {
    const { w } = makeEnv();
    w.__t.loadRec({ id: "r1", name: "n", events: [
      { t: "click", x: 10, y: 20, delay: 100, vw: 1000, vh: 1000 },
      { t: "key", key: "Enter", delay: 100 },
    ] });
    const list = w.document.getElementById("recEditList");
    const before = list.querySelectorAll("input");
    const xInput = before[0];
    xInput.value = "500";
    w.__t.recSet(0, "x", xInput);
    const ev = w.__t.getRec().events[0];
    ok(ev.x === 500 && Math.abs(ev.nx - 0.5) < 1e-9, "坐标按视口重算归一化比例");
    ok(list.querySelectorAll("input")[0] === xInput && list.contains(xInput), "改值原地更新不重建列表节点");
    const keyInput = list.querySelectorAll("input")[3];
    keyInput.value = "   ";
    w.__t.recSet(1, "key", keyInput);
    ok(w.__t.getRec().events[1].key === "Enter" && keyInput.value === "Enter", "空按键还原旧值");
  }

  console.log(`\n${passed} passed, ${failed} failed`);
  process.exit(failed ? 1 : 0);
})().catch(e => { console.error(e); process.exit(1); });
