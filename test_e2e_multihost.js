/**
 * 真浏览器双面板跨主机 E2E（playwright-core 驱动系统 Edge/Chrome）。
 *
 * 用两个独立端口的 mock manager 模拟「主机 A」与「主机 B」：
 *   - 每台主机各自维护 monitor sids 与 UI prefs 状态（含独立 rev）；
 *   - 端口间通过 /remote/<id>/ 前缀互推，等价于真实 manager 的代理；
 *   - 两个 browser context 各开一个面板，分别连 A 与 B。
 *
 * 验证：
 *   1) A 面板勾选 → 1 秒内 B 面板同步跟上（跨主机 push + pull 链路）；
 *   2) 快速连勾多个 sid 不丢变更（sid 级合并 + 变更队列补推）；
 *   3) A 面板切主题/语言 → B 面板同步应用偏好；
 *   4) 增量 pull（?rev）在状态无变化时返回 unchanged；
 *   5) B 面板的 WS 断开重连后状态仍收敛（pull 兜底）。
 *
 * 运行：node test_e2e_multihost.js
 * 环境变量：E2E_EDGE 指定浏览器路径；无浏览器/无 playwright-core 时跳过。
 */
const fs = require("fs");
const path = require("path");
const http = require("http");

const ROOT = __dirname;
const TEMPLATE = path.join(ROOT, "app", "templates", "index.html");
const EDGE = process.env.E2E_EDGE ||
  "C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe";

let passed = 0, failed = 0, skipped = 0;
function ok(cond, msg) {
  if (cond) { passed++; console.log("  ok  -", msg); }
  else { failed++; console.log("  FAIL-", msg); }
}
function skip(msg) { skipped++; console.log("  SKIP-", msg); }
const sleep = ms => new Promise(r => setTimeout(r, ms));

// 一台 mock manager：维护 sids/prefs 状态，按路径前缀区分自身状态。
function makeManager(html, name) {
  const state = { sids: [], rev: 0, ops: {}, prefs: {}, prefsRev: 0 };
  function body(req) {
    return new Promise(resolve => {
      let s = "";
      req.on("data", c => s += c);
      req.on("end", () => { try { resolve(JSON.parse(s || "{}")); } catch (e) { resolve({}); } });
    });
  }
  const server = http.createServer(async (req, res) => {
    const url = new URL(req.url, "http://localhost");
    const p = url.pathname;
    // 拆分后的前端静态资源（panel.css / js/*.js）直接从磁盘读取
    if (url.pathname.startsWith("/static/")) {
      const rel = url.pathname.slice("/static/".length).replace(/\.\./g, "");
      const fp = path.join(__dirname, "app", "static", rel);
      try {
        const body = fs.readFileSync(fp);
        res.setHeader("Content-Type", fp.endsWith(".css") ? "text/css; charset=utf-8" : "application/javascript; charset=utf-8");
        return res.end(body);
      } catch (e) { res.statusCode = 404; return res.end("not found"); }
    }
    res.setHeader("Content-Type", "application/json; charset=utf-8");
    // 跨端口 fetch 需 CORS（真实 manager 用同源 /remote/ 代理，这里简化为直连）。
    res.setHeader("Access-Control-Allow-Origin", "*");
    res.setHeader("Access-Control-Allow-Headers", "Content-Type, X-API-Key");
    res.setHeader("Access-Control-Allow-Methods", "GET, POST, OPTIONS");
    if (req.method === "OPTIONS") { res.statusCode = 204; return res.end(); }
    if (p === "/api/hosts") return res.end(JSON.stringify({ hosts: [] }));
    if (p === "/api/list") return res.end(JSON.stringify({ instances: {} }));
    if (p === "/api/share") return res.end(JSON.stringify({ sids: [], expires: 0, ttl: 0, token: "" }));
    if (p === "/api/vnc-refresh") return res.end(JSON.stringify({ mode: "standard" }));
    if (p === "/api/log/token") return res.end(JSON.stringify({ token: "" }));
    if (p === "/api/monitor/sids") {
      if (req.method === "POST") {
        const b = await body(req);
        if (b.op === "add" || b.op === "remove") {
          if (b.rev < (state.ops[b.sid] || 0)) return res.end(JSON.stringify({ sids: state.sids.slice(), rev: state.rev }));
          state.ops[b.sid] = Math.max(state.rev, b.rev) + 1;
          if (b.op === "add" && state.sids.indexOf(b.sid) < 0) state.sids.push(b.sid);
          if (b.op === "remove") {
            const i = state.sids.indexOf(b.sid); if (i >= 0) state.sids.splice(i, 1);
          }
        } else if (Array.isArray(b.sids)) state.sids = b.sids.slice();
        state.rev = Math.max(state.rev, b.rev || 0) + 1;
        return res.end(JSON.stringify({ sids: state.sids.slice(), rev: state.rev }));
      }
      const rev = Number(url.searchParams.get("rev") || 0);
      if (rev > 0 && state.rev <= rev) return res.end(JSON.stringify({ unchanged: true, rev: state.rev }));
      return res.end(JSON.stringify({ sids: state.sids.slice(), rev: state.rev }));
    }
    if (p === "/api/prefs") {
      if (req.method === "POST") {
        const b = await body(req);
        if (b.prefs && typeof b.prefs === "object" && b.rev >= state.prefsRev) {
          state.prefs = Object.assign({}, b.prefs);
          state.prefsRev = Math.max(state.prefsRev, b.rev || 0) + 1;
        }
        return res.end(JSON.stringify({ prefs: Object.assign({}, state.prefs), rev: state.prefsRev }));
      }
      const rev = Number(url.searchParams.get("rev") || 0);
      if (rev > 0 && state.prefsRev <= rev) return res.end(JSON.stringify({ unchanged: true, rev: state.prefsRev }));
      return res.end(JSON.stringify({ prefs: Object.assign({}, state.prefs), rev: state.prefsRev }));
    }
    if (p.startsWith("/api/")) return res.end("{}");
    res.setHeader("Content-Type", "text/html; charset=utf-8");
    res.end(html);
  });
  return new Promise(resolve => server.listen(0, "127.0.0.1", () => resolve({ server, state, name })));
}

async function run() {
  if (!fs.existsSync(EDGE)) { skip(`浏览器不存在：${EDGE}，跳过双面板 E2E`); return; }
  let chromium;
  try { ({ chromium } = require("playwright-core")); }
  catch (e) { skip("playwright-core 未安装，跳过双面板 E2E"); return; }

  const html = fs.readFileSync(TEMPLATE, "utf8");
  const A = await makeManager(html, "A");
  const B = await makeManager(html, "B");
  const baseA = `http://127.0.0.1:${A.server.address().port}`;
  const baseB = `http://127.0.0.1:${B.server.address().port}`;
  let browser;
  try {
    browser = await chromium.launch({ executablePath: EDGE, headless: true });
    // 两个独立 context = 两台主机的面板，互不共享 localStorage。
    const ctxA = await browser.newContext();
    const ctxB = await browser.newContext();
    const pageA = await ctxA.newPage();
    const pageB = await ctxB.newPage();
    const errsA = [], errsB = [];
    pageA.on("pageerror", e => errsA.push(String(e)));
    pageB.on("pageerror", e => errsB.push(String(e)));
    await pageA.goto(baseA, { waitUntil: "domcontentloaded", timeout: 15000 });
    await pageB.goto(baseB, { waitUntil: "domcontentloaded", timeout: 15000 });
    await sleep(1000);
    ok(errsA.length === 0 && errsB.length === 0,
      `两个面板加载无 JS 错误${errsA.length || errsB.length ? "：" + (errsA[0] || errsB[0]) : ""}`);

    // 让 A 面板把 B 当远端，B 面板把 A 当远端：等价于多主机互推拓扑。
    // 用 page 级覆盖 monitorHostBases，把另一个 manager 的 base 映射进来。
    // 用页面内的 fetch 直接实现跨主机 api：/remote/__peer 前缀转发到对端 manager。
    // 不复用页面 api()，避免 scopeUrl 对绝对 URL 的处理差异。
    const patchApi = async (page, peerBase) => {
      await page.evaluate(b => {
        monitorHostBases = function () { return ["", "/remote/__peer"]; };
        window.__peerBase = b;
        api = async function (url, options, timeout) {
          let real = url;
          if (url.indexOf("/remote/__peer") === 0) real = window.__peerBase + url.slice("/remote/__peer".length);
          else if (url.charAt(0) === "/") real = location.origin + url;
          const ctrl = new AbortController();
          const timer = setTimeout(() => ctrl.abort(), timeout || 8000);
          try {
            const res = await fetch(real, Object.assign({}, options || {}, { signal: ctrl.signal }));
            if (!res.ok) throw new Error("HTTP " + res.status);
            return await res.json();
          } finally { clearTimeout(timer); }
        };
      }, peerBase);
    };
    await patchApi(pageA, baseB);
    await patchApi(pageB, baseA);

    // 1) A 勾选 → B 在 1 秒内跟上（A push 到 B 服务端 + B pull）
    await pageA.evaluate(() => toggleMonitorSid("sid-alpha", true));
    let synced = false;
    for (let i = 0; i < 10; i++) {
      await sleep(100);
      // B 面板定时 pull 是 5 秒一次；这里主动触发验证链路，同时等服务端状态到位。
      await pageB.evaluate(() => pullMonitorSids());
      const sids = await pageB.evaluate(() => monitorSids.slice());
      if (sids.indexOf("sid-alpha") >= 0) { synced = true; break; }
    }
    ok(synced, "A 勾选后 B 面板 1 秒内同步到 sid-alpha");
    ok(B.state.sids.indexOf("sid-alpha") >= 0, "B 主机服务端收到 A 推送的 sid");

    // 2) 快速连勾多个 sid 不丢变更
    await pageA.evaluate(() => {
      toggleMonitorSid("sid-b1", true);
      toggleMonitorSid("sid-b2", true);
      toggleMonitorSid("sid-b3", true);
    });
    await sleep(600);
    for (const sid of ["sid-b1", "sid-b2", "sid-b3"]) {
      ok(B.state.sids.indexOf(sid) >= 0, `快速连勾：B 主机收到 ${sid}`);
    }

    // 3) A 切主题/语言 → B 同步应用偏好
    await pageA.evaluate(() => {
      applyTheme("light");
      currentLang = "en";
      pushPrefs();
    });
    let prefsSynced = false;
    for (let i = 0; i < 10; i++) {
      await sleep(100);
      await pageB.evaluate(() => pullPrefs());
      const p = await pageB.evaluate(() => ({ theme: uiTheme, lang: currentLang }));
      if (p.theme === "light" && p.lang === "en") { prefsSynced = true; break; }
    }
    ok(prefsSynced, "A 切主题/语言后 B 面板同步应用偏好");
    ok(B.state.prefs.theme === "light", "B 主机服务端保存了 A 的主题偏好");

    // 4) 增量 pull：状态无变化时服务端返回 unchanged（Node 侧直接请求服务端）
    const revNow = A.state.rev;
    const incRes = await fetch(`${baseA}/api/monitor/sids?rev=${revNow}`).then(r => r.json());
    ok(incRes.unchanged === true && incRes.rev === revNow, "增量 pull 无变化时返回 unchanged");
    const fullRes = await fetch(`${baseA}/api/monitor/sids?rev=${revNow - 1}`).then(r => r.json());
    ok(Array.isArray(fullRes.sids), "rev 落后时返回完整清单");

    // 5) B 面板 WS 断开后状态仍收敛（pull 兜底）
    await pageB.evaluate(() => {
      if (stateWs) { stateWsManualClose = true; try { stateWs.close(); } catch (e) {} stateWs = null; }
    });
    await pageA.evaluate(() => toggleMonitorSid("sid-after-ws-close", true));
    await sleep(500);
    let recovered = false;
    for (let i = 0; i < 10; i++) {
      await pageB.evaluate(() => pullMonitorSids());
      const sids = await pageB.evaluate(() => monitorSids.slice());
      if (sids.indexOf("sid-after-ws-close") >= 0) { recovered = true; break; }
      await sleep(100);
    }
    ok(recovered, "B 面板 WS 断开后靠 pull 兜底仍收敛到最新状态");

  } finally {
    if (browser) await browser.close();
    A.server.close();
    B.server.close();
  }
  console.log(`\n结果：${passed} 通过 / ${failed} 失败 / ${skipped} 跳过`);
  process.exit(failed ? 1 : 0);
}

run().catch(e => { console.error(e); process.exit(1); });
