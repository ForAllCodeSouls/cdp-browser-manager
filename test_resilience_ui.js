/**
 * 第八轮：系统健康与资源治理面板前端回归（node test_resilience_ui.js）。
 * 覆盖：状态加载、水位条与等级、健康度三态、配置保存、旧文件清理、排空二次确认、CDP 探测。
 */
const fs = require("fs");
const path = require("path");
const { JSDOM, VirtualConsole } = require("jsdom");
const { loadPanelScripts } = require("./test_support");

const html = fs.readFileSync(path.join(__dirname, "app/templates/index.html"), "utf8");
const css = fs.readFileSync(path.join(__dirname, "app/static/panel.css"), "utf8");
let pass = 0, fail = 0;
function ok(cond, msg) { if (cond) { pass++; console.log("  ok  -", msg); } else { fail++; console.log("  FAIL-", msg); } }
const sleep = ms => new Promise(r => setTimeout(r, ms));

const STATUS = {
  enabled: true,
  memory: { used_bytes: 900 * 1024 * 1024, limit_bytes: 1024 * 1024 * 1024, pct: 93.0, level: "drain", source: "cgroup-v2" },
  disk: { used_bytes: 120 * 1024 * 1024, disposable_bytes: 40 * 1024 * 1024, max_bytes: 512 * 1024 * 1024, pct: 23.4, level: "ok" },
  health: { counts: { healthy: 1, degraded: 1, unhealthy: 1 }, total: 3, instances: [
    { sid: "s1", name: "浏览器A", state: "healthy", reason: "运行正常" },
    { sid: "s2", name: "浏览器B", state: "degraded", reason: "CDP 尚未就绪" },
    { sid: "s3", name: "浏览器C", state: "unhealthy", reason: "实例 OOM" },
  ] },
  config: { mem_warn_pct: 80, mem_drain_pct: 92, mem_reject_pct: 97, idle_ttl_sec: 600,
            disk_max_mb: 512, batch_concurrency: 4, auto_restart: false, auto_restart_max: 3, auto_restart_window_sec: 600 },
  last_check: 1700000000, last_action: "无需处理", batch_active: 0,
};

(async function run() {
  const vc = new VirtualConsole();
  const errs = [];
  vc.on("jsdomError", e => errs.push(e.message));
  const calls = [];
  const dom = new JSDOM(html, {
    runScripts: "dangerously", url: "https://example.test/", virtualConsole: vc,
    beforeParse(w) {
      w.fetch = async (url, opts) => {
        calls.push({ url: String(url), opts: opts || {} });
        let body = {};
        if (String(url).indexOf("/api/resilience/status") >= 0) body = STATUS;
        else if (String(url).indexOf("/api/resilience/prune") >= 0) body = { ok: true, removed_count: 2, freed_bytes: 2048 };
        else if (String(url).indexOf("/api/resilience/drain") >= 0) body = { ok: true, stopped: [] };
        else if (String(url).indexOf("/api/resilience/config") >= 0) body = { ok: true, config: STATUS.config };
        else if (String(url).indexOf("/cdp-probe") >= 0) body = { ok: true, cdp_ready: true };
        return { ok: true, status: 200, json: async () => body };
      };
      w.WebSocket = class { constructor() {} close() {} send() {} };
    },
  });
  const w = dom.window;
  loadPanelScripts(w);

  ok(css.indexOf(".res-bar") >= 0, "面板样式已提供水位条");
  ok(html.indexOf('onclick="openResilience()"') >= 0, "工具菜单提供系统健康入口");
  ok(html.indexOf('id="resilienceMask"') >= 0, "系统健康弹窗已接入页面");
  ok(typeof w.openResilience === "function" && typeof w.closeResilience === "function", "全局开关函数可用");

  w.openResilience();
  await sleep(60);
  ok(calls.some(c => c.url.indexOf("/api/resilience/status") >= 0), "打开时拉取状态");
  const body = w.document.getElementById("resilienceBody");
  ok(body.querySelectorAll(".res-bar").length === 2, "渲染内存与磁盘两条水位条");
  ok(body.querySelector(".res-bar.drain") !== null, "内存 93% 标记 drain 等级");
  ok(body.textContent.indexOf("93%") >= 0, "显示百分比");
  ok(body.querySelectorAll(".res-badge.ok").length >= 1 && body.querySelectorAll(".res-badge.warn").length >= 1 &&
     body.querySelectorAll(".res-badge.err").length >= 1, "健康度三态计数渲染");
  ok(body.querySelectorAll("[data-res-probe]").length === 3, "每个实例提供 CDP 探测按钮");

  // 配置保存
  w.document.getElementById("rsBatch").value = "6";
  w.saveResilienceConfig();
  await sleep(50);
  const cfgCall = calls.find(c => c.url.indexOf("/api/resilience/config") >= 0);
  ok(!!cfgCall && JSON.parse(cfgCall.opts.body).batch_concurrency === 6, "保存治理设置携带新并发值");

  // 清理旧文件
  w.resiliencePrune();
  await sleep(50);
  ok(calls.some(c => c.url.indexOf("/api/resilience/prune") >= 0), "清理旧文件调用接口");

  // 排空二次确认：先弹出确认框，点击取消不发请求
  const before = calls.filter(c => c.url.indexOf("/api/resilience/drain") >= 0).length;
  w.resilienceDrain();
  await sleep(40);
  ok(w.document.getElementById("askMask").classList.contains("open"), "排空前弹出确认框");
  w.document.getElementById("askCancel").click();
  await sleep(40);
  ok(calls.filter(c => c.url.indexOf("/api/resilience/drain") >= 0).length === before, "取消排空不调用接口");

  // 确认排空
  w.resilienceDrain();
  await sleep(40);
  w.document.getElementById("askOk").click();
  await sleep(50);
  ok(calls.filter(c => c.url.indexOf("/api/resilience/drain") >= 0).length === before + 1, "确认后调用排空接口");

  // CDP 探测
  body.querySelector("[data-res-probe]").click();
  await sleep(50);
  ok(calls.some(c => c.url.indexOf("/api/instance/s1/cdp-probe") >= 0), "探测按钮调用 CDP 探针接口");

  w.closeResilience();
  ok(!w.document.getElementById("resilienceMask").classList.contains("open"), "关闭弹窗生效");
  ok(errs.length === 0, `交互无 JS 异常 (期望 0, 实际 ${errs.length})`);
  console.log(`\n系统健康面板测试：${pass} 通过 / ${fail} 失败`);
  process.exit(fail ? 1 : 0);
})();
