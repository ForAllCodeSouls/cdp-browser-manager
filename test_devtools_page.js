// 统一 CDP 调试工具页（devtools.html）端到端测试：在 jsdom 里运行页面脚本，
// mock fetch + WebSocket，验证画面抓屏、自研面板、CDP 命令映射、标签栏、模式开关等。
const fs = require('fs');
const path = require('path');
const { JSDOM, VirtualConsole } = require('jsdom');

let pass = 0, fail = 0;
function ok(cond, msg) { if (cond) { pass++; } else { fail++; console.log('  FAIL: ' + msg); } }
const root = __dirname;
const html = fs.readFileSync(path.join(root, 'app', 'templates', 'devtools.html'), 'utf8');
const js = html.match(/<script>([\s\S]*?)<\/script>/)[1];

const TARGETS = [
  { id: 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA', title: '百度一下', url: 'https://www.baidu.com/', type: 'page' },
  { id: 'BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB', title: '河长制搜索', url: 'https://www.baidu.com/s', type: 'page' },
];

// mock WebSocket：记录连接 URL 与发送的 CDP 命令，并对特定命令回推 result。
class MockWS {
  constructor(url) {
    this.url = url;
    this.readyState = 1;
    this.sent = [];
    MockWS.instances.push(this);
    setTimeout(() => { if (this.onopen) this.onopen(); }, 0);
  }
  send(text) {
    const req = JSON.parse(text);
    this.sent.push(req);
    // 所有命令默认回一个空 result，避免 await 挂起到超时
    setTimeout(() => {
      if (req.method === 'Runtime.evaluate' && /location\.href/.test(req.params.expression)) {
        this._result(req.id, { result: { value: TARGETS[0].url } });
      } else {
        this._result(req.id, {});
      }
    }, 0);
  }
  _result(id, result) {
    if (this.onmessage) this.onmessage({ data: JSON.stringify({ type: 'result', msg: { id, result } }) });
  }
  close() { this.readyState = 3; if (this.onclose) this.onclose(); }
}
MockWS.instances = [];

function makeEnv(opts) {
  opts = opts || {};
  const url = 'http://156.233.226.94:8001/devtools?sid=sid-full-001&tid=' + TARGETS[0].id + '&key=testkey';
  const vc = new VirtualConsole();
  const errors = [];
  vc.on('jsdomError', e => errors.push(String(e && e.message || e)));
  const dom = new JSDOM(html, {
    url, runScripts: 'outside-only', pretendToBeVisual: true, virtualConsole: vc,
  });
  const w = dom.window;

  const calls = [];
  w.fetch = async (u, o) => {
    o = o || {};
    const full = String(u);
    const clean = full.split('?')[0];
    calls.push({ url: full, clean, method: o.method || 'GET', headers: o.headers, body: o.body });
    let data;
    if (clean.endsWith('/api/list')) {
      data = { instances: { 'sid-full-001': opts.inst || {
        sid: 'sid-full-001', status: 'running', debug_port: 9223, novnc_port: 6080,
        novnc_url_proxy: 'http://156.233.226.94:8001/6080', host: 'local', browser_mode: 'full',
      } } };
    } else if (/\/targets\/[^/]+\/activate$/.test(clean)) {
      data = { ok: true };
    } else if (/\/api\/devtools\/\d+\/tabs$/.test(clean) && o.method === 'POST') {
      data = { ok: true, id: 'CCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCC' };
    } else if (/\/api\/devtools\/\d+\/tabs\/[0-9A-F]+$/.test(clean) && o.method === 'DELETE') {
      data = { ok: true };
    } else if (/\/api\/devtools\/\d+\/tabs$/.test(clean)) {
      data = { targets: TARGETS };
    } else { data = {}; }
    return { ok: true, status: 200, json: async () => data };
  };
  w.prompt = () => opts.promptUrl === undefined ? 'https://example.com' : opts.promptUrl;
  w.confirm = () => true;
  const opened = [];
  w.open = (u) => { opened.push(String(u)); return {}; };

  // WebSocket mock
  MockWS.instances = [];
  w.WebSocket = MockWS;

  // iframe.src setter 记录不导航
  const el = w.document.getElementById('stageFrame');
  let v = '';
  Object.defineProperty(el, 'src', {
    get() { return v; }, set(x) { v = String(x); w.stageSrc = v; }, configurable: true,
  });

  w.eval(js);
  return { w, dom, calls, opened, errors };
}
function sleep(ms) { return new Promise(r => setTimeout(r, ms)); }

(async () => {
  // 1. 静态结构：自研面板存在，无原生 inspector iframe
  ok(html.includes('id="stageFrame"'), '画面 iframe 存在');
  ok(!html.includes('id="devFrame"'), '不再有原生 DevTools iframe');
  ok(html.includes('data-view="console"') && html.includes('data-view="network"') && html.includes('data-view="elements"'),
    'Console/Network/Elements 三个面板存在');
  ok(html.includes('id="btnMode"'), '模式开关存在');
  ok(!/window\.open/.test(js), '不调用 window.open');
  ok(html.includes('var(--stage, 60%)'), '默认分栏网页 60% / 面板 40%');
  ok(!html.includes('/devtools/inspector.html'), '不内嵌原生 inspector.html');
  ok(js.includes('/ws/inspect/') && js.includes('domain=all'), 'CDP 走 /ws/inspect?domain=all');

  // 2. 初始化：读实例、标签、activate、抓屏 URL
  const e = makeEnv({});
  await sleep(500);
  const w = e.w;
  ok(e.calls.some(c => c.clean.endsWith('/api/list')), '读取实例列表');
  ok(e.calls.some(c => /\/targets\/[^/]+\/activate$/.test(c.clean)), '初始化 activate 目标标签');
  ok(w.stageSrc && w.stageSrc.includes('/cast?sid='), '画面走 /cast CDP 抓屏');
  ok(!w.stageSrc.includes('vnc') && !w.stageSrc.includes('6080'), '画面不出现 noVNC');
  ok(w.stageSrc.includes('key=testkey'), '抓屏 URL 带 key');
  const chips = w.document.querySelectorAll('#tabRow .chip');
  ok(chips.length === 2, '标签栏渲染两个标签');
  ok(chips[0].classList.contains('on'), '当前标签高亮');
  ok(w.document.getElementById('sidLabel').textContent.includes('完整'), '标注完整内核');

  // 3. CDP WebSocket 连接：URL 正确、domain=all、带 key
  ok(MockWS.instances.length >= 1, '建立 CDP WebSocket');
  const ws0 = MockWS.instances[MockWS.instances.length - 1];
  ok(ws0.url.includes('/ws/inspect/sid-full-001/' + TARGETS[0].id), 'WS 指向当前标签');
  ok(ws0.url.includes('domain=all'), 'WS 订阅 all 域');
  ok(ws0.url.includes('key=testkey'), 'WS 带 key 鉴权');
  ok(w.document.getElementById('state').textContent.includes('已连接'), '状态显示 CDP 已连接');

  // 4. 切换标签：activate + 重连 WS + 抓屏跟随 tid
  chips[1].dispatchEvent(new w.MouseEvent('click', { bubbles: true }));
  await sleep(500);
  ok(e.calls.some(c => c.clean.includes('/targets/' + TARGETS[1].id + '/activate')), '切换时 activate 新标签');
  ok(w.stageSrc.includes(TARGETS[1].id), '抓屏画面按 tid 切换');
  ok(MockWS.instances.some(x => x.url.includes(TARGETS[1].id)), 'CDP WS 重连到新标签');
  ok(w.document.querySelectorAll('#tabRow .chip')[1].classList.contains('on'), '新标签高亮');

  // 5. Console：执行 JS 映射 Runtime.evaluate
  const input = w.document.getElementById('consoleInput');
  input.value = '1+1';
  w.document.getElementById('btnEval').dispatchEvent(new w.MouseEvent('click', { bubbles: true }));
  await sleep(50);
  const evalCmd = MockWS.instances[MockWS.instances.length - 1].sent.find(c => c.method === 'Runtime.evaluate' && c.params.expression === '1+1');
  ok(!!evalCmd, 'Console 执行 JS 映射 Runtime.evaluate');
  ok(evalCmd && evalCmd.params.returnByValue === true, 'Runtime.evaluate 带 returnByValue');

  // 6. Console：事件日志渲染
  const ws1 = MockWS.instances[MockWS.instances.length - 1];
  ws1.onmessage({ data: JSON.stringify({ type: 'event', method: 'Runtime.consoleAPICalled', params: { type: 'error', args: [{ value: 'boom' }] } }) });
  ok(w.document.getElementById('consoleLog').textContent.includes('boom'), 'console.error 事件渲染到日志');
  ws1.onmessage({ data: JSON.stringify({ type: 'event', method: 'Runtime.exceptionThrown', params: { exceptionDetails: { text: 'Uncaught' } } }) });
  ok(w.document.getElementById('consoleLog').textContent.includes('Uncaught'), '异常事件渲染到日志');

  // 7. Network 面板切换 + 请求事件
  w.document.querySelector('[data-view="network"]').dispatchEvent(new w.MouseEvent('click', { bubbles: true }));
  ok(w.document.getElementById('viewNetwork').classList.contains('on'), '切到 Network 面板');
  ws1.onmessage({ data: JSON.stringify({ type: 'event', method: 'Network.requestWillBeSent', params: { requestId: 'r1', request: { url: 'https://x.com/a', method: 'GET' }, type: 'XHR', timestamp: 1 } }) });
  ok(w.document.getElementById('netRows').textContent.includes('x.com/a'), '请求事件渲染到网络列表');
  ws1.onmessage({ data: JSON.stringify({ type: 'event', method: 'Network.responseReceived', params: { requestId: 'r1', response: { status: 200 }, type: 'XHR' } }) });
  ok(w.document.getElementById('netRows').textContent.includes('200'), '响应状态码渲染');

  // 8. Elements 面板：DOM.getDocument + CSS
  w.document.querySelector('[data-view="elements"]').dispatchEvent(new w.MouseEvent('click', { bubbles: true }));
  await sleep(50);
  ok(w.document.getElementById('viewElements').classList.contains('on'), '切到 Elements 面板');
  ok(ws1.sent.some(c => c.method === 'DOM.getDocument'), 'Elements 映射 DOM.getDocument');

  // 9. 导航/刷新/截图命令映射
  w.document.getElementById('navUrl').value = 'example.org';
  w.document.getElementById('btnGo').dispatchEvent(new w.MouseEvent('click', { bubbles: true }));
  await sleep(20);
  ok(ws1.sent.some(c => c.method === 'Page.navigate' && c.params.url === 'https://example.org'), '导航补 https 并映射 Page.navigate');
  w.document.getElementById('btnReload').dispatchEvent(new w.MouseEvent('click', { bubbles: true }));
  await sleep(20);
  ok(ws1.sent.some(c => c.method === 'Page.reload'), '刷新映射 Page.reload');

  // 10. 有头：设备仿真开关
  ok(w.document.getElementById('btnMode').textContent.includes('设备仿真'), '有头显示设备仿真开关');
  ok(!w.document.getElementById('btnMode').textContent.includes('抓屏'), '有头不显示抓屏开关');
  w.document.getElementById('btnMode').dispatchEvent(new w.MouseEvent('click', { bubbles: true }));
  await sleep(30);
  ok(ws1.sent.some(c => c.method === 'Emulation.setDeviceMetricsOverride'), '设备仿真映射 Emulation.setDeviceMetricsOverride');
  ok(ws1.sent.some(c => c.method === 'Emulation.setTouchEmulationEnabled'), '设备仿真映射触摸仿真');

  // 11. dock / 折叠
  w.document.getElementById('btnDock').dispatchEvent(new w.MouseEvent('click', { bubbles: true }));
  ok(w.document.getElementById('split').classList.contains('col'), 'dock 切到上下排列');
  w.document.getElementById('btnFoldStage').dispatchEvent(new w.MouseEvent('click', { bubbles: true }));
  ok(w.document.getElementById('stagePane').classList.contains('hidden'), '折叠画面');
  w.document.getElementById('btnFoldStage').dispatchEvent(new w.MouseEvent('click', { bubbles: true }));
  ok(!w.document.getElementById('stagePane').classList.contains('hidden'), '再点展开画面');

  // 12. 不打开额外窗口
  ok(e.opened.length === 0, '不打开任何额外窗口');

  // 13. 无头实例：抓屏开关默认开，无头位置显示抓屏开关
  const h = makeEnv({ inst: {
    sid: 'sid-full-001', status: 'running', debug_port: 9223, novnc_port: 6080,
    novnc_url_proxy: 'http://156.233.226.94:8001/6080', host: 'local', browser_mode: 'headless',
  } });
  await sleep(400);
  ok(h.w.stageSrc && h.w.stageSrc.includes('/cast?sid='), '无头画面走 /cast 抓屏');
  ok(h.w.document.getElementById('sidLabel').textContent.includes('无头'), '标注无头内核');
  ok(h.w.document.getElementById('btnMode').textContent.includes('抓屏: 开'), '无头抓屏开关默认开');
  ok(h.w.document.getElementById('btnMode').classList.contains('on'), '无头抓屏开关高亮');

  // 14. 远端实例：API 走 /remote 前缀，WS 走 /remote 前缀
  const rem = makeEnv({ inst: {
    sid: 'sid-full-001', status: 'running', debug_port: 9223, novnc_port: 6080,
    novnc_url_proxy: 'http://156.233.226.94:8001/remote/rhost/6080', host: 'rhost', browser_mode: 'full',
  } });
  await sleep(400);
  ok(rem.calls.some(c => c.clean.includes('/api/devtools/9223/tabs') && !c.clean.includes('/remote/')), '标签 API 按端口路由（本机即可）');
  ok(rem.calls.some(c => c.clean.startsWith('/remote/rhost/api/instance/')), '远端 instance 级 API 走 /remote 前缀');
  ok(MockWS.instances.some(x => x.url.includes('/remote/rhost/ws/inspect/')), '远端 CDP WS 带 /remote 前缀');

  // 15. 无 jsdom 报错
  ok(e.errors.length === 0, '页面脚本无运行时错误：' + e.errors.join('; '));

  console.log('统一 CDP 调试工具页测试：' + pass + ' 通过, ' + fail + ' 失败');
  process.exit(fail ? 1 : 0);
})();
