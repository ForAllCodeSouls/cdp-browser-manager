# 第十一轮：多主机与权限（清单 25–30）

> 基线：`353d630`（第十轮自动化与脚本）。
> 目标：在不新增第三方依赖、沿用「有界内存 + 原子写盘 + 字段白名单 + 统一鉴权/审计」约束下，补齐多主机分组与标签、跨主机统一搜索、主机延迟与拓扑视图、分级角色权限、高危操作白名单与二次审批、按主机差异化偏好六项能力。

## 一、实现概览

| # | 功能 | 实现要点 |
|---|---|---|
| 25 | 多主机分组与标签 | `app/access_core.py`：`DATA_DIR/host_meta.json` 存每台主机的 `group`（≤30 字）与 `tags`（≤8 个、每个 ≤20 字），上限 `HOST_META_MAX=500` 台；`GET /api/hosts` 每项附带 `group/tags`，`PUT /api/hosts/{host_id}/meta` 保存（空 group+tags 即删除条目），删除主机时同步清理。主面板主机筛选重写为 `renderHostFilter`：分组显示可折叠芯片（`aria-expanded` + 折叠态持久化到 `hostGroupsCollapsed`），未分组主机平铺在后，主机芯片 `title` 拼入分组与标签；远程主机列表展示分组/标签徽标与「分组/标签」编辑弹窗（`hostMetaMask`） |
| 26 | 跨主机统一搜索 | `GET /api/search?q=&limit=&types=`：一次查询 `hosts` / `instances` / `capture` / `audit` / `snippets` 五类（关键字按空格拆分 AND 匹配，`q` 截 80 字，`limit` 夹 1–20 默认 8），单源异常隔离记入 `errors`，`truncated` 标记是否被截断；前端统一搜索弹窗（`searchMask`，220ms 防抖 + Enter 立即搜）把已聚合的远端实例按同一口径合并进结果，点击结果分别切换主机筛选 / `jumpToInstance` / 打开抓包·审计·片段面板 |
| 27 | 主机延迟与拓扑视图 | `GET /api/hosts/topology[?force=1]`：本机直接取 `INSTANCES` 运行/总数；远端并发（`TOPO_WORKERS=4`、超时 `TOPO_TIMEOUT=3` 秒）探测 `/api/health` 计往返延迟、再取 `/api/instances/count`；结果缓存 `TOPO_TTL=5` 秒（`cached` 标记），每主机保留最近 `TOPO_HISTORY_MAX=20` 次采样统计在线率 / 平均 / 最大延迟；探测失败仍返回行并附离线错误原因。前端 `topoMask` 以卡片网格展示状态、延迟、在线率、实例数、分组/标签与错误；打开时 8 秒可见轮询刷新 |
| 28 | 分级角色权限 | `admin`（管理员）/ `operator`（操作员）/ `viewer`（观察员）三档：`API_KEY` 为 admin；新增环境变量 `OPERATOR_KEYS`、`VIEWER_KEYS`（逗号分隔长期 key）；`LINK_TOKENS` 条目可带 `role` 与 `name`；短期票据继承签发时的角色（`_TICKET_ROLES`）。`ApiKeyGuardMiddleware` 鉴权通过后调用 `role_denies`：viewer 仅允许 GET/HEAD/OPTIONS 与 `/api/ticket`，其余写操作 403 `code=role_forbidden`；operator 命中 `ADMIN_ONLY_WRITES`（令牌、主机增删改、分享、配置导入、审计/风险策略/保险库等）返回管理员专属提示。`GET /api/auth/whoami` 返回当前角色、凭据来源与角色列表；前端顶栏展示角色徽标（观察员附「只读」并给 `body` 加 `role-viewer`），`api()` 对写请求前置拦截不发网络请求 |
| 29 | 高危操作白名单与二次审批 | 内置 6 个高危动作（`audit.clear` / `sniff.clear` / `exec_history.clear` / `instances.stop_all` / `config.restore` / `hosts.delete`），默认启用前 5 个；`GET/POST /api/risk-policy` 读写白名单（`DATA_DIR/risk_policy.json`，未知动作 400）。受保护接口缺少有效审批信息时抛 `ApprovalRequired` → 428 `{approval_required:true, action, label, target, code:"approval_required", detail}`；`POST /api/approval/request` 校验角色后签发一次性 `X-Approval-Id` + 6 位 `X-Approval-Code`（TTL `PROOF_TTL=120` 秒，最多 `APPROVAL_MAX=200` 条，错码 `APPROVAL_TRIES=5` 次即作废，动作/目标不符拒绝，成功即消费），日志与审计不记录明文码（仅存 SHA-256 摘要，`approval.issue` / `approval.consume` 审计）。前端 `api()` 捕获 428 → 统一危险样式确认框（`CDMP_SHARED.ask`）→ 确认后申请审批码并只带 `X-Approval-Id/Code` 重试一次；取消抛 `cancelled` 错误且不发审批码。远程代理仅额外转发这两个头 |
| 30 | 按主机差异化偏好 | `hostPrefs`（`localStorage` + `/api/prefs` 同步字段）按主机 id 覆盖 `engine` / `launcher` / `stealth` / `timezone`（枚举与长度白名单、时区禁止 `..` 且匹配正则，最多 200 台，字段全非法的条目整条丢弃）；新建实例弹窗切换主机时应用对应默认并提示「已设置默认 / 未设置差异化默认」，提供「设为该主机默认 / 清除该主机默认」；`collectPrefs` / `applyRemotePrefs` 接入 `hosts groupsCollapsed` 与 `hostPrefs` 随偏好跨主机同步 |

## 二、文件变更

| 文件 | 变更 |
|---|---|
| `app/access_core.py`（新增） | 清单 25–30 后端核心：主机元数据读写与清理、角色判定 / 越权判定、whoami、风险策略持久化、审批码签发/校验/异常处理器（428）、五类统一搜索与 `api_search`、延迟采样与拓扑快照、`register(app)` 注册 7 条路由；`REQUIRED_DEPS` 显式声明依赖，走 `_m()` 与 `bind_core_deps("access_core", ...)` |
| `app/main.py` | 新增 `OPERATOR_KEYS` / `VIEWER_KEYS`（`long_lived_key_ok` 接受）；`_TICKET_ROLES` 与 `ticket_create(role)` / `ticket_role`；`ApiKeyGuardMiddleware` 接入角色越权判定（403 `code=role_forbidden`）；`/api/ticket` 按当前凭据角色签发；`/remote/{host_id}/...` 仅转发 `x-approval-id` / `x-approval-code`；`stop_all` 接入 `instances.stop_all` 审批；`/api/instances/count` 返回 `{running,total}`；末尾 `_access()` + 绑定并注册 `access_core` |
| `app/hosts_core.py` | `GET /api/hosts` 每项附 `group/tags`；删除主机先过 `hosts.delete` 审批并清理元数据；`GET /api/link/tokens` 返回 `role/name/roles`；`POST /api/link/token` 必须长期凭据，可选体 `{role,name}`（非法 400，空体默认 admin 兼容旧客户端） |
| `app/store_core.py` | `DELETE /api/audit` 接入 `audit.clear` 审批 |
| `app/global_capture_core.py` | `POST /api/sniff/clear` 接入 `sniff.clear` 审批 |
| `app/automation_core.py` | `DELETE /api/exec-history` 接入 `exec_history.clear` 审批 |
| `app/features_core.py` | `POST /api/config/import` 接入 `config.restore` 审批 |
| `app/monitor_core.py` | `api_ui_prefs_set` 白名单增加 `hostGroupsCollapsed`（≤100 项、键 ≤40 字、bool）与 `hostPrefs`（≤200 台、字段白名单与时区校验） |
| `app/static/js/00-shared.js` | `STORAGE` 新增 `hostGroups` / `hostPrefs`；`requestJson` 失败对象附加 `status`、`code` 与 `approval`（428 时） |
| `app/static/js/01-i18n.js` | 新增全局 `hostGroupsCollapsed` / `hostPrefs` / `authInfo` 初值 |
| `app/static/js/03-instances.js` | `api()` 写请求角色前置拦截、428 确认 → 申请审批码 → 带审批头仅重试一次（取消标记 `cancelled` 且不申请）；按主机差异化偏好：`applyHostPrefsToCreate` / `updateHostPrefHint` / `onCreateHostChange` / `saveHostPrefFromCreate` / `clearHostPrefForCreate`，`openCreate` 末尾应用当前主机默认 |
| `app/static/js/04-monitor.js` | `collectPrefs` 收集并规范化 `hostGroupsCollapsed` / `hostPrefs`；`applyRemotePrefs` 应用并落本地 |
| `app/static/js/05-tools.js` | `toggleHostGroup`；重写 `renderHostFilter`（分组折叠芯片 + 未分组平铺 + 失效筛选回落 all）；`openHostMetaEdit` / `closeHostMetaEdit` / `saveHostMetaEdit` |
| `app/static/js/02-core.js` | 远程主机列表展示分组/标签徽标与「分组/标签」按钮；`addRemoteHost` / `delRemoteHost` / `genLinkToken` / `revokeLinkToken` 改走 `api()`（删除取消处理）；`ROLE_LABELS` 与 `renderLinkTokens` 角色徽标 + 备注名；启动后调用 `loadWhoami()` |
| `app/static/js/06-boot.js` | `MASK_CLOSE` 增加 `searchMask` / `topoMask` / `riskMask` / `hostMetaMask` |
| `app/static/js/10-access.js`（新增） | 角色徽标与 `roleWriteDenied`、`loadWhoami`、`confirmHighRisk`、`requestApprovalCode`；统一搜索（防抖、序号防乱序、五类结果渲染、远端实例合并、点击定位）；拓扑弹窗（卡片渲染、可见轮询、force 刷新、错误展示）；风险策略弹窗（勾选、权限只读、保存）；`hostPrefs` / `hostGroups` 规范化与存储 |
| `app/templates/index.html` | 顶栏 `#roleBadge`；工具菜单新增「多主机与权限」组（跨主机搜索 / 主机延迟与拓扑 / 高危审批策略）；`#createHost` 改用 `onCreateHostChange()`；新建弹窗新增按主机默认行（提示 + 设为默认 / 清除默认）；远程弹窗令牌区新增角色下拉与备注名输入；新增 `searchMask` / `topoMask` / `riskMask` / `hostMetaMask` 四个弹窗；末尾加载 `10-access.js` |
| `app/static/panel.css` | 角色徽标、分组芯片 / 折叠态、分组与标签徽标、搜索结果行与分组头、拓扑卡片网格（≤640px 单列）、风险策略列表样式 |
| `test_access.py`（新增） | 48 项：主机元数据 CRUD/上限/持久化/写失败/删除联动；角色矩阵、只读 403、管理员专属写、令牌角色/备注与旧客户端兼容、票据继承；默认 428 与策略读写、审批码签发/一次性消费/错码作废/过期/动作与目标不匹配/角色限制、各受保护接口带码通过；五类搜索、AND、类型过滤、截断、异常隔离、长 q 截断；拓扑行结构、缓存与 force、离线与计数失败、在线率历史、executor 降级；偏好新字段规范化与广播 payload |
| `test_access_ui.js`（新增） | 88 项：分组折叠与 `aria-expanded`/持久化/`collectPrefs`、分组弹窗保存、按主机默认保存/套用/清除；观察员徽标与写拦截、令牌角色与备注；428 取消与确认重试（审批头、仅重试一次、签发失败透传）；风险策略读写与只读限制；统一搜索请求参数/结果渲染/远端合并/点击定位/防抖；拓扑卡片、离线错误、force 刷新与失败提示 |
| `test_module_boundaries.py` | `CORE_NAMES` 增加 `access_core`；签名用例增加 `role_denies` / `require_approval` / `search_all` |
| `test_automation.py` / `test_multihost.py` / `test_backend_p0_fixes.py` / `test_audit_middleware.py` | 适配默认二次审批：相关写路径先断言无审批头返回 428，再带 `X-Approval-Id/Code` 重试断言成功；`test_multihost.py` 两处 `onchange` 断言改为 `onCreateHostChange()` 并确认其调用 `refreshReuseOptions()`，401 测试的 `api` 片段截取长度 1600→3200 以覆盖新增审批分支 |
| `test_ui.py` | 工具菜单分组标题加入「多主机与权限」，组数断言 3→4 |
| `test_r4_fixes.js` | `.mask` 总数断言 32→36 |
| `package.json` | `test:ci` 末尾接入 `test_access_ui.js` |

## 三、接口清单

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/auth/whoami` | 返回 `{role, kind, auth_required, is_admin, can_write, roles}` |
| PUT | `/api/hosts/{host_id}/meta` | 保存主机 `group`（≤30 字）与 `tags`（≤8 个、每个 ≤20 字），空值即清除 |
| GET | `/api/search` | 参数 `q`（≤80 字）、`limit`（1–20，默认 8）、`types`（逗号分隔五类） |
| GET | `/api/hosts/topology` | `force=1` 跳过 5 秒缓存；返回各主机在线、延迟、在线率、运行/总实例与错误原因 |
| GET / POST | `/api/risk-policy` | 读取 / 更新高危操作二次审批白名单（仅管理员可写） |
| POST | `/api/approval/request` | `{action, target}` 申请一次性审批码（TTL 120 秒、错 5 次作废） |

变更的既有接口：`POST /api/link/token` 接受可选 `{role, name}`；`GET /api/link/tokens` 增加 `role/name/roles`；`POST /instance/stop-all`、`DELETE /api/audit`、`POST /api/sniff/clear`、`DELETE /api/exec-history`、`POST /api/config/import` 默认要求二次审批（428）；`DELETE /api/hosts/{id}` 在 `hosts.delete` 加入白名单时要求审批；`GET /api/instances/count` 增加 `total`；`GET/POST /api/prefs` 白名单增加 `hostGroupsCollapsed` / `hostPrefs`；远程代理新增透传 `X-Approval-Id` / `X-Approval-Code`。

## 四、关键环境变量

`OPERATOR_KEYS`、`VIEWER_KEYS`（逗号分隔长期 key，不设置则仅 `API_KEY` 为管理员）；内置常量：`HOST_META_MAX=500`、`SEARCH_LIMIT_MAX=20`、`TOPO_TTL=5` 秒、`TOPO_TIMEOUT=3` 秒、`PROOF_TTL=120` 秒、`APPROVAL_MAX=200`、`APPROVAL_TRIES=5`。

## 五、风险点与兼容性

- **默认接线即生效的 428**：默认白名单开启 5 个高危动作，旧客户端 / 旧脚本直接调用 `DELETE /api/audit`、`POST /api/sniff/clear`、`DELETE /api/exec-history`、`POST /api/config/import`、`POST /instance/stop-all` 会得到 428 而非 200。这是有意的安全默认；需要兼容旧脚本可把 `risk_policy.json` 的 `require` 清空（`POST /api/risk-policy`）。既有 6 个测试文件已显式适配为「先断言 428 再带审批头成功」，同时保留了对 428 行为的回归保护。
- **审批码的传输与持久化**：审批码经 `X-Approval-Id` / `X-Approval-Code` 明文头传输，服务端只存 SHA-256 摘要，不写日志与审计（审计只记动作、目标与签发/消费事件）；网关 / 反向代理的访问日志若记录请求头需自行脱敏。审批码仅存内存，进程重启全部失效（与票据一致）。远程代理只透传这两个审批头，不转发其它头。
- **角色判定的边界**：viewer 的只读限制由中间件按 HTTP 方法生效（仅 GET/HEAD/OPTIONS 与 `/api/ticket` 放行），前端拦截只是体验优化，不是安全边界；operator 的「管理员专属」是路径前缀匹配（`ADMIN_ONLY_WRITES`），新增管理类路由时需同步加入列表，否则操作员默认可写。未设置 `OPERATOR_KEYS` / `VIEWER_KEYS` 且 `LINK_TOKENS` 未指定角色时，行为与旧版一致（全部管理员）。
- **统一搜索的远端实例合并**：服务端搜索只覆盖本机数据，远端实例由前端从已聚合的 `instances` 列表按「实例自身字段（sid / 名称 / profile / 备注 / 标签）」合并；主机名与主机 id 的命中交给 `hosts` 类别，避免按主机名搜索时把该主机全部实例带出。受前端已聚合列表完整性影响，离线主机的实例可能缺失；合并条目数计入 `counts` 并置 `truncated=true`。
- **拓扑探测的代价**：`GET /api/hosts/topology` 对每台远端主机发两次请求（`/api/health` 与 `/api/instances/count`），默认 5 秒缓存、并发 4、单次超时 3 秒；最坏耗时约 `ceil(N/4) × 6` 秒（N 为远端主机数），弹窗打开时每 8 秒可见轮询一次（命中缓存时不发起探测）。采样历史只存内存（每主机最近 20 次），重启后从零开始，`avg_rtt_ms` / `online_rate` 仅供参考。
- **主机元数据与偏好体积**：`host_meta.json` 上限 500 台；`hostPrefs` 随 `/api/prefs` 跨主机同步，单次最多 200 台、每台字段白名单与长度限制，`hostGroupsCollapsed` 最多 100 个分组。两者都参与 `/ws/state` 广播，超限时被截断而非报错。
- **对既有测试的影响**：新增 4 个 `.mask` 使 `test_r4_fixes.js` mask 数 32→36；工具菜单新增 1 组使 `test_ui.py` 组数 3→4；`#createHost` 的 `onchange` 改为 `onCreateHostChange()`（内部仍调用 `refreshReuseOptions()`）；`api()` 变长使 `test_multihost.py` 中按字符截取 1600 的 401 断言扩到 3200；`test_module_boundaries.py` 纳入 `access_core`。

## 六、验证结果

- 后端：`python -m unittest test_access` → 48 tests OK；`python -m unittest test_module_boundaries` → 3 tests OK；全量 `python -m unittest discover -p "test_*.py"` → **980 tests OK（skipped=7）**。
- 前端：`node --check` 全部 `app/static/js/*.js` 与 `test_*.js` 通过；`node test_access_ui.js` → **88 passed, 0 failed**；`npm run test:ci`（含新接入的 `test_access_ui.js`）退出码 0。
- 语法：`python -m py_compile` 对改动的 8 个 Python 文件通过。
- 已知观察：全量后端回归中 `test_multihost.IntegrationTests.test_remote_create` 在较早的一次组合运行中出现过偶发 502（单跑与后续两次全量回归均通过），已在其断言中附加响应文本便于后续复现时定位；本轮未确认与本轮改动的因果关系，列为待观察项。
