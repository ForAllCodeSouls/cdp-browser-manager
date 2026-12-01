/**
 * 面板偏好跨主机同步的前端逻辑测试（jsdom）。
 * 契约：
 *   - 主题/语言/主机筛选/分组折叠变更后 push 到本机 + 所有已配远端；
 *   - pullPrefs 取 rev 最大者应用，旧 rev 不回退；
 *   - applyRemotePrefs 只更新数据不回推（applyingRemotePrefs 防 A→B→A 回环）；
 *   - WS onmessage 同时消费 sids 与 prefs；
 *   - 快速连续变更不丢同步（脏标记补推）。
 * 运行：node test_prefs_sync_ui.js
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
    apiKey = "k";
    authRequired = false;
    uiPrefsRev = 0;
    prefsPushing = false; prefsPushAgain = false; applyingRemotePrefs = false;
    render = function () {};
    applyProfilesCollapse = function () {};
    monitorHostBases = function () { return ["", "/remote/hostB", "/remote/hostC"]; };
  `);
  const store = {
    "": { prefs: {}, rev: 0 },
    "/remote/hostB": { prefs: {}, rev: 0 },
    "/remote/hostC": { prefs: {}, rev: 0 },
  };
  w.__store = store;
  const baseOf = (url) => {
    if (url.indexOf("/remote/hostB") === 0) return "/remote/hostB";
    if (url.indexOf("/remote/hostC") === 0) return "/remote/hostC";
    return "";
  };
  w.api = async function (url, options) {
    const s = store[baseOf(url)];
    if ((options && options.method) === "POST") {
      const body = JSON.parse(options.body);
      if (body.rev < s.rev) return { prefs: Object.assign({}, s.prefs), rev: s.rev };
      s.prefs = Object.assign({}, body.prefs);
      s.rev = Math.max(s.rev, body.rev) + 1;
      return { prefs: Object.assign({}, s.prefs), rev: s.rev };
    }
    return { prefs: Object.assign({}, s.prefs), rev: s.rev };
  };
  return store;
}

(async () => {
  // 1. 主题变更 push 到所有主机
  {
    const w = makeDom(); const store = setup(w);
    w.eval(`applyTheme("light"); pushPrefs();`);
    await new Promise(r => setTimeout(r, 50));
    eq(store[""].prefs.theme, "light", "本机偏好主题为 light");
    eq(store["/remote/hostB"].prefs.theme, "light", "远端 B 主题同步为 light");
    eq(store["/remote/hostC"].prefs.theme, "light", "远端 C 主题同步为 light");
    w.close();
  }

  // 2. 语言与主机筛选一起同步
  {
    const w = makeDom(); const store = setup(w);
    w.eval(`currentLang = "ja"; hostFilter = "hostB"; pushPrefs();`);
    await new Promise(r => setTimeout(r, 50));
    eq(store["/remote/hostB"].prefs.lang, "ja", "远端 B 语言为 ja");
    eq(store["/remote/hostB"].prefs.hostFilter, "hostB", "远端 B 主机筛选为 hostB");
    w.close();
  }

  // 3. pull 取 rev 最大者，旧 rev 不回退
  {
    const w = makeDom(); const store = setup(w);
    store[""].prefs = { theme: "dark" }; store[""].rev = 1;
    store["/remote/hostB"].prefs = { theme: "light", lang: "en" }; store["/remote/hostB"].rev = 9;
    store["/remote/hostC"].prefs = { theme: "dark" }; store["/remote/hostC"].rev = 2;
    await w.eval(`pullPrefs()`);
    eq(w.eval("uiPrefsRev"), 9, "本地 rev 收敛到最大值");
    eq(w.eval("collectPrefs().theme"), "light", "采用 rev 最大的主机 B 的主题");
    w.close();
  }

  // 4. applyRemotePrefs 旧 rev 不生效
  {
    const w = makeDom(); setup(w);
    w.eval(`uiPrefsRev = 10; collectPrefs = function () { return { theme: "dark" }; };
            applyRemotePrefs({ theme: "light" }, 3);`);
    eq(w.eval("collectPrefs().theme"), "dark", "旧 rev 的远端偏好不改变本地");
    eq(w.eval("uiPrefsRev"), 10, "旧 rev 不改本地时钟");
    w.close();
  }

  // 5. applyRemotePrefs 不回推（防回环）
  {
    const w = makeDom(); const store = setup(w);
    w.eval(`applyRemotePrefs({ theme: "light", lang: "en" }, 5);`);
    await new Promise(r => setTimeout(r, 50));
    eq(store[""].rev, 0, "应用远端偏好后本机 rev 未因回推变化");
    eq(store["/remote/hostB"].rev, 0, "应用远端偏好后远端 B 未收到回推");
    w.close();
  }

  // 6. 快速连续变更不丢同步（脏标记补推）
  {
    const w = makeDom(); const store = setup(w);
    w.eval(`
      api = (function (orig) {
        return async function (url, options) {
          if ((options && options.method) === "POST") await new Promise(r => setTimeout(r, 20));
          return orig.apply(this, arguments);
        };
      })(api);
      applyTheme("light"); pushPrefs();
      currentLang = "en"; pushPrefs();
      hostFilter = "hostB"; pushPrefs();
    `);
    await new Promise(r => setTimeout(r, 200));
    eq(store["/remote/hostB"].prefs.theme, "light", "快速连变更后主题仍同步");
    eq(store["/remote/hostB"].prefs.lang, "en", "快速连变更后语言仍同步");
    eq(store["/remote/hostB"].prefs.hostFilter, "hostB", "快速连变更后主机筛选仍同步");
    w.close();
  }

  // 7. WS 消息同时消费 sids 与 prefs
  {
    const w = makeDom(); setup(w);
    // 替换 WebSocket 为可捕获 onmessage 的伪实现，触发 connectStateWs 安装 handler。
    w.eval(`
      window.__lastWs = null;
      WebSocket = function () {
        this.readyState = 1;
        this.onmessage = null; this.onclose = null; this.onerror = null;
        window.__lastWs = this;
      };
      WebSocket.prototype.close = function () {};
      stateWs = null;
      applyRemoteSids = function (s, r) { window.__appliedSids = s; };
      applyRemotePrefs = function (p, r) { window.__appliedPrefs = p; };
      connectStateWs();
    `);
    const fired = w.eval(`
      (function () {
        var ws = window.__lastWs;
        if (!ws || !ws.onmessage) return false;
        ws.onmessage({ data: JSON.stringify({ type: "monitor_sids", sids: ["s1"], rev: 3,
          prefs: { theme: "light" }, prefsRev: 4 }) });
        return true;
      })();
    `);
    ok(fired, "WS onmessage 已安装并成功触发");
    eq(JSON.stringify(w.eval("window.__appliedSids")), '["s1"]', "WS 消息中的 sids 被消费");
    eq(w.eval("window.__appliedPrefs.theme"), "light", "WS 消息中的 prefs 被消费");
    w.close();
  }

  // 8. WS 心跳：收到 ping 自动回 pong
  {
    const w = makeDom(); setup(w);
    let sent = [];
    w.eval(`
      window.__lastWs = null; window.__sent = [];
      WebSocket = function () {
        this.readyState = 1; this.onmessage = null;
        this.send = function (s) { window.__sent.push(s); };
        window.__lastWs = this;
      };
      WebSocket.prototype.close = function () {};
      stateWs = null;
      connectStateWs();
      window.__lastWs.onmessage({ data: JSON.stringify({ type: "ping" }) });
    `);
    const s = w.eval("window.__sent");
    eq(s.length, 1, "收到 ping 后回了一条消息");
    eq(JSON.parse(s[0]).type, "pong", "回的消息类型是 pong");
    w.close();
  }

  // 9. collectPrefs 收集 4 类偏好
  {
    const w = makeDom(); setup(w);
    w.eval(`
      uiTheme = "dark"; currentLang = "zh"; hostFilter = "local";
      localStorage.setItem(GROUP_STATE_KEY, JSON.stringify({temp:true, persist:false, profiles:true}));
    `);
    const p = w.eval("collectPrefs()");
    eq(p.theme, "dark", "collectPrefs 收集主题");
    eq(p.lang, "zh", "collectPrefs 收集语言");
    eq(p.hostFilter, "local", "collectPrefs 收集主机筛选");
    eq(p.groupsCollapsed.temp, true, "collectPrefs 收集分组折叠");
    w.close();
  }

  console.log(`\n通过 ${passed} 项，失败 ${failed} 项`);
  process.exit(failed ? 1 : 0);
})();
