# 变更说明：全局抓包（常驻汇总所有浏览器流量）

> 同步给团队用。新增独立页 `/sniff`，服务启动后常驻订阅所有实例所有标签的 Network 流量，汇总到一处筛选、定位、过滤与统计。

## 一、解决了什么

此前抓包只有两种形态：同屏 DevTools 的原生 Network 面板（单 tab）、低暴露抓包 `/quiet`（单 tab 按需订阅）。要看「所有浏览器此刻都在访问什么」需要逐个打开 tab。全局抓包把这一需求做成常驻后台能力：**一次打开 `/sniff`，就能看到全部实例、全部标签的请求汇总**，并能按浏览器 / 页面筛选定位到具体 tab，按规则隐藏噪声请求但仍保留计数。

## 二、怎么用

1. 管理页顶栏「工具 → 运维治理 → 全局抓包」，或直接访问 `/sniff`。
2. 服务启动即开始采集（顶栏状态显示「● 采集中」）；点「暂停采集 / 开始采集」可随时开关。
3. 左侧筛选：浏览器 / 实例、页面 / 标签、资源类型、状态码、方法、URL 关键字；命中后点「应用筛选」。
4. 点任意请求行展开详情（概览 / 请求头 / 响应头 / 内容）；点「在 DevTools 中定位标签」跳转到该实例的对应 tab。
5. 点「过滤规则」配置隐藏规则（资源类型 / 状态码 / URL 关键字 / 正则 / 仅显示白名单）；被隐藏的请求不显示但计入统计，顶部显示「已隐藏 N 条」，勾选「显示已隐藏的请求」可临时查看。
6. 「导出 CSV」导出当前筛选视图；「清空」清空缓冲。

## 三、实现要点

- **后端**：新增 `app/global_capture_core.py`，按项目 `*_core.py` 契约（`register(app)` + `REQUIRED_DEPS` + `_m()`）通过 `bind_core_deps` 接入 `main.py`。
  - 协调线程每 2 秒枚举所有 running 实例的 `/json/list`，自动跟随实例 / 标签增减；CDP 访问统一走 `container_ip_for_sid`，Docker 与本地进程后端都支持。
  - **连接模型（省连接）**：默认「共享模式」——每个实例只建 **1 条浏览器级 CDP WS**（取 `/json/version` 的 `webSocketDebuggerUrl` 路径，host 换成可达 IP），对每个 page 标签 `Target.attachToTarget(flatten=true)` 拿独立 sessionId，命令与事件都带 sessionId 区分。连接数从 O(总标签) 降为 O(实例数)：N 个标签只占 1 条。若浏览器不支持 browser 级连接 / flatten session，则**按实例自动回退**到「每标签 1 条 CDP WS」的旧模式（Subscription）。只发 `Network.enable`（低暴露，与 `/quiet` 同策略）。`SNIFF_SHARED_CDP=0` 可全局关闭共享、全走回退。
  - 事件规整：`requestWillBeSent` 建骨架，`responseReceived` / `loadingFinished` / `loadingFailed` 补状态、耗时、大小、响应头；按 requestId 去重（重定向同 id 更新）。共享模式下 Network 事件先按 sessionId 路由回对应标签再聚合。线程安全环形缓冲默认 3000 条。
  - 详情响应体复用该标签的会话（共享模式的 flatten session / 回退模式的 per-tab WS）发 `Network.getResponseBody`（新开 CDP 会话取不到已释放的响应），带 LRU 缓存。统一命令通道 `_send_command` 屏蔽两种模式差异。
  - REST：`/api/sniff/rows`（多维查询 + 全量统计 + 被过滤计数）、`status`（新增 `shared_links`/`shared_sessions`/`cdp_connections`/`shared_enabled` 字段，便于核对连接数）、`tabs`、`stats`、`filters`（GET/POST）、`body/{seq}`、`clear`、`enable`；WS `/ws/sniff`（snapshot + row/cleared/filters 增量，服务端单一 writer 串行推送，慢客户端丢帧不阻塞）。
  - `SNIFF_DISABLED=1` 可整体关闭（不启动线程、不注册路由）。过滤规则持久化到 `DATA_DIR/sniff_filters.json`。
- **前端**：新增 `app/templates/sniff.html` + `app/static/js/07-sniff.js`，接入主题系统（`theme-vars.css` + `theme-init.js`）；复用 `00-shared.js` 的鉴权 / 换票 / 断网文案。管理页工具菜单新增「全局抓包」入口（`06-boot.js` 的 `openSniff()`）。`07-sniff.js` 在缺少抓包页元素时直接跳过初始化，避免被 `loadPanelScripts` 灌进主页面时报错。
- **文档**：README「功能」与环境变量表、功能说明「五·补」章节、API 清单同步更新。

## 四、验证

- `python -m unittest test_global_capture -v`：20 项全过（聚合 / 多维筛选 / 过滤隐藏计数 / 环形缓冲 / 事件规整 / 清空）。
- `node test_sniff_ui.js`：43 项全过（页面结构 / WS snapshot+row+cleared / 客户端多维筛选 / 详情四 tab 与按需拉 Body / 过滤计数 / 无 JS 异常）。
- `npm run test:ci`：全套件 EXIT=0（含新增 `test_sniff_ui.js`）。
- `python -m unittest discover -p "test_*.py"`：803 通过 / 7 跳过，EXIT=0（含新增 `test_sniff_shared_link.py` 8 项：共享连接 attach/事件路由/命令 sessionId/失败回退/状态字段）。
- `demo_sniff_hidden_rules.py`：5 条隐藏规则演示，验证「显示 + 隐藏 = 总数恒 12，隐藏项仍计入 by_type/by_status」。
- 真实浏览器（Edge 无头）：`/sniff` 加载无 JS 异常，WS 收到 snapshot；经 `/api/sniff/filters` 触发的服务端广播能实时推送到页面（frameTypes = snapshot, filters）；深/浅色主题下布局与对比度正常，过滤规则盒 11 个资源类型 chip 正常渲染。

## 五、注意事项（给团队）

1. **常驻开销**：默认共享模式下每个运行实例只占 1 条 CDP WS（该实例所有标签复用），连接数≈实例数；不支持共享的浏览器自动回退到「每标签 1 条」。顶栏状态栏会显示「N 标签 / M 条连接」，可直接核对省连接效果。不需要全局抓包时用顶栏「暂停采集」或 `SNIFF_DISABLED=1` 关闭。共享模式可用 `SNIFF_SHARED_CDP=0` 关闭。
2. **侵入性**：只启用 Network 域（与 `/quiet` 一致），不启用 Runtime/Log/Console/Debugger，规避 V8 inspector 的 getter 探针；但「只订阅 Network 域」本身无法被页面 JS 用标准 API 查询，体检结论仍是静态推断而非「检测通过」证明。
3. **响应体时效**：`getResponseBody` 依赖浏览器仍保留该请求的响应数据；关闭或刷新过的标签可能取不到，详情区会给出提示。内容仅在点开「内容」tab 时按需拉取，并有 LRU 缓存。
4. **缓冲是进程内**：服务重启后历史请求清空（过滤规则会保留），如需长期留存请用「导出 CSV」。
5. **过滤与统计分离**：被隐藏的请求仍计入总数与各维度统计（顶部「已隐藏 N 条」），这是刻意设计——隐藏的是展示噪声，不是事实。
6. **单页中文**：`/sniff` 与 `/cast`、`/devtools`、`/quiet`、`/share` 一样是独立中文页，不接入管理页的中英日 i18n 字典；主题仍随管理页偏好切换。

## 六、审查修复（后续复查）

对常驻抓包链路做了一轮针对性复查，修复 3 个真实问题：

1. **实时推送的状态 / 大小 / 耗时永不更新**：原先 WS 只在 `requestWillBeSent` 广播一次骨架帧（status=0、size=0、duration=0），完成事件只更新后端记录却不推送，导致开着页面时实时列表里每个请求都停在「… / —」。现补 `row_update` 增量帧：`responseReceived` / `loadingFinished` / `loadingFailed` 后广播完整状态，前端按 seq 合并更新（不重复计数、不追加行）。
2. **过滤规则对实时推送无效**：骨架帧原先不带 hidden 标记，用户设置的隐藏规则（类型 / 状态码 / 关键字 / 正则）对新到达的实时请求不生效，隐藏项仍进列表且不计入「已隐藏」。现广播载荷统一带 `hidden`（后端 `_row_payload` 按当前规则计算），前端据此把隐藏项计入统计但默认不进列表；hidden 状态随响应到达变化（如按 4xx 隐藏）时增量同步计数。
3. **重定向产生「幽灵请求」**：同一 requestId 的重定向（如 301→200）原先会新建两条记录，第一条 URL 停在 status=0 永不更新，与注释「按 requestId 去重」不符。现复用原记录（更新为目标 URL 与最新元数据），后续响应聚合到唯一一条；前端 `onRow`/`onRowUpdate` 统一为幂等 upsert，兼容重连重复帧。

- 自检：`test_global_capture.py` 23 项、`test_sniff_ui.js` 55 项全过；完整回归 Python 806 通过 / 7 跳过、前端 `npm run test:ci` 全绿。
