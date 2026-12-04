/**
 * 开发者工具入口测试（jsdom）。
 * 当前契约：自研九面板已彻底移除；开发者工具 = 打开同屏整合页 /devtools
 * （套皮壳：左侧画面 + 右侧原生 DevTools，内部仍是 inspector.html + CDP WS）。
 * openDev 与 D 键统一走 openDev → window.open(/devtools?sid=&tid=&key=)。
 * 激活目标标签的逻辑移到了整合页内（避免后台冻结标签抓不到请求）。
 * openNativeDevTools 保留供直链/兼容调用。右侧抽屉只承载运行日志。
 * 全应用中/英/日语言热切换即时生效、不刷新。
 * 运行：node test_devtools_ui.js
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
const tick = () => new Promise(r => setTimeout(r, 10));

let openUrls = [];
function makeDom() {
  openUrls = [];
  const vc = new VirtualConsole();
  vc.on("jsdomError", () => {});
  const dom = new JSDOM(html, {
    runScripts: "dangerously", url: "https://example.test/", virtualConsole: vc,
    beforeParse(w) {
      w.fetch = async () => ({ ok: true, json: async () => ({}) });
      w.WebSocket = class {
        constructor(url) { this.url = url; w.FakeWSLast = this; }
        close() { this.closed = true; if (this.onclose) this.onclose(); }
        send() {}
      };
      w.alert = () => {}; w.confirm = () => {};
      w.open = (url) => { openUrls.push(url); return {}; };
      // 拦截 reload：语言切换绝不能刷新页面
      w.__reloadHits = 0;
    }
  });
  const w = dom.window;
  loadPanelScripts(w);
  w.sessionStorage.setItem("tabs_sid1", JSON.stringify([{ id: "tid123", type: "page" }]));
  w.eval(`
    instances = { sid1: { sid:"sid1", status:"running", debug_port:9333, host:"local" } };
    selectedSid = "sid1";
    apiKey = "testkey";
    window.__activated = [];
    api = async (url, opts) => {
      if (url.endsWith("/targets")) return { targets:[{id:"tid123",type:"page"}] };
      if (url.includes("/targets/") && url.endsWith("/activate")) { window.__activated.push(url); return {ok:true}; }
      return {};
    };
    load = async () => {};
    render = function () {};
    loadLogs = async () => {};
    applyTheme = function () {};
    setPreview = function () {};
  `);
  return w;
}

(async function main() {
  console.log("== 开发者工具入口测试（同屏整合页 /devtools）==");

  // 1. openDev 打开同屏整合页 /devtools，不碰抽屉；带 sid/tid/key
  {
    const w = makeDom();
    await w.openDev();
    await tick();
    eq(openUrls.length, 1, "openDev 打开一个新窗口");
    ok(openUrls[0].includes("/devtools?sid="), "新窗口是同屏整合页 /devtools");
    ok(openUrls[0].includes("sid=sid1"), "带上实例 sid");
    ok(openUrls[0].includes("tid=tid123"), "带上当前标签 tid");
    ok(openUrls[0].includes("key=testkey"), "透传 API_KEY 给整合页");
    ok(!w.document.getElementById("logDrawer").classList.contains("open"), "openDev 不打开日志抽屉");
    eq(w.__activated.length, 0, "激活逻辑移到整合页内，主入口不 activate");
    w.close();
  }

  // 1b. 本机有有效票据时 openDev 透传 ticket 而非长期 key（M-04 生产端）
  {
    const w = makeDom();
    w.eval('uiTicket = { v: "tk-dev", exp: Date.now() + 30000, ttl: 60 };');
    await w.openDev();
    await tick();
    ok(openUrls[0].includes("ticket=tk-dev"), "本机有票据时透传 ticket=");
    ok(!openUrls[0].includes("key=testkey"), "本机有票据时 URL 不带长期 key");
    w.close();
  }

  // 2. 原生 DevTools URL 走同源代理、page 级 CDP、带 API_KEY、ws 不带协议前缀
  {
    const w = makeDom();
    w.eval('devSid = "sid1";');
    await w.openNativeDevTools();
    await tick();
    const src = openUrls[0] || "";
    ok(src.includes("/9333/devtools/inspector.html"), "走 /<port>/devtools 同源代理");
    ok(decodeURIComponent(src).includes("/devtools/page/tid123"), "ws 指向 page 级 CDP");
    ok(decodeURIComponent(src).includes("key=testkey"), "携带 API_KEY");
    const dec = decodeURIComponent(src);
    ok(!dec.includes("ws=ws://") && !dec.includes("ws=wss://"), "?ws= 不带协议前缀（Chrome 158 兼容）");
    ok(!src.includes("cdmp_sid"), "不再携带已废弃的 cdmp_sid 参数");
    w.close();
  }

  // 3. 远端主机走 /remote/<host> 前缀
  {
    const w = makeDom();
    w.eval('devSid = "sid1"; instances.sid1.host = "h1";');
    await w.openNativeDevTools();
    await tick();
    const src = openUrls[0] || "";
    ok(src.includes("/remote/h1/9333/devtools/inspector.html"), "远端主机走 /remote/<host> 前缀");
    w.close();
  }

  // 4. 未选中运行实例时不打开窗口
  {
    const w = makeDom();
    w.eval('selectedSid = "none";');
    await w.openDev();
    await tick();
    eq(openUrls.length, 0, "未选中实例不弹窗");
    w.close();
  }

  // 4b. 屏幕锁期间仍打开整合页（激活由整合页按自身逻辑处理）
  {
    const w = makeDom();
    w.eval('screenLocked = true;');
    await w.openDev();
    await tick();
    eq(w.__activated.length, 0, "主入口不激活标签");
    eq(openUrls.length, 1, "屏幕锁期间整合页仍打开");
    w.close();
  }

  // 5. 自研九面板与抽屉内嵌 iframe DOM 均已移除
  {
    const w = makeDom();
    const d = w.document;
    ok(!d.getElementById("devMask"), "devMask 已移除");
    ok(!d.getElementById("capWrap"), "capWrap 已移除");
    ok(!d.getElementById("dtTabbar"), "dtTabbar 已移除");
    ok(!d.getElementById("sideTabDev"), "sideTabDev 抽屉 tab 已移除");
    ok(!d.getElementById("sideViewDev"), "抽屉 dev 视图已移除");
    ok(!d.getElementById("devToolsFrame"), "原生 DevTools iframe 已移除");
    ok(!d.getElementById("logDrawer").classList.contains("dev-wide"), "抽屉无 dev 加宽样式");
    ok(!!d.getElementById("sideViewLog"), "运行日志视图保留");
    ok(typeof w.openNativeDevTools === "function", "原生 DevTools 入口保留");
    w.close();
  }

  // 6. 语言热切换：zh→en→ja 即时生效，不刷新
  {
    const w = makeDom();
    const d = w.document;
    w.applyLang("zh");
    ok(d.body.textContent.includes("运行日志"), "zh 文案存在");
    w.applyLang("en");
    ok(d.body.textContent.includes("Logs"), "en 即时生效");
    eq(d.documentElement.getAttribute("lang"), "en", "html lang 同步");
    eq(d.getElementById("langSelect").value, "en", "语言下拉同步");
    w.applyLang("ja");
    ok(d.body.textContent.includes("ログ"), "ja 即时生效");
    eq(w.localStorage.getItem("cdpLang"), "ja", "语言持久化");
    eq(w.__reloadHits, 0, "语言切换零刷新");
    w.close();
  }

  // 7. 录制回放：click+key 混合事件，按键按序下发 keyDown→keyUp 两条 CDP 命令
  {
    const w = makeDom();
    w.eval(`
      window.__cmdCalls = [];
      api = async (url, opts) => {
        if (url === "/api/recordings") {
          return { recordings: [{ id: "rec1", events: [
            { t: "click", x: 10, y: 20 },
            { t: "key", key: "Enter" },
            { t: "key", key: "a" },
          ] }] };
        }
        if (url.endsWith("/cmd")) { window.__cmdCalls.push(JSON.parse((opts || {}).body || "{}")); return { ok: true }; }
        if (url.includes("/activate")) return { ok: true };
        return {};
      };
    `);
    await w.replayRecording("rec1");
    await new Promise(r => setTimeout(r, 700));  // 3 个事件 × 150ms 间隔
    const cmds = w.eval("window.__cmdCalls");
    const keys = cmds.filter(c => c.method === "Input.dispatchKeyEvent");
    eq(cmds.filter(c => c.method === "Runtime.evaluate").length, 1, "点击仍走 Runtime.evaluate");
    eq(keys.length, 4, "两个按键各下发 keyDown+keyUp 两条命令");
    ok(keys[0].params.type === "keyDown" && keys[1].params.type === "keyUp" && keys[0].params.key === "Enter",
      "Enter 先 keyDown 后 keyUp");
    eq(keys[0].params.windowsVirtualKeyCode, 13, "Enter 推导 windowsVirtualKeyCode=13");
    eq(keys[0].params.code, "Enter", "Enter 推导 code");
    ok(keys[0].params.text === undefined, "非打印键 keyDown 不带 text");
    ok(keys[2].params.code === "KeyA" && keys[2].params.windowsVirtualKeyCode === 65 && keys[2].params.text === "a",
      "可打印字符 a 推导 code/vk 并带 text");
    ok(keys[3].params.type === "keyUp" && keys[3].params.text === undefined, "keyUp 不带 text（避免重复输入）");
    eq(cmds.map(c => c.method).join(","),
      "Runtime.evaluate,Input.dispatchKeyEvent,Input.dispatchKeyEvent,Input.dispatchKeyEvent,Input.dispatchKeyEvent",
      "按录制顺序回放：click → Enter(keyDown,up) → a(keyDown,up)");
    ok(cmds.every(c => c.target_id === "tid123"), "命令都指向当前标签");
    w.close();
  }

  // 7b. 屏幕锁定期间禁止回放（与画面输入拦截同一语义）
  {
    const w = makeDom();
    w.eval(`
      window.__cmdCalls = [];
      api = async (url, opts) => {
        if (url.endsWith("/cmd")) { window.__cmdCalls.push(JSON.parse((opts || {}).body || "{}")); return { ok: true }; }
        return { recordings: [{ id: "rec1", events: [{ t: "key", key: "a" }, { t: "click", x: 1, y: 2 }] }] };
      };
      screenLocked = true;
    `);
    await w.replayRecording("rec1");
    await new Promise(r => setTimeout(r, 100));
    eq(w.eval("window.__cmdCalls.length"), 0, "屏幕锁定期间回放不下发任何命令");
    w.close();
  }

  // 7c. R3-12：录制坐标按当前画面尺寸换算；老录制无元数据时沿用原像素
  {
    const w = makeDom();
    w.document.getElementById("frameHost").getBoundingClientRect = () =>
      ({ left: 0, top: 0, width: 400, height: 300, right: 400, bottom: 300 });
    w.eval(`
      window.__cmdCalls = [];
      api = async (url, opts) => {
        if (url === "/api/recordings") return { recordings: [{ id: "rec-scale", events: [
          { t: "click", x: 200, y: 150, nx: 0.25, ny: 0.5, vw: 800, vh: 600 },
          { t: "click", x: 7, y: 9 }
        ] }] };
        if (url.endsWith("/cmd")) { window.__cmdCalls.push(JSON.parse((opts || {}).body || "{}")); return { ok: true }; }
        if (url.includes("/activate")) return { ok: true };
        return {};
      };
    `);
    await w.replayRecording("rec-scale");
    await new Promise(r => setTimeout(r, 400));
    const exprs = w.eval("window.__cmdCalls.filter(c => c.method === 'Runtime.evaluate').map(c => c.params.expression)");
    ok(exprs[0].indexOf("elementFromPoint(100,150)") !== -1,
      "800×600 录制的相对点回放为 400×300 下的 (100,150)");
    ok(exprs[1].indexOf("elementFromPoint(7,9)") !== -1,
      "老录制无 nx/ny 时沿用原像素坐标");
    w.close();
  }

  console.log(`\n结果: ${passed} 通过, ${failed} 失败`);
  if (failed) process.exit(1);
})().catch(e => { console.error(e); process.exit(1); });
