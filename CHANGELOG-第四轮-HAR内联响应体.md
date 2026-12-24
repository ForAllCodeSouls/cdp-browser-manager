# 第四轮迭代：HAR 1.2 内联响应体（P1-4 第二阶段）+ 请求体提取修复

> 对应路线图 P1-4 第二阶段；基线 `c203052`（第三轮 HAR 导出与帧合批）。
> 范围：仅 /api/sniff/har 只读导出与 /sniff 前端交互，不改抓包聚合与浏览器状态。

## 一、背景与目标

第一阶段 HAR 只导出请求元数据（`content` 仅 `size` / `mimeType`），
在 DevTools / Playwright Trace Viewer 中打开能看到时序与头，但看不到响应内容。
第二阶段目标：**按需**把响应体（以及 POST 等请求体）内联进 HAR，
同时保证导出文件大小、服务端内存、导出耗时、CDP 命令次数都有明确上限，
避免「点一下导出，1000 条大响应把内存与浏览器会话打满」。

## 二、后端改动（app/global_capture_core.py）

### 2.1 接口参数

`GET /api/sniff/har` 新增（均为可选，默认关闭，完全向后兼容）：

| 参数 | 说明 |
|---|---|
| `bodies=1` | 开启内联响应体/请求体；缺省或 `0` 时行为与第三轮一致，不发任何额外 CDP 命令 |
| `body_max=N` | 单条内联字符上限，夹取到 `[1, HAR_BODY_MAX_CHARS]`；缺省取 `HAR_BODY_MAX_CHARS` |

### 2.2 四重上限（均可通过环境变量调整）

| 环境变量 | 默认 | 作用 |
|---|---|---|
| `SNIFF_HAR_BODY_MAX_CHARS` | 256 KB 字符（262144） | 单条响应体/请求体内联上限，超出截断并设 `content._truncated = true` |
| `SNIFF_HAR_BODY_BYTES` | 16M 字符（16777216） | 单次导出内联体总预算（请求体与响应体共享），耗尽后剩余条目记 `_body: "budget"` |
| `SNIFF_HAR_BODY_MAX_ENTRIES` | 300 | 单次导出最多向 CDP 取响应体的条目数，超出记 `_body: "limit"` |
| `SNIFF_HAR_BODY_TIME` | 10.0 秒 | 内联阶段总耗时预算，超时后剩余条目记 `_body: "timeout"` |

说明：预算单位是 Python 字符串字符数，用于给进程内存封顶（中文按 3 字节估算约为 3 倍，仍远低于容器限额）；单次 CDP 调用超时取 `min(5s, 剩余预算)`，最低 0.5s。

### 2.3 取体策略

- **复用原会话**：经 `_send_command(sid, tid, "Network.getResponseBody" / "Network.getRequestPostData")` 在当初 `Network.enable` 的那条 CDP 会话上取（共享模式的 flatten session 或回退模式的 per-tab WS），新开连接取不到已释放的响应。
- **优先复用详情缓存**：若用户已在详情页点开过该请求，`_BODY_CACHE[seq]` 中已有响应体文本，直接复用不再发 CDP 命令；缓存文本带详情截断标记（`\n…[已截断，原始 N 字符]`）时切掉标记并标记 `truncated`。
- **跳过规则**：`failed` 请求记 `skipped-failed`；`type` 为 `image` / `font` / `media` / `websocket` 或 MIME 主类型为 `image/` `audio/` `video/` `font/` 的直接记 `skipped-binary`，**不发 CDP 命令**。
- **base64 响应体**：能严格按 UTF-8 解码为文本的一律解码后以内联文本导出；解码失败但 MIME 明确为文本类时做替换解码（`errors="replace"`）；否则记 `skipped-binary`，不把 base64 原样塞进 HAR，避免体积翻 1.33 倍。
- **请求体**：仅对 `POST` / `PUT` / `PATCH` / `DELETE` 取 `Network.getRequestPostData`，写入 `request.postData = {mimeType, text}`，`mimeType` 取请求头 `Content-Type`（不区分大小写）；同样受单条与总预算限制，超限标 `_truncated`。

### 2.4 输出结构

- 成功条目：`response.content.text` 为响应体文本；`content.size` 在 `rec.size <= 0` 时用完整文本长度回填。
- 每条目新增扩展字段 `_body`，取值：`inlined` / `truncated` / `skipped-binary` / `skipped-failed` / `unavailable` / `budget` / `limit` / `timeout`。
  - `unavailable` 表示该条 CDP 取体失败（会话已断、响应已释放等），不影响其余条目。
  - 未开启 `bodies` 时条目不含 `_body`，与第一阶段输出完全一致。
- `log` 新增 `_bodies` 汇总（未开启时为 `null`）：
  `requested` / `inlined` / `truncated` / `skipped` / `unavailable` / `budget` / `limit` / `timeout` / `chars` / `max_chars` / `max_entries` / `budget_chars`。
- 所有原有字段、筛选语义、过滤规则、敏感头脱敏与 `SNIFF_HAR_MAX_ENTRIES` 截断逻辑保持不变。

### 2.5 顺带修复：详情页请求体始终为空

`get_body()` 对请求体调用 `_extract_body(Network.getRequestPostData 返回)`，但 `getRequestPostData` 返回字段是 `postData`，而 `_extract_body` 只读取 `body`，导致 `/api/sniff/body/{seq}` 的 `request` 一直为空串。本轮令 `_extract_body` 同时兼容 `postData`，详情页「内容」tab 与 HAR 的 `request.postData` 均恢复可用。

## 三、前端改动

- `app/templates/sniff.html`：顶栏「导出 HAR」右侧新增勾选框「含响应体」（`#harBodies`，默认不勾选），带说明 title；补充 `header label.chk` 样式，复选框尺寸归位。
- `app/static/js/07-sniff.js`：勾选后请求 `/api/sniff/har?...&bodies=1`，超时由 30 秒放宽到 60 秒；未勾选时请求参数与第三轮一致。
- `app/static/js/01b-i18n-extra.js`：新增词条「含响应体」及 title 说明（en / ja）。

## 四、测试

- `test_global_capture.py` 新增 `HarBodyTests` 16 项：
  - 默认关闭不发 CDP、输出无 `_body` / `_bodies` 为 `null`；
  - 文本响应体内联、`body_max` 截断与常量夹取；
  - 图片/字体按类型跳过不发命令、二进制 base64 跳过；
  - base64 文本正确解码（含中文）；
  - 失败请求跳过、取体失败标 `unavailable` 且不中断后续条目；
  - 总预算耗尽（第二条截断、第三条 `budget`）、条目数上限（`limit`）、耗时预算（`timeout`）；
  - 详情缓存复用、缓存截断标记切尾；
  - POST 请求体内联并与响应体共享预算、GET 不请求 `getRequestPostData`；
  - `_extract_body` 兼容 `postData`；
  - `/api/sniff/har?bodies=1` 路由实测返回 200 且内联成功。
- `test_sniff_ui.js` 新增 4 项（`#harBodies` 存在且默认未勾、勾选后导出携带 `bodies=1`），共 84 项。
- 全量：`python -m unittest discover -s . -p "test_*.py"`、`npm run test:ci`。

## 五、真机验收步骤

1. 启动服务并打开 `/sniff`，等待列表出现若干请求（至少有一条 JSON XHR 与一张图片）。
2. 不勾选「含响应体」点「导出 HAR」：DevTools 中 `bodies` 不出现在请求参数，文件内 `entries[].response.content` 无 `text`，`log._bodies` 为 `null`。
3. 勾选「含响应体」再导出：请求参数含 `bodies=1`；JSON 请求的 `response.content.text` 为完整文本；图片请求 `_body` 为 `skipped-binary`；POST 请求在 `request.postData.text` 看到表单/JSON 体。
4. 把文件拖入 Chrome DevTools → Network（Import HAR）：响应 tab 能看到内容；或直接丢进 Playwright Trace Viewer 打开。
5. 在 `https://` 页面触发一条大响应（>256KB）与 300 条以上小请求，确认 `_body` 出现 `truncated` / `limit` / `budget`，导出接口在约 10 秒内返回且服务端内存无明显抬升。
6. 关闭「敏感头脱敏」后复核：请求头 `Authorization` 为原值（这是预期），并确认 HAR 内联体可能含敏感数据，分享前先检查。
7. 点开某条 POST 请求详情 →「内容」tab：请求体现在能显示（修复项）。

## 六、风险与边界

- 内联体与原请求头一样可能含凭据/个人信息：仅在授权排障场景使用，分享 HAR 前先确认脱敏开关与内容。
- 二进制响应不做 base64 内联是刻意取舍（体积与可读性）；确有需要可在后续以显式开关提供。
- 内联阶段在主线程池中串行调用 CDP，已有总耗时上限兜底；大型导出（数百条带体）耗时数秒属预期。
- `Network.getResponseBody` 受浏览器自身内存限制，早期请求可能已不可取，此时记 `unavailable` 而非报错。
