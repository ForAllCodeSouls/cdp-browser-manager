/**
 * VNC 首帧连接提示（jsdom）。
 * 复现场景：iframe onload 只代表 noVNC HTML 加载完成，RFB 仍在握手时遮罩被提前撤掉，
 * 用户看到长时间黑屏且没有连接状态；本测试验证首帧就绪前持续显示不拦截点击的提示条，
 * 就绪后撤掉，超时进入失败重试，跨域不可探测时优雅降级。
 * 运行：node test_vnc_first_frame_ui.js
 */
const fs = require("fs");
const path = require("path");
const { JSDOM, VirtualConsole } = require("jsdom");
const { loadPanelScripts } = require("./test_support");

const html = fs.readFileSync(path.join(__dirname, "app", "templates", "index.html"), "utf8");
const css = fs.readFileSync(path.join(__dirname, "app", "static", "panel.css"), "utf8");
const instancesJs = fs.readFileSync(path.join(__dirname, "app", "static", "js", "03-instances.js"), "utf8");

let passed = 0, failed = 0;
function ok(cond, msg) {
  if (cond) { passed++; console.log("  ok  -", msg); }
  else { failed++; console.log("  FAIL-", msg); }
}
function eq(a, b, msg) { ok(a === b, `${msg} (期望 ${JSON.stringify(b)}, 实际 ${JSON.stringify(a)})`); }

function makeDom() {
  let seq = 1;
  const timers = new Map();
  const vc = new VirtualConsole();
  const jsErrors = [];
  vc.on("jsdomError", e => jsErrors.push(e.message));
  const dom = new JSDOM(html, {
    runScripts: "dangerously", url: "https://example.test/", virtualConsole: vc,
    beforeParse(w) {
      w.setTimeout = (cb, ms) => { const id = seq++; timers.set(id, { cb, ms, kind: "timeout" }); return id; };
      w.clearTimeout = (id) => { if (timers.get(id) && timers.get(id).kind === "timeout") timers.delete(id); };
      w.setInterval = (cb, ms) => { const id = seq++; timers.set(id, { cb, ms, kind: "interval" }); return id; };
      w.clearInterval = (id) => { if (timers.get(id) && timers.get(id).kind === "interval") timers.delete(id); };
      w.fetch = async () => ({ ok: true, status: 200, json: async () => ({ targets: [] }) });
      w.WebSocket = class { close() {} send() {} };
      w.alert = () => {}; w.confirm = () => true;
    }
  });
  loadPanelScripts(dom.window);
  dom.window.__timers = timers;
  dom.window.__jsErrors = jsErrors;
  return dom.window;
}

function fireTimer(w, kind, ms) {
  for (const t of Array.from(w.__timers.values())) {
    if (t.kind === kind && t.ms === ms) { t.cb(); return true; }
  }
  return false;
}
function countTimer(w, kind, ms) {
  return Array.from(w.__timers.values()).filter(t => t.kind === kind && t.ms === ms).length;
}

function fakeDoc(connected, statusText) {
  return {
    documentElement: { classList: { contains: (c) => c === "noVNC_connected" && connected } },
    getElementById: (id) => id === "status" ? { textContent: statusText || "" } : null,
  };
}

function startVnc(w, page = "vnc.html") {
  w.eval(`settings.page = ${JSON.stringify(page)};
          frameSid = "s1"; frameLoading("s1");
          attachIframe({ sid: "s1" }, "https://example.test/6080/" + settings.page + "?autoconnect=1", 15000);`);
  return w.document.getElementById("mainFrame");
}
function setDoc(f, value) {
  Object.defineProperty(f, "contentDocument", { configurable: true, get: () => value });
}

console.log("[VNC 首帧] 源码与样式约束");
ok(/noVNC_connected/.test(instancesJs), "按 noVNC 自身连接状态判定首帧就绪");
ok(/\.frame-overlay\.vnc-wait/.test(css) && /pointer-events:\s*none/.test(css.match(/\.frame-overlay\.vnc-wait\s*\{[^}]*\}/)?.[0] || ""),
  "连接提示条不拦截点击（可继续操作 noVNC 控制栏）");

console.log("[VNC 首帧] onload 时 RFB 仍在握手");
{
  const w = makeDom();
  const f = startVnc(w);
  setDoc(f, fakeDoc(false));
  f.onload();
  const o = w.document.getElementById("frameOverlay");
  eq(o.className, "frame-overlay show vnc-wait", "显示顶部连接提示条");
  ok(o.textContent.includes("VNC 画面连接中"), "提示文案明确处于连接中");
  eq(countTimer(w, "interval", 250), 1, "启动 250ms 首帧轮询");
  eq(countTimer(w, "timeout", 15000), 1, "保留 15s 超时兜底");

  fireTimer(w, "interval", 250);
  eq(o.className, "frame-overlay show vnc-wait", "未连接时提示条保持");

  setDoc(f, fakeDoc(true));
  fireTimer(w, "interval", 250);
  eq(o.className, "frame-overlay", "noVNC 连上后立即撤掉提示");
  eq(o.innerHTML, "", "提示内容清空");
  eq(countTimer(w, "interval", 250), 0, "轮询与超时定时器均已清理");
  eq(countTimer(w, "timeout", 15000), 0, "超时定时器已清理");
  ok(w.__jsErrors.length === 0, "无 jsdom 运行错误");
}

console.log("[VNC 首帧] 就绪后 onload、超时、跨域与 lite 页");
{
  const w = makeDom();
  const f = startVnc(w);
  setDoc(f, fakeDoc(true));
  f.onload();
  eq(w.document.getElementById("frameOverlay").className, "frame-overlay", "已连接时直接撤遮罩，不闪提示条");
  eq(countTimer(w, "interval", 250), 0, "不启动无谓轮询");
}
{
  const w = makeDom();
  const f = startVnc(w);
  setDoc(f, fakeDoc(false));
  f.onload();
  ok(fireTimer(w, "timeout", 15000), "触发 15s 超时");
  const o = w.document.getElementById("frameOverlay");
  eq(o.className, "frame-overlay show error", "超时进入错误态并触发重试");
  ok(o.textContent.includes("VNC 画面连接超时"), "给出 VNC 专属超时原因");
  eq(countTimer(w, "interval", 250), 0, "错误态停止首帧轮询");
}
{
  const w = makeDom();
  const f = startVnc(w);
  Object.defineProperty(f, "contentDocument", {
    configurable: true,
    get: () => { throw new DOMException("cross origin"); }
  });
  f.onload();
  eq(w.document.getElementById("frameOverlay").className, "frame-overlay", "跨域不可探测时按原行为撤遮罩");
  eq(countTimer(w, "interval", 250), 0, "跨域不启动轮询");
}
{
  const w = makeDom();
  const f = startVnc(w, "vnc_lite.html");
  setDoc(f, fakeDoc(false, "Connecting"));
  f.onload();
  eq(w.document.getElementById("frameOverlay").className, "frame-overlay show vnc-wait", "lite 页 Connecting 时显示提示条");
  setDoc(f, fakeDoc(false, "Connected to X11"));
  fireTimer(w, "interval", 250);
  eq(w.document.getElementById("frameOverlay").className, "frame-overlay", "lite 页 Connected 后撤掉提示条");
}
{
  const w = makeDom();
  const f = startVnc(w);
  setDoc(f, fakeDoc(false));
  f.onload();
  w.eval("clearFrame()");
  eq(countTimer(w, "interval", 250), 0, "clearFrame 清理首帧轮询");
  eq(w.document.getElementById("frameHost").childNodes.length, 0, "clearFrame 移除 iframe");
}

{
  const w = makeDom();
  const f = startVnc(w);
  setDoc(f, null);
  f.onload();
  eq(w.document.getElementById("frameOverlay").className, "frame-overlay", "contentDocument 为 null 时降级撤遮罩");
  eq(countTimer(w, "interval", 250), 0, "contentDocument 为 null 时不启动轮询");
}
{
  // 同 SID 重新挂载后，旧 iframe 的迟到 onload/error 不得污染新挂载
  const w = makeDom();
  const old = startVnc(w);
  setDoc(old, fakeDoc(false));
  old.onload();
  eq(countTimer(w, "interval", 250), 1, "旧挂载启动首帧轮询");
  w.eval('frameLoading("s1"); attachIframe({ sid: "s1" }, "https://example.test/6080/vnc.html?autoconnect=1", 15000);');
  const fresh = w.document.querySelectorAll("#mainFrame")[1];
  setDoc(fresh, fakeDoc(false));
  fresh.onload();
  eq(countTimer(w, "interval", 250), 1, "新挂载 onload 先清旧轮询，不泄漏 interval");
  eq(w.document.getElementById("frameOverlay").className, "frame-overlay show vnc-wait", "新挂载显示等待提示");
  setDoc(old, fakeDoc(true));
  old.onload();
  old.onerror();
  eq(w.document.getElementById("frameOverlay").className, "frame-overlay show vnc-wait", "旧 iframe 迟到事件不撤新挂载遮罩");
  eq(countTimer(w, "interval", 250), 1, "旧 iframe 迟到事件不新增轮询");
}

console.log(`\n结果: ${passed} passed, ${failed} failed`);
process.exit(failed ? 1 : 0);
