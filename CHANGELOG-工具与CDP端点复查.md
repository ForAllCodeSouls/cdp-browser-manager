# 变更说明：05-tools.js 与 CDP 命令主端点复查（2026-12-22）

本轮按指定方向系统审查了 `app/static/js/05-tools.js`（1510 行 / 90KB）与 `app/main.py` 的 CDP 命令主端点及同源代理链路。共确认并修复 4 个真实问题。

## 前端 05-tools.js

### 1. 生成的连接代码永远无法复制（功能性 bug，100% 触发）
- **问题**：`copySnippetCode()` 用 `code.startsWith("# ")` 判断"代码还没生成"。但 5 个库（pydoll / websocket-client / Playwright / nodriver / DrissionPage）生成的代码首行全是 `# pip install ...` 安装注释，同样以 `# ` 开头，于是点「复制代码」永远提示"代码还没生成"，复制功能完全失效。
- **修复**：抽出 `SNIPPET_PLACEHOLDER` 常量，`renderSnippetCode()` 与 `copySnippetCode()` 共用，仅当代码恰好等于占位文本时才拦截。

### 2. 拖入监控时无效 sid 会污染监控清单
- **问题**：`dropToMonitor()` 的条件 `if (!sid || !instances[sid] || !monitorSids.includes(sid)) toggleMonitorSid(sid, true)` 把"无有效 sid"与"尚未勾选"合并判断，导致拖拽数据为空或 sid 已消失时仍调用 `toggleMonitorSid("" / 无效 sid, true)`，把无效值 push 进 `monitorSids` 并同步到所有主机。
- **修复**：先 `if (!sid || !instances[sid]) return;`，再判断是否已勾选。

- 新增 `test_tools_ui.js`（10 项）并纳入 `npm run test:ci`。

## 后端 main.py CDP 命令主端点

### 3. `api_cdp_cmd` 的 `params` 非对象时返回 502 而非 400
- **问题**：`params = payload.get("params") or {}` 既没校验类型，还把 `[]`/`""`/`0`/`False` 静默吞成 `{}`；非空非 dict（如 `"junk"`、`5`）会一路透传到 CDP 再报 502。
- **修复**：仅在 `params is None` 时回落空字典，其余非 dict 明确返回 400。

### 4. `cdp_command` 缺少 target_id 入口防御
- **问题**：定时任务等内部调用方会把持久化 `schedules.json` 里的 `tid` 直接传入，若含 `/ ? #` 等字符会拼出非预期的 `ws://{ip}:9222/devtools/page/{tid}` 路径。
- **修复**：`cdp_command` 入口用 `valid_target_id()` 防御性校验，异常以 `ValueError` 抛出，由调用方记为失败。

- 新增 `test_backend_p0_fixes.py` 中 2 项回归测试（非 dict params、非法 tid）。

## 复查确认无问题的项（未改动）
- `ALLOWED_CDP_METHODS` 白名单与 `ALLOWED_CDP_DOMAINS` 在 `/api/instance/{sid}/cmd` 与脚本注入通道共用；`TARGET_ID_RE`、`normalize_target_url` 正常。
- `auth_exempt` 鉴权边界清晰：`/<port>/json/*` 与 `/api/instance/*/cmd` 需密钥，`/<port>/devtools/*` 静态资源放行但 WS 单独校验 `query_key_ok`；`/api/share/view` 由分享令牌单独鉴权。
- `cdp_devtools_ws` 先建上游再 accept、失败时显式 close upstream，事件回放快照避免重复补发。
- 05-tools.js：innerHTML 渲染均经 `esc()`/`jsArg()`；`cdpInfoGen` 代数守卫防异步写回过期弹窗；后台省流定时器统一登记与清理；批量停止用 `Promise.allSettled` 汇总失败项；首轮多端同步取 rev 最大并按 host 确定性解平局。

## 验证
- Python：`python -m unittest discover -p "test_*.py"` → 813 通过 / 7 跳过。
- 前端：`npm run test:ci` → 全套件 0 失败（tools UI 10 项、sniff 55 项、主题 109+55 项等）。
