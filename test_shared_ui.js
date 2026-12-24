/**
 * 第七轮：统一反馈原语（Toast / 轻量弹窗）与一键深/浅切换回归（node test_shared_ui.js）。
 * 覆盖：
 *   1. CDMP_SHARED.toast：ok 绿 / warn 黄 / error 红、role、断网文案归一化、自动消失、单节点复用；
 *   2. CDMP_SHARED.ask：确认 / 危险确认默认焦点在取消 / 输入框 / Enter / Esc / 遮罩 / 焦点循环；
 *   3. theme-init.toggleDarkLight：深↔浅、角色主题→浅色、写入 localStorage、aria-pressed、过渡类、storage 跟随；
 *   4. 独立页面接入：都有一键切换按钮与共享脚本，且同屏页 / 抓包页不再使用原生 prompt / confirm / alert。
 * 运行：node test_shared_ui.js
 */
const fs = require("fs");
const path = require("path");
const { JSDOM, VirtualConsole } = require("jsdom");

const ROOT = __dirname;
const read = p => fs.readFileSync(path.join(ROOT, p), "utf8");
const sharedJs = read("app/static/js/00-shared.js");
const themeJs = read("app/static/js/theme-init.js");
const panelCss = read("app/static/panel.css");
const themeCss = read("app/static/theme-vars.css");

let passed = 0, failed = 0;
function ok(cond, msg) {
  if (cond) { passed++; console.log("  ok  -", msg); }
  else { failed++; console.log("  FAIL-", msg); }
}
function eq(a, b, msg) { ok(a === b, `${msg} (期望 ${JSON.stringify(b)}, 实际 ${JSON.stringify(a)})`); }
const sleep = ms => new Promise(r => setTimeout(r, ms));

function makeEnv() {
  const vc = new VirtualConsole();
  const errs = [];
  vc.on("jsdomError", e => errs.push(e.message));
  const dom = new JSDOM('<!DOCTYPE html><html><head></head><body><button id="tg" data-theme-toggle aria-pressed="false">切换</button></body></html>', {
    runScripts: "outside-only", url: "https://example.test/", virtualConsole: vc,
  });
  dom.window.eval(sharedJs);
  dom.window.eval(themeJs);
  dom.window.__errs = errs;
  return dom.window;
}

(async function run() {
  console.log("[共享层] Toast");
  {
    const w = makeEnv();
    const S = w.CDMP_SHARED;
    ok(typeof S.toast === "function" && typeof S.ask === "function", "暴露 toast / ask");
    const el = S.toast("保存成功", "ok");
    ok(!!el && el.className.indexOf("cdmp-toast show ok") >= 0, "ok 类型带 ok 类（绿色左边框）");
    eq(el.getAttribute("role"), "status", "成功提示 role=status");
    eq(el.textContent, "保存成功", "文本写入提示内容");
    S.toast("注意", "warn");
    ok(el.className.indexOf("warn") >= 0 && el.getAttribute("role") === "alert", "warn 类型黄色且立即播报");
    S.toast("失败", "error");
    ok(el.className.indexOf("error") >= 0 && el.getAttribute("role") === "alert", "error 类型红色且立即播报");
    eq(w.document.querySelectorAll(".cdmp-toast").length, 1, "多次提示复用同一个 Toast 节点");
    eq(w.document.querySelectorAll("#cdmp-shared-ui-style").length, 1, "共享样式只注入一次");
    ok(themeCss.length > 0 && w.document.getElementById("cdmp-shared-ui-style").textContent.indexOf("--danger") >= 0,
      "共享样式走主题变量（--danger / --warn / --accent）");

    // 断网英文错误归一化
    S.toast("读取失败: Failed to fetch", "error");
    ok(el.textContent.indexOf("网络连接失败") >= 0 && el.textContent.indexOf("Failed to fetch") < 0,
      "Toast 出口把 Failed to fetch 归一化为中文");
    // 未知类型不污染 class
    S.toast("普通提示", "weird");
    eq(el.className, "cdmp-toast show", "未知类型回落默认样式");

    // 自动消失（按类型停留，可由 opts.duration 覆盖）
    S.toast("短暂提示", "ok", { duration: 20 });
    await sleep(45);
    eq(el.className, "cdmp-toast ok", "停留时间到期后收起");
    eq(w.__errs.length, 0, "Toast 无 JS 异常");
    w.close();
  }

  console.log("[共享层] 轻量确认 / 输入弹窗");
  {
    const w = makeEnv();
    const S = w.CDMP_SHARED;
    // 普通确认：默认焦点在确定，回车确认
    let p = S.ask({ title: "确认操作", message: "继续吗？", okText: "继续" });
    let mask = w.document.querySelector(".cdmp-dlg-mask");
    ok(!!mask && mask.getAttribute("role") === "dialog" && mask.getAttribute("aria-modal") === "true", "弹窗具备 dialog 语义");
    eq(mask.querySelector("h4").textContent, "确认操作", "标题正确");
    eq(mask.querySelector("p").textContent, "继续吗？", "正文正确");
    eq(w.document.activeElement, mask.querySelector("button.ok"), "普通确认默认聚焦确定键");
    mask.querySelector("button.ok").dispatchEvent(new w.KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
    eq(await p, true, "回车确认 resolve(true)");
    eq(w.document.querySelectorAll(".cdmp-dlg-mask").length, 0, "确认后移除弹窗");

    // 危险确认：默认焦点在取消，回车不误删
    p = S.ask({ title: "删除", message: "删除后无法恢复", danger: true, okText: "删除" });
    mask = w.document.querySelector(".cdmp-dlg-mask");
    eq(w.document.activeElement, mask.querySelector(".cdmp-dlg-ops button:not(.ok)"), "危险确认默认聚焦取消键");
    w.document.activeElement.dispatchEvent(new w.KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
    eq(await p, false, "危险确认回车取消，不误执行");
    // 点击危险按钮才执行
    p = S.ask({ title: "删除", danger: true });
    mask = w.document.querySelector(".cdmp-dlg-mask");
    ok(mask.querySelector("button.danger"), "危险确认按钮为红色 danger 样式");
    mask.querySelector("button.danger").click();
    eq(await p, true, "点击危险按钮 resolve(true)");

    // Esc 取消 + 遮罩点击取消
    p = S.ask({ title: "取消测试" });
    w.document.dispatchEvent(new w.KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    eq(await p, false, "Esc 取消确认");
    p = S.ask({ title: "遮罩测试" });
    w.document.querySelector(".cdmp-dlg-mask").dispatchEvent(new w.MouseEvent("mousedown", { bubbles: true }));
    eq(await p, false, "点击遮罩取消确认");

    // 输入弹窗：预填、全选、回车提交、Esc 返回 null
    p = S.ask({ title: "新建标签页", input: true, defaultValue: "about:blank", okText: "打开" });
    mask = w.document.querySelector(".cdmp-dlg-mask");
    const input = mask.querySelector("input");
    ok(!!input, "输入模式渲染 input");
    eq(input.value, "about:blank", "预填默认值");
    eq(w.document.activeElement, input, "输入模式默认聚焦输入框");
    input.value = "https://example.com";
    input.dispatchEvent(new w.KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
    eq(await p, "https://example.com", "回车提交输入值");
    p = S.ask({ title: "新建标签页", input: true });
    w.document.dispatchEvent(new w.KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    eq(await p, null, "输入模式 Esc 返回 null");

    // Tab 焦点循环：输入框 → 取消 → 确定 → 输入框
    p = S.ask({ title: "焦点循环", input: true });
    mask = w.document.querySelector(".cdmp-dlg-mask");
    const focusables = [mask.querySelector("input"), mask.querySelector("button:not(.ok)"), mask.querySelector("button.ok")];
    focusables[0].focus();
    w.document.dispatchEvent(new w.KeyboardEvent("keydown", { key: "Tab", bubbles: true }));
    eq(w.document.activeElement, focusables[1], "Tab 从输入框移到取消");
    w.document.dispatchEvent(new w.KeyboardEvent("keydown", { key: "Tab", bubbles: true }));
    eq(w.document.activeElement, focusables[2], "Tab 移到确定");
    w.document.dispatchEvent(new w.KeyboardEvent("keydown", { key: "Tab", shiftKey: true, bubbles: true }));
    eq(w.document.activeElement, focusables[1], "Shift+Tab 反向循环");
    w.document.dispatchEvent(new w.KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    await p;
    eq(w.__errs.length, 0, "弹窗无 JS 异常");
    w.close();
  }

  console.log("[主题] 一键深 / 浅切换与平滑过渡");
  {
    const w = makeEnv();
    const T = w.CDMP_THEME_INIT;
    const html = w.document.documentElement;
    const btn = w.document.getElementById("tg");
    eq(T.current(), "dark", "默认深色");
    eq(T.toggleDarkLight(), "light", "深色点一下切到浅色");
    eq(html.getAttribute("data-theme"), "light", "写入 data-theme=light");
    eq(w.localStorage.getItem("uiTheme"), "light", "持久化到 uiTheme（其它页面同步）");
    eq(btn.getAttribute("aria-pressed"), "true", "切换按钮 aria-pressed=true");
    ok(html.classList.contains("theme-anim"), "切换瞬间挂上过渡类 theme-anim");
    await sleep(340);
    ok(!html.classList.contains("theme-anim"), "约 300ms 后移除过渡类");

    eq(T.toggleDarkLight(), "dark", "浅色再点回到深色");
    eq(html.getAttribute("data-theme"), null, "深色移除 data-theme");
    eq(w.localStorage.getItem("uiTheme"), "dark", "持久化为 dark");
    eq(btn.getAttribute("aria-pressed"), "false", "aria-pressed=false");

    T.apply("sakura", true);
    eq(T.isLight("sakura"), false, "角色主题视为深色系");
    eq(T.toggleDarkLight(), "light", "角色主题点一下回到浅色");
    // 其它标签页切换：storage 事件跟随且不写回
    w.localStorage.setItem("uiTheme", "light");
    w.dispatchEvent(new w.StorageEvent("storage", { key: "uiTheme", newValue: "crimson" }));
    eq(html.getAttribute("data-theme"), "crimson", "storage 事件跟随其它页面主题");
    eq(w.localStorage.getItem("uiTheme"), "light", "storage 跟随不写回 localStorage");
    eq(btn.getAttribute("aria-pressed"), "false", "跟随到深色系时 aria-pressed 同步");
    ok(themeCss.indexOf("html.theme-anim") >= 0 && themeCss.indexOf("prefers-reduced-motion") >= 0,
      "theme-vars.css 定义主题过渡并尊重减少动态偏好");
    eq(w.__errs.length, 0, "主题脚本无 JS 异常");
    w.close();
  }

  console.log("[样式与页面接入]");
  {
    ok(panelCss.indexOf(".toast.warn") >= 0, "panel.css 增加黄色警告 Toast");
    ok(panelCss.indexOf("html.theme-anim") >= 0, "panel.css 同步主题过渡规则");
    ok(panelCss.indexOf(".tool-menu.up") >= 0 && panelCss.indexOf(".tool-menu.left") >= 0, "工具菜单具备上翻 / 左对齐避让样式");
    ok(panelCss.indexOf("@media (max-width: 560px)") >= 0 && /\u002etoast\s*\{[^}]*left:\s*12px/s.test(panelCss),
      "小屏 Toast 铺满底部不裁切");
    const pages = ["cast", "devtools", "quiet", "share", "sniff"];
    pages.forEach(name => {
      const h = read("app/templates/" + name + ".html");
      ok(h.indexOf("data-theme-toggle") >= 0 && h.indexOf("CDMP_THEME_INIT.toggleDarkLight()") >= 0,
        name + " 页提供一键深/浅按钮");
      ok(h.indexOf('src="/static/js/00-shared.js"') >= 0, name + " 页引入共享层");
    });
    const devtools = read("app/templates/devtools.html");
    ok(!/window\.prompt|window\.confirm|window\.alert/.test(devtools), "devtools 页不再使用原生 prompt / confirm / alert");
    const sniffJs = read("app/static/js/07-sniff.js");
    ok(!/\balert\(/.test(sniffJs), "07-sniff.js 不再使用原生 alert");
    ok(sniffJs.indexOf("CDMP_SHARED.ask") >= 0 || sniffJs.indexOf("SHARED.ask") >= 0, "抓包页删除走后端确认弹窗");
    const index = read("app/templates/index.html");
    ok(index.indexOf('id="btnThemeQuick"') >= 0 && index.indexOf('id="i-sun"') >= 0 && index.indexOf('id="i-moon"') >= 0,
      "管理页顶栏提供一键切换按钮与线性日/月图标");
    const quiet = read("app/templates/quiet.html");
    ok(quiet.indexOf("rows = [];") >= 0 && quiet.indexOf("避免串页") >= 0, "quiet 页重连时清空旧列表与详情");
    const share = read("app/templates/share.html");
    ok(share.indexOf('registerTimer("shareExpire"') >= 0, "只读分享倒计时登记到共享计时器");
  }

  console.log(`\n共享 UI 原语测试：${passed} 通过 / ${failed} 失败`);
  process.exit(failed ? 1 : 0);
})();
