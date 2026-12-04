/**
 * 密钥票据化的前端逻辑测试（jsdom）。
 * 契约：
 *   - ticketValid()：有票据且未过期才为真
 *   - keyQuery()：有效票据优先拼 ticket=，无票据回退 key=（不阻塞 UI）
 *   - refreshTicket()：调 /api/ticket 成功后更新票据与过期时刻，并安排续期定时器
 *   - refreshTicket() 失败时票据状态不变，稍后重试
 *   - saveKey() 换密钥后重新拉票据（refreshTicket 被调用）
 * 运行：node test_tickets_ui.js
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
  vc.on("jsdomError", () => {});
  const dom = new JSDOM(html, {
    runScripts: "dangerously", url: "https://example.test/", virtualConsole: vc,
    beforeParse(w) {
      w.fetch = async () => ({ ok: true, json: async () => ({}) });
      w.WebSocket = class { constructor() {} close() {} send() {} };
      w.alert = () => {}; w.confirm = () => true;
    }
  });
  loadPanelScripts(dom.window);
  return dom.window;
}

function setup(w) {
  w.eval(`
    apiKey = "long-term-key";
    authRequired = true;
    uiTicket = { v: "", exp: 0, ttl: 60 };
    if (uiTicketTimer) clearTimeout(uiTicketTimer);
    uiTicketTimer = null;
    render = function () {};
  `);
}

async function main() {
  // 1. 无票据时 keyQuery 回退 key
  {
    const w = makeDom(); setup(w);
    ok(!w.eval("ticketValid()"), "初始无票据 ticketValid 为假");
    eq(w.eval(`keyQuery("/ws/x")`), "/ws/x?key=long-term-key", "无票据回退 key=");
    w.close();
  }

  // 2. 有效票据优先
  {
    const w = makeDom(); setup(w);
    w.eval(`
      uiTicket.v = "tk-abc";
      uiTicket.exp = Date.now() + 30000;
    `);
    eq(w.eval(`keyQuery("/ws/x")`), "/ws/x?ticket=tk-abc", "有效票据拼 ticket=");
    eq(w.eval(`keyQuery("/ws/x?a=1")`), "/ws/x?a=1&ticket=tk-abc", "已有查询串时用 & 连接");
    w.close();
  }

  // 3. 过期票据回退 key
  {
    const w = makeDom(); setup(w);
    w.eval(`
      uiTicket.v = "tk-old";
      uiTicket.exp = Date.now() - 1;
    `);
    ok(!w.eval("ticketValid()"), "过期票据 ticketValid 为假");
    eq(w.eval(`keyQuery("/ws/x")`), "/ws/x?key=long-term-key", "过期票据回退 key=");
    w.close();
  }

  // 4. refreshTicket 成功：更新票据 + 安排续期定时器
  {
    const w = makeDom(); setup(w);
    let ticketCalls = 0;
    w.eval(`
      api = async function (url) {
        if (url === "/api/ticket") { window.__ticketCalls++; return { ticket: "tk-new", ttl: 60 }; }
        return {};
      };
      window.__ticketCalls = 0;
    `);
    await w.eval("refreshTicket()");
    eq(w.eval("window.__ticketCalls"), 1, "refreshTicket 调用了 /api/ticket");
    eq(w.eval("uiTicket.v"), "tk-new", "票据已更新");
    ok(w.eval("ticketValid()"), "更新后 ticketValid 为真");
    ok(w.eval("uiTicketTimer !== null"), "已安排续期定时器");
    w.eval("if (uiTicketTimer) clearTimeout(uiTicketTimer); uiTicketTimer = null;");
    w.close();
  }

  // 5. refreshTicket 失败：票据状态不变（回退 key 不阻塞）
  {
    const w = makeDom(); setup(w);
    w.eval(`
      api = async function () { throw new Error("network down"); };
    `);
    await w.eval("refreshTicket()");
    eq(w.eval("uiTicket.v"), "", "失败时票据仍为空");
    eq(w.eval(`keyQuery("/ws/x")`), "/ws/x?key=long-term-key", "失败后 keyQuery 仍可用 key");
    w.eval("if (uiTicketTimer) clearTimeout(uiTicketTimer); uiTicketTimer = null;");
    w.close();
  }

  // 6. 无密钥时 refreshTicket 直接返回
  {
    const w = makeDom();
    w.eval(`
      apiKey = "";
      authRequired = true;
      window.__called = false;
      api = async function () { window.__called = true; return {}; };
    `);
    await w.eval("refreshTicket()");
    ok(!w.eval("window.__called"), "无密钥时不请求票据");
    w.close();
  }

  // 7. inspector wsPath 用 ticket（devtools 页直连本地代理路径）
  {
    const w = makeDom(); setup(w);
    w.eval(`
      uiTicket.v = "tk-dt";
      uiTicket.exp = Date.now() + 30000;
      authRequired = true; apiKey = "long-term-key";
    `);
    const wsPath = w.eval(`
      (function () {
        const authQ = !apiKey ? "" : (ticketValid()
          ? "?ticket=" + encodeURIComponent(uiTicket.v)
          : "?key=" + encodeURIComponent(apiKey));
        return location.host + "/9223/devtools/page/T1" + authQ;
      })();
    `);
    ok(wsPath.indexOf("ticket=tk-dt") >= 0, "inspector wsPath 用 ticket 而非 key");
    ok(wsPath.indexOf("long-term-key") < 0, "wsPath 不再包含长期密钥");
    w.close();
  }

  // 8. devtools.html 同屏页复用票据（S1）：URL / iframe / ws / API 不再拼长期 key
  {
    const dtHtml = fs.readFileSync(path.join(__dirname, "app", "templates", "devtools.html"), "utf8");
    ok(dtHtml.includes('QS.get("ticket")'), "devtools 页读取 URL ticket");
    ok(dtHtml.includes('fetch("/api/ticket"'), "devtools 页可 POST /api/ticket 换票");
    ok(dtHtml.includes('return CDMP_SHARED.keyQuery(url, apiKey, uiTicket)'), "devtools keyQuery 优先级由共享层统一判定");
    ok(dtHtml.includes('if (e.origin !== location.origin) return;'), "devtools postMessage 校验 origin (S6)");
    ok(dtHtml.includes('await ensureTicket()'), "devtools iframe 重载前先确认票据有效");
    ok(!/&key=" \+ encodeURIComponent\(apiKey\)/.test(dtHtml), "devtools iframe/src 不再拼长期 key");
    ok(!/devtools\/page\/" \+ targetTid \+\s*\n\s*\(apiKey/.test(dtHtml), "devtools wsPath 不再拼长期 key");
  }

  // 9. M-06：saveSettings 保留详情栏维护的 captureMode/snapRate（不静默丢字段）
  {
    const w = makeDom(); setup(w);
    w.document.getElementById("setPreview").value = "1";
    w.document.getElementById("setPage").value = "1";
    w.document.getElementById("setScale").value = "1";
    w.document.getElementById("setAutoSwitchTab").checked = false;
    w.eval(`
      settings = { preview: "1", page: "1", scale: "1", autoSwitchTab: false,
                   quality: "high", captureMode: "snap", snapRate: "eco" };
      screenLocked = false; autoSwitchBeforeLock = false;
      resetFrameState = function () {}; closeSettings = function () {};
      render = function () {}; toast = function () {};
    `);
    await w.eval("saveSettings()");
    const s = JSON.parse(w.eval("JSON.stringify(settings)"));
    eq(s.captureMode, "snap", "saveSettings 保留 captureMode");
    eq(s.snapRate, "eco", "saveSettings 保留 snapRate");
    eq(s.quality, "high", "saveSettings 保留 quality");
    const stored = JSON.parse(w.eval("localStorage.getItem(SETTINGS_KEY) || '{}'"));
    eq(stored.captureMode, "snap", "localStorage 持久化里也保留 captureMode");
    eq(stored.snapRate, "eco", "localStorage 持久化里也保留 snapRate");
    w.close();
  }

  // 10. M-13：票据就绪后再连 /ws/state——首连 URL 带 ticket 而非长期 key
  {
    const w = makeDom(); setup(w);
    w.eval(`
      apiKey = "long-term-key"; authRequired = true;
      window.__wsUrls = [];
      WebSocket = class {
        constructor(url) { window.__wsUrls.push(String(url)); this.readyState = 1; }
        close() {} send() {}
      };
      api = async (url) => url === "/api/ticket" ? { ticket: "tk-boot", ttl: 60 } : {};
      stateWs = null; stateWsManualClose = true;
      if (stateWsRetry) { clearTimeout(stateWsRetry); stateWsRetry = null; }
    `);
    await w.eval("refreshTicket().then(connectStateWs)");
    await new Promise(r => setTimeout(r, 30));
    const urls = w.eval("window.__wsUrls");
    ok(urls.length >= 1, "connectStateWs 已建连");
    ok(urls[0].includes("ticket=tk-boot"), "WS 首连 URL 带 ticket（正常路径先有票）");
    ok(!urls[0].includes("long-term-key"), "WS 首连 URL 不带长期 key");
    w.eval("if (uiTicketTimer) clearTimeout(uiTicketTimer); uiTicketTimer = null;");
    w.close();
  }

  // 10b. M-13：票据失败仍回退 key 建连（可用性优先，快速失败不阻塞）
  {
    const w = makeDom(); setup(w);
    w.eval(`
      apiKey = "long-term-key"; authRequired = true;
      window.__wsUrls = [];
      WebSocket = class { constructor(url) { window.__wsUrls.push(String(url)); this.readyState = 1; } close() {} send() {} };
      api = async () => { throw new Error("ticket down"); };
      stateWs = null; stateWsManualClose = true;
    `);
    await w.eval("refreshTicket().then(connectStateWs)");
    await new Promise(r => setTimeout(r, 30));
    const urls = w.eval("window.__wsUrls");
    ok(urls.length >= 1 && urls[0].includes("key=long-term-key"), "票据失败回退 key 仍建连");
    w.eval("if (uiTicketTimer) clearTimeout(uiTicketTimer); uiTicketTimer = null;");
    w.close();
  }

  // 11. M-12：cast.html 票据续期与初始化顺序（静态断言；行为模式与 devtools 页同款逻辑一致）
  {
    const castHtml = fs.readFileSync(path.join(__dirname, "app", "templates", "cast.html"), "utf8");
    ok(/refreshTicket\(\)\.then\(load\)/.test(castHtml), "cast 页先换票再 load（首屏请求不带长期 key）");
    ok(castHtml.includes("scheduleTicketRenewal"), "cast 页票据有 TTL 过半续期定时器");
    ok(castHtml.includes("uiTicketPending"), "cast 页换票有 in-flight 守卫");
    ok(/beforeunload[\s\S]{0,200}uiTicketTimer\)\s*clearTimeout/.test(castHtml), "cast 页 beforeunload 清理续期定时器");
    ok(castHtml.includes("console.warn"), "cast 页换票失败有显式降级提示（不静默）");
  }

  // 12. R3-04：没有长期 key 时，有效票据仍要进 URL；无凭据时保持原样
  {
    const w = makeDom(); setup(w);
    w.eval('apiKey = ""; uiTicket = { v: "tk-only", exp: Date.now() + 30000, ttl: 60 };');
    eq(w.eval('keyQuery("/ws/x")'), "/ws/x?ticket=tk-only", "无 key 但有票据时拼 ticket=");
    w.eval('uiTicket.exp = Date.now() - 1;');
    eq(w.eval('keyQuery("/ws/x")'), "/ws/x", "票据与 key 都没有时不拼凭据");
    w.close();
  }

  // 13. R3-05：401 换票成功后重试原请求，且不误弹密钥框
  {
    const w = makeDom(); setup(w);
    w.eval('apiKey = "long-term-key"; authRequired = true; uiTicket = { v: "", exp: 0, ttl: 60 };');
    const calls = [];
    // 用唯一 probe 参数区分本次请求与后台轮询；面板凭据走 X-API-Key 头，URL 本身不变。
    let armed = true;
    w.fetch = async function (url) {
      const u = String(url); calls.push(u);
      if (u.indexOf("/api/ticket") !== -1) {
        return { status: 200, ok: true, json: async () => ({ ticket: "tk-fresh", ttl: 60 }) };
      }
      if (armed && u.indexOf("probe=1") !== -1) {
        armed = false;
        return { status: 401, ok: false, statusText: "Unauthorized", json: async () => ({ detail: "expired" }) };
      }
      return { status: 200, ok: true, json: async () => ({ ok: true }) };
    };
    const result = await w.eval('api("/api/list?probe=1")');
    const relevant = calls.filter(u => u.indexOf("probe=1") !== -1);
    eq(result.ok, true, "换票成功后原请求重试并成功");
    eq(relevant.length, 2, "probe 请求先 401 后重试，共两次");
    ok(calls.findIndex(u => u.indexOf("/api/ticket") !== -1) >= 0, "中间调用了 /api/ticket 换票");
    eq(relevant[1], "/api/list?probe=1", "重试用同一个 URL（面板凭据走 X-API-Key 头）");
    ok(w.eval("ticketValid()"), "票据已更新为有效");
    ok(!w.document.getElementById("keyMask").classList.contains("open"), "换票成功不弹密钥框");
    w.close();
  }

  // 14. R3-05：换票失败仍明确提示刷新并弹密钥框
  {
    const w = makeDom(); setup(w);
    w.eval('apiKey = "long-term-key"; authRequired = true; uiTicket = { v: "", exp: 0, ttl: 60 };');
    w.fetch = async function (url) {
      return String(url).indexOf("/api/ticket") !== -1
        ? { status: 401, ok: false, statusText: "Unauthorized", json: async () => ({ detail: "bad key" }) }
        : { status: 401, ok: false, statusText: "Unauthorized", json: async () => ({ detail: "expired" }) };
    };
    const out = await w.eval('api("/api/list").then(() => "OK", e => "ERR:" + e.message)');
    ok(String(out).indexOf("ERR:") === 0, "换票失败原请求仍报错");
    ok(w.document.getElementById("keyMask").classList.contains("open"), "换票失败弹密钥框");
    ok(w.document.getElementById("keyHint").textContent.indexOf("凭证已过期，请刷新页面") !== -1,
      "提示文案为「凭证已过期，请刷新页面」而非误报密钥无效");
    w.close();
  }

  // 15. R3-06：observer 也要识别 raw 祖先，动态插入的用户数据不会被异步翻译
  {
    const w = makeDom();
    w.applyLang("en");
    w.document.getElementById("reuseName").innerHTML = '<option value="x">关闭</option>';
    await new Promise(r => setTimeout(r, 30));
    eq(w.document.querySelector("#reuseName option").textContent, "关闭",
      "动态插入 raw 容器的用户数据不被 observer 翻译");
    w.close();
  }

  console.log(`\n${passed} passed, ${failed} failed`);
  process.exit(failed ? 1 : 0);
}

main().catch(e => { console.error(e); process.exit(1); });
