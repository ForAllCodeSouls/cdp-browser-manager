# CHANGELOG：第二轮迭代——枚举短超时/退避 + 清空二次确认与敏感头脱敏

> 对应路线图 `ITERATION-第一轮复盘与路线图.md` 的 P0-3、P0-4，以及 P1-1 的可见性轮询部分。
> 适用范围不变：仅面向合法授权的自动化测试、开发调试与内网运维。

## 一、P0-3：CDP 枚举短超时 + 连续失败指数退避

**问题**：协调线程虽已并发枚举，但 `cdp_http` 仍用统一的 5 秒超时，失联实例每次重试都会把整轮协调拖到 5 秒以上；且失联实例每 2 秒重试一次，失败状态无退避。

**改动**
- `app/main.py`：`cdp_http(sid, path, method="GET", timeout=None)` 新增可选 `timeout`（默认仍 5 秒，夹取到 `[0.2, 30]` 秒），旧调用方零影响。
- `app/global_capture_core.py`：
  - 新增常量：`ENUM_TIMEOUT`（`SNIFF_ENUM_TIMEOUT`，默认 2.0 秒，范围 0.5–10）、`ENUM_BACKOFF_FAILS`（默认 3，范围 1–20）、`ENUM_BACKOFF_BASE`（2.0 秒）、`ENUM_BACKOFF_MAX`（30 秒）。
  - `_enum_http()` 优先传 `timeout=ENUM_TIMEOUT`；若打桩函数不接受 `timeout`（TypeError）则回退两参调用，保持向后兼容。
  - `_ENUM_FAILS`（sid -> {fails, next}）与 `_ENUM_LOCK`：同一实例连续失败达到阈值后进入指数退避（2s、4s、8s … 上限 30s）。退避期内本轮跳过枚举，保留该实例现有订阅 / 共享连接，也不重复累加 `_ENGINE["errors"]`；到期重试成功后清零；实例停止时清理其退避记录，避免状态无限增长。
  - `/api/sniff/status` 新增 `enum_timeout`、`enum_backoff`（当前处于退避的实例数）、`enum_failing`（连续失败次数大于 0 的实例数）。
- `app/static/js/07-sniff.js`：状态栏在 `enum_backoff > 0` 时追加「N 个实例退避中」。
- 其它抓包行为与接口契约不变。

## 二、P0-4：清空二次确认 + 敏感头脱敏开关

**问题**：`/sniff` 的「清空」按钮单击即清空抓包；请求 / 响应详情原样展示 `Authorization`、`Cookie` 等凭据，截图或共享屏幕时容易泄露。

**改动**
- **清空二次确认（`07-sniff.js` / `sniff.html`）**：首次点击仅进入待确认态，按钮变红并显示「再点一次确认清空」，3 秒内再次点击才真正执行；超时自动恢复。不使用系统对话框，键盘与移动端行为一致。
- **敏感头脱敏（默认开启）**：
  - `global_capture_core.py`：`SENSITIVE_HEADERS` 含 `authorization`、`proxy-authorization`、`cookie`、`set-cookie`、`x-api-key`、`x-auth-token`、`x-csrf-token`（匹配不区分大小写）；`_mask_headers()` 返回新字典，不修改原始记录。
  - 脱敏在对外输出环节生效：`_public()`（`/api/sniff/rows` 与 WS `row` / `row_update` 推送）和 CSV 导出统一掩码。开关 `redact_headers` 持久化在 `sniff_filters.json`，默认 true；旧配置文件缺少该字段时回落默认开启。
  - 开关入口：`/sniff` 左侧筛选栏新增「敏感头脱敏（Authorization / Cookie 等显示为 ***）」勾选框，随「过滤规则 → 保存」一并提交；关闭后可见原始值，供排障使用。
- **后台标签页停止轮询（P1-1 部分）**：`07-sniff.js` 的 `refreshStatus()` 在 `document.visibilityState === "hidden"` 时直接返回；监听 `visibilitychange`，恢复可见时立即补一次刷新。

## 三、自测与验证

- `test_global_capture.py` 新增 `SniffPrivacyTests`（5 项）：掩码大小写不敏感、默认掩码且不修改原记录、关闭脱敏显示原始值、查询与规则持久化布尔值、WS 载荷脱敏。该文件合计 29 项。
- `test_sniff_reconcile.py` 新增 5 项：短超时透传、兼容旧两参桩函数、退避跳过并保留订阅且成功清零、停止实例清理退避状态、`cdp_http` 超时夹取。该文件合计 10 项。
- `test_sniff_ui.js` 新增 10 项断言（共 68 项）：两次点击才清空、首次不请求接口、按钮文案恢复、脱敏开关默认开启、规则关闭时同步取消勾选、保存携带 `redact_headers`。
- 全量回归：Python 833 通过 / 7 跳过；`npm run test:ci` 退出码 0（含 i18n 覆盖率与静态契约）。

## 四、真机验证步骤

1. 启动服务：`RUNTIME_BACKEND=local python -m uvicorn app.main:app --host 127.0.0.1 --port 8000`（或 Docker 部署）。
2. 打开 `/sniff`，访问任意带登录态的站点，选中请求查看「请求头」「响应头」：`Authorization`、`Cookie`、`Set-Cookie` 应显示为 `***`。
3. 打开「过滤规则」取消勾选敏感头脱敏并保存，重新应用筛选后应看到原始值；再次勾选保存应恢复掩码。重启服务确认开关持久化。
4. 点「清空」：首次点击仅变红提示，等待 3 秒自动恢复且数据仍在；3 秒内连点两次，列表清空并收到 `cleared` 推送。
5. 双开 `/sniff` 并切到后台标签：Network 中 `/api/sniff/status` 的 10 秒轮询应停止；切回后立即出现一次请求。
6. 让一个实例失联（停掉其 CDP 端口或暂停容器），访问 `/api/sniff/status`：约 6 秒内出现 `enum_backoff: 1`、`enum_failing: 1`，其它实例抓包持续；恢复后归零，状态栏的「退避中」随之消失。

## 五、后续可选（未做）

- P1-1 剩余：`05-tools.js`、`devtools.html` 等页面的后台轮询统一收口。
- P1-2：筛选 chip 条、密度切换、详情 JSON 自动格式化与复制 / 下载。
- P1-4：HAR 1.2 导出（可直接复用已脱敏的输出层）。
- P2：跨 Target / Worker / iframe 事件补挂、会话级拦截策略、MCP 控制面。
