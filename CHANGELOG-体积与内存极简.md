# CHANGELOG：体积与运行内存极简

目标：在**不改变任何对外行为/接口**的前提下，把二进制包体积与 manager 自身常驻内存压到最低。

## 实测结果（Windows x64，本机）

| 指标 | 优化前 | 优化后 | 变化 |
|---|---|---|---|
| onedir 包体积（`cdp-manager/`） | 96 MB | **33 MB** | -66% |
| 启动后常驻内存（WorkingSet） | 76.1 MB | **60.0 MB** | -21%（复测 77.1 → 59.7） |
| 私有内存（Private） | 61.4 MB | **45.4 MB** | -26% |
| 启动后线程数 | 11 | **8** | -3 |
| 主要体积项 | numpy.libs 21MB、PIL 13MB、cryptography 9.5MB、libcrypto 7.6MB、Cython 3.2MB、tzdata 1.6MB | 仅剩必需项：libcrypto 7.6MB、python313.dll 5.9MB、pydantic_core 5.5MB、libssl 1.5MB、exe 6.0MB | — |

> 说明：浏览器内核（Chrome，数百 MB）与包的体积无关——两种分发策略不变（`build_binary.sh` 默认不带内核）。以上为 manager 自身。

## 一、包体积：PyInstaller 精准裁减（`cdp-manager.spec`）

依据：对核心依赖（fastapi / uvicorn / websockets / docker / requests / jinja2）做静态排查后，确认下列包**运行期不会用到**，此前只是被 `pydantic.v1` / `setuptools` / `requests` 的可选分支间接拉入：

- **裁掉**：`numpy`、`PIL`、`cryptography`、`Cython`、`rich`、`pygments`、`chardet`、`setuptools`、`pkg_resources`、`pip`、`tzdata`，以及开发/测试组件（`unittest`、`doctest`、`test`、`tkinter`、`idlelib`、`pydoc` 等）和未使用的 `win32com` / `pythonwin` / `flet` / `webview`。
- **保留**：`win32`（docker SDK 的 Windows 命名管道需要 pywin32 核心）、`libcrypto/libssl`（HTTPS 下载内核与远端主机代理需要）、`pydantic_core`（FastAPI 必需）。
- 非 Windows 平台自动 `strip=True` 去符号表。
- **UPX 默认关闭**：`build_binary.sh --upx`（或 `PYINSTALLER_UPX=1`）才开启。原因：UPX 压缩后易被杀软误报，且首次运行要把解压到临时目录、启动变慢；是否启用留给部署方权衡。

涉及文件：`cdp-manager.spec`、`build_binary.sh`（新增 `--upx`、构建结束打印体积）。

## 二、运行内存：惰性加载 + 硬上限

### 1. Docker SDK 惰性加载（省约 14MB 常驻）
- `app/main.py` 顶层 `import docker` 改为 `_LazyDockerModule` 代理：真正访问 `docker.from_env` / `docker.errors.*` 时才导入真实模块。
- 本地进程后端（`RUNTIME_BACKEND=local`）启动时直接跳过 `docker.from_env()`，改挂 `_LazyDockerClient()`（原逻辑会先尝试连接 Docker 再失败降级，既费时又刷警告）；Docker 后端行为不变（失败仍降级为惰性重试）。
- 兼容两种测试打桩：`patch('docker.from_env')` 与 `patch.object(main.docker, ...)` 均继续生效。

### 2. 全局抓包内存守卫（`app/global_capture_core.py`）
原实现只有"条数上限"，无字节上限，极端流量下仍可能膨胀。新增：

| 项 | 默认 | 环境变量 | 说明 |
|---|---|---|---|
| 环形缓冲条数 | 1000（原 3000） | `SNIFF_RING_MAX`（50–20000） | 常驻记录数减半 |
| 在途 requestId 表 | 2000（原 4000） | `SNIFF_PENDING_MAX`（100–20000） | 防永不结束的请求撑爆表 |
| 响应体缓存条数 | 100（原 200） | `SNIFF_BODY_CACHE_MAX`（1–2000） | 与总字节预算同时生效 |
| **响应体缓存总字节预算** | **8MB** | `SNIFF_BODY_CACHE_BYTES`（256KB–512MB） | 超出按 LRU 淘汰最久未用；单条超总预算不缓存 |
| 单条详情展示上限 | 128K 字符（原 200K） | `SNIFF_BODY_MAX_CHARS`（1K–4M） | 超出截断并附「已截断，原始 N 字符」 |
| 单条记录头部合计 | 8KB | （常量 `MAX_HEADERS_BYTES`） | 键 128 字符、值 4KB 分项上限之上再加总上限 |

所有上限都有夹取（非法/越界环境变量回落默认），避免误配置导致内存失控。

## 三、自测与真机验证

自动化（已全绿）：
- `python -m unittest test_global_capture`：新增 `test_memory_guards` —— 环境变量夹取、环形 maxlen 校验、缓存总字节预算 LRU 淘汰、单条超预算不缓存、详情截断标记、头部合计上限。
- `python -m unittest test_slim_runtime`（新增 4 项）：`_LazyDockerModule` 按需加载并缓存、`patch.object` 兼容、`RUNTIME_BACKEND=local` 子进程导入 `app.main` 时 `docker not in sys.modules`、spec 排除清单校验。
- 全量：Python 823 项通过（7 项跳过）/ 前端全套 0 失败。
- 体积基线对照（同一台机器、同一轮构建）：基线目录 `dist_base/cdp-manager` 96MB，极简目录 `dist_slim/cdp-manager` 33MB；两版均在 `RUNTIME_BACKEND=local` 下启动并返回 `/api/health` 200。

二进制真机步骤（Windows 本机已验证）：
1. `python -m PyInstaller cdp-manager.spec --noconfirm`（或 `bash build_binary.sh`）；
2. 看体积：`du -sh dist/cdp-manager`（本机 33MB）；
3. 启动：`RUNTIME_BACKEND=local PORT=8124 DATA_DIR=./data ./dist/cdp-manager/cdp-manager[.exe]`；
4. 任务管理器/`Get-Process` 看 WorkingSet（本机约 60MB、8 线程）；
5. 访问 `/`、`/sniff`、`/api/sniff/status`、`/api/sniff/rows`、`/api/health` 均 200；日志无 "Docker 客户端初始化失败" 警告（local 模式已跳过）；
6. 默认后端（docker）启动一次确认仍能正常起服务（本机 200，Docker 不可用时按原逻辑降级）。

## 四、后续可选优化（未做，供评估）
- 改用 Starlette 裸 ASGI（不依赖 FastAPI/pydantic）：可再去掉 `pydantic_core` 约 5.5MB 磁盘，但路由/校验/文档需重写，迁移成本高。
- Linux 侧同样跑一遍 `strip` 后的体积实测（本机为 Windows，未测 Linux 数值）。
- 容器镜像层面：Dockerfile.manager 若改用 `python:3.13-slim` + `--no-cache-dir` 已具备；如需再压可评估 distroless。
