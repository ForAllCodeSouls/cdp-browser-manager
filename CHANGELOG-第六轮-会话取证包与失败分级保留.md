# 第六轮：会话取证包与失败分级保留（P1-3 / I-3）

> 基线：`056af62`（第五轮，P1-1/P1-2/P1-4 已全部完成）。
> 目标：定时任务 / 批量执行失败时，能够复盘「万次里那一次失败」的完整现场，且不显著增加磁盘与内存占用。

## 一、核心实现

新增 `app/forensics_core.py`，以 `REQUIRED_DEPS` + `_m()` + `register(app)` 的既有 core 模式接入 `app/main.py`。

### 1. 数据来源与脱敏

| 来源 | 采集方式 | 说明 |
|---|---|---|
| 抓包记录 | `global_capture_core._RECORDS` 窗口快照 | 经 `_public(rec, redact=True)` 输出，**强制脱敏**，不受页面脱敏开关影响 |
| 审计日志 | `DATA_DIR/audit_log.json` 尾部回溯 | 复用 `_mask_secrets_text`，只取窗口内、相关 sid 的记录 |
| CDP 调用序列 | `main.cdp_command` 经 `_record_cdp_call` 登记有界环形缓冲（默认 300 条） | 仅方法名、sid/tid、耗时、成败与错误文本，不记 params / 返回值 |
| 控制台 / 异常 | `devtools_core._dt_event_cache` 尽力提取 | 仅当该目标打开过 DevTools 时可用；在包内 `limitations` 明确声明 |

在 main 的 `key=value` 凭据掩码之上，取证模块额外增加裸 `Bearer xxx` 掩码，避免自由文本错误泄漏令牌。

### 2. 失败分级保留

- `level=incident`（失败全量）：`schedules_core.schedule_run` 失败时自动调用 `capture_incident(reason="schedule.fail")`，携带任务名、`job_id`、错误与 `targets` 的 sid/tid；取证异常被完全吞掉，绝不影响任务状态回写。
- `level=sample`（成功采样）：成功任务按 `FORENSICS_SAMPLE_RATE`（默认 `0`）抽样，默认不产生任何额外文件。
- 手动采集：`POST /api/forensics/collect` 或 `/sniff` 顶栏「取证包」→「采集当前筛选」，按当前筛选窗口的 sid/tid 生成包；可选 `include_bodies` 内联少量文本响应体（受独立上限约束）。

### 3. 极简上限与淘汰（均可通过环境变量调整）

| 环境变量 | 默认 | 作用 |
|---|---|---|
| `FORENSICS_DISABLED` | 未设置 | 设为 `1` 整体关闭取证 |
| `FORENSICS_MAX_PACKS` | 20 | 最多保留包数 |
| `FORENSICS_MAX_BYTES` | 16MB | 全部取证包总字节上限 |
| `FORENSICS_MAX_RECORDS` | 300 | 单包最多抓包记录数 |
| `FORENSICS_WINDOW_SEC` | 60 | 默认回溯窗口（秒，5–3600） |
| `FORENSICS_RETENTION_DAYS` | 7 | 保留天数 |
| `FORENSICS_SAMPLE_RATE` | 0 | 成功采样率 |
| `FORENSICS_BODY_MAX_ENTRIES` / `FORENSICS_BODY_MAX_CHARS` / `FORENSICS_BODY_BUDGET` | 20 / 32K / 2MB | 可选内联体的条数、单条字符与总字符预算 |
| `FORENSICS_CDP_CALL_MAX` | 300 | CDP 调用元信息环形缓冲上限 |

淘汰顺序：过期 → 总字节超限 → 包数超限，均按创建时间从最旧开始删除。落盘采用临时文件 + `os.fsync` + `os.replace` 原子替换；ID 为 `f` + 20 位十六进制并严格校验，杜绝路径穿越。

### 4. 接口与界面

- `GET /api/forensics`：列出包摘要与当前上限配置；`GET /api/forensics/{fid}`：包全文；`GET /api/forensics/{fid}/download`：以 `.json` 附件下载；`DELETE /api/forensics/{fid}`：删除单个；`POST /api/forensics/collect`：手动采集。
- `/sniff` 顶栏新增「取证包」按钮与弹窗：懒加载列表（失败全量 / 成功采样标签、时间、请求数、字节数、原因与错误）、下载、删除与「采集当前筛选」。弹窗默认隐藏，不增加常态轮询。

## 二、顺带修复

- 取证包 ID 随机段此前未补零，约 1/256 概率生成 19 位十六进制而被 `_valid_id` 跳过，改为 `%012x` 固定宽度。
- 裸 `Bearer <token>` 不在 main 既有 `_mask_secrets_text` 的 `key=value` 匹配范围内，取证模块增加独立掩码层。

## 三、验证结果

| 项 | 结果 |
|---|---|
| `python -m unittest test_forensics` | 10 项全通过（强制脱敏、窗口/sid/tid 过滤、条数上限、审计与 CDP 调用掩码、失败自动取证、采样率、包数/字节/天数淘汰、可选取体、5 个 API 路由与非法 ID 防护） |
| `python -m unittest test_module_boundaries` | 3 项全通过（新增 `forensics_core` 独立 import / 绑定 / 依赖声明检查） |
| `node test_sniff_ui.js` | 129 项全通过（弹窗打开、列表渲染、下载、删除、采集、关闭、无 JS 异常） |
| Python 全量 | **867 通过 / 7 跳过** |
| `npm run test:ci` | 退出码 0、0 失败 |

## 四、真机验收清单

1. 启动服务（`RUNTIME_BACKEND=local` 或 Docker），打开 `/sniff`，确认顶栏出现「取证包」按钮且弹窗默认关闭。
2. 在定时任务中故意配置一个会失败的 `eval` 目标（如无效 tid 或已停止实例），等待失败后打开「取证包」，确认出现 `失败全量 / schedule.fail` 条目，标题含任务名、错误含失败原因。
3. 点击「下载」，用文本编辑器打开 `.json`，确认 `requests[].req_headers.Authorization`、`Cookie`、`Set-Cookie` 与 `audit`/`cdp_calls` 中的凭据均为 `***` 或 `Bearer ***`，无明文令牌。
4. 在 `/sniff` 设置若干筛选条件，点击「采集当前筛选」，确认新包 `sids`/`tids` 与筛选结果一致；点击「删除」确认包消失。
5. 将 `FORENSICS_MAX_PACKS=2` 重启后连续采集 3 个包，确认只剩最近 2 个；将 `FORENSICS_DISABLED=1` 重启，确认「取证包」接口返回 503 且失败不再生成包。

## 五、风险与边界

- 取证包默认不内联请求体/响应体；勾选含体时仍可能包含业务敏感数据，对外分享前须人工复核。
- 控制台事件依赖 DevTools 回放缓存，未打开过 DevTools 的页面不会包含完整控制台日志。
- 取证包为本地只读快照，不替代全量日志系统；保留策略按最旧淘汰，重要现场请及时下载归档。
