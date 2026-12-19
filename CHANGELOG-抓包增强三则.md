# 变更说明：抓包增强三则（连接优化 / 对比说明 / 隐藏计数演示）

> 同步给团队。本次围绕全局抓包 `/sniff` 做了三项改进：① 大幅减少 CDP 连接数；② 新增 `/sniff` 与 `/quiet` 一页对比说明；③ 提供「隐藏但计数」规则效果演示。

## 一、CDP 连接数优化：每实例 1 条连接（共享模式）

**问题**：原实现每个 page 标签各占一条 CDP WebSocket，标签一多连接数线性增长。

**结论（先对齐技术事实）**：CDP 连接绑定单个浏览器实例，全局所有浏览器不可能共用一条，最少每实例一条；但**同一实例的多个标签可以共用一条**——这正是"标签多"场景能省下的部分。

**改动**（`app/global_capture_core.py`）：
- 新增「共享模式」：每个 running 实例建 **1 条浏览器级 CDP WS**（从 `/json/version` 的 `webSocketDebuggerUrl` 取路径、host 换成可达 IP），对每个 page 标签 `Target.attachToTarget(flatten=true)` 拿独立 sessionId，命令/事件都带 sessionId 区分。**N 个标签只占 1 条连接**，连接数从 O(总标签) 降为 O(实例数)。
- **失败自动回退**：浏览器不支持 browser 级连接 / flatten session 时，按实例回退到原「每标签 1 条」模式，功能不中断。两种模式都只启用 Network 域（低暴露）。
- 统一命令通道 `_send_command` 屏蔽两模式差异；`getResponseBody` 仍复用原会话（新开连接取不到已释放响应）。
- 开关：`SNIFF_SHARED_CDP=0` 全局关闭共享、全走回退（默认开启）。
- 可观测性：`/api/sniff/status` 新增 `shared_links` / `shared_sessions` / `cdp_connections` / `shared_enabled`；状态栏显示「N 标签 / M 条连接」，可直接核对省连接效果。
- `enable=false` 时同时清理共享连接与回退订阅。

**验证**：新增 `test_sniff_shared_link.py`（8 项：两标签共用 1 连接、事件按 sessionId 不串扰、命令带 sessionId、detach、失败回退、URL host 替换、状态字段）；完整套件 803 通过 / 7 跳过。

## 二、`/sniff` 与 `/quiet` 对比说明

新增 `抓包对比-sniff与quiet.md`：一页表格对比两者定位、抓取范围、连接模型、启动方式、筛选定位、过滤计数、详情能力、附加能力、缓冲/持久化、开关、入口，并给出「怎么选」建议（全局定位用 sniff，单 tab 精查/暴露度体检用 quiet，可配合）。核对了两者的真实入口与能力，确保文档与代码一致。

## 三、「隐藏但计数」规则效果演示

新增 `demo_sniff_hidden_rules.py`：用真实 `query_rows` 逻辑构造 12 条示例流量，套用 5 条典型规则（隐藏 image/font、隐藏 4xx/5xx、隐藏埋点关键字、正则隐藏静态资源、组合），打印「显示 / 隐藏 / 总数」与 `by_type`/`by_status` 统计对比。

实测结果（总数恒为 12，隐藏项仍计入统计）：

| 规则 | 总请求 | 显示 | 已隐藏 |
|---|---|---|---|
| 隐藏 image + font | 12 | 8 | 4 |
| 隐藏 4xx + 5xx | 12 | 10 | 2 |
| 隐藏埋点关键字 | 12 | 10 | 2 |
| 正则隐藏静态资源 | 12 | 7 | 5 |
| 组合 | 12 | 7 | 5 |

运行：`python demo_sniff_hidden_rules.py`。核心结论：**被隐藏的请求不显示，仍计入总数与各维度统计**；勾选「显示已隐藏」可临时查看，隐藏计数不变。

## 改动文件清单

- `app/global_capture_core.py`：共享连接模式 + 回退 + 统一命令通道 + status 字段。
- `app/static/js/07-sniff.js`：状态栏显示共享/回退连接信息。
- `app/static/js/01b-i18n-extra.js`：新增「条连接」词条。
- `test_sniff_shared_link.py`（新）：共享模式 8 项回归。
- `test_sniff_ui.js`：`__sniffStatus` mock + 状态栏 3 项断言（现 46 项）。
- `抓包对比-sniff与quiet.md`（新）：一页对比说明。
- `demo_sniff_hidden_rules.py`（新）：隐藏规则演示脚本。
- `CHANGELOG-全局抓包.md`：同步连接优化与验证结论。

## 回归

- Python：`unittest discover` 803 通过 / 7 跳过。
- 前端：`npm run test:ci` 全绿（sniff UI 46 项）。
- 未改动 API 语义，旧客户端无感知；共享模式为默认增量优化，失败自动回退，不影响已有功能。
