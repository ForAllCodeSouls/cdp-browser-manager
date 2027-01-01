/** 第 18 轮可访问性与键盘交互回归。 */
const fs = require("fs");
const path = require("path");
const { JSDOM, VirtualConsole } = require("jsdom");
const read = (p) => fs.readFileSync(path.join(__dirname, p), "utf8");
let passed = 0, failed = 0;
function ok(cond, msg) {
  if (cond) { passed++; console.log("  ok  -", msg); }
  else { failed++; console.log("  FAIL-", msg); }
}

(async () => {
  const dom = new JSDOM("<!doctype html><html><body><button id='trigger'>打开</button></body></html>", {
    runScripts: "dangerously", url: "https://example.test/", virtualConsole: new VirtualConsole(),
    beforeParse(w) {
      w.fetch = () => new Promise(() => {});
      w.WebSocket = class { close() {} send() {} };
    },
  });
  const w = dom.window;
  w.eval(read("app/static/js/00-shared.js"));
  const S = w.CDMP_SHARED;
  const trigger = w.document.getElementById("trigger");
  trigger.focus();

  const p1 = S.ask({ title: "第一层" });
  const dlg1 = w.document.querySelector(".cdmp-dlg-mask");
  ok(dlg1 && dlg1.getAttribute("aria-modal") === "true", "共享弹窗声明 aria-modal");
  const labelId = dlg1.getAttribute("aria-labelledby");
  ok(labelId && w.document.getElementById(labelId) &&
     w.document.getElementById(labelId).textContent === "第一层",
    "共享弹窗标题通过 aria-labelledby 关联");

  const p2 = S.ask({ title: "第二层" });
  ok(w.document.querySelectorAll(".cdmp-dlg-mask").length === 2, "支持叠开两层共享弹窗");

  const ev = (key, opts) => new w.KeyboardEvent("keydown", Object.assign({ key, bubbles: true, cancelable: true }, opts || {}));
  w.document.dispatchEvent(ev("Escape"));
  const r2 = await p2;
  const r1 = await Promise.race([p1, new Promise(res => setTimeout(() => res("still-open"), 10))]);
  ok(r2 === false && r1 === "still-open", "Esc 只关闭栈顶弹窗，不影响下层");
  ok(w.document.querySelectorAll(".cdmp-dlg-mask").length === 1, "下层弹窗仍显示");

  // IME 组字期间 Enter 不得确认
  w.document.dispatchEvent(ev("Enter", { isComposing: true, keyCode: 229 }));
  const rIme = await Promise.race([p1, new Promise(res => setTimeout(() => res("still-open"), 10))]);
  ok(rIme === "still-open", "输入法组字期 Enter 不误确认");

  // 正常 Enter 确认并还原焦点
  w.document.dispatchEvent(ev("Enter"));
  const r1Final = await p1;
  ok(r1Final === true, "非组字期 Enter 正常确认");
  ok(w.document.activeElement === trigger, "弹窗关闭后焦点还原到打开前元素");

  // Tab 焦点循环在列表内
  const p3 = S.ask({ title: "Tab 测试" });
  const buttons = Array.from(w.document.querySelectorAll(".cdmp-dlg-mask button"));
  ok(buttons.length === 2, "确认弹窗含取消/确定两个按钮");
  buttons[1].focus();
  w.document.dispatchEvent(ev("Tab", { shiftKey: true }));
  ok(w.document.activeElement === buttons[0], "Shift+Tab 在弹窗内循环");
  w.document.dispatchEvent(ev("Escape"));
  await p3;

  // 源码守卫：下层键盘监听让位于共享弹窗
  const inst = read("app/static/js/03-instances.js");
  const sniff = read("app/static/js/07-sniff.js");
  ok(inst.includes('document.querySelector(".cdmp-dlg-mask")'), "03-instances Esc 让位共享弹窗");
  ok(inst.includes("e.isComposing"), "03-instances Enter 跳过组字");
  ok(sniff.includes('document.querySelector(".cdmp-dlg-mask")'), "07-sniff Esc 让位共享弹窗");

  console.log(`\n${passed} passed, ${failed} failed`);
  process.exit(failed ? 1 : 0);
})();
