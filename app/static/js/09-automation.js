/* 第十轮：自动化与脚本扩展（对应 automation_core.py）
 * 事件触发器 / 组合动作模板 / 执行历史 / 批量执行文件载入 / 片段库导入导出 / 录制脚本编辑。
 * 所有弹窗开关与列表渲染挂到全局，供 index.html 内联 onclick 调用。
 */

// ---------------------------------------------------------------------------
// 事件触发器
// ---------------------------------------------------------------------------
let _autoTrigRules = [];
let _autoTrigEdit = "";

// 表单快照：保存回包时若编辑目标或表单内容已变化（切去编辑别的规则 / 改了输入），
// 不能把用户当前草稿清空。
function _autoTrigSnapshot() {
    return JSON.stringify(["trigName", "trigEvent", "trigAction", "trigSid", "trigTid", "trigCool",
        "trigMatchSid", "trigMatchKw", "trigExpr", "trigUrl"].map(id => {
        const el = $(id);
        return el ? el.value : "";
    }));
}
function _autoActSnapshot() {
    return JSON.stringify(["actName", "actSteps"].map(id => {
        const el = $(id);
        return el ? el.value : "";
    }));
}

function openTrig() {
    const m = $("toolMenu");
    if (m) m.classList.remove("open");
    const mask = $("trigMask");
    if (!mask) return;
    mask.classList.add("open");
    loadTriggers();
}
function closeTrig() {
    const mask = $("trigMask");
    if (mask) mask.classList.remove("open");
    _autoTrigReset("保存后规则立即生效；点「测试」可立即执行一次动作");
}
function _autoTrigReset(hintText) {
    _autoTrigEdit = "";
    ["trigName", "trigSid", "trigTid", "trigMatchSid", "trigMatchKw", "trigUrl"].forEach(id => {
        const el = $(id);
        if (el) el.value = "";
    });
    const ex = $("trigExpr");
    if (ex) ex.value = "";
    const hint = $("trigHint");
    if (hint && hintText) hint.textContent = hintText;
}
function _autoTrigLabels(evs) {
    const map = {};
    (evs || []).forEach(e => { map[e.key] = e.label || e.key; });
    return map;
}
function _autoTrigFillEvents(evs) {
    const sel = $("trigEvent");
    if (!sel || !evs || !evs.length) return;
    const cur = sel.value;
    sel.innerHTML = evs.map(e =>
        '<option value="' + esc(e.key) + '" title="' + esc(e.desc || "") + '">' + esc(e.label || e.key) + "</option>"
    ).join("");
    if (cur) sel.value = cur;
}
function loadTriggers() {
    return api("/api/triggers").then(d => {
        _autoTrigRules = d.triggers || [];
        _autoTrigFillEvents(d.events || []);
        _autoRenderTriggers(d.events || []);
    }).catch(e => toast("加载触发器失败: " + e.message, "error"));
}
function _autoRenderTriggers(evs) {
    const el = $("trigList");
    if (!el) return;
    const labels = _autoTrigLabels(evs);
    el.innerHTML = _autoTrigRules.length ? _autoTrigRules.map(r =>
        '<div class="dev-card"><div class="t">' + esc(r.name) +
        (r.enabled === false ? ' <span class="badge">停用</span>' : "") +
        (r.last_status === "error" ? ' <span class="badge" style="color:var(--danger)">动作失败</span>' : "") + "</div>" +
        '<div class="m">' + esc(labels[r.event] || r.event) + " → " + esc(r.action) +
        " · 冷却 " + (Number(r.cooldown_sec) || 0) + " 秒 · 已触发 " + (Number(r.fire_count) || 0) + " 次" +
        (Number(r.cooldown_left) > 0 ? " · 冷却剩余 " + Number(r.cooldown_left) + " 秒" : "") +
        (r.last_error ? "<br>最近错误: " + esc(r.last_error) : "") + "</div>" +
        '<div class="dev-toolbar" style="margin-top:8px">' +
        '<button class="btn-mini" onclick="editTrigger(' + jsArg(r.id) + ')">编辑</button>' +
        '<button class="btn-mini" onclick="testTrigger(' + jsArg(r.id) + ')">测试</button>' +
        '<button class="btn-mini" onclick="deleteTrigger(' + jsArg(r.id) + ')">删除</button>' +
        "</div></div>"
    ).join("") : '<div class="dev-empty">暂无触发规则，填写上方表单后点「保存规则」</div>';
}
function editTrigger(id) {
    const r = _autoTrigRules.find(x => x.id === id);
    if (!r) { toast("规则不存在，可能已被删除", "error"); return; }
    _autoTrigFillEvents(null);
    _autoTrigEdit = id;
    $("trigName").value = r.name || "";
    const ev = $("trigEvent");
    if (ev) ev.value = r.event || "";
    const act = $("trigAction");
    if (act) act.value = r.action || "eval";
    $("trigSid").value = r.sid || "";
    $("trigTid").value = r.tid || "";
    $("trigCool").value = String(Number(r.cooldown_sec) || 0);
    $("trigMatchSid").value = r.match_sid || "";
    $("trigMatchKw").value = r.match_keyword || "";
    $("trigExpr").value = r.expression || "";
    $("trigUrl").value = r.url || "";
    const hint = $("trigHint");
    if (hint) hint.textContent = "正在编辑「" + (r.name || "") + "」，修改后点「保存规则」生效";
}
function saveTrigger() {
    const name = $("trigName").value.trim();
    if (!name) { toast("请输入规则名称"); return; }
    const action = $("trigAction").value;
    const coolRaw = ($("trigCool").value || "").trim();
    const cool = coolRaw === "" ? 60 : parseInt(coolRaw, 10);
    if (isNaN(cool) || cool < 0) { toast("冷却秒数需为 0–86400 的整数"); return; }
    const body = {
        name: name, event: $("trigEvent").value, action: action,
        sid: $("trigSid").value.trim(), tid: $("trigTid").value.trim(),
        cooldown_sec: Math.min(86400, cool),
        match_sid: $("trigMatchSid").value.trim(), match_keyword: $("trigMatchKw").value.trim(),
        expression: $("trigExpr").value, url: $("trigUrl").value.trim(), enabled: true,
    };
    if (action === "eval" && !body.expression.trim()) { toast("执行 JS 需要填写表达式"); return; }
    if (action === "webhook" && !/^https?:\/\//i.test(body.url)) { toast("Webhook 地址需以 http:// 或 https:// 开头"); return; }
    if (_autoTrigEdit) body.id = _autoTrigEdit;
    const editing = !!_autoTrigEdit;
    const editId = _autoTrigEdit;
    const formSnap = _autoTrigSnapshot();
    api("/api/triggers", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) })
        .then(() => {
            toast(editing ? "规则已更新" : "规则已保存", "ok");
            if (_autoTrigEdit === editId && _autoTrigSnapshot() === formSnap) _autoTrigReset("");
            loadTriggers();
        })
        .catch(e => toast("保存失败: " + e.message, "error"));
}
function testTrigger(id) {
    const body = {};
    if (typeof selectedSid === "string" && selectedSid) body.sid = selectedSid;
    const tid = _autoCurrentTid();
    if (tid) body.tid = tid;
    return api("/api/triggers/" + encodeURIComponent(id) + "/test", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    }).then(d => {
        toast(d.ok ? "动作执行成功" : ("动作执行失败: " + (d.error || "未知原因")), d.ok ? "ok" : "error");
        loadTriggers();
    }).catch(e => toast("测试失败: " + e.message, "error"));
}
async function deleteTrigger(id) {
    if (!await ask("确定删除这条触发器规则？删除后不再自动执行。", { title: "删除触发器", okText: "删除", danger: true })) return;
    api("/api/triggers/" + encodeURIComponent(id), { method: "DELETE" })
        .then(() => {
            toast("规则已删除", "ok");
            if (_autoTrigEdit === id) _autoTrigReset("");
            loadTriggers();
        })
        .catch(e => toast("删除失败: " + e.message, "error"));
}
function _autoCurrentTid() {
    try {
        if (typeof castPreferredTid === "string" && castPreferredTid) return castPreferredTid;
        if (typeof castState !== "undefined" && castState && castState.tid) return castState.tid;
    } catch (e) {}
    return "";
}
// 收集当前实例已打开的标签作为动作目标（与定时任务 eval 目标同口径）
function _autoCollectTargets() {
    const out = [];
    let map = {};
    try { if (typeof instances !== "undefined" && instances) map = instances; } catch (e) {}
    for (const i of Object.values(map)) {
        if (!i || !i.sid) continue;
        let tids = [];
        try { tids = JSON.parse(sessionStorage.getItem("tabs_" + i.sid) || "[]"); } catch (e) {}
        let tid = (tids[0] || {}).id || "";
        if (!tid && i.sid === selectedSid) tid = _autoCurrentTid();
        if (tid) out.push({ sid: i.sid, tid: tid });
        if (out.length >= 50) break;
    }
    return out;
}

// ---------------------------------------------------------------------------
// 组合动作模板
// ---------------------------------------------------------------------------
let _autoActTpls = [];
let _autoActEdit = "";

function openAct() {
    const m = $("toolMenu");
    if (m) m.classList.remove("open");
    const mask = $("actMask");
    if (!mask) return;
    mask.classList.add("open");
    loadActTpls();
}
function closeAct() {
    const mask = $("actMask");
    if (mask) mask.classList.remove("open");
    _autoActReset();
}
function _autoActReset() {
    _autoActEdit = "";
    const n = $("actName");
    if (n) n.value = "";
    const s = $("actSteps");
    if (s) s.value = "";
}
function loadActTpls() {
    return api("/api/action-templates").then(d => {
        _autoActTpls = d.templates || [];
        const el = $("actList");
        if (!el) return;
        el.innerHTML = _autoActTpls.length ? _autoActTpls.map(t =>
            '<div class="dev-card"><div class="t">' + esc(t.name) + "</div>" +
            '<div class="m">' + (t.steps || []).length + " 步：" +
            esc((t.steps || []).map(s => s.type + (s.type === "wait" ? "(" + s.ms + "ms)" : "")).join(" → ")) + "</div>" +
            '<div class="dev-toolbar" style="margin-top:8px">' +
            '<button class="btn-mini" onclick="editActTpl(' + jsArg(t.id) + ')">编辑</button>' +
            '<button class="btn-mini" onclick="deleteActTpl(' + jsArg(t.id) + ')">删除</button>' +
            "</div></div>"
        ).join("") : '<div class="dev-empty">暂无组合动作模板</div>';
    }).catch(e => toast("加载动作模板失败: " + e.message, "error"));
}
function editActTpl(id) {
    const t = _autoActTpls.find(x => x.id === id);
    if (!t) { toast("模板不存在，可能已被删除", "error"); return; }
    _autoActEdit = id;
    $("actName").value = t.name || "";
    $("actSteps").value = JSON.stringify(t.steps || [], null, 2);
}
function _autoParseSteps() {
    const raw = ($("actSteps").value || "").trim();
    if (!raw) { toast("请输入步骤 JSON 数组"); return null; }
    let steps;
    try { steps = JSON.parse(raw); } catch (e) { toast("步骤 JSON 解析失败: " + e.message, "error"); return null; }
    if (!Array.isArray(steps) || !steps.length) { toast("步骤必须是非空 JSON 数组", "error"); return null; }
    if (steps.length > 20) { toast("步骤最多 20 个", "error"); return null; }
    return steps;
}
function saveActTemplate() {
    const name = $("actName").value.trim();
    if (!name) { toast("请输入模板名称"); return; }
    const steps = _autoParseSteps();
    if (!steps) return;
    const body = { name: name, steps: steps };
    if (_autoActEdit) body.id = _autoActEdit;
    const editing = !!_autoActEdit;
    const editId = _autoActEdit;
    const formSnap = _autoActSnapshot();
    return api("/api/action-templates", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) })
        .then(() => {
            toast(editing ? "模板已更新" : "模板已保存", "ok");
            if (_autoActEdit === editId && _autoActSnapshot() === formSnap) _autoActReset();
            loadActTpls();
        })
        .catch(e => toast("保存失败: " + e.message, "error"));
}
function deleteActTpl(id) {
    return ask("确定删除这个组合动作模板？", { title: "删除动作模板", okText: "删除", danger: true }).then(yes => {
        if (!yes) return;
        return api("/api/action-templates/" + encodeURIComponent(id), { method: "DELETE" }).then(() => {
            toast("模板已删除", "ok");
            if (_autoActEdit === id) _autoActReset();
            loadActTpls();
        }).catch(e => toast("删除失败: " + e.message, "error"));
    });
}
let _autoActRunning = false;
async function runAct() {
    if (_autoActRunning) { toast("正在执行中，请稍候", "warn"); return; }
    const steps = _autoParseSteps();
    if (!steps) return;
    const targets = _autoCollectTargets();
    if (!targets.length) { toast("没有可执行的目标：请先打开实例并进入标签页", "warn"); return; }
    const box = $("actResult");
    _autoActRunning = true;
    try {
        const d = await api("/api/action-templates/run", {
            method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ steps: steps, targets: targets }),
        }, 70000);
        const results = d.results || [];
        if (box) {
            box.style.display = "block";
            const lines = ["完成 " + (Number(d.ok) || 0) + " / " + results.length + " 个目标 · 耗时 " + (Number(d.duration_ms) || 0) + " ms"];
            results.forEach(r => {
                if (!r.ok) lines.push("· " + String(r.sid || "").slice(0, 8) + " 失败: " + (r.error || "未知错误"));
            });
            box.textContent = lines.join("\n");
        }
        toast(d.fail ? ("部分失败：失败 " + d.fail + " 个目标") : "全部目标执行成功", d.fail ? "warn" : "ok");
    } catch (e) {
        toast("执行失败: " + e.message, "error");
    } finally {
        _autoActRunning = false;
    }
}

// ---------------------------------------------------------------------------
// 执行历史
// ---------------------------------------------------------------------------
let _autoHistRows = [];
let _autoHistTimer = null;
let _autoHistSeq = 0;
const _AUTO_KIND_NAMES = { batch: "批量执行", schedule: "定时任务", action: "组合动作", trigger: "事件触发器" };

function openHist() {
    const m = $("toolMenu");
    if (m) m.classList.remove("open");
    const mask = $("histMask");
    if (!mask) return;
    mask.classList.add("open");
    loadHistory();
}
function closeHist() {
    const mask = $("histMask");
    if (mask) mask.classList.remove("open");
    _autoHistSeq++;
    if (_autoHistTimer) { clearTimeout(_autoHistTimer); _autoHistTimer = null; }
}
function _autoHistStatus(st) {
    if (st === "ok") return "成功";
    if (st === "partial") return "部分失败";
    return "失败";
}
function loadHistory() {
    const kind = $("histKind") ? $("histKind").value : "";
    const q = $("histQ") ? $("histQ").value.trim() : "";
    const qs = "kind=" + encodeURIComponent(kind) + "&limit=100" + (q ? "&q=" + encodeURIComponent(q) : "");
    const seq = ++_autoHistSeq;
    return api("/api/exec-history?" + qs).then(d => {
        if (seq !== _autoHistSeq) return;  // 已有更新的查询/清空，丢弃旧响应
        _autoHistRows = d.rows || [];
        const el = $("histList");
        const cnt = $("histCount");
        if (cnt) cnt.textContent = "显示 " + _autoHistRows.length + " / " + (Number(d.total) || 0) + " 条";
        if (!el) return;
        el.innerHTML = _autoHistRows.length ? _autoHistRows.map(r =>
            '<div class="dev-card"><div class="t">' + esc(r.name || "（未命名）") +
            ' <span class="badge">' + esc(_AUTO_KIND_NAMES[r.kind] || r.kind || "") + "</span>" +
            ' <span class="badge"' + (r.status === "ok" ? "" : ' style="color:var(--danger)"') + ">" +
            esc(_autoHistStatus(r.status)) + "</span></div>" +
            '<div class="m">' + new Date((Number(r.ts) || 0) * 1000).toLocaleString() +
            " · 成功 " + (Number(r.ok) || 0) + " / 失败 " + (Number(r.fail) || 0) +
            " · " + (Number(r.duration_ms) || 0) + " ms" +
            (r.detail ? " · " + esc(r.detail) : "") +
            (r.error ? "<br>错误: " + esc(r.error) : "") + "</div></div>"
        ).join("") : '<div class="dev-empty">暂无执行记录</div>';
    }).catch(e => { if (seq === _autoHistSeq) toast("加载执行历史失败: " + e.message, "error"); });
}
function onHistSearch() {
    _autoHistSeq++;  // 条件一变立即让在途查询失效，不等防抖
    if (_autoHistTimer) clearTimeout(_autoHistTimer);
    _autoHistTimer = setTimeout(() => { _autoHistTimer = null; loadHistory(); }, 220);
}
async function clearHistory() {
    const kind = $("histKind") ? $("histKind").value : "";
    const tip = kind ? ("确定清空「" + (_AUTO_KIND_NAMES[kind] || kind) + "」类型的执行历史？") : "确定清空全部执行历史？清空后无法恢复。";
    if (!await ask(tip, { title: "清空执行历史", okText: "清空", danger: true })) return;
    try {
        await api("/api/exec-history?kind=" + encodeURIComponent(kind), { method: "DELETE" });
        _autoHistSeq++;  // 清空前的在途查询不得把旧记录刷回来
        toast("执行历史已清空", "ok");
        loadHistory();
    } catch (e) { toast("清空失败: " + e.message, "error"); }
}

// ---------------------------------------------------------------------------
// 批量执行：从本地 .js 文件载入代码（≤200KB，不自动执行）
// ---------------------------------------------------------------------------
let _autoBatchSeq = 0;
function loadBatchFile(input) {
    const f = input && input.files && input.files[0];
    if (!f) return;
    const seq = ++_autoBatchSeq;  // 后选的文件优先；先选的文件晚读完不得覆盖
    const hint = $("batchFileName");
    const done = (text, okMsg) => {
        if (seq !== _autoBatchSeq) return;
        const codeEl = $("batchCode");
        if (codeEl) codeEl.value = text;
        if (hint) hint.textContent = "已载入 " + f.name + "（" + f.size + " 字节），确认内容后再点「执行」";
        toast(okMsg, "ok");
    };
    if (f.size > 200 * 1024) {
        toast("文件超过 200KB 上限，未载入，已保留原脚本", "error");
        if (hint) hint.textContent = "文件过大（" + f.size + " 字节），上限 200KB，已保留原脚本";
        input.value = "";
        return;
    }
    const reader = new FileReader();
    reader.onload = () => done(String(reader.result || ""), "已载入脚本文件");
    reader.onerror = () => {
        if (seq !== _autoBatchSeq) return;
        toast("读取文件失败，已保留原脚本", "error");
        if (hint) hint.textContent = "读取 " + f.name + " 失败，已保留原脚本";
    };
    reader.readAsText(f);
    input.value = "";
}

// ---------------------------------------------------------------------------
// 片段库：导出 JSON / 导入合并
// ---------------------------------------------------------------------------
function exportSnippets() {
    return api("/api/snippets/export").then(d => {
        const text = JSON.stringify(d, null, 2);
        const name = "cdp-snippets-" + new Date().toISOString().slice(0, 10) + ".json";
        try {
            const blob = new Blob([text], { type: "application/json" });
            const url = URL.createObjectURL(blob);
            const a = document.createElement("a");
            a.href = url; a.download = name;
            document.body.appendChild(a); a.click(); a.remove();
            setTimeout(() => { try { URL.revokeObjectURL(url); } catch (e) {} }, 1000);
            toast("已导出 " + (d.snippets || []).length + " 条片段", "ok");
        } catch (e) {
            toast("当前环境不支持文件下载，无法导出", "error");
        }
    }).catch(e => toast("导出失败: " + e.message, "error"));
}
function importSnippetsFile(input) {
    const f = input && input.files && input.files[0];
    if (!f) return;
    const reader = new FileReader();
    reader.onload = () => {
        let data;
        try { data = JSON.parse(String(reader.result || "")); } catch (e) {
            toast("不是有效的 JSON 文件，导入未执行", "error");
            return;
        }
        if (!data || typeof data !== "object" || !Array.isArray(data.snippets)) {
            toast("文件缺少 snippets 数组（应为片段库导出文件）", "error");
            return;
        }
        api("/api/snippets/import", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(data) })
            .then(d => {
                toast("导入完成：新增 " + (d.added || 0) + " / 更新 " + (d.updated || 0) + " / 跳过 " + (d.skipped || 0), "ok");
                if (typeof loadSnippets === "function") loadSnippets();
            })
            .catch(e => toast("导入失败: " + e.message, "error"));
    };
    reader.onerror = () => toast("读取文件失败", "error");
    reader.readAsText(f);
    input.value = "";
}

// ---------------------------------------------------------------------------
// 录制脚本编辑（修改名称 / 按键 / 坐标 / 每步等待，删除与调序）
// ---------------------------------------------------------------------------
let _autoRec = null;

function editRecording(id) {
    api("/api/recordings").then(d => {
        const r = (d.recordings || []).find(x => x.id === id);
        if (!r) { toast("录制不存在，可能已被删除", "error"); return; }
        _autoRec = { id: r.id, name: r.name || "", events: (r.events || []).map(e => Object.assign({}, e)) };
        const mask = $("recEditMask");
        if (!mask) return;
        const nameEl = $("recEditName");
        if (nameEl) nameEl.value = _autoRec.name;
        const dk = $("recEditDelay");
        if (dk) dk.value = "150";
        mask.classList.add("open");
        _autoRecRender();
    }).catch(e => toast("加载录制失败: " + e.message, "error"));
}
function closeRecEdit() {
    const mask = $("recEditMask");
    if (mask) mask.classList.remove("open");
    _autoRec = null;
}
function _autoRecDelayOf(e) {
    return (typeof e.delay === "number" && isFinite(e.delay)) ? Math.max(0, Math.min(60000, Math.round(e.delay))) : 150;
}
function _autoRecRender() {
    const el = $("recEditList");
    const hint = $("recEditHint");
    if (!el || !_autoRec) return;
    const evs = _autoRec.events;
    let clicks = 0, keys = 0;
    const rowStyle = 'style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;padding:4px 0"';
    el.innerHTML = evs.length ? evs.map((e, i) => {
        const delay = _autoRecDelayOf(e);
        const btns = '<button class="btn-mini" onclick="_autoRecMove(' + i + ',-1)">上移</button>' +
            '<button class="btn-mini" onclick="_autoRecMove(' + i + ',1)">下移</button>' +
            '<button class="btn-mini" onclick="_autoRecDel(' + i + ')">删除</button>';
        const delayInput = '等待 <input type="number" min="0" max="60000" value="' + delay +
            '" style="width:84px" onchange="_autoRecSet(' + i + ",'delay',this)\"> ms ";
        if (e.t === "click") {
            clicks++;
            return "<div " + rowStyle + '><span class="badge">' + (i + 1) + " 点击</span>" +
                ' x <input type="number" min="0" max="100000" value="' + (parseInt(e.x, 10) || 0) +
                '" style="width:80px" onchange="_autoRecSet(' + i + ",'x',this)\">" +
                ' y <input type="number" min="0" max="100000" value="' + (parseInt(e.y, 10) || 0) +
                '" style="width:80px" onchange="_autoRecSet(' + i + ",'y',this)\"> " +
                delayInput + btns + "</div>";
        }
        keys++;
        return "<div " + rowStyle + '><span class="badge">' + (i + 1) + " 按键</span>" +
            ' 键 <input type="text" maxlength="40" value="' + esc(e.key || "") +
            '" style="width:120px" onchange="_autoRecSet(' + i + ",'key',this)\"> " +
            delayInput + btns + "</div>";
    }).join("") : '<div class="dev-empty">暂无步骤，可用上方按钮添加点击或按键</div>';
    if (hint) hint.textContent = "共 " + evs.length + " 步：点击 " + clicks + " 次、按键 " + keys + " 次";
}
// 原地更新输入值，不重建整张表：按 Tab / 点相邻按钮时不会因 DOM 被替换而丢焦点。
function _autoRecSet(i, field, el) {
    if (!_autoRec || !_autoRec.events[i]) return;
    const e = _autoRec.events[i];
    // 新调用传 input 元素（原地回写值，保留焦点）；旧调用传原始值字符串也兼容。
    const hasEl = !!el && typeof el === "object" && "value" in el;
    const val = hasEl ? el.value : (el == null ? "" : String(el));
    const show = (v) => { if (hasEl) el.value = String(v); };
    if (field === "delay") {
        const n = parseInt(val, 10);
        e.delay = (isNaN(n) || n < 0) ? 150 : Math.min(60000, n);
        show(e.delay);
    } else if (field === "key") {
        const k = String(val || "").trim().slice(0, 40);
        if (!k) {
            toast("按键内容不能为空，已还原", "warn");
            show(e.key || "Enter");
            if (!hasEl) _autoRecRender();
            return;
        }
        e.key = k;
        show(k);
    } else if (field === "x" || field === "y") {
        const n = parseInt(val, 10);
        e[field] = (isNaN(n) || n < 0) ? 0 : Math.min(100000, n);
        // 坐标被手工修改后，归一化比例按录制时的视口尺寸重算；没有视口信息则丢弃比例，按像素回放
        const vw = parseInt(e.vw, 10) || 0, vh = parseInt(e.vh, 10) || 0;
        if (field === "x") { if (vw > 0) e.nx = Math.max(0, Math.min(1, e.x / vw)); else delete e.nx; }
        else { if (vh > 0) e.ny = Math.max(0, Math.min(1, e.y / vh)); else delete e.ny; }
        show(e[field]);
    }
    // 旧式调用（直接传值、无元素）沿用整表重绘，保证既有行为与测试契约
    if (!hasEl) _autoRecRender();
}
function _autoRecMove(i, dir) {
    if (!_autoRec) return;
    const evs = _autoRec.events;
    const j = i + dir;
    if (i < 0 || i >= evs.length || j < 0 || j >= evs.length) return;
    const tmp = evs[i]; evs[i] = evs[j]; evs[j] = tmp;
    _autoRecRender();
}
function _autoRecDel(i) {
    if (!_autoRec) return;
    if (i < 0 || i >= _autoRec.events.length) return;
    _autoRec.events.splice(i, 1);
    _autoRecRender();
}
function recEditAdd(type) {
    if (!_autoRec) return;
    if (_autoRec.events.length >= 500) { toast("最多 500 步，不能再添加", "warn"); return; }
    const dEl = $("recEditDelay");
    let d = dEl ? parseInt(dEl.value, 10) : 150;
    if (isNaN(d) || d < 0) d = 150;
    d = Math.min(60000, d);
    if (type === "key") _autoRec.events.push({ t: "key", key: "Enter", delay: d });
    else _autoRec.events.push({ t: "click", x: 0, y: 0, delay: d });
    _autoRecRender();
}
function saveRecEdit() {
    if (!_autoRec) return;
    const nameEl = $("recEditName");
    const name = ((nameEl && nameEl.value) || "").trim() || _autoRec.name || "未命名录制";
    if (!_autoRec.events.length) { toast("至少保留一个步骤，或取消后删除这段录制", "warn"); return; }
    const events = _autoRec.events.map(e => Object.assign({}, e));
    return api("/api/recordings", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ id: _autoRec.id, name: name, events: events }),
    }).then(() => {
        toast("录制已更新", "ok");
        closeRecEdit();
        if (typeof loadRecordings === "function") loadRecordings();
    }).catch(e => toast("保存失败: " + e.message, "error"));
}
