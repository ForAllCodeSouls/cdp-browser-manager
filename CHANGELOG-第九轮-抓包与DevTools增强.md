# 第九轮：抓包与 DevTools 增强（清单 8–17）

> 基线：`3f359f8`（第八轮稳定性与资源治理）。
> 目标：在既有低暴露 / 极简内存约束下，把 `/sniff` 从「能看流量」补到「能定位、能重放、能对比、能复盘」。不新增任何第三方依赖；所有缓冲、落盘、预览均有上限；所有新能力默认开启但可经环境变量关闭/收紧。

## 一、实现概览

| # | 功能 | 实现要点 |
|---|---|---|
| 8 | 跨 Target / Worker / iframe 自动补挂 | `BrowserLink` 对页会话下发 `Target.setAutoAttach(flatten)`；`handle_message` 处理 `Target.attachedToTarget` 为 iframe/worker/shared_worker/service_worker 子会话启用 `Network.enable`，事件按子会话归属回父标签并标注 `origin`（iframe/worker）与 `frame_url`；上限 `SNIFF_MAX_CHILD_SESSIONS`（默认 8），`SNIFF_AUTO_ATTACH=0` 关闭；旧内核不支持时静默回退 |
| 9 | WebSocket 帧详情 | `Network.webSocketCreated / HandshakeResponseReceived / FrameSent / FrameReceived / FrameError / Closed` 归集为有界环形缓冲（`SNIFF_WS_FRAMES_MAX` 2000，连接元信息 300，单帧载荷 `SNIFF_WS_PAYLOAD_MAX` 16KB 截断），载荷脱敏 Bearer 与 JSON 密钥字段，WS 广播 `ws_frame`；接口 `GET /api/sniff/ws`、`POST /api/sniff/ws/clear` |
| 10 | 单条请求重放 | `POST /api/sniff/replay` → `build_replay_plan` 校验方法与 http/https 地址、合并覆写请求头、限制请求体 `SNIFF_REPLAY_BODY_MAX`（256KB）；`_replay_expression` 以 JSON 字面量嵌入变量在页面上下文 `fetch`（`credentials:'include'`，过滤 `Host/Content-Length/Cookie/...` 与 `***` 掩码值）；经原标签 `cdp_command(Runtime.evaluate, awaitPromise)` 执行，预览上限 `SNIFF_REPLAY_PREVIEW`（64KB） |
| 11 | 请求标签 / 备注 / 星标 | `app/sniff_ext_core.py`：`GET/POST /api/sniff/tags`、`DELETE /api/sniff/tags/{seq}`；`DATA_DIR/sniff_tags.json` 原子写盘；字段白名单清洗（tag ≤24 字、note ≤500 字、star 布尔）；上限 `SNIFF_TAGS_MAX`（2000），超出按 `updated` 淘汰最旧；空值自动移除条目 |
| 12 | 抓包会话快照 | `GET/POST /api/sniff/snapshots`、`GET/DELETE /api/sniff/snapshots/{id}`；冻结当前筛选前 `SNIFF_SNAP_RECORDS`（1000）条记录并合并标签；`DATA_DIR/sniff_snapshots/s<16hex>.json`，ID 正则白名单防穿越、拒绝符号链接；单包与总量 `SNIFF_SNAP_BYTES`（8MB）、包数 `SNIFF_SNAP_MAX`（20），超限最旧优先淘汰；写盘 tmp + `os.replace` |
| 13 | 耗时瀑布图 | `_compute_timings` 将 CDP `response.timing` 换算为 dns/connect/ssl/send/wait/ttfb/total，`loadingFinished` 以 `total = max(timeline, 实测耗时)` 后补 `receive = total − ttfb`；记录新增 `timings` 字段；详情新增「耗时瀑布」tab 文本条展示 |
| 14 | 服务端分页 + 虚拟滚动 | `/api/sniff/rows` 接收 `limit/offset`（原已支持），新增 `origin`、`min_ms`、`sort=duration|size|seq`；前端页码条（上一页/下一页/每页 100–1000/跳页）与「当前显示 / 服务端匹配」；行数 >160 且滚动容器有高度时仅渲染可视区 ±8 行 + 上下占位行（`window.__sniffNoVirtual` 可关闭） |
| 15 | 请求差异对比 | `POST /api/sniff/compare` → `diff_records`：标量字段（method/url/status/mime/type/duration_ms/size/origin/failed）、请求头（大小写不敏感，only_a/only_b/changed）、正文（SHA-256 摘要 + `difflib.unified_diff` 截断 60 行，窗口 `SNIFF_COMPARE_BODY_MAX` 64KB），正文取回依次尝试 `body_text/text/response_text → post_data → get_body(seq)` |
| 16 | 错误聚合 | `GET /api/sniff/errors`：4xx/5xx 按状态码归组、失败按错误原因归组，统计次数、字节、方法/类型分布与最新样本，按次数与体积排序 |
| 17 | 慢请求 Top N | `GET /api/sniff/slow?ms=&limit=`：耗时 ≥ 阈值的请求按 `duration_ms` 降序取前 N，附带分阶段 timings |

## 二、文件变更

| 文件 | 变更 |
|---|---|
| `app/sniff_ext_core.py`（新增，553 行） | 标签、快照、重放、对比四组核心函数与路由；`REQUIRED_DEPS = (DATA_DIR, audit, log, parse_json_body, cdp_command, INSTANCES, LOCK)` |
| `app/global_capture_core.py` | 记录字段 `origin/frame_url/post_data/timings`；`POST_DATA_MAX`、`WS_*`、`AUTO_ATTACH`、`MAX_CHILD_SESSIONS`；`_compute_timings`、`_mask_ws_payload`、`_ws_append`、`ws_frames`、`clear_ws`、`aggregate_errors`、`aggregate_slow`、`get_record`；`BrowserLink.child_sessions` + `_enable_auto_attach` + `_send_fire_and_forget` + `handle_message`（pump 改为调用它）；`query_rows` 新增 `origin/min_ms/sort`；新增 4 条路由与 `status` 扩展字段 |
| `app/main.py` | `bind_core_deps("sniff_ext_core", ...)` + `_register_sniff_ext_core(app)` |
| `app/templates/sniff.html` | 顶栏「快照 / 分析 / WS 帧」、来源与标签筛选、分页条、详情操作条（重放/对比/标签/星标/备注）、耗时瀑布 tab、4 个弹窗（`wsBox/snapBox/analyzeBox/compareBox`）及样式 |
| `app/static/js/07-sniff.js` | 分页状态与 `goPage/renderPager`；窗口化渲染；`filterLocal` 增加 origin/tag；`timelineText`；`saveTagForSelected/syncTagEditor/loadTags`；`replaySelected`；`compareWithSelected/runCompare/renderCompare`；快照、WS 帧、分析三组弹窗逻辑；`__sniff` 暴露 `replay/compare` |
| `test_sniff_ext.py`（新增） | 28 项：后端核心与路由 |
| `test_sniff_ext_ui.js`（新增） | 147 项：前端交互 |
| `test_module_boundaries.py` | `CORE_NAMES` 增加 `sniff_ext_core`；签名用例增加 `sniff_ext_core.diff_records`、`sniff_ext_core.build_replay_plan` 等 |
| `package.json` | `test:ci` 接入 `test_sniff_ext_ui.js` |
| `README.md` / `功能说明.md` / 路线图 | 同步第九轮功能、接口、环境变量与测试计数 |

## 三、接口清单

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/sniff/ws` | WS 帧分页（`sid/tid/dir/q/limit/offset`），返回 `frames/total/matched/stats/connections` |
| POST | `/api/sniff/ws/clear` | 清空帧缓冲与连接元信息，返回清除条数 |
| GET | `/api/sniff/errors` | 错误聚合（`limit` 默认 20，上限 100） |
| GET | `/api/sniff/slow` | 慢请求 Top N（`ms` 默认 1000、`limit` 默认 10） |
| GET / POST | `/api/sniff/tags` | 列出 / 新增更新标签（`seq` 必填） |
| DELETE | `/api/sniff/tags/{seq}` | 删除标签，返回 `removed` |
| GET / POST | `/api/sniff/snapshots` | 列出 / 按当前筛选创建快照（`name`、`q`） |
| GET / DELETE | `/api/sniff/snapshots/{id}` | 读取 / 删除快照（ID 白名单校验） |
| POST | `/api/sniff/replay` | `{seq, method?, url?, headers?, body?}` 单条重放 |
| POST | `/api/sniff/compare` | `{a_seq, b_seq, with_body?}` 或 `{a, b}` 对象对比 |

## 四、关键环境变量

`SNIFF_AUTO_ATTACH`（默认开，`0/false/no` 关闭）、`SNIFF_MAX_CHILD_SESSIONS`（8，0 关闭）、`SNIFF_POST_DATA_MAX`（65536）、`SNIFF_WS_FRAMES_MAX`（2000）、`SNIFF_WS_PAYLOAD_MAX`（16384）、`SNIFF_TAGS_MAX`（2000）、`SNIFF_SNAP_MAX`（20）、`SNIFF_SNAP_BYTES`（8388608）、`SNIFF_SNAP_RECORDS`（1000）、`SNIFF_REPLAY_PREVIEW`（65536）、`SNIFF_REPLAY_BODY_MAX`（262144）、`SNIFF_COMPARE_BODY_MAX`（65536）。

## 五、风险点与兼容性

- **自动补挂的额外 CDP 命令**：`Target.setAutoAttach` 在 `attach()` 时下发，旧内核/方法不存在时捕获异常静默回退；`Target.attachedToTarget` 只对 4 类子目标响应，其它类型忽略；子会话上限默认 8，避免恶意页面反复创建 Worker 导致会话膨胀。
- **重放的副作用**：重放是真实的 `fetch`，对服务端有实际影响（尤其是 POST/DELETE）。前端把「重放」与「复制/导出」分开摆放，不复用清空等危险样式；后端做方法白名单、地址协议限制、跳过受限头与掩码值。共享/回退两种抓包会话均可用，但回退会话按 `(sid,tid)` 复用既有订阅，不额外新建 CDP 连接。
- **快照与标签落盘**：与 `DATA_DIR` 其他文件同样走原子替换；快照 ID 白名单 `^s[0-9a-f]{16}$`，读写前不信任客户端输入；单包与总量上限 8MB，超限返回 413/淘汰最旧，不会挤占取证包与审计日志。
- **WS 帧缓冲**：独立于 1000 条请求环形缓冲，默认 2000 帧、单帧 16KB 截断，极端长连接流量下内存上限约 32MB；`clear_ws` 同时清理连接元信息。载荷脱敏只作用于展示与广播副本，原始帧不入库。
- **分页与窗口化**：`goPage` 期间 `pageBusy` 防连点；每页条数上限沿用 `/api/sniff/rows` 的 1000；窗口化只在行数 >160 且容器有高度时启用，测试可用 `window.__sniffNoVirtual` 关闭；行高固定 29px，若后续调整密度 CSS 需同步常量。
- **快照离线态**：查看快照时忽略 `row/row_update` 推送，只累加计数；点击「应用筛选 / 重置」等主动查询即退出离线态。`/ws/sniff` 断线重连后的 `snapshot` 帧会覆盖 `allRows`，属既有行为。
- **`_on_finished` 计时顺序**：本轮测试发现原「先算 receive 再抬高 total」会低估接收耗时（实测接收恒为 0），已改为先 `total = max(timeline, duration_ms)` 再 `receive = total − ttfb`；`test_02` 锁定该行为。
- **既有测试影响**：`test_global_capture.py`、`test_sniff_ui.js` 未改动即全通过；`test_sniff_shared_link.py` 因 `attach()` 新增 `Target.setAutoAttach` 命令，其 responder 对未知方法返回 `{}`，断言仍通过。

## 六、验证结果

| 项 | 结果 |
|---|---|
| `python -m unittest test_sniff_ext`（新增） | **28 通过 / 0 失败** |
| `node test_sniff_ext_ui.js`（新增） | **147 通过 / 0 失败** |
| `node test_sniff_ui.js`（既有） | 144 通过 / 0 失败 |
| `python -m unittest discover -p "test_*.py"` | **907 通过 / 7 跳过**（较第八轮 +28） |
| `npm run test:ci` | 全量通过（已纳入新测试） |
| 语法自检 | `node --check 07-sniff.js` / `test_sniff_ext_ui.js` 通过；`python -m py_compile` 相关模块通过 |
