# 变更说明：安全与边界复查（2026-12-21）

本轮覆盖前几轮未深挖的模块：注入脚本、stealth 身份伪装、DevTools 核心、定时任务、通知/Webhook、加密保险库、多端同步、只读分享、远程主机令牌、静态文件服务与四个独立页面。结论：绝大多数模块防护到位，确认并修复 1 个真实问题。

## 修复：静态文件服务路径穿越防护不严密

- **问题**：`serve_static`（`app/main.py`）用 `str(f).startswith(str(STATIC_DIR.resolve()))` 判断文件是否在静态目录内。字符串前缀判断存在经典绕过——若存在名为 `static*` 的兄弟目录（如 `static_evil`），请求 `/static/../static_evil/secret.txt` 解析后路径为 `<app>/static_evil/secret.txt`，其字符串仍以 `<app>/static` 开头，会被误判为目录内文件并返回，构成任意文件读取。
- **修复**：改用 `Path.is_relative_to()`（Python 3.9+，本项目 CI 为 3.11）做真正的路径层级判定，杜绝前缀绕过。
- **测试**：新增 `test_static_traversal.py`，构造 `static` 与 `static_evil` 兄弟目录，验证正常文件可访问、`../` 与 URL 编码穿越均返回 404。

## 复查确认无问题的项（未改动）

- **注入脚本 / stealth**：CDP 白名单（脚本通道与主端点共用）、脚本 ID 正则校验、内置脚本不可覆盖、指纹伪装守护的事件缓存与去重、非对象帧防护均到位。
- **DevTools 核心**：注入幂等（`__cdmp*` 标记）、锚点唯一性校验、事件/body/资源三级 LRU 淘汰、落盘字节预算与原子替换、脏数据守卫、注释显示多轮踩坑已修复。
- **定时任务**：并发上限与防重叠、逻辑时钟、脏数据逐条健壮判定、合并回写避免丢失更新、写盘失败报 500。
- **通知 / Webhook**：事件白名单、冷却去重、URL 仅允许 http(s)、后台线程发送不影响主流程。
- **加密保险库**：PBKDF2(20 万次)+HMAC 校验+CTR 加密、主密钥仅内存、锁定时清空、compare_digest 校验。
- **多端同步**：rev 逻辑时钟（LWW）、sid 级细粒度合并、同 rev 时按 host 确定性排序、写入失败不广播。
- **只读分享 / 主机令牌**：`compare_digest` 防时序、过期校验、sid 白名单；短期票据不可建永久令牌（防提权链）、令牌日志脱敏。
- **前端 XSS**：所有 innerHTML 注入点均经 `esc()`（转义 `& < > " '` 五种字符），内联参数用 `jsArg()`；固定文案中的 `<br>`/`<button>` 为有意的 HTML。
- **SSRF**：`_remote_open` 逐跳校验 URL 与连接对端 IP，环境变量与面板添加的主机均过防护。

## 验证

- Python：`python -m unittest discover -p "test_*.py"` → 811 通过 / 7 跳过。
- 前端：`npm run test:ci` → 全套件 0 失败（主题 109+55、抓包 55 等）。
