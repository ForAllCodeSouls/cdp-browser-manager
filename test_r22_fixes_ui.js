// 第 22 轮：同屏 DevTools 页（devtools.html）前端回归。
// 覆盖：URL key 读取后从地址栏清除、URL key 校验失败回退本地密钥、
// 401 换票失败不空重试且提示凭证过期、换到新票后自动重试一次、
// 关闭最后一个标签清空两侧 iframe、WS 状态按导航代次绑定、无标签时切语言仍保存偏好。
const fs = require('fs');
const path = require('path');
const { JSDOM, VirtualConsole } = require('jsdom');

let pass = 0, fail = 0;
function ok(cond, msg) { if (cond) { pass++; } else { fail++; console.log('  FAIL: ' + msg); } }
const root = __dirname;
const html = fs.readFileSync(path.join(root, 'app', 'templates', 'devtools.html'), 'utf8');
const js = html.match(/<script>([\s\S]*?)<\/script>/)[1];
const sharedJs = fs.readFileSync(path.join(root, 'app', 'static', 'js', '00-shared.js'), 'utf8');

const SID = 'sid-r22';
const T0 = { id: 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA', title: '测试页', url: 'https://example.com/', type: 'page' };
const T1 = { id: 'BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB', title: '第二页', url: 'https://b.com/', type: 'page' };
const INST = {
  sid: SID, status: 'running', debug_port: 9223, novnc_port: 6080, host: 'local', browser_mode: 'full',
};
const wait = (ms) => new Promise(r => setTimeout(r, ms));
const jsonRes = (status, data) => ({ ok: status >= 200 && status < 300, status, json: async () => data });

function makeEnv(opts) {
  opts = opts || {};
  const auth = opts.auth !== undefined ? opts.auth : 'ticket=testticket';
  let url = 'http://host:8001/devtools?sid=' + SID;
  if (opts.tid !== undefined) { if (opts.tid) url += '&tid=' + opts.tid; }
  else url += '&tid=' + T0.id;
  if (auth) url += '&' + auth;
  const vc = new VirtualConsole();
  const errors = [];
  vc.on('jsdomError', e => errors.push(String(e && e.message || e)));
  const dom = new JSDOM(html, { url, runScripts: 'outside-only', pretendToBeVisual: true, virtualConsole: vc });
  const w = dom.window;
  if (opts.storedKey) w.localStorage.setItem('cdpManagerApiKey', opts.storedKey);
  const state = { targets: (opts.targets || [T0, T1]).slice() };
  const calls = [];
  w.fetch = async (u, o) => {
    o = o || {};
    const method = (o.method || 'GET').toUpperCase();
    const full = String(u);
    const clean = full.split('?')[0];
    const q = new URLSearchParams(full.split('?')[1] || '');
    const hdr = (o.headers && (o.headers['X-API-Key'] || o.headers['x-api-key'])) || '';
    calls.push({ url: full, clean, method, hdr, q });
    if (opts.fetch) return opts.fetch({ full, clean, method, q, hdr, calls, state, w });
    if (clean.endsWith('/api/ticket')) return jsonRes(200, { ticket: 'testticket', ttl: 60 });
    if (clean.endsWith('/api/list')) return jsonRes(200, { instances: { [SID]: INST } });
    if (/\/targets\/[^/]+\/activate$/.test(clean)) return jsonRes(200, { ok: true });
    if (/\/api\/devtools\/\d+\/tabs\/[0-9A-F]+$/.test(clean) && method === 'DELETE') {
      const id = clean.split('/').pop();
      state.targets = state.targets.filter(t => t.id !== id);
      return jsonRes(200, { ok: true });
    }
    if (/\/api\/devtools\/\d+\/tabs$/.test(clean)) return jsonRes(200, { targets: state.targets });
    return jsonRes(200, {});
  };
  // 记录 iframe src 但不触发真实导航
  [['stageFrame', 'stageSrc'], ['devFrame', 'devSrc']].forEach(([id, prop]) => {
    const el = w.document.getElementById(id);
    let v = '';
    Object.defineProperty(el, 'src', {
      get() { return v; }, set(x) { v = String(x); w[prop] = v; }, configurable: true,
    });
  });
  w.eval(sharedJs);
  w.eval(js);
  if (opts.askResult !== undefined) w.CDMP_SHARED.ask = async () => opts.askResult;
  return { w, calls, state, errors, dom };
}

function toastText(w) {
  const el = w.document.getElementById('cdmpSharedToast');
  return el ? el.textContent : '';
}
function setVisible(w) {
  Object.defineProperty(w.document, 'visibilityState', { value: 'visible', configurable: true });
  w.document.dispatchEvent(new w.Event('visibilitychange'));
}
function postFromDevFrame(env, payload) {
  const devFrame = env.w.document.getElementById('devFrame');
  env.w.dispatchEvent(new env.w.MessageEvent('message', {
    data: payload, source: devFrame.contentWindow, origin: env.w.location.origin,
  }));
}

(async () => {
  // 1. URL 里的长期 key 读取后立即从地址栏清除，但功能仍可用（换票失败回退 key）
  {
    const e = makeEnv({
      auth: 'key=remotekey',
      fetch: async ({ clean, hdr }) => {
        if (clean.endsWith('/api/ticket')) return jsonRes(401, { detail: 'no ticket' });
        if (clean.endsWith('/api/list') && hdr === 'remotekey') return jsonRes(200, { instances: { [SID]: INST } });
        if (clean.endsWith('/api/list')) return jsonRes(401, { detail: 'bad key' });
        if (/\/targets\/[^/]+\/activate$/.test(clean)) return jsonRes(200, { ok: true });
        if (/\/api\/devtools\/\d+\/tabs$/.test(clean)) return jsonRes(200, { targets: [T0, T1] });
        return jsonRes(200, {});
      },
    });
    await wait(400);
    ok(!e.w.location.href.includes('remotekey'), '地址栏不再保留长期 key');
    ok(e.w.location.search.includes('sid=') && e.w.location.search.includes('tid='), '地址栏其它参数保留');
    const devSrc = e.w.document.getElementById('devFrame').getAttribute('src') || '';
    ok(decodeURIComponent(devSrc).includes('key=remotekey'), '换票失败仍回退 key（地址栏清除不影响功能）');
    ok(e.w.localStorage.getItem('cdpManagerApiKey') === 'remotekey', '校验通过的 URL key 写入本地存储');
    ok(e.w.document.getElementById('state').textContent === '就绪', '页面正常就绪');
  }

  // 2. URL key 校验失败：不覆盖本地密钥，回退到已保存密钥继续工作
  {
    const e = makeEnv({
      auth: 'key=badkey', storedKey: 'goodkey',
      fetch: async ({ clean, q, hdr, method }) => {
        const ticketOk = q.get('ticket') === 'tk-good';
        if (clean.endsWith('/api/ticket')) {
          return hdr === 'goodkey' ? jsonRes(200, { ticket: 'tk-good', ttl: 60 }) : jsonRes(401, { detail: 'bad' });
        }
        if (clean.endsWith('/api/list')) {
          return (hdr === 'goodkey' || ticketOk)
            ? jsonRes(200, { instances: { [SID]: INST } }) : jsonRes(401, { detail: 'bad key' });
        }
        if (clean.endsWith('/api/devtools/9223/tabs')) {
          return ticketOk ? jsonRes(200, { targets: [T0, T1] }) : jsonRes(401, { detail: 'no' });
        }
        if (/\/targets\/[^/]+\/activate$/.test(clean)) return jsonRes(200, { ok: true });
        return jsonRes(200, {});
      },
    });
    await wait(400);
    ok(e.w.localStorage.getItem('cdpManagerApiKey') === 'goodkey', '坏 key 不覆盖本地已存的有效密钥');
    ok(e.w.document.getElementById('state').textContent === '就绪', '回退本地密钥后页面就绪，不显示读取失败');
    const devSrc = e.w.document.getElementById('devFrame').getAttribute('src') || '';
    ok(decodeURIComponent(devSrc).includes('ticket=tk-good'), '后续请求使用本地密钥换到的新票据');
    ok(!decodeURIComponent(devSrc).includes('badkey'), 'DevTools 地址不再带坏 key');
  }

  // 3. 401 后换票失败（旧票尚未过期）不得拿旧票空重试，并提示凭证过期
  {
    const e = makeEnv({
      auth: 'ticket=oldtk', storedKey: 'k1',
      fetch: async ({ clean, method }) => {
        if (clean.endsWith('/api/ticket')) return jsonRes(401, { detail: 'denied' });
        if (clean.endsWith('/api/list')) return jsonRes(401, { detail: 'expired' });
        return jsonRes(200, {});
      },
    });
    await wait(400);
    const listCalls = e.calls.filter(c => c.clean.endsWith('/api/list'));
    ok(listCalls.length === 1, '换票失败时不对原请求做空重试（实际 ' + listCalls.length + ' 次）');
    ok(toastText(e.w).includes('凭证已过期'), '提示凭证已过期');
    ok(e.w.document.getElementById('state').textContent.includes('失败'), '状态显示读取失败');
  }

  // 4. 401 后换到新票（与旧票不同）返回 true，共享层用新票自动重试一次并成功
  {
    let ticketN = 0;
    const e = makeEnv({
      auth: 'ticket=tk1', storedKey: 'k1',
      fetch: async ({ clean, q, method }) => {
        if (clean.endsWith('/api/ticket')) {
          ticketN += 1;
          return jsonRes(200, { ticket: 'tk' + (ticketN + 1), ttl: 60 });
        }
        if (clean.endsWith('/api/list')) {
          return q.get('ticket') === 'tk3'
            ? jsonRes(200, { instances: { [SID]: INST } })
            : jsonRes(401, { detail: 'stale ticket' });
        }
        if (clean.endsWith('/api/devtools/9223/tabs')) return jsonRes(200, { targets: [T0, T1] });
        if (/\/targets\/[^/]+\/activate$/.test(clean)) return jsonRes(200, { ok: true });
        return jsonRes(200, {});
      },
    });
    await wait(500);
    const listCalls = e.calls.filter(c => c.clean.endsWith('/api/list'));
    ok(listCalls.length === 2, '401 换票成功后自动重试一次（实际 ' + listCalls.length + ' 次）');
    ok(listCalls.length === 2 && listCalls[1].q.get('ticket') === 'tk3', '重试请求使用新票据');
    ok(e.w.document.getElementById('state').textContent === '就绪', '重试成功后页面就绪');
    ok(!toastText(e.w).includes('凭证已过期'), '换票成功不弹凭证过期提示');
  }

  // 5. 关闭最后一个标签：清空两侧 iframe 与 tid，显示空态
  {
    const e = makeEnv({ targets: [T0], askResult: true, auth: 'ticket=testticket' });
    await wait(400);
    const chip = e.w.document.querySelector('#tabRow .chip');
    ok(!!chip, '单标签场景渲染了一个标签');
    chip.querySelector('.x').dispatchEvent(new e.w.MouseEvent('click', { bubbles: true }));
    await wait(300);
    ok(e.state.targets.length === 0, '关闭请求已发出');
    const stageEl = e.w.document.getElementById('stageFrame');
    const devEl = e.w.document.getElementById('devFrame');
    ok(stageEl.src === 'about:blank', '关闭最后一个标签后画面 iframe 清空');
    ok(devEl.getAttribute('src') === 'about:blank', '关闭最后一个标签后 DevTools iframe 清空');
    const ov = e.w.document.getElementById('stageOverlay');
    ok(ov.textContent === '没有打开的标签页' && !ov.classList.contains('hide'), '画面区显示空态提示');
    ok(e.w.document.getElementById('state').textContent === '无可用标签', '顶栏状态显示无可用标签');
    ok(e.w.document.querySelectorAll('#tabRow .chip').length === 0, '标签栏清空');
  }

  // 6. WS 状态按导航代次绑定：旧代次迟到消息被丢弃，不误触发重连
  {
    const e = makeEnv({ auth: 'ticket=testticket' });
    await wait(400);
    const devEl = e.w.document.getElementById('devFrame');
    const src0 = devEl.getAttribute('src') || '';
    ok(src0.includes('cdmp_nav=1'), '初始 DevTools 地址带导航代次 1');
    // 旧代次 close：忽略
    postFromDevFrame(e, { __cdmpWs: 'close', __cdmpNav: '0' });
    setVisible(e.w);
    await wait(60);
    ok(devEl.getAttribute('src') === src0, '旧代次 close 消息被忽略，不触发重载');
    // 当前代次 close：接受，回前台自动重载并递增代次
    postFromDevFrame(e, { __cdmpWs: 'close', __cdmpNav: '1' });
    setVisible(e.w);
    await wait(80);
    const src1 = devEl.getAttribute('src') || '';
    ok(src1 !== src0 && src1.includes('cdmp_nav=2'), '当前代次断线后重载并换新代次 2');
    // 重载后再收到旧代次 close：忽略，不应再次重载
    postFromDevFrame(e, { __cdmpWs: 'close', __cdmpNav: '1' });
    setVisible(e.w);
    await wait(60);
    ok(devEl.getAttribute('src') === src1, '重载后旧代次迟到消息不再触发重载');
    // 无代次字段的旧版上报保持兼容
    postFromDevFrame(e, { __cdmpWs: 'close' });
    setVisible(e.w);
    await wait(80);
    const src2 = devEl.getAttribute('src') || '';
    ok(src2.includes('cdmp_nav=3'), '旧版无代次上报仍可触发重连（向后兼容）');
  }

  // 7. 还没有任何标签时切换语言：仍写入语言偏好，不重载 iframe
  {
    const e = makeEnv({ targets: [], tid: '', auth: 'ticket=testticket' });
    await wait(400);
    const devEl = e.w.document.getElementById('devFrame');
    const before = devEl.getAttribute('src') || '';
    const sel = e.w.document.getElementById('langSelect');
    sel.value = 'en';
    sel.dispatchEvent(new e.w.Event('change', { bubbles: true }));
    await wait(80);
    ok(e.w.localStorage.getItem('cdpLang') === 'en', '无标签时切语言也保存偏好到 localStorage');
    ok((devEl.getAttribute('src') || '') === before, '无标签时切语言不重载 iframe');
    ok(e.errors.length === 0, '无标签场景脚本无运行时错误：' + e.errors.join('; '));
  }

  console.log('第 22 轮 DevTools 页回归：' + pass + ' 通过, ' + fail + ' 失败');
  process.exit(fail ? 1 : 0);
})();
