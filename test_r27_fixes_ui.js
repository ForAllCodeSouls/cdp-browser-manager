// 第 27 轮：安全面板（11-security.js）前端回归。
// 覆盖：旧保存响应不改写当前编辑 id（表单版本）、旧列表响应丢弃、旧试运行结果丢弃、
// 保存/挂载/卸载防重入、mock 状态码与 delay 非法输入不提交并提示、暂停命令 id 存在性由后端测试覆盖。
const fs = require("fs");
const path = require("path");
const { JSDOM, VirtualConsole } = require("jsdom");
const { loadPanelScripts } = require("./test_support");

const html = fs.readFileSync(path.join(__dirname, "app", "templates", "index.html"), "utf8");
let pass = 0, fail = 0;
function ok(cond, msg) {
  if (cond) { pass++; } else { fail++; console.log("  FAIL: " + msg); }
}
const wait = (ms) => new Promise(r => setTimeout(r, ms));
const respOk = (body) => ({ ok: true, status: 200, json: async () => body });
const respErr = (detail) => ({ ok: false, status: 500, statusText: "Error", json: async () => ({ detail }) });
function deferred() {
  let resolve, reject;
  const promise = new Promise((a, b) => { resolve = a; reject = b; });
  return { promise, resolve, reject };
}
function snapshot(over) {
  return Object.assign({
    ok: true,
    policies: [{ id: "p1", name: "策略一", enabled: true, rules: [{ url_pattern: "*://a.test/*", action: "block" }] }],
    sessions: [{ sid: "s1", policy_id: "p1", policy_name: "策略一", active: true, targets: 1, hits: 3,
      by_action: { block: 3 }, errors: 0, last_ts: 1700000000 }],
    limits: { policies: 20, rules: 50, body: 20000, delay_ms: 5000, headers: 30 },
    actions: ["block", "mock", "header", "delay"], methods: ["GET", "POST"],
  }, over || {});
}
function makeDom(handler) {
  const vc = new VirtualConsole();
  const errs = [];
  vc.on("jsdomError", (e) => errs.push(e.message));
  const calls = [];
  const dom = new JSDOM(html, {
    runScripts: "dangerously", url: "https://example.test/", virtualConsole: vc,
    beforeParse(w) {
      w.fetch = (url, opts) => {
        opts = opts || {};
        const u = String(url);
        calls.push({ url: u, method: (opts.method || "GET").toUpperCase(), body: opts.body || "" });
        const r = handler ? handler(u, opts) : undefined;
        if (r) return Promise.resolve(r);
        return Promise.resolve(respOk({}));
      };
      w.WebSocket = class { constructor() {} close() {} send() {} };
    },
  });
  const w = dom.window;
  loadPanelScripts(w);
  w.eval('instances = { s1: { sid: "s1", name: "实例一", status: "running" } };');
  return { w, errs, calls };
}
function addMockRow(w, statusVal) {
  w.eval("addInterceptRule({action:'mock', status: " + (statusVal || 200) + ", body:'hi'})");
  const all = w.document.querySelectorAll("#interceptRules .inter-rule");
  all[0].querySelector(".ir-pattern").value = "*://fill.test/*"; // 默认 block 行也要有合法 pattern
  return all[all.length - 1]; // resetInterceptForm 会先加一条默认 block 规则，新行在末尾
}

(async () => {
  // 1. 旧保存响应不得改写当前编辑 id（表单版本守卫）
  {
    let saveDef = null;
    const dom = makeDom((u) => {
      if (u.includes("/api/intercept/policies") && !saveDef) {
        saveDef = deferred();
        return saveDef.promise;
      }
      if (u.includes("/api/intercept") && u.indexOf("/api/intercept/") !== 0) return respOk(snapshot());
      return undefined;
    });
    dom.w.openIntercept();
    await wait(60);
    const g = (id) => dom.w.document.getElementById(id);
    w_eval_p1(dom);
    function w_eval_p1(d) { d.w.eval('editInterceptPolicy("p1")'); }
    g("interceptName").value = "改名一";
    const p = dom.w.saveInterceptPolicy();
    await wait(20);
    // 等待期间切换到编辑另一条策略（不存在第二条，用重置表单模拟切换）
    dom.w.resetInterceptForm();
    g("interceptName").value = "新策略草稿";
    saveDef.resolve(respOk({ ok: true, policy: { id: "p1", name: "改名一", rules: [] },
      policies: snapshot().policies }));
    await p;
    await wait(40);
    ok(g("interceptEditId").value === "", "保存期间切换表单后，旧保存响应不回填编辑 id");
    ok(g("toast").textContent.indexOf("已保存") >= 0, "保存成功提示正常");
    dom.w.closeIntercept();
  }

  // 2. 旧列表响应丢弃：删除后先发起的慢 GET 不得复活已删除策略
  {
    const pending = [];
    const dom = makeDom((u) => {
      if (u.includes("/api/intercept") && u.indexOf("/api/intercept/") !== 0) {
        const d = deferred();
        pending.push(d);
        return d.promise;
      }
      if (u.indexOf("/api/intercept/policies/p1") >= 0) return respOk({ ok: true });
      return undefined;
    });
    dom.w.openIntercept();
    await wait(20);
    const firstGet = pending[0];
    // 删除完成后的刷新请求（第二个 GET）
    const delP = dom.w.deleteInterceptPolicy("p1");
    await wait(20);
    // 确认对话框 → 点确认
    const dangerBtn = dom.w.document.querySelector(".cdmp-dlg-mask .cdmp-dlg-ops button.danger");
    ok(!!dangerBtn, "删除策略弹出危险确认框");
    if (dangerBtn) dangerBtn.click();
    await wait(20);
    const gets = pending.length;
    ok(gets >= 2, "删除触发了新的列表刷新");
    pending[gets - 1].resolve(respOk(snapshot({ policies: [], sessions: [] })));
    await wait(30);
    firstGet.resolve(respOk(snapshot())); // 迟到的旧列表（仍含 p1）
    await wait(30);
    const txt = dom.w.document.getElementById("interceptList").textContent;
    ok(txt.indexOf("策略一") < 0, "迟到的旧列表响应不复活已删除策略");
    await delP;
    dom.w.closeIntercept();
  }

  // 3. 旧试运行结果丢弃
  {
    const testDefs = [];
    const dom = makeDom((u) => {
      if (u.includes("/api/intercept/test")) {
        const d = deferred();
        testDefs.push(d);
        return d.promise;
      }
      if (u.includes("/api/intercept") && u.indexOf("/api/intercept/") !== 0) return respOk(snapshot());
      return undefined;
    });
    dom.w.openIntercept();
    await wait(40);
    dom.w.eval('editInterceptPolicy("p1")');
    const g = (id) => dom.w.document.getElementById(id);
    g("interceptTestUrl").value = "https://a.test/x";
    const t1 = dom.w.testInterceptDraft();
    await wait(10);
    g("interceptTestUrl").value = "https://b.test/y";
    const t2 = dom.w.testInterceptDraft();
    await wait(20);
    ok(testDefs.length === 2, "两次试运行均已发出");
    testDefs[1].resolve(respOk({ matched: true, rule: { action: "block" } }));
    await wait(20);
    const out = g("interceptTestOut");
    ok(out.textContent.indexOf("直接拦截") >= 0, "新试运行结果已渲染");
    testDefs[0].resolve(respOk({ matched: true, rule: { action: "mock", status: 500, content_type: "text/plain" } }));
    await wait(20);
    ok(out.textContent.indexOf("500") < 0 && out.textContent.indexOf("直接拦截") >= 0,
      "迟到的旧试运行结果不覆盖新结果");
    await t1; await t2;
    dom.w.closeIntercept();
  }

  // 4. 保存防重入：进行中重复点击只提交一次
  {
    let saveDef = null;
    const dom = makeDom((u) => {
      if (u.includes("/api/intercept/policies") && !saveDef) {
        saveDef = deferred();
        return saveDef.promise;
      }
      if (u.includes("/api/intercept") && u.indexOf("/api/intercept/") !== 0) return respOk(snapshot());
      return undefined;
    });
    dom.w.openIntercept();
    await wait(40);
    dom.w.eval('editInterceptPolicy("p1")');
    const posts = () => dom.calls.filter(c => c.url.indexOf("/api/intercept/policies") >= 0 && c.method === "POST").length;
    const s1 = dom.w.saveInterceptPolicy();
    const s2 = dom.w.saveInterceptPolicy();
    await wait(20);
    ok(posts() === 1, "保存进行中重复点击只提交一次");
    ok(dom.w.document.getElementById("toast").textContent.indexOf("进行中") >= 0,
      "重入点击给出进行中提示");
    saveDef.resolve(respOk({ ok: true, policy: { id: "p1", name: "x", rules: [] }, policies: snapshot().policies }));
    await s1; await s2;
    await wait(30);
    ok(posts() === 1, "重入未产生第二次提交");
    // 完成后可再次保存
    await dom.w.saveInterceptPolicy();
    await wait(30);
    ok(posts() === 2, "上一次保存完成后可再次保存");
    dom.w.closeIntercept();
  }

  // 5. 挂载/卸载防重入（共用一把锁）
  {
    let putDef = null;
    const dom = makeDom((u) => {
      if (u.indexOf("/api/intercept/sessions/s1") >= 0 && !putDef) {
        putDef = deferred();
        return putDef.promise;
      }
      if (u.includes("/api/intercept") && u.indexOf("/api/intercept/") !== 0) return respOk(snapshot());
      if (u.indexOf("/api/intercept/sessions/s1") >= 0) return respOk({ ok: true });
      return undefined;
    });
    dom.w.openIntercept();
    await wait(40);
    const sess = () => dom.calls.filter(c => c.url.indexOf("/api/intercept/sessions/") >= 0).length;
    const a1 = dom.w.attachInterceptSession();
    const a2 = dom.w.attachInterceptSession();
    await wait(20);
    ok(sess() === 1, "挂载进行中重复点击只提交一次");
    putDef.resolve(respOk({ ok: true }));
    await a1; await a2;
    await wait(30);
    ok(sess() === 1, "重入挂载未产生第二次提交");
    await dom.w.detachInterceptSession("s1");
    await wait(30);
    ok(sess() === 2, "挂载完成后可执行卸载");
    dom.w.closeIntercept();
  }

  // 6. mock 状态码 / delay 非法输入不提交并提示
  {
    const dom = makeDom((u) => {
      if (u.includes("/api/intercept") && u.indexOf("/api/intercept/") !== 0) return respOk(snapshot());
      return undefined;
    });
    dom.w.openIntercept();
    await wait(40);
    const g = (id) => dom.w.document.getElementById(id);
    const posts = () => dom.calls.filter(c => c.url.indexOf("/api/intercept/policies") >= 0).length;
    const tests = () => dom.calls.filter(c => c.url === "/api/intercept/test").length;

    // 状态码 600
    dom.w.resetInterceptForm();
    let mockRow = addMockRow(dom.w, 600);
    mockRow.querySelector(".ir-pattern").value = "*://x.test/*";
    await dom.w.saveInterceptPolicy();
    await wait(20);
    ok(posts() === 0, "状态码 600 不提交保存");
    ok(g("toast").textContent.indexOf("100–599") >= 0, "状态码越界提示明确");

    // 状态码小数
    mockRow.querySelector(".ir-status").value = "200.5";
    await dom.w.saveInterceptPolicy();
    await wait(20);
    ok(posts() === 0, "状态码小数不提交保存");

    // 试运行同样拦截
    g("interceptTestUrl").value = "https://x.test/a";
    await dom.w.testInterceptDraft();
    await wait(20);
    ok(tests() === 0, "非法状态码试运行也不提交");
    ok(g("interceptTestOut").textContent.indexOf("100–599") >= 0, "试运行区展示校验错误");

    // delay 非法
    dom.w.resetInterceptForm();
    dom.w.eval("addInterceptRule({action:'delay', delay_ms: 6000})");
    mockRow = dom.w.document.querySelectorAll("#interceptRules .inter-rule");
    mockRow[0].querySelector(".ir-pattern").value = "*://fill.test/*";
    mockRow = mockRow[mockRow.length - 1];
    mockRow.querySelector(".ir-pattern").value = "*://x.test/*";
    await dom.w.saveInterceptPolicy();
    await wait(20);
    ok(posts() === 0, "delay 6000 不提交保存");
    ok(g("toast").textContent.indexOf("1–5000") >= 0, "delay 越界提示明确");

    // 合法值可提交
    dom.w.resetInterceptForm();
    mockRow = addMockRow(dom.w, 200);
    mockRow.querySelector(".ir-pattern").value = "*://x.test/*";
    await dom.w.saveInterceptPolicy();
    await wait(20);
    ok(posts() === 1, "合法状态码可提交保存");
    dom.w.closeIntercept();
  }

  console.log(`\n安全面板第 27 轮测试：${pass} 通过 / ${fail} 失败`);
  process.exit(fail ? 1 : 0);
})().catch(e => { console.error("HARNESS ERROR:", e); process.exit(2); });
