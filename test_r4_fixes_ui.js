/** 第 4 轮适配回归：标签栏可横滑、关闭按钮命中放大、指纹对比表独立横滚。 */
const fs = require("fs");
const path = require("path");
const css = fs.readFileSync(path.join(__dirname, "app", "static", "panel.css"), "utf8");
let passed = 0, failed = 0;
function ok(cond, msg) {
  if (cond) { passed++; console.log("  ok  -", msg); }
  else { failed++; console.log("  FAIL-", msg); }
}
ok(/\.castbar \.tabrow\s*\{[^}]*overflow-x:\s*auto/.test(css), "标签栏溢出可横滑找回");
ok(/\.chip-x\s*\{[^}]*width:\s*22px;[^}]*height:\s*22px/.test(css), "标签关闭按钮命中区扩大到 22px");
ok(/\.fp-result\s*\{[^}]*overflow-x:\s*auto/.test(css), "指纹对比表在自身容器内横向滚动");
ok(/\.monitor-grid\s*\{\s*display:\s*flex;\s*flex-direction:\s*column/.test(css), "640px 断点保持单列布局");
console.log(`\n结果: ${passed} passed, ${failed} failed`);
process.exit(failed ? 1 : 0);
