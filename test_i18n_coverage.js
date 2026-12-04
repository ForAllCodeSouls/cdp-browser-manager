/**
 * M-08 i18n 覆盖率与防误翻自检（node test_i18n_coverage.js）。
 * 覆盖：
 *   1. 字典 key 去重（原文当 key 策略，跨两个字典文件不得重复）
 *   2. 静态中文 UI 串命中数 >= 200（顶栏/侧栏/弹窗/动态文案）
 *   3. data-i18n-raw 容器内的运行时数据不被翻译
 *   4. localStorage 语言键与 DevTools zh→zh-Hans 映射未变
 */
const fs = require("fs");
const path = require("path");
const { JSDOM, VirtualConsole } = require("jsdom");
const { loadPanelScripts } = require("./test_support");

let pass = 0, fail = 0;
function ok(cond, msg) { if (cond) { pass++; console.log("  ok  -", msg); } else { fail++; console.log("  FAIL-", msg); } }

const dict1 = fs.readFileSync(path.join(__dirname, "app/static/js/01-i18n.js"), "utf8");
const dict2 = fs.readFileSync(path.join(__dirname, "app/static/js/01b-i18n-extra.js"), "utf8");
const keys = [dict1, dict2].flatMap(s => Array.from(s.matchAll(/^\s*"([^"]+)":\s*\{/gm), m => m[1]));
const keySet = new Set(keys);
const dups = keys.filter((k, i) => keys.indexOf(k) !== i);

ok(keySet.size >= 200, `字典 key 去重后 ${keySet.size} 条（要求 >=200）`);
ok(dups.length === 0, "两个字典文件无重复 key：" + (dups.join(",") || "无"));

// 静态中文串提取：HTML 文本节点 + JS 字面量（与审计口径一致）。
const html = fs.readFileSync(path.join(__dirname, "app/templates/index.html"), "utf8");
const body = html.split("<body")[1] || html;
const staticStrings = new Set();
for (const seg of body.split(/<[^>]+>/)) {
    for (const line of seg.split(/\r?\n/)) {
        const t = line.trim();
        if (/[\u4e00-\u9fff]/.test(t) && t.length >= 2 && t.length < 80 &&
            !/^[{//<+]/.test(t)) staticStrings.add(t);
    }
}
for (const name of fs.readdirSync(path.join(__dirname, "app/static/js")).filter(x => x.endsWith(".js"))) {
    const s = fs.readFileSync(path.join(__dirname, "app/static/js", name), "utf8");
    for (const m of s.matchAll(/(["'])([^"'\n]*[\u4e00-\u9fff][^"'\n]*)\1/g)) {
        const t = m[2].trim();
        if (t.length >= 2 && t.length < 80 && !/[<>]/.test(t) && !/\+/.test(t) && !/^[\/#]/.test(t)) {
            staticStrings.add(t);
        }
    }
}
let covered = 0;
for (const s of staticStrings) if (keySet.has(s)) covered++;
ok(covered >= 200, `静态中文串命中 ${covered}/${staticStrings.size}（要求 >=200）`);

// 第 5 批验收补漏：179 条静态文本节点里确认的 5 条真实缺口必须进字典。
const GAP_KEYS = ["1 小时", "6 小时", "24 小时", "7 天", "未开启"];
for (const k of GAP_KEYS) ok(keySet.has(k), `补漏词条已入字典：${k}`);

// 运行时数据防误翻：data-i18n-raw 内的文本保持原文，普通节点正常翻译。
{
    const vc = new VirtualConsole(); vc.on("jsdomError", () => {});
    const dom = new JSDOM(html, {
        runScripts: "dangerously", url: "https://example.test/", virtualConsole: vc,
        beforeParse(w) {
            w.fetch = async () => ({ ok: true, json: async () => ({}) });
            w.WebSocket = class { constructor() {} close() {} send() {} };
        }
    });
    const w = dom.window;
    loadPanelScripts(w);
    w.document.body.insertAdjacentHTML("beforeend",
        '<div id="rawProbe" data-i18n-raw>工具</div><div id="normalProbe">工具</div>');
    w.applyLang("ja");
    ok(w.document.getElementById("rawProbe").textContent === "工具", "data-i18n-raw 数据不被翻译");
    ok(w.document.getElementById("normalProbe").textContent === "ツール", "静态文案日语生效");
    // 第 5 批补漏落地校验：分享区 4 个有效期选项 + 脚本注入状态占位文案。
    const ttl = () => Array.from(w.document.querySelectorAll("#shareTtl option"))
        .map(o => o.textContent.trim()).join("|");
    const watch = () => w.document.getElementById("watchState").textContent.trim();
    ok(ttl() === "1 時間|6 時間|24 時間|7 日", "分享有效期 4 个选项标签日语生效：" + ttl());
    ok(watch() === "オフ", "「未开启」状态占位日语生效：" + watch());
    w.applyLang("en");
    ok(ttl() === "1 hour|6 hours|24 hours|7 days", "分享有效期 4 个选项标签英文生效：" + ttl());
    ok(watch() === "Off", "「未开启」状态占位英文生效：" + watch());
    w.applyLang("ja");
    ok(w.localStorage.getItem("cdpLang") === "ja", "localStorage 语言键仍为 cdpLang");
    ok(w.document.documentElement.getAttribute("lang") === "ja", "html lang 同步");
    w.close();
}
// R3-06：动态下拉里的用户数据不翻译，容器内显式标记的静态项仍翻译。
{
    for (const id of ["hostFilter", "createHost", "reuseName"]) {
        ok(new RegExp('id="' + id + '"[^>]*data-i18n-raw').test(html),
            `#${id} 已标记 data-i18n-raw`);
    }
    const vc = new VirtualConsole(); vc.on("jsdomError", () => {});
    const dom = new JSDOM(html, {
        runScripts: "dangerously", url: "https://example.test/", virtualConsole: vc,
        beforeParse(w) {
            w.fetch = async () => ({ ok: true, json: async () => ({}) });
            w.WebSocket = class { constructor() {} close() {} send() {} };
        }
    });
    const w = dom.window;
    loadPanelScripts(w);
    w.eval('hosts = [{id:"local",name:"本机"},{id:"r1",name:"工具"}];'
        + ' fillHostSelect(); renderHostFilter([{host:"local"},{host:"r1"}]);');
    w.applyLang("en");
    const createOpts = Array.from(w.document.querySelectorAll("#createHost option"))
        .map(o => o.textContent.trim());
    ok(createOpts[0] === "Local" && createOpts[1] === "工具",
        "创建主机下拉：本机项译英文，远端主机名保持原文：" + createOpts.join("|"));
    const btns = Array.from(w.document.querySelectorAll("#hostFilter button"));
    ok(btns[0].textContent.trim().indexOf("All") === 0, "主机筛选静态项「全部」译英文");
    ok(btns[1].textContent.trim().indexOf("Local") === 0, "主机筛选静态项「本机」译英文");
    ok(btns[2].textContent.trim().indexOf("工具") === 0, "主机筛选远端主机名不被翻译");
    ok(btns[0].getAttribute("title") === "Show instances on all hosts", "静态项 title 也按显式 key 翻译");
    ok(btns[2].getAttribute("title") === "只看工具的实例", "用户数据的 title 保持原文");
    w.document.getElementById("reuseName").innerHTML =
        '<option value="" data-i18n="（无可用目录）">（无可用目录）</option>'
        + '<option value="x">关闭</option>';
    w.applyLang("en");
    const reuseOpts = Array.from(w.document.querySelectorAll("#reuseName option"))
        .map(o => o.textContent.trim());
    ok(reuseOpts[0] === "(no available profile)" && reuseOpts[1] === "关闭",
        "复用目录下拉：静态 fallback 译英文，用户目录名保持原文：" + reuseOpts.join("|"));
    w.close();
}
const backendSrc = fs.readFileSync(path.join(__dirname, "app/devtools_core.py"), "utf8");
ok(backendSrc.includes("'zh-Hans'") || backendSrc.includes('"zh-Hans"'), "DevTools zh→zh-Hans 映射保持不变");

console.log(`\n${pass} passed, ${fail} failed`);
process.exit(fail ? 1 : 0);
