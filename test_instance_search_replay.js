/**
 * 新增功能回归（jsdom）：实例列表搜索筛选 + 录制回放组合键精确还原。
 *
 * 运行：node test_instance_search_replay.js
 */
const fs = require("fs");
const path = require("path");
const { JSDOM, VirtualConsole } = require("jsdom");
const { loadPanelScripts } = require("./test_support");

const html = fs.readFileSync(path.join(__dirname, "app", "templates", "index.html"), "utf8");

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
  "sid-aaaa1111xxxxxxxx": { sid: "sid-aaaa1111xxxxxxxx", status: "running", profile_mode: "persistent",
    profile_name: "shop-login", host: "local", debug_port: 9222, created_at: 300, tags: ["电商", "生产"] },
  "sid-bbbb2222xxxxxxxx": { sid: "sid-bbbb2222xxxxxxxx", status: "running", profile_mode: "ephemeral",
    host: "local", debug_port: 9223, created_at: 200, label: "测试机", note: "临时调试" },
  "sid-cccc3333xxxxxxxx": { sid: "sid-cccc3333xxxxxxxx", status: "stopped", profile_mode: "persistent",
    profile_name: "remote-prod", host: "host-b", host_name: "主机B", debug_port: 9224, created_at: 100 },
};

(async () => {
  console.log("[搜索] DOM 与常量");
  {
    const w = makeDom();
    ok(!!w.document.getElementById("instanceSearch"), "搜索框已加入侧栏 DOM");
    ok(!!w.document.getElementById("instanceSearchClear"), "清除按钮已加入");
    ok(!!w.CDMP_CONST.STORAGE.instanceSearch, "搜索关键字常量已定义");
    ok(!!w.document.getElementById("i-search") || /id="i-search"/.test(html), "搜索图标已定义");
    eq(w.__jsErrors.length, 0, "加载无 JS 异常");
    w.close();
  }

  console.log("[搜索] 关键字过滤行为");
  {
    const w = makeDom();
    w.eval("instances = " + JSON.stringify(FAKE) + "; hostFilter = 'all';");
    w.render();
    eq(w.document.querySelectorAll(".item").length, 3, "空关键字显示全部 3 个");

    w.setInstanceSearch("shop");
    eq(w.document.querySelectorAll(".item").length, 1, "按目录名 shop 命中 1 个");

    w.setInstanceSearch("主机B");
    eq(w.document.querySelectorAll(".item").length, 1, "按主机显示名命中 1 个");

    w.setInstanceSearch("电商");
    eq(w.document.querySelectorAll(".item").length, 1, "按标签命中 1 个");

    w.setInstanceSearch("临时 调试");
    eq(w.document.querySelectorAll(".item").length, 1, "空格分隔多关键字 AND 命中备注");

    w.setInstanceSearch("9224");
    eq(w.document.querySelectorAll(".item").length, 1, "按端口命中 1 个");

    w.setInstanceSearch("cccc3333");
    eq(w.document.querySelectorAll(".item").length, 1, "按 sid 片段命中 1 个");

    w.setInstanceSearch("不存在的东西");
    eq(w.document.querySelectorAll(".item").length, 0, "无命中显示 0 个");

    w.setInstanceSearch("");
    eq(w.document.querySelectorAll(".item").length, 3, "清空后恢复全部");
    eq(w.document.getElementById("instanceSearchClear").style.display, "none", "空关键字隐藏清除按钮");
    w.setInstanceSearch("shop");
    eq(w.document.getElementById("instanceSearchClear").style.display, "block", "有关键字显示清除按钮");
    eq(w.__jsErrors.length, 0, "搜索过程无 JS 异常");
    w.close();
  }

  console.log("[搜索] 与主机筛选叠加");
  {
    const w = makeDom();
    w.eval("instances = " + JSON.stringify(FAKE) + "; hostFilter = 'local';");
    w.setInstanceSearch("prod");
    eq(w.document.querySelectorAll(".item").length, 0, "主机筛选 local + prod 无交集");
    w.setInstanceSearch("");
    eq(w.document.querySelectorAll(".item").length, 2, "主机 local 有 2 个实例");
    w.close();
  }

  console.log("[回放] 修饰键位掩码 CDP 约定 Alt=1 Ctrl=2 Meta=4 Shift=8");
  {
    const w = makeDom();
    eq(w.keyModifiers({}), 0, "无修饰键 → 0");
    eq(w.keyModifiers({ ctrlKey: true }), 2, "Ctrl → 2");
    eq(w.keyModifiers({ shiftKey: true }), 8, "Shift → 8");
    eq(w.keyModifiers({ altKey: true }), 1, "Alt → 1");
    eq(w.keyModifiers({ metaKey: true }), 4, "Meta → 4");
    eq(w.keyModifiers({ ctrlKey: true, shiftKey: true, altKey: true, metaKey: true }), 15, "四键全按 → 15");
    w.close();
  }

  console.log("[回放] keyDispatchParams 带 modifiers 与 code");
  {
    const w = makeDom();
    const ctrlA = w.keyDispatchParams({ key: "a", code: "KeyA", ctrlKey: true }, true);
    eq(ctrlA.modifiers, 2, "Ctrl+A 带 modifiers=2");
    eq(ctrlA.code, "KeyA", "使用录制的 code");
    eq(ctrlA.windowsVirtualKeyCode, 65, "推导出虚拟键码 65");
    ok(ctrlA.text === undefined, "组合键不带 text（不会插入字符）");

    const shiftLetter = w.keyDispatchParams({ key: "A", code: "KeyA", shiftKey: true }, true);
    eq(shiftLetter.modifiers, 8, "Shift+A 带 modifiers=8");
    eq(shiftLetter.text, "A", "带 Shift 的可打印字符仍输入大写 A");

    const plain = w.keyDispatchParams({ key: "a", code: "KeyA" }, true);
    ok(plain.text === "a", "普通键仍输入 text");
    ok(plain.modifiers === undefined, "普通键无 modifiers");

    const up = w.keyDispatchParams({ key: "a", code: "KeyA", ctrlKey: true }, false);
    ok(up.text === undefined, "keyUp 不带 text");
    eq(up.type, "keyUp", "keyUp 类型正确");
    w.close();
  }

  console.log("[回放] unreplayableKey 收窄：组合键可回放，剪贴板/系统键跳过");
  {
    const w = makeDom();
    ok(!w.unreplayableKey({ key: "a", ctrlKey: true }, "", false), "Ctrl+A 可回放");
    ok(!w.unreplayableKey({ key: "ArrowDown", altKey: true }, "", false), "Alt+方向键可回放");
    ok(w.unreplayableKey({ key: "v", ctrlKey: true }, "", false), "Ctrl+V 剪贴板跳过");
    ok(w.unreplayableKey({ key: "c", metaKey: true }, "", false), "Cmd+C 剪贴板跳过");
    ok(w.unreplayableKey({ key: "Control" }, "", false), "修饰键本身跳过");
    ok(w.unreplayableKey({ key: "Shift" }, "", false), "Shift 键本身跳过");
    ok(w.unreplayableKey({ key: "Process" }, "", false), "IME Process 跳过");
    ok(!w.unreplayableKey({ key: "a" }, "", false), "普通键可回放");
    w.close();
  }

  console.log("[重命名] 弹窗与保存请求");
  {
    const w = makeDom();
    ok(!!w.document.getElementById("metaMask"), "重命名弹窗已加入 DOM");
    w.eval("instances = " + JSON.stringify(FAKE) + ";");
    w.openMetaEdit("sid-aaaa1111xxxxxxxx");
    eq(w.document.getElementById("metaMask").classList.contains("open"), true, "openMetaEdit 打开弹窗");
    eq(w.document.getElementById("metaName").value, "", "初始显示名为空");
    const calls = [];
    let savedName = "";
    w.fetch = async (url, opts) => {
      const body = JSON.parse((opts && opts.body) || "{}");
      calls.push({ url: String(url), method: (opts || {}).method, body: body });
      if (/\/api\/list/.test(String(url))) {
        const inst = JSON.parse(JSON.stringify(FAKE));
        if (savedName) inst["sid-aaaa1111xxxxxxxx"].name = savedName;
        return { ok: true, status: 200, json: async () => ({ instances: inst, profiles: [], host_errors: [] }) };
      }
      if (/\/meta$/.test(String(url))) savedName = body.name || "";
      return { ok: true, status: 200, json: async () => ({ ok: true, name: body.name || "", note: body.note || "" }) };
    };
    w.document.getElementById("metaName").value = "  店铺A  ";
    w.document.getElementById("metaNote").value = "主账号";
    w.saveMetaEdit();
    await new Promise(r => setTimeout(r, 60));
    const put = calls.find(c => /\/api\/instance\/sid-aaaa1111xxxxxxxx\/meta$/.test(c.url));
    ok(!!put, "PUT 到实例 meta 路由");
    eq(put && put.method, "PUT", "方法为 PUT");
    eq(put && put.body.name, "店铺A", "提交的是 trim 后的显示名");
    eq(w.eval('instances["sid-aaaa1111xxxxxxxx"].name'), "店铺A", "保存后本地实例名已更新");
    eq(w.document.getElementById("metaMask").classList.contains("open"), false, "保存后关闭弹窗");
    w.close();
  }

  console.log("\n结果: " + passed + " 通过, " + failed + " 失败");
  process.exit(failed ? 1 : 0);
})().catch(e => { console.error("FATAL", e); process.exit(1); });
