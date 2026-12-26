# 第十轮：自动化与脚本扩展（清单 18–24）

> 基线：`679e13d`（第九轮抓包与 DevTools 增强）。
> 目标：在不新增任何第三方依赖、不突破既有「有界内存 + 原子写盘 + 只做白名单字段」约束的前提下，把主面板的自动化能力从「一次性批量 / 间隔定时」补到「cron 调度、事件驱动、组合动作、执行历史、录制可编辑、脚本可导入导出」。所有新接口仍走既有鉴权与写操作审计中间件。

## 一、实现概览

| # | 功能 | 实现要点 |
|---|---|---|
| 18 | cron 表达式调度 | `app/automation_core.py`：`cron_validate` 校验 5 段（分 时 日 月 周，支持 `* , - /` 与 `@hourly/@daily/@weekly/...` 宏），`cron_next(expr, after)` 按本地时区逐日推进求下一次匹配时刻（日与周同时受限时取并集，符合标准 cron 语义）；`schedules_core._next_run_for` 有 `cron` 走 `cron_next`、否则 `now + interval_sec`；`POST /api/schedules` 保存时校验并写 `cron` 字段（≤120 字符），新增 `POST /api/schedules/{job_id}/run` 立即执行（同一任务正在跑返回 409）；前端定时任务卡片展示 cron 表达式、下次执行时间、失败标记与「立即执行」按钮 |
| 19 | 事件触发器规则引擎 | 事件：`instance.exited`（实例异常退出 / 停止）、`schedule.ok`、`schedule.fail`（定时任务成功 / 失败）；动作：`eval`（向目标标签下发 `Runtime.evaluate`）、`stop`（停止实例）、`webhook`（POST JSON 到 http/https 地址，5 秒超时，附 `X-CDP-Trigger: 1`）。规则字段白名单：`match_sid` 精确匹配、`match_keyword` 在事件 JSON（小写）中做子串匹配、`cooldown_sec` 0–86400 冷却（冷却期内不重复触发）。`emit_event` 命中后在锁外执行动作、再回写统计，永不向外抛异常；`DATA_DIR/triggers.json` 最多 `TRIGGERS_MAX`（200）条；`POST /api/triggers/{id}/test` 立即试跑一次 |
| 20 | 组合动作模板 | 步骤类型白名单 `eval` / `navigate` / `wait`：`expression` ≤20000 字符、`url` 仅 http/https ≤2000、`ms` 0–60000；单模板最多 `STEPS_MAX`（20）步、模板数 `ACTIONS_MAX`（100）；`run_action_steps(targets, steps)` 按目标顺序逐步执行，失败即停并记录出错步骤，整体预算 `ACTION_RUN_TIMEOUT`（默认 60 秒），逐目标逐步骤返回结果；`DATA_DIR/action_templates.json` 持久化 |
| 21 | 执行历史 | `record_history(kind, name, status, ok, fail, duration_ms, detail, error)` 统一入库到 `DATA_DIR/exec_history.json`，有界 `HISTORY_MAX`（300）条；`kind` 覆盖 `batch`（批量执行）、`schedule`（定时任务）、`action`（组合动作）、`trigger`（事件触发）。`GET /api/exec-history?kind=&limit=&q=` 返回倒序、按类型过滤与关键字匹配的结果；`DELETE /api/exec-history?kind=` 按类型或全量清空（前端二次确认） |
| 22 | 录制脚本编辑 | 后端 `store_core.py` 新增 `_clean_delay`（0–60000 毫秒）与 `_clean_rec_events`：只保留 `click` / `key` 两类事件，`click` 规整 `x/y/vw/vh`（0–100000）与 `nx/ny`（0–1），`key` 保留 `key`（≤40 字符）与 `ctrlKey/metaKey/altKey/shiftKey`，最多 500 条，畸形条目丢弃而不报 500。前端录制列表新增「编辑」：弹窗内可改名称、按键内容、坐标、每步等待毫秒，支持上移 / 下移 / 删除 / 新增点击（`x=y=0`）与新增按键（默认 `Enter`），保存回存同一录制 id；回放时按每步 `delay` 等待（旧数据缺省 150ms，夹取 0–60000） |
| 23 | 批量执行脚本文件载入 | 批量执行弹窗新增「上传 JS 文件」：读取前先判 `size ≤ 200KB`，超限直接拒绝并提示；只把文本填入代码框，不自动执行（仍需点「执行」确认）；填好后提示栏显示文件名与字节数 |
| 24 | 片段库分组与导入导出 | `store_core.py` 片段保存新增 `group` 字段（≤30 字）；前端片段库增加分组输入框、卡片分组徽标、载入回填分组。`GET /api/snippets/export` 输出 `{format:"cdp-snippets", version:1, exported, snippets:[{name, group, code}]}` 触发浏览器下载；`POST /api/snippets/import` 按 `name + group` 合并（同键更新、异键新增，空名或空代码跳过），单次 ≤200 条、总量 ≤500 条、空库写入失败返回 500 |

## 二、文件变更

| 文件 | 变更 |
|---|---|
| `app/automation_core.py`（新增，744 行） | 执行历史、cron 校验与下次时刻、触发器规则引擎、组合动作执行、片段导入导出、11 条路由注册；`REQUIRED_DEPS = (DATA_DIR, audit, log, parse_json_body, cdp_command, stop_instance, store_load, store_save)` |
| `app/main.py` | `_automation()` 惰性依赖获取；`api_batch_exec` 记录 `batch` 执行历史；`sync_instances` 检测到实例异常退出时派发 `instance.exited`；末尾 `bind_core_deps("automation_core", ...)` + `_register_automation_core(app)` |
| `app/schedules_core.py` | `schedule_run` 记录 `schedule` 历史并在结束派发 `schedule.ok` / `schedule.fail`；`_next_run_for` 支持 cron；`api_schedules_save` 校验并保存 `cron`；新增 `api_schedule_run_now` 与 `POST /api/schedules/{job_id}/run` |
| `app/store_core.py` | 片段保存新增 `group`；新增 `_clean_delay`、`_clean_rec_events`，`api_recordings_save` 改用规整后的白名单事件 |
| `app/templates/index.html` | 工具菜单新增「组合动作模板 / 事件触发器 / 执行历史」；批量执行弹窗新增文件上传；片段库新增分组输入与导入导出按钮；定时任务新增 cron 输入；新增 `trigMask` / `actMask` / `histMask` / `recEditMask` 四个弹窗；加载 `09-automation.js` |
| `app/static/js/06-boot.js` | `MASK_CLOSE` 补 4 个新弹窗；片段分组（保存带 group、卡片徽标、载入回填）；定时任务卡片（cron 展示、失败标记、下次执行、立即执行）与保存携带 cron；录制列表「编辑」按钮；回放按每步 `delay` 等待 |
| `app/static/js/09-automation.js`（新增） | 触发器（列表 / 新建 / 编辑回填 / 校验 / 测试 / 删除）、组合动作模板（列表 / 保存 / 编辑 / 删除 / 收集当前已打开标签为目标并展示逐目标结果）、执行历史（类型筛选 / 搜索防抖 220ms / 清空确认 / 状态徽标）、批量文件载入、片段导出与导入、录制脚本编辑全部前端逻辑 |
| `test_automation.py`（新增） | 25 项：cron 校验与下次时刻（含 2 月 29 日与宏）、触发器匹配 / 冷却 / 关键字 / 启停 / 测试 / 上限、组合动作步骤清洗 / 执行 / 预算、执行历史过滤与清空、录制事件清洗、定时任务 cron 与立即执行、片段导入导出与原子上限、路由注册 |
| `test_automation_ui.js`（新增） | 76 项：三入口接线、触发器渲染 / 编辑 / 三类校验 / 新建 / 编辑保存 / 测试 / 删除确认、动作模板渲染 / 校验 / 编辑 / 目标收集 / 失败展示 / 删除确认、历史渲染 / 类型筛选 / 防抖 / 清空确认、文件超过 200KB 拒绝与正常载入、片段分组 / 导出 / 非法 JSON 拒绝 / 导入、录制编辑全部操作与回存、定时任务 cron 展示 / 失败标记 / 立即执行 / 校验 |
| `test_r4_fixes.js` | `.mask` 总数断言 28 → 32 |
| `test_module_boundaries.py` | `CORE_NAMES` 增加 `automation_core`；签名用例增加 `cron_validate`、`run_action_steps` |
| `package.json` | `test:ci` 末尾接入 `test_automation_ui.js` |
| `README.md` / `功能说明.md` / 路线图 | 同步第十轮能力、接口、环境变量与自检计数 |

## 三、接口清单

| 方法 | 路径 | 说明 |
|---|---|---|
| GET / POST | `/api/triggers` | 列出规则（附 `events`、`actions`、`limits`、每条 `cooldown_left`）/ 新建或按 `id` 更新 |
| DELETE | `/api/triggers/{tid}` | 删除规则 |
| POST | `/api/triggers/{tid}/test` | 立即按规则动作试跑一次，可带 `sid` / `tid` 补目标 |
| GET / POST | `/api/action-templates` | 列出 / 新建或按 `id` 更新组合动作模板 |
| DELETE | `/api/action-templates/{tid}` | 删除模板 |
| POST | `/api/action-templates/run` | `{id, targets:[{sid,tid}]}` 或 `{steps, targets}`，按目标逐步执行并返回逐项结果 |
| GET | `/api/exec-history` | `kind` / `limit`（默认 100，上限 500）/ `q`，倒序返回 `rows/total/kinds` |
| DELETE | `/api/exec-history` | `kind` 为空清空全部，否则只清对应类型 |
| GET | `/api/snippets/export` | 导出片段库 JSON（`format=cdp-snippets`） |
| POST | `/api/snippets/import` | 导入并按 `name + group` 合并，返回 `added/updated/skipped/total` |
| POST | `/api/schedules/{job_id}/run` | 立即执行一次定时任务（执行中返回 409） |

变更的既有接口：`POST /api/schedules` 新增可选 `cron` 字段（5 段，校验不通过返回 400 与中文原因，保存后按 cron 计算 `next_run`）；`POST /api/snippets` 新增可选 `group`；`POST /api/recordings` 接受带 `delay` 的事件并按白名单规整。

## 四、关键环境变量

`TRIGGERS_MAX`（200）、`ACTION_TEMPLATES_MAX`（100）、`ACTION_RUN_TIMEOUT`（60 秒，下限 5 秒）、执行历史上限固定 300 条（`HISTORY_MAX`）、组合动作最多 20 步、录制最多 500 步、片段库总量上限 500 条。

## 五、风险点与兼容性

- **触发器动作的副作用**：`stop` 会真实停止实例、`eval` 会在页面上下文执行任意 JS、`webhook` 会携带事件数据外发。三者都是用户显式配置的规则，后端只做字段白名单与地址协议校验，不做语义判定；规则列表明确展示「事件 → 动作」与最近错误，避免配置后不知道已执行。webhook 只允许 `http://` / `https://`，超时 5 秒，异常只回写错误文本，不重试。
- **事件派发路径**：`stop_instance` / `schedule_run` / `api_batch_exec` 热路径上的 `emit_event` 默认在独立守护线程执行动作，不阻塞实例回收与调度线程；任何异常在 `emit_event` 内部吞掉并只写 debug 日志。`instance.exited` 只在「运行中 → 退出」分支派发，手动停止同样会触发（这是用户可预期的「停止事件」），如需只对异常退出触发可改用 `match_keyword` 过滤 `status`。
- **cron 求下次时刻的代价**：`cron_next` 以天为步长最多向后找 5 年，极端组合（如 2 月 29 日且限定星期）最坏数百次迭代，在保存与调度 tick 时调用可接受；解析失败一律返回 400 中文原因，不会写入半成品任务。周字段按标准 cron 采用 0/7 = 周日，日与周同时受限时取并集。
- **组合动作整体时限**：动作步骤共用 `ACTION_RUN_TIMEOUT`（默认 60 秒）总预算，`wait` 单步上限 60 秒；超预算的后续步骤标记失败并停止该目标，已完成步骤不回收（`navigate` / `eval` 已生效）。路由放进线程池执行，避免长时间占住事件循环。
- **执行历史的磁盘与写入**：每次批量执行 / 定时任务 / 组合动作 / 触发器命中都写一次 `exec_history.json`（原子替换，最多 300 条），高频定时任务（如每分钟）会产生持续的整文件写；单文件体量小（约数百 KB 上限），如后续发现 IO 抖动可改为按天分文件。历史接口按 `kind` 与关键字在内存过滤后截取，未做服务端分页，超过 100 条需靠 `limit`。
- **录制编辑的坐标一致性**：手工修改 `x/y` 时，若录制事件带 `vw/vh` 则按视口重算 `nx/ny` 以保持归一化回放；缺少视口信息时删除 `nx/ny`，回放退回像素坐标。老录制没有 `delay` 时按 150ms 兜底，与改动前行为一致。
- **文件上传与导入的边界**：批量文件只做 `FileReader.readAsText` 后填框，不执行、不上传后端；超过 200KB 直接拒绝并清空选择。片段导入先在前端做 JSON 解析与 `snippets` 数组校验，格式错误不发请求；后端再校验条数上限与总量上限（超过时整批不写入，防止半导入状态）。
- **对既有测试的影响**：新增 4 个 `.mask` 使 `test_r4_fixes.js` 的 mask 总数断言由 28 改为 32（其余断言不变）；`test_module_boundaries.py` 的 `CORE_NAMES` 与签名用例同步纳入 `automation_core`；`test_automation_ui.js` 依赖 `/api/list` 返回实例，故 mock 中同时提供两个运行中实例与 `sessionStorage` 的 `tabs_<sid>` 缓存。

## 六、验证结果

| 项 | 结果 |
|---|---|
| `python -m unittest test_automation`（新增） | **25 通过 / 0 失败** |
| `node test_automation_ui.js`（新增） | **76 通过 / 0 失败** |
| `python -m unittest test_module_boundaries` | 3 通过 / 0 失败 |
| `python -m unittest discover -p "test_*.py"` | **932 通过 / 7 跳过**（较第九轮 +25） |
| `npm run test:ci` | 全量通过（含新增 `test_automation_ui.js`；`test_i18n_coverage` 27 项、`test_r4_fixes` 33 项均通过） |
| 语法自检 | `node --check 09-automation.js` / `06-boot.js` 通过；`py_compile` 覆盖 `automation_core.py`、`main.py`、`schedules_core.py`、`store_core.py`；`09-automation.js` 中 31 个 DOM id 全部在 `index.html` 存在，顶层函数名与既有 14 个 JS 文件无冲突 |
