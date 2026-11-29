// DevTools 断线自动重连测试：在 jsdom 里真实运行 devtools.html 的脚本，
// 验证右侧 iframe 的 WS 状态上报后，回前台遇到断线会自动重载 iframe 重新建连。
const fs = require('fs');
const path = require('path');
const { JSDOM, VirtualConsole } = require('jsdom');

let pass = 0, fail = 0;
function ok(cond, msg) { if (cond) { pass++; } else { fail++; console.log('  FAIL: ' + msg); } }
const root = __dirname;
const html = fs.readFileSync(path.join(root, 'app', 'templates', 'devtools.html'), 'utf8');
const js = html.match(/<script>([\s\S]*?)<\/script>/)[1];

const TID = 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA';
const INST = {
  sid: 'sid-reconn', status: 'running', debug_port: 9223, novnc_port: 6080,
  host: 'local', browser_mode: 'full',
};
const TARGETS = [
  { id: TID, title: '测试页', url: 'https://example.com/', type: 'page' },
  { id: 'BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB', title: '其他页', url: 'https://b.com/', type: 'page' },
];

function makeEnv() {
  const url = 'http://host:8001/devtools?sid=sid-reconn&tid=' + TID + '&key=k';
  const vc = new VirtualConsole();
  const errors = [];
  vc.on('jsdomError', e => errors.push(String(e && e.message || e)));
  const dom = new JSDOM(html, {
    url, runScripts: 'outside-only', pretendToBeVisual: true, virtualConsole: vc,
  });
  const w = dom.window;
  w.fetch = async (u, o) => {
    o = o || {};
    const full = String(u);
    const clean = full.split('?')[0];
    if (clean.endsWith('/api/list')) {
      return { ok: true, status: 200, json: async () => ({ instances: { 'sid-reconn': INST } }) };
    }
    if (clean.includes('/api/devtools/9223/tabs')) {
      return { ok: true, status: 200, json: async () => ({ targets: TARGETS }) };
    }
    if (clean.includes('/targets/') && clean.includes('/activate')) {
      return { ok: true, status: 200, json: async () => ({ ok: true }) };
    }
    return { ok: true, status: 200, json: async () => ({}) };
  };
  w.HTMLIFrameElement.prototype.reload = function () {};
  // 用 outside-only 执行页面脚本
  w.eval(js);
  return { w, dom, errors };
}

function wait(ms) { return new Promise(r => setTimeout(r, ms)); }
// 构造来自 devFrame.contentWindow 的 message（jsdom 里 source 就是 contentWindow）
function postFromDevFrame(env, payload) {
  const devFrame = env.w.document.getElementById('devFrame');
  env.w.dispatchEvent(new env.w.MessageEvent('message', {
    data: payload, source: devFrame.contentWindow,
  }));
}

(async () => {
  // 等 init 的异步 api 调用完成
  const env = makeEnv();
  await wait(600);
  const devFrame = env.w.document.getElementById('devFrame');
  const src0 = devFrame.getAttribute('src');
  ok(src0 && src0.includes('inspector.html'), '初始已设置 DevTools iframe src');

  // 1. 收到 open 后回前台：不应重载（连接正常）
  postFromDevFrame(env, { __cdmpWs: 'open' });
  env.w.document.dispatchEvent(new env.w.Event('visibilitychange'));
  Object.defineProperty(env.w.document, 'visibilityState', { value: 'visible', configurable: true });
  env.w.document.dispatchEvent(new env.w.Event('visibilitychange'));
  await wait(50);
  ok(devFrame.getAttribute('src') === src0, 'WS 正常时回前台不重载 iframe');

  // 2. 收到 close 后回前台：应自动重载 iframe
  postFromDevFrame(env, { __cdmpWs: 'close' });
  // src 会被重置为相同 URL，用计数方式验证：篡改 src 让重载可观测
  devFrame.setAttribute('src', src0 + '&marker=stale');
  Object.defineProperty(env.w.document, 'visibilityState', { value: 'visible', configurable: true });
  env.w.document.dispatchEvent(new env.w.Event('visibilitychange'));
  await wait(50);
  const srcAfter = devFrame.getAttribute('src') || '';
  ok(srcAfter.includes('inspector.html') && !srcAfter.includes('marker=stale'),
    'WS 断线后回前台自动重载 iframe 重新建连');

  // 3. 非 devFrame 来源的消息应被忽略
  // 先发 open 把状态重置为 open（jsdom 不会真的 load 新 src，需手动复位）
  postFromDevFrame(env, { __cdmpWs: 'open' });
  devFrame.setAttribute('src', src0 + '&marker=keep');
  env.w.dispatchEvent(new env.w.MessageEvent('message', {
    data: { __cdmpWs: 'close' }, source: env.w,  // source 不是 devFrame
  }));
  Object.defineProperty(env.w.document, 'visibilityState', { value: 'visible', configurable: true });
  env.w.document.dispatchEvent(new env.w.Event('visibilitychange'));
  await wait(50);
  ok((devFrame.getAttribute('src') || '').includes('marker=keep'),
    '忽略非 DevTools iframe 来源的状态消息');

  ok(env.errors.length === 0, '页面脚本无运行时错误：' + env.errors.join('; '));
  console.log('DevTools 断线重连测试：' + pass + ' 通过, ' + fail + ' 失败');
  process.exit(fail ? 1 : 0);
})();
