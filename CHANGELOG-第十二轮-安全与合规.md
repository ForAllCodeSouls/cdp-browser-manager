# 第十二轮：安全与合规（清单 31–36）

> 基线：`16a3bbb`（第十一轮多主机与权限）。
> 目标：在不新增第三方依赖（仅标准库 `ssl`/`socket`/`hashlib`/`re`）、沿用「有界内存 + 原子写盘 + 字段白名单 + 统一鉴权/审计」约束下，补齐会话级拦截策略、敏感信息泄漏扫描、鉴权失败锁定、TLS 证书校验报告、审计哈希链、自定义脱敏规则六项能力；工具菜单新增「安全与合规」组，主面板新增 6 个弹窗。

## 一、实现概览

| # | 功能 | 实现要点 |
|---|---|---|
| 31 | 会话级统一拦截策略 | `app/security_core.py`：策略存 `DATA_DIR/intercept_policies.json`（`{"policies":[{id,name,enabled,rules:[...]}],"sessions":{sid:policy_id}}`，策略 ≤50 条、每策略 ≤50 规则、名称 ≤40 字）；每条规则 = `pattern`（URL 通配，`*` 任意串、其余按字面转义、忽略大小写，≤200 字）+ `method`（`*` 或 GET/POST/PUT/PATCH/DELETE/HEAD/OPTIONS）+ `action` ∈ `block` / `mock` / `header` / `delay`：`mock` 需 `mock_status`（100–599）、`mock_body`（≤20000）、可选 `mock_headers`；`header` 需 `headers`（≤16 个，头名匹配 token 正则、值无换行 ≤1024）；`delay` 需 `delay_ms`（0–5000）。按实例 `sid` 挂载（`PUT/DELETE /api/intercept/sessions/{sid}`，策略不存在 404、停用 400、实例不存在 404）。后台 `_SessionRunner` 线程每 2 秒重读状态，对实例各 page 标签（最多 20 个）各起 `_TargetWorker`：独立 CDP WS 开 `Fetch.enable`（Request 阶段），收到 `Fetch.requestPaused` 调 `handle_paused_event`：命中 `block` → `Fetch.failRequest(BlockedByClient)`；`mock` → `Fetch.fulfillRequest`（状态码 + `Content-Type` 与自定义头 + base64 正文）；`header` → `Fetch.continueRequest` 合并（同名大小写不敏感去重、规则头覆盖原头）；`delay` → 线程内等待后 `Fetch.continueRequest` 放行；未命中直接放行。命中/错误计数在 `_INTERCEPT_STATS`（`hits/by_action/targets/last_ts/errors`，≤`INTERCEPT_STATS_MAX` 个 sid）。`POST /api/intercept/test` 支持对草稿规则做干跑（不落盘、不连浏览器），返回命中规则与将执行的 CDP 命令预览。前端「拦截策略」弹窗：策略列表（编辑 / 删除二次确认）、规则行（动作下拉切换 mock/header/delay 专属字段显隐）、实例与策略下拉挂载、「试运行」、会话区展示拦截中/未激活、目标数、命中与动作分布、一键卸载 |
| 32 | 敏感信息泄漏扫描 | `GET /api/leak-scan?capture_limit=&audit_limit=`：扫描最近抓包记录（`global_capture_core.security_snapshot`，默认 600、上限 2000）与审计日志尾部（默认 600、上限 2000）的文本字段（`url/tab_url/frame_url/post_data`、`req_headers/resp_headers` 的值、审计 `action/sid/host/detail`），按内置 11 类模式识别：私钥块、AWS AccessKey（`AKIA…`）、阿里云 AccessKey（`LTAI…`）、GitHub PAT、OpenAI key（`sk-…`）、Slack token、Google API key、JWT、`Bearer` 令牌、URL 内嵌口令（`user:pass@`）、`secret/token/password/…=` 键值凭据；每类带 `label/severity(pattern 规则)`，结果按 `(where, ref, kind, preview, field)` 去重，最多保留 `LEAK_MAX=200` 条并置 `truncated`；对外只返回**脱敏预览**（短值 `***`，长值前 4 后 2），URL 类只回显 `scheme://host[:port]/path`（去掉 query 与 `user:pass@`），不回传原始秘密。汇总 `by_kind/by_severity/total/scanned/patterns`。前端「泄漏扫描」弹窗展示统计摘要与发现项（严重度徽标、位置、字段、脱敏预览）。`scan_leaks` 为纯函数，可离线自检 |
| 33 | 鉴权失败速率限制与锁定 | `security_core`：按客户端 host 记录失败时间戳（`_AUTH_FAILS`，≤`AUTH_LOCK_MAX=1024` 个 host，超出淘汰前一半），`AUTH_LOCK_THRESHOLD=8` 次 / `AUTH_LOCK_WINDOW=300` 秒内达到阈值即锁定 `AUTH_LOCK_SECONDS=60` 秒；锁定期间一律 `429` + `Retry-After` 头 + `{"code":"auth_locked","detail":"鉴权失败次数过多，已临时锁定，请 N 秒后重试","retry_after":N}`（即使密钥正确）；鉴权成功调 `auth_ok(host)` 清零累计失败（不解除已生效锁定）；锁定到期视为新窗口起点（清理锁定标记与失败列表，避免旧失败使下一次失败立即再锁）。`ApiKeyGuardMiddleware` 仅在鉴权失败分支记账，并放行管理员解锁入口（`DELETE /api/auth/lockouts/*` 且带正确长期凭据）；`DELETE /api/auth/lockouts/{host}` 加入 `ADMIN_ONLY_WRITES`，操作员 403。`GET /api/auth/lockouts` 返回 `{enabled,threshold,window_sec,lock_sec,locked_count,rows:[{host,locked,fails,retry_after}]}`；锁定期内仍如实报告 `fails`（=阈值）。触发/解锁写审计 `auth.lock` / `auth.unlock`（仅 host，不含凭据）。环境变量 `AUTH_LOCK_ENABLED=0` 可整体关闭。前端「登录锁定」弹窗展示参数、锁定中/尝试中行与「解锁」 |
| 34 | TLS 证书校验报告 | `POST /api/tls/inspect {target|host, port?, timeout?}`：`target` 支持 `host`、`host:port`、`https://host:port/path`（非法 400）；`timeout` 夹 1–30 秒默认 5。先以校验证书链的方式握手（`create_default_context`，`check_hostname=True`、`CERT_REQUIRED`、TLS≥1.2）：校验失败记 `verify_error` 后用不校验证书的方式重取证书以给出完整信息；连接失败返回 `{"ok":false,"error":"连接失败：…"}` 而非 500。报告字段：`host/port/verified/verify_error/tls_version/cipher/subject/issuer/not_before/not_after/days_left/self_signed/chain[{index,subject,issuer,not_before,not_after,sha256}]/chain_len/warnings`。告警（`warnings` 中文）：校验未通过、证书已过期、30 天内临期、自签名、TLS 1.0/1.1 或更旧、未做校验。证书字段用标准库 `ssl._ssl._test_decode_cert`（临时文件 + `DER_cert_to_PEM_cert`），不引入 `cryptography`。成功写审计 `tls.inspect`。前端「TLS 证书」弹窗：目标与端口输入（Enter 触发）、结论徽标、协议/套件/主体/颁发者/有效期/剩余天数、风险提示列表与证书链 |
| 35 | 审计日志哈希链 | 每条审计记录 `row = [ts, action, sid, host, detail]`，`hash = SHA-256(prev + "|" + json(row, ensure_ascii=False, separators=(",",":")))`，起始 `prev = "0"×64`。写入侧：`store_core._audit_append_locked` 保存 `rows[-2000:]` 后由 `security_core.audit_anchor_after_write` 更新锚点文件 `DATA_DIR/audit_anchor.json`（`{count, tip, updated}`；仅当锚点 `count+1 == len(rows)` 且旧 tip 为 64 位十六进制时增量续算，否则整链重算；清空审计时 `audit_anchor_reset`）。校验：`GET /api/audit/verify` 重算全链，返回 `{ok, algo:"sha256", genesis, count, tip, anchor_ok, anchor_state:"match"|"mismatch"|"initialized", anchor_count, checked_at}`；锚点缺失时视为首次校验并初始化（`initialized`），之后任何改动/截断/删除都会 `anchor_ok=false`（`mismatch`）。导出：`GET /api/audit/export` 返回 `{format:"cdp-audit-chain", version:1, algo, genesis, exported_at, count, tip, verify, rows:[{index, ts, action, sid, host, detail, prev, hash}]}`（导出的 `detail` 为存储中的脱敏文本），写审计 `audit.export`。前端「审计链」弹窗：结论、记录数、链尾哈希、锚点状态、导出 JSON 下载 |
| 36 | 自定义脱敏规则 | `DATA_DIR/redact_rules.json`：`{"rules":[{id,name,pattern,replacement,enabled}]}`，≤50 条、名称 ≤30 字、正则 ≤160 字、替换串 ≤40 字（缺省 `***`）。校验（400 中文原因）：名称必填、正则必须可编译、**拒绝可匹配空串的表达式**、替换串必须合法（`rx.sub` 试运行不报错）；新建/更新按 `id` 合并（不带 `id` 为新建）。生效点三处：① 抓包对外输出 `_public`（仅在 `redact` 为真时，对 `url/post_data/req_headers/resp_headers` 等字符串字段递归 ≤2 层、列表取前 64 项逐项替换，原记录不改）；② 审计写入（`_mask_secrets_text` 末尾追加自定义脱敏，落盘即脱敏）；③ 审计读取展示（`GET /api/audit` 读取时 `redact_rows` 再脱敏，覆盖历史旧数据）。`POST /api/redact/preview {text}` 即时预览：返回 `{ok, text, total, truncated, hits:[{id,name,count}]}`（输入 ≤32768 字，超出截断并置 `truncated`）；停用的规则不参与。规则缓存按文件 mtime/size 失效（同路径 1 秒内不重复 stat）。前端「脱敏规则」弹窗：规则列表（编辑/删除二次确认/停用复选框）、内置脱敏项说明、表单、预览输入框（220ms 防抖 + 序号防乱序 + 命中统计） |

## 二、文件变更

| 文件 | 变更 |
|---|---|
| `app/security_core.py`（新增） | 清单 31–36 后端核心（约 1560 行）：鉴权锁定（`auth_locked/auth_fail/auth_ok/auth_unlock/auth_lock_snapshot`）、拦截策略（`_clean_rule/_clean_policy/load_intercept_state/intercept_compile/intercept_match/build_paused_commands/handle_paused_event/_TargetWorker/_SessionRunner/stop_all_intercept/intercept_snapshot`）、泄漏扫描（`LEAK_PATTERNS/scan_leaks`）、TLS（`tls_inspect/build_tls_report`）、哈希链（`audit_hash/build_audit_chain/audit_anchor_after_write/audit_anchor_reset/audit_chain_snapshot/audit_export_payload`）、脱敏（`load_redact_rules/redact_text/redact_rows/redact_preview`）；`register(app)` 注册 16 条路由；`REQUIRED_DEPS` 显式声明，走 `_m()` 与 `bind_core_deps("security_core", ...)` |
| `app/main.py` | `_mask_secrets_text` 末尾追加自定义脱敏（`has_redact_rules()` 为真才走）；`ApiKeyGuardMiddleware` 接入锁定：锁定期内 429 + `Retry-After`（管理员解锁入口例外）、鉴权失败记账（触发锁定返回 429）、鉴权成功 `auth_ok`；末尾 `_security()` + `from .security_core import *` 重导出 + `bind_core_deps` + 注册 |
| `app/global_capture_core.py` | 新增 `_custom_redact_record`（惰性取 `security_core`，无规则直接返回）、`_public` 默认掩码后调用、`security_snapshot(limit=800)`（原样浅拷贝尾部记录供扫描，不走 `_public`） |
| `app/store_core.py` | `_audit_append_locked` 落盘后调用 `_anchor_after_write(saved_rows)`；`api_audit_get` 展示前 `redact_rows`；`api_audit_clear` 清空后 `audit_anchor_reset` |
| `app/access_core.py` | `ADMIN_ONLY_WRITES` 增加 `("DELETE", "/api/auth/lockouts")`（操作员不可解锁） |
| `app/templates/index.html` | 工具菜单新增「安全与合规」组（拦截策略 / 泄漏扫描 / 登录锁定 / TLS 证书 / 审计链 / 脱敏规则 6 个入口）；`#themeArt` 前新增 6 个 `.mask`：`interceptMask`、`leakMask`、`lockoutMask`、`tlsMask`、`auditChainMask`、`redactMask`；末尾加载 `11-security.js` |
| `app/static/js/11-security.js`（新增） | 约 780 行：6 个弹窗全部交互（见上表） |
| `app/static/js/06-boot.js` | `MASK_CLOSE` 追加 `interceptMask/leakMask/lockoutMask/tlsMask/auditChainMask/redactMask` |
| `app/static/panel.css` | 「第 12 轮：安全与合规」样式：`.sec-grid` 2 列（≤760px 单列）、`.sec-list/.sec-item/.sec-summary/.sec-code/.sec-rules/.inter-rule/.ir-*`、`.badge.sev-high/.sev-medium/.sev-low`、`.sec-warns/.sec-kv/.sec-preview` 等 |
| `test_security.py`（新增） | 35 项：鉴权锁定（阈值/窗口/到期新窗口/快照/HTTP 401→429 序列/锁定期内正确密钥也 429/管理员解锁/操作员 403）、脱敏规则 CRUD/校验/预览/三处生效、泄漏扫描多模式/上限/截断/去重、拦截策略校验/匹配/四动作 CDP 命令/干跑/写失败 500/会话联动、TLS 解析/报告告警/连接失败降级、哈希链确定性/增量锚点/篡改与截断检出/校验与导出端点/清空重置 |
| `test_security_ui.js`（新增） | 85 项：6 个弹窗渲染与交互、错误提示、危险确认、防抖、入口与弹窗注册 |
| `test_module_boundaries.py` | `CORE_NAMES` 增加 `security_core`；签名用例增加 `intercept_match/scan_leaks/redact_text/tls_inspect` |
| `test_backend_batch68.py` | `401` 洪泛用例在 `mock.patch.object(security_core, "AUTH_LOCK_ENABLED", False)` 下运行（只验证 401 批量刷审计的 IO 放大路径；锁定行为由 `test_security.AuthLockTests` 覆盖），避免共享 `host=testclient` 被锁 60 秒污染后续用例 |
| `test_r4_fixes.js` | `.mask` 总数断言 36→42 |
| `test_ui.py` | 工具菜单分组标题加入「安全与合规」，组数断言 4→5 |
| `package.json` | `test:ci` 末尾接入 `test_security_ui.js` |

## 三、接口清单

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/auth/lockouts` | 锁定参数与当前 host 列表（锁定中 / 尝试中） |
| DELETE | `/api/auth/lockouts/{host}` | 管理员解锁某 host（操作员 403） |
| GET | `/api/intercept` | 策略列表、会话挂载状态与命中统计、限制常量 |
| POST | `/api/intercept/policies` | 新建 / 更新拦截策略（带 `id` 为更新；满 50 返回 400） |
| DELETE | `/api/intercept/policies/{pid}` | 删除策略（同时卸载引用它的会话） |
| PUT | `/api/intercept/sessions/{sid}` | 为实例挂载策略（`policy_id` 为空即卸载） |
| DELETE | `/api/intercept/sessions/{sid}` | 卸载并停止该实例的拦截线程 |
| POST | `/api/intercept/test` | 对已保存策略或草稿规则试运行 `{policy_id|rules, url, method}` |
| GET | `/api/leak-scan` | 敏感信息泄漏扫描（`capture_limit`、`audit_limit`） |
| POST | `/api/tls/inspect` | TLS 证书校验报告 `{target|host, port, timeout}` |
| GET | `/api/audit/verify` | 重算审计哈希链并比对锚点 |
| GET | `/api/audit/export` | 导出带 `prev/hash` 的审计链 JSON |
| GET / POST | `/api/redact/rules` | 读取 / 新建或更新自定义脱敏规则 |
| DELETE | `/api/redact/rules/{rid}` | 删除脱敏规则 |
| POST | `/api/redact/preview` | 即时预览脱敏结果与逐规则命中次数 |

变更的既有接口 / 行为：`GET /api/audit` 展示前按自定义规则脱敏；`_mask_secrets_text` 追加自定义脱敏（审计写入、抓包导出同步生效）；抓包对外输出（`/api/sniff/rows` 等）追加自定义脱敏；`ApiKeyGuardMiddleware` 鉴权失败达到阈值后返回 429 `code=auth_locked`（带 `Retry-After`），锁定期内正确密钥同样 429；`DELETE /api/auth/lockouts/*` 列为管理员专属写操作。

## 四、关键环境变量与常量

环境变量：`AUTH_LOCK_ENABLED`（默认 `1`，置 `0` 关闭锁定）、`AUTH_LOCK_THRESHOLD`（默认 8，夹 2–100）、`AUTH_LOCK_WINDOW`（默认 300 秒，夹 5–3600）、`AUTH_LOCK_SECONDS`（默认 60 秒，夹 5–3600）。
内置常量：`AUTH_LOCK_MAX=1024`、`POLICY_MAX=50`、`RULES_PER_POLICY=50`、`DELAY_MAX_MS=5000`、`MOCK_BODY_MAX=20000`、`HEADERS_MAX=16`、`INTERCEPT_REFRESH_SEC=2.0`（每会话最多 20 个 page 目标）、`LEAK_MAX=200`、`LEAK_TEXT_MAX=32768`、`LEAK_DEFAULT_LIMIT=600`、`TLS_TIMEOUT_DEFAULT=5.0`、`TLS_CHAIN_MAX=10`、`REDACT_MAX=50`、`REDACT_PREVIEW_MAX=20000`、审计链存储窗口 2000 条。

## 五、风险点与兼容性

- **429 锁定是全局按 host 生效的**：同一 host（含 NAT 后多客户端、同机多标签页）共享失败计数；锁定期内即使提供正确密钥也返回 429，需等待到期或由管理员在「登录锁定」弹窗解锁（`DELETE /api/auth/lockouts/{host}`，仅长期管理员凭据可用）。忘记 `API_KEY` 且被锁时，可等待 `AUTH_LOCK_SECONDS` 或重启服务（失败计数只在内存）；也可用 `AUTH_LOCK_ENABLED=0` 临时关闭。锁定状态不落盘，重启即清零。
- **对既有测试的影响（已处理）**：`TestClient` 的客户端 host 固定为 `testclient`，同一进程内所有用例共享同一 host。`test_backend_batch68` 的 20 次 401 洪泛用例会在第 9 次起收到 429 并锁住后续用例，故该用例显式关闭锁定开关（其断言目标仍是 401 批量刷审计的 IO 放大，锁定行为由 `test_security.py` 独立覆盖）。其余既有用例因「鉴权成功即清零」不再累计。
- **拦截策略是实验性网络改写**：仅在实例挂载且策略启用时生效；`Fetch` 域挂接会接管该 page 的所有请求（未命中规则直接 `continueRequest`，不改头不改体），但页面 DevTools 的 Network 面板显示与缓存行为可能与未挂接时略有差异；线程按 2 秒轮询同步挂载状态，最多跟踪 20 个 page、每个 page 一个 CDP 连接；进程重启后会话挂载关系保留在 `intercept_policies.json`，但需要重新进入挂载态（启动时不自动恢复线程，需重新保存/挂载）。`delay` 动作在单目标线程内 `sleep`，延迟期间该目标的后续 `requestPaused` 会排队（CDP 本身按请求串行暂停）。
- **泄漏扫描只做静态模式识别**：不解析二进制、不解码 base64 / gzip，仅覆盖文本字段；内置模式追求低误报，可能漏报自定义格式凭据（可配合清单 36 自定义脱敏规则覆盖已知格式）。扫描结果只在内存，不写审计原值。
- **TLS 报告不做信任锚校验之外的 PKI 验证**：不校验证书吊销（OCSP/CRL），`chain` 取自服务端实际发送的证书链（标准库 `get_unverified_chain`），`days_left` 以 UTC 到期时间减当前时间计算，可能为负（已过期）；`verify_error` 为 Python `ssl` 原始英文原因，前端原样展示。目标主机解析走系统 DNS，探测由服务端发起（内网 SSRF 面与既有远程主机代理同级，仅管理员/操作员可写路径触发不受限，viewer 只读不受影响）。
- **审计哈希链不做外部时间戳/签名**：只能发现「存储后被改动 / 截断 / 删除」（需锚点文件 `audit_anchor.json` 未被同时篡改；同时改写审计文件与锚点并重算全链可以伪造 tip，属于无密钥哈希链的固有边界）。审计文件只保留最近 2000 条，锚点计数与实际条数不一致时自动整链重算并标 `initialized`。导出文件含脱敏后的 `detail`，敏感字段仍建议按组织规范保管。
- **自定义脱敏规则的边界**：规则对所有用户生效（含抓包输出、审计写入与审计展示），配置错误（如过宽正则）可能把正常文本替换掉；保存前有正则合法性与空串匹配校验，但无法评估业务语义。替换串不能引用捕获组（按字面替换）。规则上限 50 条，正则过长时替换开销随输入线性增长，预览输入限制 32768 字。
- **对既有测试与前端断言的影响**：新增 6 个 `.mask` → `test_r4_fixes.js` 的 mask 数 36→42；工具菜单新增 1 组 → `test_ui.py` 组数 4→5；`test_module_boundaries.py` 纳入 `security_core`。

## 六、验证结果

- 后端：`python -m unittest test_security` → **35 tests OK**；`python -m unittest test_module_boundaries` → **3 tests OK**；受锁定串扰影响的 `test_security test_backend_batch68 test_backend_p0_fixes test_tickets_api test_monitor_sync_api test_prefs_sync_api` → **128 tests OK**；全量 `python -m unittest discover -p "test_*.py"` → **1015 tests OK（skipped=7）**。
- 前端：`node --check` 全部 `app/static/js/*.js` 与新增测试脚本通过；`npm run test:ci` 退出码 0（含 `test_security_ui.js` 85 passed、`test_access_ui.js` 88 passed、`test_r4_fixes.js` 45 passed）。
- 语法与编码：`python -m py_compile` 对改动/新增的 7 个 Python 文件通过；源码乱码扫描 0 命中。
- 已知观察：`test_multihost.IntegrationTests.test_remote_create` 在调试运行（并发注入打印）中仍偶发一次 502，正常全量运行中通过；与第十一轮记录一致，列为待观察项，未确认与本轮改动的因果关系。
