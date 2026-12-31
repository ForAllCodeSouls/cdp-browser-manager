/**
 * 英文 / 日文界面：详情栏（data-i18n-raw 容器）静态文案显式标记翻译 + 工具菜单 / 顶栏 / 新建弹窗补齐。
 * 覆盖：
 *   - 详情栏在 en 下静态标签全部译为英文、标题提示同步翻译；切回 zh 恢复中文
 *   - 运行时数据（实例名 / 备注）即使与词典 key 同名也不被翻译
 *   - 详情栏展开/收起按钮、抓屏节奏（动态文案）随 render 重新翻译
 *   - 工具菜单分组标题与按钮、新建弹窗高级项、顶栏按钮提示在 en 有译文
 *   - 手机端工具菜单放宽宽度的 CSS 规则存在
 * 运行：node test_detail_i18n_ui.js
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
const CJK = /[\u4e00-\u9fff]/;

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

// 字段齐全的完整浏览器实例：覆盖目录 / 备注 / 时区 / 双 CDP 地址 / 抓屏控件 / 画面按钮
const FAKE = {
  "sid-full-1": {
    sid: "sid-full-1", status: "running", host: "local", debug_port: 9222,
    browser_mode: "full", profile_mode: "persistent", profile_name: "shop-account",
    cdp_http_proxy: "/9222", cdp_http: "http://127.0.0.1:9222",
    note: "vip-note", timezone: "Asia/Tokyo",
  },
};

function renderEn(w, sid) {
  w.eval("settings.preview = 'cast'; settings.quality = 'high'; settings.captureMode = 'snap'; settings.snapRate = 'fast';");
  w.eval("applyLang('en');");
  w.eval("instances = " + JSON.stringify(FAKE) + "; selectedSid = '" + (sid || "sid-full-1") + "'; render();");
}

(async () => {
  console.log("[详情栏] 英文界面静态文案全部显式翻译");
  {
    const w = makeDom();
    renderEn(w);
    const d = w.document;
    const detail = d.getElementById("detail");
    const text = detail.textContent;

    // 静态标签
    for (const t of ["Full browser", "Capture", "VNC refresh", "Profile", "Notes", "Time zone",
      "Data saving", "Balanced", "High definition", "Fast", "Standard", "Eco",
      "Capture view ↗", "Stop", "Show details", "CDP endpoints", "Tools", "Copy",
      "Copy browser WS", "Copy page WS", "Python code", "Dev Tools", "Low-Exposure Capture",
      "Version info ↗", "Target list ↗", "Protocol schema ↗", "Protocol docs ↗"]) {
      ok(text.indexOf(t) !== -1, `详情栏英文文案出现：${t}`);
    }
    ok(text.indexOf("CDP (domain)") !== -1, "CDP(域名) 译为 CDP (domain)");
    ok(text.indexOf("CDP (direct)") !== -1, "CDP(直连) 译为 CDP (direct)");
    ok(!/[\u4e00-\u9fff]/.test(text.replace(/vip-note|shop-account|Asia\/Tokyo/g, "")),
      "详情栏可见文本无中文残留（运行时数据除外）：" + (text.match(/[\u4e00-\u9fff]+/g) || []).join("|"));

    // 属性提示
    const byCls = (sel) => detail.querySelector(sel);
    eq(byCls(".meta-edit-btn").getAttribute("title"), "Edit the instance's display name and notes",
      "重命名按钮 title 译为英文");
    eq(byCls(".detail-more-btn").getAttribute("title"),
      "Show/hide CDP address, quality, capture mode and endpoint tools", "展开按钮 title 译为英文");
    eq(byCls(".btn-danger").getAttribute("title"), null, "停止按钮不额外挂 title");
    const qbtn = detail.querySelector(".seg.qseg button");
    ok(qbtn && !CJK.test(qbtn.getAttribute("title") || ""), "画质按钮 title 无中文");
    const links = Array.from(detail.querySelectorAll(".detail-links .lk"));
    ok(links.length >= 8, "端点与工具链接数量正常：" + links.length);
    ok(links.every(a => !CJK.test(a.textContent) && !CJK.test(a.getAttribute("title") || "")),
      "全部端点/工具链接文字与 title 均无中文：" + links.filter(a => CJK.test(a.textContent)).map(a => a.textContent).join(","));
    ok(detail.querySelector(".qhint") && !CJK.test(detail.querySelector(".qhint").textContent),
      "抓屏说明（动态拼装文案）已翻译：" + (detail.querySelector(".qhint") || {}).textContent);
    eq(w.__jsErrors.length, 0, "渲染无 JS 异常");
    w.close();
  }

  console.log("[详情栏] 切回中文恢复原文；运行时数据不被误翻");
  {
    const w = makeDom();
    renderEn(w);
    w.eval("applyLang('zh');");
    w.eval("render();");
    const detail = w.document.getElementById("detail");
    ok(detail.textContent.indexOf("完整浏览器") !== -1, "切回中文后按钮恢复中文");
    ok(detail.textContent.indexOf("展开详情") !== -1, "切回中文后展开按钮恢复中文");
    ok(detail.textContent.indexOf("CDP 端点") !== -1, "切回中文后 CDP 端点恢复中文");
    w.close();
  }

  console.log("[详情栏] 展开/收起按钮与备注文本随 render 翻译，且不误翻用户数据");
  {
    const w = makeDom();
    // 备注故意取词典里存在的词「工具」，属于运行时数据，不应被翻译
    const fake = JSON.parse(JSON.stringify(FAKE));
    fake["sid-full-1"].note = "工具";
    w.eval("settings.preview = 'cast'; settings.quality = 'high';");
    w.eval("applyLang('en');");
    w.eval("instances = " + JSON.stringify(fake) + "; selectedSid = 'sid-full-1'; render();");
    const detail = () => w.document.getElementById("detail");
    ok(detail().textContent.indexOf("工具") !== -1, "备注里的「工具」作为用户数据保持原文");
    ok(detail().querySelector(".lk-label") && detail().querySelector(".lk-label").textContent !== "工具",
      "同名的静态标签「CDP 端点 / 工具」仍被翻译");
    w.eval("toggleDetailMore();");
    eq(detail().querySelector(".detail-more-btn").textContent, "Hide details", "展开后按钮译为 Hide details");
    ok(!CJK.test(detail().querySelector(".detail-more-btn").getAttribute("title") || ""), "展开后按钮 title 仍为译文");
    w.eval("applyLang('ja');");
    w.eval("render();");
    eq(detail().querySelector(".detail-more-btn").textContent, "詳細を隠す", "日语界面展开态按钮为 詳細を隠す");
    ok(detail().textContent.indexOf("CDP エンドポイント") !== -1, "日语界面 CDP 端点已翻译");
    w.close();
  }

  console.log("[棋盘外] 工具菜单 / 新建弹窗 / 顶栏提示的英文日文补齐");
  {
    const w = makeDom();
    w.eval("applyLang('en');");
    const d = w.document;
    const titles = Array.from(d.querySelectorAll("#toolMenu .tool-group-title")).map(e => e.textContent.trim());
    ok(titles.indexOf("Multi-host & access") !== -1 && titles.indexOf("Security & compliance") !== -1,
      "工具菜单分组标题已翻译：" + titles.join("|"));
    const btns = Array.from(d.querySelectorAll("#toolMenu .tool-group button")).map(b => b.textContent.trim());
    ok(btns.indexOf("Global capture") !== -1 && btns.indexOf("Audit verification") !== -1 && btns.indexOf("Redaction rules") !== -1,
      "工具菜单按钮已翻译（全局抓包 / 审计校验 / 脱敏规则）");
    ok(btns.every(t => !CJK.test(t)), "工具菜单无中文残留：" + btns.filter(t => CJK.test(t)).join("|"));

    eq(d.getElementById("createAdvState").textContent, "Default", "新建弹窗高级项摘要「默认」译英文");
    ok(!CJK.test(d.getElementById("stealthHint").textContent), "启动层伪装说明已翻译");
    ok(d.getElementById("createProxy").getAttribute("placeholder").indexOf("leave empty for direct") !== -1,
      "代理输入框 placeholder 已翻译");
    ok(!CJK.test(d.getElementById("btnMonitor").getAttribute("title") || ""), "顶栏监控按钮 title 已翻译");
    ok(!CJK.test(d.getElementById("btnKey").getAttribute("title") || ""), "顶栏密钥按钮 title 已翻译");
    ok(!CJK.test(d.getElementById("btnShare").getAttribute("title") || ""), "顶栏分享按钮 title 已翻译");
    ok(!CJK.test(d.getElementById("btnRemote").getAttribute("title") || ""), "顶栏远程按钮 title 已翻译");

    w.eval("applyLang('ja');");
    const jaTitles = Array.from(d.querySelectorAll("#toolMenu .tool-group-title")).map(e => e.textContent.trim());
    const btnJa = Array.from(d.querySelectorAll("#toolMenu .tool-group button")).map(b => b.textContent.trim());
    const zhOnly = ["多主机与权限", "安全与合规", "组合动作模板", "事件触发器", "执行历史", "全局抓包",
      "系统健康", "跨主机搜索", "主机延迟与拓扑", "高危审批策略", "拦截策略", "泄漏扫描", "登录锁定",
      "TLS 证书", "审计校验", "脱敏规则"];
    const leftJa = jaTitles.concat(btnJa).filter(t => zhOnly.indexOf(t) !== -1);
    ok(leftJa.length === 0, "日语工具菜单无中文原文残留：" + leftJa.join("|"));
    ok(jaTitles.indexOf("マルチホストと権限") !== -1 && btnJa.indexOf("グローバル傍受") !== -1,
      "日语分组标题与按钮已翻译");
    eq(d.getElementById("createAdvState").textContent, "デフォルト", "新建弹窗高级项摘要「默认」译日文");
    w.close();
  }

  console.log("[顶栏] 凭据角色徽标悬浮提示按语言拼接");
  {
    const w = makeDom();
    w.eval("authKnown = true; authInfo = { role: 'admin', kind: 'api_key' };");
    w.eval("applyLang('en'); updateRoleBadge();");
    const el = w.document.getElementById("roleBadge");
    ok(el.title.indexOf("Credential role: Admin") === 0, "英文提示：" + el.title);
    ok(el.title.indexOf("Source: API key") !== -1, "英文提示含来源译文：" + el.title);
    ok(!CJK.test(el.title), "英文提示无中文残留");
    w.eval("applyLang('ja'); updateRoleBadge();");
    ok(el.title.indexOf("認証ロール：管理者") === 0, "日文提示：" + el.title);
    w.eval("applyLang('zh'); updateRoleBadge();");
    ok(el.title.indexOf("当前凭据角色：管理员") === 0, "中文提示恢复：" + el.title);
    w.close();
  }

  console.log("[顶栏] 屏幕锁按钮提示与日志过滤框 aria-label 跟随语言");
  {
    const w = makeDom();
    w.eval("applyLang('en');");
    const d = w.document;
    const lock = d.getElementById("btnScreenLock");
    eq(lock.title, "Lock view input to prevent accidental clicks during scripts", "未锁定时 title 英译");
    eq(lock.querySelector("span").textContent, "Screen Lock", "屏幕锁文字英译");
    eq(d.getElementById("logFilter").getAttribute("aria-label"), "Filter logs", "日志过滤框 aria-label 英译");
    eq(d.getElementById("logFilter").getAttribute("placeholder"), "Filter logs: type a keyword", "日志过滤框 placeholder 英译");
    w.eval("applyLang('ja');");
    eq(lock.title, "画面入力をロックし、スクリプト実行中の誤クリックを防ぎます", "未锁定时 title 日译");
    eq(d.getElementById("logFilter").getAttribute("aria-label"), "ログを絞り込む", "日志过滤框 aria-label 日译");
    eq(d.getElementById("logFilter").getAttribute("placeholder"), "ログを絞り込み：キーワードを入力", "日志过滤框 placeholder 日译");
    // 锁定后：标题换成另一条译文、文字为「已锁定」译文，切换语言仍跟随
    w.eval("screenLocked = true; applyScreenLock();");
    eq(lock.title, "画面入力がロックされています。クリックして解除", "锁定后 title 日译");
    eq(lock.querySelector("span").textContent, "ロック中", "锁定后文字日译");
    w.eval("applyLang('en');");
    eq(lock.title, "View input locked; click to unlock", "锁定后切换英文 title 跟随");
    eq(lock.querySelector("span").textContent, "Locked", "锁定后切换英文文字跟随");
    w.eval("applyLang('zh'); applyScreenLock();");
    eq(lock.title, "画面输入已锁定，点击解锁", "切回中文 title 恢复原文");
    w.eval("screenLocked = false; applyScreenLock();");
    eq(lock.title, "锁定画面输入，防止脚本执行时误点击", "解锁后中文 title 恢复原文");
    w.close();
  }

  console.log("[补齐] 新建弹窗输入框 placeholder 与工具搜索 aria-label");
  {
    const w = makeDom();
    const name = w.document.getElementById("createName");
    const search = w.document.getElementById("toolMenuSearch");
    w.eval("applyLang('en');");
    eq(name.getAttribute("placeholder"), "e.g. shop-account", "新建名称 placeholder 英译");
    eq(search.getAttribute("aria-label"), "Search tools", "工具搜索 aria-label 英译");
    w.eval("applyLang('ja');");
    eq(name.getAttribute("placeholder"), "例：shop-account", "新建名称 placeholder 日译");
    eq(search.getAttribute("aria-label"), "ツールを検索", "工具搜索 aria-label 日译");
    w.eval("applyLang('zh');");
    eq(name.getAttribute("placeholder"), "例如：shop-account", "切回中文恢复原文");
    eq(search.getAttribute("aria-label"), "搜索工具", "工具搜索 aria-label 恢复中文");
    w.close();
  }

  console.log("[样式] 手机端工具菜单放宽宽度");
  {
    const m = css.match(/@media \(max-width: 640px\)\s*\{([\s\S]*?)\n        \}/);
    const block = m ? m[1] : "";
    ok(/\.tool-menu\s*\{[^}]*width:\s*min\(300px,\s*calc\(100vw - 16px\)\)/.test(block),
      "手机断点内 .tool-menu 宽度放宽到 min(300px, 100vw - 16px)");
  }

  console.log(`\n结果: ${passed} passed, ${failed} failed`);
  process.exit(failed ? 1 : 0);
})().catch((e) => { console.error("FATAL", e); process.exit(1); });
