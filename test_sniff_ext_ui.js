/**
 * 第九轮：抓包页扩展能力回归（jsdom）。
 * 覆盖：来源/标签筛选、服务端分页、窗口化渲染、标签备注保存、单条重放、
 *       差异对比、快照保存/加载/删除、WS 帧弹窗、错误聚合与慢请求分析、耗时瀑布 tab。
 * 运行：node test_sniff_ext_ui.js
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

const T0 = 1700000000000;
function baseRow(seq, url, extra) {
  return Object.assign({
    seq, ts: T0 + seq * 1000, sid: "s1", inst: "浏览器A", tid: "t1", tab_title: "首页", tab_url: "http://a/",
    method: "GET", url, status: 200, status_text: "OK", type: "xhr", mime: "application/json",
    size: 100 + seq, duration_ms: 10 + seq, req_headers: { Host: "a.com" }, resp_headers: {},
    failed: "", origin: "page", frame_url: "", post_data: "", timings: {},
  }, extra || {});
}

function basicRows() {
  return [
    baseRow(1, "https://a.com/index.html", {
      timings: { dns: 5, connect: 10, ssl: 6, send: 2, wait: 40, ttfb: 58, receive: 60, total: 121 } }),
    baseRow(2, "https://frame/x", { origin: "iframe", frame_url: "https://frame/", method: "POST" }),
    baseRow(3, "https://worker/y", { origin: "worker", frame_url: "https://worker.js", duration_ms: 0 }),
  ];
}

function manyRows() {
  const out = [];
  for (let i = 1; i <= 250; i++) {
    out.push(baseRow(i, "https://a.com/r/" + i, {
      origin: i === 1 ? "iframe" : i === 2 ? "worker" : "page",
      frame_url: i === 1 ? "https://frame/" : "",
    }));
  }
  return out;
}

const SNAP_ID = "s0123456789abcdef";

function makeDom(opts) {
  opts = opts || {};
  const vc = new VirtualConsole();
  const errs = [];
  vc.on("jsdomError", e => errs.push(e.message));
  const dataset = opts.mode === "many" ? manyRows() : basicRows();
  const dom = new JSDOM(html, {
    runScripts: "outside-only", url: "https://example.test/", virtualConsole: vc,
    beforeParse(w) {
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
      w.__state = { tags: {}, snapshots: [{ id: SNAP_ID, name: "现场A", created_ts: 1700000000, count: 2, bytes: 1024 }], wsOffset: 0 };
      w.fetch = async (url, options) => {
        const u = String(url);
        const method = (options && options.method) || "GET";
        w.__fetchCalls.push({ url: u, method, options: options || {} });
        const qs = new URLSearchParams(u.indexOf("?") >= 0 ? u.slice(u.indexOf("?") + 1) : "");
        let data = {};
        if (u.indexOf("/api/sniff/status") >= 0) data = { enabled: true, subscriptions: 1, records: dataset.length };
        else if (u.indexOf("/api/sniff/tags") >= 0) {
          if (method === "POST") {
            const body = JSON.parse(options.body);
            const item = { tag: body.tag || "", note: body.note || "", star: !!body.star, updated: 1 };
            if (item.tag || item.note || item.star) w.__state.tags[String(body.seq)] = item;
            else delete w.__state.tags[String(body.seq)];
            data = { ok: true, seq: body.seq, item: (item.tag || item.note || item.star) ? item : null };
          } else if (method === "DELETE") {
            delete w.__state.tags[u.split("/").pop()];
            data = { ok: true, removed: true };
          } else data = { items: w.__state.tags };
        } else if (u.indexOf("/api/sniff/rows") >= 0) {
          const offset = parseInt(qs.get("offset") || "0", 10) || 0;
          const limit = parseInt(qs.get("limit") || "200", 10) || 200;
          const origin = qs.get("origin") || "";
          const tag = (qs.get("tag") || "").toLowerCase();
          let filtered = dataset;
          if (origin) filtered = filtered.filter(r => r.origin === origin);
          if (tag) {
            filtered = filtered.filter(r => {
              const t = w.__state.tags[String(r.seq)] || {};
              return ((t.tag || "") + " " + (t.note || "")).toLowerCase().indexOf(tag) >= 0;
            });
          }
          data = { total: dataset.length, matched: filtered.length, filtered: 0,
                   rows: filtered.slice(offset, offset + limit), stats: { by_type: {} }, filters: {} };
        } else if (u.indexOf("/api/sniff/body/") >= 0) data = { seq: 1, request: "", response: "resp-body", error: "" };
        else if (u.indexOf("/api/sniff/replay") >= 0) data = { ok: true, seq: 2, method: "GET", url: "https://frame/x", elapsed_ms: 30,
          result: { ok: true, status: 200, statusText: "OK", url: "https://frame/x", headers: {}, bytes: 8,
                    text: '{"ok":1}', truncated: false, duration_ms: 12 } };
        else if (u.indexOf("/api/sniff/compare") >= 0) data = { same: false,
          a_label: "#1 GET https://a.com/index.html", b_label: "#2 POST https://frame/x",
          scalars: [{ field: "method", a: "GET", b: "POST", same: false }, { field: "url", a: "u1", b: "u2", same: false }],
          headers: { only_a: ["x-a"], only_b: ["x-b"], changed: [], same: false },
          body: { a_source: "body_text", b_source: "body_text", a_len: 3, b_len: 3, a_sha: "aa", b_sha: "bb",
                  same: true, diff: [], truncated: false } };
        else if (u.indexOf("/api/sniff/ws/clear") >= 0) { w.__state.wsOffset = 0; data = { ok: true, cleared: 2 }; }
        else if (u.indexOf("/api/sniff/ws") >= 0) {
          const dir = qs.get("dir") || "";
          const offset = parseInt(qs.get("offset") || "0", 10) || 0;
          const all = [
            { seq: 11, ts: T0, sid: "s1", tid: "t1", rid: "w1", dir: "sent", opcode: "1", len: 20, payload: "hello Bearer ***", truncated: false, error: "" },
            { seq: 12, ts: T0 + 1, sid: "s1", tid: "t1", rid: "w1", dir: "recv", opcode: "1", len: 30, payload: '{"password":"***"}', truncated: false, error: "" },
            { seq: 13, ts: T0 + 2, sid: "s1", tid: "t1", rid: "w1", dir: "recv", opcode: "1", len: 5, payload: "pong", truncated: false, error: "" },
          ];
          const list = dir ? all.filter(f => f.dir === dir) : all;
          data = { frames: list.slice(offset, offset + 2), total: 3, matched: list.length, offset, limit: 2,
                   stats: { total: 3, matched: list.length, connections: 1, sent: 1, recv: 2 }, connections: [] };
        } else if (u.indexOf("/api/sniff/errors") >= 0) data = { total: 2, groups: [
          { key: "http:500", label: "HTTP 500", count: 2, bytes: 2048, methods: { GET: 2 }, types: { xhr: 2 },
            sample: { seq: 2, url: "https://a.com/err" } }] };
        else if (u.indexOf("/api/sniff/slow") >= 0) data = { threshold_ms: parseInt(qs.get("ms") || "1000", 10), total: 1,
          rows: [baseRow(1, "https://a.com/slow", { duration_ms: 1500 })] };
        else if (u.indexOf("/api/sniff/snapshots") >= 0) {
          if (method === "POST") {
            const body = JSON.parse(options.body);
            w.__state.snapshots.push({ id: "s" + "f".repeat(16), name: body.name, created_ts: 1700000100, count: 2, bytes: 2048 });
            data = { ok: true, id: "s" + "f".repeat(16), name: body.name, count: 2, bytes: 2048 };
          } else if (method === "DELETE") {
            const id = u.split("/").pop();
            w.__state.snapshots = w.__state.snapshots.filter(s => s.id !== id);
            data = { ok: true, removed: true };
          } else if (u.indexOf("/api/sniff/snapshots/") >= 0) {
            data = { id: SNAP_ID, name: "现场A", count: 2, total: 3,
                     rows: [baseRow(1, "https://snap/a", { tag: "登录", note: "快照备注", star: true }), baseRow(2, "https://snap/b")] };
          } else data = { snapshots: w.__state.snapshots.slice(), limits: { max: 20, bytes: 8388608 } };
        } else if (u.indexOf("/api/sniff/filters") >= 0) data = { filters: {} };
        else if (u.indexOf("/api/sniff/har") >= 0) data = { log: { version: "1.2", pages: [], entries: [] } };
        else if (u.indexOf("/api/forensics") >= 0) data = { enabled: true, packs: [] };
        return { ok: true, status: 200, json: async () => data };
      };
      w.setInterval = () => 0;
      w.clearInterval = () => {};
    },
  });
  dom.window.eval(sharedJs);
  dom.window.eval(sniffJs);
  dom.window.__errs = errs;
  return dom.window;
}

function pushSnapshot(w, rows) {
  w.__wsInstances[0].emit({
    type: "snapshot",
    data: {
      total: rows.length, matched: rows.length, filtered: 0, rows: rows.map(r => Object.assign({}, r)),
      stats: { total: rows.length, filtered: 0, by_type: {}, by_status: {}, by_instance: {} },
      filters: { hide_types: [], hide_status: [], hide_keywords: [], hide_regex: "", only_keywords: [] },
    },
  });
}
function rowsCalls(w) { return w.__fetchCalls.filter(c => c.url.indexOf("/api/sniff/rows") >= 0); }
function lastRowsCall(w) { const a = rowsCalls(w); return a[a.length - 1]; }
function dataRowCount(w) { return w.document.querySelectorAll("#reqBody tr[data-seq]").length; }
function confirmDlg(w) { return w.document.querySelector(".cdmp-dlg"); }
function clickDlgOk(w) { const b = w.document.querySelector(".cdmp-dlg .ok, .cdmp-dlg .danger"); if (b) b.click(); }

(async function run() {
  console.log("[结构] 第九轮新增控件");
  {
    const w = makeDom();
    ["btnSnapshots", "btnAnalyze", "btnWs", "fOrigin", "fTag", "pgPrev", "pgNext", "pgSize", "pgJump", "pgGo",
     "pgInfo", "btnReplay", "btnCompare", "compareHint", "tagInput", "noteInput", "tagStar", "btnSaveTag",
     "wsBox", "snapBox", "analyzeBox", "compareBox", "wsList", "snapList", "analyzeBody", "compareBody"]
      .forEach(id => ok(!!w.document.getElementById(id), "存在 #" + id));
    ok(!!w.document.querySelector('.detail-tabs button[data-tab="timeline"]'), "详情提供耗时瀑布 tab");
    ok(html.indexOf('id="fOrigin"') >= 0 && html.indexOf('value="iframe"') >= 0 && html.indexOf('value="worker"') >= 0, "来源筛选项含 page/iframe/worker");
    ok(html.indexOf('id="pgSize"') >= 0 && html.indexOf('value="100"') >= 0, "分页每页条数含 100 档位");
    await sleep(30);
    eq(w.__errs.length, 0, "加载无 JS 异常");
    w.close();
  }

  console.log("[分页] 服务端 offset/limit 翻页");
  {
    const w = makeDom({ mode: "many" });
    await sleep(30);
    w.document.getElementById("btnApply").click();
    await sleep(50);
    let call = lastRowsCall(w);
    ok(!!call && call.url.indexOf("limit=200") >= 0 && call.url.indexOf("offset=0") >= 0, "首页请求带 limit=200&offset=0");
    eq(dataRowCount(w), 200, "首页渲染 200 行");
    eq(w.document.getElementById("pgInfo").textContent, "1 / 2", "页码显示 1 / 2");
    eq(w.document.getElementById("pgPrev").disabled, true, "首页禁用上一页");
    eq(w.document.getElementById("pgNext").disabled, false, "首页可点下一页");
    w.document.getElementById("pgNext").click();
    await sleep(50);
    call = lastRowsCall(w);
    ok(!!call && call.url.indexOf("offset=200") >= 0, "下一页请求 offset=200");
    eq(dataRowCount(w), 50, "第二页渲染 50 行");
    eq(w.document.getElementById("pgInfo").textContent, "2 / 2", "页码显示 2 / 2");
    eq(w.document.getElementById("pgNext").disabled, true, "末页禁用下一页");
    ok(w.document.getElementById("rowInfo").textContent.indexOf("50 / 250") >= 0, "行信息显示「50 / 250」");
    // 切换每页 100 条：回到第 1 页，总页数变 3
    const ps = w.document.getElementById("pgSize");
    ps.value = "100";
    ps.dispatchEvent(new w.Event("change"));
    await sleep(50);
    call = lastRowsCall(w);
    ok(!!call && call.url.indexOf("limit=100") >= 0 && call.url.indexOf("offset=0") >= 0, "每页 100 条重新请求首页");
    eq(w.document.getElementById("pgInfo").textContent, "1 / 3", "每页 100 条时共 3 页");
    // 跳页输入越界值被夹到末页（每页 100 条共 3 页，输入 99 → 第 3 页）
    w.document.getElementById("pgJump").value = "99";
    w.document.getElementById("pgGo").click();
    await sleep(60);
    eq(w.document.getElementById("pgInfo").textContent, "3 / 3", "越界跳页被夹到末页");
    eq(w.__errs.length, 0, "分页交互无异常");
    w.close();
  }

  console.log("[窗口化] 大列表只渲染可视区");
  {
    const w = makeDom({ mode: "many" });
    await sleep(30);
    const wrap = w.document.getElementById("listWrap");
    Object.defineProperty(wrap, "clientHeight", { value: 300, configurable: true });
    wrap.scrollTop = 0;
    w.document.getElementById("btnApply").click();
    await sleep(50);
    const rendered = dataRowCount(w);
    ok(rendered >= 10 && rendered <= 30, "仅渲染可视区窗口行（实际 " + rendered + " 行）");
    ok(w.document.querySelectorAll("#reqBody tr.vpad").length >= 1, "存在占位行撑起滚动高度");
    // 滚动到第 100 行附近：窗口起始 = 100 - 8，首条数据 seq 93
    wrap.scrollTop = 29 * 100;
    wrap.dispatchEvent(new w.Event("scroll"));
    await sleep(40);
    const firstSeq = w.document.querySelector("#reqBody tr[data-seq]").getAttribute("data-seq");
    eq(firstSeq, "93", "滚动后窗口首行 seq=93（100-8+1）");
    // 关闭窗口化：整页 200 行
    w.__sniffNoVirtual = true;
    w.document.getElementById("btnApply").click();
    await sleep(50);
    eq(dataRowCount(w), 200, "关闭窗口化后渲染完整 200 行");
    eq(w.__errs.length, 0, "窗口化无异常");
    w.close();
  }

  console.log("[来源筛选] 本地 + 服务端同参");
  {
    const w = makeDom();
    await sleep(30);
    const rows = basicRows();
    w.document.getElementById("fOrigin").value = "iframe";
    pushSnapshot(w, rows);
    eq(dataRowCount(w), 1, "快照按来源 iframe 本地筛出 1 行");
    const badge = w.document.querySelector("#reqBody tr[data-seq] .src-badge");
    ok(!!badge && badge.textContent === "iframe", "非 page 来源显示来源徽标");
    w.document.getElementById("fOrigin").dispatchEvent(new w.Event("change"));
    await sleep(50);
    const call = lastRowsCall(w);
    ok(!!call && call.url.indexOf("origin=iframe") >= 0, "筛选变更后服务端查询带 origin=iframe");
    eq(dataRowCount(w), 1, "服务端返回 1 行");
    // 重置恢复全部
    w.document.getElementById("btnReset").click();
    await sleep(50);
    eq(w.document.getElementById("fOrigin").value, "", "重置清空来源筛选");
    eq(dataRowCount(w), 3, "重置后显示全部 3 行");
    eq(w.__errs.length, 0, "来源筛选无异常");
    w.close();
  }

  console.log("[标签] 保存、回填、徽标与筛选");
  {
    const w = makeDom();
    await sleep(30);
    pushSnapshot(w, basicRows());
    w.__sniff.select(1);
    w.document.getElementById("tagInput").value = "登录";
    w.document.getElementById("noteInput").value = "验证码接口";
    w.document.getElementById("tagStar").checked = true;
    w.document.getElementById("btnSaveTag").click();
    await sleep(50);
    const post = w.__fetchCalls.filter(c => c.url.indexOf("/api/sniff/tags") >= 0 && c.method === "POST").pop();
    ok(!!post, "保存标签调用 POST /api/sniff/tags");
    const payload = post ? JSON.parse(post.options.body) : {};
    eq(payload.seq, 1, "标签携带 seq=1");
    eq(payload.tag, "登录", "标签携带 tag");
    eq(payload.note, "验证码接口", "标签携带 note");
    eq(payload.star, true, "标签携带 star");
    const row1 = w.document.querySelector('#reqBody tr[data-seq="1"]');
    ok(!!row1 && row1.querySelector(".tag-badge") && row1.querySelector(".tag-badge").textContent === "登录", "列表行显示标签徽标");
    ok(!!row1 && !!row1.querySelector(".tag-star"), "列表行显示星标");
    ok(w.document.getElementById("detailBody").textContent.indexOf("登录") >= 0, "详情概览同步显示标签");
    // 切换选中：编辑区回填与清空
    w.__sniff.select(2);
    eq(w.document.getElementById("tagInput").value, "", "切到无标签行时清空标签输入");
    w.__sniff.select(1);
    eq(w.document.getElementById("tagInput").value, "登录", "切回已保存行时回填标签");
    eq(w.document.getElementById("noteInput").value, "验证码接口", "切回已保存行时回填备注");
    eq(w.document.getElementById("tagStar").checked, true, "切回已保存行时回填星标");
    // 标签筛选（本地，160ms 防抖）
    const ft = w.document.getElementById("fTag");
    ft.value = "登录";
    ft.dispatchEvent(new w.Event("input"));
    await sleep(240);
    eq(dataRowCount(w), 1, "标签关键字筛选出 1 行");
    ft.value = "不存在";
    ft.dispatchEvent(new w.Event("input"));
    await sleep(240);
    eq(dataRowCount(w), 0, "无匹配标签时列表为空");
    ft.value = "";
    ft.dispatchEvent(new w.Event("input"));
    await sleep(240);
    eq(dataRowCount(w), 3, "清空标签筛选恢复 3 行");
    eq(w.__errs.length, 0, "标签交互无异常");
    w.close();
  }

  console.log("[重放] 单条请求重放");
  {
    const w = makeDom();
    await sleep(30);
    pushSnapshot(w, basicRows());
    w.__sniff.select(2);
    w.document.getElementById("btnReplay").click();
    await sleep(60);
    const post = w.__fetchCalls.filter(c => c.url.indexOf("/api/sniff/replay") >= 0).pop();
    ok(!!post && post.method === "POST", "点击重放调用 POST /api/sniff/replay");
    eq(post ? JSON.parse(post.options.body).seq : -1, 2, "重放携带选中 seq=2");
    const text = w.document.getElementById("detailBody").textContent;
    ok(text.indexOf("重放 GET https://frame/x") >= 0, "详情显示重放请求行");
    ok(text.indexOf("HTTP 200 OK") >= 0, "详情显示重放响应状态");
    ok(text.indexOf('"ok": 1') >= 0, "重放响应体经过 JSON 美化");
    ok(w.document.querySelector('.detail-tabs button[data-tab="body"]').classList.contains("on"), "重放后切到内容 tab");
    eq(w.__errs.length, 0, "重放无异常");
    w.close();
  }

  console.log("[对比] 设定基准、取消、发起对比");
  {
    const w = makeDom();
    await sleep(30);
    pushSnapshot(w, basicRows());
    const btn = w.document.getElementById("btnCompare");
    w.__sniff.select(1);
    btn.click();
    await sleep(20);
    eq(btn.textContent, "与基准对比", "首次点击设为基准并改文案");
    ok(w.document.getElementById("compareHint").textContent.indexOf("1") >= 0, "提示显示基准 #1");
    eq(w.__fetchCalls.filter(c => c.url.indexOf("/api/sniff/compare") >= 0).length, 0, "仅设基准不发对比请求");
    btn.click();
    await sleep(20);
    eq(btn.textContent, "设为对比基准", "再次点击同一行取消基准");
    eq(w.document.getElementById("compareHint").textContent, "", "取消后清空基准提示");
    btn.click();
    await sleep(20);
    w.__sniff.select(2);
    btn.click();
    await sleep(60);
    const post = w.__fetchCalls.filter(c => c.url.indexOf("/api/sniff/compare") >= 0).pop();
    ok(!!post && post.method === "POST", "选中另一行后调用 POST /api/sniff/compare");
    const payload = post ? JSON.parse(post.options.body) : {};
    eq(payload.a_seq, 1, "对比基准 a_seq=1");
    eq(payload.b_seq, 2, "对比目标 b_seq=2");
    eq(payload.with_body, true, "对比携带 with_body");
    eq(w.document.getElementById("compareBox").style.display, "flex", "对比弹窗打开");
    const body = w.document.getElementById("compareBody").textContent;
    ok(body.indexOf("存在差异") >= 0, "对比结果标记存在差异");
    ok(body.indexOf("method") >= 0 && body.indexOf("GET") >= 0 && body.indexOf("POST") >= 0, "显示基础字段差异");
    ok(body.indexOf("x-a") >= 0 && body.indexOf("x-b") >= 0, "显示请求头增减");
    ok(body.indexOf("正文一致") >= 0, "显示正文一致性");
    w.document.getElementById("compareClose").click();
    eq(w.document.getElementById("compareBox").style.display, "none", "关闭对比弹窗");
    eq(w.__errs.length, 0, "对比无异常");
    w.close();
  }

  console.log("[快照] 保存 / 加载 / 离线态与删除确认");
  {
    const w = makeDom();
    await sleep(30);
    w.document.getElementById("btnSnapshots").click();
    await sleep(50);
    eq(w.document.getElementById("snapBox").style.display, "flex", "打开快照弹窗");
    const listHtml = w.document.getElementById("snapList").innerHTML;
    ok(listHtml.indexOf("现场A") >= 0, "列出已有快照");
    ok(listHtml.indexOf("data-snap-load") >= 0 && listHtml.indexOf("data-snap-del") >= 0, "快照项提供加载与删除按钮");
    // 保存快照
    w.document.getElementById("snapName").value = "新现场";
    w.document.getElementById("snapSave").click();
    await sleep(60);
    const post = w.__fetchCalls.filter(c => c.url.indexOf("/api/sniff/snapshots") >= 0 && c.method === "POST").pop();
    ok(!!post, "保存快照调用 POST /api/sniff/snapshots");
    eq(post ? JSON.parse(post.options.body).name : "", "新现场", "保存快照携带名称");
    ok(!!post && typeof JSON.parse(post.options.body).q === "object", "保存快照携带当前筛选对象");
    eq(w.document.getElementById("snapName").value, "", "保存后清空名称输入");
    await sleep(40);
    ok(w.document.getElementById("snapList").innerHTML.indexOf("现场A") >= 0, "保存后刷新列表");
    // 加载快照
    w.document.querySelector("[data-snap-load]").click();
    await sleep(60);
    eq(dataRowCount(w), 2, "加载快照后渲染 2 行");
    ok(w.document.getElementById("rowInfo").textContent.indexOf("快照 现场A") >= 0, "行信息标注当前快照名");
    eq(w.document.getElementById("snapBox").style.display, "none", "加载后关闭快照弹窗");
    ok(!!w.document.querySelector('#reqBody tr[data-seq="1"] .tag-badge'), "快照内标签徽标随行恢复");
    // 离线态忽略实时推送
    w.__wsInstances[0].emit({ type: "row", data: baseRow(99, "https://live/new") });
    await sleep(40);
    eq(dataRowCount(w), 2, "查看快照时忽略实时推送行");
    // 主动刷新回到实时
    w.document.getElementById("btnApply").click();
    await sleep(60);
    ok(w.document.getElementById("rowInfo").textContent.indexOf("快照") < 0, "主动刷新退出快照模式");
    w.__wsInstances[0].emit({ type: "row", data: baseRow(99, "https://live/new") });
    await sleep(50);
    eq(dataRowCount(w), 4, "退出快照后实时行恢复追加（3+1）");
    // 删除快照需确认
    w.document.getElementById("btnSnapshots").click();
    await sleep(50);
    w.document.querySelector("[data-snap-del]").click();
    await sleep(30);
    ok(!!confirmDlg(w), "删除快照弹出确认框");
    eq(w.__fetchCalls.filter(c => c.url.indexOf("/api/sniff/snapshots") >= 0 && c.method === "DELETE").length, 0, "未确认前不发送删除请求");
    clickDlgOk(w);
    await sleep(60);
    eq(w.__fetchCalls.filter(c => c.url.indexOf("/api/sniff/snapshots") >= 0 && c.method === "DELETE").length, 1, "确认后发送 DELETE");
    eq(w.__errs.length, 0, "快照交互无异常");
    w.close();
  }

  console.log("[WS 帧] 弹窗列表、筛选、加载更多、清空与实时追加");
  {
    const w = makeDom();
    await sleep(30);
    w.document.getElementById("btnWs").click();
    await sleep(60);
    eq(w.document.getElementById("wsBox").style.display, "flex", "打开 WS 帧弹窗");
    let call = w.__fetchCalls.filter(c => c.url.indexOf("/api/sniff/ws?") >= 0 || c.url.indexOf("/api/sniff/ws?") >= 0).pop();
    ok(!!call && call.url.indexOf("limit=200") >= 0 && call.url.indexOf("offset=0") >= 0, "首次加载 WS 帧带 limit=200&offset=0");
    eq(w.document.querySelectorAll("#wsList .ws-frame").length, 2, "分页返回 2 帧");
    ok(!!w.document.querySelector("#wsList .wf-dir.sent"), "发送方向有方向标签");
    ok(w.document.getElementById("wsHint").textContent.indexOf("总帧 3") >= 0, "提示显示总帧与连接数");
    const more = w.document.querySelector("#wsList [data-ws-more]");
    ok(!!more, "未加载完时显示加载更多");
    more.click();
    await sleep(60);
    eq(w.document.querySelectorAll("#wsList .ws-frame").length, 3, "加载更多后共 3 帧");
    ok(!w.document.querySelector("#wsList [data-ws-more]"), "加载完不再显示加载更多");
    // 方向筛选
    const dir = w.document.getElementById("wsDir");
    dir.value = "sent";
    dir.dispatchEvent(new w.Event("change"));
    await sleep(60);
    call = w.__fetchCalls.filter(c => c.url.indexOf("/api/sniff/ws?") >= 0).pop();
    ok(!!call && call.url.indexOf("dir=sent") >= 0, "方向筛选请求带 dir=sent");
    eq(w.document.querySelectorAll("#wsList .ws-frame").length, 1, "仅渲染发送帧 1 条");
    // 实时帧追加（弹窗打开中）
    w.__wsInstances[0].emit({ type: "ws_frame", data: { seq: 20, ts: T0, sid: "s1", tid: "t1", rid: "w1", dir: "recv", opcode: "1", len: 4, payload: "push", truncated: false, error: "" } });
    await sleep(20);
    ok(w.document.getElementById("wsList").textContent.indexOf("push") >= 0, "弹窗打开时实时帧追加到列表");
    // 清空需确认
    w.document.getElementById("wsClear").click();
    await sleep(30);
    ok(!!confirmDlg(w), "清空 WS 帧弹出确认框");
    clickDlgOk(w);
    await sleep(60);
    ok(w.__fetchCalls.some(c => c.url.indexOf("/api/sniff/ws/clear") >= 0 && c.method === "POST"), "确认后调用 /api/sniff/ws/clear");
    ok(w.document.getElementById("wsList").textContent.indexOf("暂无 WebSocket 帧") >= 0, "清空后显示空状态");
    w.document.getElementById("wsClose").click();
    eq(w.document.getElementById("wsBox").style.display, "none", "关闭 WS 帧弹窗");
    eq(w.__errs.length, 0, "WS 帧交互无异常");
    w.close();
  }

  console.log("[分析] 错误聚合与慢请求 Top N");
  {
    const w = makeDom();
    await sleep(30);
    pushSnapshot(w, basicRows());
    await sleep(20);
    w.document.getElementById("btnAnalyze").click();
    await sleep(70);
    eq(w.document.getElementById("analyzeBox").style.display, "flex", "打开分析弹窗");
    ok(w.__fetchCalls.some(c => c.url.indexOf("/api/sniff/errors") >= 0), "拉取错误聚合");
    ok(w.__fetchCalls.some(c => c.url.indexOf("/api/sniff/slow?ms=1000") >= 0), "默认阈值 1000ms 拉取慢请求");
    const box = w.document.getElementById("analyzeBody");
    ok(box.textContent.indexOf("HTTP 500") >= 0 && box.textContent.indexOf("2 次") >= 0, "错误分组显示标签与次数");
    ok(box.textContent.indexOf("1500 ms") >= 0, "慢请求显示耗时");
    ok(box.querySelectorAll("[data-an-seq]").length === 2, "错误样本与慢请求各提供查看按钮");
    // 调整阈值
    w.document.getElementById("slowMsInput").value = "500";
    w.document.getElementById("slowApply").click();
    await sleep(70);
    ok(w.__fetchCalls.some(c => c.url.indexOf("/api/sniff/slow?ms=500") >= 0), "调整阈值后按 500ms 重新查询");
    // 点击查看定位到对应请求
    box.querySelector("[data-an-seq]").click();
    await sleep(40);
    ok(w.document.getElementById("detailPanel").classList.contains("open"), "查看按钮打开详情面板");
    eq(w.document.getElementById("analyzeBox").style.display, "none", "查看后关闭分析弹窗");
    eq(w.__errs.length, 0, "分析弹窗无异常");
    w.close();
  }

  console.log("[耗时瀑布] 详情 tab 文本瀑布");
  {
    const w = makeDom();
    await sleep(30);
    pushSnapshot(w, basicRows());
    w.__sniff.select(1);
    w.document.querySelector('.detail-tabs button[data-tab="timeline"]').click();
    const txt = w.document.getElementById("detailBody").textContent;
    ok(txt.indexOf("耗时瀑布") >= 0, "显示耗时瀑布标题");
    ok(txt.indexOf("DNS") >= 0 && txt.indexOf("等待(TTFB)") >= 0 && txt.indexOf("接收") >= 0, "列出各阶段");
    ok(txt.indexOf("总耗时: 121 ms") >= 0, "显示总耗时");
    ok(txt.indexOf("首字节(TTFB): 58 ms") >= 0, "显示首字节时间");
    ok(txt.indexOf("█") >= 0 && txt.indexOf("░") >= 0, "包含文本条形");
    // 无分阶段计时的行给出提示
    w.__sniff.select(3);
    ok(w.document.getElementById("detailBody").textContent.indexOf("尚未返回分阶段计时") >= 0, "无 timings 时给出提示");
    eq(w.__errs.length, 0, "耗时瀑布无异常");
    w.close();
  }

  console.log(`\n抓包扩展页测试：${passed} 通过 / ${failed} 失败`);
  process.exit(failed ? 1 : 0);
})();
