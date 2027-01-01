        const $ = (id) => document.getElementById(id);

        // ---- 全应用多语言（中 / 英 / 日）----
        // 采用 DOM 文本节点自动翻译：key 为界面原文（中文），value 为其它语言。
        // 这样无需改动海量 onclick/innerHTML，静态与动态插入的文案都能即时切换；
        // 切回中文时从 WeakMap 恢复原文。字典未收录的中文保持原样，不影响功能。
        const I18N = {
            "CDP Browser Manager": {en:"CDP Browser Manager", ja:"CDP ブラウザマネージャー"},
            "完整 / 无头双内核 · VNC / CDP 抓屏可切换 · 用户目录可临时/持久": {en:"Full / headless dual engine · switchable VNC / CDP capture · temporary or persistent profiles", ja:"フル/ヘッドレスデュアルエンジン · VNC/CDP 画面切替可 · プロファイル一時/永続"},
            "仅限合法授权的自动化测试与内网使用，禁止用于任何非法用途": {en:"For authorized automation and internal use only. Illegal use is prohibited.", ja:"正規に許可された自動テストと社内利用のみ。不正利用は禁止です。"},
            "运行日志": {en:"Logs", ja:"ログ"},
            "开发者工具": {en:"Dev Tools", ja:"開発ツール"},
            "密钥": {en:"Key", ja:"キー"},
            "远程": {en:"Remote", ja:"リモート"},
            "分享": {en:"Share", ja:"共有"},
            "设置": {en:"Settings", ja:"設定"},
            "屏幕锁": {en:"Screen Lock", ja:"画面ロック"},
            "工具": {en:"Tools", ja:"ツール"},
            "更多工具：自动化 / 运维治理 / 录制 / 界面": {en:"More tools: automation / operations / recording / UI", ja:"その他のツール: 自動化 / 運用 / 録画 / UI"},
            "打开/收起右侧运行日志": {en:"Show/hide the runtime logs panel", ja:"実行ログパネルの表示/非表示"},
            "实例列表（点击切换画面）": {en:"Instances (click to switch view)", ja:"インスタンス一覧（クリックで切替）"},
            "持久目录（保留登录态）": {en:"Persistent profiles (keep login state)", ja:"永続プロファイル（ログイン状態を保持）"},
            "暂无可显示的画面": {en:"No view available", ja:"表示できる画面がありません"},
            "还没有运行中的浏览器实例。点下方按钮几秒内即可开始；需要保留登录态，请用左侧「持久实例」的 + 新建。": {en:"No browser instance is running yet. Use the button below to start one in seconds; to keep your login state, press + under “Persistent” on the left.", ja:"実行中のブラウザインスタンスはまだありません。下のボタンから数秒で開始できます。ログイン状態を保持するには、左の「永続インスタンス」の + から作成してください。"},
            "更多设置（可选）": {en:"More settings (optional)", ja:"詳細設定（任意）"},
            "画面已锁定": {en:"Screen locked", ja:"画面がロックされています"},
            "解锁画面": {en:"Unlock screen", ja:"画面のロックを解除"},
            "收起右侧面板": {en:"Collapse the right panel", ja:"右パネルを折りたたむ"},
            "原生 DevTools ↗": {en:"Native DevTools ↗", ja:"ネイティブ DevTools ↗"},
            "开始抓包": {en:"Start capture", ja:"傍受開始"},
            "停止抓包": {en:"Stop capture", ja:"傍受停止"},
            "未连接": {en:"Disconnected", ja:"未接続"},
            "抓包中": {en:"Capturing", ja:"傍受中"},
            "元素": {en:"Elements", ja:"要素"},
            "控制台": {en:"Console", ja:"コンソール"},
            "源码": {en:"Sources", ja:"ソース"},
            "网络": {en:"Network", ja:"ネットワーク"},
            "性能": {en:"Performance", ja:"パフォーマンス"},
            "内存": {en:"Memory", ja:"メモリ"},
            "应用": {en:"Application", ja:"アプリケーション"},
            "安全": {en:"Security", ja:"セキュリティ"},
            "设备": {en:"Devices", ja:"デバイス"},
            "CDP台": {en:"CDP Console", ja:"CDP コンソール"},
            "录制中": {en:"Recording", ja:"録画中"},
            "清空": {en:"Clear", ja:"クリア"},
            "请求操作": {en:"Request actions", ja:"リクエスト操作"},
            "复制为 cURL (bash)": {en:"Copy as cURL (bash)", ja:"cURL としてコピー (bash)"},
            "复制为 cURL (cmd)": {en:"Copy as cURL (cmd)", ja:"cURL としてコピー (cmd)"},
            "复制为 Python (requests)": {en:"Copy as Python (requests)", ja:"Python としてコピー (requests)"},
            "复制为 Python (httpx)": {en:"Copy as Python (httpx)", ja:"Python としてコピー (httpx)"},
            "复制请求地址": {en:"Copy request URL", ja:"リクエスト URL をコピー"},
            "编辑并重新发送": {en:"Edit and resend", ja:"編集して再送信"},
            "扫描此请求敏感信息": {en:"Scan this request for secrets", ja:"このリクエストをスキャン"},
            "发送": {en:"Send", ja:"送信"},
            "取消": {en:"Cancel", ja:"キャンセル"},
            "方法": {en:"Method", ja:"メソッド"},
            "请求头（JSON）": {en:"Request headers (JSON)", ja:"リクエストヘッダ (JSON)"},
            "请求体": {en:"Request body", ja:"リクエスト本文"},
            "敏感信息扫描": {en:"Secret scan", ja:"シークレット検査"},
            "批量导出脚本": {en:"Batch export scripts", ja:"スクリプトを一括書き出し"},
            "请求编辑重放": {en:"Request edit & replay", ja:"リクエスト編集と再生"},
            "API 触发重放": {en:"API trigger replay", ja:"API トリガー再生"},
            "立即扫描": {en:"Scan now", ja:"今すぐ検査"},
            "Python 脚本": {en:"Python script", ja:"Python スクリプト"},
            "开启/关闭拦截": {en:"Toggle interception", ja:"傍受の切替"},
            "关闭": {en:"Close", ja:"閉じる"},
            "语言": {en:"Language", ja:"言語"},
            "中文": {en:"Chinese", ja:"中国語"},
            "英文": {en:"English", ja:"英語"},
            "日文": {en:"Japanese", ja:"日本語"},
            "主题": {en:"Theme", ja:"テーマ"}
        };
        let currentLang = CDMP_CONST.LANG_ZH;
        try {
            const saved = localStorage.getItem(CDMP_CONST.STORAGE.lang);
            if ([CDMP_CONST.LANG_ZH, CDMP_CONST.LANG_EN, CDMP_CONST.LANG_JA].includes(saved)) {
                currentLang = saved;
            }
        } catch (e) {}
        const _i18nText = new WeakMap();
        const _i18nAttr = new WeakMap();
        let _i18nApplying = false;
        function i18nLookup(text) {
            const t = String(text || ""), hit = I18N[t];
            return (hit && hit[currentLang]) ? hit[currentLang] : null;
        }
        const _i18nExplicit = new WeakMap();
        // R3-06：显式标记的元素只翻译标记指定的 key，不受 data-i18n-raw 容器影响。
        // 这样「容器整体是用户数据」与「容器里个别静态项可翻译」可以同时成立。
        function applyExplicit(node) {
            if (!node || !node.getAttribute) return;
            const key = node.getAttribute("data-i18n");
            if (key) {
                const raw = _i18nExplicit.has(node) ? _i18nExplicit.get(node) : node.textContent;
                _i18nExplicit.set(node, raw);
                const text = currentLang === CDMP_CONST.LANG_ZH ? raw : (i18nLookup(key) || raw);
                if (node.textContent !== text) node.textContent = text;
            }
            const titleKey = node.getAttribute("data-i18n-title");
            if (titleKey) {
                const store = _i18nAttr.get(node) || {};
                const rawTitle = store._explicitTitle !== undefined
                    ? store._explicitTitle : node.getAttribute("title");
                store._explicitTitle = rawTitle;
                const title = currentLang === CDMP_CONST.LANG_ZH ? rawTitle : (i18nLookup(titleKey) || rawTitle);
                if (node.getAttribute("title") !== title) {
                    if (title === null) node.removeAttribute("title");
                    else node.setAttribute("title", title);
                }
                _i18nAttr.set(node, store);
            }
            // 图标按钮的 aria-label 同样按显式 key 翻译（无可见文字，读屏依赖它）
            const ariaKey = node.getAttribute("data-i18n-aria-label");
            if (ariaKey) {
                const store = _i18nAttr.get(node) || {};
                const rawAria = store._explicitAria !== undefined
                    ? store._explicitAria : node.getAttribute("aria-label");
                store._explicitAria = rawAria;
                const aria = currentLang === CDMP_CONST.LANG_ZH ? rawAria : (i18nLookup(ariaKey) || rawAria);
                if (node.getAttribute("aria-label") !== aria) {
                    if (aria === null) node.removeAttribute("aria-label");
                    else node.setAttribute("aria-label", aria);
                }
                _i18nAttr.set(node, store);
            }
        }
        function i18nWalk(node) {
            if (!node) return;
            if (node.nodeType === 3) {
                const raw = _i18nText.has(node) ? _i18nText.get(node) : node.nodeValue;
                _i18nText.set(node, raw);
                const translated = currentLang === CDMP_CONST.LANG_ZH ? raw : (i18nLookup(raw) || raw);
                if (node.nodeValue !== translated) node.nodeValue = translated;
            } else if (node.nodeType === 1) {
                const explicitText = !!(node.hasAttribute && node.hasAttribute("data-i18n"));
                const explicitTitle = !!(node.hasAttribute && node.hasAttribute("data-i18n-title"));
                const explicitAria = !!(node.hasAttribute && node.hasAttribute("data-i18n-aria-label"));
                // 显式标记优先：静态项按指定 key 翻译，不再按自身文本猜字典 key。
                if (explicitText || explicitTitle || explicitAria) {
                    applyExplicit(node);
                    // data-i18n 会整体替换 textContent；仅属性标记（title / aria）时
                    // 仍要处理内部显式标记的后代（如按钮里的 <span data-i18n>），
                    // 但未标记的子文本不自动翻，避免把其中的运行时数据误翻。
                    if (!explicitText) {
                        Array.prototype.forEach.call(
                            node.querySelectorAll("[data-i18n],[data-i18n-title],[data-i18n-aria-label]"),
                            applyExplicit);
                    }
                }
                // 文本整体显式替换完了就不必再走子节点；仅属性标记的节点
                // （如带 data-i18n-aria-label 的输入框）仍要处理 placeholder 等其余属性。
                if (explicitText) return;
                // M-08/R3-06 防误翻：标记容器内的文本是运行时数据（实例名、日志、
                // 远端主机名、持久目录名等），即使恰好与字典 key 相同也不翻译；
                // 容器内显式标记的静态项仍由上面的分支按需翻译。
                if (node.hasAttribute && node.hasAttribute("data-i18n-raw")) {
                    Array.prototype.forEach.call(
                        node.querySelectorAll("[data-i18n],[data-i18n-title],[data-i18n-aria-label]"), applyExplicit);
                    return;
                }
                ["title", "placeholder"].forEach(function (attr) {
                    if (attr === "title" && explicitTitle) return; // 已按显式 key 翻译，避免被通用规则覆盖
                    if (!node.hasAttribute(attr)) return;
                    const key = "_" + attr;
                    const raw = _i18nAttr.has(node) && _i18nAttr.get(node)[key] !== undefined
                        ? _i18nAttr.get(node)[key] : node.getAttribute(attr);
                    const store = _i18nAttr.get(node) || {};
                    store[key] = raw; _i18nAttr.set(node, store);
                    const translated = currentLang === CDMP_CONST.LANG_ZH ? raw : (i18nLookup(raw) || raw);
                    if (node.getAttribute(attr) !== translated) node.setAttribute(attr, translated);
                });
                Array.prototype.forEach.call(node.childNodes, i18nWalk);
            }
        }
        function applyLang(lang) {
            if (lang) currentLang = lang;
            try { localStorage.setItem(CDMP_CONST.STORAGE.lang, currentLang); } catch (e) {}
            document.documentElement.setAttribute("lang", currentLang === CDMP_CONST.LANG_ZH ? "zh-CN"
                : (currentLang === CDMP_CONST.LANG_JA ? CDMP_CONST.LANG_JA : CDMP_CONST.LANG_EN));
            const sel = $("langSelect"); if (sel) sel.value = currentLang;
            _i18nApplying = true;
            try { i18nWalk(document.body); } finally { _i18nApplying = false; }
        }
        function setLang(lang) { applyLang(lang); pushPrefs(); }
        // R3-06：observer 拿到的是新增节点本身，看不到「父容器是 raw」这个上下文，
        // 因此这里要向上查祖先；否则动态插入的用户数据仍会被误翻。
        function insideRawContainer(node) {
            let p = node && node.nodeType === 1 ? node.parentElement : null;
            while (p) {
                if (p.hasAttribute && p.hasAttribute("data-i18n-raw")) return true;
                p = p.parentElement;
            }
            return false;
        }
        // 动态插入的 DOM（如实例卡片、弹窗）也即时翻译；忽略自身改动触发的回调。
        try {
            const _i18nObserver = new MutationObserver(function (muts) {
                if (_i18nApplying) return;
                muts.forEach(function (m) {
                    if (m.type === "childList") {
                        Array.prototype.forEach.call(m.addedNodes, function (n) {
                            // data-i18n-raw 容器内的新增节点整体不翻译（运行时数据），
                            // 但其中带 data-i18n* 显式标记的静态项仍要按当前语言翻译。
                            if (n.nodeType === 1 && insideRawContainer(n)) {
                                if (n.hasAttribute("data-i18n") || n.hasAttribute("data-i18n-title")
                                    || n.hasAttribute("data-i18n-aria-label")) {
                                    applyExplicit(n);
                                }
                                Array.prototype.forEach.call(
                                    n.querySelectorAll("[data-i18n],[data-i18n-title],[data-i18n-aria-label]"), applyExplicit);
                                return;
                            }
                            i18nWalk(n);
                        });
                    }
                });
            });
            _i18nObserver.observe(document.body, { childList: true, subtree: true });
        } catch (e) {}

        let instances = {};
        let profiles = [];
        // /api/list 聚合失败信息：远端主机离线/401、本机 Docker 目录读取失败。
        // 以前后端给了 host_errors 却没人读，那台机器的实例会静默消失。
        let hostErrors = [];
        let profilesError = "";
        // 远端主机的持久目录：{host, host_name, name, volume, created, used_by}，
        // 与本机 profiles 分开存，避免把远端卷误当成可在「复用」里挂载的本机卷。
        let remoteProfiles = [];
        let selectedSid = null;
        // 手机端详情栏「端点与工具」是否展开（≤640px 默认收起次要信息，桌面端始终全展开）
        let detailMoreOpen = false;
        let frameSid = null;        // 当前 iframe 加载的实例 sid
        let frameGen = 0;           // iframe 挂载代次，作废旧挂载的迟到回调
        let frameTimer = null;
        let currentFrameUrl = "";
        let castState = null;       // {sid, targets, tid, sig} 当前展示状态
        let castHistory = null;     // {sid, tid, index, ids} 当前标签的 CDP 导航历史
        let castPreferredTid = "";  // 用户期望抓屏的标签 id；清帧时保留，避免切换被重置
        let castActivatePending = null; // {sid, until} UI 主动 /activate 后的竞态保护窗口
        // 每个实例最近关闭的标签栈（url+title），供「恢复上次关闭」连续恢复；持久化到本地。
        const CLOSED_TABS_KEY = CDMP_CONST.STORAGE.closedTabs;
        let closedTabs = {};        // sid -> [{url, title}, ...]，末尾为最近关闭
        let castWs = null;          // 抓屏 WebSocket（manager 代理）
        let castGen = 0;            // 抓屏连接代数，切换实例/标签时作废旧连接
        let castDocMouseup = null;  // bindCastInput 挂在 document 上的 mouseup，重挂载前先解绑，避免累积
        let logsOpen = false;       // 右侧日志抽屉是否打开（顶栏滑动开关控制）
        let logsLoadedAt = 0;       // 日志拉取节流时间戳
        let screenLocked = false;   // 屏幕锁：拦截画面输入，防止脚本执行时误点击
        let frameRetryCount = 0;    // 画面断连自动重试次数（容器重启等瞬时故障自愈）
        let frameRetryTimer = null;
        let vncRefresh = "standard"; // 全局 VNC 刷新档（服务端持久化，所有实例统一）
        // 实例列表按主机筛选：all / local / 远端 host id，持久化到 localStorage
        const HOST_FILTER_KEY = CDMP_CONST.STORAGE.hostFilter;
        let hostFilter = "all";
        // 实例列表搜索关键字：纯本地临时筛选，不进跨主机偏好同步。
        const INSTANCE_SEARCH_KEY = CDMP_CONST.STORAGE.instanceSearch;
        let instanceSearch = "";
        // 主机侧分组折叠（第 11 轮清单 25）：{组名: true=收起}，随 UI 偏好跨主机同步。
        let hostGroupsCollapsed = {};
        // 按主机差异化默认（清单 30）：{host_id: {engine, launcher, stealth, timezone}}。
        let hostPrefs = {};
        // 当前凭据角色（清单 28）：/api/auth/whoami 返回 {role, kind, is_admin, can_write}。
        let authInfo = { role: "admin", kind: "open", auth_required: false, is_admin: true, can_write: true };
        // 监控主面板：{sid: {ws, canvas, gen, tid, host}}，勾选列表与面板开关都持久化
        const MONITOR_KEY = CDMP_CONST.STORAGE.monitorSids;
        const MONITOR_VIEW_KEY = CDMP_CONST.STORAGE.monitorView;
        let monitorSids = [];
        let monitorCards = {};
        let monitorGen = 0;
        let monitorViewOpen = false;
        // 跨主机同步：逻辑时钟 rev + 防止同步回环/并发的标记。
        // 本机与各远端共享一份 sid 清单：勾选时 push 到所有主机，平时 pull 取
        // rev 最大者为准。applyRemoteSids 只更新数据不回推，避免 A→B→A 回环。
        let monitorRev = 0;
        // R3-13：rev 相等时不再「后到者覆盖」。tiebreak 是本轮胜者的稳定键；
        // null 表示本地权威（首轮从 localStorage 恢复或刚 push 过），同 rev 远端一律忽略。
        let monitorRevTiebreak = null;
        function monitorTieKey(sids, host) {
            const norm = (Array.isArray(sids) ? sids : []).filter(x => typeof x === "string").slice().sort();
            return String(host || "") + "|" + JSON.stringify(norm);
        }
        let monitorPushing = false;   // push 与 pull 分开守卫
        let monitorPushAgain = false; // 整清单脏标记（无细粒度变更时用）
        let monitorChangeQueue = [];  // push 期间发生的细粒度变更队列，逐个补推不丢失
        let monitorPulling = false;
        let monitorPullTimer = null;
        // UI 偏好跨主机同步：主题/语言/主机筛选/分组折叠。整份 LWW，
        // 与 monitor sids 共用 WS 通道和 pull 兜底；applyingRemotePrefs 防止回环。
        const UI_PREFS_REV_KEY = CDMP_CONST.STORAGE.uiPrefsRev;
        let uiPrefsRev = 0;
        let prefsPushing = false;
        let prefsPushAgain = false;
        let applyingRemotePrefs = false;
        try { uiPrefsRev = Math.max(0, Number(localStorage.getItem(UI_PREFS_REV_KEY)) || 0); } catch (e) {}
        // 本机 manager 的状态广播通道：写入即时到达，5 秒 pull 仅为断线兜底。
        let stateWs = null;
        let stateWsRetry = null;
        let stateWsManualClose = false;
        // 页面刷新后若上次停在监控面板，等首轮实例数据到位再自动切过去。
        let pendingMonitorRestore = false;
        // 实例列表分组折叠状态：持久化，刷新后保持用户的展开/收起选择。
        const GROUP_STATE_KEY = CDMP_CONST.STORAGE.groups;
        let groupsCollapsed = { temp: false, persist: false, profiles: false };
        // 全局侧栏显隐：普通视图与监控面板都生效，持久化到浏览器本地。
        const SIDEBAR_KEY = CDMP_CONST.STORAGE.sidebarHidden;
        let sidebarHidden = false;
        // 后台省流：标签页不可见/窗口失焦时断开画面通道，回前台立即重挂。
        let bgEcoMode = false;
        // 只读分享：一份全局配置；dragSid 同时用于分享区与监控面板的拖放排序。
        let shareConfig = { sids: [], ttl: 86400, token: "", expires: 0, url: "", active: false };
        let shareDirty = false;
        let dragSid = "";
        let busy = false;

        // ---- 多主机与鉴权：浏览器只连本机面板，远端由服务端代理 ----
        const API_KEY_STORAGE = CDMP_CONST.STORAGE.apiKey;
        let apiKey = "";
        let hosts = [];
        let authRequired = false;
        try { apiKey = localStorage.getItem(API_KEY_STORAGE) || ""; } catch (e) {}

        function authHeaders() { return CDMP_SHARED.authHeaders(apiKey); }
