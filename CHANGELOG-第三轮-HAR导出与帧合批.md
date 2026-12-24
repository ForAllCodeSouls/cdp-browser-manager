# CHANGELOG 第三轮：HAR 1.2 导出、WS 帧合批渲染与详情增强

> 基线提交：`6004c09`（第二轮：枚举退避与隐私加固）。
> 范围：P1-4 第一阶段（HAR 1.2 导出）、P1-1 的 `/sniff` 帧合批部分、P1-2 的详情 JSON 美化与复制/下载；附带修复一处布尔参数解析缺陷。
> 合规边界：仅用于合法授权的自动化测试、开发调试与内网排障；HAR 导出为只读操作，不改浏览器状态。

---

## 1. HAR 1.2 导出（P1-4 第一阶段）

**后端**（`app/global_capture_core.py`）

- 新增 `build_har(q)`：按与 `/api/sniff/rows` 一致的筛选条件（`sid` / `tid` / `type` / `status` / `method` / `q` / `include_hidden`）从环形缓冲导出 HAR 1.2：
  - `log.version = "1.2"`、`log.creator`、`log.pages`（按 `sid:tid` 归并，取最早 `startedDateTime`）、`log.entries`；
  - 每条 entry 含 `startedDateTime`（ISO 8601 UTC 带毫秒）、`time`、`request`（method / url / headers 数组 / queryString 解析 / bodySize）、`response`（status / statusText / headers / content{size,mimeType} / bodySize）、`cache`、`timings{send,wait,receive}`、`pageref`，以及扩展字段 `_resourceType` / `_inst` / `_sid` / `_tid` / `_failed` / `_fromCache`；
  - 头值遵循敏感头脱敏开关（默认开启，输出 `Authorization` / `Cookie` 为 `***`），关闭脱敏则导出原值供排障；
  - 响应体不内联（`content` 仅含 `size` / `mimeType`），避免大响应撑爆导出文件；
  - 条目上限 `SNIFF_HAR_MAX_ENTRIES`（默认 2000，50–20000），超出截断并在 `log._total` / `log._truncated` 标注。
- 新增路由 `GET /api/sniff/har`：返回 `application/json` 并附 `Content-Disposition: attachment; filename="sniff-<ts>.har"`；与其他 `/api/sniff/*` 一样走鉴权。

**前端**（`app/templates/sniff.html`、`app/static/js/07-sniff.js`）

- 顶栏新增「导出 HAR」按钮：按当前筛选条件请求 `/api/sniff/har`，下载 `sniff-<时间戳>.har`。
- 输出文件可在 Chrome DevTools（Network → Import HAR）、Playwright Trace Viewer、mitmweb 等工具直接打开。

## 2. WS 突发帧合批渲染（P1-1 的 `/sniff` 部分）

- `row` / `row_update` 仍**同步**更新内存状态（累计、隐藏计数、幂等合并语义不变），DOM 重建改为 16ms 合并调度：突发数百条请求时只重建一次表格，降低主线程与 WS 接收竞争。
- `snapshot`、`cleared`、筛选应用等显式操作仍立即渲染。

## 3. 详情面板增强（P1-2 部分）

- 内容 tab 对可解析为 JSON 的请求体 / 响应体自动缩进展示（解析失败原样显示，不影响截断或非文本内容）。
- 详情标题栏新增「复制」「下载」按钮：复制当前 tab 文本（优先 Clipboard API，失败回退 `execCommand`，按钮短暂回显「已复制」/「复制失败」）；下载为 `sniff-detail-<seq>.txt`。
- 新增 i18n 词条：`导出 HAR`、`导出 HAR 失败: `（en / ja）。

## 4. 顺带修复

- **布尔查询参数解析**：`query_rows` 原先 `bool(q.get("include_hidden"))` 会把字符串 `"0"` 误判为真——前端 `/api/sniff/rows?include_hidden=0` 时服务端实际按「含隐藏项」返回。新增 `_truthy()` 统一解析（`"0"` / `"false"` / `None` 为假，`"1"` / `true` / `1` 为真），`query_rows` 与 `build_har` 共用。

## 5. 回归与验证

- 后端新增 `HarExportTests`（8 项）：空结果结构、entry 字段与 queryString 解析、pages 归并、默认脱敏与关闭脱敏、隐藏规则与 `include_hidden` 字符串语义、查询条件、截断上限、`_truthy` 与 `query_rows` 回归。
- Python 全量：**841 通过 / 7 跳过**。
- 前端 `npm run test:ci`：**全部通过**；`test_sniff_ui.js` 由 68 项增至 **80 项**（新增 HAR 导出按钮与参数、下载 `.har`、详情 JSON 缩进、复制回显、详情下载、20 条突发帧合批）。

## 6. 真机验收步骤

1. 打开 `/sniff`，在多个标签页连续刷新 / 滚动，确认列表实时刷新且页面滚动不卡顿（16ms 合批）。
2. 点「导出 HAR」，确认下载 `sniff-*.har`；在 Chrome DevTools → Network 面板右键 Import HAR 能还原请求列表，`Authorization` / `Cookie` 为 `***`。
3. 在过滤规则里关闭「敏感头脱敏」后再导出，确认 HAR 中可见原始头值；恢复开启。
4. 选中一条 JSON 响应（如 XHR），内容 tab 应自动缩进；点「复制」后粘贴验证，点「下载」得到 `sniff-detail-<seq>.txt`。
5. 勾选筛选条件（如类型 xhr）后导出 HAR，确认条目数与表格一致且携带筛选。

## 7. 后续

- P1-1 其余页面（`checkImageStatus()`、`refreshTabs()`）纳入可见性判定与统一定时器登记。
- P1-2 剩余：筛选条件 chip 条 + 一键重置、列表密度切换、状态色块文字标签。
- P1-4 第二阶段（可选）：HAR 内联响应体（受大小上限约束）。
