/**
 * 第 12 轮：安全与合规（清单 31–36）前端逻辑。
 * 31 会话级统一拦截策略：策略列表 / 规则行编辑 / 试运行 / 挂载与卸载实例会话。
 * 32 敏感信息泄漏扫描：汇总与发现列表（仅脱敏预览）。
 * 33 鉴权失败锁定：阈值信息、当前失败 / 锁定客户端与解锁。
 * 34 TLS 证书校验报告：目标输入、结果卡片、风险提示与证书链。
 * 35 审计日志哈希链：校验结果（锚点比对）与导出带链 JSON。
 * 36 自定义脱敏规则：规则增删改、内置脱敏集说明、即时预览（220ms 防抖）。
 * 所有请求走页面统一 api()（自动带密钥 / 票据 / 400+ 错误文案）。
 */

const SEC_JSON_HEADERS = { "Content-Type": "application/json" };
let secInterceptPolicies = [];
let secInterceptCache = { limits: null };
let secRedactBuiltin = [];
let secRedactRulesCache = [];
let secRedactPreviewTimer = null;
let secRedactPreviewSeq = 0;
let secInterceptLoadSeq = 0;
let secInterceptTestSeq = 0;
let secInterceptFormVer = 0;
const secInterceptBusy = {};

function secFmtTime(ts) {
    const n = Number(ts);
    if (!n) return "—";
    const d = new Date(n * 1000);
    return isNaN(d.getTime()) ? "—" : d.toLocaleString("zh-CN", { hour12: false });
}

function secOpenMask(id, menuClose) {
    if (menuClose !== false) {
        const menu = $("toolMenu");
        if (menu) menu.classList.remove("open");
    }
    const mask = $(id);
    if (mask) mask.classList.add("open");
    return mask;
}

function secErr(e) {
    return CDMP_SHARED.errText ? CDMP_SHARED.errText(e) : String((e && e.message) || e);
}

// ===================================================================
// 31 会话级统一拦截策略
// ===================================================================
function openIntercept() {
    secOpenMask("interceptMask");
    loadIntercept();
}

function closeIntercept() {
    const m = $("interceptMask");
    if (m) m.classList.remove("open");
}

function secFillSelect(el, items, preferred) {
    if (!el) return;
    const keep = preferred !== undefined ? preferred : el.value;
    el.innerHTML = "";
    if (!items.length) {
        const o = document.createElement("option");
        o.value = "";
        o.textContent = "（无可用项）";
        el.appendChild(o);
        return;
    }
    items.forEach(function (it) {
        const o = document.createElement("option");
        o.value = it.value;
        o.textContent = it.label;
        el.appendChild(o);
    });
    if (keep && items.some(function (it) { return it.value === keep; })) el.value = keep;
}

function secInterceptRuleHtml(r) {
    r = r || {};
    const act = r.action || "block";
    function opts(pairs, cur) {
        return pairs.map(function (p) {
            return '<option value="' + p[0] + '"' + (cur === p[0] ? " selected" : "") + ">" + p[1] + "</option>";
        }).join("");
    }
    const methods = [["", "任意方法"], ["GET", "GET"], ["POST", "POST"], ["PUT", "PUT"],
        ["DELETE", "DELETE"], ["PATCH", "PATCH"], ["HEAD", "HEAD"], ["OPTIONS", "OPTIONS"]];
    const actions = [["block", "拦截（失败）"], ["mock", "返回模拟响应"], ["header", "改写请求头"], ["delay", "延迟放行"]];
    const headerJson = act === "header" && r.headers ? JSON.stringify(r.headers) : "";
    let h = '<div class="inter-rule" data-i18n-raw>';
    h += '<input class="ir-pattern" maxlength="200" placeholder="*://*.example.com/api/*" value="' + esc(r.url_pattern || "") + '" aria-label="URL 模式">';
    h += '<select class="ir-method" aria-label="请求方法">' + opts(methods, r.method || "") + "</select>";
    h += '<select class="ir-action" aria-label="动作" onchange="onInterceptActionChange(this)">' + opts(actions, act) + "</select>";
    h += '<div class="ir-extra ir-mock"><input class="ir-status" type="number" min="100" max="599" value="' +
        (Number(r.status) || 200) + '" title="状态码" aria-label="状态码">' +
        '<input class="ir-ctype" maxlength="80" placeholder="Content-Type" value="' +
        esc(r.content_type || "text/plain; charset=utf-8") + '" aria-label="Content-Type"></div>';
    h += '<textarea class="ir-body ir-mock" rows="1" maxlength="20000" placeholder="响应体" aria-label="响应体">' +
        esc(r.body || "") + "</textarea>";
    h += '<div class="ir-extra ir-header"><input class="ir-headers" maxlength="4000" placeholder=\'请求头 JSON：{"X-Test":"1"}\' value="' +
        esc(headerJson) + '" aria-label="请求头 JSON"></div>';
    h += '<div class="ir-extra ir-delay"><input class="ir-delay" type="number" min="1" max="5000" value="' +
        (Number(r.delay_ms) || 500) + '" title="延迟毫秒" aria-label="延迟毫秒"> ms</div>';
    h += '<button class="btn-mini btn-danger" onclick="this.closest(\'.inter-rule\').remove()">删除</button>';
    h += "</div>";
    return h;
}

function onInterceptActionChange(sel) {
    const row = sel.closest ? sel.closest(".inter-rule") : null;
    if (!row) return;
    const act = sel.value;
    row.querySelectorAll(".ir-mock").forEach(function (el) {
        el.style.display = act === "mock" ? "" : "none";
    });
    row.querySelectorAll(".ir-header").forEach(function (el) {
        el.style.display = act === "header" ? "" : "none";
    });
    row.querySelectorAll(".ir-delay").forEach(function (el) {
        el.style.display = act === "delay" ? "" : "none";
    });
}

function secSyncInterceptRows() {
    document.querySelectorAll("#interceptRules .ir-action").forEach(function (sel) {
        onInterceptActionChange(sel);
    });
}

function addInterceptRule(rule) {
    const box = $("interceptRules");
    if (!box) return;
    box.insertAdjacentHTML("beforeend", secInterceptRuleHtml(rule || { action: "block" }));
    secSyncInterceptRows();
}

function resetInterceptForm() {
    secInterceptFormVer += 1;
    const id = $("interceptEditId");
    if (id) id.value = "";
    const name = $("interceptName");
    if (name) name.value = "";
    const box = $("interceptRules");
    if (box) box.innerHTML = "";
    addInterceptRule({ action: "block" });
    const out = $("interceptTestOut");
    if (out) out.textContent = "";
}

function renderIntercept(d) {
    d = d || {};
    secInterceptPolicies = d.policies || [];
    secInterceptCache = { limits: d.limits || null };
    const list = $("interceptList");
    if (list) {
        list.innerHTML = secInterceptPolicies.length ? secInterceptPolicies.map(function (p) {
            return '<div class="sec-item"><div class="sec-item-main"><b>' + esc(p.name || p.id) + "</b>" +
                '<span class="badge">' + (p.enabled === false ? "停用" : "启用") + "</span>" +
                '<span class="hint">' + ((p.rules && p.rules.length) || 0) + " 条规则</span></div>" +
                '<button class="btn-mini" onclick="editInterceptPolicy(' + jsArg(p.id) + ')">编辑</button>' +
                '<button class="btn-mini btn-danger" onclick="deleteInterceptPolicy(' + jsArg(p.id) + ')">删除</button></div>';
        }).join("") : '<div class="dev-empty">还没有拦截策略：在右侧填写名称与规则后保存。</div>';
    }
    const insts = (typeof instances !== "undefined" && instances) ? Object.values(instances) : [];
    secFillSelect($("interceptSid"), insts.map(function (it) {
        return { value: String(it.sid || ""), label: (it.name || it.sid) + " · " + (it.status || "-") };
    }));
    const enabledPolicies = secInterceptPolicies.filter(function (p) { return p.enabled !== false; });
    secFillSelect($("interceptAttachPolicy"), enabledPolicies.map(function (p) {
        return { value: p.id, label: p.name || p.id };
    }));
    const sessions = d.sessions || [];
    const sbox = $("interceptSessions");
    if (sbox) {
        sbox.innerHTML = sessions.length ? sessions.map(function (s) {
            const acts = Object.keys(s.by_action || {}).map(function (k) { return k + "×" + s.by_action[k]; }).join("、");
            return '<div class="sec-item"><div class="sec-item-main"><b>' + esc(s.sid) + "</b>" +
                '<span class="badge ' + (s.active ? "sev-high" : "") + '">' + (s.active ? "拦截中" : "未激活") + "</span>" +
                '<span class="hint">策略：' + esc(s.policy_name || s.policy_id) + " · 目标 " + (s.targets || 0) +
                " · 命中 " + (s.hits || 0) + (acts ? "（" + esc(acts) + "）" : "") + "</span></div>" +
                '<button class="btn-mini" onclick="detachInterceptSession(' + jsArg(s.sid) + ')">卸载</button></div>';
        }).join("") : '<div class="dev-empty">当前没有会话挂载拦截策略。</div>';
    }
    const lim = d.limits || {};
    const hint = $("interceptHint");
    if (hint && lim.rules) {
        hint.textContent = "按 URL 通配（* 匹配任意字符，整条 URL 匹配）与请求方法命中规则，规则自上而下首条命中生效；" +
            "单策略最多 " + lim.rules + " 条规则 / 共 " + lim.policies + " 条策略，模拟响应体 ≤" + lim.body +
            " 字符，延迟 1–" + lim.delay_ms + " 毫秒。仅对已挂载的实例会话生效。";
    }
    const rulesBox = $("interceptRules");
    if (rulesBox && !rulesBox.children.length) resetInterceptForm();
}

async function loadIntercept() {
    const mySeq = ++secInterceptLoadSeq;
    try {
        const d = await api("/api/intercept");
        if (mySeq !== secInterceptLoadSeq) return; // 过期响应不覆盖（如删除后的旧列表）
        renderIntercept(d || {});
    } catch (e) {
        if (mySeq !== secInterceptLoadSeq) return;
        toast("加载拦截策略失败：" + secErr(e), "error");
    }
}

function editInterceptPolicy(id) {
    const p = secInterceptPolicies.find(function (x) { return x.id === id; });
    if (!p) return;
    secInterceptFormVer += 1;
    $("interceptEditId").value = p.id;
    $("interceptName").value = p.name || "";
    const box = $("interceptRules");
    box.innerHTML = "";
    (p.rules || []).forEach(function (r) { addInterceptRule(r); });
    if (!box.children.length) addInterceptRule({ action: "block" });
    secSyncInterceptRows();
    const out = $("interceptTestOut");
    if (out) out.textContent = "正在编辑「" + (p.name || p.id) + "」，修改后点「保存策略」生效。";
    const nm = $("interceptName");
    if (nm && nm.focus) { try { nm.focus(); } catch (e) {} }
}

function collectInterceptRules() {
    const rows = Array.from(document.querySelectorAll("#interceptRules .inter-rule"));
    const rules = [];
    rows.forEach(function (row, i) {
        const pat = (row.querySelector(".ir-pattern").value || "").trim();
        if (!pat) throw new Error("第 " + (i + 1) + " 条规则缺少 URL 模式");
        const action = row.querySelector(".ir-action").value;
        const rule = { url_pattern: pat, method: row.querySelector(".ir-method").value || "", action: action };
        if (action === "mock") {
            const st = Number(row.querySelector(".ir-status").value);
            if (!Number.isInteger(st) || st < 100 || st > 599) {
                throw new Error("第 " + (i + 1) + " 条规则的状态码必须是 100–599 的整数");
            }
            rule.status = st;
            rule.content_type = (row.querySelector(".ir-ctype").value || "").trim() || "text/plain; charset=utf-8";
            rule.body = row.querySelector(".ir-body").value || "";
        } else if (action === "header") {
            const raw = (row.querySelector(".ir-headers").value || "").trim();
            if (!raw) throw new Error("第 " + (i + 1) + " 条规则需要填写请求头 JSON");
            let hdrs;
            try {
                hdrs = JSON.parse(raw);
            } catch (e) {
                throw new Error("第 " + (i + 1) + " 条规则的请求头 JSON 解析失败");
            }
            if (!hdrs || typeof hdrs !== "object" || Array.isArray(hdrs)) {
                throw new Error("第 " + (i + 1) + " 条规则的请求头必须是 JSON 对象");
            }
            rule.headers = hdrs;
        } else if (action === "delay") {
            const ms = Number(row.querySelector(".ir-delay").value);
            if (!Number.isInteger(ms) || ms < 1 || ms > 5000) {
                throw new Error("第 " + (i + 1) + " 条规则的延迟必须是 1–5000 的整数毫秒");
            }
            rule.delay_ms = ms;
        }
        rules.push(rule);
    });
    return rules;
}

async function saveInterceptPolicy() {
    if (secInterceptBusy.save) return toast("上一次保存还在进行中", "warn");
    secInterceptBusy.save = true;
    const myVer = secInterceptFormVer;
    try {
        let rules;
        try {
            rules = collectInterceptRules();
        } catch (e) {
            toast(e.message, "error");
            return;
        }
        if (!rules.length) {
            toast("请至少添加一条拦截规则", "error");
            return;
        }
        const body = {
            name: ($("interceptName").value || "").trim() || "未命名策略",
            rules: rules,
        };
        const editId = ($("interceptEditId").value || "").trim();
        if (editId) body.id = editId;
        const d = await api("/api/intercept/policies", {
            method: "POST", headers: SEC_JSON_HEADERS, body: JSON.stringify(body),
        });
        // 等待期间用户切换到另一条策略（版本已递增）时，不得把旧保存回的 id 写进当前表单
        if (myVer === secInterceptFormVer && d && d.policy && d.policy.id) {
            $("interceptEditId").value = d.policy.id;
        }
        toast("拦截策略已保存", "ok");
        await loadIntercept();
    } catch (e) {
        toast("保存失败：" + secErr(e), "error");
    } finally {
        secInterceptBusy.save = false;
    }
}

async function deleteInterceptPolicy(id) {
    const p = secInterceptPolicies.find(function (x) { return x.id === id; });
    const ok = await CDMP_SHARED.ask({
        title: "删除拦截策略",
        message: "确定删除「" + (p ? p.name : id) + "」？挂载该策略的会话会立即卸载拦截；浏览器里已被放行或模拟的请求不受影响。",
        okText: "删除", danger: true,
    });
    if (!ok) return;
    try {
        await api("/api/intercept/policies/" + encodeURIComponent(id), { method: "DELETE" });
        toast("拦截策略已删除", "ok");
        if (($("interceptEditId").value || "") === id) resetInterceptForm();
        await loadIntercept();
    } catch (e) {
        toast("删除失败：" + secErr(e), "error");
    }
}

async function testInterceptDraft() {
    const out = $("interceptTestOut");
    const url = ($("interceptTestUrl").value || "").trim();
    if (!url) {
        if (out) out.textContent = "请先填写试运行 URL。";
        toast("请填写试运行 URL", "warn");
        return;
    }
    let rules;
    try {
        rules = collectInterceptRules();
    } catch (e) {
        if (out) out.textContent = e.message;
        toast(e.message, "error");
        return;
    }
    if (!rules.length) {
        if (out) out.textContent = "请先添加至少一条规则再试运行。";
        return;
    }
    const mySeq = ++secInterceptTestSeq;
    try {
        const d = await api("/api/intercept/test", {
            method: "POST", headers: SEC_JSON_HEADERS,
            body: JSON.stringify({ rules: rules, url: url, method: $("interceptTestMethod").value || "GET" }),
        });
        if (mySeq !== secInterceptTestSeq) return; // 旧试运行结果不得覆盖新结果
        if (!d || !d.matched) {
            if (out) out.textContent = "未命中任何规则：该请求会直接放行（不修改、不延迟）。";
            return;
        }
        const r = d.rule || {};
        let desc = r.action;
        if (r.action === "mock") desc = "返回模拟响应 " + (r.status || 200) + "（" + (r.content_type || "text/plain") + "）";
        else if (r.action === "header") desc = "改写请求头：" + JSON.stringify(r.headers || {});
        else if (r.action === "delay") desc = "延迟 " + (r.delay_ms || 0) + " 毫秒后放行";
        else if (r.action === "block") desc = "直接拦截（BlockedByClient）";
        if (out) out.textContent = "命中规则：" + desc + "。";
    } catch (e) {
        if (mySeq !== secInterceptTestSeq) return;
        if (out) out.textContent = "试运行失败：" + secErr(e);
        toast("试运行失败：" + secErr(e), "error");
    }
}

async function attachInterceptSession() {
    if (secInterceptBusy.session) return toast("上一次挂载/卸载还在进行中", "warn");
    secInterceptBusy.session = true;
    try {
        const sid = $("interceptSid").value;
        const pid = $("interceptAttachPolicy").value;
        if (!sid) { toast("没有可挂载的实例", "warn"); return; }
        if (!pid) { toast("请先保存并启用至少一条拦截策略", "warn"); return; }
        await api("/api/intercept/sessions/" + encodeURIComponent(sid), {
            method: "PUT", headers: SEC_JSON_HEADERS, body: JSON.stringify({ policy_id: pid }),
        });
        toast("已挂载拦截策略到会话", "ok");
        await loadIntercept();
    } catch (e) {
        toast("挂载失败：" + secErr(e), "error");
    } finally {
        secInterceptBusy.session = false;
    }
}

async function detachInterceptSession(sid) {
    if (secInterceptBusy.session) return toast("上一次挂载/卸载还在进行中", "warn");
    secInterceptBusy.session = true;
    try {
        await api("/api/intercept/sessions/" + encodeURIComponent(sid), { method: "DELETE" });
        toast("已卸载该会话的拦截策略", "ok");
        await loadIntercept();
    } catch (e) {
        toast("卸载失败：" + secErr(e), "error");
    } finally {
        secInterceptBusy.session = false;
    }
}

// ===================================================================
// 32 敏感信息泄漏扫描
// ===================================================================
function openLeakScan() {
    secOpenMask("leakMask");
    loadLeakScan();
}

function closeLeakScan() {
    const m = $("leakMask");
    if (m) m.classList.remove("open");
}

function renderLeakScan(d) {
    d = d || {};
    const scanned = d.scanned || {};
    const sev = d.by_severity || {};
    const sum = $("leakSummary");
    if (sum) {
        sum.innerHTML = '<div class="sec-summary-row">扫描抓包 <b>' + (scanned.capture || 0) +
            "</b> 条、审计 <b>" + (scanned.audit || 0) + "</b> 条；发现 <b>" + (d.total || 0) +
            '</b> 处疑似泄漏 <span class="badge sev-high">高危 ' + (sev.high || 0) +
            '</span> <span class="badge sev-medium">中危 ' + (sev.medium || 0) + "</span>" +
            (d.truncated ? ' <span class="badge">结果已截断，仅显示前 ' + ((d.findings || []).length) + " 条</span>" : "") +
            '</div><div class="hint">' + esc(d.note || "") + "</div>";
    }
    const box = $("leakBody");
    if (!box) return;
    const rows = d.findings || [];
    if (!rows.length) {
        box.innerHTML = '<div class="dev-empty">未发现疑似泄漏。可先执行一些抓包或操作，再重新扫描。</div>';
        return;
    }
    box.innerHTML = rows.map(function (f) {
        const high = f.severity === "high";
        const where = f.where === "capture" ? "抓包" : "审计";
        return '<div class="sec-item leak-item"><div class="sec-item-main">' +
            '<span class="badge ' + (high ? "sev-high" : "sev-medium") + '">' + (high ? "高危" : "中危") + "</span>" +
            "<b>" + esc(f.label || f.kind) + "</b>" +
            '<span class="hint">' + where + " · " + esc(f.title || "") + "</span>" +
            '<span class="hint">字段 ' + esc(f.field || "") + " · 位置 " + esc(f.ref || "") + "</span>" +
            '<code class="sec-code">' + esc(f.preview || "") + "</code></div></div>";
    }).join("");
}

async function loadLeakScan() {
    const box = $("leakBody");
    if (box) box.innerHTML = '<div class="dev-empty">正在扫描…</div>';
    try {
        const d = await api("/api/leak-scan");
        renderLeakScan(d || {});
    } catch (e) {
        if (box) box.innerHTML = '<div class="dev-empty">扫描失败：' + esc(secErr(e)) + "</div>";
        toast("泄漏扫描失败：" + secErr(e), "error");
    }
}

// ===================================================================
// 33 鉴权失败锁定
// ===================================================================
function openLockouts() {
    secOpenMask("lockoutMask");
    loadLockouts();
}

function closeLockouts() {
    const m = $("lockoutMask");
    if (m) m.classList.remove("open");
}

function renderLockouts(d) {
    d = d || {};
    const sum = $("lockoutSummary");
    if (sum) {
        sum.innerHTML = '<div class="sec-summary-row">保护状态：<b>' + (d.enabled === false ? "已关闭" : "已开启") +
            "</b> · 连续失败 <b>" + (d.threshold || 0) + "</b> 次锁定 <b>" + (d.lock_sec || 0) +
            "</b> 秒（统计窗口 " + (d.window_sec || 0) + " 秒） · 当前锁定 <b>" + (d.locked_count || 0) + "</b> 个客户端</div>";
    }
    const box = $("lockoutBody");
    if (!box) return;
    const rows = d.rows || [];
    if (!rows.length) {
        box.innerHTML = '<div class="dev-empty">当前没有鉴权失败记录或锁定的客户端。</div>';
        return;
    }
    box.innerHTML = rows.map(function (r) {
        const host = String(r.host || "");
        return '<div class="sec-item"><div class="sec-item-main">' +
            '<span class="badge ' + (r.locked ? "sev-high" : "") + '">' + (r.locked ? "已锁定" : "失败观察中") + "</span>" +
            "<b>" + esc(host) + "</b>" +
            '<span class="hint">窗口内失败 ' + (r.fails || 0) + " 次" +
            (r.locked ? " · 剩余 " + (r.retry_after || 0) + " 秒" : "") + "</span></div>" +
            (r.locked ? '<button class="btn-mini" onclick="unlockClient(' + jsArg(host) + ')">解锁</button>' : "") + "</div>";
    }).join("");
}

async function loadLockouts() {
    const box = $("lockoutBody");
    if (box) box.innerHTML = '<div class="dev-empty">加载中…</div>';
    try {
        const d = await api("/api/auth/lockouts");
        renderLockouts(d || {});
    } catch (e) {
        if (box) box.innerHTML = '<div class="dev-empty">加载失败：' + esc(secErr(e)) + "</div>";
        toast("加载鉴权锁定状态失败：" + secErr(e), "error");
    }
}

async function unlockClient(host) {
    try {
        await api("/api/auth/lockouts/" + encodeURIComponent(host), { method: "DELETE" });
        toast("已解除该客户端的锁定", "ok");
        await loadLockouts();
    } catch (e) {
        toast("解锁失败：" + secErr(e), "error");
    }
}

// ===================================================================
// 34 TLS 证书校验报告
// ===================================================================
function openTls() {
    secOpenMask("tlsMask");
}

function closeTls() {
    const m = $("tlsMask");
    if (m) m.classList.remove("open");
}

function renderTlsReport(d) {
    const box = $("tlsBody");
    if (!box) return;
    d = d || {};
    if (!d.ok) {
        box.innerHTML = '<div class="sec-item"><div class="sec-item-main"><span class="badge sev-high">检测失败</span>' +
            "<b>" + esc(d.host || "") + (d.port ? ":" + esc(d.port) : "") + "</b>" +
            '<span class="hint">' + esc(d.error || "未知错误") + "</span></div></div>" +
            ((d.warnings || []).length ? '<div class="sec-warns">' + d.warnings.map(function (w) {
                return '<div class="warn-item">⚠ ' + esc(w) + "</div>";
            }).join("") + "</div>" : "");
        return;
    }
    const verified = !!d.verified;
    let h = '<div class="sec-item"><div class="sec-item-main">' +
        '<span class="badge ' + (verified && !(d.warnings || []).length ? "sev-low" : "sev-high") + '">' +
        (verified ? (d.warnings && d.warnings.length ? "证书校验通过但有风险提示" : "证书校验通过") : "证书校验未通过") + "</span>" +
        "<b>" + esc(d.host || "") + ":" + esc(d.port || "") + "</b>" +
        '<span class="hint">TLS ' + esc(d.tls_version || "—") + " · " + esc(d.cipher || "—") + "</span></div></div>";
    if (d.verify_error) {
        h += '<div class="sec-warns"><div class="warn-item">⚠ 校验错误：' + esc(d.verify_error) + "</div></div>";
    }
    if ((d.warnings || []).length) {
        h += '<div class="sec-warns">' + d.warnings.map(function (w) {
            return '<div class="warn-item">⚠ ' + esc(w) + "</div>";
        }).join("") + "</div>";
    }
    h += '<div class="sec-kv"><span>证书主体</span><code>' + esc(d.subject || "—") + "</code></div>";
    h += '<div class="sec-kv"><span>颁发者</span><code>' + esc(d.issuer || "—") + "</code></div>";
    h += '<div class="sec-kv"><span>有效期</span><code>' + esc(secFmtTime(d.not_before)) + " ~ " + esc(secFmtTime(d.not_after)) + "</code></div>";
    h += '<div class="sec-kv"><span>剩余天数</span><code>' +
        (d.days_left === null || d.days_left === undefined ? "—" : esc(d.days_left) + " 天") +
        (d.self_signed ? "（自签名）" : "") + "</code></div>";
    const chain = d.chain || [];
    if (chain.length) {
        h += '<div class="sec-sub">证书链（' + chain.length + " 张）</div>" + chain.map(function (c, i) {
            return '<div class="sec-item"><div class="sec-item-main"><b>#' + (i + 1) + "</b>" +
                '<span class="hint">' + esc(c.subject || "（未解析主体）") + "</span>" +
                '<code class="sec-code">' + esc(String(c.sha256 || "").slice(0, 32)) + "…</code></div></div>";
        }).join("");
    }
    box.innerHTML = h;
}

async function tlsInspectNow() {
    const target = ($("tlsTarget").value || "").trim();
    const portRaw = ($("tlsPort").value || "").trim();
    if (!target) {
        toast("请输入要检测的主机名或 URL", "warn");
        return;
    }
    const box = $("tlsBody");
    if (box) box.innerHTML = '<div class="dev-empty">正在连接并校验证书…</div>';
    try {
        const payload = { target: target };
        if (portRaw) payload.port = Number(portRaw);
        const d = await api("/api/tls/inspect", {
            method: "POST", headers: SEC_JSON_HEADERS, body: JSON.stringify(payload),
        });
        renderTlsReport(d || {});
    } catch (e) {
        if (box) box.innerHTML = '<div class="dev-empty">检测失败：' + esc(secErr(e)) + "</div>";
        toast("证书检测失败：" + secErr(e), "error");
    }
}

// ===================================================================
// 35 审计日志哈希链
// ===================================================================
function openAuditChain() {
    secOpenMask("auditChainMask");
    loadAuditVerify();
}

function closeAuditChain() {
    const m = $("auditChainMask");
    if (m) m.classList.remove("open");
}

function renderAuditVerify(d) {
    const box = $("auditChainBody");
    if (!box) return;
    d = d || {};
    const state = d.anchor_state || "";
    let badge = d.anchor_ok === true ? "锚点一致" : "校验结果未知";
    let cls = "sev-low";
    if (d.anchor_ok === false) { badge = "锚点不一致（可能被篡改或截断）"; cls = "sev-high"; }
    else if (state === "initialized") { badge = "首次校验，已写入锚点"; cls = ""; }
    let h = '<div class="sec-item"><div class="sec-item-main">' +
        '<span class="badge ' + cls + '">' + badge + "</span>" +
        "<b>共 " + (d.count || 0) + " 条审计记录</b>" +
        '<span class="hint">算法 ' + esc(String(d.algo || "sha256").toUpperCase()) +
        " · 校验时间 " + esc(secFmtTime(d.checked_at)) + (d.anchor_count !== undefined ? " · 锚点记录数 " + esc(d.anchor_count) : "") +
        "</span></div></div>";
    h += '<div class="sec-kv"><span>链尾哈希</span><code class="sec-code-full">' + esc(d.tip || "") + "</code></div>";
    h += '<div class="sec-kv"><span>创世哈希</span><code class="sec-code-full">' + esc(d.genesis || "") + "</code></div>";
    h += '<div class="hint">校验口径：hash = SHA-256(prev + "|" + JSON([ts, action, sid, host, detail]))；' +
        "导出文件含每行 prev / hash，可用同一公式逐行复核；锚点文件位于数据目录 audit_anchor.json。</div>";
    box.innerHTML = h;
}

async function loadAuditVerify() {
    const box = $("auditChainBody");
    if (box) box.innerHTML = '<div class="dev-empty">正在校验…</div>';
    try {
        const d = await api("/api/audit/verify");
        renderAuditVerify(d || {});
    } catch (e) {
        if (box) box.innerHTML = '<div class="dev-empty">校验失败：' + esc(secErr(e)) + "</div>";
        toast("审计链校验失败：" + secErr(e), "error");
    }
}

async function exportAuditChain() {
    try {
        const d = await api("/api/audit/export");
        if (typeof URL.createObjectURL !== "function" || typeof Blob !== "function") {
            toast("当前环境不支持文件下载", "warn");
            return;
        }
        const blob = new Blob([JSON.stringify(d, null, 2)], { type: "application/json" });
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = "audit-chain.json";
        document.body.appendChild(a);
        a.click();
        a.remove();
        setTimeout(function () {
            try { URL.revokeObjectURL(url); } catch (e) {}
        }, 1000);
        toast("已导出带哈希链的审计日志（" + ((d && d.count) || 0) + " 条）", "ok");
    } catch (e) {
        toast("导出失败：" + secErr(e), "error");
    }
}

// ===================================================================
// 36 自定义脱敏规则
// ===================================================================
function openRedactRules() {
    secOpenMask("redactMask");
    loadRedactRules();
}

function closeRedactRules() {
    const m = $("redactMask");
    if (m) m.classList.remove("open");
}

function renderRedactRules(rules) {
    secRedactRulesCache = Array.isArray(rules) ? rules : [];
    const box = $("redactRules");
    if (box) {
        box.innerHTML = secRedactRulesCache.length ? secRedactRulesCache.map(function (r) {
            return '<div class="sec-item"><div class="sec-item-main"><b>' + esc(r.name || r.id) + "</b>" +
                '<span class="badge">' + (r.enabled === false ? "停用" : "启用") + "</span>" +
                "<code class=\"sec-code\">" + esc(r.pattern || "") + "</code>" +
                '<span class="hint">→ ' + esc(r.replacement || "***") + "</span></div>" +
                '<button class="btn-mini" onclick="editRedactRule(' + jsArg(r.id) + ')">编辑</button>' +
                '<button class="btn-mini btn-danger" onclick="deleteRedactRule(' + jsArg(r.id) + ')">删除</button></div>';
        }).join("") : '<div class="dev-empty">还没有自定义规则；默认脱敏集仍然生效。</div>';
    }
    const bin = $("redactBuiltin");
    if (bin) {
        bin.innerHTML = (secRedactBuiltin || []).map(function (b) {
            return '<div class="sec-item"><div class="sec-item-main"><b>' + esc(b.label || b.id) + "</b>" +
                '<span class="hint">' + esc(b.desc || "") + "</span></div></div>";
        }).join("");
    }
}

function resetRedactForm() {
    if ($("redactEditId")) $("redactEditId").value = "";
    if ($("redactName")) $("redactName").value = "";
    if ($("redactPattern")) $("redactPattern").value = "";
    if ($("redactReplacement")) $("redactReplacement").value = "";
    if ($("redactEnabled")) $("redactEnabled").checked = true;
    if ($("redactPreviewOut")) $("redactPreviewOut").textContent = "";
    if ($("redactPreviewHits")) $("redactPreviewHits").textContent = "";
    if ($("redactPreviewInput")) $("redactPreviewInput").value = "";
}

function editRedactRule(id) {
    const r = secRedactRulesCache.find(function (x) { return x.id === id; });
    if (!r) return;
    $("redactEditId").value = r.id;
    $("redactName").value = r.name || "";
    $("redactPattern").value = r.pattern || "";
    $("redactReplacement").value = r.replacement || "***";
    $("redactEnabled").checked = r.enabled !== false;
    onRedactPreviewInput();
}

async function loadRedactRules() {
    const box = $("redactRules");
    if (box) box.innerHTML = '<div class="dev-empty">加载中…</div>';
    try {
        let d = await api("/api/redact/rules");
        d = d || {};
        secRedactBuiltin = d.builtin || [];
        renderRedactRules(d.rules || []);
        const lim = d.limits || {};
        const hint = $("redactHint");
        if (hint && lim.rules) {
            hint.textContent = "自定义规则在默认脱敏之后追加执行，作用于抓包对外输出、审计写入与审计展示；" +
                "最多 " + lim.rules + " 条，正则 ≤" + lim.pattern + " 字符且不能匹配空字符串。";
        }
    } catch (e) {
        if (box) box.innerHTML = '<div class="dev-empty">加载失败：' + esc(secErr(e)) + "</div>";
        toast("加载脱敏规则失败：" + secErr(e), "error");
    }
}

async function saveRedactRule() {
    const body = {
        name: ($("redactName").value || "").trim(),
        pattern: $("redactPattern").value || "",
        replacement: $("redactReplacement").value || "",
        enabled: !!$("redactEnabled").checked,
    };
    const editId = ($("redactEditId").value || "").trim();
    if (editId) body.id = editId;
    try {
        const d = await api("/api/redact/rules", {
            method: "POST", headers: SEC_JSON_HEADERS, body: JSON.stringify(body),
        });
        toast("脱敏规则已保存", "ok");
        if (d && d.rules) renderRedactRules(d.rules);
        resetRedactForm();
        await loadRedactRules();
    } catch (e) {
        toast("保存失败：" + secErr(e), "error");
    }
}

async function deleteRedactRule(id) {
    const r = secRedactRulesCache.find(function (x) { return x.id === id; });
    const ok = await CDMP_SHARED.ask({
        title: "删除脱敏规则",
        message: "确定删除「" + (r ? r.name : id) + "」？删除后该规则不再对新的抓包输出与审计展示生效。",
        okText: "删除", danger: true,
    });
    if (!ok) return;
    try {
        const d = await api("/api/redact/rules/" + encodeURIComponent(id), { method: "DELETE" });
        toast("脱敏规则已删除", "ok");
        if (($("redactEditId").value || "") === id) resetRedactForm();
        renderRedactRules((d && d.rules) || []);
        await loadRedactRules();
    } catch (e) {
        toast("删除失败：" + secErr(e), "error");
    }
}

function onRedactPreviewInput() {
    clearTimeout(secRedactPreviewTimer);
    secRedactPreviewTimer = setTimeout(runRedactPreview, 220);
}

async function runRedactPreview() {
    const input = $("redactPreviewInput");
    const out = $("redactPreviewOut");
    const hits = $("redactPreviewHits");
    if (!input || !out) return;
    const text = input.value || "";
    if (!text.trim()) {
        out.textContent = "";
        if (hits) hits.textContent = "";
        return;
    }
    const mySeq = ++secRedactPreviewSeq;
    try {
        const d = await api("/api/redact/preview", {
            method: "POST", headers: SEC_JSON_HEADERS, body: JSON.stringify({ text: text }),
        });
        if (mySeq !== secRedactPreviewSeq) return;
        out.textContent = (d && d.text) || "";
        if (hits) {
            const arr = (d && d.hits) || [];
            hits.textContent = arr.length
                ? "共替换 " + d.total + " 处：" + arr.map(function (h) { return h.name + " ×" + h.count; }).join("、") +
                  (d.truncated ? "（文本过长，仅预览前 20000 字符）" : "")
                : "未命中任何已启用规则";
        }
    } catch (e) {
        if (mySeq !== secRedactPreviewSeq) return;
        if (hits) hits.textContent = "预览失败：" + secErr(e);
        out.textContent = "";
    }
}
