// 第 24 轮：系统健康与资源治理面板（08-resilience.js）前端回归。
// 覆盖：异常配置/计数不进 HTML、旧状态响应丢弃、关闭后不回写、轮询重绘保留全部草稿与焦点、
// 静默轮询失败不清空面板、主动加载失败友好提示、非法输入不提交且提示、保存/清理防重入。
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
function status(over) {
  return Object.assign({
    enabled: true,
    memory: { used_bytes: 900 * 1024 * 1024, limit_bytes: 1024 * 1024 * 1024, pct: 93.0, level: "drain", source: "cgroup-v2" },
    disk: { used_bytes: 120 * 1024 * 1024, disposable_bytes: 40 * 1024 * 1024, max_bytes: 512 * 1024 * 1024, pct: 23.4, level: "ok" },
    health: { counts: { healthy: 1, degraded: 0, unhealthy: 0 }, total: 1, instances: [
      { sid: "s1", name: "浏览器A", state: "healthy", reason: "运行正常" },
    ] },
    config: { mem_warn_pct: 80, mem_drain_pct: 92, mem_reject_pct: 97, idle_ttl_sec: 600,
      disk_max_mb: 512, batch_concurrency: 4, auto_restart: false, auto_restart_max: 3, auto_restart_window_sec: 600 },
    last_check: 1700000000, last_action: "无需处理", batch_active: 0,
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
  return { w, errs, calls };
}

(async () => {
  // 1. 异常配置/计数/实例字段：数值兜底，文本转义，不进 HTML
  {
    const dom = makeDom((u) => {
      if (u.includes("/api/resilience/status")) return respOk({
        memory: { used_bytes: 1024, limit_bytes: 2048, pct: "<b>99</b>", level: "evil", source: "<img src=x onerror=window.__pwn=9>" },
        disk: { used_bytes: 0, limit_bytes: 0, pct: "x", level: "ok" },
        health: {
          counts: { healthy: "<img src=x onerror=window.__pwn=1>", degraded: "x", unhealthy: null },
          total: "<svg onload=window.__pwn=2>",
          instances: [{ sid: 's1" onmouseover="window.__pwn=3', name: "<img src=x onerror=window.__pwn=4>",
            state: "healthy", reason: "<script>window.__pwn=5</script>" }],
        },
        config: { mem_warn_pct: "<img src=x onerror=window.__pwn=7>", mem_drain_pct: NaN, mem_reject_pct: {},
          idle_ttl_sec: "abc", disk_max_mb: "12x", batch_concurrency: null,
          auto_restart_max: "z", auto_restart_window_sec: "z" },
        last_check: "bad", last_action: '<img src=x onerror=window.__pwn=8>', batch_active: "??",
      });
      return undefined;
    });
    dom.w.openResilience();
    await wait(60);
    const b = dom.w.document.getElementById("resilienceBody");
    ok(!dom.w.__pwn, "异常字段未触发注入脚本");
    ok(b.querySelectorAll("img,script,svg").length === 0, "面板内无注入的 img/script/svg 元素");
    ok(b.querySelectorAll("[onerror],[onmouseover],[onload]").length === 0, "无注入的事件属性");
    ok(dom.w.document.getElementById("rsWarn").value === "80", "非数字阈值回退默认值 80");
    ok(dom.w.document.getElementById("rsIdle").value === "0", "非数字空闲回收回退 0");
    ok(dom.w.document.getElementById("rsBatch").value === "4", "空批量并发回退 4");
    ok(b.textContent.indexOf("共 0 个实例") >= 0, "异常计数不产生 NaN/注入");
    ok(b.querySelector(".res-bar i").getAttribute("style").indexOf("width:0%") >= 0, "异常百分比夹紧为 0%");
    ok(dom.errs.length === 0, "无运行时错误：" + dom.errs.join("; "));
    dom.w.closeResilience();
  }

  // 2. 旧状态响应丢弃：先发起的慢响应不得覆盖后发起的新响应
  {
    const pending = [];
    const dom = makeDom((u) => {
      if (u.includes("/api/resilience/status")) {
        const d = deferred();
        pending.push(d);
        return d.promise;
      }
      return undefined;
    });
    dom.w.openResilience();
    await wait(20);
    dom.w.loadResilience(true);
    await wait(20);
    ok(pending.length === 2, "两次状态请求均已发出");
    pending[1].resolve(respOk(status({ batch_active: 7, last_action: "NEW-STATE" })));
    await wait(40);
    pending[0].resolve(respOk(status({ batch_active: 1, last_action: "OLD-STALE-STATE" })));
    await wait(40);
    const txt = dom.w.document.getElementById("resilienceBody").textContent;
    ok(txt.indexOf("NEW-STATE") >= 0, "新状态已渲染");
    ok(txt.indexOf("OLD-STALE-STATE") < 0, "迟到的旧状态响应被丢弃，不覆盖新数据");
    dom.w.closeResilience();
  }

  // 3. 关闭面板后，在途响应不得回写
  {
    let d = null;
    const dom = makeDom((u) => {
      if (u.includes("/api/resilience/status")) {
        d = deferred();
        return d.promise;
      }
      return undefined;
    });
    dom.w.openResilience();
    await wait(20);
    dom.w.closeResilience();
    d.resolve(respOk(status({ batch_active: 9, last_action: "LATE-AFTER-CLOSE" })));
    await wait(40);
    const txt = dom.w.document.getElementById("resilienceBody").textContent;
    ok(txt.indexOf("LATE-AFTER-CLOSE") < 0, "关闭后迟到的响应不回写面板");
    ok(txt.indexOf("共 9") < 0 && txt.indexOf("LATE") < 0, "关闭后状态未更新");
  }

  // 4. 轮询重绘保留全部草稿（不只当前焦点框）与勾选状态，并恢复焦点
  {
    const dom = makeDom((u) => {
      if (u.includes("/api/resilience/status")) return respOk(status());
      return undefined;
    });
    dom.w.openResilience();
    await wait(60);
    const g = (id) => dom.w.document.getElementById(id);
    g("rsWarn").value = "85";
    g("rsIdle").value = "123";
    g("rsDisk").value = "777";
    g("rsAuto").checked = true;
    g("rsWarn").focus();
    await dom.w.loadResilience(true);
    await wait(30);
    ok(g("rsWarn").value === "85", "焦点字段草稿保留");
    ok(g("rsIdle").value === "123", "非焦点字段草稿也保留");
    ok(g("rsDisk").value === "777", "另一个非焦点字段草稿也保留");
    ok(g("rsAuto").checked === true, "勾选框草稿保留");
    ok(dom.w.document.activeElement && dom.w.document.activeElement.id === "rsWarn", "重绘后焦点回到原字段");
    dom.w.closeResilience();
  }

  // 5. 静默轮询失败不清空面板；主动加载失败给友好提示
  {
    let failFlag = false;
    const dom = makeDom((u) => {
      if (u.includes("/api/resilience/status")) return failFlag ? respErr("boom") : respOk(status());
      return undefined;
    });
    dom.w.openResilience();
    await wait(60);
    const b = dom.w.document.getElementById("resilienceBody");
    const before = b.innerHTML;
    failFlag = true;
    await dom.w.loadResilience(true);
    await wait(20);
    ok(b.innerHTML === before && b.querySelectorAll(".res-bar").length === 2, "后台静默刷新失败不清空面板");
    ok(b.textContent.indexOf("加载失败") < 0, "静默失败不替换为错误页");
    await dom.w.loadResilience(false);
    await wait(20);
    ok(b.textContent.indexOf("加载失败") >= 0 && b.textContent.indexOf("boom") >= 0, "主动加载失败显示友好提示与原因");
    dom.w.closeResilience();
  }

  // 6. 非法输入不提交并提示
  {
    const dom = makeDom((u) => {
      if (u.includes("/api/resilience/status")) return respOk(status());
      if (u.includes("/api/resilience/config")) return respOk({ ok: true, config: status().config });
      return undefined;
    });
    dom.w.openResilience();
    await wait(60);
    const g = (id) => dom.w.document.getElementById(id);
    const cfgCalls = () => dom.calls.filter(c => c.url.indexOf("/api/resilience/config") >= 0).length;
    const toastEl = () => g("toast");

    g("rsWarn").value = "abc";
    await dom.w.saveResilienceConfig();
    ok(cfgCalls() === 0, "非整数输入不提交保存");
    ok(toastEl().textContent.indexOf("需要填写整数") >= 0 && toastEl().className.indexOf("warn") >= 0, "非整数输入给警告提示");

    g("rsWarn").value = "85"; g("rsDrain").value = "40"; g("rsReject").value = "50";
    await dom.w.saveResilienceConfig();
    ok(cfgCalls() === 0, "阈值顺序不合法不提交保存");
    ok(toastEl().textContent.indexOf("阈值需满足") >= 0, "阈值顺序不合法提示明确");

    g("rsWarn").value = "80"; g("rsDrain").value = "92"; g("rsReject").value = "97";
    g("rsDisk").value = "5";
    await dom.w.saveResilienceConfig();
    ok(cfgCalls() === 0, "低于允许范围的输入不提交保存");
    ok(toastEl().textContent.indexOf("超出允许范围") >= 0, "越界输入提示明确");

    g("rsDisk").value = "512"; g("rsBatch").value = "1.5";
    await dom.w.saveResilienceConfig();
    ok(cfgCalls() === 0, "小数输入不提交保存");
    ok(toastEl().textContent.indexOf("需要填写整数") >= 0, "小数输入给整数提示");
    dom.w.closeResilience();
  }

  // 7. 合法保存：数值/布尔类型正确，保存期间防重入并禁用按钮
  {
    let cfgDef = null;
    const dom = makeDom((u) => {
      if (u.includes("/api/resilience/status")) return respOk(status());
      if (u.includes("/api/resilience/config") && !cfgDef) {
        cfgDef = deferred();
        return cfgDef.promise;
      }
      if (u.includes("/api/resilience/config")) return respOk({ ok: true, config: status().config });
      return undefined;
    });
    dom.w.openResilience();
    await wait(60);
    const g = (id) => dom.w.document.getElementById(id);
    const cfgCalls = () => dom.calls.filter(c => c.url.indexOf("/api/resilience/config") >= 0);
    g("rsBatch").value = "6";
    const p1 = dom.w.saveResilienceConfig();
    const p2 = dom.w.saveResilienceConfig();
    await wait(20);
    ok(cfgCalls().length === 1, "保存进行中重复点击只提交一次");
    const payload = JSON.parse(cfgCalls()[0].body);
    ok(payload.batch_concurrency === 6 && typeof payload.batch_concurrency === "number", "提交数值为数字类型");
    ok(payload.auto_restart === false && typeof payload.auto_restart === "boolean", "自动拉起提交布尔值");
    ok(payload.mem_warn_pct === 80 && payload.mem_drain_pct === 92 && payload.mem_reject_pct === 97 &&
       payload.idle_ttl_sec === 600 && payload.disk_max_mb === 512, "提交携带完整配置字段");
    const saveBtn = dom.w.document.querySelector("#resilienceBody .btn-primary");
    ok(saveBtn && saveBtn.disabled === true, "保存期间按钮禁用");
    cfgDef.resolve(respOk({ ok: true, config: status().config }));
    await p1; await p2;
    await wait(40);
    ok(g("toast").textContent.indexOf("治理设置已保存") >= 0, "保存成功有提示");
    ok(saveBtn.disabled === false, "保存结束按钮恢复可用");
    ok(cfgCalls().length === 1, "重入调用没有产生第二次提交");
    dom.w.closeResilience();
  }

  // 8. 清理旧文件：进行中防重入，完成后可再次清理
  {
    let pruneDef = null;
    const dom = makeDom((u) => {
      if (u.includes("/api/resilience/status")) return respOk(status());
      if (u.includes("/api/resilience/prune")) {
        if (!pruneDef) {
          pruneDef = deferred();
          return pruneDef.promise;
        }
        return respOk({ ok: true, removed_count: 0, freed_bytes: 0 });
      }
      return undefined;
    });
    dom.w.openResilience();
    await wait(60);
    const pruneCalls = () => dom.calls.filter(c => c.url.indexOf("/api/resilience/prune") >= 0).length;
    const pp1 = dom.w.resiliencePrune();
    const pp2 = dom.w.resiliencePrune();
    await wait(20);
    ok(pruneCalls() === 1, "清理进行中重复点击只提交一次");
    pruneDef.resolve(respOk({ ok: true, removed_count: 2, freed_bytes: 2048 }));
    await pp1; await pp2;
    await wait(40);
    ok(dom.w.document.getElementById("toast").textContent.indexOf("已清理 2 个旧文件") >= 0, "清理完成提示数量与释放量");
    ok(dom.w.document.getElementById("toast").textContent.indexOf("2.0 KB") >= 0, "释放量按体积换算展示");
    await dom.w.resiliencePrune();
    await wait(30);
    ok(pruneCalls() === 2, "上一次清理完成后可再次清理");
    dom.w.closeResilience();
  }

  console.log(`\n韧性面板第 24 轮测试：${pass} 通过 / ${fail} 失败`);
  process.exit(fail ? 1 : 0);
})();
