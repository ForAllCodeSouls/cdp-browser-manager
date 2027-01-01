        // UI 主动激活标签后短暂屏蔽「按浏览器前台校正导航条」，
        // 避免轮询中已在途的旧 active 响应把刚切换的标签抢回去。
        function noteCastActivate(sid) {
            castActivatePending = { sid: sid, until: Date.now() + 3000 };
        }
        function castActivatePendingFor(sid) {
            return !!castActivatePending && castActivatePending.sid === sid &&
                Date.now() < castActivatePending.until;
        }

        // 清帧重连：默认保留用户当前所在标签（castPreferredTid 注释承诺「清帧时保留」）。
        // 只有实例被销毁（新建/停止）时才传 clearTid=true 彻底清空。
        function resetFrameState(clearTid = false) {
            frameSid = null;
            castState = null;
            if (clearTid) castPreferredTid = "";
            $("castBar").className = "castbar";
            applyScreenLock();
        }

        function isHeadless(i) {
            return !!i && (i.browser_mode === "headless" || i.browser_mode === "headless-new");
        }

        function effectiveMode(i) {
            if (!i) return CDMP_CONST.PREVIEW_VNC;
            // 完整内核默认 VNC 整窗（可见浏览器标签栏/地址栏），但尊重用户上次选择：
            // settings.preview 存 localStorage，选过 cast 就用 cast，否则用 vnc。
            // CDP screencast 协议上只能抓网页视口，抓不到浏览器自身的标签栏/地址栏。
            // 无头实例没有 X11 / VNC 服务，只能用 CDP 抓屏（仅网页视口，客观限制）。
            if (isHeadless(i)) return CDMP_CONST.PREVIEW_CAST;
            return settings.preview === CDMP_CONST.PREVIEW_CAST ? CDMP_CONST.PREVIEW_CAST : CDMP_CONST.PREVIEW_VNC;
        }

        function setPreview(mode) {
            const sel = selectedSid ? instances[selectedSid] : null;
            // 无头实例没有 VNC 服务，不允许切到 VNC。
            if (mode === CDMP_CONST.PREVIEW_VNC && isHeadless(sel)) {
                toast("无头实例没有 VNC 服务，只能用抓屏（仅网页视口）", "error");
                return;
            }
            // 记住用户选择：完整内核可在 VNC 整窗 / CDP 抓屏之间切换，
            // 保存后成为下次打开的默认模式。
            settings.preview = mode;
            try { localStorage.setItem(SETTINGS_KEY, JSON.stringify(settings)); } catch (e) {}
            resetFrameState();
            render();
        }

        // 全局画质档位切换：对所有实例生效，切换后重连画面让 VNC/抓屏都按新档位生效。
        const QUALITY_LABELS = { low: "省流", medium: "均衡", high: "高清" };
        // 抓屏方式：Cast = startScreencast 变化推帧（静止补帧）；Snap = 定时 captureScreenshot。
        const CAPTURE_LABELS = { cast: "Cast", snap: "Snap" };
        // Snap 定时抓图间隔三档：快 0.2s / 标准 0.5s / 省 1s。
        const SNAP_RATE_LABELS = { fast: "快", normal: "标准", eco: "省" };
        // VNC 刷新档（容器内 x11vnc 采集节流，仅完整内核）。全局统一、随时可改：
        // 切换时对所有主机所有运行实例热改，并持久化到服务端，新建实例也沿用。
        const VNC_REFRESH_LABELS = { standard: "标准", fast: "快速", ultra: "极速" };
        // 按「画面模式 + 画质档位 + 抓屏方式」给出一句建议，帮用户快速判断当前组合是否合适。
        function qualityHint(mode, q, captureMode, snapRate) {
            const rateText = { fast: "0.2 秒", normal: "0.5 秒", eco: "1 秒" }[snapRate] || "0.5 秒";
            if (mode === CDMP_CONST.PREVIEW_CAST && captureMode === CDMP_CONST.CAPTURE_SNAP) {
                return "仅网页内容 · 定时抓图每 " + rateText + "，不依赖变化推帧";
            }
            if (mode === CDMP_CONST.PREVIEW_CAST && captureMode === CDMP_CONST.CAPTURE_CAST) {
                return "仅网页内容 · 变化推帧 + 每 " + rateText + " 保底抓帧，静止页不冻结";
            }
            const byMode = {
                cast: {
                    low: "仅网页内容 · 低清省流量，帧率与其它档一致",
                    medium: "仅网页内容 · 变化推帧，流畅清晰均衡（推荐）",
                    high: "仅网页内容 · 最清晰但流量大，网络好时用",
                },
                vnc: {
                    low: "完整桌面含地址栏 · 省流量但画质偏低",
                    medium: "完整桌面含地址栏 · 清晰流畅兼顾（推荐）",
                    high: "完整桌面含地址栏 · 最清晰但流量大",
                },
            };
            return (byMode[mode] || byMode.cast)[q] || "";
        }
        function setQuality(q) {
            if (!CDMP_CONST.QUALITY_VALUES.includes(q)) return;
            if (settings.quality === q) return;
            settings.quality = q;
            try { localStorage.setItem(SETTINGS_KEY, JSON.stringify(settings)); } catch (e) {}
            resetFrameState();
            render();
            toast("画质已切换为" + (QUALITY_LABELS[q] || q) + "，画面重新连接", "ok");
        }
        // 抓屏方式切换：全局保存，切换后重连画面。Cast 变化推帧；Snap 定时截图。
        function setCaptureMode(m) {
            if (!(m in CAPTURE_LABELS)) return;
            if (settings.captureMode === m) return;
            settings.captureMode = m;
            try { localStorage.setItem(SETTINGS_KEY, JSON.stringify(settings)); } catch (e) {}
            resetFrameState();
            render();
            toast("抓屏方式已切到 " + m.toUpperCase() + "，画面重新连接", "ok");
        }
        // Snap 间隔档：只在 Snap 模式下有意义，同样全局保存并重连。
        function setSnapRate(r) {
            if (!(r in SNAP_RATE_LABELS)) return;
            if (settings.snapRate === r) return;
            settings.snapRate = r;
            try { localStorage.setItem(SETTINGS_KEY, JSON.stringify(settings)); } catch (e) {}
            resetFrameState();
            render();
            toast("Snap 抓图间隔已切到「" + SNAP_RATE_LABELS[r] + "」，画面重新连接", "ok");
        }

        // 全局 VNC 刷新档：本机 + 所有已接入远端主机一起切换，服务端持久化。
        // 通过 x11vnc -R 热改运行中的实例，无需重建、画面不中断。
        async function setVncRefresh(key) {
            if (!(key in VNC_REFRESH_LABELS)) return;
            const prev = vncRefresh;
            vncRefresh = key;
            render();
            const results = [];
            let anyOk = false;
            const targets = [{ id: CDMP_CONST.HOST_LOCAL, name: "本机" }].concat(
                hosts.filter(h => h.id && h.id !== CDMP_CONST.HOST_LOCAL)
            );
            for (const h of targets) {
                const url = h.id === CDMP_CONST.HOST_LOCAL
                    ? "/api/vnc-refresh"
                    : "/remote/" + encodeURIComponent(h.id) + "/api/vnc-refresh";
                try {
                    const r = await api(url, {
                        method: "POST",
                        headers: { "Content-Type": "application/json" },
                        body: JSON.stringify({ refresh: key }),
                    });
                    anyOk = true;
                    const n = (r.applied || []).length;
                    const bad = (r.failed || []).length;
                    results.push(h.name + "：" + n + " 个生效" + (bad ? "（" + bad + " 个失败）" : ""));
                } catch (e) {
                    results.push(h.name + "：失败（" + e.message + "）");
                }
            }
            if (!anyOk) {
                vncRefresh = prev;
                render();
                toast("VNC 刷新切换失败：" + results.join("；"), "error");
            } else {
                toast("VNC 刷新已切到「" + VNC_REFRESH_LABELS[key] + "」 · " + results.join("；"), "ok");
            }
        }

        // 页面首次加载后从服务端同步全局档位（面板换浏览器也能读到同一档）。
        async function loadVncRefresh() {
            try {
                const r = await api("/api/vnc-refresh");
                if (r && r.refresh && r.refresh !== vncRefresh) {
                    vncRefresh = r.refresh;
                    render();
                }
            } catch (e) {}
        }

        // ---- 启动层伪装开关 ----
        // 两种启动器都生效（chrome 直接启动 / pydoll），落地方式由容器内的 start.sh
        // 按启动器决定，外部表现一致：WebRTC 防泄漏 + DNT + zh-CN 语言偏好。
        // 勾选状态记在 localStorage：这是「上次选过的状态」，与本次创建是否成功无关。
        const STEALTH_KEY = CDMP_CONST.STORAGE.launcherStealth;
        function readStealthPref() {
            try { return localStorage.getItem(STEALTH_KEY) === "1"; } catch (e) { return false; }
        }
        function writeStealthPref(on) {
            try { localStorage.setItem(STEALTH_KEY, on ? "1" : "0"); } catch (e) {}
        }
        function onStealthChange() {
            const box = $("createStealth");
            if (box) writeStealthPref(box.checked);
        }

        // ---- 时区选择 ----
        // 启动层注入 TZ 环境变量，范围与后端 normalize_timezone 同口径（IANA 名）。
        // 同伪装一样记在 localStorage：下次打开新建弹窗沿用上次的选择。
        const TZ_KEY = CDMP_CONST.STORAGE.createTimezone;
        const TZ_RE = /^[A-Za-z0-9_+-]+(\/[A-Za-z0-9_+-]+){0,2}$/;
        function tzValid(v) {
            const tz = String(v || "").trim();
            return !tz || (tz.length <= 48 && tz.indexOf("..") < 0 && tz.charAt(0) !== "/" && TZ_RE.test(tz));
        }
        function readTimezonePref() {
            try {
                const v = localStorage.getItem(TZ_KEY) || "";
                return tzValid(v) ? v : "";
            } catch (e) { return ""; }
        }
        function writeTimezonePref(v) {
            try { localStorage.setItem(TZ_KEY, tzValid(v) ? String(v || "").trim() : ""); } catch (e) {}
        }
        function onTimezoneChange() {
            const sel = $("createTimezone");
            if (sel) writeTimezonePref(sel.value);
        }

        // ---- 按主机差异化默认（清单 30）----
        // hostPrefs[host] = {engine, launcher, stealth, timezone}：打开新建弹窗或切换
        // 目标主机时自动套用；未设置时沿用全局上次选择，不改变既有行为。
        function applyHostPrefsToCreate(host) {
            const hid = host || CDMP_CONST.HOST_LOCAL;
            const p = (hostPrefs && hostPrefs[hid]) || null;
            if (p) {
                if (p.engine && $("createBrowser")) {
                    const has = Array.prototype.some.call($("createBrowser").options || [],
                        o => o.value === p.engine);
                    if (has) $("createBrowser").value = p.engine;
                }
                if (p.launcher && $("createLauncher")) {
                    const has = Array.prototype.some.call($("createLauncher").options || [],
                        o => o.value === p.launcher);
                    if (has) $("createLauncher").value = p.launcher;
                }
                if (typeof p.stealth === "boolean" && $("createStealth")) {
                    $("createStealth").checked = p.stealth;
                }
                if (typeof p.timezone === "string" && $("createTimezone") && tzValid(p.timezone)) {
                    const has = Array.prototype.some.call($("createTimezone").options || [],
                        o => o.value === p.timezone);
                    $("createTimezone").value = has ? p.timezone : "";
                }
            }
            updateHostPrefHint(hid);
            updateCreateAdvState();
        }
        function updateHostPrefHint(host) {
            const el = $("hostPrefHint");
            if (!el) return;
            const hid = host || ($("createHost") ? $("createHost").value : CDMP_CONST.HOST_LOCAL);
            const p = hostPrefs && hostPrefs[hid];
            if (p) {
                const parts = [];
                if (p.engine) parts.push("内核 " + p.engine);
                if (p.launcher) parts.push("启动器 " + p.launcher);
                if (typeof p.stealth === "boolean") parts.push("伪装 " + (p.stealth ? "开" : "关"));
                if (p.timezone) parts.push("时区 " + p.timezone);
                el.textContent = "该主机已设置默认：" + (parts.join(" · ") || "（空）") + "。切换主机时自动套用。";
            } else {
                el.textContent = "该主机未设置差异化默认，沿用全局上次选择。可把当前选项记为该主机默认。";
            }
        }
        function onCreateHostChange() {
            applyHostPrefsToCreate($("createHost") ? $("createHost").value : CDMP_CONST.HOST_LOCAL);
            refreshReuseOptions();
        }
        function saveHostPrefFromCreate() {
            const hid = $("createHost") ? $("createHost").value : CDMP_CONST.HOST_LOCAL;
            const tzRaw = $("createTimezone") ? $("createTimezone").value : "";
            const item = {
                engine: $("createBrowser") ? $("createBrowser").value : "full",
                launcher: $("createLauncher") ? $("createLauncher").value : "chrome",
                stealth: !!($("createStealth") && $("createStealth").checked),
                timezone: tzValid(tzRaw) ? tzRaw : "",
            };
            hostPrefs = Object.assign({}, hostPrefs || {});
            hostPrefs[hid] = item;
            if (typeof saveHostPrefs === "function") saveHostPrefs();
            pushPrefs();
            updateHostPrefHint(hid);
            toast("已记住「" + (hid === CDMP_CONST.HOST_LOCAL ? "本机" : hid) + "」的新建默认选项", "ok");
        }
        function clearHostPrefForCreate() {
            const hid = $("createHost") ? $("createHost").value : CDMP_CONST.HOST_LOCAL;
            if (!hostPrefs || !hostPrefs[hid]) { toast("该主机没有差异化默认"); return; }
            hostPrefs = Object.assign({}, hostPrefs || {});
            delete hostPrefs[hid];
            if (typeof saveHostPrefs === "function") saveHostPrefs();
            pushPrefs();
            // 清除后回到全局上次选择，而不是保留刚被覆盖的表单值。
            const stealthBox = $("createStealth");
            if (stealthBox) stealthBox.checked = readStealthPref();
            const tzSel = $("createTimezone");
            if (tzSel) {
                const want = readTimezonePref();
                const has = Array.prototype.some.call(tzSel.options || [], o => o.value === want);
                tzSel.value = has ? want : "";
            }
            updateHostPrefHint(hid);
            toast("已清除该主机的差异化默认", "ok");
        }

        // ---- 新建实例弹窗 ----
        // 从哪个分组点 +，就只能建哪类实例：temp=临时目录；persist=持久目录（新建或复用）。
        function openCreate(group) {
            if (busy) return;
            const persist = group === "persist";
            $("createTitle").textContent = persist ? "新建持久实例" : "新建临时实例";
            $("modeRow").style.display = persist ? "block" : "none";
            // 持久组禁用并隐藏「临时目录」选项，防止从持久组建出临时实例。
            const eph = $("createModeEphemeral");
            eph.hidden = persist;
            eph.disabled = persist;
            if (persist) {
                if ($("createMode").value === "ephemeral") $("createMode").value = "new";
                $("createGroupHint").style.display = "none";
                $("createFoot").textContent =
                    "持久目录以 Docker Volume 存在宿主机上，删除实例不会清除；需到左侧「持久目录」点删除。";
            } else {
                $("createMode").value = "ephemeral";
                $("createGroupHint").style.display = "block";
                $("createGroupHintText").textContent =
                    "临时实例使用临时目录，停止后浏览器数据自动清理；想保存登录态请到「持久实例」分组点 + 新建。";
                $("createFoot").textContent = "临时实例停止后数据自动清理，不会留下持久目录。";
            }
            onModeChange();
            // 每次打开都回填上次勾选的状态（两种启动器共用同一个记忆）。
            const stealthBox = $("createStealth");
            if (stealthBox) stealthBox.checked = readStealthPref();
            // 时区下拉回填上次选择；存的值不在当前选项里（旧版本/被篡改）时回落默认项。
            const tzSel = $("createTimezone");
            if (tzSel) {
                const wantTz = readTimezonePref();
                const has = Array.prototype.some.call(tzSel.options || [], o => o.value === wantTz);
                tzSel.value = has ? wantTz : "";
            }
            // 目标主机若配置了差异化默认，覆盖上面的全局上次选择。
            applyHostPrefsToCreate($("createHost") ? $("createHost").value : CDMP_CONST.HOST_LOCAL);
            // 每次打开都收起「更多设置」，首屏只留主流程；已改过的项在标题右侧给摘要。
            const adv = $("createAdvanced");
            if (adv) {
                if (!adv._bound) {
                    adv._bound = true;
                    // 高级项里的下拉/复选框/输入变化时实时刷新摘要（程序赋值不触发事件，
                    // 打开弹窗时由 applyHostPrefsToCreate 末尾统一刷新一次）。
                    adv.addEventListener("change", updateCreateAdvState);
                    adv.addEventListener("input", updateCreateAdvState);
                }
                adv.open = false;
            }
            updateCreateAdvState();
            $("createMask").classList.add("open");
        }
        // 「更多设置」标题右侧的状态摘要：默认显示「默认」，改过任一高级项就列出改了哪些。
        function updateCreateAdvState() {
            const el = $("createAdvState");
            if (!el) return;
            const items = [];
            const launcher = $("createLauncher") ? $("createLauncher").value : "chrome";
            if (launcher && launcher !== "chrome") items.push("pydoll");
            if ($("createStealth") && $("createStealth").checked) items.push("启动层伪装");
            const tz = $("createTimezone") ? String($("createTimezone").value || "") : "";
            if (tz) items.push(tz);
            const proxy = $("createProxy") ? String($("createProxy").value || "").trim() : "";
            if (proxy) items.push("代理");
            el.textContent = items.length ? "已设：" + items.join(" · ") : "默认";
            el.classList.toggle("on", items.length > 0);
        }
        function closeCreate() { $("createMask").classList.remove("open"); }
        function onModeChange() {
            const mode = $("createMode").value;
            $("nameRow").style.display = mode === "new" ? "block" : "none";
            $("reuseRow").style.display = mode === "reuse" ? "block" : "none";
            if (mode === "new") checkCreateName();
            else {
                const btn = $("btnConfirmCreate");
                if (btn) btn.disabled = false;
            }
            if (mode === "reuse") refreshReuseOptions();
        }
        // 「复用已有持久目录」的下拉必须跟随目标主机：选了远端主机就该列那台主机
        // 自己的目录（后端转发创建时会由远端 manager 挂它宿主机上的卷），否则用户
        // 选远程后这里永远是本机列表，本机又没有目录就显示「无可用目录」。
        async function refreshReuseOptions() {
            const host = $("createHost") ? $("createHost").value : CDMP_CONST.HOST_LOCAL;
            const hint = $("reuseHint");
            let pool;
            if (host === CDMP_CONST.HOST_LOCAL) {
                pool = profiles.filter(p => !p.used_by);
                hint.textContent = "被运行中实例占用的目录不会出现在列表里。";
            } else {
                // 远端目录每 60 秒刷新，首次打开或刚切主机时可能还没拉到，主动拉一次。
                if (!remoteProfiles.some(p => p.host === host)) {
                    hint.textContent = "正在读取该主机的目录…";
                    await loadRemoteProfiles();
                }
                const hName = ((hosts || []).find(h => h.id === host) || {}).name || host;
                pool = remoteProfiles.filter(p => p.host === host && !p.used_by);
                hint.textContent = "列出远端主机「" + hName + "」上的空闲目录；被占用或不连通的不会列出。";
            }
            const opts = pool.map(p =>
                '<option value="' + esc(p.name) + '">' + esc(p.name) + '</option>'
            ).join("");
            // R3-06：容器整体是用户数据，仅这条静态 fallback 用显式 key 翻译。
            $("reuseName").innerHTML = opts || '<option value="" data-i18n="（无可用目录）">（无可用目录）</option>';
        }

        // 与后端 valid_profile_name 同口径：除白名单外，首尾不能是 "." / "-"。
        // 后端 profile_volume_name() 会 strip 首尾的 ".-"，所以 "prof1"、"prof1."、
        // "prof1-" 会派生出同一个 volume；前端若放行，两个实例就挂同一 user-data-dir
        // （SingletonLock 冲突、写坏 Cookie），必须在提交前拦住。
        const PROFILE_NAME_RE = /^[A-Za-z0-9_.-]{1,48}$/;
        const PROFILE_NAME_MSG = "目录名 1-48 位，只能用字母、数字、下划线、点和短横线，且首尾不能是点或短横线";
        function profileNameOk(name) {
            return PROFILE_NAME_RE.test(name) && !/^[.-]/.test(name) && !/[.-]$/.test(name);
        }

        // 新建持久目录名即时校验：以前只有提交后 toast，3.2 秒就消失，
        // 用户要反复试错；这里与导入目录保持同样的行内反馈。
        function checkCreateName() {
            const box = $("createName");
            const hint = $("createNameHint");
            const btn = $("btnConfirmCreate");
            if (!box || !hint || !btn) return true;
            const name = box.value.trim();
            let msg = "";
            if (!name) msg = "请填写目录名称。";
            else if (!profileNameOk(name)) {
                msg = PROFILE_NAME_MSG + "。";
            }
            hint.textContent = msg || "名称可用 · 同名目录会被复用";
            hint.className = msg ? "hint error" : "hint ok";
            btn.disabled = !!msg;
            return !msg;
        }

        async function confirmCreate() {
            if (busy) return;
            const mode = $("createMode").value;
            let profileMode = "ephemeral";
            let profileName = "";
            if (mode === "new") {
                profileMode = "persistent";
                profileName = $("createName").value.trim();
                if (!profileName) { toast("请填写目录名称", "error"); return; }
                if (!profileNameOk(profileName)) {
                    toast(PROFILE_NAME_MSG, "error");
                    return;
                }
            } else if (mode === "reuse") {
                profileMode = "persistent";
                profileName = $("reuseName").value;
                if (!profileName) { toast("没有可复用的目录，请先新建持久目录", "error"); return; }
            }
            const browserMode = $("createBrowser").value;
            // 启动器只影响容器内谁拉起 chrome；老索引页可能没有这个下拉，兜底 chrome。
            const browserLauncher = $("createLauncher") ? $("createLauncher").value : "chrome";
            // 伪装与启动器无关：两种启动器都由 start.sh 落地，老索引页没有复选框时落到 false。
            const wantStealth = !!($("createStealth") && $("createStealth").checked);
            // 时区：只接受合法 IANA 名，非法值按「跟随容器默认」处理；记住本次选择。
            const tzRaw = $("createTimezone") ? $("createTimezone").value : "";
            const wantTz = tzValid(tzRaw) ? String(tzRaw || "").trim() : "";
            writeTimezonePref(wantTz);
            const createHost = $("createHost") ? $("createHost").value : CDMP_CONST.HOST_LOCAL;
            setBusy(true);
            const btn = $("btnConfirmCreate");
            const original = btn.textContent;
            const wasDisabled = btn.disabled;
            btn.disabled = true;  // 提交期间置灰，避免连点；finally 恢复
            try {
                // 复用持久目录前实时复核占用：下拉里的 used_by 是 60 秒缓存，
                // 这期间对应主机可能刚启动了占用该目录的实例。后端创建时也会
                // 挡 409，但前端先拦下能给出更明确的提示，不用白跑一趟。
                if (profileMode === "persistent") {
                    try {
                        const listUrl = createHost !== CDMP_CONST.HOST_LOCAL
                            ? "/remote/" + encodeURIComponent(createHost) + "/api/profiles"
                            : "/api/profiles";
                        const check = await api(listUrl, {}, 10000);
                        const cur = (check.profiles || []).find(p => p.name === profileName);
                        if (cur && cur.used_by) {
                            toast((createHost !== CDMP_CONST.HOST_LOCAL ? "远端主机 " + createHost + " 的" : "") +
                                "实例 " + String(cur.used_by).slice(0, 8) +
                                " 正在使用该目录，请先停止实例再复用", "error");
                            return;
                        }
                    } catch (e) {
                        // 复核失败不阻止创建：后端 start_browser_instance 在锁内
                        // 仍会用实例表挡 409，作为最后一道防线。
                    }
                }
                btn.textContent = "启动中…";
                toast("正在创建实例，界面将立即返回，画面在后台自动连接…");
                // 后端不再空等 CDP 就绪：容器创建成功即返回，通常 1-2 秒。
                const data = await api(
                    "/instance/new",
                    {
                        method: "POST",
                        headers: { "Content-Type": "application/json" },
                        body: JSON.stringify({
                            profile_mode: profileMode,
                            profile_name: profileName,
                            browser_mode: browserMode,
                            browser_launcher: browserLauncher,
                            browser_stealth: wantStealth,
                            timezone: wantTz,
                            // VNC 刷新档全局统一，服务端用持久化的档位创建，不再随请求传。
                            host: createHost,
                            proxy: ($("createProxy") ? $("createProxy").value.trim() : ""),
                        }),
                    },
                    30000
                );
                selectedSid = data.sid;
                resetFrameState(true);  // 新建实例：切到新实例，清空旧标签偏好
                closeCreate();
                // 先刷新让用户立刻看到新实例（状态为「启动中…」），不阻塞等待画面。
                await load();
                // 远端实例刚创建会占用那台主机上的持久目录，立刻刷新远端目录，
                // 否则「使用中 ↗」要等 60 秒轮询才出现（看起来像没生效）。
                if (createHost !== CDMP_CONST.HOST_LOCAL) await loadRemoteProfiles(true, createHost);
                toast("实例已创建，画面正在后台连接，稍候自动显示", "ok");
                // CDP 就绪后再重绘一次状态徽标（后台监控每 8 秒更新 cdp_ready）。
                let tries = 0;
                const waitReady = setInterval(async () => {
                    tries++;
                    try {
                        await load(true);
                        const cur = (instances || {})[selectedSid];
                        if ((cur && cur.cdp_ready === true) || tries >= 8) clearInterval(waitReady);
                    } catch (e) { clearInterval(waitReady); }
                }, 2500);
            } catch (e) {
                toast("创建失败: " + e.message, "error");
            } finally {
                btn.textContent = original;
                btn.disabled = wasDisabled;
                setBusy(false);
            }
        }

        function toast(msg, type = "") {
            const t = $("toast");
            // R4-03：断网时上游拼接的文案里可能含 "Failed to fetch" 等英文网络错误，
            // 在唯一出口统一归一化，避免逐个调用点遗漏；业务错误与中文文案原样保留。
            t.textContent = CDMP_SHARED.errText(msg);
            t.className = "toast show " + type;
            // R4-04：error / warn 语气用 alert 让读屏软件立即播报，其它语气回落 status。
            // 同时切换 aria-live，避免模板上的固定 polite 覆盖 alert 的即时播报语义。
            t.setAttribute("role", (type === "error" || type === "warn") ? "alert" : "status");
            t.setAttribute("aria-live", (type === "error" || type === "warn") ? "assertive" : "polite");
            clearTimeout(t._timer);
            // 停留时长：成功短、警告中、错误最长，留足阅读时间（与独立页共享 Toast 一致）。
            t._timer = setTimeout(() => t.className = "toast", type === "error" ? 4600 : type === "warn" ? 3600 : 2600);
        }

        // 网页内确认弹窗：替代浏览器原生 confirm，风格与面板一致、支持多行文本。
        // 用法：if (!await ask("确定删除？", { title: "删除", danger: true })) return;
        let askResolver = null;
        let askDanger = false;      // 危险确认：默认焦点在「取消」，回车不执行
        let askAllowEnter = false;  // 调用方显式允许时，危险确认也可回车
        function ask(message, opts = {}) {
            if (askResolver) resolveAsk(false);  // 理论上不会并发，保险起见先结算旧的
            $("askTitle").textContent = opts.title || "请确认";
            $("askBody").textContent = message;
            const ok = $("askOk");
            ok.textContent = opts.okText || "确定";
            ok.className = opts.danger ? "btn-danger" : "btn-primary";
            $("askCancel").textContent = opts.cancelText || "取消";
            askDanger = !!opts.danger;
            askAllowEnter = !!opts.allowEnter;
            $("askMask").classList.add("open");
            // 危险操作默认聚焦取消：删持久目录/重置链接时手一抖按回车就不可逆。
            (askDanger ? $("askCancel") : ok).focus();
            return new Promise(resolve => { askResolver = resolve; });
        }
        function resolveAsk(value) {
            $("askMask").classList.remove("open");
            const r = askResolver;
            askResolver = null;
            askDanger = false;
            askAllowEnter = false;
            if (r) r(!!value);
        }
        // 键盘操作对齐原生 confirm：Esc 取消、Enter 确定（仅弹窗打开时生效）。
        // 危险确认不再响应 Enter，除非调用方显式声明 allowEnter。
        document.addEventListener("keydown", e => {
            if (!askResolver || !$("askMask").classList.contains("open")) return;
            if (e.key === "Escape") {
                // 共享弹窗或上层已消费 Esc 时不关闭下层确认框（R18）。
                if (e.defaultPrevented || document.querySelector(".cdmp-dlg-mask")) return;
                e.preventDefault(); resolveAsk(false);
            }
            else if (e.key === "Enter") {
                if (e.isComposing || e.keyCode === 229 || (askDanger && !askAllowEnter)) return;
                e.preventDefault(); resolveAsk(true);
            }
        });

        // M-62：转义与内联事件参数统一走共享实现，页面只保留薄包装。
        function esc(s) { return CDMP_SHARED.esc(s); }
        function jsArg(s) { return CDMP_SHARED.jsArg(s); }

        // 同源代理地址：优先用后端新字段；后端未重建（只有旧直连字段）时，
        // 用当前面板 origin + 实例端口自行构造同源 base，保证域名下也能用。
        function proxyBase(i, port, proxyField) {
            if (i[proxyField]) return String(i[proxyField]).replace(/\/$/, "");
            if (!port) return "";
            return location.origin + "/" + port;
        }

        // 实例列表项右上角「CDP 信息」：基于该实例对应主机的代理地址，
        // 远端实例走对方面板代理，不暴露容器内网；无端口时返回空不渲染链接。
        function cdpVersionUrl(i) {
            if (!i || (!i.debug_port && !i.cdp_http_proxy && !i.cdp_http)) return "";
            const base = (i.cdp_http_proxy || i.cdp_http ||
                (location.origin + "/" + i.debug_port)).replace(/\/$/, "");
            return base ? base + "/json/version" : "";
        }

        function vncUrl(i) {
            const base = proxyBase(i, i.novnc_port, "novnc_url_proxy")
                .split("?")[0]
                .replace(/\/vnc(_lite|_auto)?\.html\/?$/, "");
            const isLite = settings.page === "vnc_lite.html";
            const page = settings.page;
            const list = [];
            // noVNC 画质档位：quality 越高越清晰，compression 越高越省流量。
            const vncQ = {
                low: [3, 9],     // 省流
                medium: [6, 5],  // 均衡
                high: [9, 2],    // 高清
            }[settings.quality] || [6, 5];
            list.push("quality=" + vncQ[0]);
            list.push("compression=" + vncQ[1]);
            if (!isLite) {
                list.push("autoconnect=1");
                if (settings.scale === "1") list.push("resize=scale");
                list.push("reconnect=1");
            } else if (settings.scale === "1") {
                list.push("scale=1");
            }
            // 同源代理：novnc_url 形如 https://域名/<port>。noVNC 默认把 WS 连到
            // 当前 host 的 /websockify，但域名 443 只转给 manager；用 path 参数把
            // 端口带进路径，令 WS 落到 /<port>/websockify（manager 透传到容器 6080）。
            // 若后端仍是旧的直连地址（结尾为 :端口），则不加 path，保持原行为。
            if (i.novnc_port && ((i.host && i.host !== CDMP_CONST.HOST_LOCAL) || /\/\d+$/.test(base))) {
                // 远端实例的 WS 路径也要带 /remote/<host> 前缀，由本机代理转发。
                const root = (i.host && i.host !== CDMP_CONST.HOST_LOCAL)
                    ? "remote/" + encodeURIComponent(i.host) + "/" + i.novnc_port
                    : String(i.novnc_port);
                list.push("path=" + encodeURIComponent(keyQuery(root + "/websockify")));
            }
            return base + "/" + page + (list.length ? "?" + list.join("&") : "");
        }

        function castWsUrl(i, tid) {
            let tpl = i.cast_ws || ("/ws/cast/" + i.sid + "/{tid}");
            const proto = location.protocol === "https:" ? "wss:" : "ws:";
            // 远端实例的 cast_ws 已带 /remote/<host> 前缀；WS 无法自定义头，用查询参数传本机密钥。
            tpl = keyQuery(tpl.replace("{tid}", encodeURIComponent(tid)));
            // 画质档位带在 WS 查询串上，后端按档位设置抓屏分辨率/码率。
            const q = CDMP_CONST.QUALITY_VALUES.includes(settings.quality) ? settings.quality : "medium";
            tpl += (tpl.includes("?") ? "&" : "?") + "quality=" + encodeURIComponent(q);
            // 抓屏方式 + 定时节奏：Snap 纯定时截图；Cast 变化推帧 + 同节奏保底。
            // 两种模式都带 snap 参数（Cast 用作保底心跳），否则后端回落旧 1.5s。
            const cm = settings.captureMode === CDMP_CONST.CAPTURE_SNAP ? CDMP_CONST.CAPTURE_SNAP : CDMP_CONST.CAPTURE_CAST;
            const sr = CDMP_CONST.SNAP_RATES.includes(settings.snapRate) ? settings.snapRate : "normal";
            tpl += "&mode=" + cm + "&snap=" + encodeURIComponent(sr);
            return proto + "//" + location.host + tpl;
        }

        function statusBadge(i) {
            // 徽标文案是静态文案（非用户数据），带 data-i18n 显式标记：在 data-i18n-raw 的
            // 实例列表容器里也能按当前语言翻译。
            if (i.status === CDMP_CONST.STATUS_RUNNING) {
                if (i.cdp_ready === true) return '<span class="badge running" data-i18n="CDP 已就绪">CDP 已就绪</span>';
                if (i.cdp_ready === false) {
                    // 刚创建的实例给 20 秒启动窗口，显示「启动中」而非「未响应」。
                    const age = i.created_at ? (Date.now() / 1000 - i.created_at) : 999;
                    if (age < 20) return '<span class="badge pending" data-i18n="启动中…">启动中…</span>';
                    return '<span class="badge stopped" data-i18n="CDP 未响应">CDP 未响应</span>';
                }
                return '<span class="badge pending" data-i18n="检测中">检测中</span>';
            }
            if (i.status === "exited" || i.status === "dead") {
                return '<span class="badge stopped" data-i18n="已停止">已停止</span>';
            }
            return '<span class="badge pending">' + esc(i.status || "未知") + '</span>';
        }

        function profileBadge(i) {
            if (i.profile_mode === "persistent") {
                return '<span class="badge persist" title="' + esc(i.profile_name) + '" data-i18n="持久目录">持久目录</span>';
            }
            return '<span class="badge temp" data-i18n="临时目录">临时目录</span>';
        }

        function kernelBadge(i) {
            let html;
            if (i.browser_mode === "headless") html = '<span class="badge headless" data-i18n="老无头">老无头</span>';
            else if (i.browser_mode === "headless-new") html = '<span class="badge headless" data-i18n="新无头">新无头</span>';
            else html = '<span class="badge full" data-i18n="完整内核">完整内核</span>';
            // 只有非默认启动器才多挂一个徽章：多数实例仍是 chrome 直接启动，不占视觉。
            if (i.browser_launcher === "pydoll") {
                html += '<span class="badge pydoll" title="容器内由 pydoll 启动浏览器：' +
                    '端口/参数/协议与直接启动完全一致">pydoll</span>';
            }
            // 伪装徽章与启动器无关，两种启动器开了都挂。
            if (i.browser_stealth) {
                html += '<span class="badge stealth" title="启动层伪装：WebRTC 防泄漏 + ' +
                    'DNT 请求头 + zh-CN 语言偏好" data-i18n="伪装">伪装</span>';
            }
            return html;
        }

        function setBusy(v) {
            busy = v;
            // 四个分组按钮由 render() 动态生成，首轮渲染前可能还不存在。
            document.querySelectorAll(".group-head .grp-btn").forEach(el => { el.disabled = v; });
        }

        // M-62：fetch / 鉴权头 / 超时 / 错误归一化由 CDMP_SHARED.requestJson 统一实现，
        // 这里只保留面板特有的 401 语义（显示密钥入口 + 换票后提示刷新）。
        // 第 11 轮：再统一挂两件事——
        //   1) 观察员（只读角色）写操作在发请求前拦截，给出明确原因；
        //   2) 高危接口返回 428 approval_required 时弹出二次确认，确认后申请一次性
        //      审批码（POST /api/approval/request）并携带 X-Approval-Id/Code 自动重试一次。
        async function api(url, options = {}, timeoutMs = 15000, _approvalRetried = false) {
            const method = String((options && options.method) || "GET").toUpperCase();
            const isWrite = method === "POST" || method === "PUT" || method === "DELETE" || method === "PATCH";
            if (isWrite && !_approvalRetried && typeof roleWriteDenied === "function") {
                const why = roleWriteDenied(url);
                if (why) {
                    const err = new Error(why);
                    err.status = 403;
                    err.code = "role_forbidden";
                    throw err;
                }
            }
            try {
                return await CDMP_SHARED.requestJson(url, options, timeoutMs, {
                    apiKey: apiKey,
                    scopeUrl: scopeUrl,
                    formatDetail: function (detail, statusText) { return detail || statusText; },
                    on401: async function () {
                        // 401 说明服务端确实需要密钥（即使 /api/hosts 探测失败过），
                        // 这里兜底显示入口，并阻止后续轮询再次触发弹窗风暴。
                        authRequired = true;
                        updateKeyLabel();
                        // /api/ticket 自身用长期 key 走 header，跳过检查避免递归。
                        if (apiKey && String(url).indexOf("/api/ticket") === -1) {
                            await refreshTicket();
                            // R3-05：换到有效票就返回 true，由共享层重试原请求；
                            // 此时不再弹密钥框，也不再误报「密钥无效」。
                            if (ticketValid()) return true;
                            notifyTicketExpired();
                            showKeyMask("凭证已过期，请刷新页面（也可重新输入 API 密钥）。");
                            return false;
                        }
                        // 没有可换票的长期 key，或换票接口本身返回 401：确实是密钥问题。
                        showKeyMask(apiKey
                            ? "API 密钥无效或缺失，请重新输入。密钥只保存在当前浏览器。"
                            : "服务端启用了 API_KEY，请输入后再操作。密钥只保存在当前浏览器。");
                        return false;
                    }
                });
            } catch (e) {
                if (e && e.status === 428 && e.approval && !_approvalRetried &&
                    typeof confirmHighRisk === "function" && typeof requestApprovalCode === "function") {
                    const proceeded = await confirmHighRisk(e.approval);
                    if (!proceeded) {
                        const err = new Error("已取消高危操作，未产生任何变更");
                        err.cancelled = true;
                        throw err;
                    }
                    const proof = await requestApprovalCode(e.approval);
                    const headers = Object.assign({}, (options && options.headers) || {}, {
                        "X-Approval-Id": proof.id, "X-Approval-Code": proof.code,
                    });
                    return api(url, Object.assign({}, options, { headers }), timeoutMs, true);
                }
                throw e;
            }
        }

        // 拉取各远端主机的持久目录：通过本机 /remote/<host>/api/profiles 代理，
        // 不直连远端、复用本机密钥。单台失败只跳过它，不影响本机与其他主机；
        // 与 load() 的 10 秒轮询解耦，独立低频刷新，避免远端离线拖慢面板。
        // remoteProfileFail: host id -> true，记录哪台拉取失败，避免把「离线」误显示成
        // 「暂无持久目录」。force=true 表示写操作/实例变化后的主动刷新：若当前正有一轮在跑，
        // 排队等它结束后再刷，不能像以前那样直接 return 丢掉（否则列表残留已删目录）。
        // onlyHost 指定时只拉那一台，且只替换该主机条目、保留其余主机——实例变化只影响
        // 对应主机，无需全量重拉（也避免离线主机拖慢这次刷新）。
        let remoteProfilesBusy = false;
        let remoteProfilesQueued = new Set();  // 待刷新主机集合，"all" 表示全量
        let remoteProfileFail = {};
        async function loadRemoteProfiles(force = false, onlyHost = null) {
            if (remoteProfilesBusy) {
                if (force) remoteProfilesQueued.add(onlyHost || "all");
                return;
            }
            let remotes = (hosts || []).filter(h => h.id !== CDMP_CONST.HOST_LOCAL);
            if (onlyHost) remotes = remotes.filter(h => h.id === onlyHost);
            if (!remotes.length) {
                if (!onlyHost) { remoteProfiles = []; remoteProfileFail = {}; }
                render();
                return;
            }
            remoteProfilesBusy = true;
            try {
                const results = await Promise.all(remotes.map(async h => {
                    try {
                        const data = await api("/remote/" + encodeURIComponent(h.id) + "/api/profiles", {}, 10000);
                        remoteProfileFail[h.id] = false;
                        // 双保险：远端 /api/profiles 的 used_by 偶尔缺失或滞后时，
                        // 用本机已加载的远端实例表反查补全，确保「使用中」不漏显示。
                        const busyNames = {};
                        for (const ins of Object.values(instances || {})) {
                            if ((ins.host || CDMP_CONST.HOST_LOCAL) === h.id &&
                                ins.profile_mode === "persistent" && ins.profile_name) {
                                busyNames[ins.profile_name] = busyNames[ins.profile_name] || ins.sid;
                            }
                        }
                        return (data.profiles || []).map(p => Object.assign({}, p, {
                            host: h.id, host_name: h.name || h.id,
                            used_by: p.used_by || busyNames[p.name] || null,
                        }));
                    } catch (e) {
                        remoteProfileFail[h.id] = true;  // 离线/鉴权失败：标记，不打断其他主机
                        return [];
                    }
                }));
                if (onlyHost) {
                    // 只替换该主机条目，保留其他主机已加载的数据。
                    remoteProfiles = remoteProfiles.filter(p => p.host !== onlyHost).concat(...results);
                } else {
                    remoteProfiles = [].concat(...results);
                }
                render();
            } finally {
                remoteProfilesBusy = false;
                // 排队中的主动刷新：等这一轮落地后再刷。多台/全量合并成一次全量刷，
                // 避免连续 loadRemoteProfiles 互相被 busy 挡掉。
                if (remoteProfilesQueued.size) {
                    const queued = Array.from(remoteProfilesQueued);
                    remoteProfilesQueued.clear();
                    if (queued.length === 1 && queued[0] !== "all") {
                        loadRemoteProfiles(false, queued[0]);
                    } else {
                        loadRemoteProfiles();
                    }
                }
            }
        }

        // 实例占用快照：按主机记录「持久目录名 -> sid」。load() 每次拉到实例后对比，
        // 变化的主机才刷新对应目录——覆盖所有实例变化来源（面板操作、远端自己操作、
        // 定时轮询发现的外部变化），而不只在几个写操作函数里打补丁。
        let lastProfileUsage = null;
        function profileUsageSnapshot() {
            const snap = {};
            for (const ins of Object.values(instances || {})) {
                if (ins.profile_mode !== "persistent" || !ins.profile_name) continue;
                const h = ins.host || CDMP_CONST.HOST_LOCAL;
                (snap[h] = snap[h] || {})[ins.profile_name] = ins.sid;
            }
            return snap;
        }
        function hostsWithUsageChange(prev, cur) {
            if (prev === null) return [];  // 首轮：初始化流程已有全量拉取，避免重复
            const changed = new Set();
            const allHosts = new Set([...Object.keys(prev), ...Object.keys(cur)]);
            for (const h of allHosts) {
                const a = prev[h] || {}, b = cur[h] || {};
                const names = new Set([...Object.keys(a), ...Object.keys(b)]);
                for (const n of names) {
                    if (a[n] !== b[n]) { changed.add(h); break; }
                }
            }
            return Array.from(changed);
        }

        async function load(quiet = false) {
            if (authRequired && !apiKey) return; // 等用户输入密钥后再拉数据，避免 401 弹窗风暴
            try {
                const data = await api("/api/list");
                instances = data.instances || {};
                profiles = data.profiles || [];
                hostErrors = data.host_errors || [];
                profilesError = data.profiles_error || "";
                // 实例占用变化 → 只刷新对应主机的持久目录。覆盖所有变化来源，
                // 不再依赖各写操作函数末尾的手动刷新（那些保留为即时兜底）。
                const usageSnap = profileUsageSnapshot();
                const changedHosts = hostsWithUsageChange(lastProfileUsage, usageSnap);
                lastProfileUsage = usageSnap;
                if (changedHosts.length) {
                    for (const h of changedHosts) {
                        if (h !== CDMP_CONST.HOST_LOCAL) loadRemoteProfiles(true, h);
                    }
                }
                if (restoreView) {
                    // 只在首次加载恢复一次；实例已不存在时回落到 render() 的自动选择。
                    const rv = restoreView;
                    restoreView = null;
                    if (rv.sid && instances[rv.sid]) selectedSid = rv.sid;
                    if (rv.tid) castPreferredTid = rv.tid;
                }
                render();
                if (monitorViewOpen) renderMonitor();
                // 上次停在监控面板：首轮数据到位后立刻恢复，避免刷新后掉回普通视图。
                if (pendingMonitorRestore && !monitorViewOpen) {
                    pendingMonitorRestore = false;
                    toggleMonitorView(true, true);
                }
            } catch (e) {
                if (!quiet) toast("加载失败: " + e.message, "error");
            }
        }

        // ---- 画面加载 ----
        let vncPollTimer = null;
        function clearVncPoll() {
            if (vncPollTimer) { clearInterval(vncPollTimer); vncPollTimer = null; }
        }

        function clearFrame() {
            // 递增挂载代次，确保已移除 iframe 的迟到 onload/error 不会污染新画面。
            frameGen += 1;
            // 切换实例必须清零重试次数，否则某实例耗尽 3 次后新实例永不自动重试。
            frameRetryCount = 0;
            clearVncPoll();
            if (frameRetryTimer) { clearTimeout(frameRetryTimer); frameRetryTimer = null; }
            if (frameTimer) { clearTimeout(frameTimer); frameTimer = null; }
            if (castWs) {
                try { castWs.close(); } catch (e) {}
                castWs = null;
            }
            const host = $("frameHost");
            while (host.firstChild) host.removeChild(host.firstChild);
            $("frameOverlay").className = "frame-overlay";
            $("frameOverlay").innerHTML = "";
            frameSid = null;
            currentFrameUrl = "";
            castState = null;
            $("castBar").className = "castbar";
            $("castBar").innerHTML = "";
            applyScreenLock();
        }

        function frameLoading(sid) {
            const o = $("frameOverlay");
            o.className = "frame-overlay show";
            o.innerHTML = '<div class="spin"></div>' +
                '<div>正在连接实例 ' + esc(sid.slice(0, 8)) + ' 的画面…</div>' +
                '<div class="hint">首次连接约需 2-5 秒</div>';
        }

        function frameFailed(sid, msg) {
            clearVncPoll();
            const o = $("frameOverlay");
            o.className = "frame-overlay show error";
            o.innerHTML = '<div>画面无法连接：' + esc(sid.slice(0, 8)) + '</div>' +
                '<div class="hint">' + esc(msg || "该实例画面服务无响应，可能尚未就绪或已卡死") + '</div>' +
                '<div class="hint" id="frameRetryHint">容器可能正在重启，正在自动重试…</div>' +
                '<button onclick="retryFrame()">重试</button>';
            scheduleFrameRetry(sid);
        }

        // 容器因 Chrome 退出/重启导致 CDP 短暂不可用时，自动重挂载画面。
        // 有限次数（最多 3 次，逐次拉长间隔），避免实例真的卡死时无限打 Docker/CDP API。
        function scheduleFrameRetry(sid) {
            if (frameRetryTimer) { clearTimeout(frameRetryTimer); frameRetryTimer = null; }
            const sel = instances[sid];
            if (!sel || sel.status !== CDMP_CONST.STATUS_RUNNING || frameRetryCount >= 3) return;
            frameRetryCount += 1;
            const delay = 3000 * frameRetryCount;
            frameRetryTimer = setTimeout(() => {
                frameRetryTimer = null;
                // 仅当仍停在同一个失败画面且仍是同一实例时才重试，避免打断用户手动切换。
                if (frameSid !== sid) return;
                const overlay = $("frameOverlay");
                if (!overlay.classList.contains("error")) return;
                const cur = instances[sid];
                if (!cur || cur.status !== CDMP_CONST.STATUS_RUNNING) return;
                const hint = $("frameRetryHint");
                if (hint) hint.textContent = "容器可能正在重启，第 " + frameRetryCount + " 次自动重试…";
                mountFrame(cur);
            }, delay);
        }

        // noVNC 首帧连接判定：iframe onload 只代表 HTML 加载完成，此时 RFB 可能仍在握手。
        // 同源代理下读取 noVNC 自身状态；跨域不可读时返回 null，降级为 onload 即撤遮罩。
        function vncConnState(f) {
            try {
                const doc = f.contentDocument;
                // contentDocument 为 null 表示跨域不可读，返回 null 让 onload 降级撤遮罩；
                // 同源但文档尚未就绪时返回 false 继续等待。
                if (!doc) return null;
                if (!doc.documentElement) return false;
                if (settings.page === "vnc_lite.html") {
                    const st = doc.getElementById("status");
                    return !!st && /^Connected/i.test(st.textContent || "");
                }
                return doc.documentElement.classList.contains("noVNC_connected");
            } catch (e) {
                return null;
            }
        }

        function clearFrameOverlay() {
            const o = $("frameOverlay");
            o.className = "frame-overlay";
            o.innerHTML = "";
        }

        function attachIframe(sel, url, timeoutMs) {
            const gen = ++frameGen;
            const f = document.createElement("iframe");
            f.id = "mainFrame";
            f.title = "浏览器画面";
            f.allow = "clipboard-read; clipboard-write";
            clearVncPoll();
            f.onload = () => {
                if (gen !== frameGen || frameSid !== sel.sid) return;
                clearVncPoll();
                const state = vncConnState(f);
                if (state === null || state === true) {
                    if (frameTimer) { clearTimeout(frameTimer); frameTimer = null; }
                    frameRetryCount = 0;
                    clearFrameOverlay();
                    return;
                }
                // RFB 仍在连接：改为不拦截点击的顶部提示条，直到首帧真正就绪。
                const o = $("frameOverlay");
                o.className = "frame-overlay show vnc-wait";
                o.innerHTML = '<div class="spin"></div><div>VNC 画面连接中…</div>' +
                    '<div class="hint">首次连接约需 2-5 秒，可继续操作控制栏</div>';
                const started = Date.now();
                vncPollTimer = setInterval(() => {
                    if (gen !== frameGen) { clearVncPoll(); return; }
                    if (frameSid !== sel.sid || !f.isConnected) { clearVncPoll(); return; }
                    const s = vncConnState(f);
                    if (s === null || s === true) {
                        clearVncPoll();
                        if (frameTimer) { clearTimeout(frameTimer); frameTimer = null; }
                        frameRetryCount = 0;
                        clearFrameOverlay();
                    } else if (Date.now() - started > 6000) {
                        const hint = o.querySelector(".hint");
                        if (hint) hint.textContent = "连接较慢，请稍候；超时后将自动重试";
                    }
                }, 250);
            };
            f.onerror = () => {
                if (gen === frameGen && frameSid === sel.sid) frameFailed(sel.sid);
            };
            f.src = url;
            currentFrameUrl = url;
            $("frameHost").appendChild(f);
            frameTimer = setTimeout(() => {
                if (gen === frameGen && frameSid === sel.sid && $("frameOverlay").classList.contains("show")) {
                    const wait = $("frameOverlay").classList.contains("vnc-wait");
                    frameFailed(sel.sid, wait ? "VNC 画面连接超时，将自动重试" : "连接超时，画面服务无响应");
                }
            }, timeoutMs);
        }

        async function mountFrame(sel) {
            clearFrame();
            frameSid = sel.sid;
            frameLoading(sel.sid);
            $("frameWrap").style.display = "block";
            applyScreenLock();
            if (effectiveMode(sel) === CDMP_CONST.PREVIEW_CAST) {
                await mountCast(sel);
                return;
            }
            // VNC 模式：iframe 显示画面，同时用同一实例的 CDP 拉取标签页，
            // 让导航条（标签切换/地址栏/新标签/刷新/关闭）和普通抓屏模式一样可用。
            attachIframe(sel, vncUrl(sel), 15000);
            await mountVncNav(sel, true);
        }

        async function fetchTargets(sel) {
            const data = await api(
                "/api/instance/" + encodeURIComponent(sel.sid) + "/targets"
            );
            return data.targets || [];
        }

        // 选择导航条当前标签：优先用户偏好，其次当前项，否则第一个。
        function pickTid(targets, sel) {
            let tid = castPreferredTid ||
                (castState && castState.sid === sel.sid ? castState.tid : "");
            if (!targets.some(t => t.id === tid)) tid = targets[0].id;
            setPreferredTid(tid);
            return tid;
        }

        // VNC 模式下准备导航条：读取 CDP 标签，并激活选中的标签使 VNC 画面与导航条一致。
        // 只在选中项变化时调用 activate，避免轮询反复抢焦点。
        async function mountVncNav(sel, force = false) {
            try {
                let targets = await fetchTargets(sel);
                if (frameSid !== sel.sid) return;
                if (!targets.length) {
                    const tid = await ensureBlankTarget(sel);
                    if (frameSid !== sel.sid || !tid) return;
                    targets = await fetchTargets(sel);
                    if (!targets.length) return;
                    setPreferredTid(tid);
                }
                const firstMount = !castState || castState.sid !== sel.sid;
                let tid = pickTid(targets, sel);
                // 首次为该实例挂载 VNC 导航条时，以浏览器真实前台标签为准，
                // 避免上次视图记住的旧 tid 把用户刚点开的新标签激活回后台。
                const active = targets.find(t => t.active);
                if (firstMount && active && active.id !== tid) {
                    tid = active.id;
                    setPreferredTid(tid);
                }
                const changed = firstMount || castState.tid !== tid;
                castState = { sid: sel.sid, targets: targets, tid: tid, sig: "" };
                // 屏幕锁期间绝不激活标签：脚本执行时不能改变浏览器前台。
                if (changed && !screenLocked) {
                    noteCastActivate(sel.sid);
                    try {
                        await api(
                            "/api/instance/" + encodeURIComponent(sel.sid) +
                                "/targets/" + encodeURIComponent(tid) + "/activate",
                            { method: "POST" }
                        );
                    } catch (e) { /* 激活失败不影响导航条展示 */ }
                }
                renderCastBar(sel, force);
                updateCastHistory(sel, tid);
            } catch (e) {
                // VNC 画面本身已可用，导航条加载失败静默降级
            }
        }

        async function mountCast(sel) {
            try {
                const data = await api(
                    "/api/instance/" + encodeURIComponent(sel.sid) + "/targets"
                );
                if (frameSid !== sel.sid) return;
                let targets = data.targets || [];
                if (!targets.length) {
                    const tid = await ensureBlankTarget(sel);
                    if (frameSid !== sel.sid) return;
                    if (!tid) { frameFailed(sel.sid, "浏览器里没有可抓屏的标签页，且自动新建失败"); return; }
                    const fresh = await api(
                        "/api/instance/" + encodeURIComponent(sel.sid) + "/targets"
                    );
                    targets = fresh.targets || [];
                    if (!targets.length) { frameFailed(sel.sid, "浏览器里没有可抓屏的标签页"); return; }
                    setPreferredTid(tid);
                }
                let tid = castPreferredTid || (castState && castState.sid === sel.sid ? castState.tid : "");
                if (!targets.some(t => t.id === tid)) tid = targets[0].id;
                setPreferredTid(tid);
                castState = { sid: sel.sid, targets: targets, tid: tid, sig: "" };
                renderCastBar(sel, true);
                updateCastHistory(sel, tid);
                mountCastCanvas(sel, tid);
            } catch (e) {
                frameFailed(sel.sid, "读取标签页失败: " + e.message);
            }
        }

        // 用 canvas 渲染 CDP screencast 帧，并转发鼠标/键盘输入。
        // 不走 devtools inspector.html：其 CSP 只允许 ws://127.0.0.1，公网访客连不上。
        function mountCastCanvas(sel, tid) {
            // 并发保护：load() 的定时刷新与 pollCastTargets() 可能同时走到这里，
            // 两次挂载会各建一个 canvas 和 WebSocket。入口先做幂等清理，
            // 旧 canvas 被移除、旧 WS 被关闭（其回调也会因 castGen 变化而失效）。
            if (frameTimer) { clearTimeout(frameTimer); frameTimer = null; }
            if (castWs) { try { castWs.close(); } catch (e) {} castWs = null; }
            // 先解绑上一次挂载的 document mouseup，否则每次切换实例都会累积一个监听器。
            if (castDocMouseup) {
                document.removeEventListener("mouseup", castDocMouseup);
                castDocMouseup = null;
            }
            const host = $("frameHost");
            while (host.firstChild) host.removeChild(host.firstChild);
            const canvas = document.createElement("canvas");
            canvas.id = "castCanvas";
            canvas.className = "cast-canvas";
            canvas.tabIndex = 0;
            host.appendChild(canvas);

            const mySid = sel.sid;
            const myTid = tid;
            const gen = ++castGen;
            let receivedAny = false;
            const wsRef = { ws: null };
            // 浏览器真实视口尺寸（CDP 输入坐标系），由后端随帧推送。画质档会
            // 缩小图片，点击坐标必须按比例回算，不能直接用图片像素。
            const viewport = { w: 0, h: 0 };
            // 帧序号 + 画布稳定性：两路帧尺寸不同且异步解码，旧帧可能后到覆盖
            // 新帧；canvas 只在宽高比真正变化时重设，避免每帧清空导致的黑闪。
            let frameSeq = 0, drawnSeq = 0;

            // 事件只绑定一次；重连时只替换 wsRef.ws，避免重复监听导致输入被放大。
            bindCastInput(canvas, wsRef, sel, viewport);

            const connect = (attempt) => {
                if (gen !== castGen || frameSid !== mySid) return;
                const ws = new WebSocket(castWsUrl(sel, myTid));
                castWs = ws;
                wsRef.ws = ws;

                ws.onmessage = (ev) => {
                    let msg;
                    try { msg = JSON.parse(ev.data); } catch (e) { return; }
                    if (msg.type === "error") {
                        frameFailed(mySid, msg.message || "抓屏代理出错");
                        return;
                    }
                    // 导航 URL 实时推送：网页自动化快速跳转时，CDP 的
                    // frameNavigated 事件经抓屏 WS 秒级送达，直接改地址栏，
                    // 不等 HTTP 轮询。用户正在输入时不覆盖，避免打断。
                    if (msg.type === "url" && typeof msg.url === "string") {
                        if (castState && castState.sid === mySid && castState.tid === myTid) {
                            const t = castState.targets.find(x => x.id === myTid);
                            if (t) t.url = msg.url;
                            const box = $("castUrl");
                            const focused = box && document.activeElement === box;
                            if (box && !focused) box.value = msg.url;
                        }
                        return;
                    }
                    if (msg.type === "frame" && msg.data) {
                        // 每帧都可能带新视口尺寸（浏览器窗口变化时更新），
                        // 直接改对象属性，保持 bindCastInput 持有的引用有效。
                        if (msg.vw > 0 && msg.vh > 0) {
                            viewport.w = msg.vw;
                            viewport.h = msg.vh;
                        }
                        const seq = ++frameSeq;
                        const img = new Image();
                        img.onload = () => {
                            if (gen !== castGen || frameSid !== mySid || seq <= drawnSeq) return;
                            drawnSeq = seq;
                            const cw = canvas.width, ch = canvas.height;
                            const ratio = img.width / (img.height || 1);
                            if (!cw || !ch || Math.abs(ratio - cw / ch) > 0.02) {
                                canvas.width = img.width;
                                canvas.height = img.height;
                            }
                            canvas.getContext("2d").drawImage(img, 0, 0, canvas.width, canvas.height);
                            receivedAny = true;
                            frameRetryCount = 0;
                            if (frameTimer) { clearTimeout(frameTimer); frameTimer = null; }
                            $("frameOverlay").className = "frame-overlay";
                            $("frameOverlay").innerHTML = "";
                        };
                        img.src = "data:image/jpeg;base64," + msg.data;
                    }
                };
                // 交给 onclose 统一处理，避免 onerror + onclose 双重提示。
                ws.onerror = () => {};
                ws.onclose = () => {
                    if (castWs === ws) castWs = null;
                    if (gen !== castGen || frameSid !== mySid) return;
                    if (attempt < 2) {
                        // M-52：画面通道也走指数退避（1s / 2s），与状态通道口径一致。
                        setTimeout(() => connect(attempt + 1), Math.min(30000, 1000 * (1 << attempt)));
                        return;
                    }
                    if (!receivedAny) frameFailed(mySid, "抓屏连接失败，请点重试");
                };
            };

            connect(0);
            frameTimer = setTimeout(() => {
                if (gen === castGen && frameSid === mySid && !receivedAny) {
                    frameFailed(mySid, "抓屏超时：浏览器未推送画面帧");
                }
            }, 15000);
        }

        function castSend(ws, method, params) {
            if (ws && ws.readyState === WebSocket.OPEN) {
                ws.send(JSON.stringify({ type: "input", method: method, params: params }));
            }
        }

        function bindCastInput(canvas, wsRef, sel, viewport) {
            // 画面用 object-fit:contain 居中，四周留白不属于画面；画质档还会
            // 把图片缩小。两步换算：屏幕坐标 -> 图片像素 -> 浏览器真实视口坐标。
            // clamp=true 用于拖拽：拖出画面边界时把坐标钳到边缘，保证远程
            // 能收到连续的 mouseMoved 与最终的 mouseReleased，不会卡在按下态。
            const point = (e, clamp) => {
                const r = canvas.getBoundingClientRect();
                const iw = canvas.width || 1, ih = canvas.height || 1;
                if (!r.width || !r.height) return null;
                const scale = Math.min(r.width / iw, r.height / ih);
                const drawW = iw * scale, drawH = ih * scale;
                const offX = (r.width - drawW) / 2, offY = (r.height - drawH) / 2;
                let ix = (e.clientX - r.left - offX) / scale;
                let iy = (e.clientY - r.top - offY) / scale;
                if (!clamp && (ix < 0 || iy < 0 || ix > iw || iy > ih)) return null; // 留白区不发送
                ix = Math.max(0, Math.min(iw, ix));
                iy = Math.max(0, Math.min(ih, iy));
                const vw = viewport && viewport.w > 0 ? viewport.w : iw;
                const vh = viewport && viewport.h > 0 ? viewport.h : ih;
                return {
                    x: Math.max(0, Math.min(vw, Math.round(ix * vw / iw))),
                    y: Math.max(0, Math.min(vh, Math.round(iy * vh / ih))),
                };
            };
            // 鼠标按钮：0左 1中 2右 3后退 4前进（与 CDP 的 back/forward 对应）。
            const buttonName = (n) => n === 2 ? "right" : n === 1 ? "middle"
                : n === 3 ? "back" : n === 4 ? "forward" : "left";
            // CDP 与浏览器 MouseEvent.buttons 的位定义一致：
            // left=1, right=2, middle=4, back=8, forward=16。
            // 因此直接透传 e.buttons 可保留多键组合状态（如按住左键再按右键）。
            const buttonBits = (n) => n === 2 ? 2 : n === 1 ? 4
                : n === 3 ? 8 : n === 4 ? 16 : 1;
            const mods = (e) => (e.ctrlKey ? 2 : 0) | (e.altKey ? 1 : 0) |
                (e.shiftKey ? 8 : 0) | (e.metaKey ? 4 : 0);

            // 屏幕锁开启时，所有输入都不转发到浏览器。
            // 遮罩层已拦截鼠标，这里额外守护键盘（焦点仍在 canvas 上）与拦截层失效的情况。
            const locked = () => screenLocked;
            // 拖拽兜底：鼠标在画面外松开时 canvas 收不到 mouseup，远程会
            // 一直保持按下态。用 pressed 标记确保只补发一次释放事件。
            let pressed = false;

            // mousemove 用 requestAnimationFrame 合并，避免每像素一帧 WS 消息。
            let pendingMove = null;
            canvas.addEventListener("mousemove", (e) => {
                if (locked()) return;
                pendingMove = e;
                if (pendingMove.__raf) return;
                pendingMove.__raf = requestAnimationFrame(() => {
                    const ev = pendingMove;
                    pendingMove = null;
                    if (!ev || frameSid !== sel.sid) return;
                    const dragging = ev.buttons > 0;
                    const p = point(ev, dragging);
                    if (!p) return; // 留白区不产生输入
                    castSend(wsRef.ws, "Input.dispatchMouseEvent", {
                        type: "mouseMoved", x: p.x, y: p.y, buttons: ev.buttons,
                        modifiers: mods(ev),
                    });
                });
            });
            canvas.addEventListener("mousedown", (e) => {
                if (locked()) return;
                const p = point(e);
                if (!p) return; // 留白区不产生输入
                canvas.focus();
                pressed = true;
                castSend(wsRef.ws, "Input.dispatchMouseEvent", {
                    type: "mousePressed", x: p.x, y: p.y,
                    button: buttonName(e.button), clickCount: e.detail || 1,
                    buttons: e.buttons || buttonBits(e.button),
                    modifiers: mods(e),
                });
            });
            canvas.addEventListener("mouseup", (e) => {
                pressed = false;
                e.__castHandled = true;
                if (locked()) return;
                const p = point(e);
                if (!p) return; // 留白区不产生输入
                castSend(wsRef.ws, "Input.dispatchMouseEvent", {
                    type: "mouseReleased", x: p.x, y: p.y,
                    button: buttonName(e.button), clickCount: e.detail || 1,
                    buttons: e.buttons, modifiers: mods(e),
                });
            });
            // 在画面外松开：补发一次释放，避免远程拖拽卡在按下状态。
            // 保存引用，下次挂载时解绑（见 mountCastCanvas）。
            castDocMouseup = (e) => {
                if (e.__castHandled || !pressed) return;
                pressed = false;
                if (locked() || frameSid !== sel.sid) return;
                const p = point(e, true);
                if (!p) return;
                castSend(wsRef.ws, "Input.dispatchMouseEvent", {
                    type: "mouseReleased", x: p.x, y: p.y,
                    button: buttonName(e.button), clickCount: 1,
                    buttons: e.buttons, modifiers: mods(e),
                });
            };
            document.addEventListener("mouseup", castDocMouseup);
            canvas.addEventListener("wheel", (e) => {
                if (locked()) return;
                e.preventDefault(); // 阻止页面自身滚动；Ctrl+滚轮交给远程做缩放
                const p = point(e, true); // 留白边缘也钳到画面，保证贴边滚动生效
                if (!p) return;
                // deltaMode: 0=像素, 1=行, 2=页；CDP 只认像素，统一换算。
                const unit = e.deltaMode === 1 ? 40
                    : e.deltaMode === 2 ? (viewport && viewport.h > 0 ? viewport.h : 720) : 1;
                let dx = e.deltaX * unit, dy = e.deltaY * unit;
                // 触控板高精度滚动的 delta 常小于 20px，直接转发几乎看不到效果。
                // 保留方向，只给过小的步长兜一个最小幅度，不影响普通鼠标手感。
                const MIN_STEP = 20;
                if (dx !== 0 && Math.abs(dx) < MIN_STEP) dx = Math.sign(dx) * MIN_STEP;
                if (dy !== 0 && Math.abs(dy) < MIN_STEP) dy = Math.sign(dy) * MIN_STEP;
                // 滚轮走 CDP 的 dispatchMouseEvent + type:mouseWheel（Puppeteer/Playwright
                // 都用这条路径）。dispatchWheelEvent 在抓屏链路里不会生效，已弃用。
                castSend(wsRef.ws, "Input.dispatchMouseEvent", {
                    type: "mouseWheel",
                    x: p.x, y: p.y,
                    deltaX: dx, deltaY: dy,
                    buttons: e.buttons,
                    modifiers: mods(e),
                    pointerType: "mouse",
                });
            }, { passive: false });
            // 中键点击会触发浏览器的自动滚动，侧键会触发前进/后退；本地一律拦掉。
            canvas.addEventListener("auxclick", (e) => e.preventDefault());
            canvas.addEventListener("keydown", (e) => {
                if (locked()) return;
                // 新版浏览器里 KeyboardEvent.char 几乎恒为 undefined，
                // 直接用 e.key 作为 text，否则远程页面输入框打不出字符。
                const printable = !!e.key && e.key.length === 1;
                castSend(wsRef.ws, "Input.dispatchKeyEvent", {
                    type: "keyDown",
                    key: e.key,
                    code: e.code,
                    windowsVirtualKeyCode: e.keyCode,
                    nativeVirtualKeyCode: e.keyCode,
                    // 组合键（Ctrl+C/V、Shift+箭头等）必须带修饰键位，否则远程收不到。
                    modifiers: mods(e),
                    text: printable ? e.key : undefined,
                    unmodifiedText: printable ? e.key : undefined,
                });
                if (printable || ["Enter", "Backspace", "Tab", "ArrowLeft",
                    "ArrowRight", "ArrowUp", "ArrowDown"].includes(e.key)) {
                    e.preventDefault();
                }
            });
            canvas.addEventListener("keyup", (e) => {
                if (locked()) return;
                castSend(wsRef.ws, "Input.dispatchKeyEvent", {
                    type: "keyUp", key: e.key, code: e.code,
                    windowsVirtualKeyCode: e.keyCode, nativeVirtualKeyCode: e.keyCode,
                    modifiers: mods(e),
                });
            });
            canvas.addEventListener("contextmenu", (e) => e.preventDefault());
        }

        function castSig(targets, tid) {
            // 历史位置也参与签名：前进/后退走到头时按钮要立刻变成禁用态。
            const h = castHistory && castHistory.sid === castState.sid && castHistory.tid === tid
                ? castHistory.index + "/" + castHistory.ids.length : "-";
            // URL 必须参与签名：网页自动化跳转后若标题未变（SPA 内跳、标题还没加载），
            // 旧签名只看 id+title 会判定"无变化"而跳过重绘，地址栏就卡住不动。
            return tid + "|" + h + "|" + targets.map(t => t.id + ":" + t.title + "@" + (t.url || "")).join(",");
        }

        function renderCastBar(sel, force = false) {
            const bar = $("castBar");
            if (!castState || castState.sid !== sel.sid) { bar.className = "castbar"; return; }
            const sig = castSig(castState.targets, castState.tid);
            if (!force && castState.sig === sig && bar.classList.contains("show")) return;
            castState.sig = sig;

            const oldInput = $("castUrl");
            const focused = oldInput && document.activeElement === oldInput;
            const typed = oldInput ? oldInput.value : null;

            const chips = castState.targets.map(t => {
                const idArg = jsArg(t.id);
                return '<span class="chip ' + (t.id === castState.tid ? 'on' : '') +
                    '" title="' + esc(t.url) + '" onclick="switchTarget(' + idArg + ')">' +
                    '<span class="chip-label">' + esc(t.title || t.url || "无标题") + '</span>' +
                    '<span class="chip-x" title="关闭此标签" ' +
                    'onclick="event.stopPropagation(); closeTargetById(' + idArg + ')">×</span>' +
                    '</span>';
            }).join("");
            const cur = castState.targets.find(t => t.id === castState.tid) || {};
            const urlValue = focused && typed !== null ? typed : (cur.url || "");
            const hist = castHistory && castHistory.sid === sel.sid && castHistory.tid === castState.tid
                ? castHistory : null;
            const canBack = !!hist && hist.index > 0;
            const canForward = !!hist && hist.index < hist.ids.length - 1;

            // VNC 模式才显示自动切换开关：默认关，脚本弹新标签时不抢焦点。
            const autoLabel = screenLocked ? "自动切:暂停"
                : (settings.autoSwitchTab ? "自动切:开" : "自动切:关");
            const autoTip = screenLocked
                ? "屏幕锁期间自动切换已挂起，解锁后恢复"
                : (settings.autoSwitchTab
                    ? "已开启：新标签自动切到前台，可能干扰脚本。点击关闭"
                    : "已关闭：新标签不抢焦点。点击开启");
            const autoSwitchState = screenLocked ? " paused"
                : (settings.autoSwitchTab ? " on" : "");
            const autoSwitchBtn = effectiveMode(sel) === CDMP_CONST.PREVIEW_VNC
                ? '<button class="btn-mini btn-auto-switch' + autoSwitchState +
                    '" id="btnAutoSwitch" title="' + esc(autoTip) +
                    '" onclick="toggleAutoSwitchTab()">' + autoLabel + '</button>'
                : '';

            bar.className = "castbar show" + (screenLocked ? " locked" : "");
            const lockTip = screenLocked
                ? '<span class="lock-tip"><svg class="ico ico-sm" style="margin-right:4px"><use href="#i-lock"/></svg>画面已锁定，导航已禁用</span>'
                : '';
            // 第一行只放标签（多了横向滚动），第二行放导航控制。
            // 去掉了原全局「关闭」按钮和「标签 / VNC 导航」占位文字：
            // 关闭已下沉到每个标签右侧的 ×，当前标签关掉后画面会自动切到相邻标签。
            bar.innerHTML =
                '<div class="tabrow">' + chips +
                    '<button class="btn-mini" onclick="newTarget()">+ 新标签</button>' +
                '</div>' +
                '<div class="navrow">' +
                    '<button class="btn-mini btn-nav" title="后退到上一个页面" onclick="historyStep(-1)"' +
                        (canBack ? '' : ' disabled') + '>' +
                        '<svg class="ico"><use href="#i-back"/></svg></button>' +
                    '<button class="btn-mini btn-nav" title="前进到下一个页面" onclick="historyStep(1)"' +
                        (canForward ? '' : ' disabled') + '>' +
                        '<svg class="ico"><use href="#i-forward"/></svg></button>' +
                    '<button class="btn-mini btn-nav" title="刷新当前页面" onclick="reloadCast()">' +
                        '<svg class="ico"><use href="#i-refresh"/></svg></button>' +
                    '<button class="btn-mini btn-nav" id="btnRestoreTab" title="恢复上次关闭的标签页" onclick="restoreClosedTab()">' +
                        '<svg class="ico"><use href="#i-restore"/></svg></button>' +
                    autoSwitchBtn +
                    '<input class="url" id="castUrl" value="' + esc(urlValue) + '" placeholder="输入网址后按回车跳转">' +
                    lockTip +
                '</div>';
            const input = $("castUrl");
            // 回车跳转：排除输入法组字中的回车，阻止默认提交，取事件目标的值，
            // 避免轮询恰好重建输入框时取到空值导致「回车没反应」。
            input.onkeydown = (e) => {
                if (e.key !== "Enter" || e.isComposing) return;
                e.preventDefault();
                const raw = (e.target && e.target.value) || "";
                navigateCast(raw);
            };
            // 点击地址栏即全选当前网址，直接输入新地址覆盖，不必手动选中。
            // 只在 click 时做，不用 focus：轮询重建导航条后会自动恢复焦点，
            // 那边若触发全选会把用户正在输入的半截地址抹掉。
            input.onclick = () => { try { input.select(); } catch (e) {} };
            if (focused) input.focus();
        }

        function currentSel() {
            return selectedSid ? instances[selectedSid] : null;
        }

        async function remountCurrent() {
            const sel = currentSel();
            if (sel) { frameSid = null; await mountFrame(sel); }
        }

        // 标签增减后刷新：抓屏模式重挂画面，VNC 模式只刷新导航条（避免 iframe 闪屏）。
        async function refreshAfterNavChange() {
            const sel = currentSel();
            if (!sel) return;
            if (effectiveMode(sel) === CDMP_CONST.PREVIEW_VNC) {
                await mountVncNav(sel, true);
            } else {
                await remountCurrent();
            }
        }

        async function switchTarget(tid) {
            if (screenLocked) return;
            const sel = currentSel();
            if (!sel) return;
            setPreferredTid(tid);
            if (effectiveMode(sel) === CDMP_CONST.PREVIEW_VNC) {
                // VNC 画面显示的是当前激活标签：切换后激活目标标签，
                // 无需重载 iframe（重载会闪一下），只更新导航条选中态。
                if (castState && castState.sid === sel.sid) {
                    castState.tid = tid;
                    renderCastBar(sel, true);
                }
                noteCastActivate(sel.sid);
                try {
                    await api(
                        "/api/instance/" + encodeURIComponent(sel.sid) +
                            "/targets/" + encodeURIComponent(tid) + "/activate",
                        { method: "POST" }
                    );
                } catch (e) { toast("切换标签失败: " + e.message, "error"); }
                return;
            }
            frameSid = null;
            mountFrame(sel);
        }

        async function newTarget() {
            if (screenLocked) return;
            // 统一风格弹窗（共享层必定已加载）；不再回退原生 prompt，避免风格割裂。
            if (!(CDMP_SHARED && CDMP_SHARED.ask)) return;
            const raw = await CDMP_SHARED.ask({
                title: "新建标签页", message: "输入新标签页要打开的网址，留空则打开空白页。",
                input: true, defaultValue: "about:blank", placeholder: "https://example.com", okText: "打开",
            });
            if (raw === null || raw === undefined) return;
            const url = normalizeCastUrl(raw) || "about:blank";
            const sel = currentSel();
            if (!sel) return;
            try {
                const created = await api(
                    "/api/instance/" + encodeURIComponent(sel.sid) + "/targets",
                    {
                        method: "POST",
                        headers: { "Content-Type": "application/json" },
                        body: JSON.stringify({ url: url || "about:blank" }),
                    }
                );
                if (created && created.id) setPreferredTid(created.id);
                await refreshAfterNavChange();
            } catch (e) { toast("新建标签失败: " + e.message, "error"); }
        }

        // 抓屏时发现浏览器没有任何标签页（例如被外部关闭），自动补一个空白页，
        // 与 VNC/Chrome 的行为对齐，避免画面停在"没有可抓屏的标签页"。
        // 返回新标签 id；失败返回空字符串。
        async function ensureBlankTarget(sel) {
            try {
                const created = await api(
                    "/api/instance/" + encodeURIComponent(sel.sid) + "/targets",
                    {
                        method: "POST",
                        headers: { "Content-Type": "application/json" },
                        body: JSON.stringify({ url: "about:blank" }),
                    }
                );
                const tid = created && created.id ? created.id : "";
                toast("浏览器已无标签页，已自动新建空白页以保持画面连接", "ok");
                return tid;
            } catch (e) {
                toast("自动新建空白页失败：" + e.message, "error");
                return "";
            }
        }

        async function sendCastCommand(method, params, silent = false) {
            const sel = currentSel();
            if (!sel || !castState) {
                if (!silent) toast("当前没有可操作的标签页", "error");
                throw new Error("当前没有可操作的标签页");
            }
            try {
                await api(
                    "/api/instance/" + encodeURIComponent(sel.sid) + "/cmd",
                    {
                        method: "POST",
                        headers: { "Content-Type": "application/json" },
                        body: JSON.stringify({
                            target_id: castState.tid,
                            method: method,
                            params: params || {},
                        }),
                    }
                );
            } catch (e) {
                if (!silent) toast("命令失败: " + e.message, "error");
                throw e;
            }
        }

        // 读取当前标签的 CDP 导航历史：既用于前进/后退按钮的可用状态，
        // 也保存 entryId 供 Page.navigateToHistoryEntry 使用。
        async function updateCastHistory(sel, tid) {
            if (!sel || !tid) return;
            try {
                const res = await api(
                    "/api/instance/" + encodeURIComponent(sel.sid) + "/cmd",
                    {
                        method: "POST",
                        headers: { "Content-Type": "application/json" },
                        body: JSON.stringify({
                            target_id: tid,
                            method: "Page.getNavigationHistory",
                            params: {},
                        }),
                    },
                    8000
                );
                const r = res && res.result;
                if (!r || !Array.isArray(r.entries)) return;
                castHistory = {
                    sid: sel.sid,
                    tid: tid,
                    index: Number(r.currentIndex) || 0,
                    ids: r.entries.map(e => e.id),
                };
                if (castState && castState.sid === sel.sid && castState.tid === tid) {
                    renderCastBar(sel);
                }
            } catch (e) {
                // 历史读取失败只让前进/后退保持禁用，不影响地址栏导航和刷新。
            }
        }

        // 在当前标签的浏览历史里移动一步（delta = -1 后退，+1 前进）。
        async function historyStep(delta) {
            if (screenLocked || !castState) return;
            const sel = currentSel();
            if (!sel) return;
            const hist = castHistory && castHistory.sid === sel.sid && castHistory.tid === castState.tid
                ? castHistory : null;
            if (!hist) { await updateCastHistory(sel, castState.tid); return; }
            const idx = hist.index + delta;
            const entryId = hist.ids[idx];
            if (idx < 0 || idx >= hist.ids.length || entryId === undefined) return;
            try {
                await sendCastCommand("Page.navigateToHistoryEntry", { entryId: entryId });
                await updateCastHistory(sel, castState.tid);
                setTimeout(pollCastTargets, 800);
            } catch (e) {}
        }

        function normalizeCastUrl(raw) {
            const s = (raw || "").trim();
            if (!s) return "";
            if (/^[A-Za-z][A-Za-z0-9+.-]*:/.test(s)) return s;
            if (s.startsWith("//")) return "https:" + s;
            if (/^localhost(:\d+)?(\/|\?|$)/i.test(s)) return "http://" + s;
            return "https://" + s;
        }

        async function navigateCast(rawValue) {
            if (screenLocked) return;
            // 回车时直接传事件目标的值；无参数时（兼容旧调用）再读输入框。
            const input = $("castUrl");
            const raw = rawValue !== undefined && rawValue !== null
                ? rawValue : (input ? input.value : "");
            const url = normalizeCastUrl(raw);
            if (!url) return;
            try {
                await sendCastCommand("Page.navigate", { url: url });
                toast("已导航: " + url, "ok");
                const sel = currentSel();
                setTimeout(() => {
                    if (sel && castState && castState.sid === sel.sid) {
                        updateCastHistory(sel, castState.tid);
                    }
                }, 900);
                setTimeout(pollCastTargets, 1200);
            } catch (e) {}
        }

        async function reloadCast() {
            if (screenLocked) return;
            const sel = currentSel();
            if (!sel || !castState || !castState.tid) {
                toast("当前没有可刷新的标签页", "error");
                return;
            }
            const tid = castState.tid;
            try {
                await sendCastCommand("Page.reload", { ignoreCache: false }, true);
                // 刷新后同步地址栏/历史；稍等页面开始加载再拉取，避免拿到旧条目。
                setTimeout(() => {
                    if (castState && castState.sid === sel.sid && castState.tid === tid) {
                        updateCastHistory(sel, tid);
                        pollCastTargets();
                    }
                }, 700);
                toast("已刷新", "ok");
            } catch (e) {
                toast("刷新失败: " + e.message, "error");
            }
        }

        // ---- 最近关闭标签栈：供「恢复上次关闭」按钮连续恢复 ----
        function loadClosedTabs() {
            try {
                const v = JSON.parse(localStorage.getItem(CLOSED_TABS_KEY) || "{}");
                closedTabs = (v && typeof v === "object") ? v : {};
            } catch (e) { closedTabs = {}; }
        }
        function saveClosedTabs() {
            try { localStorage.setItem(CLOSED_TABS_KEY, JSON.stringify(closedTabs)); } catch (e) {}
        }
        function pushClosedTab(sid, url, title) {
            const list = Array.isArray(closedTabs[sid]) ? closedTabs[sid] : [];
            list.push({ url: url || "about:blank", title: title || "" });
            if (list.length > 50) list.shift();  // 防止无限增长
            closedTabs[sid] = list;
            saveClosedTabs();
        }
        async function restoreClosedTab() {
            if (screenLocked) return;
            const sel = currentSel();
            if (!sel) return;
            const list = Array.isArray(closedTabs[sel.sid]) ? closedTabs[sel.sid] : [];
            const last = list[list.length - 1];
            if (!last) { toast("没有可恢复的标签页"); return; }
            try {
                const created = await api(
                    "/api/instance/" + encodeURIComponent(sel.sid) + "/targets",
                    {
                        method: "POST",
                        headers: { "Content-Type": "application/json" },
                        body: JSON.stringify({ url: normalizeCastUrl(last.url || "about:blank") }),
                    }
                );
                list.pop();
                closedTabs[sel.sid] = list;
                saveClosedTabs();
                if (created && created.id) setPreferredTid(created.id);
                toast("已恢复上次关闭的标签页", "ok");
                await refreshAfterNavChange();
            } catch (e) { toast("恢复标签页失败: " + e.message, "error"); }
        }

        // 关闭指定标签：点 × 直接关闭，不再弹确认框（与正常浏览器一致）。
        // 关闭的是当前标签时画面会自动切到相邻标签；
        // 后端在关闭最后一个标签前会补建空白页，画面不会中断。
        async function closeTargetById(tid) {
            if (screenLocked || !tid) return;
            const sel = currentSel();
            if (!sel || !castState) return;
            const list = castState.targets || [];
            const target = list.find(t => t.id === tid);
            if (!target) return;
            const wasCurrent = tid === castState.tid;
            try {
                const res = await api(
                    "/api/instance/" + encodeURIComponent(sel.sid) +
                        "/targets/" + encodeURIComponent(tid),
                    { method: "DELETE" }
                );
                // 记录关闭前的地址/标题（最后一个标签被补建空白页时，记录的仍是用户关掉的那个）。
                pushClosedTab(sel.sid, target.url, target.title);
                if (res && res.recreated && res.tid) {
                    if (wasCurrent) setPreferredTid(res.tid);
                    toast("已关闭最后一个标签，自动新建了空白页以保持画面连接", "ok");
                } else if (wasCurrent) {
                    setPreferredTid("");
                }
                await refreshAfterNavChange();
            } catch (e) { toast("关闭标签失败: " + e.message, "error"); }
        }

        // 兼容旧调用：导航条已改用每个标签的 ×，这里保留关闭当前标签的入口。
        async function closeTarget() {
            if (castState) await closeTargetById(castState.tid);
        }
