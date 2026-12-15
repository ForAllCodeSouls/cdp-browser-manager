/**
 * 时区一致化前端回归（jsdom）：新建弹窗时区选择、记忆、提交字段、模板读写、详情展示。
 *
 * 运行：node test_timezone_ui.js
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

(async () => {
  console.log("[时区] DOM 与常量");
  {
    const w = makeDom();
    const sel = w.document.getElementById("createTimezone");
    ok(!!sel, "时区下拉已加入新建弹窗");
    ok(!!w.CDMP_CONST.STORAGE.createTimezone, "时区记忆常量已定义");
    eq(w.CDMP_CONST.STORAGE.createTimezone, "cdpManagerCreateTimezone", "localStorage 键名");
    const values = Array.from(sel.options).map(o => o.value);
    ok(values.indexOf("Asia/Shanghai") >= 0 && values.indexOf("UTC") >= 0, "包含常用 IANA 时区项");
    eq(values[0], "", "首项为空值（跟随容器默认）");
    ok(/id="createTimezone"[^>]*onchange="onTimezoneChange\(\)"/.test(html), "下拉绑定 onTimezoneChange");
    eq(w.__jsErrors.length, 0, "加载无 JS 异常");
    w.close();
  }

  console.log("[时区] tzValid 与后端 normalize_timezone 同口径");
  {
    const w = makeDom();
    ok(w.tzValid("Asia/Shanghai"), "合法 IANA 名通过");
    ok(w.tzValid("America/Argentina/Buenos_Aires"), "三段式时区通过");
    ok(w.tzValid(""), "空串允许（跟随默认）");
    ok(!w.tzValid("../etc/passwd"), "路径穿越拒绝");
    ok(!w.tzValid("/etc/passwd"), "前导斜杠拒绝");
    ok(!w.tzValid("Asia//Shanghai"), "空段拒绝");
    ok(!w.tzValid("Asia/Shang hai"), "空格拒绝");
    ok(!w.tzValid("a".repeat(49)), "超长拒绝");
    ok(!w.tzValid("Asia/Shanghai;ls"), "命令分隔符拒绝");
    w.close();
  }

  console.log("[时区] 选择记忆与回填");
  {
    const w = makeDom();
    w.localStorage.setItem("cdpManagerCreateTimezone", "Asia/Tokyo");
    w.openCreate("temp");
    eq(w.document.getElementById("createTimezone").value, "Asia/Tokyo", "打开弹窗回填上次选择");
    w.document.getElementById("createTimezone").value = "Europe/Berlin";
    w.onTimezoneChange();
    eq(w.localStorage.getItem("cdpManagerCreateTimezone"), "Europe/Berlin", "切换即时写入记忆");
    w.close();

    const w2 = makeDom();
    w2.localStorage.setItem("cdpManagerCreateTimezone", "../evil");
    w2.openCreate("temp");
    eq(w2.document.getElementById("createTimezone").value, "", "被篡改/非法记忆回落默认项");
    w2.close();

    const w3 = makeDom();
    w3.localStorage.setItem("cdpManagerCreateTimezone", "Mars/Olympus");
    w3.openCreate("temp");
    eq(w3.document.getElementById("createTimezone").value, "", "不在选项里的记忆回落默认项");
    w3.close();
  }

  console.log("[时区] 创建提交携带 timezone");
  {
    const w = makeDom();
    const calls = [];
    w.fetch = async (url, opts) => {
      calls.push({ url: String(url), method: (opts || {}).method, body: (opts || {}).body });
      if (/\/instance\/new/.test(String(url))) {
        return { ok: true, status: 200, json: async () => ({ sid: "newsid-1", status: "creating" }) };
      }
      if (/\/api\/list/.test(String(url))) {
        return { ok: true, status: 200, json: async () => ({ instances: {}, profiles: [], host_errors: [] }) };
      }
      return { ok: true, status: 200, json: async () => ({}) };
    };
    w.document.getElementById("createTimezone").value = "Europe/Berlin";
    w.confirmCreate();
    await new Promise(r => setTimeout(r, 80));
    const post = calls.find(c => /\/instance\/new/.test(c.url));
    ok(!!post, "发起了创建请求");
    const body = post ? JSON.parse(post.body) : {};
    eq(body.timezone, "Europe/Berlin", "创建 body 带 timezone");
    eq(w.localStorage.getItem("cdpManagerCreateTimezone"), "Europe/Berlin", "提交成功后记住选择");
    w.close();

    // 默认项提交空串（后端不注入 TZ）
    const w2 = makeDom();
    const calls2 = [];
    w2.fetch = async (url, opts) => {
      calls2.push({ url: String(url), body: (opts || {}).body });
      if (/\/instance\/new/.test(String(url))) {
        return { ok: true, status: 200, json: async () => ({ sid: "newsid-2", status: "creating" }) };
      }
      if (/\/api\/list/.test(String(url))) {
        return { ok: true, status: 200, json: async () => ({ instances: {}, profiles: [], host_errors: [] }) };
      }
      return { ok: true, status: 200, json: async () => ({}) };
    };
    w2.confirmCreate();
    await new Promise(r => setTimeout(r, 80));
    const post2 = calls2.find(c => /\/instance\/new/.test(c.url));
    eq(post2 ? JSON.parse(post2.body).timezone : null, "", "未选择时区提交空串");
    w2.close();
  }

  console.log("[时区] 模板保存与应用");
  {
    const w = makeDom();
    const calls = [];
    w.fetch = async (url, opts) => {
      calls.push({ url: String(url), method: (opts || {}).method, body: (opts || {}).body });
      return { ok: true, status: 200, json: async () => ({ templates: [] }) };
    };
    w.document.getElementById("createTimezone").value = "Asia/Seoul";
    w.document.getElementById("tplName").value = "带时区模板";
    w.saveCurrentAsTemplate();
    await new Promise(r => setTimeout(r, 60));
    const post = calls.find(c => /\/api\/templates/.test(c.url) && c.method === "POST");
    ok(!!post, "模板保存请求已发出");
    eq(post ? JSON.parse(post.body).config.timezone : null, "Asia/Seoul", "模板 config 带 timezone");

    // 应用模板：时区写回下拉（在 openCreate 回填之后覆盖）
    w.localStorage.setItem("cdpManagerCreateTimezone", "Asia/Shanghai");
    w.tplCache = [{ id: "t1", name: "tpl", config: { timezone: "America/New_York", profile_mode: "ephemeral" } }];
    w.fetch = async () => ({ ok: true, status: 200, json: async () => ({ templates: w.tplCache }) });
    w.applyTpl("t1");
    await new Promise(r => setTimeout(r, 40));
    eq(w.document.getElementById("createTimezone").value, "America/New_York", "应用模板后时区生效");
    w.close();
  }

  console.log("[时区] 详情栏展示实例时区");
  {
    const w = makeDom();
    const FAKE = {
      "sid-tz-1": { sid: "sid-tz-1", status: "running", host: "local", debug_port: 9222,
        browser_mode: "headless", profile_mode: "ephemeral", timezone: "Asia/Shanghai" },
      "sid-tz-2": { sid: "sid-tz-2", status: "running", host: "local", debug_port: 9223,
        browser_mode: "headless", profile_mode: "ephemeral", timezone: "" },
    };
    w.eval("instances = " + JSON.stringify(FAKE) + "; selectedSid = 'sid-tz-1'; render();");
    const d1 = w.document.getElementById("detail") ? w.document.getElementById("detail").innerHTML : "";
    ok(d1.indexOf("Asia/Shanghai") >= 0, "详情栏显示实例时区");
    w.eval("selectedSid = 'sid-tz-2'; render();");
    const d2 = w.document.getElementById("detail") ? w.document.getElementById("detail").innerHTML : "";
    ok(d2.indexOf("时区") < 0, "未设置时区的实例不显示该行");
    eq(w.__jsErrors.length, 0, "渲染过程无 JS 异常");
    w.close();
  }

  console.log("\n结果: " + passed + " 通过, " + failed + " 失败");
  process.exit(failed ? 1 : 0);
})().catch(e => { console.error("FATAL", e); process.exit(1); });
