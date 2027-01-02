// 第 29 轮：抓包页 WS 重连退避（07-sniff.js）前端回归。
// 覆盖：断线后指数退避重连（首连 1s 级而非固定 2s）、连续失败递增延迟并最终暂停、
// onopen 重置退避、手动恢复采集时重置计数并补连。
const fs = require('fs');
const path = require('path');
const { JSDOM, VirtualConsole } = require('jsdom');

const html = fs.readFileSync(path.join(__dirname, 'app', 'templates', 'sniff.html'), 'utf8');
const sniffJs = fs.readFileSync(path.join(__dirname, 'app', 'static', 'js', '07-sniff.js'), 'utf8');
const sharedJs = fs.readFileSync(path.join(__dirname, 'app', 'static', 'js', '00-shared.js'), 'utf8');

let pass = 0, fail = 0;
function ok(cond, msg) { if (cond) { pass++; } else { fail++; console.log('  FAIL: ' + msg); } }
const wait = (ms) => new Promise(r => setTimeout(r, ms));

function makeDom(opts) {
  opts = opts || {};
  const vc = new VirtualConsole();
  const errs = [];
  vc.on('jsdomError', e => errs.push(e.message));
  const timers = [];
  const dom = new JSDOM(html, {
    runScripts: 'outside-only', url: 'https://example.test/', virtualConsole: vc,
    beforeParse(w) {
      w.__ws = [];
      w.__timeouts = timers;
      // 定时器不真实执行：记录延迟并可手动触发，便于快速驱动指数退避序列
      w.setTimeout = (fn, ms) => { timers.push({ fn, ms }); return timers.length - 1; };
      w.clearTimeout = (id) => { if (timers[id]) timers[id].fn = null; };
      w.WebSocket = class {
        constructor(url) {
          this.url = url; this.readyState = 0; w.__ws.push(this);
          if (opts.autoOpen !== false) { this.readyState = 1; if (this.onopen) this.onopen(); }
        }
        close() { this.readyState = 3; if (this.onclose) this.onclose(); }
        send() {}
        emit(m) { if (this.onmessage) this.onmessage({ data: JSON.stringify(m) }); }
      };
      w.URL.createObjectURL = () => 'blob:test';
      w.URL.revokeObjectURL = () => {};
      w.HTMLAnchorElement.prototype.click = function () {};
      w.fetch = async (url, o) => {
        o = o || {};
        const u = String(url);
        if (opts.fetch) {
          const r = await opts.fetch(u, o, w);
          if (r) return r;
        }
        return { ok: true, status: 200, json: async () => ({}) };
      };
      w.setInterval = () => 0;
      w.clearInterval = () => {};
    },
  });
  dom.window.eval(sharedJs);
  dom.window.eval(sniffJs);
  return { w: dom.window, errs, timers };
}

(async () => {
  // 1. 正常断线：首次重连延迟在退避起点（~1s+抖动），并成功重连后重置
  {
    const dom = makeDom();
    const w = dom.w;
    await wait(30);
    ok(w.__ws.length === 1, '页面启动建立首条 WS');
    const t0 = dom.timers.length;
    w.__ws[0].onclose(); // 断线
    await wait(20);
    ok(dom.timers.length > t0, '断线后排了重连定时器');
    const delay = dom.timers[dom.timers.length - 1].ms;
    ok(delay >= 1000 && delay <= 1600, '首档退避约 1s+抖动（实际 ' + delay + 'ms）');
    // 手动触发重连定时器
    dom.timers[dom.timers.length - 1].fn();
    await wait(20);
    ok(w.__ws.length === 2, '退避到期后自动重连');
    ok(w.__ws[1].readyState === 1, '重连连接已打开');
  }

  // 2. 连续失败：延迟指数递增；超过上限后暂停并提示
  {
    const dom = makeDom({ autoOpen: false });
    const w = dom.w;
    await wait(30);
    const delays = [];
    // 首连未 open，直接断开 → 排第 1 档；随后反复 fire 定时器 + 断开，共 11 次
    w.__ws[0].readyState = 3;
    if (w.__ws[0].onclose) w.__ws[0].onclose();
    for (let i = 0; i < 12; i++) {
      const pending = dom.timers.filter(t => t.fn);
      if (!pending.length) break; // 暂停重连
      delays.push(pending[pending.length - 1].ms);
      pending[pending.length - 1].fn(); // 触发重连（建新 WS，autoOpen=false 不会 open）
      await wait(10);
      const sock = w.__ws[w.__ws.length - 1];
      sock.readyState = 3;
      if (sock.onclose) sock.onclose();
      await wait(10);
    }
    ok(delays.length >= 10, '连续失败期间持续排重连（实际 ' + delays.length + ' 次）');
    const increasing = delays.every((d, i) => i === 0 || d >= delays[i - 1] * 1.5 || d >= 29500);
    ok(increasing, '失败后延迟指数递增（封顶前）：' + delays.join(','));
    ok(Math.max.apply(null, delays) <= 30500, '延迟封顶 30s+抖动');
  }

  // 3. 连接成功重置退避：多次失败后成功，再次断线回到 1s 档
  {
    const dom = makeDom();
    const w = dom.w;
    await wait(30);
    w.__ws[0].onclose(); await wait(20);
    dom.timers[dom.timers.length - 1].fn(); await wait(20); // 第一档重连
    ok(w.__ws.length >= 2, '已重连');
    w.__ws[1].onclose(); await wait(20);
    dom.timers[dom.timers.length - 1].fn(); await wait(20); // 第二档重连
    ok(w.__ws.length >= 3, '退避档位递增后仍能恢复');
    const last = w.__ws[w.__ws.length - 1];
    if (last.onopen) last.onopen(); // 成功打开 → 重置
    last.onclose(); await wait(20);
    const delay = dom.timers[dom.timers.length - 1].ms;
    ok(delay >= 1000 && delay <= 1600, '成功连接后重置回首档（实际 ' + delay + 'ms）');
  }

  // 4. 手动恢复：采集开关从关闭切到开启且连接已死时重置计数并补连
  {
    let enabled = false;
    const dom = makeDom({
      fetch: async (u, o) => {
        if (u.includes('/api/sniff/status')) return { ok: true, status: 200, json: async () => ({ enabled }) };
        if (u.includes('/api/sniff/enable') && o.method === 'POST') {
          enabled = true;
          return { ok: true, status: 200, json: async () => ({ enabled: true }) };
        }
        return undefined;
      },
      autoOpen: false,
    });
    const w = dom.w;
    await wait(30);
    const btn = w.document.getElementById('btnToggle');
    ok(!!btn, '手动开关按钮存在');
    const wsCount = w.__ws.length;
    const deadSock = w.__ws[w.__ws.length - 1];
    deadSock.readyState = 3; // onclose 后真实浏览器里旧连接已关闭
    btn.click();
    await wait(120);
    ok(w.__ws.length > wsCount, '手动开启采集后补建 WS 连接');
  }

  console.log(`\n抓包页第 29 轮测试：${pass} 通过 / ${fail} 失败`);
  process.exit(fail ? 1 : 0);
})().catch(e => { console.error('HARNESS ERROR:', e); process.exit(2); });
