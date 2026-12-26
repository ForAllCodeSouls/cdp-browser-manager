/**
 * 第 12 轮：安全与合规（清单 31–36）前端回归（jsdom）。
 * 覆盖：
 *   31 拦截策略弹窗：列表 / 会话统计 / 编辑回填 / 动作切换显隐 / 校验与保存 / 试运行 / 挂载与卸载 / 删除确认；
 *   32 泄漏扫描：汇总与发现渲染（脱敏预览）/ 重新扫描；
 *   33 登录锁定：阈值摘要 / 锁定行 / 解锁请求；
 *   34 TLS 证书报告：请求参数 / 校验通过但有风险提示 / 证书链 / 失败降级；
 *   35 审计哈希链：校验结果与锚点状态 / 导出带链 JSON 与提示 / 不一致提示渲染；
 *   36 自定义脱敏规则：加载与内置说明 / 编辑回填 / 非法正则 toast / 保存刷新 / 删除确认 / 防抖即时预览。
 * 运行：node test_security_ui.js
 */
const fs = require("fs");
const path = require("path");
const { JSDOM, VirtualConsole } = require("jsdom");
const { loadPanelScripts } = require("./test_support");

const html = fs.readFileSync(path.join(__dirname, "app", "templates", "index.html"), "utf8");
let passed = 0, failed = 0;
function ok(cond, msg) { if (cond) { passed++; console.log("  ok  -", msg); } else { failed++; console.log("  FAIL-", msg); } }
function eq(a, b, msg) { ok(a === b, `${msg} (期望 ${JSON.stringify(b)}, 实际 ${JSON.stringify(a)})`); }
const tick = (ms = 20) => new Promise(r => setTimeout(r, ms));

function makeDom(extraRoutes) {
  const routes = [
    { url: "/api/auth/whoami", reply: { body: { role: "admin", kind: "open", auth_required: false, is_admin: true, can_write: true } } },
    { url: "/api/hosts", method: "GET", reply: { body: { auth_required: false, hosts: [] } } },
    { url: "/api/list", reply: { body: { instances: {} } } },
    { url: "/api/prefs", reply: { body: { prefs: {}, rev: 1 } } },
  ].concat(extraRoutes || []);
  const vc = new VirtualConsole();
  vc.on("jsdomError", (e) => { if (process.env.CDMP_TEST_DEBUG) console.log("jsdomError:", e.message); });
  const state = { calls: [] };
  const dom = new JSDOM(html, {
    runScripts: "dangerously", url: "https://example.test/", virtualConsole: vc,
    beforeParse(w) {
      w.WebSocket = class { constructor() {} close() {} send() {} };
      try {
        w.URL.createObjectURL = () => "blob:mock";
        w.URL.revokeObjectURL = () => {};
      } catch (e) {}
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
  // ================= 31 会话级统一拦截策略 =================
  console.log("\n[31 会话级统一拦截策略]");
  {
    const policy = { id: "p1", name: "测试策略", enabled: true, rules: [
      { url_pattern: "*://a.test/*", method: "GET", action: "mock", status: 201,
        content_type: "application/json", body: "{\"ok\":true}" }] };
    const { dom, w, state } = makeDom([
      { url: "/api/intercept", method: "GET", reply: { body: {
        ok: true, policies: [policy],
        sessions: [{ sid: "s1", policy_id: "p1", policy_name: "测试策略", active: true, targets: 1, hits: 3, by_action: { mock: 3 } }],
        limits: { policies: 50, rules: 50, body: 20000, delay_ms: 5000, headers: 16 },
      } } },
      { url: "/api/intercept/policies", method: "POST", reply: ({ body }) => ({ body: { ok: true,
        policy: Object.assign({ id: body.id || "p2" }, body) } }) },
      { url: "/api/intercept/policies/p1", method: "DELETE", reply: { body: { ok: true, detached: [] } } },
      { url: "/api/intercept/sessions/s1", method: "PUT", reply: ({ body }) => ({ body: { ok: true,
        session: { sid: "s1", policy_id: body.policy_id, policy_name: "测试策略", active: true, targets: 0, hits: 0 } } }) },
      { url: "/api/intercept/sessions/s1", method: "DELETE", reply: { body: { ok: true, removed: true } } },
      { url: "/api/intercept/test", method: "POST", reply: ({ body }) => ({ body: { ok: true,
        matched: String(body.url).indexOf("a.test") >= 0, rule: String(body.url).indexOf("a.test") >= 0 ? body.rules[0] : null } }) },
    ]);
    await tick();
    w.eval('instances = { s1: { sid: "s1", name: "实例一", status: "running" } };');
    w.eval("openIntercept();");
    await tick();
    ok(w.document.getElementById("interceptMask").classList.contains("open"), "拦截策略弹窗打开");
    const list = w.document.getElementById("interceptList").textContent;
    ok(list.indexOf("测试策略") >= 0 && list.indexOf("1 条规则") >= 0, "策略列表展示名称与规则数：" + list);
    ok(w.document.getElementById("interceptHint").textContent.indexOf("首条命中生效") >= 0, "提示说明匹配顺序与限制");
    const sbox = w.document.getElementById("interceptSessions").textContent;
    ok(sbox.indexOf("s1") >= 0 && sbox.indexOf("拦截中") >= 0 && sbox.indexOf("命中 3") >= 0 &&
       sbox.indexOf("mock×3") >= 0, "会话区展示激活状态、目标数、命中与动作分布：" + sbox);
    eq(w.document.getElementById("interceptSid").value, "s1", "实例下拉自动带入当前实例");
    eq(w.document.getElementById("interceptAttachPolicy").value, "p1", "策略下拉带入启用策略");
    // 编辑回填
    w.eval('editInterceptPolicy("p1");');
    eq(w.document.getElementById("interceptEditId").value, "p1", "编辑回填策略 id");
    eq(w.document.getElementById("interceptName").value, "测试策略", "编辑回填名称");
    let row = w.document.querySelector("#interceptRules .inter-rule");
    ok(!!row, "编辑回填 1 条规则行");
    eq(row.querySelector(".ir-pattern").value, "*://a.test/*", "规则行回填 URL 模式");
    eq(row.querySelector(".ir-action").value, "mock", "规则行回填动作");
    eq(row.querySelector(".ir-status").value, "201", "mock 状态码回填");
    ok(row.querySelector(".ir-header").style.display === "none", "非 header 动作隐藏请求头输入");
    ok(row.querySelector(".ir-delay").style.display === "none", "非 delay 动作隐藏延迟输入");
    // 切换动作显隐
    const actSel = row.querySelector(".ir-action");
    actSel.value = "header";
    w.eval("onInterceptActionChange(document.querySelector('#interceptRules .ir-action'));");
    ok(row.querySelector(".ir-header").style.display === "" && row.querySelector(".ir-body").style.display === "none",
      "切换为 header 时显示请求头输入并隐藏 mock 字段");
    // 切回 mock 再校验缺 URL 模式
    actSel.value = "mock";
    w.eval("onInterceptActionChange(document.querySelector('#interceptRules .ir-action'));");
    w.eval("addInterceptRule();");
    let rows = w.document.querySelectorAll("#interceptRules .inter-rule");
    eq(rows.length, 2, "新增规则行");
    rows[1].querySelector(".ir-pattern").value = "";
    const beforePost = state.calls.filter(c => c.url === "/api/intercept/policies" && c.method === "POST").length;
    await w.eval("saveInterceptPolicy()");
    eq(state.calls.filter(c => c.url === "/api/intercept/policies" && c.method === "POST").length, beforePost, "缺 URL 模式时不发保存请求");
    ok(w.document.getElementById("toast").textContent.indexOf("缺少 URL 模式") >= 0, "缺 URL 模式给出中文提示：" + w.document.getElementById("toast").textContent + " / " + w.eval("collectInterceptRules ? (function(){try{collectInterceptRules();return \"no-throw\";}catch(e){return e.message;}})() : \"undef\""));
    rows[1].querySelector(".btn-danger").click();
    // header JSON 非法
    w.eval("addInterceptRule({action:'header'});");
    rows = w.document.querySelectorAll("#interceptRules .inter-rule");
    rows[1].querySelector(".ir-pattern").value = "*://x.test/*";
    rows[1].querySelector(".ir-headers").value = "{bad";
    await w.eval("saveInterceptPolicy()");
    ok(w.document.getElementById("toast").textContent.indexOf("解析失败") >= 0, "请求头 JSON 非法时提示解析失败");
    rows[1].querySelector(".btn-danger").click();
    // 正常保存（更新 p1）
    const first = w.document.querySelector("#interceptRules .inter-rule");
    first.querySelector(".ir-action").value = "mock";
    first.querySelector(".ir-body").value = "hello";
    w.eval("onInterceptActionChange(document.querySelector('#interceptRules .ir-action'));");
    w.document.getElementById("interceptName").value = "改后策略";
    await w.eval("saveInterceptPolicy()");
    const saved = state.calls.filter(c => c.url === "/api/intercept/policies" && c.method === "POST").pop();
    ok(!!saved && saved.body.id === "p1" && saved.body.name === "改后策略", "保存更新携带策略 id 与新名称");
    eq(saved.body.rules[0].action, "mock", "保存规则携带动作");
    eq(saved.body.rules[0].body, "hello", "保存 mock 响应体");
    // 试运行
    w.document.getElementById("interceptTestUrl").value = "https://a.test/order";
    await w.eval("testInterceptDraft()");
    const tout = w.document.getElementById("interceptTestOut").textContent;
    ok(tout.indexOf("命中规则") >= 0 && tout.indexOf("返回模拟响应") >= 0, "试运行命中展示动作说明：" + tout);
    w.document.getElementById("interceptTestUrl").value = "https://b.test/order";
    await w.eval("testInterceptDraft()");
    ok(w.document.getElementById("interceptTestOut").textContent.indexOf("未命中任何规则") >= 0, "试运行未命中说明直接放行");
    // 挂载 / 卸载
    w.document.getElementById("interceptTestUrl").value = "";
    await w.eval("attachInterceptSession()");
    const putCall = state.calls.find(c => c.url === "/api/intercept/sessions/s1" && c.method === "PUT");
    ok(!!putCall && putCall.body.policy_id === "p1", "挂载会话提交 policy_id");
    await w.eval('detachInterceptSession("s1")');
    ok(state.calls.some(c => c.url === "/api/intercept/sessions/s1" && c.method === "DELETE"), "卸载会话发出 DELETE");
    // 删除策略（危险确认）
    const dp = w.eval('deleteInterceptPolicy("p1")');
    await tick();
    const danger = w.document.querySelector(".cdmp-dlg-mask .cdmp-dlg-ops button.danger");
    ok(!!danger, "删除策略弹出危险确认框");
    danger.click();
    await dp;
    await tick();
    ok(state.calls.some(c => c.url === "/api/intercept/policies/p1" && c.method === "DELETE"), "确认后发出删除策略请求");
    w.close();
  }

  // ================= 32 敏感信息泄漏扫描 =================
  console.log("\n[32 敏感信息泄漏扫描]");
  {
    const { dom, w, state } = makeDom([
      { url: "/api/leak-scan", method: "GET", reply: { body: {
        ok: true, scanned: { capture: 5, audit: 3 }, total: 2, truncated: false,
        by_severity: { high: 1, medium: 1 },
        findings: [
          { where: "capture", ref: "seq:12", title: "POST https://api.example.com/order", field: "post_data",
            kind: "aws_ak", label: "AWS Access Key", severity: "high", preview: "AKIA…LE" },
          { where: "audit", ref: "audit:0", title: "host.meta", field: "detail",
            kind: "secret_kv", label: "疑似密钥键值", severity: "medium", preview: "toke…45" },
        ],
        note: "结果只展示脱敏预览（前 4 位…后 2 位），不返回原始敏感串。",
      } } },
    ]);
    await tick();
    w.eval("openLeakScan();");
    await tick();
    ok(w.document.getElementById("leakMask").classList.contains("open"), "泄漏扫描弹窗打开");
    const sum = w.document.getElementById("leakSummary").textContent;
    ok(sum.indexOf("扫描抓包 5") >= 0 && sum.indexOf("审计 3") >= 0 && sum.indexOf("2") >= 0 &&
       sum.indexOf("高危 1") >= 0 && sum.indexOf("中危 1") >= 0, "汇总展示扫描量与严重度分布：" + sum);
    const body = w.document.getElementById("leakBody").textContent;
    ok(body.indexOf("AWS Access Key") >= 0 && body.indexOf("AKIA…LE") >= 0 &&
       body.indexOf("抓包") >= 0 && body.indexOf("字段 post_data") >= 0 && body.indexOf("seq:12") >= 0,
       "发现项展示类型、脱敏预览、位置与字段");
    ok(body.indexOf("疑似密钥键值") >= 0 && body.indexOf("审计") >= 0, "审计来源发现项渲染");
    const before = state.calls.filter(c => c.url.indexOf("/api/leak-scan") >= 0).length;
    await w.eval("loadLeakScan()");
    eq(state.calls.filter(c => c.url.indexOf("/api/leak-scan") >= 0).length, before + 1, "重新扫描再次请求接口");
    w.close();
  }

  // ================= 33 鉴权失败锁定 =================
  console.log("\n[33 鉴权失败与登录锁定]");
  {
    const { dom, w, state } = makeDom([
      { url: "/api/auth/lockouts", method: "GET", reply: { body: {
        enabled: true, threshold: 8, window_sec: 300, lock_sec: 60, locked_count: 1,
        rows: [
          { host: "1.2.3.4", locked: true, fails: 0, retry_after: 42 },
          { host: "5.6.7.8", locked: false, fails: 2, retry_after: 0 },
        ],
      } } },
      { match: u => u.indexOf("/api/auth/lockouts/") >= 0, method: "DELETE", reply: { body: { ok: true, removed: true } } },
    ]);
    await tick();
    w.eval("openLockouts();");
    await tick();
    ok(w.document.getElementById("lockoutMask").classList.contains("open"), "登录锁定弹窗打开");
    const sum = w.document.getElementById("lockoutSummary").textContent;
    ok(sum.indexOf("连续失败 8") >= 0 && sum.indexOf("锁定 60") >= 0 && sum.indexOf("统计窗口 300") >= 0 &&
       sum.indexOf("当前锁定 1") >= 0, "摘要展示阈值 / 冷却 / 窗口 / 当前锁定数：" + sum);
    const rows = w.document.querySelectorAll("#lockoutBody .sec-item");
    eq(rows.length, 2, "渲染失败 / 锁定客户端行");
    ok(rows[0].textContent.indexOf("已锁定") >= 0 && rows[0].textContent.indexOf("剩余 42 秒") >= 0, "锁定行展示剩余冷却秒数");
    ok(rows[1].textContent.indexOf("失败观察中") >= 0 && rows[1].textContent.indexOf("失败 2 次") >= 0, "观察行展示窗口内失败次数");
    await w.eval('unlockClient("1.2.3.4")');
    ok(state.calls.some(c => c.url === "/api/auth/lockouts/1.2.3.4" && c.method === "DELETE"), "解锁发出 DELETE 请求");
    ok(w.document.getElementById("toast").textContent.indexOf("已解除") >= 0, "解锁成功 toast");
    w.close();
  }

  // ================= 34 TLS 证书校验报告 =================
  console.log("\n[34 TLS 证书校验报告]");
  {
    const report = {
      ok: true, host: "example.com", port: 8443, verified: true, verify_error: "",
      tls_version: "TLSv1.3", cipher: "TLS_AES_256_GCM_SHA384 (TLSv1.3, 256位)",
      subject: "CN=example.com", issuer: "CN=Example CA",
      not_before: 1700000000, not_after: 1800000000, days_left: 35, self_signed: false,
      warnings: ["证书将在 35 天内过期"],
      chain: [{ sha256: "a".repeat(64), subject: "CN=example.com" }, { sha256: "b".repeat(64), subject: "CN=Example CA" }],
    };
    const { dom, w, state } = makeDom([
      { url: "/api/tls/inspect", method: "POST", reply: ({ body }) => ({ body: body.target === "bad.test"
        ? { ok: false, host: "bad.test", port: 443, error: "连接失败：refused" } : report }) },
    ]);
    await tick();
    w.eval("openTls();");
    ok(w.document.getElementById("tlsMask").classList.contains("open"), "TLS 弹窗打开");
    w.document.getElementById("tlsTarget").value = "example.com";
    w.document.getElementById("tlsPort").value = "8443";
    await w.eval("tlsInspectNow()");
    const post = state.calls.find(c => c.url === "/api/tls/inspect" && c.method === "POST");
    ok(!!post && post.body.target === "example.com" && post.body.port === 8443, "检测请求携带目标与端口");
    const body = w.document.getElementById("tlsBody").textContent;
    ok(body.indexOf("证书校验通过但有风险提示") >= 0 && body.indexOf("TLSv1.3") >= 0 &&
       body.indexOf("TLS_AES_256_GCM_SHA384") >= 0, "结果展示校验结论、协议版本与加密套件");
    ok(body.indexOf("CN=example.com") >= 0 && body.indexOf("CN=Example CA") >= 0 &&
       body.indexOf("35 天") >= 0 && body.indexOf("35 天内过期") >= 0, "展示主体 / 颁发者 / 剩余天数 / 风险提示");
    ok(body.indexOf("证书链（2 张）") >= 0, "展示证书链张数");
    eq(w.document.querySelectorAll("#tlsBody .sec-item").length, 3, "2 条链证书 + 1 条结论卡片");
    // 失败降级
    w.document.getElementById("tlsTarget").value = "bad.test";
    w.document.getElementById("tlsPort").value = "";
    await w.eval("tlsInspectNow()");
    const bad = w.document.getElementById("tlsBody").textContent;
    ok(bad.indexOf("检测失败") >= 0 && bad.indexOf("连接失败：refused") >= 0, "连接失败时展示原因");
    // 空目标不请求
    const before = state.calls.length;
    w.document.getElementById("tlsTarget").value = "  ";
    await w.eval("tlsInspectNow()");
    eq(state.calls.length, before, "空目标不发检测请求");
    w.close();
  }

  // ================= 35 审计日志哈希链 =================
  console.log("\n[35 审计日志哈希链]");
  {
    const { dom, w, state } = makeDom([
      { url: "/api/audit/verify", method: "GET", reply: { body: {
        ok: true, algo: "sha256", genesis: "0".repeat(64), count: 12, tip: "f".repeat(64),
        anchor_ok: true, anchor_state: "match", anchor_count: 12, checked_at: 1700000000,
      } } },
      { url: "/api/audit/export", method: "GET", reply: { body: {
        format: "cdp-audit-chain", version: 1, count: 2, rows: [], tip: "abc",
      } } },
    ]);
    await tick();
    w.eval("openAuditChain();");
    await tick();
    ok(w.document.getElementById("auditChainMask").classList.contains("open"), "审计校验弹窗打开");
    const body = w.document.getElementById("auditChainBody").textContent;
    ok(body.indexOf("锚点一致") >= 0 && body.indexOf("共 12 条审计记录") >= 0 &&
       body.indexOf("SHA256") >= 0 && body.indexOf("f".repeat(64)) >= 0 &&
       body.indexOf("锚点记录数 12") >= 0, "校验结果展示锚点结论、记录数与链尾哈希");
    w.eval('renderAuditVerify({ok:true, algo:"sha256", genesis:"0", count:3, tip:"t", anchor_ok:false, anchor_state:"mismatch"});');
    ok(w.document.getElementById("auditChainBody").textContent.indexOf("锚点不一致") >= 0, "锚点不一致时明确提示可能被篡改或截断");
    await w.eval("exportAuditChain()");
    ok(state.calls.some(c => c.url.indexOf("/api/audit/export") >= 0), "导出请求审计链接口");
    ok(w.document.getElementById("toast").textContent.indexOf("已导出带哈希链") >= 0, "导出成功 toast");
    w.close();
  }

  // ================= 36 自定义脱敏规则 =================
  console.log("\n[36 自定义脱敏规则]");
  {
    const { dom, w, state } = makeDom([
      { url: "/api/redact/rules", method: "GET", reply: { body: {
        ok: true, rules: [{ id: "r1", name: "房间", pattern: "room-\\d+", replacement: "[ROOM]", enabled: true }],
        limits: { rules: 50, pattern: 160, replacement: 40, name: 30, preview: 20000 },
        builtin: [{ id: "headers", label: "敏感请求/响应头", desc: "Authorization / Cookie 默认显示为 ***" }],
        note: "自定义规则在默认脱敏之后追加执行。",
      } } },
      { url: "/api/redact/rules", method: "POST", reply: ({ body }) => (body.pattern === "a("
        ? { status: 400, body: { detail: "正则表达式无效：missing ), unterminated subpattern" } }
        : { body: { ok: true, rule: Object.assign({ id: body.id || "r2" }, body),
            rules: [{ id: "r1", name: "房间", pattern: "room-\\d+", replacement: "[ROOM]", enabled: true }] } }) },
      { url: "/api/redact/rules/r1", method: "DELETE", reply: { body: { ok: true, removed: true, rules: [] } } },
      { url: "/api/redact/preview", method: "POST", reply: ({ body }) => {
        const n = (String(body.text).match(/room-\d+/g) || []).length;
        return { body: { ok: true, text: String(body.text).replace(/room-\d+/g, "[ROOM]"), total: n,
          hits: n ? [{ id: "r1", name: "房间", count: n }] : [], truncated: false } };
      } },
    ]);
    await tick();
    w.eval("openRedactRules();");
    await tick();
    ok(w.document.getElementById("redactMask").classList.contains("open"), "脱敏规则弹窗打开");
    const list = w.document.getElementById("redactRules").textContent;
    ok(list.indexOf("房间") >= 0 && list.indexOf("room-\\d+") >= 0 && list.indexOf("[ROOM]") >= 0 &&
       list.indexOf("启用") >= 0, "规则列表展示名称、正则、替换与启停状态：" + list);
    const builtin = w.document.getElementById("redactBuiltin").textContent;
    ok(builtin.indexOf("敏感请求/响应头") >= 0 && builtin.indexOf("Authorization") >= 0, "展示内置默认脱敏集说明");
    ok(w.document.getElementById("redactHint").textContent.indexOf("最多 50 条") >= 0, "提示规则上限");
    // 编辑回填
    w.eval('editRedactRule("r1");');
    eq(w.document.getElementById("redactEditId").value, "r1", "编辑回填规则 id");
    eq(w.document.getElementById("redactName").value, "房间", "编辑回填名称");
    eq(w.document.getElementById("redactPattern").value, "room-\\d+", "编辑回填正则");
    eq(w.document.getElementById("redactEnabled").checked, true, "编辑回填启用状态");
    // 非法正则保存 → 服务端 400 文案 toast，不抛未捕获异常
    w.document.getElementById("redactName").value = "坏规则";
    w.document.getElementById("redactPattern").value = "a(";
    await w.eval("saveRedactRule()");
    ok(w.document.getElementById("toast").textContent.indexOf("正则表达式无效") >= 0, "非法正则展示服务端中文原因：" + w.document.getElementById("toast").textContent);
    // 新建保存
    w.eval("resetRedactForm();");
    eq(w.document.getElementById("redactEditId").value, "", "清空表单重置编辑 id");
    w.document.getElementById("redactName").value = "订单号";
    w.document.getElementById("redactPattern").value = "order-\\d+";
    w.document.getElementById("redactReplacement").value = "***";
    await w.eval("saveRedactRule()");
    const post = state.calls.filter(c => c.url === "/api/redact/rules" && c.method === "POST").pop();
    ok(!!post && post.body.name === "订单号" && post.body.pattern === "order-\\d+" &&
       post.body.replacement === "***" && post.body.enabled === true && !("id" in post.body),
       "新建保存提交名称 / 正则 / 替换 / 启用，且不带 id");
    ok(w.document.getElementById("toast").textContent.indexOf("脱敏规则已保存") >= 0, "保存成功 toast");
    eq(w.document.getElementById("redactName").value, "", "保存后重置表单");
    // 即时预览（防抖）
    const pv = w.document.getElementById("redactPreviewInput");
    pv.value = "room-1 room-2";
    const beforePv = state.calls.filter(c => c.url === "/api/redact/preview").length;
    w.eval("onRedactPreviewInput(); onRedactPreviewInput(); onRedactPreviewInput();");
    await tick(330);
    eq(state.calls.filter(c => c.url === "/api/redact/preview").length, beforePv + 1, "防抖后只发一次预览请求");
    eq(w.document.getElementById("redactPreviewOut").textContent, "[ROOM] [ROOM]", "预览输出展示替换结果");
    const hits = w.document.getElementById("redactPreviewHits").textContent;
    ok(hits.indexOf("共替换 2 处") >= 0 && hits.indexOf("房间 ×2") >= 0, "预览命中统计：" + hits);
    pv.value = "   ";
    w.eval("onRedactPreviewInput();");
    await tick(300);
    eq(w.document.getElementById("redactPreviewOut").textContent, "", "空文本清空预览输出");
    // 删除（危险确认）
    const dp = w.eval('deleteRedactRule("r1")');
    await tick();
    const danger = w.document.querySelector(".cdmp-dlg-mask .cdmp-dlg-ops button.danger");
    ok(!!danger, "删除规则弹出危险确认框");
    danger.click();
    await dp;
    await tick();
    ok(state.calls.some(c => c.url === "/api/redact/rules/r1" && c.method === "DELETE"), "确认后发出删除规则请求");
    w.close();
  }

  // ================= 入口与弹窗骨架 =================
  console.log("\n[入口与弹窗]");
  {
    const { dom, w } = makeDom([]);
    await tick();
    for (const fn of ["openIntercept", "openLeakScan", "openLockouts", "openTls", "openAuditChain", "openRedactRules"]) {
      ok(w.eval("typeof " + fn) === "function", "入口函数已定义：" + fn);
    }
    for (const id of ["interceptMask", "leakMask", "lockoutMask", "tlsMask", "auditChainMask", "redactMask"]) {
      ok(!!w.document.getElementById(id), "弹窗节点存在：" + id);
    }
    ok(w.document.body.textContent.indexOf("安全与合规") >= 0, "工具菜单包含「安全与合规」分组");
    w.close();
  }

  console.log(`\n${passed} passed, ${failed} failed`);
  process.exit(failed ? 1 : 0);
})();
