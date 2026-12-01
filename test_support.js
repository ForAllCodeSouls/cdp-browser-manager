// 测试辅助：把物理拆分后的模块拼成「逻辑源码视图」供源码断言使用。
// 后端：main.py + 各 *_core.py；前端：index.html + app/static/js/*.js。
const fs = require("fs");
const path = require("path");

function readMainSource() {
  const parts = [fs.readFileSync(path.join(__dirname, "app", "main.py"), "utf8")];
  for (const name of ["devtools_core.py", "store_core.py", "scripts_core.py",
                      "schedules_core.py", "hosts_core.py", "share_core.py"]) {
    const p = path.join(__dirname, "app", name);
    if (fs.existsSync(p)) parts.push(fs.readFileSync(p, "utf8"));
  }
  return parts.join("\n");
}

function panelJsFiles() {
  const dir = path.join(__dirname, "app", "static", "js");
  if (!fs.existsSync(dir)) return [];
  return fs.readdirSync(dir).filter(f => f.endsWith(".js")).sort();
}

function readPanelJs() {
  const dir = path.join(__dirname, "app", "static", "js");
  return panelJsFiles().map(f => fs.readFileSync(path.join(dir, f), "utf8")).join("\n");
}

function readIndexSource() {
  const parts = [fs.readFileSync(path.join(__dirname, "app", "templates", "index.html"), "utf8")];
  const css = path.join(__dirname, "app", "static", "panel.css");
  if (fs.existsSync(css)) parts.push(fs.readFileSync(css, "utf8"));
  return parts.concat(panelJsFiles().map(f =>
    fs.readFileSync(path.join(__dirname, "app", "static", "js", f), "utf8"))).join("\n");
}

// jsdom 用：JSDOM 不会自动加载外部 <script src>，测试里把拼接后的脚本作为
// 经典 <script> 元素插入执行。不能用 w.eval：eval 里的 let/const 存活在一次
// 独立的词法环境里，eval 结束即消失（只剩闭包引用），后续测试的 eval 写
// `monitorSids = []` 会创建不相干的全局属性；经典 script 的顶层 let/const
// 进入页面全局词法环境，行为与真实浏览器完全一致。
function loadPanelScripts(w) {
  const s = w.document.createElement("script");
  s.textContent = readPanelJs();
  w.document.body.appendChild(s);
}

module.exports = { readMainSource, readIndexSource, readPanelJs, loadPanelScripts };
