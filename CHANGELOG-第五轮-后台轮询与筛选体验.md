# 第五轮迭代：后台可见性轮询与 /sniff 筛选体验（P1-1 + P1-2 收尾）

> 基准：`b701b6d`（第四轮 HAR 内联响应体）。
> 范围：路线图 P1-1 其余页面、P1-2 剩余项；纯前端改动，不变更后端 API 与数据契约。

## 1. P1-1：统一定时器登记与可见性感知轮询

**根因**：此前各页面独立管理 `setInterval`，`07-sniff.js` 的 `refreshStatus()` 与 `devtools.html` 的 `refreshTabs()` 无清理句柄；`05-tools.js` 虽有 `bgPollTimers` 但回前台不补刷镜像状态检查。多标签长期后台打开时产生无效请求，局部重载时可能叠加定时器。

**实现**（`app/static/js/00-shared.js`）：`CDMP_SHARED` 新增三个原语：

| 原语 | 作用 |
|---|---|
| `registerTimer(id, handle)` | 按 id 登记 interval；同 id 重复注册先清旧句柄与旧监听 |
| `clearTimers(id?)` | 清理指定 id（不传则清理全部）的 interval 与 visibilitychange 监听 |
| `onVisibleInterval(id, fn, ms)` | 注册可见性感知 interval：隐藏时跳过周期回调，恢复可见立即补刷一次 |

**接入**：
- `07-sniff.js`：`onVisibleInterval("sniffStatus", refreshStatus, 10000)`，原有 `refreshStatus()` 的 hidden 守卫保留作为直接调用的防御。
- `devtools.html`：`onVisibleInterval("devtoolsTabs", refreshTabs, 3000)`，回前台自动补刷标签列表（原有 visibilitychange 仅保留断线重载 iframe 逻辑）。
- `05-tools.js`：`onVisibleInterval("toolsCheckImage", checkImageStatus, 300000)`；`stopBgPollTimers()` 同步调用 `clearTimers("toolsCheckImage")`，与后台省流生命周期保持一致，回前台立即补刷镜像状态。

## 2. P1-2：/sniff 筛选条件 chip 条、密度切换与状态文字标签

- **筛选条件 chip 条**（`sniff.html` 新增 `#activeFilters`，`07-sniff.js` 新增 `activeFilterChips()` / `renderActiveFilters()`）：
  - 实时展示当前生效的全部条件：实例、页面、资源类型、状态码、方法、关键字、显示已隐藏；每个 chip 带 `×` 可单独移除并触发重渲染与服务端刷新。
  - 过滤规则命中项数量与「未脱敏」状态以只读提示 chip 展示，点击直接展开过滤规则面板。
  - 存在条件时显示「一键重置」（复用 `btnReset` 逻辑）。
- **列表密度切换**：顶栏 `#btnDensity`，在「舒适」与「紧凑」间切换（body class `density-compact` / `density-comfort` 控制行内边距与字号），偏好持久化到 `localStorage` 的 `cdpManagerSniffDensity`（键名已加入 `CDMP_CONST.STORAGE`）。
- **状态色块文字标签（色盲友好）**：状态列在颜色与数字之外附短文字标签——2xx「成功」、3xx「跳转」、4xx「请求错」、5xx「服务错」、失败「失败」，同时写入 `title` 便于读屏；列宽调整为 92px（手机端 80px），深浅主题均使用语义变量。
- **i18n**：新增 15 条中/英/日词条至 `01b-i18n-extra.js`，无重复 key，覆盖率测试通过。

## 3. 测试与验证

- 新增 `test_shared_timers.js`（18 项，已纳入 `npm run test:ci`）：重复 id 去重、隐藏跳过周期回调、恢复可见补刷、`clearTimers` 移除监听、无参全量清理，以及三个页面的接入契约。
- `test_sniff_ui.js` 由 84 项增至 **111 项**：状态标签、chip 条与筛选条件一致性、单条移除、一键重置、密度切换与持久化、只读提示 chip 打开规则面板。
- 全量回归：**Python 857 通过 / 7 跳过**（无后端改动）；`npm run test:ci` **退出码 0、0 失败**；`node test_i18n_coverage.js` 27 项全通过。

## 4. 真机验收步骤

1. 打开 `/sniff`，组合设置实例、类型、关键字、勾选「显示已隐藏」，确认顶部 chip 条逐项列出；点击某条 `×` 仅清除该条件，点击「一键重置」全部清空。
2. 关闭「敏感头脱敏」或保存一条隐藏规则，确认「未脱敏」/「过滤规则 N」只读 chip 出现，点击可展开过滤规则面板。
3. 点击顶栏「舒适 / 紧凑」，确认行高变化；刷新 `/sniff` 后密度偏好保持。
4. 观察状态列：200 显示「成功」、404 显示「请求错」、500 显示「服务错」；切换深/浅及角色主题，确认文字对比度可读。
5. 同时打开 `/`、`/sniff`、`/devtools` 多个标签页，在浏览器 DevTools → Network 中切到后台 30 秒，确认无 `/api/sniff/status`、`/api/devtools/*/tabs`、`/api/images/status` 周期轮询；切回前台立即各补刷一次且无重复叠加。

## 5. 风险与边界

- 本轮仅改动前端静态资源，刷新页面即可生效，无需重建二进制或重启后端（二进制内嵌静态资源需重新构建 `build_binary.sh`）。
- `onVisibleInterval` 依赖 `document.visibilityState`；在无 DOM 的纯 Node 环境下仅调用 `registerTimer` / `clearTimers` 安全，调用 `onVisibleInterval` 需提供 `document`。
- 密度偏好存于浏览器本地，不影响多设备同步的服务端偏好。
