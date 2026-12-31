/**
 * 手机端详情栏折叠（jsdom + CSS 规则检查）。
 * 覆盖：
 *   - 详情栏默认带 mobile-compact 类，CDP 端点/工具链接包在 .detail-links 内（供 CSS 收起）
 *   - 存在「端点与工具」按钮，默认 aria-expanded=false；点 toggleDetailMore 后展开、文案与类同步
 *   - 展开后切实例 / 刷新列表仍保持展开；再次点击恢复收起
 *   - 桌面端按钮隐藏、手机端才显示的 CSS 规则存在
 * 运行：node test_mobile_detail_ui.js
 */
const fs = require("fs");
const path = require("path");
const { JSDOM, VirtualConsole } = require("jsdom");
const { loadPanelScripts } = require("./test_support");

const html = fs.readFileSync(path.join(__dirname, "app", "templates", "index.html"), "utf8");
const css = fs.readFileSync(path.join(__dirname, "app", "static", "panel.css"), "utf8");

let passed = 0, failed = 0;
function ok(cond, msg) {
  if (cond) { passed++; console.log("  ok  -", msg); }
  else { failed++; console.log("  FAIL-", msg); }
}
function eq(a, b, msg) { ok(a === b, `${msg} (期望 ${JSON.stringify(b)}, 实际 ${JSON.stringify(a)})`); }

function makeDom() {
  const vc = new VirtualConsole();
  const jsErrors = [];
  vc.on("jsdomError", e => jsErrors.push(e.message));
  const dom = new JSDOM(html, {
    runScripts: "dangerously", url: "https://example.test/", virtualConsole: vc,
    beforeParse(w) {
      w.fetch = async () => ({ ok: true, json: async () => ({}) });
      w.WebSocket = class { constructor() {} close() {} send() {} };
      w.alert = () => {}; w.confirm = () => true;
      w.setInterval = () => 0; w.clearInterval = () => {};
    }
  });
  loadPanelScripts(dom.window);
  dom.window.__jsErrors = jsErrors;
  return dom.window;
}

const FAKE = {
  "sid-m-1": { sid: "sid-m-1", status: "running", host: "local", debug_port: 9222,
    browser_mode: "headless", profile_mode: "ephemeral", cdp_http_proxy: "/9222",
    note: "电商主号", timezone: "Asia/Shanghai" },
  "sid-m-2": { sid: "sid-m-2", status: "running", host: "local", debug_port: 9223,
    browser_mode: "headless", profile_mode: "ephemeral", cdp_http_proxy: "/9223" },
};

(async () => {
  console.log("[手机详情栏] 默认收起，按钮与链接容器就位");
  {
    const w = makeDom();
    w.eval("instances = " + JSON.stringify(FAKE) + "; selectedSid = 'sid-m-1'; render();");
    const d = w.document;
    const detail = d.getElementById("detail");
    ok(!!detail, "#detail 存在");
    ok(detail.classList.contains("mobile-compact"), "默认带 mobile-compact 类");
    const links = detail.querySelector(".detail-links");
    ok(!!links, ".detail-links 容器存在");
    ok(links && links.querySelectorAll(".lk").length > 0, "CDP 端点/工具按钮都在 .detail-links 内");
    const btn = detail.querySelector(".detail-more-btn");
    ok(!!btn, "存在「端点与工具」按钮");
    eq(btn ? btn.getAttribute("aria-expanded") : null, "false", "默认 aria-expanded=false");
    eq(btn ? btn.textContent : null, "展开详情", "默认按钮文案");
    ok(!!detail.querySelector(".detail-meta"), ".detail-meta 仍在（时区/目录/备注行）");
    eq(w.__jsErrors.length, 0, "渲染无 JS 异常");
    w.close();
  }

  console.log("[标签页标题] 运行中实例数写进 document.title");
  {
    const w = makeDom();
    w.eval("instances = " + JSON.stringify(FAKE) + "; selectedSid = 'sid-m-1'; render();");
    eq(w.document.title, "(2) CDP Browser Manager", "有 2 个运行中实例时标题带 (2)");
    w.eval("instances = {}; render();");
    eq(w.document.title, "CDP Browser Manager", "没有运行中实例时标题恢复原样");
    w.close();
  }

  console.log("[手机详情栏] 展开 / 收起 / 记忆状态");
  {
    const w = makeDom();
    w.eval("instances = " + JSON.stringify(FAKE) + "; selectedSid = 'sid-m-1'; render();");
    const d = w.document;
    const detail = () => d.getElementById("detail");
    ok(!w.eval("detailMoreOpen"), "初始 detailMoreOpen=false");

    w.eval("toggleDetailMore()");
    ok(!detail().classList.contains("mobile-compact"), "展开后去掉 mobile-compact");
    eq(detail().querySelector(".detail-more-btn").getAttribute("aria-expanded"), "true", "展开后 aria-expanded=true");
    eq(detail().querySelector(".detail-more-btn").textContent, "收起详情", "展开后按钮文案");

    // 切实例后仍保持展开（用户刚打开就想看另一台的端点）
    w.eval("selectedSid = 'sid-m-2'; render();");
    ok(w.eval("detailMoreOpen") === true, "切实例后仍保持展开");
    ok(!detail().classList.contains("mobile-compact"), "切实例后详情栏仍为展开态");

    w.eval("toggleDetailMore()");
    ok(detail().classList.contains("mobile-compact"), "再次点击恢复收起");
    eq(detail().querySelector(".detail-more-btn").getAttribute("aria-expanded"), "false", "收起后 aria-expanded=false");
    eq(w.eval("detailMoreOpen"), false, "detailMoreOpen 复位");

    // 没有选中实例时不报错
    w.eval("selectedSid = null; render(); toggleDetailMore();");
    eq(w.__jsErrors.length, 0, "无选中实例时切换也不报错");
    w.close();
  }

  console.log("[手机详情栏] CSS 规则");
  {
    ok(/\.detail \.detail-more-btn\s*\{\s*display:\s*none;\s*\}/.test(css), "桌面端默认隐藏 .detail-more-btn");
    const m = css.match(/@media \(max-width: 640px\)\s*\{([\s\S]*?)\n        \}/);
    const block = m ? m[1] : "";
    ok(/\.detail\.mobile-compact \.detail-links\s*\{[^}]*display:\s*none/.test(block), "手机端收起 .detail-links");
    ok(/\.detail\.mobile-compact \.detail-meta[^{]*\{[^}]*display:\s*none/.test(block), "手机端收起 .detail-meta");
    ok(/\.detail\.mobile-compact \.detail-main > :not\(\.detail-identity\)/.test(block), "收起态只留身份/停止/展开按钮（隐藏 CDP 地址与画质控件）");
    ok(/\.detail \.detail-more-btn\s*\{[^}]*display:\s*inline-flex/.test(block), "手机端显示展开按钮");
    ok(/\.detail\.mobile-compact \.detail-identity\s*\{[^}]*flex:\s*1 1 auto;[^}]*min-width:\s*0;[^}]*flex-wrap:\s*wrap/.test(block),
      "手机端身份区占剩余宽度且徽标可折行，避免右侧徽标被裁切");
    ok(/\.detail\.mobile-compact \.detail-main > \.btn-danger,[^}]*\}/.test(block),
      "手机端停止/展开按钮不发生挤压");
  }

  console.log(`\n结果: ${passed} passed, ${failed} failed`);
  process.exit(failed ? 1 : 0);
})().catch((e) => { console.error("FATAL", e); process.exit(1); });
