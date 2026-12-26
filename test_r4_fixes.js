/**
 * 第四轮修复定向测试（jsdom + Node）。
 * 覆盖：
 *   R4-03 断网文案归一化（errText + toast 出口，业务 detail 不丢）
 *   R4-04 toast aria-live / role=alert
 *   R4-05 19 个 mask 的 dialog 语义 + Esc 在输入框内仍可关最上层 + 焦点归还
 *   R4-08 401 换票慢于总超时时重试不被已 abort 的 signal 立即打断
 *   R4-09 storage 事件跨标签同步内存态且不回写 localStorage
 * 运行：node test_r4_fixes.js
 */
const fs = require("fs");
const path = require("path");
const { JSDOM, VirtualConsole } = require("jsdom");
const { loadPanelScripts } = require("./test_support");

const html = fs.readFileSync(path.join(__dirname, "app", "templates", "index.html"), "utf8");
let passed = 0, failed = 0;
function ok(cond, msg) { if (cond) { passed++; console.log("  ok  -", msg); } else { failed++; console.log("  FAIL-", msg); } }
function eq(a, b, msg) { ok(a === b, `${msg} (期望 ${JSON.stringify(b)}, 实际 ${JSON.stringify(a)})`); }
const tick = () => new Promise(r => setTimeout(r, 10));

function makeDom() {
  const vc = new VirtualConsole();
  vc.on("jsdomError", () => {});
  const dom = new JSDOM(html, {
    runScripts: "dangerously", url: "https://example.test/", virtualConsole: vc,
    beforeParse(w) {
      w.fetch = async () => ({ ok: true, json: async () => ({}) });
      w.WebSocket = class { constructor() {} close() {} send() {} };
      w.alert = () => {}; w.confirm = () => {};
      w.open = () => ({});
    }
  });
  loadPanelScripts(dom.window);
  return dom.window;
}

// 统计 localStorage.setItem 调用，验证 R4-09 零写回。
function spySetItem(w) {
  const orig = w.Storage.prototype.setItem;
  w.__writes = [];
  w.Storage.prototype.setItem = function (k, v) { w.__writes.push(k); return orig.call(this, k, v); };
  return () => { w.Storage.prototype.setItem = orig; };
}

function fireStorage(w, key, newValue) {
  w.dispatchEvent(new w.StorageEvent("storage", { key, newValue, storageArea: w.localStorage }));
}

(async function () {
  // ---------- R4-03 errText 归一化 ----------
  console.log("\n[R4-03 断网文案归一化]");
  {
    const w = makeDom();
    eq(w.CDMP_SHARED.errText(new TypeError("Failed to fetch")), "网络连接失败，请检查网络后重试",
      "TypeError(Failed to fetch) 归一化为中文");
    eq(w.CDMP_SHARED.errText(new TypeError("NetworkError when attempting to fetch resource")),
      "网络连接失败，请检查网络后重试", "NetworkError 归一化为中文");
    eq(w.CDMP_SHARED.errText("加载失败: Failed to fetch"), "加载失败: 网络连接失败，请检查网络后重试",
      "字符串子串替换保留业务前缀");
    eq(w.CDMP_SHARED.errText(new Error("数据库炸了")), "数据库炸了", "业务 detail 原样保留");
    eq(w.CDMP_SHARED.errText("HTTP 500"), "HTTP 500", "HTTP 错误原样保留");
    // toast 出口：模拟调用点拼出的英文断网串
    w.toast("读取标签页失败: " + new TypeError("Failed to fetch").message, "error");
    ok(w.document.getElementById("toast").textContent.indexOf("Failed to fetch") === -1,
      "toast 出口不再泄漏 Failed to fetch");
    ok(w.document.getElementById("toast").textContent.indexOf("网络连接失败") !== -1,
      "toast 出口显示中文断网提示");
    w.close();
  }

  // ---------- R4-04 toast 可访问性 ----------
  console.log("\n[R4-04 toast 可访问性]");
  {
    const w = makeDom();
    const t = w.document.getElementById("toast");
    eq(t.getAttribute("aria-live"), "polite", "toast 容器 aria-live=polite");
    w.toast("出错了", "error");
    eq(t.getAttribute("role"), "alert", "error 语气 role=alert");
    w.toast("成功了", "ok");
    eq(t.getAttribute("role"), "status", "非 error 语气回落 role=status");
    w.close();
  }

  // ---------- R4-05 mask 语义 + Esc + 焦点 ----------
  console.log("\n[R4-05 弹窗键盘可达]");
  {
    const w = makeDom();
    const masks = w.document.querySelectorAll(".mask");
    eq(masks.length, 42, "共 42 个 mask（含系统健康/触发器/组合动作/执行历史/录制编辑与第 11 轮搜索/拓扑/审批策略/主机分组等弹窗）");
    let allDialog = true;
    masks.forEach(m => {
      if (m.getAttribute("role") !== "dialog" || m.getAttribute("aria-modal") !== "true") allDialog = false;
    });
    ok(allDialog, "全部 mask 带 role=dialog aria-modal=true");

    // 在输入框内按 Esc 也能关闭（guard 前置修复）
    w.eval('openKey && openKey()');
    ok(w.document.getElementById("keyMask").classList.contains("open"), "keyMask 打开");
    w.document.getElementById("keyInput").focus();
    w.document.dispatchEvent(new w.KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    ok(!w.document.getElementById("keyMask").classList.contains("open"), "输入框内按 Esc 关闭 keyMask");

    // 连续打开 3 个不同 mask，逐个 Esc 可关
    const seq = ["createMask", "settingsMask", "snippetMask"];
    seq.forEach(id => w.document.getElementById(id).classList.add("open"));
    for (let i = 0; i < seq.length; i++) {
      const openNow = w.document.querySelectorAll(".mask.open");
      eq(openNow.length, 3 - i, `第 ${i + 1} 次 Esc 前仍有 ${3 - i} 个 mask 打开`);
      w.document.dispatchEvent(new w.KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
      await tick();
      ok(!w.document.getElementById(seq[2 - i]).classList.contains("open"), `Esc 关闭最上层 ${seq[2 - i]}`);
    }
    w.close();
  }

  // ---------- R4-08 401 换票慢路径 ----------
  console.log("\n[R4-08 换票慢路径 signal]");
  {
    const w = makeDom();
    let probeCalls = 0, retrySignalAborted = null;
    // timeout=40ms；on401 换票延迟 90ms（慢于总超时，第一跳 timer 已 abort）；
    // 第二跳 fetch 延迟 20ms。若 R4-08 未修复，第二跳 signal 已 aborted 会立即失败。
    // 后台轮询也在用 w.fetch，故只统计 /api/probe，其它请求返回空成功避免干扰。
    w.fetch = async function (url, options) {
      if (String(url).indexOf("/api/probe") === -1) {
        return { ok: true, status: 200, json: async () => ({}) };
      }
      probeCalls++;
      if (probeCalls === 1) {
        return { status: 401, ok: false, statusText: "Unauthorized", json: async () => ({ detail: "expired" }) };
      }
      retrySignalAborted = !!(options && options.signal && options.signal.aborted);
      await new Promise(r => setTimeout(r, 20));
      return { ok: true, status: 200, json: async () => ({ ok: 1 }) };
    };
    const res = await w.CDMP_SHARED.requestJson("/api/probe", {}, 40, {
      on401: async function () { await new Promise(r => setTimeout(r, 90)); return true; },
      keyQuery: function (u) { return u; },
    }).then(r => "OK", e => "ERR:" + e.message);
    eq(res, "OK", "换票慢于总超时后重试成功，未被立即 abort");
    eq(probeCalls, 2, "只重试一次，共两次请求");
    eq(retrySignalAborted, false, "重试发出时 signal 未被 abort（已重建 controller）");
    w.close();
  }

  // ---------- R4-09 storage 同步 ----------
  console.log("\n[R4-09 跨标签 storage 同步]");
  {
    const w = makeDom();
    const restore = spySetItem(w);
    const K = w.CDMP_CONST.STORAGE;
    // settings 同步
    fireStorage(w, K.settings, JSON.stringify({ preview: "cast", page: "vnc.html", quality: "high", captureMode: "snap" }));
    eq(w.eval("settings.preview"), "cast", "settings.preview 同步");
    eq(w.eval("settings.quality"), "high", "settings.quality 同步");
    // monitorSids 同步
    fireStorage(w, K.monitorSids, JSON.stringify(["aaa", "bbb"]));
    eq(w.eval("monitorSids.join(',')"), "aaa,bbb", "monitorSids 同步");
    // groups 同步
    fireStorage(w, K.groups, JSON.stringify({ temp: true, persist: false, profiles: true }));
    eq(w.eval("groupsCollapsed.temp"), true, "groupsCollapsed.temp 同步");
    eq(w.eval("groupsCollapsed.profiles"), true, "groupsCollapsed.profiles 同步");
    // sidebarHidden / uiTheme 同步
    fireStorage(w, K.sidebarHidden, "1");
    eq(w.eval("sidebarHidden"), true, "sidebarHidden 同步");
    fireStorage(w, "uiTheme", "light");
    eq(w.eval("uiTheme"), "light", "uiTheme 同步");
    eq(w.document.documentElement.getAttribute("data-theme"), "light", "uiTheme DOM 生效");
    // apiKey 敏感：不静默替换
    w.eval('apiKey = "old-key"');
    fireStorage(w, K.apiKey, "new-key-external");
    eq(w.eval("apiKey"), "old-key", "apiKey 不被静默替换");
    // 关键：整个同步过程零写回
    eq(w.__writes.length, 0, "storage 同步过程零 localStorage.setItem（无 ping-pong）");
    restore();
    w.close();
  }

  console.log(`\n${passed} passed, ${failed} failed`);
  process.exit(failed ? 1 : 0);
})().catch(e => { console.error(e); process.exit(1); });
