/**
 * 工具菜单体验（jsdom + CSS 规则检查）。
 * 覆盖：
 *   - 菜单内有吸顶搜索框与「无匹配」空态；按关键字过滤会隐藏不匹配的工具项/分组
 *   - 按中文原文也能匹配（切到英文后输入「审计」仍能筛出工具）
 *   - 选中任一工具项后菜单立即收起；点菜单外收起；Esc 收起菜单并把焦点还给「工具」按钮
 *   - 重新打开时搜索词清空、所有工具恢复可见
 *   - 视口定位：按上下剩余空间决定展开方向并把 max-height 限制到该侧可用高度（手机不再被顶出屏幕）
 * 运行：node test_tool_menu_ui.js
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
const visible = (w) => Array.from(w.document.querySelectorAll("#toolMenu .tool-group button"))
  .filter(b => b.style.display !== "none");
const visibleGroups = (w) => Array.from(w.document.querySelectorAll("#toolMenu .tool-group"))
  .filter(g => g.style.display !== "none");

console.log("[工具菜单] 结构：搜索框与空态提示");
{
  const w = makeDom();
  const d = w.document;
  const menu = d.getElementById("toolMenu");
  const inp = d.getElementById("toolMenuSearch");
  ok(!!inp && menu.contains(inp), "搜索框位于工具菜单内");
  ok(/^搜索工具/.test(inp.getAttribute("placeholder") || ""), "搜索框有提示文字");
  ok(inp.getAttribute("oninput") && inp.getAttribute("oninput").indexOf("filterToolMenu") >= 0, "输入即过滤");
  ok((inp.getAttribute("onkeydown") || "").indexOf("selectFirstTool") >= 0, "回车打开第一项");
  const empty = d.getElementById("toolMenuEmpty");
  ok(!!empty && empty.hidden === true, "空态提示默认隐藏");
  eq(menu.querySelectorAll(".tool-group").length, 5, "5 个工具分组");
  ok(menu.querySelectorAll(".tool-group button").length >= 28, "工具项齐全（>=28）");
  w.close();
}

console.log("[工具菜单] 关键字过滤 / 空态 / 复原");
{
  const w = makeDom();
  const d = w.document;
  w.eval("toggleToolMenu()");
  ok(d.getElementById("toolMenu").classList.contains("open"), "toggleToolMenu 打开菜单");
  eq(visible(w).length, d.querySelectorAll("#toolMenu .tool-group button").length, "未过滤时全部可见");

  w.eval("filterToolMenu('Cookies')");
  eq(visible(w).length, 1, "过滤 Cookies 只剩 1 项");
  ok(visible(w)[0].textContent.indexOf("Cookies") >= 0, "剩下的是 Cookies 导出/注入");
  eq(visibleGroups(w).length, 1, "其余分组隐藏");
  eq(d.getElementById("toolMenuEmpty").hidden, true, "有结果时不显示空态");

  w.eval("filterToolMenu('cookies')");
  eq(visible(w).length, 1, "过滤不区分大小写");

  w.eval("filterToolMenu('不存在xyz')");
  eq(visible(w).length, 0, "无匹配时所有工具隐藏");
  eq(visibleGroups(w).length, 0, "无匹配时所有分组隐藏");
  eq(d.getElementById("toolMenuEmpty").hidden, false, "无匹配时显示空态提示");

  w.eval("filterToolMenu('')");
  eq(visible(w).length, d.querySelectorAll("#toolMenu .tool-group button").length, "清空关键字后恢复全部");
  eq(d.getElementById("toolMenuEmpty").hidden, true, "空态提示重新隐藏");
  w.close();
}

console.log("[工具菜单] 英文界面下仍可按中文原文搜索");
{
  const w = makeDom();
  w.applyLang("en");
  w.eval("filterToolMenu('审计')");
  const vis = visible(w);
  ok(vis.length >= 2, "英文界面输入「审计」仍能筛出审计相关工具（" + vis.length + " 项）");
  ok(vis.some(b => /审计/.test(b.textContent) || /audit/i.test(b.textContent)), "结果里包含审计工具");
  const w2 = makeDom();
  w2.applyLang("en");
  w2.eval("filterToolMenu('audit')");
  ok(visible(w2).length >= 1, "英文界面输入译文关键字 audit 也能筛出");
  w.close(); w2.close();
}

console.log("[工具菜单] 选中工具 / 点外部 / Esc 都会收起");
{
  const w = makeDom();
  const d = w.document;
  w.eval("toggleToolMenu()");
  const inp = d.getElementById("toolMenuSearch");
  inp.value = "Cookies";
  w.eval("filterToolMenu('Cookies')");
  // 模拟点中一个工具项：塞一个无副作用的按钮进菜单再点击，验证委托处理器收起菜单
  const fake = d.createElement("button");
  fake.textContent = "占位工具";
  d.querySelector("#toolMenu .tool-group").appendChild(fake);
  fake.click();
  ok(!d.getElementById("toolMenu").classList.contains("open"), "点击菜单内任一工具项后菜单收起");
  eq(inp.value, "", "收起时清空搜索词");
  eq(d.getElementById("toolMenuEmpty").hidden, true, "收起时空态提示复位");
  ok(visible(w).length === d.querySelectorAll("#toolMenu .tool-group button").length, "收起后过滤状态复位（占位按钮也重新可见）");
  fake.remove();

  // 点菜单外部收起
  w.eval("toggleToolMenu()");
  ok(d.getElementById("toolMenu").classList.contains("open"), "再次打开");
  d.body.click();
  ok(!d.getElementById("toolMenu").classList.contains("open"), "点击菜单外区域收起");

  // Esc 收起并把焦点还给「工具」按钮
  w.eval("toggleToolMenu()");
  ok(d.getElementById("toolMenu").classList.contains("open"), "第三次打开");
  d.dispatchEvent(new w.KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
  ok(!d.getElementById("toolMenu").classList.contains("open"), "Esc 收起工具菜单");
  eq(d.activeElement, d.querySelector("#toolMore > button"), "焦点回到「工具」按钮");

  // 再次打开：搜索框值已重置
  w.eval("toggleToolMenu()");
  eq(d.getElementById("toolMenuSearch").value, "", "重新打开时搜索框为空");
  ok(d.getElementById("toolMenu").classList.contains("open"), "重新打开成功");
  eq(w.__jsErrors.length, 0, "全程无 JS 异常");
  w.close();
}

console.log("[工具菜单] 回车打开第一项匹配工具");
{
  const w = makeDom();
  const d = w.document;
  w.eval("toggleToolMenu(); filterToolMenu('Cookies');");
  let clicked = 0;
  const vis = visible(w)[0];
  vis.addEventListener("click", () => { clicked++; }, true);
  w.eval("selectFirstTool()");
  eq(clicked, 1, "selectFirstTool 点中当前唯一可见的工具");
  ok(!d.getElementById("toolMenu").classList.contains("open"), "选中后菜单收起");
  w.close();
}

console.log("[工具菜单] 视口定位：按剩余空间选方向并限高");
{
  const w = makeDom();
  const d = w.document;
  const menu = d.getElementById("toolMenu");
  const wrap = d.getElementById("toolMore");
  const btn = wrap.querySelector("button");
  const setRect = (el, r) => { el.getBoundingClientRect = () => Object.assign(
    { top: 0, left: 0, right: 0, bottom: 0, width: 0, height: 0 }, r); };

  // 手机 390x844：工具按钮在 y=120..150，菜单内容高 1231（比视口高）
  Object.defineProperty(w, "innerWidth", { value: 390, configurable: true });
  Object.defineProperty(w, "innerHeight", { value: 844, configurable: true });
  setRect(btn, { top: 120, bottom: 150, left: 12, right: 150, width: 138, height: 30 });
  setRect(wrap, { top: 120, bottom: 150, left: 12, right: 150, width: 138, height: 30 });
  Object.defineProperty(menu, "offsetHeight", { value: 1231, configurable: true });
  setRect(menu, { top: 156, bottom: 156 + 682, left: 12, right: 12 + 200, width: 200, height: 682 });
  w.eval("toggleToolMenu()");
  ok(!menu.classList.contains("up"), "下方空间更大时不向上翻（手机上不再被顶出屏幕）");
  eq(menu.style.maxHeight, "682px", "max-height 限制为下方可用高度 844-150-12");
  eq(menu.style.left, "", "菜单未越界时不加内联偏移");

  // 菜单比屏幕宽：水平夹回 8px 边距内
  setRect(wrap, { top: 120, bottom: 150, left: 300, right: 390, width: 90, height: 30 });
  setRect(btn, { top: 120, bottom: 150, left: 300, right: 390, width: 90, height: 30 });
  setRect(menu, { top: 156, bottom: 500, left: -40, right: 320, width: 360, height: 344 });
  w.eval("positionToolMenu()");
  eq(menu.style.left, Math.round(8 - 300) + "px", "左缘越界时改为贴视口 8px 的 left 偏移");
  eq(menu.style.right, "auto", "左对齐时清掉 right");

  // 按钮靠近底部：上方空间更大 → 向上翻，并把高度限制到上方空间
  setRect(wrap, { top: 700, bottom: 730, left: 300, right: 390, width: 90, height: 30 });
  setRect(btn, { top: 700, bottom: 730, left: 300, right: 390, width: 90, height: 30 });
  setRect(menu, { top: 100, bottom: 694, left: 180, right: 380, width: 200, height: 594 });
  w.eval("positionToolMenu()");
  ok(menu.classList.contains("up"), "下方不够且上方更宽裕时向上翻");
  eq(menu.style.maxHeight, "688px", "向上翻时 max-height 限制为上方可用高度 700-12");
  w.close();
}

console.log("[工具菜单] CSS 规则");
{
  ok(/\.tool-menu-search\s*\{[^}]*position:\s*sticky/.test(css), "搜索栏吸顶（sticky）");
  ok(/\.tool-menu\s*\{[^}]*max-width:\s*calc\(100vw - 16px\)/.test(css), "菜单宽度不超出视口");
  ok(/\.tool-empty\s*\{/.test(css) && /\.tool-empty\[hidden\]\s*\{\s*display:\s*none/.test(css), "空态提示样式与 hidden 规则");
  ok(/\.tool-menu\.up\s*\{/.test(css) && /\.tool-menu\.left\s*\{/.test(css), "保留 up / left 避让类");
  // 手机端 .toolbar 若带 overflow-x:auto，overflow-y 会计算为 auto，把绝对定位的工具菜单整块裁掉
  const mq = css.match(/@media \(max-width: 640px\)\s*\{([\s\S]*?)\n        \}/);
  const block = mq ? mq[1] : "";
  const tbRule = (block.match(/\.toolbar\s*\{[^}]*\}/) || [""])[0];
  ok(/flex-wrap:\s*wrap/.test(tbRule), "手机端 .toolbar 保留换行");
  ok(!/overflow-x:\s*auto/.test(tbRule) && !/overflow:\s*hidden/.test(tbRule),
    "手机端 .toolbar 不设 overflow（否则工具菜单被裁切）");
}

console.log(`\n结果: ${passed} passed, ${failed} failed`);
process.exit(failed ? 1 : 0);
