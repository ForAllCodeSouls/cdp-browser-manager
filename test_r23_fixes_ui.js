// 第 23 轮：全局抓包页（07-sniff.js）前端回归。
// 覆盖：异常 seq 不进 HTML、离线快照不被实时快照/清空/筛选广播覆盖、快照模式禁用重放、
// 过滤规则保存与脱敏开关串行不互相覆盖、查询旧响应丢弃、CSV 公式注入转义。
const fs = require('fs');
const path = require('path');
const { JSDOM, VirtualConsole } = require('jsdom');

const html = fs.readFileSync(path.join(__dirname, 'app', 'templates', 'sniff.html'), 'utf8');
const sniffJs = fs.readFileSync(path.join(__dirname, 'app', 'static', 'js', '07-sniff.js'), 'utf8');
const sharedJs = fs.readFileSync(path.join(__dirname, 'app', 'static', 'js', '00-shared.js'), 'utf8');

let pass = 0, fail = 0;
function ok(cond, msg) { if (cond) { pass++; } else { fail++; console.log('  FAIL: ' + msg); } }
const wait = (ms) => new Promise(r => setTimeout(r, ms));
const RES = (rows) => ({
  total: rows.length, matched: rows.length, filtered: 0, rows: rows,
  stats: { total: rows.length, filtered: 0, by_type: {} },
  filters: { hide_types: [], hide_status: [], hide_keywords: [], hide_regex: '', only_keywords: [], redact_headers: true },
});
const row = (seq, extra) => Object.assign({
  seq: seq, ts: 1700000000000 + seq * 1000, sid: 's1', inst: 'A', tid: 't1',
  tab_title: '首页', tab_url: 'http://a/', method: 'GET', url: 'https://a.com/' + seq,
  status: 200, type: 'xhr', mime: 'application/json', size: 100, duration_ms: 20,
  req_headers: {}, resp_headers: {}, failed: '',
}, extra || {});

function makeDom(opts) {
  opts = opts || {};
  const vc = new VirtualConsole();
  const errs = [];
  vc.on('jsdomError', e => errs.push(e.message));
  const dom = new JSDOM(html, {
    runScripts: 'outside-only', url: 'https://example.test/', virtualConsole: vc,
    beforeParse(w) {
      w.__ws = [];
      w.WebSocket = class {
        constructor(url) { this.url = url; this.readyState = 1; w.__ws.push(this); }
        close() { this.readyState = 3; if (this.onclose) this.onclose(); }
        send() {}
        emit(m) { if (this.onmessage) this.onmessage({ data: JSON.stringify(m) }); }
      };
      w.URL.createObjectURL = () => 'blob:test';
      w.URL.revokeObjectURL = () => {};
      w.HTMLAnchorElement.prototype.click = function () {};
      w.__fetch = [];
      w.fetch = async (url, o) => {
        o = o || {};
        const u = String(url);
        w.__fetch.push({ url: u, method: (o.method || 'GET').toUpperCase(), body: o.body || '' });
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
  return { w: dom.window, errs };
}
function toastText(w) {
  const el = w.document.getElementById('cdmpSharedToast');
  return el ? el.textContent : '';
}
function rowSeqs(w) {
  return Array.from(w.document.querySelectorAll('#reqBody tr[data-seq]')).map(tr => tr.getAttribute('data-seq'));
}
function wsEmit(w, msg) { w.__ws[0].emit(msg); }

(async () => {
  // 1. 异常 seq 行不得注入 HTML / 内联脚本
  {
    const rows = [row(5), row('7" onmouseover="window.__pwn=1', { url: 'https://x/evil' }), row('abc')];
    const { w, errs } = makeDom({
      fetch: async (u) => {
        if (u.includes('/api/sniff/rows')) return { ok: true, status: 200, json: async () => RES(rows) };
        if (u.includes('/api/sniff/status')) return { ok: true, status: 200, json: async () => ({ enabled: true }) };
        return null;
      },
    });
    await wait(20);
    wsEmit(w, { type: 'snapshot', data: Object.assign({}, RES(rows), { rows: rows }) });
    await wait(20);
    ok(rowSeqs(w).length === 1 && rowSeqs(w)[0] === '5', '异常 seq 行被跳过，只渲染合法 seq 行');
    ok(!w.__pwn, '异常 seq 未触发注入脚本');
    ok(!w.document.querySelector('#reqBody [onmouseover]'), '表格中无注入属性');
    ok(errs.length === 0, '无运行时错误：' + errs.join('; '));
  }

  // 2. 离线快照隔离：实时 snapshot / cleared / filters 均不得覆盖或踢出快照；快照模式禁止重放
  {
    const snapRow = row(77, { url: 'https://snap/77' });
    const liveRows = [row(1), row(2), row(3)];
    let rowsFetches = 0;
    const { w, errs } = makeDom({
      fetch: async (u, o) => {
        const method = (o.method || 'GET').toUpperCase();
        if (u.includes('/api/sniff/rows')) { rowsFetches += 1; return { ok: true, status: 200, json: async () => RES(liveRows) }; }
        if (u.includes('/api/sniff/status')) return { ok: true, status: 200, json: async () => ({ enabled: true }) };
        if (u.includes('/api/sniff/tags')) return { ok: true, status: 200, json: async () => ({ tags: {} }) };
        if (u.includes('/api/sniff/snapshots/snap1')) return { ok: true, status: 200, json: async () => ({ id: 'snap1', name: '快照A', total: 1, rows: [snapRow] }) };
        if (u.includes('/api/sniff/snapshots')) return { ok: true, status: 200, json: async () => ({ snapshots: [{ id: 'snap1', name: '快照A', count: 1, bytes: 100, created_ts: 1700000000 }] }) };
        if (u.includes('/api/sniff/replay') && method === 'POST') return { ok: true, status: 200, json: async () => ({ ok: true, result: { ok: true, status: 200 } }) };
        return null;
      },
    });
    await wait(20);
    wsEmit(w, { type: 'snapshot', data: RES(liveRows) });
    await wait(10);
    ok(rowSeqs(w).length === 3, '实时快照先正常渲染 3 行');
    w.document.getElementById('btnSnapshots').click();
    await wait(20);
    const loadBtn = w.document.querySelector('#snapList [data-snap-load]');
    ok(!!loadBtn, '快照列表渲染出加载按钮');
    loadBtn.click();
    await wait(30);
    ok(rowSeqs(w).join(',') === '77', '加载快照后只显示快照中的行');
    ok(w.document.getElementById('rowInfo').textContent.includes('快照A'), '显示快照名称标记');
    // 实时快照（断线重连）、清空、筛选广播都不应影响快照视图
    wsEmit(w, { type: 'snapshot', data: RES(liveRows) });
    wsEmit(w, { type: 'cleared', data: { count: 3 } });
    const rowsBefore = rowsFetches;
    wsEmit(w, { type: 'filters', data: { filters: { hide_types: ['image'] } } });
    await wait(30);
    ok(rowSeqs(w).join(',') === '77', '快照模式不被实时 snapshot / cleared / filters 覆盖');
    ok(w.document.getElementById('rowInfo').textContent.includes('快照A'), '快照标记仍在');
    ok(rowsFetches === rowsBefore, '快照模式下 filters 广播不触发实时刷新（新增 rows 请求 ' + (rowsFetches - rowsBefore) + ' 次）');
    // 快照模式重放被禁用
    w.__sniff.select(77);
    await wait(10);
    w.__sniff.replay();
    await wait(30);
    const replays = w.__fetch.filter(c => c.url.includes('/api/sniff/replay'));
    ok(replays.length === 0, '快照模式不调用重放接口');
    ok(toastText(w).includes('离线快照'), '快照模式重放给出离线提示');
    ok(errs.length === 0, '无运行时错误：' + errs.join('; '));
  }

  // 3. CSV 公式注入转义
  {
    let captured = '';
    const evil = row(1, { tab_title: '=HYPERLINK("http://evil")', url: '\t=1+2' });
    const good = row(2, { tab_title: '正常标题', url: 'https://ok.example/a?x=1' });
    const { w } = makeDom({
      fetch: async (u) => {
        if (u.includes('/api/sniff/rows')) return { ok: true, status: 200, json: async () => RES([evil, good]) };
        if (u.includes('/api/sniff/status')) return { ok: true, status: 200, json: async () => ({ enabled: true }) };
        return null;
      },
    });
    w.Blob = class { constructor(parts) { captured = parts.join(''); } };
    await wait(20);
    wsEmit(w, { type: 'snapshot', data: RES([evil, good]) });
    await wait(10);
    w.document.getElementById('btnExport').click();
    await wait(10);
    ok(captured.includes(`"'=HYPERLINK`), 'CSV 中以 = 开头的单元格加前缀单引号');
    ok(captured.includes(`"'\t=1+2"`.replace('\\t', '\t')), 'CSV 中以制表符开头的单元格加前缀单引号');
    ok(captured.includes('"正常标题"'), '普通文本单元格保持原样');
  }

  // 4. 过滤保存与脱敏开关串行：脱敏请求不能拿旧快照覆盖刚保存的规则
  {
    let filtersPosts = [];
    let saveStarted = null;
    const saveStartedP = new Promise(r => { saveStarted = r; });
    const { w, errs } = makeDom({
      fetch: async (u, o) => {
        const method = (o.method || 'GET').toUpperCase();
        if (u.includes('/api/sniff/status')) return { ok: true, status: 200, json: async () => ({ enabled: true }) };
        if (u.includes('/api/sniff/rows')) return { ok: true, status: 200, json: async () => RES([row(1)]) };
        if (u.includes('/api/sniff/filters?') || (u.includes('/api/sniff/filters') && method === 'GET')) {
          return { ok: true, status: 200, json: async () => ({ filters: { hide_keywords: [], redact_headers: true } }) };
        }
        if (u.includes('/api/sniff/filters') && method === 'POST') {
          const body = JSON.parse(o.body || '{}');
          filtersPosts.push(body.filters || {});
          if (filtersPosts.length === 1) {
            saveStarted();
            await wait(80);  // 第一次（整表保存）慢一点，让脱敏开关在其后触发
          }
          return { ok: true, status: 200, json: async () => ({ filters: body.filters || {} }) };
        }
        return null;
      },
    });
    await wait(20);
    wsEmit(w, { type: 'snapshot', data: RES([row(1)]) });
    await wait(10);
    // 打开过滤面板（会回填输入）
    w.document.getElementById('btnFilter').click();
    ok(w.document.getElementById('filterBox').style.display !== 'none', '过滤面板已打开');
    w.document.getElementById('hideKw').value = 'secret';
    w.document.getElementById('btnSaveFilter').click();
    await saveStartedP;   // 整表保存已发出但未返回
    // 期间切换脱敏开关
    const cb = w.document.getElementById('fRedact');
    cb.checked = false;
    cb.dispatchEvent(new w.Event('change', { bubbles: true }));
    await wait(250);
    ok(filtersPosts.length === 2, '两次保存按顺序各发出一次（实际 ' + filtersPosts.length + '）');
    const second = filtersPosts[1] || {};
    ok(Array.isArray(second.hide_keywords) && second.hide_keywords.includes('secret'),
      '脱敏保存携带的是最新规则（未被旧快照覆盖）：' + JSON.stringify(second.hide_keywords));
    ok(second.redact_headers === false, '脱敏开关值为关闭');
    ok(filtersPosts[0].redact_headers !== false || second.redact_headers === false, '整表保存先执行');
    ok(errs.length === 0, '无运行时错误：' + errs.join('; '));
  }

  // 5. 连续查询：先发后到的旧响应不得覆盖新查询结果
  {
    let rowsCalls = 0;
    const { w, errs } = makeDom({
      fetch: async (u) => {
        if (u.includes('/api/sniff/status')) return { ok: true, status: 200, json: async () => ({ enabled: true }) };
        if (u.includes('/api/sniff/rows')) {
          rowsCalls += 1;
          const n = rowsCalls;
          if (n === 1) await wait(140);
          return { ok: true, status: 200, json: async () => RES([row(n === 1 ? 101 : 202)]) };
        }
        return null;
      },
    });
    await wait(20);
    wsEmit(w, { type: 'snapshot', data: RES([row(1)]) });
    await wait(10);
    const apply = w.document.getElementById('btnApply');
    apply.click();          // 第 1 次查询（慢，返回 seq 101）
    await wait(10);
    apply.click();          // 第 2 次查询（快，返回 seq 202）
    await wait(220);
    const seqs = rowSeqs(w);
    ok(seqs.includes('202'), '显示最新查询结果（seq 202）');
    ok(!seqs.includes('101'), '迟到的旧响应被丢弃，不覆盖新结果');
    ok(errs.length === 0, '无运行时错误：' + errs.join('; '));
  }

  console.log('第 23 轮抓包页回归：' + pass + ' 通过, ' + fail + ' 失败');
  process.exit(fail ? 1 : 0);
})();
