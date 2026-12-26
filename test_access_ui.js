/**
 * 第 11 轮：多主机与权限（清单 25–30）前端回归（jsdom）。
 * 覆盖：
 *   25 主机分组筛选折叠/标签提示/主机分组标签弹窗；26 跨主机统一搜索（远端实例合并/点击定位）；
 *   27 主机拓扑渲染；28 角色徽标与观察员写操作拦截、令牌角色/备注；
 *   29 428 二次确认 → 申请审批码 → 带审批头重试 / 取消不重试；风险策略读写与权限；
 *   30 按主机差异化默认（保存/套用/清除/随偏好同步）。
 * 运行：node test_access_ui.js
 */
const fs = require("fs");
const path = require("path");
const { JSDOM, VirtualConsole } = require("jsdom");
const { loadPanelScripts } = require("./test_support");

const html = fs.readFileSync(path.join(__dirname, "app", "templates", "index.html"), "utf8");
let passed = 0, failed = 0;
function ok(cond, msg) { if (cond) { passed++; console.log("  ok  -", msg); } else { failed++; console.log("  FAIL-", msg); } }
function eq(a, b, msg) { ok(a === b, `${msg} (期望 ${JSON.stringify(b)}, 实际 ${JSON.stringify(a)})`); }
const tick = (ms = 15) => new Promise(r => setTimeout(r, ms));

function makeDom(routes) {
  const vc = new VirtualConsole();
  vc.on("jsdomError", (e) => { if (process.env.CDMP_TEST_DEBUG) console.log("jsdomError:", e.message); });
  const state = { calls: [] };
  const dom = new JSDOM(html, {
    runScripts: "dangerously", url: "https://example.test/", virtualConsole: vc,
    beforeParse(w) {
      w.WebSocket = class { constructor() {} close() {} send() {} };
      w.fetch = async (url, opts = {}) => {
        const u = String(url);
        const method = String(opts.method || "GET").toUpperCase();
        let body = null;
        try { body = opts.body ? JSON.parse(opts.body) : null; } catch (e) { body = null; }
        const headers = opts.headers || {};
        state.calls.push({ url: u, method, headers, body });
        let res = null;
        for (const r of routes) {
          if (r.method && r.method !== method) continue;
          if (r.match ? r.match(u) : u.indexOf(r.url) >= 0) {
            res = typeof r.reply === "function" ? r.reply({ url: u, method, body, headers, state }) : r.reply;
            break;
          }
        }
        if (res === null || res === undefined) res = { status: 200, body: {} };
        if (res.networkError) throw new TypeError("Failed to fetch");
        const status = res.status || 200;
        return {
          ok: status >= 200 && status < 300, status, statusText: res.statusText || "OK",
          json: async () => (res.body === undefined ? {} : res.body),
        };
      };
    },
  });
  const w = dom.window;
  loadPanelScripts(w);
  return { dom, w, state };
}

(async function () {
  // ================= 25 主机分组折叠 + 分组标签 =================
  console.log("\n[25 主机分组与标签]");
  {
    const { dom, w, state } = makeDom([
      { url: "/api/auth/whoami", reply: { body: { role: "admin", kind: "open", auth_required: false, is_admin: true, can_write: true } } },
      { url: "/api/hosts/h1/meta", method: "PUT", reply: ({ body }) => ({ body: { ok: true, host_id: "h1", group: body.group, tags: body.tags } }) },
      { url: "/api/prefs", method: "POST", reply: ({ body }) => ({ body: { prefs: body.prefs || {}, rev: 9 } }) },
    ]);
    await tick();
    w.eval(`
      hosts = [
        {id:"local", name:"本机", group:"", tags:[]},
        {id:"h1", name:"香港", base:"https://h1.example", group:"电商组", tags:["香港","高速"], removable:true},
        {id:"h2", name:"东京", base:"https://h2.example", group:"电商组", tags:[], removable:true},
        {id:"h3", name:"纽约", base:"https://h3.example", group:"", tags:[]}
      ];
      instances = {
        s1: {sid:"s1", host:"h1", status:"running", created_at: 3},
        s2: {sid:"s2", host:"h2", status:"running", created_at: 2},
        s3: {sid:"s3", host:"local", status:"running", created_at: 1},
        s4: {sid:"s4", host:"h3", status:"running", created_at: 0}
      };
      render = function () { renderHostFilter(Object.values(instances)); };
      hostFilter = "all"; hostGroupsCollapsed = {};
      renderHostFilter(Object.values(instances));
    `);
    let btns = Array.from(w.document.querySelectorAll("#hostFilter button"));
    const labels = () => Array.from(w.document.querySelectorAll("#hostFilter button")).map(b => b.textContent.trim());
    ok(labels().join("|").indexOf("全部 4|本机 1|") === 0, "前两项仍为 全部 / 本机：" + labels().join("|"));
    ok(labels().some(t => t.indexOf("电商组 2") >= 0), "分组芯片显示组名与组内实例数：" + labels().join("|"));
    const h1Btn = btns.find(b => b.textContent.trim().indexOf("香港 1") === 0);
    ok(!!h1Btn, "分组内主机芯片正常渲染");
    ok(h1Btn.getAttribute("title").indexOf("分组: 电商组") >= 0 &&
       h1Btn.getAttribute("title").indexOf("标签: 香港, 高速") >= 0, "主机芯片 title 展示分组与标签");
    // 折叠「电商组」：隐藏组内主机芯片；若正在筛选组内主机则回落全部
    w.eval('hostFilter = "h1"; toggleHostGroup("电商组");');
    await tick();
    btns = Array.from(w.document.querySelectorAll("#hostFilter button"));
    const afterCollapse = btns.map(b => b.textContent.trim()).join("|");
    ok(afterCollapse.indexOf("香港 1") < 0 && afterCollapse.indexOf("东京 1") < 0,
      "折叠后组内主机芯片隐藏：" + afterCollapse);
    const gchip = btns.find(b => b.textContent.indexOf("电商组") >= 0);
    ok(gchip && gchip.getAttribute("aria-expanded") === "false", "分组芯片 aria-expanded=false");
    eq(w.eval("hostFilter"), "all", "折叠含当前筛选主机的分组时回落「全部」");
    ok(JSON.parse(w.localStorage.getItem("cdpManagerHostGroups") || "{}")["电商组"] === true,
      "折叠状态写入 localStorage");
    const prefs = w.eval("collectPrefs()");
    eq(prefs.hostGroupsCollapsed["电商组"], true, "collectPrefs 收集 hostGroupsCollapsed");
    ok(JSON.stringify(prefs.hostPrefs) === "{}", "collectPrefs 收集 hostPrefs（初始为空对象）");
    // 展开恢复
    w.eval('toggleHostGroup("电商组");');
    await tick();
    ok(labels().some(t => t.indexOf("香港 1") === 0), "再次点击分组恢复展开");
    // 分组弹窗：打开回填 → 保存 → 更新 hosts + 刷新列表
    w.eval('renderRemoteHosts(hosts.filter(h => h.id !== "local")); openHostMetaEdit("h1");');
    ok(w.document.getElementById("hostMetaMask").classList.contains("open"), "主机分组/标签弹窗打开");
    eq(w.document.getElementById("hostMetaGroup").value, "电商组", "弹窗回填分组");
    eq(w.document.getElementById("hostMetaTags").value, "香港, 高速", "弹窗回填标签");
    w.document.getElementById("hostMetaGroup").value = "海外组";
    w.document.getElementById("hostMetaTags").value = "新标签1, 新标签2";
    w.eval("saveHostMetaEdit();");
    await tick();
    const put = state.calls.find(c => c.url === "/api/hosts/h1/meta" && c.method === "PUT");
    ok(!!put && put.body.group === "海外组" && put.body.tags === "新标签1, 新标签2", "PUT /api/hosts/h1/meta 请求体正确");
    ok(!w.document.getElementById("hostMetaMask").classList.contains("open"), "保存后关闭弹窗");
    eq(w.eval('(hosts.find(h => h.id === "h1") || {}).group'), "海外组", "保存后本地 hosts 分组已更新");
    const remoteHtml = w.document.getElementById("remoteHostList").innerHTML;
    ok(remoteHtml.indexOf("分组/标签") >= 0, "远程主机列表有分组/标签按钮");
    w.close();
  }

  // ================= 30 按主机差异化默认 =================
  console.log("\n[30 按主机差异化默认]");
  {
    const { dom, w, state } = makeDom([
      { url: "/api/auth/whoami", reply: { body: { role: "admin", kind: "open", auth_required: false, is_admin: true, can_write: true } } },
      { url: "/api/prefs", method: "POST", reply: ({ body }) => ({ body: { prefs: body.prefs || {}, rev: 3 } }) },
    ]);
    await tick();
    w.eval('hosts = [{id:"local",name:"本机"},{id:"h1",name:"香港主机"}]; fillHostSelect();');
    w.document.getElementById("createHost").value = "h1";
    w.document.getElementById("createBrowser").value = "headless";
    w.document.getElementById("createLauncher").value = "pydoll";
    w.document.getElementById("createStealth").checked = true;
    w.document.getElementById("createTimezone").value = "Asia/Tokyo";
    w.eval("saveHostPrefFromCreate();");
    await tick();
    const hp = w.eval("collectPrefs().hostPrefs");
    ok(hp && hp.h1 && hp.h1.engine === "headless" && hp.h1.launcher === "pydoll" &&
       hp.h1.stealth === true && hp.h1.timezone === "Asia/Tokyo", "hostPrefs 记录该主机默认选项：" + JSON.stringify(hp));
    const prefCall = state.calls.filter(c => c.url === "/api/prefs" && c.method === "POST").pop();
    ok(!!prefCall && prefCall.body.prefs.hostPrefs.h1.engine === "headless", "/api/prefs 同步携带 hostPrefs");
    // 改乱表单后套用该主机默认
    w.document.getElementById("createBrowser").value = "full";
    w.document.getElementById("createLauncher").value = "chrome";
    w.document.getElementById("createStealth").checked = false;
    w.document.getElementById("createTimezone").value = "";
    w.eval('applyHostPrefsToCreate("h1");');
    eq(w.document.getElementById("createBrowser").value, "headless", "套用主机默认恢复内核");
    eq(w.document.getElementById("createLauncher").value, "pydoll", "套用主机默认恢复启动器");
    eq(w.document.getElementById("createStealth").checked, true, "套用主机默认恢复伪装开关");
    eq(w.document.getElementById("createTimezone").value, "Asia/Tokyo", "套用主机默认恢复时区");
    ok(w.document.getElementById("hostPrefHint").textContent.indexOf("已设置默认") >= 0, "提示文案显示已设置默认");
    // 切换到无覆盖的主机：不覆盖当前表单，仅提示未设置
    w.eval('applyHostPrefsToCreate("local");');
    ok(w.document.getElementById("hostPrefHint").textContent.indexOf("未设置差异化默认") >= 0, "未设置主机显示沿用全局提示");
    // 清除该主机覆盖
    w.eval('clearHostPrefForCreate();');
    await tick();
    eq(w.eval('(collectPrefs().hostPrefs || {}).h1'), undefined, "清除后 hostPrefs 不再有该主机");
    w.close();
  }

  // ================= 28 角色与令牌 =================
  console.log("\n[28 角色权限与令牌]");
  {
    const roleBox = { role: "viewer" };
    const { dom, w, state } = makeDom([
      { url: "/api/auth/whoami", reply: () => ({ body: { role: roleBox.role, kind: roleBox.role === "viewer" ? "viewer_key" : "api_key", auth_required: true, is_admin: roleBox.role === "admin", can_write: roleBox.role !== "viewer" } }) },
      { match: u => u.indexOf("/api/tags/sid-x") >= 0, method: "POST", reply: { body: { ok: true } } },
      { url: "/api/link/token", method: "POST", reply: { body: { ok: true, token: "tnew", role: "operator" } } },
      { url: "/api/hosts", reply: { body: { auth_required: false, hosts: [] } } },
      { url: "/api/link/token", method: "GET", reply: { body: { tokens: [{ token: "tnew", masked: "tne…", role: "operator", name: "运营" }] } } },
    ]);
    await tick();
    eq(w.document.getElementById("roleBadge").textContent, "观察员（只读）", "观察员徽标文案");
    ok(w.document.body.classList.contains("role-viewer"), "观察员给 body 加 role-viewer 类");
    ok(w.eval('roleWriteDenied("/api/tags/sid-x")') !== "", "roleWriteDenied 拦截写操作");
    eq(w.eval('roleWriteDenied("/api/ticket")'), "", "roleWriteDenied 放行换票");
    const before = state.calls.length;
    let denied = null;
    try { await w.eval('api("/api/tags/sid-x", {method:"POST", headers:{"Content-Type":"application/json"}, body:"{}"})'); }
    catch (e) { denied = e; }
    ok(denied && String(denied.message).indexOf("只读角色") >= 0, "观察员写请求被前端前置拦截并给出原因");
    eq(state.calls.length, before, "被拦截的写请求没有发出网络请求");
    ok(w.eval('typeof ask === "function"') && w.eval('roleWriteDenied("/api/ticket")') === "", "换票不受观察员写拦截");
    // 切换角色为操作员：写请求正常发出
    roleBox.role = "operator";
    await w.eval("loadWhoami()");
    eq(w.document.getElementById("roleBadge").textContent, "操作员", "操作员徽标文案");
    ok(!w.document.body.classList.contains("role-viewer"), "非观察员移除 role-viewer 类");
    await w.eval('api("/api/tags/sid-x", {method:"POST", headers:{"Content-Type":"application/json"}, body:"{}"})');
    ok(state.calls.some(c => c.url === "/api/tags/sid-x" && c.method === "POST"), "操作员写请求正常发出");
    // 令牌：渲染角色与备注；生成时提交 role/name JSON
    w.eval('renderLinkTokens([{token:"abc", masked:"abc…", role:"viewer", name:"只读看板"}]);');
    const lt = w.document.getElementById("linkTokenList").textContent;
    ok(lt.indexOf("观察员") >= 0 && lt.indexOf("只读看板") >= 0, "令牌列表展示角色与备注名：" + lt);
    w.document.getElementById("linkTokenRole").value = "operator";
    w.document.getElementById("linkTokenName").value = "运营";
    await w.eval("genLinkToken()");
    await tick();
    const gen = state.calls.find(c => c.url === "/api/link/token" && c.method === "POST");
    ok(!!gen && gen.body && gen.body.role === "operator" && gen.body.name === "运营", "生成令牌提交 role/name");
    ok(w.document.getElementById("linkTokenName").value === "", "生成后清空备注输入");
    w.close();
  }

  // ================= 29 高危二次确认与审批重试 =================
  console.log("\n[29 高危操作二次确认]");
  {
    let approveStatus = 200;
    const { dom, w, state } = makeDom([
      { url: "/api/auth/whoami", reply: { body: { role: "admin", kind: "open", auth_required: false, is_admin: true, can_write: true } } },
      { url: "/api/sniff/clear", method: "POST", reply: ({ headers }) => {
        if (headers["X-Approval-Id"] || headers["x-approval-id"]) {
          return { body: { cleared: 7 } };
        }
        return { status: 428, body: { detail: "高危操作「清空抓包缓冲」需要二次确认", approval_required: true, action: "sniff.clear", label: "清空抓包缓冲", target: "抓包缓冲", code: "approval_required" } };
      } },
      { url: "/api/approval/request", method: "POST", reply: () => ({ status: approveStatus, body: approveStatus === 200 ? { required: true, id: "aid123", code: "654321", action: "sniff.clear", target: "抓包缓冲", ttl: 120 } : { detail: "签发失败" } }) },
    ]);
    await tick();
    // 取消路径
    const p1 = w.eval('api("/api/sniff/clear", {method: "POST"})');
    await tick();
    const cancelBtn = w.document.querySelector(".cdmp-dlg-mask .cdmp-dlg-ops button:not(.ok):not(.danger)");
    ok(!!cancelBtn, "428 弹出统一二次确认框（带取消按钮）");
    cancelBtn.click();
    let err1 = null;
    try { await p1; } catch (e) { err1 = e; }
    ok(err1 && err1.cancelled === true && String(err1.message).indexOf("已取消") >= 0, "取消确认后拒绝且标记 cancelled");
    ok(!state.calls.some(c => c.url === "/api/approval/request"), "取消时不申请审批码");
    ok(!state.calls.some(c => c.url === "/api/sniff/clear" && (c.headers["X-Approval-Id"] || c.headers["x-approval-id"])), "取消时不带审批头重试");
    // 确认路径（此前取消路径已有 1 次 428 请求）
    const sniffBefore = state.calls.filter(c => c.url === "/api/sniff/clear").length;
    const p2 = w.eval('api("/api/sniff/clear", {method: "POST"})');
    await tick();
    const okBtn = w.document.querySelector(".cdmp-dlg-mask .cdmp-dlg-ops button.danger");
    ok(!!okBtn, "确认框危险样式 + 确认按钮");
    ok(w.document.querySelector(".cdmp-dlg").textContent.indexOf("清空抓包缓冲") >= 0, "确认框展示操作名称");
    okBtn.click();
    const res = await p2;
    eq(res.cleared, 7, "确认后自动带审批码重试成功并返回真实结果");
    const reqCall = state.calls.find(c => c.url === "/api/approval/request");
    ok(!!reqCall && reqCall.body.action === "sniff.clear" && reqCall.body.target === "抓包缓冲", "申请审批码携带动作与目标");
    const retry = state.calls.filter(c => c.url === "/api/sniff/clear").pop();
    const hdrKey = Object.keys(retry.headers).find(k => k.toLowerCase() === "x-approval-id");
    const hdrCode = Object.keys(retry.headers).find(k => k.toLowerCase() === "x-approval-code");
    ok(!!hdrKey && retry.headers[hdrKey] === "aid123" && !!hdrCode && retry.headers[hdrCode] === "654321", "重试请求携带 X-Approval-Id/Code");
    eq(state.calls.filter(c => c.url === "/api/sniff/clear").length - sniffBefore, 2, "确认路径只重试一次（428 + 带码重试共两次请求）");
    // 审批码申请失败：抛出错误，不无限重试
    approveStatus = 500;
    const p3 = w.eval('api("/api/sniff/clear", {method: "POST"})');
    await tick();
    w.document.querySelector(".cdmp-dlg-mask .cdmp-dlg-ops button.danger").click();
    let err3 = null;
    try { await p3; } catch (e) { err3 = e; }
    ok(err3 && String(err3.message).indexOf("签发失败") >= 0, "审批码申请失败时把服务端原因抛给调用方");
    w.close();
  }

  // ================= 29 风险策略弹窗 =================
  console.log("\n[29 风险策略]");
  {
    const { dom, w, state } = makeDom([
      { url: "/api/auth/whoami", reply: { body: { role: "admin", kind: "open", auth_required: false, is_admin: true, can_write: true } } },
      { url: "/api/risk-policy", method: "GET", reply: { body: { require: ["audit.clear"], ttl: 120, actions: [
        { id: "audit.clear", label: "清空审计日志", desc: "清空全部审计记录", require: true, default: true },
        { id: "hosts.delete", label: "删除远程主机", desc: "移除远端接入关系", require: false, default: false },
      ] } } },
      { url: "/api/risk-policy", method: "POST", reply: ({ body }) => ({ body: { require: body.require, ttl: 120, actions: [
        { id: "audit.clear", label: "清空审计日志", desc: "清空全部审计记录", require: body.require.includes("audit.clear"), default: true },
        { id: "hosts.delete", label: "删除远程主机", desc: "移除远端接入关系", require: body.require.includes("hosts.delete"), default: false },
      ] } }) },
    ]);
    await tick();
    await w.eval("openRiskPolicy()");
    await tick();
    ok(w.document.getElementById("riskMask").classList.contains("open"), "风险策略弹窗打开");
    const chk = w.document.querySelectorAll("#riskPolicyBody input[type=checkbox]");
    eq(chk.length, 2, "渲染 2 个高危操作勾选项");
    eq(chk[0].checked, true, "默认开启项已勾选");
    eq(chk[1].checked, false, "默认关闭项未勾选");
    ok(w.document.getElementById("riskPolicyBody").textContent.indexOf("120") >= 0, "提示审批码有效期");
    chk[0].checked = false; chk[1].checked = true;
    await w.eval("saveRiskPolicy()");
    const post = state.calls.find(c => c.url === "/api/risk-policy" && c.method === "POST");
    ok(!!post && JSON.stringify(post.body.require) === JSON.stringify(["hosts.delete"]), "保存提交勾选后的 require 列表");
    eq(w.document.getElementById("btnSaveRiskPolicy").disabled, false, "管理员保存按钮可用");
    // 非管理员：只读展示
    w.eval('authInfo = {role:"operator", kind:"operator_key", is_admin:false, can_write:true};');
    w.eval('renderRiskPolicy({require:["audit.clear"], ttl:120, actions:[{id:"audit.clear",label:"清空审计日志",desc:"x",require:true,default:true}]});');
    eq(w.document.getElementById("btnSaveRiskPolicy").disabled, true, "非管理员保存按钮禁用");
    ok(w.document.getElementById("riskPolicyBody").textContent.indexOf("只能查看") >= 0, "非管理员看到只读提示");
    const before = state.calls.length;
    await w.eval("saveRiskPolicy()");
    eq(state.calls.length, before, "非管理员调用保存不会发请求");
    w.close();
  }

  // ================= 26 跨主机统一搜索 =================
  console.log("\n[26 跨主机统一搜索]");
  {
    const searchData = {
      q: "香港", tokens: ["香港"], limit: 8, truncated: false, errors: [], searched: ["hosts", "instances", "capture", "audit", "snippets"],
      counts: { hosts: 1, instances: 1, capture: 2, audit: 2, snippets: 1 },
      groups: {
        hosts: [{ type: "host", id: "h1", title: "香港主机", sub: "https://h1.example", host: "h1", group: "电商组", tags: ["香港"] }],
        instances: [{ type: "instance", id: "sid-local", sid: "sid-local", title: "香港本机店", sub: "本机 · running", host: "local", tags: ["vip"] }],
        capture: [{ type: "capture", id: 1, title: "POST https://hk.example/order", sub: "200 12ms", method: "POST", url: "https://hk.example/order" }],
        audit: [{ type: "audit", id: "a0", title: "tag.set", sub: "香港 vip 标记", ts: 1700000000 }],
        snippets: [{ type: "snippet", id: "s1", title: "香港改价", sub: "电商 · return 1" }],
      },
    };
    const { dom, w, state } = makeDom([
      { url: "/api/auth/whoami", reply: { body: { role: "admin", kind: "open", auth_required: false, is_admin: true, can_write: true } } },
      { url: "/api/search", reply: { body: searchData } },
    ]);
    await tick();
    w.eval(`
      instances = {
        "sid-local": {sid:"sid-local", host:"local", name:"香港本机店", status:"running"},
        "sid-remote": {sid:"sid-remote", host:"h1", host_name:"香港主机", name:"香港远端店", status:"running", tags:["香港","远端"]},
        "sid-other": {sid:"sid-other", host:"h1", host_name:"香港主机", name:"东京店", status:"running"}
      };
      openGlobalSearch();
    `);
    w.document.getElementById("searchInput").value = "香港";
    await w.eval("runGlobalSearch()");
    const qs = state.calls.find(c => c.url.indexOf("/api/search") >= 0);
    ok(!!qs && qs.url.indexOf("q=" + encodeURIComponent("香港")) >= 0 && qs.url.indexOf("limit=8") >= 0, "搜索请求携带 q 与 limit");
    const box = w.document.getElementById("searchResults");
    ok(w.document.getElementById("searchMeta").textContent.indexOf("共命中 8 条") >= 0, "元信息展示总命中数（含远端实例补齐 1 条）：" + w.document.getElementById("searchMeta").textContent);
    ok(box.querySelectorAll(".search-row").length >= 6, "渲染各类结果行");
    ok(box.textContent.indexOf("香港远端店") >= 0, "远端实例由已聚合列表合并进结果");
    ok(box.textContent.indexOf("东京店") < 0, "不匹配关键字的远端实例不合并");
    ok(box.textContent.indexOf("香港本机店") >= 0, "本机实例来自服务端结果");
    ok(box.querySelectorAll('[data-search-group="instances"] .search-row').length === 2, "实例结果去重且含远端 1 条");
    ok(box.textContent.indexOf("电商组") >= 0 && box.textContent.indexOf("#香港") >= 0, "主机结果展示分组与标签");
    ok(box.textContent.indexOf("tag.set") >= 0 && box.textContent.indexOf("200 12ms") >= 0, "审计与抓包结果渲染");
    // 点击主机结果 → 切换主机筛选并关闭搜索
    w.eval('render = function () { window.__rendered = (window.__rendered || 0) + 1; };');
    w.eval('pickSearchHost("h1");');
    eq(w.eval("hostFilter"), "h1", "点击主机结果切换主机筛选");
    ok(!w.document.getElementById("searchMask").classList.contains("open"), "点击结果后关闭搜索弹窗");
    // 点击实例结果 → jumpToInstance
    w.eval('jumpToInstance = function (sid) { window.__jump = sid; }; openGlobalSearch();');
    w.eval('pickSearchInstance("sid-remote");');
    eq(w.eval("window.__jump"), "sid-remote", "点击实例结果调用 jumpToInstance 定位");
    // 点击片段结果 → 打开对应面板（用桩函数）
    w.eval('openSnipLib = function () { window.__panel = "snippets"; }; openGlobalSearch();');
    w.eval('pickSearchPanel("snippets");');
    eq(w.eval("window.__panel"), "snippets", "点击片段结果打开片段库");
    // 类型过滤参数
    w.document.getElementById("searchType").value = "hosts";
    await w.eval("runGlobalSearch()");
    const last = state.calls.filter(c => c.url.indexOf("/api/search") >= 0).pop();
    ok(last.url.indexOf("types=hosts") >= 0, "按类别搜索时携带 types 参数");
    // 空关键字回到提示
    w.document.getElementById("searchInput").value = "   ";
    await w.eval("runGlobalSearch()");
    ok(w.document.getElementById("searchResults").textContent.indexOf("输入关键字搜索") >= 0, "空关键字显示引导提示");
    // 输入防抖：连续输入只发一次请求
    w.document.getElementById("searchInput").value = "香港";
    const beforeCount = state.calls.filter(c => c.url.indexOf("/api/search") >= 0).length;
    w.eval("onGlobalSearchInput(); onGlobalSearchInput(); onGlobalSearchInput();");
    await tick(320);
    eq(state.calls.filter(c => c.url.indexOf("/api/search") >= 0).length, beforeCount + 1, "输入防抖后只发一次搜索请求");
    w.close();
  }

  // ================= 27 主机延迟与拓扑 =================
  console.log("\n[27 主机延迟与拓扑]");
  {
    const topo = {
      cached: false, ttl: 5, checked_at: 1700000000,
      hosts: [
        { id: "local", name: "本机", local: true, online: true, rtt_ms: 0, online_rate: 100, samples: 3, avg_rtt_ms: 0, max_rtt_ms: 0, running: 2, instances: 3, group: "", tags: [], base: "", error: "" },
        { id: "h1", name: "香港主机", local: false, online: true, rtt_ms: 18.6, online_rate: 97.5, samples: 20, avg_rtt_ms: 21.3, max_rtt_ms: 55.1, running: 2, instances: 5, group: "电商组", tags: ["香港"], base: "https://h1.example", error: "" },
        { id: "h2", name: "东京主机", local: false, online: false, rtt_ms: null, online_rate: 40, samples: 20, avg_rtt_ms: 120.2, max_rtt_ms: 300.4, running: null, instances: null, group: "", tags: [], base: "https://h2.example", error: "dial timeout" },
      ],
    };
    const { dom, w, state } = makeDom([
      { url: "/api/auth/whoami", reply: { body: { role: "admin", kind: "open", auth_required: false, is_admin: true, can_write: true } } },
      { url: "/api/hosts/topology", reply: { body: topo } },
    ]);
    await tick();
    w.eval("openTopo();");
    await tick();
    ok(w.document.getElementById("topoMask").classList.contains("open"), "拓扑弹窗打开");
    const body = w.document.getElementById("topoBody");
    ok(body.querySelectorAll(".topo-card").length === 3, "渲染 3 张主机卡片");
    const cards = Array.from(body.querySelectorAll(".topo-card"));
    ok(cards[0].textContent.indexOf("本机") >= 0 && cards[0].textContent.indexOf("2 / 3") >= 0, "本机卡片展示运行/总实例");
    ok(cards[1].textContent.indexOf("在线") >= 0 && cards[1].textContent.indexOf("18.6 ms") >= 0 &&
       cards[1].textContent.indexOf("97.5%") >= 0 && cards[1].textContent.indexOf("2 / 5") >= 0, "在线主机展示延迟/在线率/实例数");
    ok(cards[1].textContent.indexOf("电商组") >= 0 && cards[1].textContent.indexOf("#香港") >= 0, "拓扑卡片展示分组/标签");
    ok(cards[2].querySelector(".res-badge.err") && cards[2].textContent.indexOf("离线") >= 0 &&
       cards[2].textContent.indexOf("dial timeout") >= 0, "离线主机展示离线徽标与错误原因");
    ok(body.textContent.indexOf("缓存 5 秒") >= 0 && body.textContent.indexOf("20 次采样") >= 0, "底部展示缓存与采样口径");
    ok(state.calls.some(c => c.url.indexOf("/api/hosts/topology") >= 0 && c.url.indexOf("force=1") < 0), "首次打开不强制跳过缓存");
    await w.eval("loadTopo(true)");
    ok(state.calls.some(c => c.url.indexOf("/api/hosts/topology?force=1") >= 0), "刷新按钮强制探测 force=1");
    w.eval("closeTopo();");
    ok(!w.document.getElementById("topoMask").classList.contains("open"), "关闭拓扑弹窗");
    // 探测失败提示
    const broken = makeDom([
      { url: "/api/auth/whoami", reply: { body: { role: "admin", kind: "open", auth_required: false } } },
      { url: "/api/hosts/topology", reply: { status: 500, body: { detail: "探针不可用" } } },
    ]);
    await tick();
    await broken.w.eval("loadTopo(true)");
    ok(broken.w.document.getElementById("topoBody").textContent.indexOf("探针不可用") >= 0, "拓扑探测失败展示服务端原因");
    broken.w.close();
    w.close();
  }

  console.log(`\n${passed} passed, ${failed} failed`);
  process.exit(failed ? 1 : 0);
})();
