/** 第 6 轮性能回归：全量行上限、状态 WS 稳定退避、远端面板在途守卫。 */
const fs = require("fs");
const path = require("path");
const { JSDOM, VirtualConsole } = require("jsdom");
const { loadPanelScripts } = require("./test_support");
const read = (p) => fs.readFileSync(path.join(__dirname, p), "utf8");
const sniff = read("app/static/js/07-sniff.js");
const monitor = read("app/static/js/04-monitor.js");
const core = read("app/static/js/02-core.js");
let passed = 0, failed = 0;
function ok(cond, msg) {
  if (cond) { passed++; console.log("  ok  -", msg); }
  else { failed++; console.log("  FAIL-", msg); }
}

console.log("[第6轮] 源码约束");
ok((sniff.match(/snap\.rows\.slice\(0, limit \+ 400\)|d\.rows\.slice\(0, limit \+ 400\)/g) || []).length === 2,
  "快照与服务端全量行均受 limit+400 上限约束");
ok(/连接稳定 5 秒后才重置|}, 5000\);/.test(monitor) && /clearStateWsBackoffResetTimer\(\);[\s\S]*function scheduleStateWsRetry/.test(monitor),
  "状态 WS 连上稳定 5 秒才重置退避并清理旧定时器");
ok(/let remoteRefreshBusy = false;/.test(core) && /if \(remoteRefreshBusy\) return;/.test(core) && /finally \{\s*remoteRefreshBusy = false;/.test(core),
  "远端面板轮询有在途守卫且异常时复位");

console.log("[第6轮] 行为验证");
{
  const html = read("app/templates/index.html");
  const dom = new JSDOM(html, {
    runScripts: "dangerously", url: "https://example.test/", virtualConsole: new VirtualConsole(),
    beforeParse(w) {
      w.setTimeout = (cb) => { w.__pendingTimers.push(cb); return w.__pendingTimers.length; };
      w.clearTimeout = () => {};
      w.setInterval = () => 0; w.clearInterval = () => {};
      w.__pendingTimers = [];
      w.__fetchCount = 0;
      w.__resolvers = [];
      w.fetch = () => new Promise((resolve) => {
        w.__fetchCount++;
        w.__resolvers.push(() => resolve({ ok: true, status: 200, json: async () => ({ hosts: [], tokens: [] }) }));
      });
      w.WebSocket = class { close() {} send() {} };
    }
  });
  loadPanelScripts(dom.window);
  const w = dom.window;
  if (typeof w.refreshRemotePanel === "function") {
    (async () => {
      w.__fetchCount = 0;
      w.__resolvers = [];
      const p1 = w.refreshRemotePanel();
      const p2 = w.refreshRemotePanel();
      ok(w.__fetchCount === 1, "在途期间重复调用不再发请求");
      // 逐个释放第一批 fetch，并释放随后续续发的第二个 fetch
      for (let i = 0; i < 4 && w.__resolvers.length; i++) {
        w.__resolvers.shift()();
        await Promise.resolve();
      }
      while (w.__resolvers.length) w.__resolvers.shift()();
      await Promise.all([p1, p2]);
      ok(w.__fetchCount === 2, "两次重叠刷新只发出一轮请求（2 个 fetch）");
      console.log(`\n结果: ${passed} passed, ${failed} failed`);
      process.exit(failed ? 1 : 0);
    })();
  } else {
    console.log(`\n结果: ${passed} passed, ${failed} failed（在途守卫按源码约束验证）`);
    process.exit(failed ? 1 : 0);
  }
}
