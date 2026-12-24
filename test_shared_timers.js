/**
 * P1-1 共享定时器登记与可见性感知轮询（jsdom）。
 * 运行：node test_shared_timers.js
 */
const fs = require("fs");
const path = require("path");
const { JSDOM } = require("jsdom");

const sharedJs = fs.readFileSync(path.join(__dirname, "app", "static", "js", "00-shared.js"), "utf8");
const sniffJs = fs.readFileSync(path.join(__dirname, "app", "static", "js", "07-sniff.js"), "utf8");
const toolsJs = fs.readFileSync(path.join(__dirname, "app", "static", "js", "05-tools.js"), "utf8");
const devtoolsHtml = fs.readFileSync(path.join(__dirname, "app", "templates", "devtools.html"), "utf8");

let passed = 0, failed = 0;
function ok(cond, msg) {
  if (cond) { passed++; console.log("  ok  -", msg); }
  else { failed++; console.log("  FAIL-", msg); }
}
function eq(a, b, msg) { ok(a === b, `${msg} (期望 ${JSON.stringify(b)}, 实际 ${JSON.stringify(a)})`); }

function make() {
  const dom = new JSDOM("<!doctype html><body></body>", {
    runScripts: "outside-only", url: "https://example.test/",
  });
  const w = dom.window;
  w.eval(sharedJs);
  w.__intervals = [];
  w.__cleared = [];
  w.setInterval = (fn, ms) => {
    const h = { fn, ms, cleared: false };
    w.__intervals.push(h);
    return h;
  };
  w.clearInterval = (h) => {
    if (h && typeof h === "object") h.cleared = true;
    w.__cleared.push(h);
  };
  w.__vis = "visible";
  Object.defineProperty(w.document, "visibilityState", {
    configurable: true, get: () => w.__vis,
  });
  return w;
}

(async function run() {
  console.log("[定时器] 登记与去重");
  {
    const w = make();
    const S = w.CDMP_SHARED;
    let n1 = 0, n2 = 0;
    S.registerTimer("t1", w.setInterval(() => { n1++; }, 1000));
    S.registerTimer("t1", w.setInterval(() => { n2++; }, 2000));
    eq(w.__intervals.length, 2, "创建两个 interval 句柄");
    ok(w.__intervals[0].cleared, "重复 id 注册先清旧句柄");
    S.clearTimers("t1");
    ok(w.__intervals[1].cleared, "clearTimers 清理当前句柄");
    w.close();
  }

  console.log("[定时器] 可见性感知轮询");
  {
    const w = make();
    const S = w.CDMP_SHARED;
    let calls = 0;
    const fn = () => { calls++; };
    S.onVisibleInterval("vis", fn, 3000);
    eq(w.__intervals.length, 1, "注册一个 interval");
    eq(w.__intervals[0].ms, 3000, "周期参数透传");
    w.__intervals[0].fn();
    eq(calls, 1, "页面可见时周期回调执行");
    w.__vis = "hidden";
    w.__intervals[0].fn();
    eq(calls, 1, "页面隐藏时跳过周期回调");
    w.document.dispatchEvent(new w.Event("visibilitychange"));
    eq(calls, 1, "页面隐藏时 visibilitychange 不补刷");
    w.__vis = "visible";
    w.document.dispatchEvent(new w.Event("visibilitychange"));
    eq(calls, 2, "恢复可见时立即补刷一次");
    S.clearTimers("vis");
    ok(w.__intervals[0].cleared, "clearTimers 清理 interval");
    w.__vis = "visible";
    w.document.dispatchEvent(new w.Event("visibilitychange"));
    eq(calls, 2, "clearTimers 同时移除 visibilitychange 监听，不再补刷");
    w.close();
  }

  console.log("[定时器] 全量清理");
  {
    const w = make();
    const S = w.CDMP_SHARED;
    S.registerTimer("a", w.setInterval(() => {}, 100));
    S.registerTimer("b", w.setInterval(() => {}, 200));
    S.onVisibleInterval("c", () => {}, 300);
    S.clearTimers();
    ok(w.__intervals.every(h => h.cleared), "无参 clearTimers 清理全部登记句柄");
    let calls = 0;
    w.__vis = "visible";
    w.document.dispatchEvent(new w.Event("visibilitychange"));
    ok(calls === 0, "无参 clearTimers 后无残留补刷回调");
    w.close();
  }

  console.log("[契约] 各页面接入共享定时器");
  ok(sniffJs.includes('SHARED.onVisibleInterval("sniffStatus", refreshStatus, 10000)'), "/sniff 状态轮询走共享可见性登记");
  ok(devtoolsHtml.includes('CDMP_SHARED.onVisibleInterval("devtoolsTabs", refreshTabs, 3000)'), "/devtools 标签轮询走共享可见性登记");
  ok(toolsJs.includes('CDMP_SHARED.onVisibleInterval("toolsCheckImage", checkImageStatus, 300000)'), "主面板镜像状态轮询走共享可见性登记");
  ok(toolsJs.includes('CDMP_SHARED.clearTimers("toolsCheckImage")'), "主面板后台省流清理共享登记定时器");
  ok(sniffJs.includes('localStorage.setItem(window.CDMP_CONST.STORAGE.sniffDensity'), "抓包密度偏好持久化");

  console.log(`\n结果: ${passed} 通过, ${failed} 失败`);
  process.exit(failed ? 1 : 0);
})().catch(e => { console.error(e); process.exit(1); });
