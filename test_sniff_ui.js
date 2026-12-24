/**
 * 全局抓包页（sniff.html + 07-sniff.js）回归（jsdom）。
 * 契约：页面结构、WS snapshot/row/cleared 渲染、客户端多维筛选、过滤计数、
 *       详情四个 tab 与按需拉 Body、导出/定位入口、无 JS 异常。
 * 运行：node test_sniff_ui.js
 */
const fs = require("fs");
const path = require("path");
const { JSDOM, VirtualConsole } = require("jsdom");

const html = fs.readFileSync(path.join(__dirname, "app", "templates", "sniff.html"), "utf8");
const sniffJs = fs.readFileSync(path.join(__dirname, "app", "static", "js", "07-sniff.js"), "utf8");
const sharedJs = fs.readFileSync(path.join(__dirname, "app", "static", "js", "00-shared.js"), "utf8");

let passed = 0, failed = 0;
function ok(cond, msg) {
  if (cond) { passed++; console.log("  ok  -", msg); }
  else { failed++; console.log("  FAIL-", msg); }
}
function eq(a, b, msg) { ok(a === b, `${msg} (期望 ${JSON.stringify(b)}, 实际 ${JSON.stringify(a)})`); }
const sleep = (ms) => new Promise(r => setTimeout(r, ms));

function sampleRows() {
  return [
    { seq: 1, ts: 1700000000000, sid: "s1", inst: "浏览器A", tid: "t1", tab_title: "首页", tab_url: "http://a/",
      method: "GET", url: "https://a.com/index.html", status: 200, type: "document", mime: "text/html", size: 1200, duration_ms: 30,
      req_headers: { Host: "a.com" }, resp_headers: { "Content-Type": "text/html" }, failed: "" },
    { seq: 2, ts: 1700000001000, sid: "s1", inst: "浏览器A", tid: "t1", tab_title: "首页", tab_url: "http://a/",
      method: "GET", url: "https://a.com/logo.png", status: 200, type: "image", mime: "image/png", size: 5000, duration_ms: 12,
      req_headers: {}, resp_headers: {}, failed: "" },
    { seq: 3, ts: 1700000002000, sid: "s2", inst: "浏览器B", tid: "t2", tab_title: "后台", tab_url: "http://b/",
      method: "POST", url: "https://api.b.com/login", status: 404, type: "xhr", mime: "application/json", size: 200, duration_ms: 88,
      req_headers: { Host: "api.b.com" }, resp_headers: {}, failed: "" },
  ];
}

function makeDom(statusObj) {
  const vc = new VirtualConsole();
  const errs = [];
  vc.on("jsdomError", e => errs.push(e.message));
  const dom = new JSDOM(html, {
    runScripts: "outside-only", url: "https://example.test/", virtualConsole: vc,
    beforeParse(w) {
      w.__sniffStatus = statusObj;
      w.__wsInstances = [];
      w.WebSocket = class {
        constructor(url) { this.url = url; this.readyState = 1; w.__wsInstances.push(this); }
        close() { this.readyState = 3; if (this.onclose) this.onclose(); }
        send() {}
        emit(msg) { if (this.onmessage) this.onmessage({ data: JSON.stringify(msg) }); }
      };
      w.URL.createObjectURL = () => "blob:test";
      w.URL.revokeObjectURL = () => {};
      w.__anchorClicks = [];
      w.HTMLAnchorElement.prototype.click = function () { w.__anchorClicks.push({ download: this.download, href: this.href }); };
      w.alert = () => {};
      w.open = () => ({});
      w.__fetchCalls = [];
      w.fetch = async (url, options) => {
        w.__fetchCalls.push({ url: String(url), options: options || {} });
        const u = String(url);
        let data = {};
        if (u.indexOf("/api/sniff/status") >= 0) data = w.__sniffStatus || { enabled: true, subscriptions: 2, records: 3 };
        else if (u.indexOf("/api/sniff/body/") >= 0) data = { seq: 1, request: "req-body", response: "resp-body", error: "" };
        else if (u.indexOf("/api/sniff/rows") >= 0) data = { total: 3, matched: 3, filtered: 0, rows: sampleRows(), stats: { by_type: { document: 1, image: 1, xhr: 1 } }, filters: {} };
        else if (u.indexOf("/api/sniff/filters") >= 0 && options && options.method === "POST") data = { filters: {} };
        else if (u.indexOf("/api/sniff/clear") >= 0) data = { cleared: 3 };
        else if (u.indexOf("/api/sniff/enable") >= 0) data = { enabled: true };
        else if (u.indexOf("/api/sniff/har") >= 0) data = { log: { version: "1.2", pages: [], entries: [] } };
        else if (u.indexOf("/api/forensics/collect") >= 0) data = { ok: true, pack: { id: "f1234567890abcdef1234" } };
        else if (u.indexOf("/api/forensics/") >= 0) data = { id: "f1234567890abcdef1234", counts: { requests: 1 }, requests: [] };
        else if (u.indexOf("/api/forensics") >= 0) data = { enabled: true, packs: [
          { id: "f1234567890abcdef1234", created_iso: "2026-12-25T00:00:00.000Z", level: "incident",
            reason: "schedule.fail", title: "定时任务失败", error: "boom", bytes: 512,
            counts: { requests: 3 } }
        ] };
        return { ok: true, status: 200, json: async () => data };
      };
      w.setInterval = () => 0;
      w.clearInterval = () => {};
    }
  });
  dom.window.eval(sharedJs);
  dom.window.eval(sniffJs);
  dom.window.__errs = errs;
  return dom.window;
}

function pushSnapshot(w) {
  const rows = sampleRows();
  w.__wsInstances[0].emit({
    type: "snapshot",
    data: {
      total: 3, matched: 3, filtered: 0, rows: rows,
      stats: { total: 3, filtered: 0, by_type: { document: 1, image: 1, xhr: 1 }, by_status: { "200": 2, "404": 1 }, by_instance: {} },
      filters: { hide_types: [], hide_status: [], hide_keywords: [], hide_regex: "", only_keywords: [] },
    }
  });
}

(async function run() {
  console.log("[DOM] 页面结构");
  {
    const w = makeDom();
    const ids = ["engineState", "btnToggle", "btnClear", "btnExport", "btnFilter", "fInst", "fTab", "fType", "fStatus", "fMethod", "fKw", "fHidden", "reqBody", "empty", "detailPanel", "filterBox", "stats", "btnLocate", "btnBack"];
    ids.forEach(id => ok(!!w.document.getElementById(id), "存在 #" + id));
    ok(html.includes('name="viewport"'), "声明移动端 viewport");
    ok(html.includes("max-width: 860px") && html.includes("max-width: 560px"),
       "具备平板/手机双断点响应式规则");
    ok(html.includes("/static/theme-vars.css"), "接入语义主题变量");
    eq(w.__errs.length, 0, "加载无 JS 异常");
    w.close();
  }

  console.log("[状态栏] 共享/回退连接信息");
  {
    const w = makeDom({ enabled: true, shared_enabled: true, shared_links: 1,
                        shared_sessions: 3, cdp_connections: 1, subscriptions: 0, records: 3 });
    await sleep(10);
    const txt = w.document.getElementById("engineState").textContent;
    ok(txt.indexOf("3") >= 0 && txt.indexOf("1") >= 0, "共享模式显示「3 标签 / 1 条连接」");
    eq(w.__errs.length, 0, "共享状态栏无异常");
    w.close();
  }
  {
    const w = makeDom();
    await sleep(10);
    const txt = w.document.getElementById("engineState").textContent;
    ok(txt.indexOf("个订阅") >= 0, "回退模式显示「N 个订阅」");
    w.close();
  }

  console.log("[WS] snapshot 渲染");
  {
    const w = makeDom();
    pushSnapshot(w);
    eq(w.document.querySelectorAll("#reqBody tr").length, 3, "渲染 3 行请求");
    ok(w.document.getElementById("stats").textContent.indexOf("总请求") >= 0, "统计含总请求");
    ok(w.document.getElementById("stats").textContent.indexOf("已隐藏") >= 0, "统计含已隐藏");
    ok(w.document.getElementById("empty").style.display === "none", "有数据时隐藏空提示");
    eq(w.__errs.length, 0, "snapshot 渲染无异常");
    w.close();
  }

  console.log("[WS] row 增量 / cleared 清空");
  {
    const w = makeDom();
    pushSnapshot(w);
    w.__wsInstances[0].emit({ type: "row", data: Object.assign({}, sampleRows()[0], { seq: 4, url: "https://new.com/x" }) });
    await sleep(30); // WS 帧按 16ms 合批渲染
    eq(w.document.querySelectorAll("#reqBody tr").length, 4, "row 增量后 4 行");
    w.__wsInstances[0].emit({ type: "cleared", data: { count: 4 } });
    eq(w.document.querySelectorAll("#reqBody tr").length, 0, "cleared 后 0 行");
    eq(w.__errs.length, 0, "增量/清空无异常");
    w.close();
  }

  console.log("[WS] row_update 合并状态 / hidden 过滤计数");
  {
    const w = makeDom();
    pushSnapshot(w);
    const base = Object.assign({}, sampleRows()[0], { seq: 5, url: "https://new.com/a.js", type: "script", hidden: false });
    w.__wsInstances[0].emit({ type: "row", data: base });
    await sleep(30);
    eq(w.document.querySelectorAll("#reqBody tr").length, 4, "新骨架行入列");
    // 完成帧带状态/大小/耗时，按 seq 合并而非追加
    w.__wsInstances[0].emit({ type: "row_update", data: Object.assign({}, base, { status: 200, size: 2048, duration_ms: 42 }) });
    await sleep(30);
    eq(w.document.querySelectorAll("#reqBody tr").length, 4, "row_update 不产生重复行");
    const cell = w.document.querySelector('#reqBody tr[data-seq="5"] .s');
    ok(cell && cell.textContent.indexOf("200") >= 0, "row_update 后状态显示 200");
    // 隐藏行：计入「已隐藏」但不进列表
    w.__wsInstances[0].emit({ type: "row", data: Object.assign({}, base, { seq: 6, url: "https://new.com/x.png", type: "image", hidden: true }) });
    await sleep(30);
    eq(w.document.querySelectorAll("#reqBody tr").length, 4, "hidden 行不进列表");
    ok(w.document.getElementById("stats").textContent.indexOf("已隐藏") >= 0, "统计条仍含已隐藏");
    eq(w.__errs.length, 0, "row_update/hidden 无异常");
    w.close();
  }

  console.log("[WS] 同 seq 重复帧幂等（重定向/重连）");
  {
    const w = makeDom();
    pushSnapshot(w);
    const row = Object.assign({}, sampleRows()[0], { seq: 9, url: "https://dup.com/" });
    w.__wsInstances[0].emit({ type: "row", data: row });
    w.__wsInstances[0].emit({ type: "row", data: Object.assign({}, row, { url: "https://dup.com/final" }) });
    await sleep(30);
    eq(w.document.querySelectorAll("#reqBody tr").length, 4, "同 seq 两帧只保留 1 行");
    // 「总请求」= 快照 3 + 实时 1 = 4，不应因重复帧变成 5
    const stats = w.document.getElementById("stats").textContent;
    ok(stats.indexOf("总请求") >= 0, "统计条存在");
    eq(w.__errs.length, 0, "幂等无异常");
    w.close();
  }

  console.log("[筛选] 客户端多维过滤");
  {
    const w = makeDom();
    pushSnapshot(w);
    function set(id, v) { w.document.getElementById(id).value = v; }
    function count() { return w.document.querySelectorAll("#reqBody tr").length; }
    set("fType", "image"); w.document.getElementById("btnApply").click();
    eq(count(), 1, "按类型 image 筛出 1 行");
    set("fType", ""); set("fStatus", "4xx"); w.document.getElementById("btnApply").click();
    eq(count(), 1, "按状态 4xx 筛出 1 行");
    set("fStatus", ""); set("fKw", "logo"); w.document.getElementById("btnApply").click();
    eq(count(), 1, "按关键字 logo 筛出 1 行");
    set("fKw", ""); set("fInst", "浏览器B"); w.document.getElementById("btnApply").click();
    eq(count(), 1, "按实例 浏览器B 筛出 1 行");
    set("fInst", ""); set("fMethod", "POST"); w.document.getElementById("btnApply").click();
    eq(count(), 1, "按方法 POST 筛出 1 行");
    set("fMethod", "");
    w.document.getElementById("btnReset").click();
    eq(count(), 3, "重置后恢复 3 行");
    eq(w.__errs.length, 0, "筛选无异常");
    w.close();
  }

  console.log("[详情] 展开与按需拉 Body");
  {
    const w = makeDom();
    pushSnapshot(w);
    w.__sniff.select(1);
    ok(w.document.getElementById("detailPanel").classList.contains("open"), "详情面板打开");
    ok(w.document.getElementById("detailBody").textContent.indexOf("https://a.com/index.html") >= 0, "概览显示 URL");
    w.document.querySelector('.detail-tabs button[data-tab="reqh"]').click();
    ok(w.document.getElementById("detailBody").textContent.indexOf("Host: a.com") >= 0, "请求头 tab 显示 Host");
    w.document.querySelector('.detail-tabs button[data-tab="body"]').click();
    await sleep(40);
    ok(w.document.getElementById("detailBody").textContent.indexOf("resp-body") >= 0, "内容 tab 按需拉响应体");
    ok(w.__fetchCalls.some(c => c.url.indexOf("/api/sniff/body/1") >= 0), "调用 /api/sniff/body/1");
    eq(w.__errs.length, 0, "详情无异常");
    w.close();
  }

  console.log("[过滤计数] 隐藏但统计");
  {
    const w = makeDom();
    pushSnapshot(w);
    // 通过 WS filters 消息更新规则，再发带 filtered 的 snapshot
    w.__wsInstances[0].emit({ type: "filters", data: { filters: { hide_types: ["image"], hide_status: [], hide_keywords: [], hide_regex: "", only_keywords: [] } } });
    await sleep(20);
    ok(w.__fetchCalls.some(c => c.url.indexOf("/api/sniff/rows") >= 0), "过滤规则变更后重新查询服务端统计");
    eq(w.__errs.length, 0, "过滤计数无异常");
    w.close();
  }

  console.log("[清空] 二次确认");
  {
    const w = makeDom();
    pushSnapshot(w);
    const btn = w.document.getElementById("btnClear");
    btn.click();
    ok(btn.textContent.indexOf("再点一次确认清空") >= 0, "首次点击进入待确认态");
    ok(!w.__fetchCalls.some(c => c.url.indexOf("/api/sniff/clear") >= 0), "首次点击不发送清空请求");
    btn.click();
    await sleep(20);
    ok(w.__fetchCalls.some(c => c.url.indexOf("/api/sniff/clear") >= 0), "第二次点击才发送清空请求");
    eq(btn.textContent, "清空", "清空后按钮文案恢复");
    eq(w.__errs.length, 0, "二次确认无异常");
    w.close();
  }

  console.log("[脱敏] 敏感头开关与保存");
  {
    const w = makeDom();
    pushSnapshot(w);
    ok(!!w.document.getElementById("fRedact"), "存在 #fRedact 开关");
    eq(w.document.getElementById("fRedact").checked, true, "默认开启脱敏");
    w.__wsInstances[0].emit({ type: "filters", data: { filters: { hide_types: [], hide_status: [], hide_keywords: [], hide_regex: "", only_keywords: [], redact_headers: false } } });
    await sleep(20);
    w.document.getElementById("btnFilter").click();
    eq(w.document.getElementById("fRedact").checked, false, "规则关闭时开关同步为未勾选");
    w.document.getElementById("fRedact").checked = true;
    w.document.getElementById("btnSaveFilter").click();
    await sleep(20);
    const post = w.__fetchCalls.filter(c => c.url.indexOf("/api/sniff/filters") >= 0 && c.options && c.options.method === "POST").pop();
    ok(!!post && String(post.options.body).indexOf('"redact_headers":true') >= 0, "保存规则携带 redact_headers 开关");
    eq(w.__errs.length, 0, "脱敏开关无异常");
    w.close();
  }

  console.log("[HAR] 导出按钮与请求参数");
  {
    const w = makeDom();
    pushSnapshot(w);
    const btn = w.document.getElementById("btnExportHar");
    ok(!!btn, "存在 #btnExportHar 导出 HAR 按钮");
    w.document.getElementById("fType").value = "xhr";
    btn.click();
    await sleep(30);
    const call = w.__fetchCalls.filter(c => c.url.indexOf("/api/sniff/har") >= 0).pop();
    ok(!!call, "点击后请求 /api/sniff/har");
    ok(call && call.url.indexOf("type=xhr") >= 0, "HAR 导出携带当前筛选条件");
    const dl = w.__anchorClicks.filter(x => String(x.download).endsWith(".har")).pop();
    ok(!!dl, "触发 .har 文件下载");
    eq(w.__errs.length, 0, "HAR 导出无异常");
    w.close();
  }

  console.log("[HAR] 内联响应体开关");
  {
    const w = makeDom();
    pushSnapshot(w);
    const cb = w.document.getElementById("harBodies");
    ok(!!cb, "存在 #harBodies 勾选框");
    eq(cb.checked, false, "默认不内联响应体");
    cb.checked = true;
    w.document.getElementById("btnExportHar").click();
    await sleep(30);
    const call = w.__fetchCalls.filter(c => c.url.indexOf("/api/sniff/har") >= 0).pop();
    ok(!!call && call.url.indexOf("bodies=1") >= 0, "勾选后导出携带 bodies=1");
    eq(w.__errs.length, 0, "内联导出无异常");
    w.close();
  }

  console.log("[详情] JSON 美化 / 复制 / 下载");
  {
    const w = makeDom();
    // 让 /body 返回可解析 JSON
    const origFetch = w.fetch;
    w.fetch = async (url, options) => {
      const u = String(url);
      w.__fetchCalls.push({ url: u, options: options || {} });
      if (u.indexOf("/api/sniff/body/") >= 0) {
        return { ok: true, status: 200, json: async () => ({ seq: 1, request: "", response: '{"a":1,"b":[2,3]}', error: "" }) };
      }
      if (u.indexOf("/api/sniff/status") >= 0) return { ok: true, status: 200, json: async () => ({ enabled: true, subscriptions: 1 }) };
      return { ok: true, status: 200, json: async () => ({}) };
    };
    let copied = "";
    Object.defineProperty(w.navigator, "clipboard", { value: { writeText: async (t) => { copied = t; } }, configurable: true });
    pushSnapshot(w);
    w.__sniff.select(1);
    w.document.querySelector('.detail-tabs button[data-tab="body"]').click();
    await sleep(40);
    const body = w.document.getElementById("detailBody").textContent;
    ok(body.indexOf('"a": 1') >= 0, "响应 JSON 自动缩进展示");
    w.document.getElementById("btnCopyDetail").click();
    await sleep(10);
    ok(copied.indexOf('"a": 1') >= 0, "复制按钮写入当前详情文本");
    ok(w.document.getElementById("btnCopyDetail").textContent === "已复制", "复制后按钮回显已复制");
    w.document.getElementById("btnDownloadDetail").click();
    const dl2 = w.__anchorClicks.filter(x => String(x.download).indexOf("sniff-detail-1") >= 0).pop();
    ok(!!dl2, "下载按钮导出详情文本文件");
    eq(w.__errs.length, 0, "详情复制下载无异常");
    w.close();
  }

  console.log("[WS] 突发帧合批渲染");
  {
    const w = makeDom();
    pushSnapshot(w);
    for (let i = 10; i < 30; i++) {
      w.__wsInstances[0].emit({ type: "row", data: Object.assign({}, sampleRows()[0], { seq: i, url: "https://burst.com/" + i }) });
    }
    await sleep(40);
    eq(w.document.querySelectorAll("#reqBody tr").length, 23, "20 条突发帧全部入列（合并渲染）");
    eq(w.__errs.length, 0, "突发帧无异常");
    w.close();
  }

  console.log("[P1-2] 状态色块文字标签 / 筛选 chip 条 / 密度切换");
  {
    const w = makeDom();
    pushSnapshot(w);
    ok(!!w.document.getElementById("activeFilters"), "存在 #activeFilters 筛选条件条");
    ok(!!w.document.getElementById("btnDensity"), "存在 #btnDensity 密度切换按钮");
    const cells = Array.from(w.document.querySelectorAll("#reqBody td.s"));
    eq(cells.length, 3, "状态列渲染 3 行");
    ok(cells[0].textContent.indexOf("成功") >= 0, "2xx 显示「成功」文字标签");
    ok(cells[2].textContent.indexOf("请求错") >= 0, "4xx 显示「请求错」文字标签");

    // 组合筛选 → chip 与实际条件一致
    w.document.getElementById("fInst").value = "浏览器B";
    w.document.getElementById("fType").value = "xhr";
    w.document.getElementById("fKw").value = "login";
    w.document.getElementById("fHidden").checked = true;
    w.document.getElementById("btnApply").click();
    const af = w.document.getElementById("activeFilters");
    ok(af.textContent.indexOf("浏览器B") >= 0, "chip 显示实例条件");
    ok(af.textContent.indexOf("xhr") >= 0, "chip 显示类型条件");
    ok(af.textContent.indexOf("login") >= 0, "chip 显示关键字条件");
    ok(af.textContent.indexOf("显示已隐藏") >= 0, "chip 显示已隐藏条件");
    ok(!!w.document.getElementById("btnClearFilters"), "存在一键重置按钮");
    const shown = w.document.querySelectorAll("#reqBody tr").length;
    eq(shown, 1, "组合筛选命中 1 条请求");

    // 点击单个 chip 的 × 移除该条件
    af.querySelector('button[data-cf="type"]').click();
    eq(w.document.getElementById("fType").value, "", "移除类型 chip 后类型条件清空");
    ok(w.document.getElementById("activeFilters").textContent.indexOf("xhr") < 0, "chip 条同步移除类型项");

    // 一键重置
    w.document.getElementById("btnClearFilters").click();
    eq(w.document.getElementById("fInst").value, "", "一键重置清空实例");
    eq(w.document.getElementById("fKw").value, "", "一键重置清空关键字");
    eq(w.document.getElementById("fHidden").checked, false, "一键重置取消显示已隐藏");
    eq(w.document.getElementById("activeFilters").textContent, "", "一键重置后 chip 条为空");

    // 密度切换与持久化
    ok(w.document.body.classList.contains("density-comfort"), "默认舒适密度");
    eq(w.document.getElementById("btnDensity").textContent, "舒适", "按钮显示当前密度");
    w.document.getElementById("btnDensity").click();
    ok(w.document.body.classList.contains("density-compact"), "点击切换为紧凑密度");
    eq(w.localStorage.getItem("cdpManagerSniffDensity"), "compact", "密度偏好写入 localStorage");
    eq(w.document.getElementById("btnDensity").textContent, "紧凑", "按钮显示紧凑");
    w.document.getElementById("btnDensity").click();
    ok(w.document.body.classList.contains("density-comfort"), "再点恢复舒适密度");
    eq(w.localStorage.getItem("cdpManagerSniffDensity"), "comfort", "偏好同步更新");

    // 只读提示 chip（过滤规则数量 / 未脱敏）可打开过滤规则面板
    w.__wsInstances[0].emit({
      type: "filters",
      data: { filters: { hide_types: ["image"], hide_status: [], hide_keywords: [], hide_regex: "", only_keywords: [], redact_headers: false } }
    });
    await sleep(20);
    const ro = w.document.querySelectorAll(".fchip.ro[data-open-filters]");
    ok(ro.length >= 2, "过滤规则与未脱敏显示为只读提示 chip");
    ro[0].click();
    eq(w.document.getElementById("filterBox").style.display, "block", "点击提示 chip 打开过滤规则面板");
    eq(w.__errs.length, 0, "P1-2 交互无异常");
    w.close();
  }

  console.log("[P1-3] 会话取证包弹窗");
  {
    const w = makeDom();
    pushSnapshot(w);
    ["btnForensics", "forensicsBox", "forensicsList", "btnForensicsCollect", "btnCloseForensics"].forEach(id =>
      ok(!!w.document.getElementById(id), "存在 #" + id));
    eq(w.document.getElementById("forensicsBox").style.display, "none", "弹窗默认隐藏");
    w.document.getElementById("btnForensics").click();
    await sleep(30);
    eq(w.document.getElementById("forensicsBox").style.display, "block", "点击后打开弹窗");
    ok(w.__fetchCalls.some(c => c.url === "/api/forensics"), "打开时加载取证包列表");
    const list = w.document.getElementById("forensicsList");
    ok(list.textContent.indexOf("定时任务失败") >= 0, "列表显示包标题");
    ok(list.textContent.indexOf("失败全量") >= 0, "显示失败分级标签");
    ok(list.textContent.indexOf("3 请求") >= 0, "显示请求数统计");
    const dl = list.querySelector("[data-f-download]");
    ok(!!dl, "存在下载按钮");
    dl.click();
    await sleep(30);
    ok(w.__fetchCalls.some(c => c.url.indexOf("/api/forensics/f1234567890abcdef1234") >= 0 && !c.options.method), "下载先取包详情");
    ok(w.__anchorClicks.some(x => String(x.download).endsWith(".json")), "触发 .json 下载");
    const del = list.querySelector("[data-f-delete]");
    del.click();
    await sleep(30);
    ok(!w.__fetchCalls.some(c => c.url.indexOf("/api/forensics/f1234567890abcdef1234") >= 0 && c.options.method === "DELETE"),
      "删除先二次确认，确认前不发 DELETE");
    const dlgBtn = w.document.querySelector(".cdmp-dlg-mask .cdmp-dlg-ops button.danger");
    ok(!!dlgBtn, "删除弹出统一风格确认框（危险按钮）");
    if (dlgBtn) dlgBtn.click();
    await sleep(30);
    ok(w.__fetchCalls.some(c => c.url.indexOf("/api/forensics/f1234567890abcdef1234") >= 0 && c.options.method === "DELETE"), "确认后删除调用 DELETE");
    ok(!w.document.querySelector(".cdmp-dlg-mask"), "确认后关闭弹窗");
    w.document.getElementById("btnForensicsCollect").click();
    await sleep(30);
    const post = w.__fetchCalls.filter(c => c.url.indexOf("/api/forensics/collect") >= 0).pop();
    ok(!!post && String(post.options.body).indexOf('"reason":"manual"') >= 0, "采集当前筛选发送 manual 请求");
    w.document.getElementById("btnCloseForensics").click();
    eq(w.document.getElementById("forensicsBox").style.display, "none", "关闭按钮隐藏弹窗");
    eq(w.__errs.length, 0, "取证包弹窗无 JS 异常");
    w.close();
  }

  console.log("[第七轮] 脱敏即时保存 / 关键字防抖 / 取证包时间与大小 / Esc 关闭");
  {
    const w = makeDom();
    pushSnapshot(w);
    await sleep(20);
    ok(!!w.document.querySelector("header .theme-tgl[data-theme-toggle]"), "顶栏存在一键深/浅切换按钮");
    // 脱敏开关：此前要开过滤规则面板点保存才生效，现在勾选即保存并提示
    const cb = w.document.getElementById("fRedact");
    const before = w.__fetchCalls.length;
    cb.checked = false;
    cb.dispatchEvent(new w.Event("change"));
    await sleep(40);
    const post = w.__fetchCalls.slice(before).find(c => c.url.indexOf("/api/sniff/filters") >= 0 && c.options.method === "POST");
    ok(!!post, "切换脱敏开关立即提交过滤规则");
    ok(!!post && JSON.parse(post.options.body).filters.redact_headers === false, "提交 redact_headers=false");
    const t = w.document.getElementById("cdmpSharedToast");
    ok(!!t && t.className.indexOf("warn") >= 0, "关闭脱敏给出黄色警告 Toast");
    ok(!!w.document.getElementById("cdmpSharedToast") && w.document.getElementById("cdmpSharedToast").textContent.indexOf("已关闭脱敏") >= 0,
      "警告文案说明会显示原始 Cookie / Authorization");
    eq(cb.checked, false, "保存成功后开关保持未勾选");

    // 关键字输入防抖：连续输入只在停顿后打一次接口
    const kw = w.document.getElementById("fKw");
    const rowsReq = () => w.__fetchCalls.filter(c => c.url.indexOf("/api/sniff/rows") >= 0).length;
    const n0 = rowsReq();
    kw.value = "a"; kw.dispatchEvent(new w.Event("input"));
    kw.value = "ab"; kw.dispatchEvent(new w.Event("input"));
    await sleep(80);
    eq(rowsReq(), n0, "防抖窗口内不发请求");
    await sleep(320);
    eq(rowsReq(), n0 + 1, "停顿后只刷新一次");

    // 取证包：大小格式化、本地时间、Esc 关闭
    w.document.getElementById("btnForensics").click();
    await sleep(40);
    const listTxt = w.document.getElementById("forensicsList").textContent;
    ok(listTxt.indexOf("512B") >= 0, "取证包大小自动格式化为 512B（不再显示 512 B）");
    ok(listTxt.indexOf("T00:00:00") < 0, "取证包时间不再直接截取 UTC ISO 字符串");
    w.document.dispatchEvent(new w.KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    await sleep(10);
    eq(w.document.getElementById("forensicsBox").style.display, "none", "Esc 关闭取证包弹窗");
    eq(w.__errs.length, 0, "第七轮交互无 JS 异常");
    w.close();
  }

  console.log(`\n全局抓包页测试：${passed} 通过 / ${failed} 失败`);
  process.exit(failed ? 1 : 0);
})();
