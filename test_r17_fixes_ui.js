/** 第 17 轮多语言与独立页面契约回归。 */
const fs = require("fs");
const path = require("path");
const { JSDOM, VirtualConsole } = require("jsdom");
const read = (p) => fs.readFileSync(path.join(__dirname, p), "utf8");
let passed = 0, failed = 0;
function ok(cond, msg) {
  if (cond) { passed++; console.log("  ok  -", msg); }
  else { failed++; console.log("  FAIL-", msg); }
}

function makeDom(html, scripts, beforeParse) {
  return new JSDOM(html, {
    runScripts: "dangerously",
    url: "https://example.test/",
    virtualConsole: new VirtualConsole(),
    beforeParse(w) {
      w.fetch = () => Promise.resolve({ status: 200, json: () => Promise.resolve({}) });
      w.WebSocket = class { close() {} send() {} };
      if (beforeParse) beforeParse(w);
    },
  });
}

(async () => {
  // 1) 00-shared.js：keyQuery 正确插入 # 之前，verifyAndPersistKey 校验后才落盘
  {
    const dom = makeDom("<!doctype html><body></body>", [], (w) => {
      w.fetch = () => Promise.resolve({ status: 401 });
    });
    const w = dom.window;
    w.eval(read("app/static/js/00-shared.js"));
    const S = w.CDMP_SHARED;
    const tk = { v: "tok123", exp: Date.now() + 60000 };
    ok(S.keyQuery("https://example.test/p#frag", "", tk) === "https://example.test/p?ticket=tok123#frag",
      "keyQuery 把票据插到 #fragment 之前");
    ok(S.keyQuery("https://example.test/p?a=1#frag", "", tk) === "https://example.test/p?a=1&ticket=tok123#frag",
      "keyQuery 保留已有查询参数与片段");
    w.localStorage.setItem("cdpManagerApiKey", "good-key");
    const bad = await S.verifyAndPersistKey("bad-key", "cdpManagerApiKey");
    ok(bad === false && w.localStorage.getItem("cdpManagerApiKey") === "good-key",
      "verifyAndPersistKey 拒绝无效 key 不覆盖已保存密钥");
    w.fetch = () => Promise.resolve({ status: 200 });
    const good = await S.verifyAndPersistKey("fresh-key", "cdpManagerApiKey");
    ok(good === true && w.localStorage.getItem("cdpManagerApiKey") === "fresh-key",
      "verifyAndPersistKey 校验通过才持久化");
  }

  // 2) 01-i18n.js：显式属性原本缺失时切回中文不写入字符串 null；非法语言回退中文
  {
    const dom = makeDom('<!doctype html><body><span id="x" data-i18n-title="关闭">关闭</span></body>', []);
    const w = dom.window;
    w.eval(read("app/static/js/00-shared.js"));
    w.localStorage.setItem("cdpLang", "xx-invalid");
    w.eval([
      read("app/static/js/01-i18n.js"),
      read("app/static/js/01b-i18n-extra.js"),
      "window.applyLang = applyLang;",
    ].join("\n"));
    const el = w.document.getElementById("x");
    w.applyLang();
    ok(w.document.documentElement.getAttribute("lang") === "zh-CN", "非法存储语言回退中文");
    w.applyLang("en");
    ok(el.getAttribute("title") === "Close", "显式 title 切英文正常");
    w.applyLang("zh");
    ok(!el.hasAttribute("title"), "切回中文不把缺失 title 写成 'null'");
  }

  // 3) theme-init.js：忽略 sessionStorage 触发的 storage 事件
  {
    const dom = makeDom('<!doctype html><head></head><body></body>', []);
    const w = dom.window;
    w.eval(read("app/static/js/theme-init.js"));
    w.CDMP_THEME_INIT.apply("light", false);
    const ev = new w.Event("storage");
    Object.defineProperties(ev, {
      key: { value: "uiTheme" }, newValue: { value: "crimson" },
      storageArea: { value: w.sessionStorage },
    });
    w.dispatchEvent(ev);
    ok(w.CDMP_THEME_INIT.current() === "light", "忽略 sessionStorage 的主题变更事件");
    const ev2 = new w.Event("storage");
    Object.defineProperties(ev2, {
      key: { value: "uiTheme" }, newValue: { value: "crimson" },
      storageArea: { value: w.localStorage },
    });
    w.dispatchEvent(ev2);
    ok(w.CDMP_THEME_INIT.current() === "crimson", "localStorage 主题变更仍实时跟随");
  }

  // 4) 独立页面契约：URL key 不再直接写 localStorage
  for (const page of ["app/templates/cast.html", "app/templates/devtools.html"]) {
    const src = read(page);
    ok(src.includes("CDMP_SHARED.verifyAndPersistKey(apiKey, KEY_STORAGE)"),
      path.basename(page) + " URL key 先验证再持久化");
    ok(!/localStorage\.setItem\(KEY_STORAGE,\s*apiKey\)/.test(src),
      path.basename(page) + " 无无条件持久化 URL key");
  }
  ok(read("app/templates/share.html").includes('<meta name="referrer" content="no-referrer">'),
    "分享页显式 no-referrer");

  console.log(`\n${passed} passed, ${failed} failed`);
  process.exit(failed ? 1 : 0);
})();
