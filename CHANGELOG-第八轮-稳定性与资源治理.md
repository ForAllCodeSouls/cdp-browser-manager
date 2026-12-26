# 第八轮：稳定性与资源治理（清单 1–7）

> 基线：`f26a025`（第七轮统一交互反馈与主题快捷切换）。
> 目标：补齐路线图 P1-5 及清单 1–7，全部能力默认保守（空闲回收、崩溃自愈默认关闭），不改变既有创建/停止/批量执行行为。

## 一、核心实现：新增 `app/resilience_core.py`

按既有 core 模式（`REQUIRED_DEPS` + `_m()` + `register(app)`）接入 `app/main.py`，不引入 psutil 等第三方依赖；依赖经 `bind_core_deps` 显式注入。

| # | 功能 | 实现要点 |
|---|---|---|
| 1 | 内存水位控制器与优雅排空（P1-5） | 直读 cgroup v2 / v1 / `/proc/meminfo`，四级水位 `ok/warn/drain/reject`；达 drain 自动排空空闲实例，达 reject 拒绝新建（`/instance/new` 返回 503）；阈值 80/92/97% 可调 |
| 2 | 实例崩溃自动拉起 | `sync_instances` 感知意外退出/外部删除后，按 `RESILIENCE_AUTO_RESTART` 开关后台重建，继承原启动配置；按实例/目录名限频（默认 10 分钟最多 3 次），仅 Docker 后端生效 |
| 3 | CDP 就绪主动探针 | `probe_cdp_ready(sid, timeout)` 轮询 `/json/version` 并写回 `cdp_ready`；`POST /api/instance/{sid}/cdp-probe` 供面板手动触发 |
| 4 | 实例健康度三态 | `to_view` 注入 `health: {state, reason, cdp_ready}`：正常 / 降级（未运行或 CDP 未就绪）/ 异常（exited/dead/stop_failed 及原因） |
| 5 | 批量任务并发闸门 | HTTP 中间件对 `POST /api/batch/exec` 做并发计数与上限（默认 4），超限 429 并提示稍后重试，不改动原批量执行主体 |
| 6 | 磁盘配额守卫 | 统计 `DATA_DIR` 占用（默认上限 512MB），超阈值按最旧优先清理白名单目录 `forensics / sniff_snapshots / capture_cache / tmp` 下的旧文件，绝不触碰配置与审计；提供手动清理接口 |
| 7 | 优雅退出与孤儿进程清理 | 注册 `SIGTERM`/`SIGINT` 与 `atexit` 幂等钩子：排空可丢弃文件、本地后端清理全部本地进程、可选排空空闲实例；保留原信号处理器链 |

## 二、接口与面板

| 接口 | 说明 |
|---|---|
| `GET /api/resilience/status` | 内存、磁盘、健康度汇总、配置、上次巡检动作与当前批量并发数 |
| `POST /api/resilience/config` | 白名单更新并持久化到 `DATA_DIR/resilience_config.json`，自动维持 `warn ≤ drain ≤ reject` |
| `POST /api/resilience/drain` | 按空闲时长排空实例（前端二次确认） |
| `POST /api/resilience/prune` | 立即清理可丢弃旧文件 |
| `GET /api/instance/{sid}/health` | 单实例健康详情 |
| `POST /api/instance/{sid}/cdp-probe` | 主动探测 CDP 就绪状态 |

主面板「工具 → 运维治理 → 系统健康」新增 `#resilienceMask` 弹窗（`08-resilience.js` + `panel.css`）：双列水位条、健康度三态统计、实例探测按钮、治理设置表单、清理与排空按钮；通过 `CDMP_SHARED.onVisibleInterval` 8 秒可见性轮询，关闭即注销；排空按钮走二次确认。

## 三、关键环境变量

`RESILIENCE_DISABLED`、`RESILIENCE_MEM_WARN`（80）、`RESILIENCE_MEM_DRAIN`（92）、`RESILIENCE_MEM_REJECT`（97）、`RESILIENCE_IDLE_TTL`（0=关闭）、`RESILIENCE_DISK_MAX_MB`（512）、`RESILIENCE_DISK_WARN`（85）、`RESILIENCE_AUTO_RESTART`（0=关闭）、`RESILIENCE_AUTO_RESTART_MAX`（3）、`RESILIENCE_AUTO_RESTART_WINDOW`（600）、`RESILIENCE_BATCH_CONCURRENCY`（4）、`RESILIENCE_CHECK_INTERVAL`（30）。

## 四、风险点与兼容性

- `request.is_disconnected` 等既有行为未改动；新增中间件仅拦截 `/api/batch/exec`，其余请求零开销透传。
- `CDP` 活动时间由 `cdp_command` 写入 `item["last_activity"]`；未产生过 CDP 调用的实例不会因缺乏时间戳被误判为空闲。
- 崩溃自动拉起默认关闭，避免与用户手工清理、测试环境冲突；开启后仅对 Docker 后端生效且受限频保护。
- 磁盘清理白名单不含 `instances.json`、审计日志、用户 profile 目录；`DATA_DIR` 外文件不受影响。
- `test_r4_fixes.js` 的 mask 总数断言由 27 更新为 28（新增系统健康弹窗）。

## 五、验证结果

| 项 | 结果 |
|---|---|
| `python -m unittest test_resilience`（新增） | 12 项全通过（水位分级、准入拒绝、最旧优先清理、三态健康、空闲排空、并发闸门、配置不变量、自动拉起限频、幂等退出、探针、API 路由） |
| `python -m unittest discover -p "test_*.py"` | **879 通过 / 7 跳过**（较第七轮 +12） |
| `node test_resilience_ui.js`（新增） | **18 通过 / 0 失败**（状态渲染、水位条、三态、配置保存、清理、排空二次确认、CDP 探测、无 JS 异常） |
| `npm run test:ci` | 全量通过（已纳入新测试） |
