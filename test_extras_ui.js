/**
 * 扩展功能前端回归（jsdom）：环境指纹自检 / Cookies / 代理池 / 保险库。
 * 运行：node test_extras_ui.js
 */
const fs = require("fs");
const path = require("path");
const { JSDOM, VirtualConsole } = require("jsdom");
const { loadPanelScripts } = require("./test_support");

const html = fs.readFileSync(path.join(__dirname, "app", "templates", "index.html"), "utf8");

let passed = 0, failed = 0;
function ok(cond, msg) {
  if (cond) { passed++; console.log("  ok  -", msg); }
  else { failed++; console.log("  FAIL-", msg); }
}
function eq(a, b, msg) { ok(a === b, `${msg} (期望 ${JSON.stringify(b)}, 实际 ${JSON.stringify(a)})`); }

function makeDom() {
  const vc = new VirtualConsole();
  const jsErrors = [];
  vc.on("jsdomError", e => jsErrors.push(e.message));
  const dom = new JSDOM(html, {
    runScripts: "dangerously", url: "https://example.test/", virtualConsole: vc,
    beforeParse(w) {
      w.fetch = async () => ({ ok: true, json: async () => ({}) });
      w.WebSocket = class { constructor() {} close() {} send() {} };
      w.alert = () => {}; w.confirm = () => true;
      w.setInterval = () => 0; w.clearInterval = () => {};
    }
  });
  loadPanelScripts(dom.window);
  dom.window.__jsErrors = jsErrors;
  return dom.window;
}

const FAKE = {
  "sid-aaaa1111xxxxxxxx": { sid: "sid-aaaa1111xxxxxxxx", name: "shop", status: "running" },
  "sid-bbbb2222xxxxxxxx": { sid: "sid-bbbb2222xxxxxxxx", status: "running" },
};
const SESS = {
  "tabs_sid-aaaa1111xxxxxxxx": JSON.stringify([{ id: "tid-aaaa" }]),
  "tabs_sid-bbbb2222xxxxxxxx": JSON.stringify([{ id: "tid-bbbb" }]),
};

(async () => {
  console.log("[DOM] 新增元素与图标");
  {
    const w = makeDom();
    ["fpMask", "cookiesMask", "proxyPoolMask", "vaultMask", "fpResult", "cookiesSid",
     "proxyPoolText", "proxyPoolPreview", "vaultStatus", "vaultSecrets"].forEach(id => {
      ok(!!w.document.getElementById(id), "存在元素 #" + id);
    });
    ok(!!w.document.getElementById("i-fingerprint"), "指纹图标已定义");
    ok(!!w.document.getElementById("i-cookie"), "Cookies 图标已定义");
    const menu = w.document.getElementById("toolMenu").textContent;
    ["环境指纹自检", "Cookies 导出/注入", "代理池批量创建", "保险库"].forEach(t => {
      ok(menu.indexOf(t) >= 0, "工具菜单含「" + t + "」");
    });
    eq(w.__jsErrors.length, 0, "加载无 JS 异常");
    w.close();
  }

  console.log("[代理池] 解析：保序/去重/跳过非法");
  {
    const w = makeDom();
    const r = w.parseProxyPoolText(
      "http://1.2.3.4:8080\n# 注释\nsocks5://5.6.7.8:1080\nhttp://1.2.3.4:8080\nnot-a-proxy\n\n");
    eq(r.proxies.length, 2, "解析出 2 个有效代理");
    eq(r.proxies[0], "http://1.2.3.4:8080", "第 1 个代理保序");
    eq(r.proxies[1], "socks5://5.6.7.8:1080", "第 2 个代理保序");
    eq(r.skipped, 2, "跳过 1 重复 + 1 非法");
    ok(w.parseProxyPoolText("ftp://x:21").proxies.length === 0, "ftp 协议被拒绝");
    ok(w.parseProxyPoolText("https://a.com:443/path").proxies.length === 1, "https 带路径被接受");
    w.close();
  }

  console.log("[指纹] 采集与并排对比渲染");
  {
    const w = makeDom();
    w.eval("instances = " + JSON.stringify(FAKE) + "; selectedSid = 'sid-aaaa1111xxxxxxxx';");
    for (const [k, v] of Object.entries(SESS)) w.sessionStorage.setItem(k, v);
    eq(w.collectBatchTargets().length, 2, "collectBatchTargets 收集到 2 个目标");

    const calls = [];
    w.eval("api = function(url, opts) { window.__calls.push({url:url, body:JSON.parse(opts.body)}); return window.__apiResult; };");
    w.__calls = calls;
    // 指纹接口返回两个实例的采集结果，canvas 哈希不同 → 判定 good
    w.__apiResult = Promise.resolve({ results: [
      { sid: "sid-aaaa1111xxxxxxxx", tid: "tid-aaaa", ok: true, fingerprint: {
          ua: "UA-A", language: "zh-CN", timezone: "Asia/Shanghai", canvasHash: "aaa111",
          webgl: { renderer: "GPU-A", unmaskedRenderer: "GPU-A" }, audioHash: "aud-a" } },
      { sid: "sid-bbbb2222xxxxxxxx", tid: "tid-bbbb", ok: true, fingerprint: {
          ua: "UA-B", language: "en-US", timezone: "America/New_York", canvasHash: "bbb222",
          webgl: { renderer: "GPU-B", unmaskedRenderer: "GPU-B" }, audioHash: "aud-b" } },
    ]});

    w.openFingerprint();
    ok(w.document.getElementById("fpMask").classList.contains("open"), "指纹弹窗打开");
    w.runFingerprint();
    await new Promise(r => setTimeout(r, 0));
    const fpCalls = calls.filter(c => c.url === "/api/fingerprint/probe");
    eq(fpCalls.length, 1, "发起 1 次 /api/fingerprint/probe 请求");
    eq(fpCalls[0].body.targets.length, 2, "请求体含 2 个目标");
    const result = w.document.getElementById("fpResult");
    ok(result.innerHTML.indexOf("采集状态") >= 0, "结果渲染出采集状态行");
    ok(result.innerHTML.indexOf("canvasHash") >= 0, "结果渲染出 canvasHash 字段");
    ok(result.innerHTML.indexOf("shop") >= 0, "表头用实例显示名 shop");
    ok(result.querySelector(".fp-verdict.good") !== null, "哈希不同 → 判定为 good");
    w.close();
  }

  console.log("[指纹] 哈希相同 → 判定 bad");
  {
    const w = makeDom();
    w.eval("instances = " + JSON.stringify(FAKE) + ";");
    for (const [k, v] of Object.entries(SESS)) w.sessionStorage.setItem(k, v);
    w.eval("api = function() { return window.__apiResult; };");
    w.__apiResult = Promise.resolve({ results: [
      { sid: "s1", ok: true, fingerprint: { canvasHash: "same", webgl: {renderer:"X"}, audioHash: "a" } },
      { sid: "s2", ok: true, fingerprint: { canvasHash: "same", webgl: {renderer:"X"}, audioHash: "a" } },
    ]});
    w.runFingerprint();
    await new Promise(r => setTimeout(r, 0));
    ok(w.document.getElementById("fpResult").querySelector(".fp-verdict.bad") !== null,
       "哈希相同 → 判定为 bad");
    w.close();
  }

  console.log("[Cookies] 下拉构建与操作");
  {
    const w = makeDom();
    w.eval("instances = " + JSON.stringify(FAKE) + "; selectedSid = 'sid-bbbb2222xxxxxxxx';");
    w.openCookies();
    const sel = w.document.getElementById("cookiesSid");
    eq(sel.options.length, 2, "实例下拉含 2 项");
    eq(sel.value, "sid-bbbb2222xxxxxxxx", "默认选中当前实例");
    ok(sel.options[0].text.indexOf("shop") >= 0 || sel.options[1].text.indexOf("shop") >= 0,
       "下拉显示实例显示名 shop");

    const calls = [];
    w.eval("api = function(url, opts) { window.__calls.push({url:url, body: opts.body ? JSON.parse(opts.body) : null}); return window.__apiResult; };");
    w.__calls = calls;
    w.__apiResult = Promise.resolve({ count: 2, cookies: [{name:"a",value:"1"},{name:"b",value:"2"}] });
    w.exportCookies();
    await new Promise(r => setTimeout(r, 0));
    const expCalls = calls.filter(c => c.url === "/api/cookies/export");
    eq(expCalls.length, 1, "导出请求发起 1 次");
    eq(expCalls[0].body.sid, "sid-bbbb2222xxxxxxxx", "导出带选中 sid");
    const out = JSON.parse(w.document.getElementById("cookiesOut").value);
    eq(out.length, 2, "导出结果写入文本框（2 条）");

    w.__apiResult = Promise.resolve({ imported: 1, skipped: 1, errors: [] });
    w.document.getElementById("cookiesIn").value = '[{"name":"a","value":"1"}]';
    w.importCookies();
    await new Promise(r => setTimeout(r, 0));
    const impCalls = calls.filter(c => c.url === "/api/cookies/import");
    eq(impCalls.length, 1, "注入请求发起 1 次");
    eq(impCalls[0].body.cookies.length, 1, "注入带解析出的数组");
    ok(w.document.getElementById("cookiesMsg").textContent.indexOf("已注入 1") >= 0, "注入结果显示成功数");
    w.close();
  }

  console.log("[保险库] 状态渲染与密钥列表");
  {
    const w = makeDom();
    const calls = [];
    w.eval("api = function(url, opts) { window.__calls.push({url:url, method:(opts && opts.method) || 'GET', body: opts && opts.body ? JSON.parse(opts.body) : null}); if(url==='/api/vault/status') return window.__status; return Promise.resolve({}); };");
    w.__calls = calls;
    w.__status = Promise.resolve({ initialized: false, unlocked: false, count: 0 });
    w.openVault();
    await new Promise(r => setTimeout(r, 0));
    ok(w.document.getElementById("vaultStatus").textContent.indexOf("尚未创建") >= 0, "未初始化状态文案");
    ok(w.document.getElementById("vaultForm").style.display !== "none", "未初始化显示表单");

    w.__status = Promise.resolve({ initialized: true, unlocked: true, count: 2 });
    w.eval("api = function(url, opts) { if(url==='/api/vault/status') return window.__status; if(url==='/api/vault/secrets') return Promise.resolve({names:['proxy-pw','2fa-key']}); return Promise.resolve({}); };");
    w.refreshVaultStatus();
    await new Promise(r => setTimeout(r, 0));
    ok(w.document.getElementById("vaultStatus").classList.contains("unlocked"), "解锁态样式");
    await new Promise(r => setTimeout(r, 0));
    ok(w.document.getElementById("vaultSecretList").textContent.indexOf("proxy-pw") >= 0, "密钥列表渲染");
    w.close();
  }

  console.log(`\n结果: ${passed} passed, ${failed} failed`);
  process.exit(failed ? 1 : 0);
})().catch(e => { console.error(e); process.exit(1); });
