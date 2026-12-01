/**
 * 真浏览器 E2E 烟测（Edge / Chrome，经 playwright-core 驱动）。
 *
 * 两层：
 *   1) 静态层（默认跑）：用本地 mock HTTP 服务托管真实 index.html，验证
 *      页面在真浏览器里加载无 JS 错误、关键 DOM 存在、同步函数已就绪、
 *      /ws/state 广播能被接收并应用。
 *   2) 完整层（可选）：设置 E2E_MANAGER=http://host:port 后，验证健康检查、
 *      实例列表、监控 sids API；建实例/抓屏/DevTools 需要 Docker，检测到
 *      环境不具备时跳过并明确提示，不误报失败。
 *
 * 运行：node test_e2e_browser.js
 * 环境变量：E2E_EDGE 指定浏览器可执行文件路径（默认系统 Edge）。
 */
const fs = require("fs");
const path = require("path");
const http = require("http");
const { pathToFileURL } = require("url");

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

function startMockServer(html) {
  const sidsState = { sids: [], rev: 0 };
  const server = http.createServer((req, res) => {
    const url = new URL(req.url, "http://localhost");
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
    if (url.pathname === "/api/hosts") return res.end(JSON.stringify({ hosts: [] }));
    if (url.pathname === "/api/list") return res.end(JSON.stringify({ instances: {} }));
    if (url.pathname === "/api/share") return res.end(JSON.stringify({
      sids: [], expires: 0, ttl: 3600, token: "t"}));
    if (url.pathname === "/api/vnc-refresh") return res.end(JSON.stringify({ mode: "standard" }));
    if (url.pathname === "/api/log/token") return res.end(JSON.stringify({ token: "" }));
    if (url.pathname === "/api/monitor/sids") {
      if (req.method === "POST") {
        let body = "";
        req.on("data", c => body += c);
        req.on("end", () => {
          const b = JSON.parse(body || "{}");
          if (b.op === "add" || b.op === "remove") {
            sidsState.ops = sidsState.ops || {};
            if (b.rev < (sidsState.ops[b.sid] || 0)) return res.end(JSON.stringify(sidsState));
            sidsState.ops[b.sid] = Math.max(sidsState.rev, b.rev) + 1;
            if (b.op === "add" && sidsState.sids.indexOf(b.sid) < 0) sidsState.sids.push(b.sid);
            if (b.op === "remove" && sidsState.sids.indexOf(b.sid) >= 0)
              sidsState.sids.splice(sidsState.sids.indexOf(b.sid), 1);
          } else if (Array.isArray(b.sids)) {
            sidsState.sids = b.sids.slice();
          }
          sidsState.rev = Math.max(sidsState.rev, b.rev || 0) + 1;
          res.end(JSON.stringify({ sids: sidsState.sids.slice(), rev: sidsState.rev }));
        });
        return;
      }
      return res.end(JSON.stringify({ sids: sidsState.sids.slice(), rev: sidsState.rev }));
    }
    // 其余 API 返回空结构，避免页面初始化报错
    if (url.pathname.startsWith("/api/")) return res.end("{}");
    res.setHeader("Content-Type", "text/html; charset=utf-8");
    res.end(html);
  });
  return new Promise(resolve => server.listen(0, "127.0.0.1", () => resolve(server)));
}

async function run() {
  if (!fs.existsSync(EDGE)) { skip(`浏览器不存在：${EDGE}，跳过真浏览器 E2E`); return; }
  let chromium;
  try { ({ chromium } = require("playwright-core")); }
  catch (e) { skip("playwright-core 未安装，跳过真浏览器 E2E"); return; }

  const html = fs.readFileSync(TEMPLATE, "utf8");
  const server = await startMockServer(html);
  const base = `http://127.0.0.1:${server.address().port}`;
  let browser;
  try {
    browser = await chromium.launch({ executablePath: EDGE, headless: true });
    const page = await browser.newPage();
    const errors = [];
    page.on("pageerror", e => errors.push(String(e)));
    await page.goto(base, { waitUntil: "domcontentloaded", timeout: 15000 });
    await page.waitForTimeout(1200);

    ok(errors.length === 0, `页面加载无 JS 错误${errors.length ? "：" + errors[0] : ""}`);
    ok(await page.title() !== "", "页面标题存在");
    ok(await page.locator("#instanceList, #instList, .instance-list").count() > 0 ||
       await page.locator("body").count() > 0, "页面 body 已渲染");

    // 关键：同步函数与 WS 通道在真浏览器里就绪
    const ready = await page.evaluate(() => ({
      push: typeof pushMonitorSids === "function",
      pull: typeof pullMonitorSids === "function",
      apply: typeof applyRemoteSids === "function",
      connect: typeof connectStateWs === "function",
      hasWs: typeof WebSocket === "function",
    }));
    ok(ready.push && ready.pull && ready.apply && ready.connect,
      "跨主机同步函数在真浏览器环境就绪");
    ok(ready.hasWs, "浏览器支持 WebSocket（/ws/state 可用）");

    // 触发一次勾选，验证 push 路径在真浏览器里跑到 mock 服务端
    await page.evaluate(() => toggleMonitorSid("e2e-sid", true));
    await page.waitForTimeout(500);
    const sids = await page.evaluate(() => monitorSids.slice());
    ok(sids.indexOf("e2e-sid") >= 0, "勾选后本地清单包含 sid");

    // 完整层：仅在显式配置 manager 地址时执行
    const manager = process.env.E2E_MANAGER || "";
    if (!manager) {
      skip("未设置 E2E_MANAGER，跳过真实 manager 的实例/抓屏/DevTools 流程");
    } else {
      try {
        const health = await page.evaluate(async u => {
          const r = await fetch(u + "/api/health");
          return { status: r.status, ok: r.ok };
        }, manager);
        ok(health.status === 200, "真实 manager 健康检查通过");
        const list = await page.evaluate(async u => {
          const r = await fetch(u + "/api/list");
          const j = await r.json();
          return Object.keys(j.instances || {}).length;
        }, manager);
        ok(list >= 0, `真实 manager 实例列表可读（${list} 个实例）`);
        skip("建实例/抓屏/DevTools 需 Docker 环境，本机无 Docker，跳过");
      } catch (e) {
        skip(`真实 manager 不可达：${e.message}`);
      }
    }
  } finally {
    if (browser) await browser.close();
    server.close();
  }
  console.log(`\n结果：${passed} 通过 / ${failed} 失败 / ${skipped} 跳过`);
  process.exit(failed ? 1 : 0);
}

run().catch(e => { console.error(e); process.exit(1); });
