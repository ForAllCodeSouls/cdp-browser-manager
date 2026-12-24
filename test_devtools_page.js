// 同屏开发者工具页（devtools.html）端到端测试：在 jsdom 里真实运行页面脚本，
// 验证画面+DevTools 并排、标签栏联动、dock/折叠、URL 构造、鉴权与远端路径。
const fs = require('fs');
const path = require('path');
const { JSDOM, VirtualConsole } = require('jsdom');

let pass = 0, fail = 0;
function ok(cond, msg) { if (cond) { pass++; } else { fail++; console.log('  FAIL: ' + msg); } }
const root = __dirname;
const html = fs.readFileSync(path.join(root, 'app', 'templates', 'devtools.html'), 'utf8');
const js = html.match(/<script>([\s\S]*?)<\/script>/)[1];
// 审计第七节：≤640px 单列布局的静态守门（大屏规则保持原样）。
ok(/@media\s*\(max-width:\s*640px\)/.test(html), 'devtools 页有 640px 响应式断点');
ok(/#split\s*\{\s*flex-direction:\s*column/.test(html), '手机宽度画面与 DevTools 上下排列');
ok(/header\s*\{\s*flex-wrap:\s*wrap/.test(html), '手机宽度顶栏可换行');
ok(/header\s*\.tabrow\s*\{\s*max-width:\s*100%/.test(html), '手机宽度标签栏不截断');
ok(/#splitter\s*\{\s*display:\s*none/.test(html), '手机宽度隐藏手动拖动条');
// M-62：模板通过 <script src> 引入共享安全原语；jsdom 不自动加载外部脚本，这里显式注入。
const sharedJs = fs.readFileSync(path.join(root, 'app', 'static', 'js', '00-shared.js'), 'utf8');

const TARGETS = [
  { id: 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA', title: '百度一下', url: 'https://www.baidu.com/', type: 'page' },
  { id: 'BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB', title: '河长制搜索', url: 'https://www.baidu.com/s', type: 'page' },
];

function makeEnv(opts) {
  opts = opts || {};
  // 本机：06-boot.js 传 ticket，长期 key 只留在 localStorage，不进 URL。
  // 远端（remoteKeyOnly）：只传 key，且 manager 换票失败 → 必须保留 key 回退。
  const auth = opts.remoteKeyOnly ? '&key=remotekey' : '&ticket=testticket';
  const url = 'http://156.233.226.94:8001/devtools?sid=sid-full-001&tid=' + TARGETS[0].id + auth;
  const vc = new VirtualConsole();
  const errors = [];
  vc.on('jsdomError', e => errors.push(String(e && e.message || e)));
  const dom = new JSDOM(html, {
    url, runScripts: 'outside-only', pretendToBeVisual: true, virtualConsole: vc,
  });
  const w = dom.window;
  if (!opts.remoteKeyOnly) w.localStorage.setItem('cdpManagerApiKey', 'testkey');

  // 结构断言依赖的 DOM（jsdom 解析 html 已带，确认关键节点存在）
  const calls = [];
  w.fetch = async (u, o) => {
    o = o || {};
    const full = String(u);
    const clean = full.split('?')[0];
    calls.push({ url: full, clean: clean, method: o.method || 'GET', headers: o.headers, body: o.body, signal: o.signal });
    let data;
    if (clean.endsWith('/api/ticket')) {
      if (opts.remoteKeyOnly) return { ok: false, status: 401, json: async () => ({ detail: 'no ticket' }) };
      data = { ticket: 'testticket', ttl: 60 };
    } else if (clean.endsWith('/api/list')) {
      data = { instances: { 'sid-full-001': opts.inst || {
        sid: 'sid-full-001', status: 'running', debug_port: 9223, novnc_port: 6080,
        novnc_url_proxy: 'http://156.233.226.94:8001/6080', host: 'local', browser_mode: 'full',
      } } };
    } else if (/\/targets\/[^/]+\/activate$/.test(clean)) {
      data = { ok: true };
    } else if (/\/api\/devtools\/\d+\/tabs$/.test(clean) && (o.method || 'GET') === 'POST') {
      data = { ok: true, id: 'CCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCC' };
    } else if (/\/api\/devtools\/\d+\/tabs\/[0-9A-F]+$/.test(clean) && o.method === 'DELETE') {
      data = { ok: true };
    } else if (/\/api\/devtools\/\d+\/tabs$/.test(clean)) {
      data = { targets: TARGETS };
    } else {
      data = {};
    }
    return { ok: true, status: 200, json: async () => data };
  };
  w.prompt = () => opts.promptUrl === undefined ? 'https://example.com' : opts.promptUrl;
  w.confirm = () => true;
  const opened = [];
  w.open = (u) => { opened.push(String(u)); return {}; };
  // iframe.src 赋值在 jsdom 会触发导航警告；用 setter 记录而不真导航
  [['stageFrame', 'stageSrc'], ['devFrame', 'devSrc']].forEach(([id, prop]) => {
    const el = w.document.getElementById(id);
    let v = '';
    Object.defineProperty(el, 'src', {
      get() { return v; },
      set(x) { v = String(x); w[prop] = v; },
      configurable: true,
    });
  });
  w.eval(sharedJs);
  w.eval(js);
  return { w, dom, calls, opened, errors };
}

(async () => {
  // 1. 静态结构：iframe 双栏 + sandbox 不给 top-navigation
  ok(html.includes('id="stageFrame"'), '画面 iframe 存在');
  ok(html.includes('id="devFrame"'), 'DevTools iframe 存在');
  const frameSeg = html.split('id="devFrame"')[1].split('>')[0];
  ok(frameSeg.includes('sandbox='), 'DevTools iframe 有 sandbox');
  ok(!frameSeg.includes('allow-top-navigation'), '拒绝顶层导航防跳出');
  ok(frameSeg.includes('allow-same-origin'), '保留同源');
  ok(frameSeg.includes('allow-clipboard-write'), '保留复制能力');
  ok(!frameSeg.includes('allow-popups'), '拒绝弹窗，避免多开一个窗口');
  ok(html.includes('id="tabRow"'), '标签栏存在');
  ok(html.includes('id="btnDock"') && html.includes('id="btnFoldStage"') && html.includes('id="btnFoldDev"'),
    'dock 与折叠按钮存在');
  ok(!html.includes('id="btnStandalone"'), '移除独立窗口按钮，避免多开一个窗口');
  ok(!/window\.open/.test(js), '同屏页脚本不调用 window.open');
  ok(html.includes('var(--stage, 60%)'), '默认分栏网页 60% / DevTools 40%');
  ok(html.includes('max-width: 62vw'), '标签栏放宽，避免挤成一坨');
  ok(html.includes('max-width: 130px'), '标签 chip 收窄，长标题省略号');

  // 2. 初始化：读实例、列标签、activate、两侧 URL 就位
  const e = makeEnv({});
  await new Promise(r => setTimeout(r, 500));
  const w = e.w;
  ok(e.calls.some(c => c.clean.endsWith('/api/list')), '读取实例列表');
  ok(e.calls.some(c => /\/targets\/[^/]+\/activate$/.test(c.clean)), '初始化 activate 目标标签');
  ok(e.calls.some(c => c.clean.endsWith('/api/ticket') && c.method === 'POST'), '进页先 POST /api/ticket 换票');
  ok(e.calls.some(c => c.clean.endsWith('/api/list') && c.url.includes('ticket=testticket')), '实例列表 API 用 ticket');
  ok(e.calls.every(c => !c.url.includes('key=testkey')), '所有请求 URL 不含长期 key');
  const devSrc0 = w.document.getElementById('devFrame').getAttribute('src') || '';
  ok(devSrc0.includes('/devtools/inspector.html?cdmp_bare=1&cdmp_lang=zh&ws='), 'DevTools 用 inspector.html?cdmp_bare=1&cdmp_lang=zh&ws=');
  ok(devSrc0.includes(encodeURIComponent('156.233.226.94:8001/9223/devtools/page/' + TARGETS[0].id + '?ticket=testticket')), 'DevTools ws 指向当前标签并带 ticket');
  ok(devSrc0.includes('ws=' + encodeURIComponent('156.233.226.94:8001/9223/devtools/page/' + TARGETS[0].id + '?ticket=testticket')),
    'ws 参数只给 host:port/path + ticket，无协议前缀');
  ok(!decodeURIComponent(devSrc0).includes('testkey'), 'DevTools ws 不泄漏长期 key');
  ok(w.stageSrc && w.stageSrc.includes('/cast?sid='), '有头画面也走 /cast CDP 抓屏（非 VNC）');
  ok(!w.stageSrc.includes('vnc') && !w.stageSrc.includes('6080'), '有头画面不出现 noVNC 整窗');
  ok(w.stageSrc.includes('ticket=testticket') && !w.stageSrc.includes('testkey'), '抓屏 URL 带 ticket 而非长期 key');
  const chips = w.document.querySelectorAll('#tabRow .chip');
  ok(chips.length === 2, '标签栏渲染两个标签');
  ok(chips[0].classList.contains('on'), '当前标签高亮');
  ok(w.document.getElementById('sidLabel').textContent.includes('完整'), '标注完整内核');

  // 3. 切换标签：activate 新目标 + 两侧 URL 都更新
  chips[1].dispatchEvent(new w.MouseEvent('click', { bubbles: true }));
  await new Promise(r => setTimeout(r, 500));
  ok(e.calls.some(c => c.clean.includes('/targets/' + TARGETS[1].id + '/activate')), '切换时 activate 新标签');
  ok((w.document.getElementById('devFrame').getAttribute('src') || '').includes(TARGETS[1].id), 'DevTools 指向新标签');
  ok(w.stageSrc.includes(TARGETS[1].id), '抓屏画面按 tid 切换到新标签');
  ok(w.document.querySelectorAll('#tabRow .chip')[1].classList.contains('on'), '新标签高亮');

  // 4. dock 方向 / 折叠
  w.document.getElementById('btnDock').dispatchEvent(new w.MouseEvent('click', { bubbles: true }));
  ok(w.document.getElementById('split').classList.contains('col'), 'dock 切到上下排列');
  w.document.getElementById('btnFoldStage').dispatchEvent(new w.MouseEvent('click', { bubbles: true }));
  ok(w.document.getElementById('stagePane').classList.contains('hidden'), '折叠画面');
  w.document.getElementById('btnFoldStage').dispatchEvent(new w.MouseEvent('click', { bubbles: true }));
  ok(!w.document.getElementById('stagePane').classList.contains('hidden'), '再点展开画面');

  // 5. 不再有独立窗口入口（点击后不会多开窗口）
  ok(e.opened.length === 0, '同屏页不打开任何额外窗口');

  // 5b. 语言热切换：下拉切换只改右侧 DevTools src（带 cdmp_lang），左侧画面不动、不新窗口
  ok(html.includes('id="langSelect"'), '顶栏存在语言下拉');
  const langSel = w.document.getElementById('langSelect');
  ok(langSel && langSel.value === 'zh', '语言下拉默认中文');
  const stageBefore = w.stageSrc;
  langSel.value = 'en';
  langSel.dispatchEvent(new w.Event('change', { bubbles: true }));
  await new Promise(r => setTimeout(r, 0));  // change 处理改为 async（续期后再重载）
  const devSrcEn = w.document.getElementById('devFrame').getAttribute('src') || '';
  ok(devSrcEn.includes('ticket=testticket') || decodeURIComponent(devSrcEn).includes('ticket=testticket'),
    '语言切换重载右侧 iframe 时仍带有效票据');
  ok(devSrcEn.includes('cdmp_lang=en'), '切英文：右侧 DevTools URL 带 cdmp_lang=en');
  ok(langSel.value === 'en', '下拉值同步为英文');
  ok(w.stageSrc === stageBefore, '切语言时左侧抓屏画面 src 不变（不中断）');
  ok(e.opened.length === 0, '切语言不新开窗口');
  langSel.value = 'ja';
  langSel.dispatchEvent(new w.Event('change', { bubbles: true }));
  await new Promise(r => setTimeout(r, 0));
  ok((w.document.getElementById('devFrame').getAttribute('src') || '').includes('cdmp_lang=ja'),
    '再切日文：右侧 DevTools URL 带 cdmp_lang=ja');
  // 后端注入：cdmp_lang 覆盖 navigator.language（幂等，所有 inspector.html 注入）
  ok(/cdmp_lang/.test(js), '前端 devUrl 传 cdmp_lang 参数');
  // M-63：语言存储键收敛到共享常量，值仍是 cdpLang（老用户偏好不丢）。
  ok(html.includes('LANG_STORAGE = CDMP_CONST.STORAGE.lang'), '语言偏好与主应用 cdpLang 同源（键名走共享常量）');
  ok(/lang:\s*"cdpLang"/.test(sharedJs), '共享常量里 lang 的值仍是 cdpLang');
  ok(!/location\.reload|window\.location\s*=/.test(js), '切语言不整页刷新（只改 iframe src）');

  // 6. 新建标签：统一风格输入弹窗（不再调用原生 prompt）
  const before = e.calls.filter(c => c.method === 'POST' && /\/api\/devtools\/\d+\/tabs$/.test(c.clean)).length;
  w.document.getElementById('btnNew').dispatchEvent(new w.MouseEvent('click', { bubbles: true }));
  await new Promise(r => setTimeout(r, 30));
  const dlg = w.document.querySelector('.cdmp-dlg-mask');
  ok(!!dlg && !!dlg.querySelector('input'), '新建标签弹出统一风格输入框');
  ok(!/window\.prompt/.test(js) && !/window\.confirm/.test(js), '同屏页不再使用原生 prompt / confirm');
  if (dlg) {
    dlg.querySelector('input').value = 'https://example.com';
    dlg.querySelector('.cdmp-dlg-ops button.ok').click();
  }
  await new Promise(r => setTimeout(r, 500));
  const after = e.calls.filter(c => c.method === 'POST' && /\/api\/devtools\/\d+\/tabs$/.test(c.clean)).length;
  ok(after === before + 1, '新建标签 POST 调用');
  ok(e.calls.some(c => c.method === 'POST' && (c.body || '').includes('https://example.com')), '新建带输入的网址');

  // 7. 无头实例：画面走 /cast 而非 noVNC
  const h = makeEnv({ inst: {
    sid: 'sid-full-001', status: 'running', debug_port: 9223, novnc_port: 6080,
    novnc_url_proxy: 'http://156.233.226.94:8001/6080', host: 'local', browser_mode: 'headless',
  } });
  await new Promise(r => setTimeout(r, 500));
  ok(h.w.stageSrc && h.w.stageSrc.includes('/cast?sid='), '无头画面走 /cast 抓屏');
  ok(!h.w.stageSrc.includes('vnc_lite.html'), '无头不显示 noVNC');
  ok(h.w.document.getElementById('sidLabel').textContent.includes('无头'), '标注无头内核');

  // 8. 远端实例：API 加 /remote 前缀，DevTools URL 带远端前缀
  const rem = makeEnv({ inst: {
    sid: 'sid-full-001', status: 'running', debug_port: 9223, novnc_port: 6080,
    novnc_url_proxy: 'http://156.233.226.94:8001/remote/rhost/6080', host: 'rhost', browser_mode: 'full',
  } });
  await new Promise(r => setTimeout(r, 500));
  ok(rem.calls.some(c => c.clean === '/remote/rhost/api/devtools/9223/tabs'), '远端标签 API 走 /remote/<host> 前缀（M-07）');
  ok(!rem.calls.some(c => c.clean.startsWith('/api/devtools/')), '远端环境不再直连本机标签 API');
  ok(rem.calls.some(c => c.clean.startsWith('/remote/rhost/api/instance/')), '远端 instance 级 API 走 /remote 前缀');
  ok((rem.w.document.getElementById('devFrame').getAttribute('src') || '').includes('/remote/rhost/9223/devtools/inspector.html'), '远端 DevTools URL 带前缀');
  ok(e.calls.some(c => c.clean.startsWith('/api/devtools/') && !c.clean.includes('/remote/')), '本机标签 API 不加 /remote 前缀');

  // 8b. 远端跨源：URL 只带 key、manager 换票失败时保留 key 回退（不破坏远端 DevTools）
  const rk = makeEnv({ remoteKeyOnly: true, inst: {
    sid: 'sid-full-001', status: 'running', debug_port: 9223, novnc_port: 6080,
    novnc_url_proxy: 'http://156.233.226.94:8001/remote/rhost/6080', host: 'rhost', browser_mode: 'full',
  } });
  await new Promise(r => setTimeout(r, 500));
  const rkSrc = rk.w.document.getElementById('devFrame').getAttribute('src') || '';
  ok(rk.calls.some(c => c.clean.endsWith('/api/ticket')), '远端场景仍尝试换票');
  ok(decodeURIComponent(rkSrc).includes('?key=remotekey'), '换票失败后远端 DevTools ws 回退 key');
  ok(rk.w.stageSrc && rk.w.stageSrc.includes('key=remotekey'), '换票失败后远端画面 URL 回退 key');

  // 8c. M-53：连续切标签时旧 activate 请求被取消，最终只保留最新标签
  const race = makeEnv();
  await new Promise(r => setTimeout(r, 300));  // 等首屏 init 完成
  const raceChips = race.w.document.querySelectorAll('#tabRow .chip');
  ok(raceChips.length >= 2, '标签栏渲染出两个可切换标签');
  raceChips[1].dispatchEvent(new race.w.MouseEvent('click', { bubbles: true }));
  await new Promise(r => setTimeout(r, 30));   // 让第一次 activate 请求发出
  raceChips[0].dispatchEvent(new race.w.MouseEvent('click', { bubbles: true }));
  await new Promise(r => setTimeout(r, 450));
  const acts = race.calls.filter(c => c.clean.endsWith('/activate'));
  const finalSrc = race.w.document.getElementById('devFrame').getAttribute('src') || '';
  ok(acts.length >= 2, '两次切换各发出 activate 请求');
  ok(acts.every(c => !!c.signal), 'activate 请求均携带 AbortSignal（可被取消）');
  ok(finalSrc.includes(TARGETS[0].id) && !finalSrc.includes(TARGETS[1].id),
    '旧切换被取消，最终 DevTools 只指向最新标签');

  // 9. 无 jsdom 报错
  ok(e.errors.length === 0, '页面脚本无运行时错误：' + e.errors.join('; '));

  console.log('同屏开发者工具页测试：' + pass + ' 通过, ' + fail + ' 失败');
  process.exit(fail ? 1 : 0);
})();
