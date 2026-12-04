/**
 * 监控主面板预览勾选跨主机同步的前端逻辑测试（jsdom）。
 * 契约：
 *   - toggleMonitorSid 勾选后把清单 push 到本机 + 所有已配远端；
 *   - pullMonitorSids 从所有主机取 rev 最大者应用，旧 rev 不回退；
 *   - applyRemoteSids 只更新数据不回推（避免 A→B→A 回环）；
 *   - 快速连续勾选不丢同步（脏标记补推）。
 * 运行：node test_monitor_sync_ui.js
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

// 构造一个受控环境：hosts 含本机 + 两台远端；每台主机一个内存版清单。
function setup(w) {
  w.eval(`
    apiKey = "k";
    authRequired = false;
    monitorSids = [];
    monitorRev = 0;
    monitorPushing = false; monitorPushAgain = false; monitorChangeQueue = []; monitorPulling = false;
    render = function () {};
    syncMonitorCards = function () {};
    monitorViewOpen = false;
    // 页面底部 initHosts() 是异步的，会把 hosts 重置为空。这里直接覆盖
    // monitorHostBases，固定返回本机 + 两台远端，隔离掉自动初始化的干扰。
    monitorHostBases = function () { return ["", "/remote/hostB", "/remote/hostC"]; };
  `);
  // 服务端内存：base -> {sids, rev}
  const store = { "": { sids: [], rev: 0 }, "/remote/hostB": { sids: [], rev: 0 }, "/remote/hostC": { sids: [], rev: 0 } };
  w.__store = store;
  const baseOf = (url) => {
    if (url.indexOf("/remote/hostB") === 0) return "/remote/hostB";
    if (url.indexOf("/remote/hostC") === 0) return "/remote/hostC";
    return "";
  };
  w.api = async function (url, options) {
    const base = baseOf(url);
    const s = store[base];
    if ((options && options.method) === "POST") {
      const body = JSON.parse(options.body);
      if (body.rev < s.rev && !body.op) return { sids: s.sids.slice(), rev: s.rev };
      s.ops = s.ops || {};
      if (body.op === "add" || body.op === "remove") {
        const sid = body.sid;
        if (body.rev < (s.ops[sid] || 0)) return { sids: s.sids.slice(), rev: s.rev };
        s.ops[sid] = Math.max(s.rev, body.rev) + 1;
        if (body.op === "add" && s.sids.indexOf(sid) < 0) s.sids.push(sid);
        if (body.op === "remove" && s.sids.indexOf(sid) >= 0) s.sids.splice(s.sids.indexOf(sid), 1);
      } else {
        s.sids = body.sids.slice();
      }
      s.rev = Math.max(s.rev, body.rev) + 1;
      return { sids: s.sids.slice(), rev: s.rev };
    }
    return { sids: s.sids.slice(), rev: s.rev };
  };
  return store;
}

(async () => {
  // 1. 勾选后 push 到所有主机
  {
    const w = makeDom(); const store = setup(w);
    w.eval(`toggleMonitorSid("sid-1", true);`);
    await new Promise(r => setTimeout(r, 50));
    eq(store[""].sids.length, 1, "勾选后本机清单有 1 项");
    eq(store["/remote/hostB"].sids[0], "sid-1", "勾选后远端 B 也收到 sid-1");
    eq(store["/remote/hostC"].sids[0], "sid-1", "勾选后远端 C 也收到 sid-1");
    w.close();
  }

  // 2. 取消勾选后 push 到所有主机（同步的是完整清单）
  {
    const w = makeDom(); const store = setup(w);
    w.eval(`toggleMonitorSid("sid-x", true);`);
    await new Promise(r => setTimeout(r, 50));
    w.eval(`toggleMonitorSid("sid-x", false);`);
    await new Promise(r => setTimeout(r, 50));
    eq(store["/remote/hostB"].sids.length, 0, "取消勾选后远端 B 清单清空");
    eq(w.eval("monitorSids.length"), 0, "本地清单同步清空");
    w.close();
  }

  // 3. pull 取 rev 最大者，旧 rev 不回退
  {
    const w = makeDom(); const store = setup(w);
    store[""].sids = ["local-old"]; store[""].rev = 1;
    store["/remote/hostB"].sids = ["b-newer"]; store["/remote/hostB"].rev = 9;
    store["/remote/hostC"].sids = ["c-old"]; store["/remote/hostC"].rev = 2;
    w.eval(`monitorRev = 0;`);
    await w.eval(`pullMonitorSids()`);
    eq(w.eval("monitorSids[0]"), "b-newer", "pull 采用 rev 最大的主机 B 的清单");
    eq(w.eval("monitorRev"), 9, "本地 rev 收敛到最大值");
    w.close();
  }

  // 4. applyRemoteSids 旧 rev 不生效（防回环/防回退）
  {
    const w = makeDom(); setup(w);
    w.eval(`monitorSids = ["fresh"]; monitorRev = 10; applyRemoteSids(["stale"], 3);`);
    eq(w.eval("monitorSids[0]"), "fresh", "旧 rev 的远端清单不改变本地");
    eq(w.eval("monitorRev"), 10, "旧 rev 不改本地时钟");
    w.close();
  }

  // 5. 快速连续勾选不丢同步（脏标记补推）
  {
    const w = makeDom(); const store = setup(w);
    w.eval(`
      toggleMonitorSid("s1", true);
      toggleMonitorSid("s2", true);
      toggleMonitorSid("s3", true);
    `);
    await new Promise(r => setTimeout(r, 100));
    const got = store["/remote/hostB"].sids.slice().sort().join(",");
    eq(got, "s1,s2,s3", "连续勾选三项最终都同步到远端");
    w.close();
  }

  // 6. 单向连接：只有本机配了远端，远端勾选后本机 pull 能跟上
  {
    const w = makeDom(); setup(w);
    // 模拟远端 B 上有人勾选：B 服务端状态更新到高 rev
    w.__store["/remote/hostB"].sids = ["from-B"];
    w.__store["/remote/hostB"].rev = 5;
    w.eval(`monitorRev = 4; monitorSids = ["own"];`);
    await w.eval(`pullMonitorSids()`);
    eq(w.eval("monitorSids[0]"), "from-B", "本机 pull 到远端 B 勾选的 sid");
    w.close();
  }

  // 7. WS 广播到达时立即应用，不回推（避免 A→B→A 回环）
  {
    const w = makeDom(); setup(w);
    let pushed = 0;
    w.eval(`pushMonitorSids = function () { window.__pushed = (window.__pushed || 0) + 1; };`);
    w.eval(`
      connectStateWs();
      stateWs.onmessage({ data: JSON.stringify({ type: "monitor_sids", sids: ["from-ws"], rev: 9 }) });
    `);
    eq(w.eval("monitorSids[0]"), "from-ws", "WS 广播的清单被应用");
    eq(w.eval("monitorRev"), 9, "WS 广播的 rev 更新本地时钟");
    eq(w.eval("window.__pushed || 0"), 0, "WS 广播不触发回推");
    w.close();
  }

  // 8. WS 收到旧 rev 广播时忽略，不回退状态
  {
    const w = makeDom(); setup(w);
    w.eval(`
      monitorRev = 10; monitorSids = ["newest"];
      connectStateWs();
      stateWs.onmessage({ data: JSON.stringify({ type: "monitor_sids", sids: ["stale"], rev: 3 }) });
    `);
    eq(w.eval("monitorSids[0]"), "newest", "旧 rev 广播被忽略");
    w.close();
  }

  // 9. R3-13：rev 相等时按 host 稳定裁决，与到达顺序无关；重复内容幂等
  {
    const w = makeDom(); setup(w);
    w.eval(`
      monitorSids = []; monitorRev = 0; monitorRevTiebreak = null;
      applyRemoteSids(["from-B"], 5, "/remote/hostB");
      window.__first = monitorSids.slice();
      applyRemoteSids(["from-A"], 5, "/remote/hostA");
      window.__second = monitorSids.slice();
      applyRemoteSids(["from-A"], 5, "/remote/hostA");
      window.__third = monitorSids.slice();
    `);
    eq(w.eval("window.__first[0]"), "from-B", "首轮同 rev 清单被采纳");
    eq(w.eval("window.__second[0]"), "from-A", "同 rev 时 hostA 字典序更小者胜出");
    eq(w.eval("window.__third[0]"), "from-A", "同 host 同内容重复应用不抖动");
    const w2 = makeDom(); setup(w2);
    w2.eval(`
      monitorSids = []; monitorRev = 0; monitorRevTiebreak = null;
      applyRemoteSids(["from-A"], 5, "/remote/hostA");
      applyRemoteSids(["from-B"], 5, "/remote/hostB");
    `);
    eq(w2.eval("monitorSids[0]"), "from-A", "反向到达仍收敛到同一胜者");
    w.close(); w2.close();
  }

  // 9b. R3-13：pull 面对两台主机同 rev，也收敛到字典序更小的主机
  {
    const w = makeDom(); const store = setup(w);
    store["/remote/hostB"].sids = ["from-B"]; store["/remote/hostB"].rev = 5;
    store["/remote/hostC"].sids = ["from-C"]; store["/remote/hostC"].rev = 5;
    w.eval("monitorRev = 0;");
    await w.eval("pullMonitorSids()");
    eq(w.eval("monitorSids[0]"), "from-B", "同 rev pull 收敛到 hostB 而非响应先后");
    await w.eval("pullMonitorSids()");
    eq(w.eval("monitorSids[0]"), "from-B", "二次 pull 结果不抖动");
    w.close();
  }

  console.log(`\n结果：${passed} 通过 / ${failed} 失败`);
  process.exit(failed ? 1 : 0);
})().catch(e => { console.error(e); process.exit(1); });
