# cdp-browser-manager

多 Chromium 实例管理器，每个实例独立 CDP 远程调试端口，可选 **VNC** 或 **CDP 抓屏** 查看画面。
适合配合任何基于 CDP 协议的自动化脚本或客户端使用。

> ⚠️ **免责声明**：本项目**仅限合法授权的自动化测试、开发调试与内网运维**。严禁用于未经授权的访问、爬取、绕过风控、批量注册、刷量或任何违法违规活动。下载、部署或使用本项目即表示你已阅读并同意文末 [免责声明](#免责声明)，并自行承担全部责任。

## 文档导航

| 类型 | 入口 | 内容 |
|---|---|---|
| 部署教程 | 本文件「部署（推荐 Docker Compose）」「二进制部署（无 Docker / 无外网服务器）」「多主机统一操控」 | Docker Compose / 免 Docker 二进制 / 内核离线导入 / 多机互联 |
| 功能手册 | [功能说明.md](功能说明.md) | 全部已上线功能、入口、开关、自检命令 |
| 排错手册 | 本文件「故障排查」与「分层自查」 | 50+ 症状—原因—处理条目，按层定位 CDP 连不上等问题 |
| 开发文档 | [统一CDP调试工具-开发需求规格.md](统一CDP调试工具-开发需求规格.md)、本文件「本地构建」「修改后自检」 | 模块契约、core 注册规范、CI 与测试套件 |
| 更新日志 | `CHANGELOG-*.md`（主题与深色图标 / 全局抓包 / 抓包增强三则 / 安全复查 / 工具与CDP端点复查 / 持续迭代 / 体积与内存极简 / 第二轮枚举退避与隐私加固 / 第三轮HAR导出与帧合批 / 第四轮HAR内联响应体 / 第五轮后台轮询与筛选体验 / 第六轮会话取证包与失败分级保留 / 第七轮统一交互反馈与主题快捷切换 / 第八轮稳定性与资源治理 / 第九轮抓包与DevTools增强 / 第十轮自动化与脚本 / 第十一轮多主机与权限 / 第十二轮安全与合规） | 逐轮变更、风险与验证结果 |
| 迭代路线图 | [ITERATION-第一轮复盘与路线图.md](ITERATION-第一轮复盘与路线图.md) | 隐藏问题复盘、界面方案、竞品调研、安全审计、P0/P1/P2 roadmap |

## 架构

采用**三份镜像独立构建**的设计，manager 与两种 browser 内核各自发布，改哪份只重新构建哪份：

| 镜像 | 大小 | 内容 | 更新频率 |
|---|---|---|---|
| `ghcr.io/forallcodesouls/cdp-browser-manager:latest` | 约 40 MB | FastAPI 管理面板，通过 Docker API 调度 browser 容器 | 代码改动时 |
| `ghcr.io/forallcodesouls/cdp-browser-full:latest` | 约 480 MB | 精简后的完整 `chrome` + Xvfb + x11vnc + noVNC + 中文字体 | 完整内核升级时 |
| `ghcr.io/forallcodesouls/cdp-browser-headless:latest` | 约 200 MB | 精简后的 `chrome-headless-shell` + 中文字体，无 VNC 栈 | 无头内核升级时 |

浏览器使用 **Chrome for Testing**：Google 官方为自动化测试发布的版本，无自动更新、版本可复现、不含推广内容。镜像各只装一份二进制，新建实例时选择启动方式，manager 按 `browser_mode` 决定用哪份镜像与启动参数：

| 启动方式 | 镜像 / 二进制 | 画面方式 | 说明 |
|---|---|---|---|
| 完整内核（full，默认） | `cdp-browser-full` / `chrome` | VNC + CDP 抓屏 | 有地址栏/标签栏，可看完整浏览器界面 |
| 老无头（headless） | `cdp-browser-headless` / `chrome-headless-shell` | 仅 CDP 抓屏 | 更省资源，无浏览器界面；身份由 manager 自动伪装 |
| 新无头（headless-new） | `cdp-browser-full` / `chrome --headless=new` | 仅 CDP 抓屏 | 复用完整 Chrome 的新无头模式，无浏览器界面；不额外新增镜像 |

> **关于浏览器身份**：实测 Chrome for Testing 158 的两种无头方式（`chrome-headless-shell` 与完整 Chrome 的 `--headless=new`）都会在 User-Agent 和 `Sec-CH-UA` Client Hints 里报 `HeadlessChrome`。两种无头实例启动后，manager 都会挂一条浏览器级 CDP 守护，自动给所有页面（含之后新建的标签）覆盖 UA 与 Client Hints，伪装成与有头实例一致的 `Chrome/主版本.0.0.0`；三种方式统一加启动参数让 `navigator.webdriver` 为 `false`。守护不改页面 DOM、不注入页面脚本。注意：`--remote-debugging-port` 是本项目工作的基础，无法隐藏，但普通网页 JS 读不到启动命令行。

三种方式的 CDP 端口都是容器内 9222，外部客户端的连接方式完全一致。版本号分别在 `Dockerfile.browser` 和 `Dockerfile.browser-headless` 顶部的 `CHROME_VERSION` 中锁定：需要单独升级某个内核就只改对应文件；想保持一致就两处一起改。CI 会分别构建推送，互不影响。

### 启动器：chrome 直接启动 / pydoll 启动（可选）

三种内核各有两种「谁来把浏览器拉起来」的方式，新建弹窗里可选、逐实例生效：

| 启动器 | 说明 |
|---|---|
| `chrome`（默认） | `start.sh` 直接启动 chrome 二进制，与之前版本的行为完全一致 |
| `pydoll` | 容器内用 [pydoll](https://pydoll.tech/docs/zh/) 这个 Python CDP 库启动**同一个** chrome 二进制 |

两种启动器的 CDP 端口、启动参数、协议完全一致，外部程序的连接方式一点不变——换的只是「谁启动进程」。`pydoll` 的差别集中在启动阶段：它不加 `--enable-automation`，就绪探测只发浏览器级 `Browser.getVersion`，不会为了探活而启用 `Runtime` 域。代价是两份 browser 镜像要多装一套 Python 运行时（各增加约 40–60 MB），所以做成可选开关，默认仍是 `chrome`；没有这个选项需求的部署可以完全不管它。

- 接口参数：`browser_launcher`，取值 `chrome` / `pydoll`，不传即 `chrome`；容器 label `cdp.browser.launcher` 记录选择，manager 重启后按它还原，实例徽章上会多一个 `pydoll` 标记。

#### 启动层伪装（新建弹窗复选框，`chrome` / `pydoll` 两种启动器都生效）

官方 [stealth 文档](https://pydoll.tech/docs/zh/stealth/) 把伪装分三层，本项目只落地**启动参数层**，原因说清楚免得误解：

| 层 | 内容 | 本项目 |
|---|---|---|
| 架构层 | 真实 Chrome、`navigator.webdriver` 天然 `false`、不加 `--enable-automation`、启动期不启 `Runtime` 域 | 两种启动器都是真实 Chrome，天然成立；`pydoll` 额外不启 `Runtime` 域，无需开关 |
| 启动参数层 | 命令行参数 + `Preferences` | **勾选复选框后开启**，两种启动器各自的落地方式见下 |
| 身份层 / 行为层 | `apply_fingerprint()` 逐页面注入 UA/WebGL/Canvas、`humanize` 拟人点击、过 Cloudflare | **用不了**：那两项都要求 pydoll 一直持有页面连接，而本项目启动成功后必须 `close()` 把页面端点让给 manager / 外部客户端。身份伪装由 manager 的 CDP 守护（`app/stealth.py`）逐页面覆盖，两者互补不冲突 |

勾选后实际做三件事（都可在启动日志与 `chrome://version` / `chrome://prefs-internals` 里核对）：

1. **WebRTC 防泄漏**：`--force-webrtc-ip-handling-policy=disable_non_proxied_udp`，ICE 候选只能走代理，站点无法用 STUN 反查宿主真实 IP。
2. **隐私偏好**：`enable_do_not_track=true`（发 `DNT: 1`）+ `webrtc.ip_handling_policy` 落进 `Default/Preferences`。
3. **语言一致化**：`intl.accept_languages=zh-CN,zh`，`navigator.language` / `navigator.languages` 与中文身份对齐（容器里 Chrome 默认是 `en-US`）。可用环境变量 `BROWSER_STEALTH_LANGUAGES` 换（初版用的 `PYDOLL_STEALTH_LANGUAGES` 保留为兼容别名，两者都设时前者优先）。

两种启动器的落地方式不同，效果一致：

| 启动器 | 命令行参数 | `Default/Preferences` |
|---|---|---|
| `chrome`（默认） | `start.sh` 在 `CHROME_ARGS` 里追加 WebRTC 那条 | 拉起 Chrome **之前**调 `chrome_stealth.py` 写入 |
| `pydoll` | `pydoll_start.py` 设 `options.webrtc_leak_protection`，由 pydoll 转成同一条参数 | pydoll 自己的 `options.browser_preferences` 写 |

- 接口参数：`browser_stealth`（布尔，不传即关），容器 label `cdp.browser.stealth` 记 `1`/`0`，manager 重启后按 label 还原；开启的实例徽章会多一个「伪装」标记。**与启动器无关**，两种启动器都可开——不存在「界面显示已伪装、实际什么都没做」的静默降级。
- 勾选状态记在浏览器 `localStorage`（`cdpManagerLauncherStealth`），下次打开新建弹窗沿用上次选择。复选框与启动器解耦：切启动器既不禁用也不清空勾选，从模板应用时以模板值为准。
- **时区一致化已实现**：新建弹窗可选 IANA 时区（如 `Asia/Shanghai`），启动层向浏览器进程注入 `TZ` 环境变量，页面 JS `Date` / `Intl` 随之生效。镜像已显式安装 `tzdata`，`start.sh` 会校验 `/usr/share/zoneinfo/$TZ` 存在才 `export TZ`，缺失则告警并回落 UTC（不会静默假装改了）。详情与环境变量表见下文「功能」与「可配置环境变量」。
- 偏好的写入边界（坑，两条路径处理方式不同）：
  - `pydoll`：落盘是 `preferences.update(...)`，**顶层浅合并**——我们给的每个顶层 key 会整块替换既有值。所以它的 `browser_preferences` 只写 `intl` / `webrtc` / `enable_do_not_track` 这种叶子型键，**绝不写 `profile`**（否则持久目录里的密码管理、内容设置会整块丢失）。副作用只有 `intl` 块里的兄弟键（如 `charset_default`）被冲掉，Chrome 会自己补默认值。
  - `chrome` 直接启动：`chrome_stealth.py` 用**深合并**只覆盖点名的叶子，`profile` 块、`intl.charset_default`、`webrtc.multiple_routes_enabled` 等兄弟键全部保留。写盘走「临时文件 + `os.replace`」，避免 Chrome 读到半个文件；原文件不是合法 JSON 时先备份成 `Preferences.bad` 再重建，不静默丢数据。
- 排障：`pydoll` 路径会打 `pydoll stealth: on -> disable_non_proxied_udp, prefs=enable_do_not_track,webrtc, intl.accept_languages=zh-CN,zh`；`chrome` 路径打 `browser stealth: webrtc=disable_non_proxied_udp` 与 `chrome stealth: on -> enable_do_not_track, webrtc.ip_handling_policy, intl.accept_languages`。`start.sh` 的自检行也带 `stealth=0/1`。

- 兜底：镜像里没有 `python3`、或没装 `pydoll-python` 时，`start.sh` 打一条 `WARN` 后回退为直接启动（`pydoll` 路径）；`chrome` 路径若没有 `python3` / 缺少 `chrome_stealth.py`，则打 `WARN` 说明「伪装偏好未写入（WebRTC 参数仍生效）」。实例都不会因为这个可选开关起不来。
- 排障：pydoll 会把 chrome 的 stdout 丢到 `/dev/null`、stderr 收进自己的 debug 日志，默认看不到。要看原始输出就给容器加环境变量 `PYDOLL_VERBOSE=1`（`docker run -e PYDOLL_VERBOSE=1 ...`），或把该实例改回 `chrome` 启动器。
- 版本：Dockerfile 里的 `PYDOLL_VERSION` 与 CI（`.github/workflows/docker-build.yml`）用的 `pydoll-python` 严格一致，升级时两处一起改。
- IPv6 兼容：pydoll 内部用 `localhost` 连 CDP，而调试端口只绑 IPv4；在 `localhost` 优先解析到 `::1` 的系统上会握手失败。启动器装了 `force_localhost_ipv4()` 兼容层，只对 `localhost` 过滤 IPv6（Linux 容器里 `localhost` 本就走 IPv4，行为不变）。
- 验证：
  - 启动器契约（`test_browser_launcher.py`，含兼容层、伪装开关、`chrome_stealth.py` 深合并/坏文件备份/幂等单测）已纳入 CI。
  - 伪装开关的真库验证（`test_pydoll_stealth.py`，已纳入 CI）：拿真的 `ChromiumOptions` 走一遍，证明「设了就真的变成那条命令行参数 / 真的写进 `Preferences`」，并钉死「不会把持久目录的 `profile` 块整块抹掉」这条边界。CI 里单独装 `pydoll-python==3.0.1`，装不上则自动 skip，不让 PyPI 抖动变假红。
  - 伪装的前后对照 e2e（`probe_stealth_e2e.py`）覆盖**两条启动路径**，各自「开 / 关」两次真启动后比对真实进程命令行、`navigator.language`、`navigator.doNotTrack`：
    - 路径 A（`pydoll`）：唯一差别是有没有 `PYDOLL_STEALTH=1`。
    - 路径 B（`chrome` 直接启动）：真求值 `start.sh` 里的 `CHROME_ARGS` + 伪装参数块，再调真实 `chrome_stealth.py` 写偏好，再直接拉起 Chrome——即走生产同一套脚本，而不是照着抄一遍参数。
    - 本机实测 10 项 `[OK]`：命令行只在开启组出现 `--force-webrtc-ip-handling-policy=disable_non_proxied_udp`，`doNotTrack` 由 `None` 变 `1`，关闭组完全不变。语言这条在中文 Windows 上前后相同（系统语言本就是 zh-CN），脚本只打 `[INFO]` 不判失败；容器里默认 `en-US` 才是天然对照组。
    ```bash
    DOWNSTREAM_TEST_PY=./.venv_pydollcheck/Scripts/python.exe \
    DOWNSTREAM_TEST_CHROME=./_slim_probe/chrome-win64/chrome.exe \
    python probe_stealth_e2e.py
    ```
  - 下游兼容性 e2e（`test_pydoll_downstream.py`）真机验证「pydoll 启动的浏览器能否配合身份伪装 / DevTools / 低暴露抓包」，需装了 pydoll 的 Python 与可执行 Chrome，缺依赖自动跳过。本机可这样跑：
    ```bash
    DOWNSTREAM_TEST_PY=./.venv_pydollcheck/Scripts/python.exe \
    DOWNSTREAM_TEST_CHROME=./_slim_probe/chrome-win64/chrome.exe \
    python test_pydoll_downstream.py
    ```
    加 `DOWNSTREAM_TEST_ARGS_FILE=<含 --headless=new 的参数清单>` 可复现生产完整参数集与 headless-new 内核。
  - 无头身份覆盖（`probe_headless_stealth.py`）：CI 只在 full 模式验「身份天然干净」，headless 内核的原生 UA 是 `HeadlessChrome`，其「可被 StealthGuard 盖掉」此前无人验证。本脚本在 headless-new 下对同一页面做前后对照（`HeadlessChrome` → `Chrome`），实测通过，补上这块缺口。

> **为什么容器里多了一层 socat 转发**：Chrome 136+ 起把 DevTools 强制绑在 `127.0.0.1`，`--remote-debugging-address=0.0.0.0` 在 148+ 已被完全忽略。若让 Chrome 直接监听 9222，manager 从容器外网桥 IP 访问会超时（表现为「CDP 未响应 / 画面无法连接 / targets 502」）。因此 `start.sh` 让 Chrome 只监听容器内 9223，再由 socat 把 `0.0.0.0:9222` 透明转发到 `127.0.0.1:9223`，对 manager 和外部客户端仍是 9222，完全无感。两份 browser 镜像都内置了 socat。

> **为什么浏览器容器要和 manager 同网**：`docker compose` 会为项目自动创建专属 bridge 网络，而 manager 通过 Docker API 创建的浏览器容器默认落在 `bridge`。两个不同 bridge 网络被 Docker 的隔离规则阻断，manager 按容器 IP 访问 CDP 会**超时**（不是拒绝连接），同样表现为 targets 502 / 抓屏不可用。现在创建实例时会把浏览器容器加入 manager 所在网络；manager 启动后还会自动把**历史遗留实例**补进该网络（每 30 秒检查一次，幂等），因此只需更新 manager 一次，旧实例也会自愈，不必删了重建。诊断接口 `/api/instance/{sid}/diag` 会返回 `manager_network` 与 `container_networks` 便于核对。

启动参数已加入去 Google 化开关（`--disable-background-networking`、`--disable-component-update`、`--disable-sync`、`--metrics-recording-only` 等），关闭后台联网与组件更新；官方 for Testing 包本身不含第三方渠道的广告内容。

> **浏览器顶部提示条已消除**：`--no-sandbox` 会触发 Chrome 76+ 的 "unsupported command-line flag" 安全警告（老参数 `--disable-infobars` 已失效），镜像内置管理策略 `CommandLineFlagSecurityWarningsEnabled: false` 关闭它；Chrome for Testing 的 "only for automated testing" 提示条则由 `--test-type=gpu` 跳过。完整内核 VNC 画面里不会再有这两条占用画面高度的横条。

### 镜像精简说明

Chrome 官方 zip 本身约 198 MB，但解压后是 412 MB，再加系统库和中文字体才堆到几百 MB。两份镜像做了以下精简（实测不影响 CDP、抓屏和 WebGL）：

| 精简项 | 节省 | 说明 |
|---|---|---|
| Noto CJK → 文泉驿微米黑 | 约 86 MB | 简体中文显示正常；繁体/日韩字形覆盖较弱 |
| `locales/` 220 个语言包 → 只留中英 | 约 46 MB | 仅影响 Chrome 界面语言，网页内容不受影响 |
| 删除 WidevineCdm（完整版） | 约 21 MB | DRM 视频播放组件，自动化用不到 |
| 清理 apt 文档 / 构建期工具 | 约 12 MB | 同一构建层内清除，分层删不会减小镜像 |

**两个绝对不能删的东西**（曾因误删导致容器反复重启，已修复）：

- `chrome_crashpad_handler`：Linux Chrome 启动时会 `exec` 它，文件缺失直接 FATAL 崩溃。
- 动态库 `libxkbcommon.so.0` / `libudev.so.1` / `libatspi.so.0`：它们在包里是传递依赖，若不在 Dockerfile 里**显式安装**，`apt autoremove` 会把它们当孤儿删掉，浏览器随即起不来。现在已显式列出，标记为 manual 不会被清理。

**刻意保留**：`libvk_swiftshader.so` / `libEGL.so` / `libGLESv2.so`。虽然启动参数有 `--disable-gpu`，实测删除后 WebGL 会变成 `NO_WEBGL`；它们合计仅 4 MB，不值得为省这点空间丢功能。

> **平台支持**：
> - **Docker 镜像方式仅 amd64 / x86_64**：浏览器镜像构建时硬编码下载 Chrome for Testing 的 `linux64` 二进制（`Dockerfile.browser` / `Dockerfile.browser-headless`），因此 **full / headless 两份 browser 镜像只支持 x86_64**。基础镜像 `debian:bookworm-slim` 的 digest 是多架构 index，但那只覆盖基础层，不代表浏览器镜像支持 ARM。在 arm64 主机（树莓派、ARM 云主机、Apple Silicon 虚拟机）上用 Docker 方式时：manager 镜像是纯 Python 可以正常构建运行，但两份 browser 镜像会装进 x86_64 的 Chrome 而无法执行，容器起不来；要么用 QEMU（`docker run --platform linux/amd64` / buildx 模拟，性能下降），要么改用下面的二进制方式。
> - **二进制方式跟随本机架构**：`browser_fetch.py` 会按运行平台下载对应内核（`linux64` / `win64` / `mac-arm64` / `mac-x64`），其中 **Chrome for Testing 提供 `linux64` 与 `mac-arm64`**，但**目前没有官方 Linux arm64 包**——Linux ARM 主机用二进制本地模式时同样需要先准备可执行的 Chrome（可自行编译或用发行版 Chromium，并放到 `LOCAL_BROWSER_DIR` 约定目录）。macOS Apple Silicon 可用 `mac-arm64` 内核。`--platform` 可在联网 x86 机上交叉下载再拷贝到目标机；架构不匹配时由 `start.sh` / 本地后端的 `ldd` / 可执行性检查拦截并给出明确错误，不会静默起不来。

manager 启动后挂载宿主机 Docker socket，按需创建/销毁 browser 容器。完整内核容器内部固定使用 9222（CDP）、5900（VNC）、6080（noVNC），无头内核只使用 9222，再通过端口映射分配宿主机独立端口。`start.sh` 由两份镜像共用，改动它会同时重建两份 browser 镜像；只升级 manager 时大镜像层命中缓存，几乎零下载。

### 可配置环境变量

manager 支持以下环境变量（Compose 中已给出常用项）：

| 变量 | 默认值 | 说明 |
|---|---|---|
| `BROWSER_IMAGE_FULL` / `BROWSER_IMAGE_HEADLESS` | 官方 GHCR 镜像 | 指定两份 browser 镜像；旧 `BROWSER_IMAGE` 仍作为 full 镜像兼容 |
| `RUNTIME_BACKEND` | `docker` | 运行时后端：`docker`（默认，容器方式）或 `local`（本地进程方式，无 Docker，见「二进制部署」）。非 docker/local 的值回落 docker |
| `LOCAL_BROWSER_DIR` | `<DATA_DIR>/browsers` | 本地进程模式的浏览器内核根目录（与 `browser_fetch.py --out` 一致） |
| `LOCAL_CHROME_VERSION` | 空 | 本地模式选内核版本；留空取该内核类型下最新版本目录 |
| `LOCAL_LOOPBACK_BASE` / `LOCAL_LOOPBACK_START` | `127.0.0` / `2` | 本地模式分配实例的回环 IP 段与起始号（`127.0.0.2` 起）；目标机若不支持该段需改并预配路由 |
| `WS_DRIVER` | `websockets-sansio` | 二进制入口的 WS 实现；旧 uvicorn/websockets 环境设 `auto` 回退默认 |
| `SNIFF_DISABLED` | 空 | 设为 `1` / `true` 关闭全局抓包（不启动常驻订阅、不注册 `/sniff` 与 `/api/sniff/*`），降低常驻 CDP 连接开销 |
| `SNIFF_RING_MAX` | `1000` | 全局抓包环形缓冲条数上限（50–20000）。内存极简默认 1000（原 3000），需要更长历史可调大 |
| `SNIFF_PENDING_MAX` | `2000` | 在途 requestId 追踪表上限（100–20000） |
| `SNIFF_BODY_CACHE_MAX` / `SNIFF_BODY_CACHE_BYTES` | `100` / `8388608`（8MB） | 详情响应体缓存的条数上限与**总字节预算**（256KB–512MB，同时生效，超出按 LRU 淘汰；单条超预算不缓存） |
| `SNIFF_BODY_MAX_CHARS` | `131072`（128K 字符） | 单条请求/响应详情展示上限，超出截断并附截断标记 |
| `SNIFF_ENUM_WORKERS` | `8` | 全局抓包并发枚举 `/json/list` 的线程数（1–8）。instances 失联时并发避免串行阻塞 |
| `SNIFF_ENUM_TIMEOUT` | `2.0` | 枚举专用 CDP HTTP 超时（秒，0.5–10），失联实例不再占用默认 5 秒，缩短整轮协调耗时 |
| `SNIFF_ENUM_BACKOFF_FAILS` / `SNIFF_ENUM_BACKOFF_BASE` / `SNIFF_ENUM_BACKOFF_MAX` | `3` / `2` / `30` | 同一实例连续枚举失败达阈值后进入指数退避（2s → 4s → … 上限 30s，期间保留其现有订阅）；成功一次即清零 |
| `SNIFF_HAR_MAX_ENTRIES` | `2000` | `GET /api/sniff/har` 单次最多导出的条目数（超出截断并在 `log._truncated` 标注）；默认大于环形缓冲 1000 条 |
| `SNIFF_HAR_BODY_MAX_CHARS` | `262144`（256K 字符） | `GET /api/sniff/har?bodies=1` 单条响应体/请求体内联上限（1KB–4MB），超出截断并在 `content._truncated` 标注 |
| `SNIFF_HAR_BODY_BYTES` | `16777216`（16MB） | 单次 HAR 导出内联请求体+响应体的**总字符预算**（256KB–128MB），耗尽后剩余条目记 `_body: "budget"` |
| `SNIFF_HAR_BODY_MAX_ENTRIES` | `300` | 单次导出最多向 CDP 请求响应体的条目数（1–5000），超出记 `_body: "limit"` |
| `SNIFF_HAR_BODY_TIME` | `10.0` | 内联响应体的总耗时预算（秒，1–120），超时后剩余条目记 `_body: "timeout"`，避免导出请求长时间挂起 |
| `FORENSICS_DISABLED` | 未设置 | 设为 `1` 关闭会话取证包（定时任务失败自动取证与手动采集均禁用） |
| `FORENSICS_MAX_PACKS` / `FORENSICS_MAX_BYTES` | `20` / `16MB` | 取证包最多保留个数与总磁盘字节上限，超出按最旧优先淘汰 |
| `FORENSICS_MAX_RECORDS` / `FORENSICS_WINDOW_SEC` | `300` / `60` | 单包最多抓包记录数与默认回溯窗口（秒，5–3600） |
| `FORENSICS_RETENTION_DAYS` | `7` | 取证包保留天数，过期自动清理 |
| `FORENSICS_SAMPLE_RATE` | `0` | 定时任务成功时的采样率（0–1，默认 0 即仅失败全量保留） |
| `FORENSICS_BODY_MAX_ENTRIES` / `FORENSICS_BODY_MAX_CHARS` / `FORENSICS_BODY_BUDGET` | `20` / `32K` / `2MB` | 手动采集勾选含体时的取体条数、单条字符与总字符预算 |
| `FORENSICS_CDP_CALL_MAX` | `300` | 进程内 CDP 调用元信息环形缓冲上限（仅方法/耗时/成败，不含参数） |
| `AUTO_PULL_IMAGES` | `1` | 开启定时自动更新；设 `0` 关闭（local 模式自动跳过镜像拉取） |
| `AUTO_UPDATE_INTERVAL_HOURS` | `6` | 定时自动更新的检查间隔（小时，最小 1）：默认每 6 小时检查一次，仅当无运行实例时拉取 |
| `PUBLIC_HOST` | 空 | 反向代理时填对外地址，如 `https://cdp.example.com`；留空按请求 Host 生成链接 |
| `API_KEY` | 空 | 可选。设置后本机所有管理 API 与经 manager 代理的 CDP / WS 都需带同一密钥；留空则完全不启用鉴权，行为与单主机部署一致。**注意它只保护 manager 代理路由，不保护宿主机直连的浏览器端口**（9222 / 5900 / 6080，见 `BROWSER_PORTS_BIND`） |
| `BROWSER_PORTS_BIND` | `127.0.0.1` | 浏览器直连端口（CDP 9222 / VNC 5900 / noVNC 6080）在宿主机上的绑定地址。默认只绑回环；manager 容器经容器网络访问浏览器，不走该映射，故不影响面板代理链路。只有确实需要从外部直连 VNC/CDP 时才设 `0.0.0.0`，并须自行做网络层隔离 |
| `REMOTE_HOSTS` | 空 | 可选。多主机聚合配置（JSON 数组或简易格式），详见「多主机统一操控」；也可免配置、直接在面板「远程」里互连 |
| `DATA_DIR` | `app/data` | 面板添加的远程主机与本机接入令牌的持久化目录；Docker 部署挂载到 `/app/data` |
| `MANAGER_ID` | `default` | 多个 manager 共用一台宿主机时，隔离容器标签与持久卷 |
| `BROWSER_SHM_SIZE` | `512m` | 每个 browser 容器的 `/dev/shm`；启动参数已带 `--disable-dev-shm-usage` |
| `CAST_MAX_WIDTH` / `CAST_MAX_HEIGHT` | `1920` / `1080` | 抓屏「高清」档的帧上限（默认与 start.sh 的 1920×1080 窗口一致），避免高分屏帧拖慢 WS 转发 |
| `CAST_KEEPALIVE_SEC` | `1.5` | 旧版兜底抓帧间隔（秒），仅当客户端未传 `snap` 参数时生效；新版面板始终传档位（默认 0.5 秒），此变量一般无需配置 |
| `LOG_LEVEL` | `INFO` | manager 日志级别；`DEBUG` 可看到被防御性 except 忽略的异常（按位置记入 `SWALLOWED_ERRORS` 计数器，控制流不变） |
| `REMOTE_MAX_BODY_BYTES` | `67108864`（64MB） | manager 代理远端响应的单次读取上限，超限返回 413；DevTools 事件缓存回源超限按「回源失败」回退已有缓存 |
| `MAX_REQUEST_BODY_BYTES` | 同 `REMOTE_MAX_BODY_BYTES`（64MB） | **入站**请求体上限（所有 JSON / 上传接口）。uvicorn 本身不限 body，超大 `Content-Length` 的 POST 能把 manager 读爆；本上限先按 `Content-Length` 预检、无该头时按分片累计，超限返回 413 |
| `PROFILE_MAX_BYTES` | `536870912`（512MB） | 持久目录导出/导入的 tar 体积上限。profile 含 Chrome 缓存通常远超 64MB，故单独放宽，避免目录迁移对大目录静默失败 |

> 上述三个字节上限都支持人类可读后缀：`64MB`/`64mib`/`64kb`/`2GB` 等（大小写不敏感，1024 进制）。留空、非数字、`0`、负数一律回落到默认值，不会让进程在启动时崩溃——写错配置最坏是上限回到默认值，而不是面板起不来。
| `REMOTE_HOSTS_DENY_PRIVATE` | `0` | 设 `1` 时远端 base 校验**额外**拒绝私网地址；环回 / 链路本地 / `.internal` 主机名始终默认拒绝 |
| `REMOTE_HOSTS_ALLOW_LOOPBACK` | `0` | 设 `1` 时允许环回 base（本机联调、嵌套 manager 用） |
| `WS_MAX_CONNECTIONS` | `64` | 画面 / 远程 / DevTools / noVNC / 监控 / `/ws/state` 全局共享连接上限（最小 1，R3-03 起 `/ws/state` 也纳入）；超限以 close 1013 关闭，异常退出自动归还名额 |
| `STATE_WS_SEND_TIMEOUT` | `2` | `/ws/state` 单客户端广播发送超时（秒）；慢连接被移除，不阻塞其它面板与写接口 |
| `UI_TICKET_MAX` | `200` | 未过期一次性票据上限（防御性兜底） |
| `RATE_LIMIT_ENABLED` | `1` | 全局令牌桶限流总开关，设 `0` 关闭；默认阈值宽松，远高于常规操作频率 |
| `RATE_LIMIT_DEFAULT` | `600` | 通用接口每来源每分钟请求上限（次/分钟），超限返回 429 + `Retry-After` |
| `RATE_LIMIT_TICKET` | `300` | 换票接口上限（次/分钟，防暴力枚举） |
| `RATE_LIMIT_BATCH` | `300` | 批量执行接口上限（次/分钟，防长耗时占用） |
| `AUTH_FAIL_FLUSH_EVERY` | `50` | 401/403 鉴权失败审计聚合阈值：每累计 N 次才落盘一条汇总，避免失败风暴把审计日志打爆 |
| `SCHEDULE_MAX_WORKERS` | `8` | 定时任务有界并发上限，同一任务防重叠，超限排队而非无限起线程 |
| `SCHEDULE_CMD_TIMEOUT` | `30` | 单条定时命令执行超时（秒），超时即终止 |
| `BATCH_EXEC_TIMEOUT` | `60` | `/api/batch/exec` 整体时间预算（秒），客户端断开即取消 |
| `MANAGER_PORT_LOCK` | 空 | 非 uvicorn CLI 启动方式下设 `1` 强制启用端口预占锁（测试 / 自定义入口用） |
| `PORT` | `8000` | 端口锁文件名使用的端口号；实际监听端口以 uvicorn `--port` 优先 |
| `TEMP_PROFILE_TTL` | `3600` | profile 导出 / 导入临时容器的残留清理 TTL（秒），仅清理本 manager 的超时残留 |
| 抓屏档位细项 | 见左列说明 | 均可环境变量覆盖、默认值即原行为：`CAST_LOW_QUALITY=45`、`CAST_LOW_MAX_WIDTH=960`、`CAST_LOW_MAX_HEIGHT=540`、`CAST_MEDIUM_QUALITY=65`、`CAST_MEDIUM_MAX_WIDTH=1280`、`CAST_MEDIUM_MAX_HEIGHT=720`、`CAST_HIGH_QUALITY=80`（高清宽高仍用 `CAST_MAX_WIDTH/HEIGHT`）、`CAST_MONITOR_QUALITY=30`、`CAST_MONITOR_MAX_WIDTH=640`、`CAST_MONITOR_MAX_HEIGHT=360`、`CAST_MONITOR_MIN_INTERVAL=1.0`、`SNAP_FAST_SEC=0.2`、`SNAP_NORMAL_SEC=0.5`、`SNAP_ECO_SEC=1.0`、`AUTO_UPDATE_START_DELAY=5`、`DT_PERSIST_META_BUDGET=256` |

**环境变量作用域索引**（上面的表只列 manager 侧；下面这些不在 manager 的 `environment` 里设，配错位置会「改了没效果」）：

| 变量 | 默认值 | 生效位置 / 配置方法 | 是否需重建实例 |
|---|---|---|---|
| `BROWSER_MODE` | `full` | browser 容器，创建实例时由 API 传入 | 是（创建时决定） |
| `BROWSER_LAUNCHER` | `chrome` | browser 容器，新建弹窗的启动器下拉 | 是 |
| `BROWSER_STEALTH` | `0` | browser 容器，新建弹窗的伪装复选框 | 是 |
| `BROWSER_STEALTH_LANGUAGES` | `zh-CN,zh` | browser 容器，伪装语言偏好（`PYDOLL_STEALTH_LANGUAGES` 为兼容别名） | 是 |
| `TZ` | 空（容器默认 UTC） | browser 容器，新建弹窗的时区下拉（IANA 名，如 `Asia/Shanghai`）；`start.sh` 校验 `/usr/share/zoneinfo/$TZ` 存在才 `export TZ`，否则告警并回落 UTC；镜像内置 `tzdata` | 是 |
| `PROFILE_DIR` | 空 | browser 容器，持久目录挂载点，由实例配置决定 | 是 |
| `PYDOLL_VERBOSE` | 空 | browser 容器，设 `1` 才看得到 pydoll 转发的 Chrome 原始输出 | 是 |
| `SCHEDULE_SELF_BASE_URL` | `http://127.0.0.1:8000` | manager 进程（Compose environment），定时任务 stop 动作自调用地址 | 否 |
| `SCHEDULE_MAX_WORKERS` / `SCHEDULE_CMD_TIMEOUT` | `8` / `30` | manager 进程 | 否 |
| `ROLLBACK_KEEP` | `5` | `upgrade.sh` 进程，只在执行升级命令时生效 | 否 |
| `DATA_DIR` | `app/data` | manager 进程 + Compose volume 挂载 | 否（但影响所有持久化数据） |
| `API_KEY` | 空 | manager 进程 + 面板首次输入 | 否 |

`GET /api/health` 是存活探针：检查面板服务、Docker 守护进程与 `DATA_DIR` 可写性；坏 JSON 文件会以 `warnings` 字段返回但不阻断启动。镜像内 `HEALTHCHECK` 和 Compose 健康检查都使用它。

## 功能
- 一键新建浏览器实例，可选完整内核 / 老无头 / 新无头三种方式，自动分配独立 CDP 端口（仅完整内核另分配 VNC、noVNC）
- **画面模式（可切换，记住上次选择）**：
  - **完整内核（默认 VNC 整窗，可切抓屏）**：完整内核默认走 VNC，显示**原生浏览器整窗**（标签栏 + 地址栏 + 网页），与直接看浏览器一致；也可在详情栏切到「抓屏」（CDP screencast，仅网页视口、抓不到浏览器标签栏/地址栏）。两种模式的选择会记住，下次打开沿用上次模式。画面上方的**导航条同样可用**——双行布局：第一行是固定宽度的标签（每个右侧带 × 可单独关闭，标签多了横向滚动），第二行是后退/前进/地址栏（回车跳转）/刷新/恢复上次关闭标签。底层用同一实例的 CDP 接口读写标签页，切换标签时自动激活目标标签使 VNC 画面跟随，无需再退回 VNC 窗口手动点地址栏。
  - **无头内核 = CDP 抓屏**：无头实例没有 X11 / VNC 服务，只能用 CDP screencast（仅网页视口，抓不到标签栏/地址栏——客观限制）。画面与自动化共用同一 CDP 端口；导航条同 VNC 模式，支持标签切换/单独关闭、地址栏（回车跳转）、前进/后退、刷新、恢复上次关闭标签、鼠标键盘交互。画面按原比例居中，两侧留白用面板色（不变形、不裁切）。刷新按钮真实下发 `Page.reload`，失败会明确提示而非假成功。
- **标签页行为**：标签按**打开顺序**排列——新标签（含页面脚本 `window.open` 弹出的）追加到最右；切换标签不改变标签顺序，关闭后其余标签相对顺序保持不变，顺序持久化到 `DATA_DIR/tab_order.json`，manager 重启后仍保持。**新标签自动切换分模式**：抓屏模式自动切到新标签（只重连管理页画面，不激活浏览器前台、不干扰脚本）；VNC 模式由导航条上的「自动切:关 / 开」快捷开关控制，**默认关闭**——脚本弹出新标签时管理页不会激活它、不抢焦点，开启后才会像正常浏览器一样切到前台。开关同时出现在设置面板，状态持久化到浏览器本地。导航条上的开关是**自适应宽度的文字按钮**（带状态圆点：灰色=关、蓝色=开、黄色=锁定期暂停），不会像图标按钮那样被挤窄。点标签右侧 × **直接关闭，不再弹确认框**；导航条上的**恢复按钮**可像浏览器 `Ctrl+Shift+T` 一样连续恢复最近关闭的多个标签（关闭栈保存在浏览器本地，最多 50 条）。抓屏滚轮走 CDP `Input.dispatchMouseEvent` + `type: mouseWheel`（与 Puppeteer / Playwright 相同的路径；旧的 `dispatchWheelEvent` 在抓屏链路里不生效），滚动、Ctrl+滚轮缩放与鼠标点击一样生效；触控板的小步长滚轮会自动放大到最小幅度，贴画面边缘也能滚。画面上的本地光标是普通箭头（CDP 抓屏画面不含远程指针，本地光标不会隐藏）。
    - **抓屏方式 Cast / Snap（全局、随时可切）**：详情栏画质按钮旁可切 Cast 或 Snap，选择保存在浏览器本地，对所有实例统一生效；旁边的 **快 / 标准 / 省** 三档间隔两种模式共用，切换后画面自动重连。
      - **Cast**（默认，最跟手）：`Page.startScreencast` 变化即推帧，**同时按所选间隔用 `Page.captureScreenshot` 定时保底抓帧**。两路互补——页面在变走 screencast（最快），静止或变化太细微 CDP 不推帧时走定时保底，最长滞后从旧版固定的 1.5 秒缩短到所选间隔（默认 0.5 秒），验证码/挑战页不会冻结。收到任意一路的实帧都会重置保底计时，不会重复抓图。
      - **Snap**：不发 `startScreencast`，纯 `Page.captureScreenshot` 按所选间隔定时抓图，帧率固定不依赖页面变化；间隔可选 **快 0.2 秒 / 标准 0.5 秒 / 省 1 秒**（约 5 / 2 / 1 帧）。适合需要稳定节奏或 screencast 推帧异常的环境。
      - 监控主面板固定走 Cast 的监控档，不受此切换影响。
    - **地址栏实时跟随**：抓屏 WS 复用 CDP 的 `Page.frameNavigated` / `Page.navigatedWithinDocument` 事件，页面一导航就把新 URL 秒级推给面板更新地址栏，网页自动化快速跳转也能跟上；VNC 模式没有抓屏 WS，靠 2.5 秒轮询更新地址栏。用户正在地址栏输入时不会被推送覆盖。
- **画质三档（省流 / 均衡 / 高清）**：在实例详情栏「VNC / 抓屏」切换旁边的快捷按钮切换，**全局统一对所有实例生效**，切换后画面自动重连。抓屏按分辨率与码率生效——省流 960×540 / 低码率、均衡 1280×720、高清保持窗口原始上限；三档都**不隔帧**，刷新速度一致，区别只在清晰度与流量（省流是缩图省带宽，不会慢半拍）；VNC 使用 noVNC 内置的 `quality` / `compression` 参数。首次打开会按浏览器报告的网络（`navigator.connection`）自动建议一档，之后以你手动保存的设置为准。网络差选省流更省流量，网络好用高清更清晰。
    - 实现上由 manager 的 `/ws/cast/{sid}/{tid}` 把容器内的 screencast 帧与定时 `captureScreenshot` 帧代理到浏览器 canvas，并转发输入事件。查询参数 `mode=cast|snap` 指定方式，`snap=fast|normal|eco` 指定定时节奏（Cast 用作保底心跳、Snap 用作主节奏）；未知值后端回落默认值，未传 `snap` 时回落 `CAST_KEEPALIVE_SEC`。不直接用 Chrome 自带的 `devtools/inspector.html`——它的 CSP 只允许 `ws://127.0.0.1`，公网访客连不上。
    - **鼠标/键盘交互与 VNC 一致**：支持左键单击/双击（按 `detail` 传 `clickCount`）、右键菜单、中键、鼠标**前进/后退侧键**、拖拽、悬停移动、滚轮滚动与 **Ctrl+滚轮缩放**。所有按下/释放/移动事件都带修饰键（Ctrl/Alt/Shift/Meta），因此 `Ctrl+C/V`、组合拖拽等都能在远程生效；滚轮会把浏览器的行/页滚动量换算成 CDP 像素单位（`deltaMode` 归一），侧键映射为 CDP 的 `back`/`forward`，中键点击与右键菜单在管理页本地被拦截，不会误触发浏览器自身的自动滚动或菜单。多键组合状态通过原生 `e.buttons` 位图透传。
    - **鼠标坐标按真实视口换算**：画质档会把画面缩小（省流 960×540 / 均衡 1280×720），后端随帧推送浏览器真实视口尺寸，前端先扣除 `object-fit: contain` 的留白、再按比例换算成 CDP 坐标，因此点击位置与 VNC 一致；拖出画面边界再松开时坐标钳制到边缘并补发释放事件，不会卡在按下态。鼠标移动事件按帧合并，WS 意外断开会自动重连，切换实例或标签时会作废旧连接避免画面串台。
- **VNC 刷新速度（全局、随时可改）**：完整内核实例详情栏里有「VNC 刷新」下拉，可选 标准 / 快速 / 极速，控制容器内 `x11vnc` 的采集节流（`-wait` 轮询间隔 / `-defer` 合并延迟）：标准 20/30ms（x11vnc 默认，约 30fps 上限）、快速 10/10ms、极速 0/0ms（画面一变就推，最跟手，连续动画时 CPU 与带宽明显上升）。**全局统一、点一下立刻对所有主机所有运行实例生效**：manager 通过 `x11vnc -R wait/defer` 热改运行中的实例，无需重建、画面不断开；档位持久化到服务端数据目录（`vnc_refresh.json`），新建实例自动沿用上次选择，manager 重启后也会重新热改到已保存档位。前端 noVNC 的 `quality` / `compression` 只影响清晰度与带宽，改不了帧率；无头实例没有 VNC，不显示该下拉。
- **监控主面板**：入口是**实例列表标题行右侧的网格图标按钮**（打开时高亮），进入后网格同屏显示所有勾选实例的实时画面；**左侧实例列表保留**，可在监控模式下继续切换预览、筛选主机、拖实例进网格。左侧每个 sid 旁有「预览」**滑动开关**，拨到开即加入监控、拨到关即移出（勾选保存在浏览器本地）。**面板开关状态同样持久化**：停在监控视图时刷新页面会自动回到监控面板，不会掉回普通视图。监控走 **CDP 抓屏的专用监控档**（640×360 / 低码率 / 约 1 帧/秒限帧），多路并发也不会卡顿，完整内核与无头实例都能看；该档位不在画质三档里，避免误选。远端实例的画面同样走 `/remote/<host>` 代理接入。除滑动开关外，实例列表项也**可以直接拖进监控网格**加入预览；网格里的卡片可拖动排序，顺序保存在浏览器本地。卡片采用独立描边 + 状态灯的网格样式，画面区与信息栏分层更清晰。
      - **预览勾选跨主机实时同步**：多台主机互相连接后，任一端拨动某实例的「预览」开关，另一端立即跟着勾选/取消同一个 sid（sid 是 uuid4，跨主机唯一）。清单持久化在服务端 `DATA_DIR/monitor_sids.json`（manager 重启不丢），用逻辑时钟 rev 做并发合并——**两端同时勾选不同 sid 时互不覆盖**（按 sid 独立版本合并，旧版整清单 last-write-wins 会丢先写的那个）。勾选变更 push 到本机 + 所有已配远端，写入方 manager 通过 `/ws/state` 广播通道（断开自动重连）毫秒级推给它自己连接的面板；5 秒 pull 保留为断线兜底。连接是单向的（本机配了远端、远端未必配本机）也能收敛一致，某台离线不影响其它主机。
- **侧栏显隐**：左侧实例列表右边缘是一条**细线 sash**（平时低调融入边框，鼠标悬停时高亮加粗并浮出**三叠波浪纹**图标，无方框无阴影；窄屏横条下波浪自动旋转 90°），点它可**全局隐藏/显示列表**，普通视图和监控面板都生效；隐藏后画面/监控网格占满全宽，细线移到最左边仍可点回来。顶栏不再放「侧栏」按钮。状态持久化到浏览器本地，刷新后保持。
- **滚动条样式**：管理页与只读观看页统一使用深色细滚动条，覆盖侧栏、弹窗、列表等所有滚动区域，不会在深色界面里出现浏览器默认的亮色滚动条。
- **实例列表顺序与筛选**：本机实例排在前面、其它主机的排在后面，各自按创建时间倒序（最新创建的在前）；创建时间取容器实际创建时间，manager 重启恢复后排序依然稳定。列表上方有「全部 / 本机 / 各远程主机」筛选标签，点一下只看该主机的实例，选择保存在浏览器本地。列表按用户目录模式分成 **「临时实例」/「持久实例」两组**，点组标题可折叠/展开，折叠状态刷新后保持；**每组标题右侧都有新建 + 停止两个图标按钮**，且只作用于本组：临时组的新建只创建临时实例、停止只列临时实例；持久组的新建只创建持久实例（可选新建目录或复用已有目录）、停止只列持久实例，顶栏不再放这两个按钮。点停止会弹确认框，**默认全选当前组实例**，每条列出完整浏览器信息（完整 sid、状态、内核、目录模式与目录名、所属主机、CDP/VNC/noVNC 端口、CDP 与 VNC 地址、VNC 刷新档、创建时间、容器名），取消勾选即可只停选中实例，本机与远端实例一起处理，持久目录保留不删除。
- **顶栏精简**：实例状态每 10 秒自动刷新，顶栏的手动「刷新」按钮已移除；「密钥」按钮只在服务端设置了 `API_KEY` 时显示，没设密钥时不占位置。远端主机通过接入令牌连接，远端不用填密钥。「远程」弹窗里也已删掉手动刷新按钮，弹窗打开期间主机列表与令牌列表**每 3 秒自动刷新**，关闭即停止。
- **后台省流**：页面切到后台标签或窗口失焦时自动进入省流模式——断开普通视图与监控面板的全部画面通道（包括 iframe 里的 VNC），暂停状态轮询，后台不吃流量；一切回前台或重新聚焦**立即重挂画面并刷新状态**，不等下一轮 10 秒轮询。轮询定时器集中登记管理：后台自动暂停、回前台恢复、页面卸载统一清理（远端目录列表等 60 秒轮询同样遵循），后台 CPU / 网络占用明显下降。
- **只读分享**：顶栏「分享」打开管理弹窗，把左侧实例**拖进右侧「分享区」**即加入观看列表——加入后该实例**立即从左侧「可分享实例」列表消失**，不再两边重复；拖回左侧或点 × 即移出分享、重新出现在左侧，卡片可拖动排序。两侧的实例卡片都显示**完整信息**（完整 sid、状态、内核、目录模式、CDP 端口、所属主机），多个实例一眼可区分；选 1 小时 / 6 小时 / 24 小时 / 7 天有效期后保存，生成**一条全局观看链接**（`/share?token=...`）。链接有效期到自动失效，服务端配置保存在 `DATA_DIR/share.json`；保存分享设置只续期不改地址，「重置链接」会作废旧链接并生成新令牌。观看端是独立只读页面：默认网格同屏（低码率档），点卡片进入放大单看（高清档，Esc 返回），顶部显示剩余有效期；**不提供导航、输入、管理任何控件**，后端 WS 对分享令牌直接丢弃输入与视口消息，观看者无法反向操控浏览器。分享链接自带令牌，无需 API_KEY；令牌只授予被勾选实例的观看权，不在列表里的 sid 即使拼出地址也连不上。
- **屏幕锁（防误操作）**：顶栏「🔓 屏幕锁」可锁定当前画面。锁定后透明遮罩盖住画面、拦截全部鼠标/键盘输入，并禁用导航条（标签、地址栏、关闭等），避免在脚本/自动化执行期间被误点击打断。锁定期间 **VNC 新标签自动切换会临时挂起**（不激活标签、不抢焦点，连「当前标签被外部关掉」的兜底激活也一并跳过）；挂起前会记下用户原来的开关状态，解锁后**自动恢复**，不会覆盖设置面板里的选择。锁定状态持久化到浏览器本地存储，刷新页面后保持；再次点击「🔒 已锁定」或遮罩中的「解锁画面」即可恢复。
- **用户目录双模式**：
  - **临时目录**：停止实例即清理，适合一次性任务
  - **持久目录**：以 Docker Volume 保存在宿主机，停止实例后数据仍在；从「持久实例」组点 + 新建时可选择「新建持久目录」或「复用已有目录」恢复登录态，需在面板左侧手动点删除才会清除
- Web 面板预览浏览器画面（左侧点击实例切换，画面自动连接）。当前所在实例与标签会记在本机浏览器，刷新面板后自动回到原来的画面，不会跳回列表第一个；画面设置（VNC/抓屏、vnc_lite/vnc.html、缩放、全局画质档位、屏幕锁、VNC 新标签自动切换开关）同样保持
- 复制 CDP 调试地址，外部客户端可通过 CDP WebSocket 连接控制
- 停止单个浏览器实例，或按分组在弹窗勾选后批量停止（只列当前组，默认全选，可只停部分）
- manager 重启后自动恢复已有实例（通过容器标签识别）

### 界面信息架构

- **顶栏「工具」下拉**：按「自动化 / 运维治理 / 录制与界面」三组排列，每项带图标，避免入口平铺难找。
- **实例详情栏**：分三层——主行（实例 ID / 状态徽章 / CDP 地址 / 模式切换 / 画面与停止按钮）、信息行（目录与 VNC 档位）、快捷行（CDP 端点与工具链接，按组区分）。次要信息不再挤在同一行。
- **弹窗**：统一标题栏渐变、动画与阴影；脚本注入面板按「1 脚本内容 → 2 选择目标 → 3 注入设置」分步，自动跟随 / 已注入记录 / 自定义脚本收进折叠区。
- **主题中心**：「工具 → 切换主题」打开主题中心，6 个主题任选——深色 / 浅色为基础主题，另附 4 个二次元少女角色主题（樱·初雪 / 星野·夜曲 / 绯月·夜宴 / 青柠·夏日），各带一套配色变量和右下角立绘装饰层（`.theme-art`，纯 CSS 渐隐遮罩、不拦截点击；正在观看实例画面、打开运行日志抽屉或监控主面板时自动淡到近乎无形，窄屏隐藏）。所有主题共用同一套布局与组件，徽章颜色在浅色系主题下单独覆盖保证对比度；主题中心里深色 / 浅色卡片用主题自身配色画迷你界面预览，角色主题卡片直接用立绘缩略图。主题通过 CSS `color-scheme` 声明明暗，原生控件（下拉选项弹层 / 复选框 / 日期选择器 / 原生滚动条）跟随当前主题；主题名、描述与「使用中」角标随中 / 英 / 日界面语言切换（`data-i18n` 显式标记，卡片在 `data-i18n-raw` 容器内也不会被误翻）。
  - **立绘素材**：角色插画（`app/static/themes/*.webp` 及 `*-thumb.webp` 卡片缩略图）为本项目自制生成的**原创角色**，不取自任何既有作品 / IP，仅作界面装饰；如不需要切回深色 / 浅色即可。精选图用 Pillow 压缩为 webp（主图宽 760、缩略图宽 420）。4 张立绘均为**统一暗色调**（低亮度、低高光），确保在深色主题下不刺眼；浅色系主题（light / mint）下立绘层会自动降低存在感。
  - **图标主题化**：浏览器标签 favicon 为内联 SVG，`app/static/js/theme-init.js` 会按当前主题切换窗口描边色（如 sakura→粉、nocturne→青、crimson→红、mint→青绿），与界面配色一致；桌面程序图标 `app/static/favicon.ico` 为固定深色主题样式（深底 + 蓝框 + 琥珀色锁），PyInstaller 打包时写入 Windows exe。
  - **其它页面跟随主题**：抓屏页 `/cast`、同屏开发者工具 `/devtools`、低暴露抓包 `/quiet`、只读分享 `/share` 四个独立页面通过 `app/static/theme-vars.css` + `theme-init.js` 读取本地主题偏好并应用对应配色（含各页专用的 `--bar/--on/--ok` 等变量），页面里写死的深色块已改为语义变量；跨标签页切换主题时实时跟随，不写回 localStorage。
  - **一键深/浅与统一反馈（第七轮）**：主面板顶栏与 /cast、/devtools、/quiet、/share、/sniff 五个独立页面均提供太阳图标一键深/浅按钮（角色主题视为浅色系，点一下回深色），写入 `uiTheme` 后其他页面经 `storage` 事件自动跟随；切换瞬间约 220ms 颜色过渡，`prefers-reduced-motion` 下关闭。`app/static/js/00-shared.js` 新增共享 `toast`（成功/警告/错误三色与不同停留时长）与 `ask`（确认/输入弹窗，危险操作默认聚焦取消），独立页面与主面板不再出现原生 alert/prompt/confirm。
  - **持久化与同步**：当前主题存 `localStorage` 的 `uiTheme`（白名单校验，脏值回退深色），并作为 UI 偏好之一跨主机同步；`storage` 事件只改本页 DOM 不写回，避免多标签页 ping-pong。新增主题：在 `panel.css` 加 `html[data-theme="<id>"]` 变量块 + `.theme-art` 规则，在 `06-boot.js` 的 `THEMES` 数组登记即可。

### 扩展工具集

面板顶栏「工具」下拉与实例详情栏「开发者工具」入口提供以下能力（均为本机管理功能，配置持久化到 `DATA_DIR`）：

- **开发者工具（同屏整合页 `/devtools`，内部仍是浏览器原生 DevTools）**：点击详情栏「开发者工具」或按 `D`，打开**同屏整合页**——左侧浏览器画面、右侧原生 DevTools 并排，视觉与有头模式按 F12 一致。这是一层**套皮壳**：DevTools 本体一字不改，仍是 Chrome 自带 `inspector.html` + CDP WS（F12 同款，元素/控制台/源码/网络/性能/内存/应用/安全/设备各面板全都在）；自研九面板中文复刻已彻底移除。右侧抽屉只承载运行日志
  - **同屏实现**：整合页 `/devtools?sid=&tid=&key=` 是免鉴权页面壳（同 `/cast`），数据各自鉴权。左侧画面：**有头/无头统一走 CDP 抓屏**（`/cast`，仅当前标签的网页视口，与右侧 DevTools 调试目标一一对应，不接 noVNC 整窗、不会出现 VNC 连接栏）；切标签时画面跟着 `tid` 一起切。右侧 `<iframe>` 内嵌原生 `inspector.html?cdmp_bare=1&ws=...`，sandbox 保留脚本/同源/剪贴板但不给 `allow-top-navigation`（防跳出顶层），也不给 `allow-popups`（点 DevTools 内按钮不会再多开一个窗口）；`cdmp_bare=1` 让后端跳过向 iframe 内注入标签栏，保持原生纯净外观。顶栏可切 dock 方向（右/下）、折叠任一侧、拖拽分栏（默认**网页 60% / DevTools 40%**，贴近 F12 手感，比例随拖拽调整）；**不提供「独立窗口」按钮**，避免多开窗口。`?ws=` 只传 `主机:端口/路径`、不传协议前缀（Chrome 158+ frontend 自行补 `ws://`）。切换调试目标只能重新加载前端指向新 `ws`，这是 Chrome 原生固有限制
  - **DevTools 界面语言热切换**：顶栏右侧「中文 / English / 日本語」下拉切换 DevTools UI 语言，与主应用共用 `cdpLang` 偏好。DevTools 的 locale 只在前端启动时确定一次（Chrome 原生限制，官方语言设置也须 Reload DevTools 才生效），因此实现上按 `cdmp_lang` 在 `inspector.html` 加载前覆盖 `navigator.language`，**只重载右侧 DevTools iframe**——左侧抓屏画面、顶部标签栏、主页面全部不动，也不新开窗口，用户感知上即点即切。语言覆盖脚本在本地实例与远端代理两处 HTML 注入点都生效
  - **加载加速**：DevTools frontend 是几百个 ES module（大模块 400~800KB，实测首屏约 184 个），逐个经 manager 回源容器内网，单文件 0.1~0.7s 累加成明显等待。代理层优化：① 打开整合页时后台**预热整棵依赖树**——从 `inspector.js` 出发 BFS 解析 ES module 的 `import`/`export` 相对路径，动态发现并并发拉取全部约 184 个 `.js`/`.css` 模块（上限为源码常量 `DT_PRECORE_MAX=400`，**硬编码、不可通过环境变量调整**），不再只预热固定的 10 个入口文件；② 缓存里直接存**已注入 + 已 gzip 的最终字节**（value = final/gz/ctype/etag），命中时只做字节选择、**零 CPU**（实测 1000 次命中 0.9ms），彻底避免旧版命中后仍同步重算 sha256+gzip 抵消优化收益的问题；③ 注入/压缩/sha256 全部在工作线程（`run_in_threadpool`）完成，不阻塞事件循环，并发请求不再退化成串行；④ 静态资源带 `ETag` + `Cache-Control: immutable`，条件请求返回 **304**；HTML 按 `cdmp_bare` 变体缓存（语言由前端读 URL 不改字节），虽因 `ws=` 逐标签不同保留 `no-store` 让 activate 副作用每次触达后端，但字节来自内存缓存（零回源）。缓存按 端口+容器ID+变体 隔离，实例重建不串味，容量 `DT_ASSET_CACHE_MAX` 可调。`python -m unittest test_dt_cache` 锁定缓存键/变体/预压缩/依赖发现/304 契约；`python -m unittest test_dt_e2e` 用 FastAPI TestClient **真实走 ASGI 路由**（mock 掉 Docker 与回源网络）验证首次加载/命中零回源零压缩/gzip 协商/304/HTML 变体/activate 副作用/并发/整树预热/404 边界
  - **顶部标签栏（切换 / 新建 / 关闭标签）**：整合页顶栏列出实例所有页面标签，点标签先 POST `/api/instance/{sid}/targets/{tid}/activate` 并等待目标真正切到前台（约 300ms，带切换竞态保护），DevTools 前端加载完成后再兜底激活一次，彻底避免连到后台冻结标签显示「此标签页不活跃」、Network 抓不到请求；激活完成后同时更新画面与 DevTools 两侧；`+` 输入网址回车新建、`×` 关闭（后端复用按 sid 实现，含关闭最后一个标签前补保底空白页防退出）。走后端 `/api/devtools/{port}/tabs`，远端自动加 `/remote/<主机ID>` 前缀。**直接贴 `inspector.html?ws=...` 直链**（不经过整合页）时，后端仍会注入一条同款标签栏（同样切/建/关、鉴权读 localStorage、语言热切换），保证直链也可用
  - **原生右键「复制为 Python」（中文）**：原生 Network 面板没有 Python。manager 同源代理 `panels/network/network.js` 时用唯一源码锚点注入「复制为 Python (requests)」与「复制为 Python (httpx)」两个中文菜单，调用内部 `NetworkRequest` 读取 URL/方法/头/体生成代码。幂等注入，锚点消失则静默跳过。该增强依赖 Chrome 前端内部结构，版本升级后需重新确认锚点。抓包（Network 面板）、复制 cURL、请求编辑重放等均使用原生功能
  - **标头页长值横向滚动**：原生 Network → 标头页的 Request URL 等长值用 `word-break:break-all` 折成十几行，而载荷页 DataGrid 天生带横向滚动条，观感不一致。manager 在 `inspector.html` 注入 `!important` CSS（`.row` 改 flex + `overflow-x:auto`、`.header-value` 改 `white-space:nowrap`），让超长值出横向滑块、与载荷页一致；不改 `.payload-value`，载荷页不受影响。纯样式覆盖、不改 DOM 不 hook 原生方法（与已废弃的自研增强面板划界）。由 `DT_HEADER_SCROLL=0` 关闭。该样式经真实 CSS 级联验证（`pre-wrap/break-all` → `nowrap/normal`）
  - **断线自动重连 + 数据恢复**：原生 DevTools 调试连接是 manager 到容器 CDP 的裸 WS 透传，切后台冻结/反代空闲超时被掐断后前端弹「调试连接已关闭」，且数据全在前端内存、重载即空。三层应对：① manager 的 `cdp_devtools_ws` 定期发 WS ping 保活（`DT_WS_HEARTBEAT`，仅对反代空闲超时有效，对浏览器主动冻结无效）；② 在 `inspector.html` 轻量包装 `window.WebSocket` 把 open/close 与回前台时的 `readyState` 经 postMessage 报给父页面（`DT_WS_WATCH`），同屏壳收到「断线 + 回前台」自动重载右侧 iframe 重新建连，免去手动点重连；③ manager 在透传路径上按 `端口+tid` 环形缓存最近 400 条可回放 CDP 事件（`Network.*`/`Runtime.consoleAPICalled`/`Log.entryAdded` 等，`DT_EVENT_REPLAY`/`DT_EVENT_CACHE_MAX`），新连接 `Network.enable` 后延迟补发，让 Network/Console 列表重建——**列表能恢复，但响应体可能取不到**（Chrome 已释放），且补发依赖原生前端按标准事件流程消费，需线上实测确认效果。切标签换目标仍须重载 iframe（Chrome 固有限制），数据恢复程度同上。`node test_devtools_reconnect.js` 验证断线回前台自动重载
  - 自检：`node test_devtools_ui.js`、`node test_capture_panel.js`、`node test_devtools_full.js`、`node test_devtools_tabs.js`、`node test_devtools_page.js`（需 jsdom）验证整合页双栏/标签栏联动/dock 折叠/有头无头画面、原生 URL/语言热切换、直链标签栏切换/新建/关闭，以及自研面板确已移除
- **低暴露抓包 + 暴露度体检（新增并列模式 `/quiet`，原有模式不变）**：实例详情栏「工具」组新增「低暴露抓包」按钮（也可直达 `/quiet?sid=&tid=`），打开独立页面——左侧网络请求列表（点一行用 `Network.getResponseBody` 读响应体），右侧按 DevTools 模式对比的暴露度卡片。WS 走 `/ws/inspect/{sid}/{tid}?domain=network-quiet`，**只启用 `Network.enable`**，不启用 `Runtime` / `Log` / `Console` / `Debugger`：`Runtime.enable` 会让 V8 inspector 为 console 参数构建预览、读取页面挂载的 getter（经典 CDP 检测探针），而纯 Network 域无此副作用，页面 JS 也没有标准 API 可查询「谁订阅了 Network 域」。`INSPECT_DOMAINS` 原有的 `network` / `console` / `performance` / `all` 四项**一字未动**，同屏整合页 `/devtools`、`D` 键、原生 DevTools 全部保持原样。
  - **体检是诚实推断，不是「检测通过」证明**：`GET /api/devtools/exposure`（可带 `?domain=` 过滤）只读返回各模式会启用哪些域、是否含 `Runtime.enable`、以及 `low` / `medium` / `high` 静态风险推断，每项带 `signals` 说明；`console_probe` 固定返回 `n/a`，明确告知后端无法代跑页面侧探针。无头渲染、IP 信誉、行为时序、TLS 指纹**不在**体检范围内。页面本身免鉴权（同 `/devtools`），实例列表 / WS / 体检 API 各自按凭据鉴权；票据、401 换票、断网文案复用 `00-shared.js`。
  - 自检：`python -m unittest test_quiet_mode -v`（29 项）锁定域契约 / 原有四项不变 / 风险纯函数 / 体检端点只读与 domain 过滤 / 页面静态契约 / 主面板并列入口；`python -m unittest discover -s . -p "test_*.py"` 与 `npm run test:ci` 全量回归。
- **全局抓包（新增独立页 `/sniff`，常驻汇总所有浏览器）**：工具菜单「运维治理 → 全局抓包」打开独立页面（也可直达 `/sniff`）。与 `/quiet` 的「单 tab 按需订阅」不同，全局抓包在**服务启动后常驻**：`app/global_capture_core.py` 的协调线程每 2 秒**并发枚举**所有运行实例的 `/json/list`（枚举瞬时超时会保留该实例现有订阅，不误停丢包），枚举用独立短超时（默认 2 秒，`SNIFF_ENUM_TIMEOUT`）且连续失败达 3 次进入指数退避（保留该实例现有订阅，恢复后自动续抓）。默认采用「共享模式」——每实例只建 1 条浏览器级 CDP WS，多标签以 `Target.attachToTarget(flatten)` 复用（连接数从 O(总标签) 降为 O(实例数)），不支持时按实例回退「每标签一条」；两种模式都**只启用 Network 域**（低暴露），把 `Network.requestWillBeSent / responseReceived / loadingFinished / loadingFailed` 规整成统一请求记录，汇总进进程内环形缓冲（默认保留最近 1000 条，`SNIFF_RING_MAX` 可调；`SNIFF_BODY_CACHE_BYTES`/`SNIFF_BODY_MAX_CHARS` 给详情缓存加总字节预算与单条截断；`SNIFF_DISABLED=1` 可整体关闭、`SNIFF_SHARED_CDP=0` 关闭共享模式、`SNIFF_ENUM_WORKERS` 调整并发枚举线程数）。实例/标签增减自动跟随（新标签自动订阅、关闭/停止自动断开）。
  - **定位到具体 tab**：左侧筛选栏支持按「浏览器 / 实例」「页面 / 标签」「资源类型」「状态码（2xx/3xx/4xx/5xx 或具体码）」「方法」「URL/标题关键字」多维筛选；选中某条请求后点「在 DevTools 中定位标签」直接打开对应实例的该 tab。WS `/ws/sniff` 增量推送新请求与统计快照，列表实时刷新。
  - **过滤隐藏但计数**：过滤规则可按资源类型、状态码段、URL 关键字或正则隐藏请求，并支持「仅显示关键字」白名单；被隐藏的请求**不显示在列表，但计入总数与各维度统计**，页面顶部显示「已隐藏 N 条」，可勾选「显示已隐藏的请求」临时查看。规则存 `DATA_DIR/sniff_filters.json`，重启不丢。
  - **隐私与误操作防护**：敏感头脱敏默认开启（`Authorization` / `Proxy-Authorization` / `Cookie` / `Set-Cookie` / `X-Api-Key` / `X-Auth-Token` / `X-Csrf-Token` 在 API、WS 推送与导出中一律显示为 `***`，原始值仅留在进程内），可在左侧「过滤规则」中关闭以排障，开关随规则存 `sniff_filters.json`；「清空」按钮改为二次确认（首次点击变红提示「再点一次确认清空」，3 秒内再点才执行，超时自动恢复），避免误触清丢抓包。
  - **摘要 + 展开详情**：列表显示时间/浏览器/页面/方法/URL/状态/类型/大小/耗时；点行展开详情，含概览、请求头、响应头、内容四个 tab。响应体通过**该标签的抓包会话**按需调用 `Network.getResponseBody` 拉取（新开 CDP 会话取不到已释放的响应，故复用订阅会话），带 LRU 缓存。内容 tab 对可解析的 JSON 自动缩进展示；详情标题栏提供「复制」「下载」按钮（导出当前 tab 文本）。
  - **WS 突发帧合批**：`row` / `row_update` 先更新内存状态，DOM 重建按 16ms 合并（突发数百条请求时不再每帧重建整表），轮询与过滤计数语义不变。
  - **筛选与可读性增强**：顶部「筛选条件」chip 条实时展示当前生效的全部条件（实例 / 页面 / 类型 / 状态码 / 方法 / 关键字 / 显示已隐藏），支持逐条 × 移除与「一键重置」；过滤规则命中数、未脱敏状态以只读提示 chip 展示，点击可直达过滤规则面板；顶栏「紧凑 / 舒适」切换列表密度并持久化到 `localStorage`（`cdpManagerSniffDensity`）；状态列除颜色外附文字标签（成功 / 跳转 / 请求错 / 服务错 / 失败），色盲友好。
  - **后台可见性轮询**：`/sniff`、`/devtools` 与主面板的低频轮询统一由 `CDMP_SHARED.onVisibleInterval` 登记；页面隐藏时跳过请求，恢复可见立即补刷，重复初始化不会叠加定时器（见 `node test_shared_timers.js`）。
  - **HAR 1.2 导出**：顶栏「导出 HAR」按当前筛选条件调用 `GET /api/sniff/har`（只读，同样遵循过滤规则、脱敏开关与 `SNIFF_HAR_MAX_ENTRIES` 上限），输出标准 HAR 1.2（`log.pages` / `log.entries` / 请求响应头 / queryString / timings，附 `_resourceType` / `_inst` 等扩展字段），可直接在 Chrome DevTools、Playwright Trace Viewer 或 mitmweb 打开。
  - **HAR 内联响应体（第二阶段）**：勾选顶栏「含响应体」或传 `?bodies=1` 时，按需经**原标签抓包会话**调用 `Network.getResponseBody` 把响应体写入 `response.content.text`（`POST`/`PUT`/`PATCH`/`DELETE` 同时内联 `request.postData`，含 `mimeType`）。四重上限防止导出文件与内存失控：单条 `SNIFF_HAR_BODY_MAX_CHARS`（默认 256K 字符，可用 `body_max` 再压小）、总预算 `SNIFF_HAR_BODY_BYTES`（16MB 字符）、最多 `SNIFF_HAR_BODY_MAX_ENTRIES`（300 条）、总耗时 `SNIFF_HAR_BODY_TIME`（10 秒）。图片/字体/媒体/失败请求不发 CDP 命令直接跳过；base64 响应体仅在能按 UTF-8 解为文本时内联，否则跳过。每条状态写在 `entry._body`（`inlined` / `truncated` / `skipped-binary` / `skipped-failed` / `unavailable` / `budget` / `limit` / `timeout`），汇总写在 `log._bodies`。提示：内联体与原请求头一样可能含敏感数据，分享 HAR 前请先确认脱敏开关与内容。
  - 端点：`GET /api/sniff/rows`（多维查询+统计）、`/api/sniff/status`、`/api/sniff/tabs`、`/api/sniff/stats`、`/api/sniff/filters`（GET/POST）、`/api/sniff/body/{seq}`、`/api/sniff/har`、`POST /api/sniff/clear`、`/api/sniff/enable`，以及 WS `/ws/sniff`。均需鉴权（页面壳免鉴权）。  - **会话取证包与失败分级保留（P1-3）**：定时任务失败时自动打包失败窗口内的抓包记录、审计日志、CDP 调用序列与可用的控制台回放事件（`level=incident`，失败全量保留）；成功执行按 `FORENSICS_SAMPLE_RATE` 采样（默认 0，不占磁盘）。包内所有文本强制脱敏（即使页面关闭脱敏开关，并额外掩码裸 `Bearer xxx`），存 `DATA_DIR/forensics/<id>.json`，受包数/总字节/保留天数/单包记录数上限约束。`/sniff` 顶栏「取证包」可查看、下载、删除或按当前筛选手动采集；API：`GET /api/forensics`、`POST /api/forensics/collect`、`GET/DELETE /api/forensics/{fid}`、`GET /api/forensics/{fid}/download`。
自检：`python -m unittest test_global_capture`（53 项）、`test_sniff_shared_link`（8 项）、`test_sniff_reconcile`（10 项）、`test_sniff_ext`（28 项）、`node test_sniff_ui.js`（144 项）、`node test_sniff_ext_ui.js`（147 项）、`node test_shared_timers.js`（18 项）、`python -m unittest test_forensics`（10 项）、`test_module_boundaries`（3 项，含取证模块边界）
  - **第九轮抓包增强（清单 8–17，`app/sniff_ext_core.py` + `global_capture_core.py` 扩展 + `/sniff` 页面）**：
    - **跨目标补挂（iframe / Worker）**：共享连接对页面会话启用 `Target.setAutoAttach(flatten)`，`Target.attachedToTarget` 自动为 iframe/worker/shared_worker/service_worker 子会话下发 `Network.enable`，事件按子会话归属回父标签（`origin=iframe|worker`、`frame_url`），单连接上限 `SNIFF_MAX_CHILD_SESSIONS`（默认 8，0 关闭）；`SNIFF_AUTO_ATTACH=0` 可整体关闭；旧内核不支持时静默回退仅 page 级。`SNIFF_DISABLED` 语义不变。
    - **请求来源与请求体**：记录新增 `origin` / `frame_url` / `post_data`（`SNIFF_POST_DATA_MAX`，64KB 截断，超出标记 `post_data_truncated`）/ `timings`（DNS、连接、TLS、发送、等待 TTFB、接收、总耗时；`loadingFinished` 的 receive = total − ttfb 并以实测耗时抬高 total）。服务端 `query_rows` 新增 `origin` / `min_ms` / `sort=duration|size|seq` 参数。
    - **WS 帧详情**：`Network.webSocketCreated/HandshakeResponseReceived/FrameSent/FrameReceived/FrameError/Closed` 进有界环形缓冲（`SNIFF_WS_FRAMES_MAX` 默认 2000，单帧载荷 `SNIFF_WS_PAYLOAD_MAX` 16KB 截断，连接元信息 300 条上限），载荷脱敏（`Bearer xxx` 与常见 JSON `password/token/secret/api_key` 字段），WS 广播 `ws_frame` 供弹窗实时追加；`GET /api/sniff/ws`（`sid/tid/dir/q/limit/offset`）、`POST /api/sniff/ws/clear`。
    - **单条重放**：`POST /api/sniff/replay` 按 seq 取原始记录，经原标签 CDP 会话执行页面内 `fetch`（`credentials:'include'`，过滤 `Host/Content-Length/Cookie/Connection` 等受限头与 `***` 掩码值，方法白名单，仅 http/https，请求体上限 `SNIFF_REPLAY_BODY_MAX` 256KB，响应预览上限 `SNIFF_REPLAY_PREVIEW` 64KB）；响应以文本写回详情「内容」tab（JSON 自动美化）。
    - **标签 / 备注 / 星标**：`GET/POST /api/sniff/tags`、`DELETE /api/sniff/tags/{seq}`，持久化 `DATA_DIR/sniff_tags.json`（上限 `SNIFF_TAGS_MAX` 2000，按更新时间淘汰最旧）；列表行显示星标与标签徽标，详情操作条可编辑回填；侧栏 `fTag` 支持按标签/备注关键字筛选。
    - **抓包会话快照**：`GET/POST /api/sniff/snapshots`、`GET/DELETE /api/sniff/snapshots/{id}`，按当前筛选冻结最多 `SNIFF_SNAP_RECORDS`（1000）条记录与标签到 `DATA_DIR/sniff_snapshots/s<16hex>.json`（单包 `SNIFF_SNAP_BYTES` 8MB、总量同值、包数 `SNIFF_SNAP_MAX` 20，最旧优先淘汰，原子写盘，ID 白名单正则防路径穿越）；加载后进入离线查看态（忽略实时流、行信息标注快照名），主动筛选即回到实时。
    - **耗时瀑布**：详情新增「耗时瀑布」tab，以文本条（`█/░`、毫秒与占比）展示 DNS/连接/TLS/发送/等待(TTFB)/接收与首字节、缓存命中与来源；无分阶段计时给出提示。
    - **服务端分页 + 窗口化渲染**：`/api/sniff/rows` 支持 `limit/offset`，前端新增页码条（上一页/下一页/每页 100/200/500/1000 条/跳页回车、越界夹取）并显示 `当前显示 / 服务端匹配`；行数大于 160 且滚动容器有高度时只渲染可视区 ±8 行并用占位行撑起滚动高度（`window.__sniffNoVirtual` 可关闭）。
    - **请求差异对比**：`POST /api/sniff/compare`（`a_seq/b_seq` 或传对象，`with_body` 默认开启）对比方法/URL/状态/MIME/类型/耗时/大小/来源/失败标记、请求头（仅 A/仅 B/值变化，大小写不敏感）与正文（SHA-256 摘要 + `unified_diff` 最多 60 行，比较窗口 `SNIFF_COMPARE_BODY_MAX` 64KB）；前端「设为对比基准 → 与基准对比」弹窗按卡片展示。
    - **错误聚合 & 慢请求 Top N**：`GET /api/sniff/errors`（4xx/5xx 按状态码、失败按错误原因归组，含计数、字节、方法/类型分布与最新样本）与 `GET /api/sniff/slow?ms=&limit=`（按耗时降序）；前端「分析」弹窗展示条形排行，默认阈值 1000ms 可改，点「查看」直接定位到该记录。
    - 自检：`python -m unittest test_sniff_ext`（28 项：计时换算与补齐、来源/排序/阈值筛选、错误聚合、慢请求、WS 帧缓冲/截断/脱敏、子会话补挂与上限、标签 CRUD 与淘汰、快照创建/加载/上限/ID 校验、重放计划校验/表达式净化/执行、差异对比、HTTP 路由）、`node test_sniff_ext_ui.js`（147 项：分页翻页/每页切换/越界跳页、窗口化渲染与滚动窗口起点、来源筛选与徽标、标签保存回填/星标/筛选、重放、对比、快照保存加载删除与离线态、WS 帧列表/筛选/加载更多/实时追加/清空确认、分析弹窗与阈值、耗时瀑布）。
  - **第十轮自动化与脚本扩展（清单 18–24，`app/automation_core.py` + 调度 / 存储扩展 + 主面板工具菜单）**：
    - **cron 定时任务**：`POST /api/schedules` 新增可选 `cron`（5 段：分 时 日 月 周，支持 `* , - /` 与 `@hourly/@daily/@weekly/@monthly/@yearly` 宏），保存时校验（非法返回 400 与中文原因）并按 cron 计算下次执行时间；未填 cron 仍按间隔秒。新增 `POST /api/schedules/{job_id}/run` 立即执行一次（执行中返回 409）。任务卡片展示 cron 表达式、下次执行时间、上次失败标记与「立即执行」按钮。
    - **事件触发器**：事件 `instance.exited`（实例异常退出）/ `schedule.ok` / `schedule.fail`（定时任务成功 / 失败），动作 `eval`（对目标标签执行 JS，可填 `sid/tid`）、`stop`（停止实例）、`webhook`（POST JSON，5 秒超时，`X-CDP-Trigger: 1`）；支持 `match_sid` 精确匹配、`match_keyword` 关键字匹配、`cooldown_sec` 冷却（0–86400）。`GET/POST /api/triggers`、`DELETE /api/triggers/{tid}`、`POST /api/triggers/{tid}/test`，存 `DATA_DIR/triggers.json`（最多 `TRIGGERS_MAX`=200 条），命中记录在锁外执行并回写 `fire_count/last_status/last_error`。
    - **组合动作模板**：把 `eval` / `navigate` / `wait` 三类步骤组合为一次动作（单模板最多 20 步、最多 `ACTION_TEMPLATES_MAX`=100 个模板，`wait` 单步 0–60000ms，`navigate` 仅 http/https），对当前已打开标签按序执行，整体预算 `ACTION_RUN_TIMEOUT`（默认 60 秒），失败即停并逐目标逐步骤返回结果。`GET/POST /api/action-templates`、`DELETE /api/action-templates/{tid}`、`POST /api/action-templates/run`。
    - **执行历史**：批量执行、定时任务、组合动作、事件触发器四类执行统一记入 `DATA_DIR/exec_history.json`（`HISTORY_MAX`=300 条，原子写盘），`GET /api/exec-history?kind=&limit=&q=` 按类型与关键字查询，`DELETE /api/exec-history?kind=` 按类型或全量清空（前端二次确认）。
    - **录制脚本编辑**：录制列表新增「编辑」弹窗：改名称、按键内容、点击坐标、每步等待毫秒（0–60000），支持上移 / 下移 / 删除 / 新增点击（`x=y=0`）与新增按键；`POST /api/recordings` 按白名单规整事件（click 的 `x/y/vw/vh` 与 `nx/ny`、key 的 `key/code` 与修饰键、`delay`，最多 500 条，畸形条目丢弃），回放按每步 `delay` 等待（旧数据缺省 150ms）。
    - **脚本文件载入与片段库导入导出**：批量执行弹窗可「上传 JS 文件」（≤200KB，只填框不自动执行）；片段库新增分组字段（`group` ≤30 字，保存携带、卡片徽标、载入回填），`GET /api/snippets/export` 导出 `cdp-snippets` JSON 并下载，`POST /api/snippets/import` 按 `name + group` 合并（单次 ≤200 条、总量 ≤500 条，空名/空代码跳过，超限整批不写入）。
    - 新增/变更接口：`GET/POST /api/triggers`、`DELETE /api/triggers/{tid}`、`POST /api/triggers/{tid}/test`、`GET/POST /api/action-templates`、`DELETE /api/action-templates/{tid}`、`POST /api/action-templates/run`、`GET/DELETE /api/exec-history`、`GET /api/snippets/export`、`POST /api/snippets/import`、`POST /api/schedules/{job_id}/run`。
    - 自检：`python -m unittest test_automation`（25 项：cron 校验与下次时刻、触发器匹配/冷却/关键字/上限、组合动作清洗与执行、历史过滤与清空、录制事件清洗、定时任务 cron 与立即执行、片段导入导出、路由注册）、`node test_automation_ui.js`（76 项：三入口接线、触发器渲染/编辑/校验/测试/删除确认、动作模板渲染/校验/目标收集/失败展示、历史渲染/筛选/防抖/清空确认、200KB 文件拒绝与正常载入、片段分组/导出/导入、录制编辑全流程、定时任务 cron 与立即执行）。
  - **第十一轮多主机与权限（清单 25–30，`app/access_core.py` + 多模块接入 + 主面板工具菜单「多主机与权限」）**：
    - **主机分组与标签**：每台主机可设置分组（≤30 字）与标签（≤8 个、每个 ≤20 字），存 `DATA_DIR/host_meta.json`（上限 500 台）；`GET /api/hosts` 附带 `group/tags`，`PUT /api/hosts/{host_id}/meta` 保存（空值即清除），删除主机同步清理。主机筛选按分组显示可折叠芯片（折叠状态持久化并随偏好同步），未分组主机平铺在后；远程主机列表展示分组/标签徽标与「分组/标签」编辑弹窗。
    - **跨主机统一搜索**：`GET /api/search?q=&limit=&types=` 一次查询主机 / 本机实例 / 抓包 / 审计 / 片段五类（关键字 AND、`q` ≤80 字、`limit` 1–20 默认 8、单源异常隔离）；前端搜索弹窗（220ms 防抖 + Enter 立即搜）合并已聚合的远端实例，点击结果切换主机筛选 / 定位实例 / 打开抓包·审计·片段面板。
    - **主机延迟与拓扑**：`GET /api/hosts/topology[?force=1]` 探活远端（`/api/health` 计往返延迟、`/api/instances/count` 取运行/总数，并发 4、超时 3 秒、缓存 5 秒），每主机保留最近 20 次采样统计在线率与平均 / 最大延迟，失败主机照常返回并附离线原因；弹窗卡片网格展示，打开时 8 秒可见轮询。
    - **分级角色权限**：管理员 / 操作员 / 观察员三档；新增环境变量 `OPERATOR_KEYS`、`VIEWER_KEYS`（逗号分隔长期 key），接入令牌可指定角色与备注名（`POST /api/link/token` 可选 `{role,name}`，空体默认 admin 兼容旧客户端），短期票据继承角色。观察员仅允许 GET/HEAD/OPTIONS 与 `/api/ticket`（写操作 403 `code=role_forbidden`），操作员不能执行管理员专属写操作（令牌、主机增删改、分享、配置导入、审计 / 风险策略 / 保险库等）。`GET /api/auth/whoami` 返回当前角色；顶栏角色徽标 + 前端写请求前置拦截。
    - **高危操作白名单与二次审批**：内置 6 个高危动作（`audit.clear` / `sniff.clear` / `exec_history.clear` / `instances.stop_all` / `config.restore` / `hosts.delete`），默认启用前 5 个，`GET/POST /api/risk-policy` 读写（仅管理员可改）。受保护接口无有效审批信息时返回 428 `{approval_required:true, action, label, target}`；`POST /api/approval/request` 签发一次性 `X-Approval-Id` + 6 位 `X-Approval-Code`（TTL 120 秒、错 5 次作废、动作 / 目标不符拒绝、只存 SHA-256），前端确认框确认后自动带审批头重试一次，取消不发审批码。远程代理仅额外透传这两个头。
    - **按主机差异化偏好**：`hostPrefs` 按主机覆盖内核 / 启动器 / 伪装 / 时区（字段白名单、最多 200 台，全非法条目整条丢弃），新建实例切换主机时自动应用并提示，可「设为该主机默认 / 清除该主机默认」；`hostGroupsCollapsed` 与 `hostPrefs` 纳入 `/api/prefs` 白名单随偏好跨主机同步。
    - 新增接口：`GET /api/auth/whoami`、`PUT /api/hosts/{host_id}/meta`、`GET /api/search`、`GET /api/hosts/topology`、`GET/POST /api/risk-policy`、`POST /api/approval/request`；变更：`POST /api/link/token` 角色 / 备注、`GET /api/link/tokens` 返回 `role/name/roles`、`GET /api/instances/count` 增加 `total`、`/instance/stop-all` 与 4 个清理 / 导入写路径默认要求二次审批。
    - 自检：`python -m unittest test_access`（48 项：主机元数据、角色矩阵、审批签发与一次性消费、五类搜索、拓扑缓存与历史、偏好字段规范化）、`node test_access_ui.js`（88 项：分组折叠与弹窗、按主机默认、角色徽标与写拦截、428 取消 / 确认重试、风险策略、统一搜索合并与防抖、拓扑渲染与失败提示）。
  - **第十二轮安全与合规（清单 31–36，`app/security_core.py` + 多模块接入 + 工具菜单「安全与合规」）**：
    - **会话级统一拦截策略**：按 URL 通配 + 方法命中四类动作——`block`（CDP `Fetch.failRequest`）、`mock`（`Fetch.fulfillRequest` 返回自定义状态码 / 响应头 / 正文）、`header`（`Fetch.continueRequest` 改写或追加请求头）、`delay`（延迟 0–5000ms 后放行）；策略存 `DATA_DIR/intercept_policies.json`（≤50 条、每条 ≤50 规则），按实例 `sid` 挂载 / 卸载，后台会话对实例各 page 目标自动挂接 `Fetch` 域并统计命中与错误；`POST /api/intercept/test` 可对草稿规则干跑。
    - **敏感信息泄漏扫描**：`GET /api/leak-scan` 扫描最近抓包记录与审计日志，识别私钥块、AWS / 阿里云 AccessKey、GitHub / OpenAI / Slack / Google 令牌、JWT、Bearer、URL 内嵌口令、`password=…` 键值凭据共 11 类，返回位置、类型、严重度与**脱敏预览**（不回传原始秘密）。
    - **鉴权失败锁定**：按客户端 host 记录鉴权失败，`AUTH_LOCK_WINDOW`（默认 300 秒）内达到 `AUTH_LOCK_THRESHOLD`（默认 8 次）即锁定 `AUTH_LOCK_SECONDS`（默认 60 秒），锁定期内一律 429 + `Retry-After`（`code=auth_locked`，正确密钥同样被拒）；鉴权成功清零计数；管理员可在工具菜单「登录锁定」查看并解锁（`GET /api/auth/lockouts`、`DELETE /api/auth/lockouts/{host}`，仅管理员）；`AUTH_LOCK_ENABLED=0` 可关闭。
    - **TLS 证书校验报告**：`POST /api/tls/inspect` 只用标准库 `ssl` 完成握手，返回校验是否通过、TLS 版本、加密套件、主体 / 颁发者、有效期与剩余天数、证书链各证书 SHA-256 指纹；给出未通过 / 已过期 / 30 天内临期 / 自签名 / 协议过旧等中文告警；连接失败返回 `ok=false` 与原因。
    - **审计日志哈希链**：每条审计记录按 `SHA-256(prev + "|" + json([ts, action, sid, host, detail]))` 链式串联，写入时同步更新锚点文件 `audit_anchor.json`；`GET /api/audit/verify` 重算全链并比对锚点，可发现存储后的修改 / 截断 / 删除；`GET /api/audit/export` 导出带每行 `prev/hash` 的完整链 JSON。
    - **自定义脱敏规则**：`GET/POST /api/redact/rules`、`DELETE /api/redact/rules/{rid}` 管理自定义正则（≤50 条，拒绝非法正则与可匹配空串的表达式、名称 / 长度校验、可启停，存 `DATA_DIR/redact_rules.json`）；`POST /api/redact/preview` 即时预览替换结果与逐条命中次数；规则同时作用于抓包对外输出、审计写入与审计读取展示。
    - 新增接口：`GET/DELETE /api/auth/lockouts[/{host}]`、`GET /api/intercept`、`POST /api/intercept/policies`、`DELETE /api/intercept/policies/{pid}`、`PUT/DELETE /api/intercept/sessions/{sid}`、`POST /api/intercept/test`、`GET /api/leak-scan`、`POST /api/tls/inspect`、`GET /api/audit/verify`、`GET /api/audit/export`、`GET/POST /api/redact/rules`、`DELETE /api/redact/rules/{rid}`、`POST /api/redact/preview`；环境变量：`AUTH_LOCK_ENABLED`、`AUTH_LOCK_THRESHOLD`、`AUTH_LOCK_WINDOW`、`AUTH_LOCK_SECONDS`。
    - 自检：`python -m unittest test_security`（35 项：鉴权锁定阈值 / 窗口 / 到期新窗口 / 429 序列与解锁、脱敏规则校验与预览及三处生效、泄漏扫描 11 类模式与截断去重、拦截策略四动作 CDP 命令 / 干跑 / 会话联动、TLS 报告与失败降级、哈希链确定性与篡改检出）、`node test_security_ui.js`（85 项：6 个弹窗渲染与交互、错误提示、危险确认、防抖与入口注册）。
- **多语言（中 / 英 / 日，即时切换）**：顶栏工具栏「语言」下拉可切换界面语言，当前页**即时生效、无需刷新或重开窗口**，选择持久化到 localStorage（`cdpLang`）。采用 DOM 文本节点翻译 + MutationObserver 覆盖动态内容，切换后所有可见文案即时更新，不 reload 页面、不打断抓包或调试。字典已全量补齐（中文原文当 key 策略，**63 → 约 644 条**，en/ja）；运行时数据（实例名、日志、标签标题等）由 `data-i18n-raw` 标记保护，不会被误翻译。新增翻译：在 `app/static/js/01b-i18n-extra.js` 的 `Object.assign(I18N, { "中文原文": {en:"…", ja:"…"} })` 里加一条即可；动态插入且不该被翻译的内容，给容器加 `data-i18n-raw`。DevTools 侧 zh→zh-Hans 映射未变，老用户偏好不丢。
- **主题与快捷键**：顶栏工具菜单「切换主题」打开主题中心，可选深色 / 浅色与 4 个原创二次元角色立绘主题（详述见「界面信息架构 → 主题中心」）；`L` 锁屏、`D` 打开同屏开发者工具页（画面 + 原生 DevTools）、`Esc` 关闭弹窗
- **面板偏好跨主机同步（2026-12-01 新增）**：主题、语言、主机筛选、分组折叠四类 UI 偏好不再只存本地——任一面板切换后推送到本机 + 所有已连远端，另一端即时应用（`applyingRemotePrefs` 防 A→B→A 回环）。服务端 `/api/prefs` 用独立 rev 做 last-write-wins，字段白名单校验；与监控勾选共用 `/ws/state` 广播和 5 秒 pull 兜底，断线重连后状态收敛。
- **状态通道心跳与增量 pull（2026-12-01 新增）**：`/ws/state` 每 25 秒发一次应用层 ping，前端回 pong；客户端静默断连（网络切换/休眠）连续 3 次超时才判死清理，避免僵尸连接占用资源。`GET /api/monitor/sids?rev=N` 与 `/api/prefs?rev=N` 在无变化时只回 `{"unchanged":true,rev}`，省去多主机 N×M 轮询的整份数据传输。
- **巨型单文件拆分（2026-12-01 续）**：继 `devtools_core.py` 之后，又把通用持久化（`store_core.py`）、脚本注入（`scripts_core.py`）、定时任务（`schedules_core.py`）、多主机/令牌 API（`hosts_core.py`）、分享 API（`share_core.py`）共 5 个域拆出，`main.py` 从 5050 行降到 4199 行。拆分模块通过 `register(app)` 把路由注册到调用方的 app 实例（兼容 `import main` 与 `import app.main` 双实例），对 main 的依赖走 `_m()` 运行时访问，保证测试对 `main.X` 的 patch 仍生效。
- **监控同步域拆分 + 显式依赖注入（2026-12-02 续）**：`/api/monitor/sids`、`/api/prefs`、`/ws/state`、rev 合并与广播从 `main.py` 迁出到新模块 `monitor_core.py`（约 416 行，路由经 `register(app)` 注册），并新增 `app/deps.py` 作为显式依赖注入通道——7 个 core 模块声明 `REQUIRED_DEPS`，`_m()` 反射降级为兼容层。对外接口、路由、持久化文件与全部环境变量默认值不变（`DATA_DIR/monitor_sids.json` / `ui_prefs.json` 沿用）。`import main` 与 `import app.main` 均支持（双 main 实例按 `__package__` 各自绑定 core 副本），测试对 `main.X` 的 `mock.patch` 继续生效；注意两种导入方式各自持有独立的 core 模块副本，同一进程内不要混用两种导入并期望共享状态（正常部署只用其中一种，无影响）。私有符号 `_WS_SEND_LOCKS` / `_ws_send_lock` / `_monitor_sids_commit_sync` / `_prefs_commit_sync` 仍从 main 可见（显式重导出），老代码与测试不断。
- **写操作审计全覆盖（2026-12-02 新增）**：纯 ASGI 中间件 `AuditWriteMiddleware` 对所有 POST/PUT/DELETE 自动落一条 `http.<method>` 审计（含路径与状态码），hosts / 接入令牌 / 分享 / 注入 / 定时任务 / 实例启停 / 批量执行等约 30 个此前无审计的写路由一次覆盖。处理器手动 `audit()` 过的请求由 `AUDIT_DONE`（ContextVar）去重；监控勾选 / 偏好 / 票据等高频同步路由跳过。`/remote/<host>/` 代理写操作归属到对应远端主机。
- **密钥票据化（2026-12-02 新增）**：URL（WS / iframe / 弹窗）不再携带长期 API key——面板先 `POST /api/ticket` 用密钥换短期票据（默认 60 秒、TTL 内可重用支持 WS 重连），URL 只带 `ticket=`。票据仅存内存、重启全失效，泄漏窗口压到 TTL 内；`key_ok` 与 `query_key_ok` 统一接受票据，所有 HTTP / WS 校验点零改动。票据换不到时前端回退 key，行为不回退。
- **DevTools 缓存落盘（2026-12-02 新增）**：事件回放缓存与 response body 缓存节流写入 `DATA_DIR/dt_cache.json`（原子替换、单 body 512KB 上限、目标数上限 24），manager 重启后自动恢复——重连 DevTools 列表不再为空，彻底解决「重启后连上去又空了」。`DT_PERSIST=0` 可关闭。
- **前端拆分（2026-12-02 新增）**：`index.html` 从 6851 行瘦身到约 740 行的模板壳；CSS 拆到 `app/static/panel.css`，约 5000 行 JS 按视图拆成 `app/static/js/01-i18n.js` ~ `06-boot.js` 六个模块（经典 script 顺序加载，共享全局作用域）。`/static/*` 路由以 `no-cache` + ETag 服务，升级后绝不会用到旧版脚本。jsdom 测试经 `test_support.js` 的 `loadPanelScripts()` 注入全部拆分脚本。
- **前端请求与鉴权收敛（2026-12-02 续）**：新增 `app/static/js/00-shared.js` 的 `window.CDMP_SHARED`，把 HTML 转义（`esc` / `jsArg`）、`X-API-Key` 请求头、票据选择 / 续期 / 定时续期、带超时的 JSON 请求集中到一处；面板 / 抓屏页 / 同屏工具页 / 分享页只保留同名薄包装。所有请求统一带 `X-API-Key`（有 key 时）与统一超时，401 统一提示「凭证已过期，请刷新页面」并露出密钥输入入口，「请求已取消」与「请求超时」区分上报。二次开发改鉴权与请求策略只需改 `00-shared.js`。
  - **面板静态资源免鉴权（必须）**：`/static/js/*.js` 与 `/static/panel.css` 由 `<script>`/`<link>` 加载，浏览器无法给这类请求加 `X-API-Key` 头，因此按 GET 放行（纯前端代码，不含数据或凭据，与 noVNC/DevTools 静态资源同理）。若把它们收进鉴权，设置 `API_KEY` 后首页 HTML 虽能打开，脚本却全部 401 → 密钥输入 UI（`showKeyMask` 在 `02-core.js`）无法初始化 → **面板白屏且无处输密钥**。`auth_exempt` 已明确放行 `/static/`（仅 GET），数据 / 命令通道 `/api/*`、`/json/*`、各 WS 仍一律鉴权。
- **无障碍与响应式（2026-12-02 续）**：浅色主题新增侧栏头部专用变量 `--side-head-bg`（深/浅两套），侧栏头部不再突兀；语言下拉、抓屏地址栏、画面 canvas 补 `:focus-visible` 焦点环（键盘可达）；顶栏图标按钮补透明命中区，可点范围放大到 40px 以上；新增 640px 以下单列布局，手机宽度下侧栏与详情不再挤压错行。
- **批量执行 JavaScript**：对所有实例当前标签页并发生发同一段 `Runtime.evaluate`，逐条显示成功值与错误
- **批量打开网址**：填一个网址，对当前已打开画面的实例（首个标签页）并发 `Page.navigate`；裸域名自动补 `https://`，逐条汇总成功 / 失败及原因
- **实例搜索与筛选**：侧栏搜索框按显示名 / 备注 / sid / 目录名 / 主机名 / 标签 / 端口过滤（空格分词 AND），与主机筛选叠加，× 一键清空；纯本地临时筛选，不持久化、不同步
- **实例重命名与备注**：详情栏「重命名」给实例设显示名（≤48 字，留空显示 sid 前 8 位）与备注（≤200 字），列表卡片与详情栏优先显示名称并展示备注；只改显示层，不影响浏览器数据与目录名。存 `DATA_DIR/instance_meta.json`（`GET/PUT /api/instance/{sid}/meta`）
- **时区一致化**：新建弹窗可选 IANA 时区（留空跟随容器默认 UTC），启动层注入 `TZ` 环境变量 + 容器 label `cdp.browser.timezone`，重启 manager 后按 label 还原；选择记忆在本地并写入实例模板；非默认时区的实例在详情栏显示；镜像已装 `tzdata`，`start.sh` 校验时区文件存在性，缺失告警并回落 UTC。创建后不可更改（需重建实例）
- **异常主动通知（Webhook）**：在「工具 → 异常通知」填 `http(s)://` 地址并勾选订阅事件，实例 OOM（`oom`）、意外退出（`exit`）、远端主机离线（`offline`）时后台线程 POST JSON（`{event, sid, detail, ts, source}`）到该地址；同一事件键 5 分钟冷却去重；配置存 `DATA_DIR/notify_config.json`（`GET/PUT /api/notify/config`）
- **配置一键备份 / 恢复**：在「工具 → 配置备份/恢复」导出操作审计、标签、脚本片段库、模板、定时任务、录制、注入脚本、实例显示名/备注、通知配置、保险库密文为单个 JSON 下载；导入校验 `format`/`version`，只恢复白名单键且只接受 list/dict，脏值跳过并汇总结果；不含浏览器数据、实例列表与主密码（`GET /api/config/export`、`POST /api/config/import`）
- **环境指纹自检**：对已打开画面的实例采集页面可见层参数与指纹哈希（UA / Client Hints、语言、平台、时区、屏幕、DPR、硬件并发、WebGL 全套、Canvas 双次哈希、Audio 哈希、native code 伪装状态），并排对比、差异高亮并给出「互不串味」判定；同配置两次 Canvas 哈希应稳定，不同实例哈希应互不相同（`POST /api/fingerprint/probe`）。只是相对判断，不是免检测保证，也不采集 TLS/JA3 网络层指纹
- **Cookies 导出 / 注入**：对选中实例导出全部 Cookies 为明文 JSON（`Network.getAllCookies`），或粘贴 JSON 注入（`Network.setCookies`，同域同名覆盖），逐条清洗、跳过不完整条目并汇总（`POST /api/cookies/export`、`POST /api/cookies/import`）
- **代理池批量创建**：粘贴一批代理（每行一个，支持 http/https/socks4/socks5），按顺序分配给新建临时目录实例，重复与非法行自动跳过并预览；内核/启动器/伪装/时区沿用新建弹窗（`POST /api/proxy/pool/parse` 仅解析校验）
- **敏感配置保险库**：主密码加密保存代理账密等敏感值，纯标准库 PBKDF2-HMAC-SHA256（20 万次）+ SHA256-CTR + HMAC-SHA256（Encrypt-then-MAC），主密码只存内存、永不落盘，锁定即清空；忘记无法找回。密文存 `DATA_DIR/vault.json` 并随备份导出（`GET/POST /api/vault/*`）
- **脚本片段库**：保存常用 JS 片段，一键载入到批量执行或 CDP 控制台
- **实例配置模板**：把内核、启动器、伪装、时区、目录模式、画质、代理等保存成模板，一键回填到新建弹窗
- **定时任务**：按间隔（最小 60 秒）定时执行 JS 或停止指定实例，记录上次运行时间，可启停
- **操作审计日志**：语义化记录创建/停止/打标签等写操作（时间、动作、sid、主机、详情），最近 2000 条，可清空
- **资源监控**：逐实例容器实时 CPU / 内存占用与进度条
- **操作录制回放**：录制画面上的点击与按键序列，保存后选实例回放（点击通过 `elementFromPoint` 近似还原到页面对应位置）。按键经 CDP `Input.dispatchKeyEvent`（keyDown→keyUp）下发，录制时记下 `shiftKey` 与物理 `code`，回放带 `modifiers` 位掩码（Alt=1 / Ctrl=2 / Meta=4 / Shift=8），**Ctrl / Alt / Meta / Shift 组合键（如 Ctrl+A、Ctrl+Z、Alt+方向键）可精确回放**；剪贴板组合（Ctrl/Cmd+C/V/X）、独立修饰键、`Process` 等系统键、退化后的单独 `v` 自动跳过并提示「已跳过 N 个无法回放的按键」，结果与预期不符时能看懂原因
- **每实例独立代理**：新建弹窗填 `http://` / `https://` / `socks5://` / `socks4://` 代理地址，仅对当前实例生效；需重建浏览器镜像才能加载新参数
- **只读分享水印**：分享观看页大画面叠加时间戳水印，防止截屏转播无法追溯
- **主题与快捷键**：顶栏工具菜单「切换主题」打开主题中心，可选深色 / 浅色与 4 个原创二次元角色立绘主题（详述见「界面信息架构 → 主题中心」）；`L` 锁屏、`D` 打开同屏开发者工具页（画面 + 原生 DevTools）、`Esc` 关闭弹窗

新增 API（均需 API_KEY）：`/api/audit`、`/api/tags`、`/api/snippets`、`/api/templates`、`/api/recordings`、`/api/schedules`、`/api/batch/exec`（支持 `Runtime.evaluate` 与 `Page.navigate`）、`/api/metrics`、`/api/instance/{sid}/meta`（GET/PUT 显示名与备注）、`/api/notify/config`（GET/PUT 异常通知配置）、`/api/config/export`（GET）、`/api/config/import`（POST，校验 format/version 与键白名单）、`/api/fingerprint/probe`（POST 指纹采集）、`/api/cookies/export` 与 `/api/cookies/import`（POST Cookies 迁移）、`/api/proxy/pool/parse`（POST 代理池解析校验）、`/api/vault/status|init|unlock|lock` 与 `/api/vault/secrets`（GET/PUT/DELETE 保险库）、`/api/runtime/status`（GET 运行时后端与内核发现）、`/api/runtime/browser/install`（POST 内核下载/离线导入，local 模式）、全局抓包 `/api/sniff/rows|status|tabs|stats|filters|body/{seq}`（GET）与 `/api/sniff/clear|enable|filters`（POST，见上），以及 WS `/ws/inspect/{sid}/{tid}?domain=network|network-quiet|console|performance|all`（保留给脚本注入/批量执行等主应用功能；`network-quiet` 为新增低暴露抓包模式，见上；开发者工具本身走原生 DevTools 的同源代理）与 WS `/ws/sniff`（全局抓包汇总流）。另有只读体检端点 `GET /api/devtools/exposure`（可带 `?domain=` 过滤，返回各模式的 CDP 域配置与静态风险推断）。

### CDP 脚本注入

顶栏「工具」→「CDP 脚本注入」打开独立面板。它解决一个与身份伪装守护不同的问题：`stealth.py` 改的是浏览器身份层（UA / Client Hints），本面板改的是**页面 JS 可读对象层**（`navigator.webdriver`、`window.chrome`、原型链、控制台等），两者并行工作、互不覆盖。

内置 20 条脚本，分四类：

| 分类 | 代表脚本 | 作用 |
|---|---|---|
| 指纹伪装 | 基础指纹伪装、清除自动化框架痕迹、Canvas/WebGL 轻微扰动 | 覆盖 `navigator.webdriver`、`window.chrome`、plugins/languages、`__playwright__`、`cdc_*` 等页面可见标记 |
| 环境模拟 | 时区、语言、分辨率、地理位置 | 走 `Emulation.*` CDP 命令，刷新后仍有效 |
| 反调试 | 无限 debugger 绕过、console 保护、阻止关闭/跳转、固定窗口尺寸、反 CDP 检测、原型链检测绕过 | 参考 AntiDebug_Breaker 的 hook 思路，处理 `eval` / `Function` / `console` / `history` 等入口 |
| 实用片段 | 隐藏广告、自动滚动、提取正文、Hook fetch/XHR、Hook cookie、伪装自检 | 伪装自检用 `console.table` 输出 webdriver / chrome / plugins / 自动化标记 / UA / 时区等检测项，结果同时存到 `window.__cdpSelfCheck`，用于确认注入是否真正生效 |

注入方式：

- **新文档自动注入**（推荐）：`Page.addScriptToEvaluateOnNewDocument`，由内核在文档创建后、页面脚本前执行，刷新与跳转后持续生效。**只对已注册的那个标签有效**。
- **当前页面立即执行**：`Runtime.evaluate`，立即生效但刷新后失效；页面检测脚本若已先行读取指纹，再改已经来不及。
- **自动跟随新标签**：browser 级 WS 上开启 `Target.setDiscoverTargets`，对每个新 page target 自动 attach 并注入，解决"新标签不继承"的问题。**JS 类脚本只对随后打开的标签生效，开启时已加载的页面需手动刷新或单独注入**；CDP 命令类（如 `Emulation.*`）attach 后立即生效。实例停止时自动关闭守护。

范围选择：**标签范围**可选单个标签或实例内全部标签；**实例范围**可选当前实例或所有运行实例（批量注入，逐个下发并汇总结果，跨实例时自动按各实例的全部标签注入）。

自定义脚本保存在**目标实例所在主机**的 `DATA_DIR/inject_scripts.json`（可用 `DATA_DIR` 环境变量改路径），容器重建不丢；内置脚本只读不可覆盖。脚本列表、保存、删除均跟随当前选中的目标实例切换到对应主机。多主机场景下，注入请求经 `/remote/{host_id}/...` 转发到目标主机，脚本定义随请求体一起发送，目标主机不必先导入脚本库。

自动跟随状态与注入记录属于**运行态**：manager 重启或实例停止后不会恢复（CDP identifier 在实例销毁后也已失效），需重新开启自动跟随；这不影响已持久化的自定义脚本库。

新增 API（均需 API_KEY）：

```
GET    /api/scripts                          列出内置 + 自定义脚本
POST   /api/scripts                          保存自定义脚本
DELETE /api/scripts/{script_id}              删除自定义脚本
POST   /api/instance/{sid}/inject            注入（script_id/code、mode、target_id 或 all_targets）
GET    /api/instance/{sid}/injections        查看实例注入记录
DELETE /api/instance/{sid}/injections/{id}   撤销持久注入
POST   /api/instance/{sid}/watch             开启自动跟随（body: {"scripts": ["id"]}）
GET    /api/instance/{sid}/watch             查询自动跟随状态
DELETE /api/instance/{sid}/watch             关闭自动跟随
```

**能力边界**：CDP 只能改页面 JS 可见层。TLS/JA3 与 HTTP/2 SETTINGS 指纹由 Chromium 网络栈决定，JS 注入无法触及；`--remote-debugging-port` 特征属于网络层，页面 JS 也无法直接读取。反调试脚本可能干扰目标站点自身逻辑，请按需选择，不要默认全开。

### 用户目录说明

新建实例弹窗中可选三种模式：

| 模式 | 数据存储 | 停止实例后 | 适用场景 |
|---|---|---|---|
| 临时目录 | 容器内 `/tmp/cdp-profile` | 数据随容器删除 | 日常自动化，不需登录态 |
| 新建持久目录 | Docker Volume `cdp-profile-*` | 数据保留 | 需要保留 Cookie / 登录态 |
| 复用已有持久目录 | 挂载同名 Volume | 数据保留并复用 | 下次继续上次的登录状态 |

持久目录在面板左侧「持久用户目录」区列出。被运行中实例占用的目录显示「使用中 ↗」，**点它可直接跳到占用它的那个实例**（自动切到对应主机筛选、展开分组并选中滚动定位），此时不能删除；停止实例后可点「删除」永久清除。新建/复用持久目录时，面板与后端都会实时检查该目录是否已被其它运行中实例占用，有占用则拦下并提示先停实例——避免两个 Chrome 同时挂同一个 `user-data-dir` 导致 SingletonLock 冲突、Cookie/SQLite 写坏。

**多主机**：左侧「持久用户目录」同时列出本机与各远端主机的目录，排序与实例列表一致（本机在前、远端在后，各自按创建时间倒序），并跟随顶部主机筛选器；远端条目带主机名徽标，标题可点击折叠/展开（状态刷新后保持）。远端目录每 60 秒独立刷新一次，单台离线不影响其他主机，也不会拖慢 10 秒的实例轮询；某台拉取失败会明确标注「目录无法获取（离线/未授权）」，不再误显示成「暂无持久目录」。**任何实例的持久目录占用发生变化都会立刻刷新对应主机的目录**——面板在每次实例列表更新时对比「持久目录 → 实例」占用快照，只刷新占用真正变化的那台主机（不碰其它主机，也不必等 60 秒），覆盖面板操作、远端主机自己操作、以及定时轮询发现的外部变化等所有来源，「使用中 ↗」即时出现或消失；创建/停止/批量停止后就地主动刷新作为即时兜底。占用状态还会用本机已加载的远端实例表反查补全，避免远端接口短暂滞后导致漏显示。点远端目录的「删除」会通过本机 `/remote/<主机>/profile/<名字>` 代理删除**那台主机上**的卷（确认框会标明远端主机），而非本机同名目录；删除前会实时拉取那台主机的 `/api/profiles` 复核 `used_by`，若已有实例占用则拦下并提示先停实例（避免 60 秒列表缓存过期导致误判），后端删除接口本身也会再挡一道 409。

**确认弹窗**：面板上所有需要确认的操作（删除主机、吊销令牌、删除持久目录、重置分享链接、更新镜像等）统一用网页内弹窗，不再弹浏览器原生 `confirm`——风格与面板一致、危险操作按钮标红，支持 Esc 取消 / Enter 确定。

**导入远端目录到本机**：每个远端目录条目都有「导入」按钮，点开后本机目录名默认沿用远端名字，若本机已有同名目录会检测并提示改名。确认后本机通过 `/profile/import` 从远端主机拉取卷数据（走本机 `/remote/<主机>` 代理，远端密钥由服务端配置提供），在本机新建一个带正确 label 的卷并解包，随后即可在本机「复用已有持久目录」里启动。迁移前需先在远端**停掉占用该目录的实例**（导出端会拒绝导出被占用的目录）。卷名与 label 按本机 `MANAGER_ID` 重建，所以两台机器的 manager ID 不同也能正常导入。

导入/手动迁移的本质都是搬家整个卷（卷即 Chrome 的 `--user-data-dir`，登录态 Cookie 存在其中的 SQLite 里）。注意必须整目录搬（解密密钥在根目录的 `Local State`，缺了它 Cookie 解不开），Chrome 版本尽量一致，且不能两台机器同时用同一份 profile。若不用面板导入，也可手动：远端停实例 → 打包卷 → 传到本机 → 本机先建同名持久实例让系统建好带正确 label 的卷并停掉 → 解包覆盖进该卷 → 本机点「复用已有目录」启动。

API（均需 API_KEY，与面板其它写操作一致）：

```bash
# 导出持久目录为 tar（远端被实例占用时返回 409）
curl -H 'X-API-Key: xxx' http://远端IP:8000/profile/shop-account/export -o profile.tar

# 从远端导入到本机（name 为本机新目录名）
curl -X POST http://本机IP:8000/profile/import \
  -H 'X-API-Key: xxx' -H 'Content-Type: application/json' \
  -d '{"host":"remote-1","source_name":"shop-account","name":"shop-account"}'

# 新建持久目录实例（完整内核）
curl -X POST http://你的IP:8000/instance/new \
  -H 'Content-Type: application/json' \
  -d '{"profile_mode":"persistent","profile_name":"shop-account","browser_mode":"full"}'

# 新建老无头实例（不分配 VNC/noVNC 端口，身份由 manager 自动伪装）
curl -X POST http://你的IP:8000/instance/new \
  -H 'Content-Type: application/json' \
  -d '{"browser_mode":"headless"}'

# 新建新无头实例（完整 Chrome --headless=new，身份同样由 manager 伪装）
curl -X POST http://你的IP:8000/instance/new \
  -H 'Content-Type: application/json' \
  -d '{"browser_mode":"headless-new"}'

# 用 pydoll 启动器起一个新无头实例（镜像需支持 pydoll；其余参数与上面完全一致）
curl -X POST http://你的IP:8000/instance/new \
  -H 'Content-Type: application/json' \
  -d '{"browser_mode":"headless-new","browser_launcher":"pydoll"}'

# 启动层伪装（WebRTC 防泄漏 + DNT + zh-CN 语言偏好）：与启动器无关，两种都可开
curl -X POST http://你的IP:8000/instance/new \
  -H 'Content-Type: application/json' \
  -d '{"browser_mode":"headless-new","browser_stealth":true}'

# 列出所有持久目录
curl http://你的IP:8000/api/profiles

# 删除持久目录（需先停止使用它的实例）
curl -X DELETE http://你的IP:8000/profile/shop-account
```

面板抓屏用到的 CDP 代理接口（标签 id 从 `/api/instance/{sid}/targets` 获取）：

```bash
# 列出标签页
curl http://你的IP:8000/api/instance/{sid}/targets

# 新建标签（面板用此接口代理，浏览器 JS 不直接访问 CDP 端口）
curl -X POST http://你的IP:8000/api/instance/{sid}/targets \
  -H 'Content-Type: application/json' \
  -d '{"url":"https://example.com"}'

# 下发 CDP 命令
curl -X POST http://你的IP:8000/api/instance/{sid}/cmd \
  -H 'Content-Type: application/json' \
  -d '{"target_id":"标签ID","method":"Page.navigate","params":{"url":"https://example.com"}}'

# 查看 manager 全局运行日志（访问日志、异常堆栈；面板顶栏「运行日志」直接查看）
# 默认读取 manager 容器自身的 stdout/stderr，非容器环境自动回退到进程内存日志
curl http://你的IP:8000/api/logs/global?tail=300

# 查看某个 browser 实例容器的日志与退出码（排障用，面板不展示）
curl http://你的IP:8000/api/instance/{sid}/logs?tail=200

# 深入诊断：容器内进程 / 动态库 / 关键日志检查
# chrome 报错已改为输出到 stdout，直接用上面的 /logs 接口即可；
# 这个接口用于进一步查动态库缺失、进程状态等启动期问题。
curl http://你的IP:8000/api/instance/{sid}/diag
```

> 面板顶栏的「运行日志」是滑动开关：打开后日志抽屉从右侧滑出，与画面并排显示；
> 关上后抽屉收起、画面占满。日志为 manager 全局记录，每 10 秒自动刷新，不再有单实例来源切换。
> 抽屉只承载运行日志；点详情栏「开发者工具」或按 `D` 会打开同屏整合页 `/devtools`（左侧画面 + 右侧原生 DevTools，F12 同款）。
> 打开前会自动把目标标签切到前台，避免连到后台冻结标签显示「此标签页不活跃」、Network 抓不到请求。

## 部署（推荐 Docker Compose）

### 首次部署（5 分钟，复制粘贴即可）

**首次部署不要跑 `upgrade.sh`**——那个脚本是给「已有 manager 要换版本」用的，会按确认流程删除旧 browser 容器。首次部署按下面顺序：

```bash
# 1) 前置条件：Docker 24+ / Compose v2，且 /var/run/docker.sock 可读
docker version --format '{{.Server.Version}}' && docker compose version
# 2) 能拉到 GHCR 镜像（私有仓库先 docker login ghcr.io）
docker pull ghcr.io/forallcodesouls/cdp-browser-manager:latest
# 3) 复制仓库里的 docker-compose.yml，按需设 API_KEY 与 BROWSER_PORTS_BIND，见下方示例
# 4) 拉取 + 启动
docker compose pull && docker compose up -d
# 5) 验证：返回 {"ok":true} 才算起来（DATA_DIR 不可写 / Docker 不通会 503）
curl -fsS http://127.0.0.1:8000/api/health
```

然后浏览器打开 `http://你的IP:8000`，点「新建实例」，卡片 CDP 徽章应在 15 秒内变为「CDP 已就绪」。**对外暴露前请务必设 `API_KEY` 并把 8000 绑定到可信网络**，默认留空是免鉴权、只适合内网隔离环境。

项目根目录已附带 `docker-compose.yml`（完整版还含 `AUTO_PULL_IMAGES`、`AUTO_UPDATE_INTERVAL_HOURS`、`PUBLIC_HOST` 与健康检查，以仓库内文件为准）。**多主机部署时下面这几个远程相关配置必须带上**：

```yaml
services:
  cdp-manager:
    image: ghcr.io/forallcodesouls/cdp-browser-manager:latest
    container_name: cdp-manager
    restart: unless-stopped
    ports:
      - "8000:8000"
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock
      # 关键：面板里添加的远程主机、本机生成的接入令牌都持久化在这里。
      # 控制端 A 存「远程主机列表」，被控端 B 存「接入令牌」，两端都要挂这一行，
      # 否则容器重建后远程接入关系全部丢失。
      - ./manager-data:/app/data
    environment:
      BROWSER_IMAGE_FULL: ghcr.io/forallcodesouls/cdp-browser-full:latest
      BROWSER_IMAGE_HEADLESS: ghcr.io/forallcodesouls/cdp-browser-headless:latest
      # 可选：本机管理 API 密钥（设置后打开面板需输入一次）
      # API_KEY: ${API_KEY:-}
      # 可选：环境变量方式接入远端主机。更推荐用面板「远程」按钮互连，无需改这里。
      # REMOTE_HOSTS: '[{"id":"b","name":"主机B","base":"https://b.example.com","key":"B主机的API_KEY"}]'
      # 也支持简易格式：b|主机B|https://b.example.com|B主机的API_KEY;c|主机C|http://10.0.0.2:8000|
      # REMOTE_HOSTS: ${REMOTE_HOSTS:-}
      # 可选调优：抓屏帧上限（CAST_KEEPALIVE_SEC 仅作旧客户端兜底，新面板用快/标准/省档位）
      # CAST_MAX_WIDTH: "1920"
      # CAST_MAX_HEIGHT: "1080"

  # 占位服务：让 docker compose pull 能同时更新两份 browser 大镜像
  cdp-browser-full-image:
    image: ghcr.io/forallcodesouls/cdp-browser-full:latest
    profiles: ["no-auto-start"]

  cdp-browser-headless-image:
    image: ghcr.io/forallcodesouls/cdp-browser-headless:latest
    profiles: ["no-auto-start"]
```

> 两个占位服务带 profile，不会被 `docker compose up -d` 启动，只用于让 `docker compose --profile no-auto-start pull` 把两份 browser 镜像一并更新。`upgrade.sh` 已带上该参数。
>
> **用 Dockge / 面板更新时**：这类面板的「更新」通常只拉 manager、跳过带 profile 的占位服务，导致浏览器镜像一直是旧的（典型症状：容器 `restarting` / `exit 127`、端口全 null）。本版本已内置**定时自动更新**兜底：manager 每 6 小时自动检查一次浏览器镜像，仅当**无任何运行实例**时才拉取更新（避免打断在用浏览器）；启动后也会先做一次检查。设置页会显示「每 6 小时检查一次 / 上次检查结果 / 下次检查时间」，接口为 `GET /api/images/auto-status`。镜像更新后需停止并重建实例才会用上新镜像。若不想自动更新，设 `AUTO_PULL_IMAGES=0`；改间隔设 `AUTO_UPDATE_INTERVAL_HOURS`（小时，最小 1）。
>
> **两种手动按钮**：设置里另有「立即更新（仅在无实例运行时）」和「强制拉取镜像（手动，可跨运行中实例）」。前者先检查运行实例数，有实例时直接拒绝并提示先停止（后端同样做 409 拦截，双保险）；后者不管有无实例都拉取，但不会应用到已运行实例，需重建才生效。定时自动更新与「立即更新」遵循同一规则：有实例就跳过、写日志，下轮无实例时自动补上。
>
> **更新红点**：顶栏「⚙ 设置」按钮上的红点表示本地浏览器镜像落后于 GHCR 最新版本（对比镜像摘要，`GET /api/images/status`）；点开设置可看到是完整内核还是无头内核有更新。为避免误报，后端对远端摘要做**三次采样取多数**（至少两次一致才算确认），本地缺镜像不算「有更新」，红点与设置面板共用同一缓存数据源。检测无法确认时（GHCR 多节点/CDN 抖动）显示为「检测中」，沿用上一轮结论且用短缓存尽快重试，**不会把"没检测准"误显示成"已是最新"或让状态来回横跳**。红点每 5 分钟自动刷新，确认后缓存 10 分钟，无法连接 GHCR 时不亮红点。
>
> **浏览器跟随官网自动更新（PR 闸门）**：`.github/workflows/chrome-auto-update.yml` 每天检查 [Chrome for Testing 官方稳定版](https://googlechromelabs.github.io/chrome-for-testing/)，发现新版本且 linux64 的 `chrome` 与 `chrome-headless-shell` 都可下载时，**自动创建分支并开 Pull Request**（不再直接提交 main），人工审阅合并后才触发 `docker-build.yml` 重建 full/headless 镜像。合并前建议核对：官网确为 Stable、CI 构建通过（历史上 bookworm-slim 漂移出过动态库兼容问题）、合并后镜像会同时打 `:latest` 与 `:<CHROME_VERSION>` 版本化 tag 便于回滚。脚本对 Dockerfile 的 `ARG CHROME_VERSION` 锚点做了 fail-fast 校验，锚点缺失/多行会明确报错退出，不会静默失效。**构建时 full 与 headless 分别读取各自 Dockerfile 的 `CHROME_VERSION` 打版本化 tag**（两个输出各自 fail-fast），因此两个内核版本允许不一致、各自升级不会把 tag 打到对方的版本号上；与「架构」章节「需要单独升级某个内核就只改对应文件」一致。
>
> **manager 依赖下限（2026-12 收紧）**：`requirements.txt` 把 `jinja2` 下限提到 **3.1.4**（修复 CVE-2024-22195 / CVE-2024-34064，xmlattr 属性注入 XSS）；`uvicorn` 下限提到 **0.35**、`websockets` 下限提到 **13**，且 manager 启动命令显式加 `--ws websockets-sansio`——uvicorn 0.35 起才有 websockets SansIO 实现（该实现要求 websockets≥13），否则旧 uvicorn 搭 websockets 15 会触发已移除的 legacy API，导致 `/ws/cast`、`/ws/state`、DevTools 代理整体失效。
>
> **供应链固化（2026-12 第二批加固）**：三份 Dockerfile 的基础镜像固定为 `debian:bookworm-slim@sha256:e67eeead736ff7bbe258ef088bff683635c561b1fcfefad0806c1df4ab49ce0e`（digest pin，构建可复现）；manager 镜像实际按 **`requirements.lock`** 精确安装依赖（`requirements.txt` 仅作宽松上界，两者改动需同步提交并重新生成 lock）；full/headless 浏览器镜像在 `:latest` 之外按 Chrome 版本追加版本化 tag（如 `:158.0.8127.91`），升级回滚有明确目标；CI 的第三方 Action 全部固定到 commit SHA；新增 `.dockerignore`，本地密钥数据（`app/data/`、`manager-data/` 等）不再进入镜像层。不经 Docker 裸跑时，请用 `pip install --require-hashes -r requirements.lock` 与镜像保持一致。
>
> **依赖完整性校验（R3-06）**：`requirements.lock` 的 23 个包共附 570 条 PyPI 发布的 sha256（`--hash=sha256:…`，逐包覆盖 wheel + sdist 全部发布文件），Dockerfile.manager 用 `pip install --require-hashes -r requirements.lock` 安装——版本与文件字节双重校验，可拦截依赖投毒 / 替换。已实测 23 个包在 Python 3.11 目标平台下带 hash 全部可装。新增或升级依赖时必须**同步刷新对应哈希**，否则 `--require-hashes` 会直接拒绝安装（这是刻意的 fail-fast，不要把哈希删掉绕过）。另注意：带 `--hash` 的 lock 会让 pip **隐式进入 `--require-hashes` 模式**，因此不能在同一条 `pip install` 里再拼一个无 hash 的包（CI 的 `httpx` 已因此拆成单独一步安装）。
>
> **部署前人工复核 digest**：基础镜像的 digest pin 固定的是**基础层**，不保证 registry 永久保留该清单；构建/部署前建议在本机执行一次 `docker buildx imagetools inspect debian:bookworm-slim@sha256:e67eeead736ff7bbe258ef088bff683635c561b1fcfefad0806c1df4ab49ce0e` 确认该清单仍可取、且为多架构 index（本次编写时受网络限制未能实时连 Docker Hub 核验，故列为部署时人工确认项）。另需注意：digest 固定只覆盖基础层，Dockerfile 里的 `apt-get install` 仍从当前 Debian 仓库取包，**系统包版本会随时间漂移**；当前加固已达成「基础层 + Python 依赖 + Action + Chrome 版本」可复现，若要连 apt 包也完全锁定，需自建并固定一个内部基础镜像。
>
> **CI 构建竞态**：推送代码后 GHCR 上的 `latest` 要等 GitHub Actions 跑完才会切换。若在这之前更新镜像，`pull` 会成功但拉到的是**上一版**镜像。现在拉取后会复核本地/远端摘要，发现不一致会在设置里明确提示“拉到旧版本”，并记为待重试状态，定时自动更新下一轮会再试；手动更新则需等 CI 结束后再拉一次。看到该提示时删除旧实例重建即可用上新版本。
>
> **内置连接自测**：设置里的「运行自测」用官方 CDP WebSocket 协议在**临时创建**的有头 / 老无头 / 新无头实例上跑一组用例（HTTP 探测、WebSocket 握手、JS 同步/异步求值、导航与刷新、页面源码 `outerHTML`、DOM 节点源码 `getOuterHTML`、盒模型、资源树、控制台事件、视口与布局尺寸、性能指标、Cookie 写入/读取/列举/清理、存储配额、鼠标点击、键盘输入、文本插入、截图并校验 PNG 文件头、抓屏帧、多标签页、UA 读取、身份无 HeadlessChrome、`navigator.webdriver` 已隐藏）。
> 自测**串行**跑有头 → 老无头 → 新无头三个临时实例；过程中画面区会**依次挂载被测浏览器**供你直观确认三种都真的启动了（每种跑完多停留约 6 秒展示），结束后自动切回你原来选中的实例。结果以**「完整内核 / 老无头 / 新无头」三栏卡片**呈现，每跑完一种即填充对应卡片，不必等全部结束；详细过程同时写入「运行日志」。测试实例用完即销毁，不影响你正在运行的实例。接口为 `POST /api/selftest/run` 与 `GET /api/selftest/status`。
>
> 兼容旧部署：如果仍只设置了 `BROWSER_IMAGE`，它会被当作 full 镜像使用；headless 镜像始终读 `BROWSER_IMAGE_HEADLESS`。建议尽快换成上面两个新变量。

在 `docker-compose.yml` 所在目录执行。**推荐直接用一键升级脚本**（含代码版本检查、镜像 digest 快照、拉取镜像、确认后清理旧容器、重建、校验）：

```bash
MANAGER_ID=你的部署ID bash upgrade.sh                    # 交互终端：列出容器后输入 y 确认
MANAGER_ID=你的部署ID CONFIRM=1 bash upgrade.sh          # 非交互/CI：显式确认（--yes 参数等价）
# 也可用参数形式：bash upgrade.sh 你的部署ID --yes
```

> **升级前请手动 `git pull`**：`upgrade.sh` 不再自行拉取代码，也不会在运行中更新自身。脚本启动时只读比较本地 HEAD 与上游跟踪分支（`@{u}` 为上次 fetch 时的远端状态）；本地落后会提示并退出。请先审阅变更、手动 `git pull`，再运行脚本。
>
> **MANAGER_ID 必须显式传入**：脚本取消了原来的 `default` 回退，取不到就报错退出，避免多部署时误删别的容器。可用 `docker compose exec -T cdp-manager printenv MANAGER_ID` 查询当前值。
>
> **删容器前会先确认**：脚本只读列出目标容器的 ID/名称/状态；存在运行中容器时明确告警（活跃 CDP 会话会断开、临时目录实例数据会丢失，持久目录 Volume 保留）。交互终端默认需输入 `y`；非交互环境未带 `CONFIRM=1`/`--yes` 时不会删任何容器，直接退出。
>
> **回滚**：升级前脚本会在 `./manager-data/rollback-<时间戳>.txt` 保存当前镜像摘要与可直接复制的 `docker tag <旧digest> <仓库>:<标签>` 命令（默认保留最近 5 份，`ROLLBACK_KEEP=N` 可调整）。回滚时执行快照里的 `docker tag` 命令，再 `docker compose up -d --remove-orphans` 并重建实例。
>
> **回滚优先用版本化 tag，而非 digest 快照**：快照里的 `docker tag <repo>@<digest> <repo>:<tag>` 只在**本机仍缓存着旧 digest 的镜像层**时可用；若做过 `docker image prune -a`、换过机器或旧层已被回收，这条命令会因本地找不到该 digest 而失败。更稳的做法是直接拉 GHCR 上的版本化 tag 并改 compose 指向它，例如从 158.0.8127.107 退回 .91：
> ```bash
> docker pull ghcr.io/forallcodesouls/cdp-browser-full:158.0.8127.91
> docker pull ghcr.io/forallcodesouls/cdp-browser-headless:158.0.8127.91
> # 把 compose 里 BROWSER_IMAGE_FULL / BROWSER_IMAGE_HEADLESS 改为上面的 :158.0.8127.91 tag
> docker compose up -d --remove-orphans
> ```
> 注意 **manager 镜像没有版本化 tag**（CI 只对 full/headless 打版本 tag，manager 只有 `:latest`），所以 manager 回滚只能靠 digest 快照或手工 `docker pull <旧digest>`——这一点比浏览器镜像更依赖本地缓存，回滚 manager 前请确认快照文件与对应镜像层还在。
>
> **回滚窗口**：digest 回滚改的是本地 `:latest` 指向；若 `AUTO_PULL_IMAGES=1`（默认），定时自动更新会在下个周期把 `:latest` 重新覆盖成远端最新版，回滚因此只能维持一个检查周期。需要长期停在旧版本时，二选一：设 `AUTO_PULL_IMAGES=0` 关闭自动拉取，或把 compose 里的 `BROWSER_IMAGE_FULL` / `BROWSER_IMAGE_HEADLESS` 直接指向版本化 tag（如 `ghcr.io/forallcodesouls/cdp-browser-full:158.0.8127.91`）——后者不受 `latest` 漂移影响，是更稳的回滚目标。
>
> **从 581640e 或更早版本升级时的三个「看似坏了」的正常变化**：① **依赖版本跳变**——旧版本没有 `requirements.lock`、用宽松上界按安装日期取版本，升级后会精确锁到 lock 里的版本（fastapi 0.163 / starlette 0.52 / websockets 15 / uvicorn 0.55）；跨小版本后部分写接口对非法 JSON 从 500 改为 400（预期改善，不是回归）。升级前可 `pip freeze` 留档比对，异常先看 `LOG_LEVEL=DEBUG`。② **浏览器端口默认绑回环**——`BROWSER_PORTS_BIND` 默认从「全网卡」改为 `127.0.0.1`，经面板代理访问无感，但**直连宿主 9222 / VNC 的外部脚本或监控会突然连不上**；确需直连须显式设 `BROWSER_PORTS_BIND=0.0.0.0`（并自行做网络隔离），且**已存在的旧实例要删掉重建**才会采用新绑定（端口映射在创建时确定）。③ **端口 flock 锁**——新版 manager 启动会抢 `DATA_DIR/port_<端口>.lock`；若同一数据卷上已有第二个 manager，新实例会启动即退出，叠加 `restart: unless-stopped` 会反复重启刷日志，但 `docker logs` 里有直白的「端口已被占用，可能是另一个 manager 实例在运行」提示。遇到先查 `docker ps` 是否有遗留/重复的 manager，不要误判为管理器损坏。

等价的手动命令（同样请先确认 `MANAGER_ID` 并核对容器列表）。**优先使用 `upgrade.sh` 的交互确认**；下面特意拆成两段，防止整段复制粘贴时把删除命令一起执行。

第一步：拉取镜像并**只读**查看将要删除的容器（无任何副作用）：

```bash
docker compose --profile no-auto-start pull   # 拉取 manager + full/headless 三份镜像（含占位服务）
docker ps -a --filter label=cdp.browser.manager=你的部署ID
```

⛔ **停止点**：逐项核对上面的容器名、运行状态，确认临时目录里的数据已备份或不需要。**下面这段才会真的删除容器**，请单独复制执行：

```bash
IDS=$(docker ps -aq --filter label=cdp.browser.manager=你的部署ID)
if [ -n "$IDS" ]; then
    echo "即将删除：$IDS"
    if [ "${CONFIRM:-0}" = "1" ]; then
        echo "$IDS" | xargs -r docker rm -f
    else
        printf "确认删除以上容器？输入 yes 才会执行: "
        read -r REPLY || REPLY=""
        [ "$REPLY" = "yes" ] && echo "$IDS" | xargs -r docker rm -f || echo "已取消，未删除任何容器"
    fi
fi
docker compose up -d            # 后台启动 manager
docker compose ps              # 查看 manager 状态
docker compose logs -f         # 跟踪日志
```

> `CONFIRM=1` 只用于自动化脚本；交互式终端会真的问一次。`xargs -r` 在部分平台语义不同，所以这里显式判空。

停止 manager 是另一个动作（browser 实例会保留），**不要和上面的升级命令放在同一个代码块里**：

```bash
docker compose down
```

> **为什么升级必须删旧容器**：browser 容器一旦创建，就固定使用创建时的镜像和 `start.sh`。只更新镜像、不删容器，旧实例仍跑旧代码（典型症状：画面能开但 CDP 连不上、切换实例画面不变）。`upgrade.sh` 已包含这一步，但会在删除前要求确认。

访问面板：

```
http://你的IP:8000
```

> 停止 manager 后 browser 容器仍会保留；需要彻底清理时执行 `docker ps -a --filter label=cdp.browser.manager` 查看，再逐个 `docker rm -f`。

若不用 Compose，等价的 `docker run` 命令：

```bash
docker run -d \
  --name cdp-manager \
  --restart unless-stopped \
  -p 8000:8000 \
  -v /var/run/docker.sock:/var/run/docker.sock \
  -e BROWSER_IMAGE_FULL=ghcr.io/forallcodesouls/cdp-browser-full:latest \
  -e BROWSER_IMAGE_HEADLESS=ghcr.io/forallcodesouls/cdp-browser-headless:latest \
  ghcr.io/forallcodesouls/cdp-browser-manager:latest
```

## 二进制部署（无 Docker / 无外网服务器）

前面的 Docker Compose 方式需要目标机能跑 Docker、且能拉取 GHCR 镜像。对于**没有 Docker**、或**完全无法访问外网**的服务器，可用二进制方式：manager 打包成一个自包含可执行程序（免装 Python / pip），浏览器内核单独下载后离线带入，或在程序内下载。

### 两种运行后端

用环境变量 `RUNTIME_BACKEND` 选择（默认 `docker`，与前面的部署完全一致）：

| 后端 | 值 | manager 如何开浏览器 | 适用 |
|---|---|---|---|
| Docker（默认） | `docker` | 通过 Docker API 创建 browser 容器 | 有 Docker、能拉镜像，功能最全（含 VNC） |
| 本地进程 | `local` | 直接在本机拉起 Chrome 进程，无需 Docker | 无 Docker / 无外网的服务器、二进制部署 |

本地进程后端的关键适配：每个实例分配一个独立回环 IP（`127.0.0.x`），用内置纯 Python TCP 转发器把 `<回环IP>:9222` 转发到 Chrome 真实监听的调试端口。因此抓屏、CDP 代理、DevTools、noVNC 等所有访问路径与 Docker 模式**完全一致**，面板无需改动。实例元数据写 `DATA_DIR/local_instances.json`，manager 重启后按 pid 存活探测恢复。

> **本地模式的能力边界（诚实说明）**：
> - 默认建议用 **headless-new / headless** 内核——只需一个 Chrome 可执行文件，不依赖 X11，最省事。
> - **full 内核**需要 X 显示：本机装有 `Xvfb` 时会自动起一个虚拟屏；没有 Xvfb 且未设 `DISPLAY` 时会明确报错提示改用 headless-new 或安装 xvfb。VNC / noVNC 端口转发在对应服务存在时才可用；**CDP 抓屏始终可用**，这才是本地模式的主画面方式。
> - 本地模式的「持久目录」落在 `DATA_DIR/local_profiles/<名字>`（不再是 Docker Volume），跨实例独占检查、导入导出语义与 Docker 模式一致。
> - `browser_launcher=pydoll` 在本地模式退化为 `chrome` 直接启动（同一二进制，行为等价）。

### 第 1 步：准备二进制程序

在**联网的构建机**上（需 Python 3.11+）：

```bash
# 安装打包依赖（一次性）
python3 -m pip install -r requirements.txt pyinstaller

# 只打 manager（推荐离线分发：内核另行携带）
bash build_binary.sh

# 或：连内核一起打进包（构建机需能访问外网）
bash build_binary.sh --with-core headless        # 无头内核（推荐）
bash build_binary.sh --with-core full            # 完整内核
bash build_binary.sh --with-core headless --version 159.0.8154.59 --sha256 <官方zip的sha256>
```

产物在 `dist-bundle/cdp-manager-<系统>-<架构>/`，内含 `cdp-manager`（Windows 为 `.exe`）、`browsers/`（内核，若打了）、`browser_fetch.py`、`start.sh` 等。把整个目录拷到目标服务器即可，目标机**无需 Python、无需 Docker**。

> `build_binary.sh` 的产物是 onedir 目录（不是单文件）：启动快、内核和 `data/` 都放在同级目录，天然持久化。数据目录默认 `<可执行文件同级>/data`，可用 `DATA_DIR` 覆盖。
>
> **体积与内存极简**：`cdp-manager.spec` 默认排除运行期用不到的重型可选依赖（numpy / PIL / cryptography / Cython / rich / pygments / chardet / setuptools / tzdata 与测试组件；保留 docker 需要的 pywin32 核心），非 Windows 平台自动 strip；Docker SDK 改为惰性加载，`RUNTIME_BACKEND=local` 启动不导入（少约 14MB 常驻）。本机 Windows 实测：onedir **96MB → 33MB**（-66%），启动后常驻 **76MB → 60MB**（WorkingSet）。需要再压可加 `--upx`（`PYINSTALLER_UPX=1`，默认关闭——压缩后易被杀软误报且首启变慢）。

### 第 2 步：准备浏览器内核（两种方式二选一）

内核是几十到几百 MB 的 Chrome for Testing，来自 Google 官方。有两种带到无外网服务器的办法：

**方式 A — 联网机离线下载，拷到目标机导入**

```bash
# 联网机：下载内核 zip（HEADLESS 用 --mode headless）
python browser_fetch.py download --mode headless --out ./browser-bin
# 校验并记下 sha256（目标机可复核）
python browser_fetch.py sha256 ./browser-bin/.cache/headless-<版本>-linux64.zip

# 把 zip 拷到目标机，例如 /opt/cdp/browsers/ 下，然后导入：
python browser_fetch.py import /opt/cdp/chrome.zip \
  --mode headless --version <版本> --out /opt/cdp/browsers \
  --sha256 <上一步的sha256>
```

`import` 与 `download` 用**同一套版本化目录约定**：`<out>/<mode>/<版本>/...`，导入后 manager 自动发现。解压带路径穿越防护、跳过符号链接、原子落盘；SHA256 不一致直接拒绝。

**方式 B — 在程序内下载（目标机可达内网镜像源 / 官方源）**

manager 提供 `POST /api/runtime/browser/install`，body：`{"action":"download","mode":"headless","url":"https://内网镜像/chrome.zip","version":"159.0.8154.59","sha256":"..."}`。`url` 可指向内网镜像（必须是 `https://`，防 SSRF）；不传 `url` 则从 Chrome for Testing 官方源取 Stable 版。也支持 `{"action":"import","mode":"headless","version":"...","zip_path":"/绝对路径/chrome.zip"}` 让程序代替命令行做离线导入（调用时带 `API_KEY` 的话同样需要密钥）。内核管理目前通过这个接口或 `browser_fetch.py` 命令行完成，没有单独的面板菜单。

> 完全无外网、也没有联网构建机时，需要先在有网的另一台机器用方式 A 下载，再经内网介质（U 盘 / 内网文件服务器）拷入——这是无法访问外网的服务器的通用落地路径。

### 第 3 步：运行

```bash
cd dist-bundle/cdp-manager-<系统>-<架构>

# 本地进程模式启动
export RUNTIME_BACKEND=local
export LOCAL_BROWSER_DIR=./browsers          # 内核目录（与 browser_fetch 的 --out 一致）
export DATA_DIR=./data                       # 可选，默认就是同级 ./data
export API_KEY=你的密钥                        # 对外暴露时务必设置
./cdp-manager                                # Windows: cdp-manager.exe
```

浏览器打开 `http://服务器IP:8000`，点「新建实例」选 headless-new，卡片 CDP 徽章应变为「CDP 已就绪」。`GET /api/health` 在 local 模式下不检查 Docker，只校验数据目录可写与面板存活；内核缺失时以 `warnings` 字段提示而非阻断启动。`GET /api/runtime/status` 返回当前后端、内核发现情况与本地实例数，便于核对。

> 二进制程序监听地址 / 端口用 `HOST` / `PORT` 环境变量（默认 `0.0.0.0:8000`）。若目标机 uvicorn/websockets 版本较旧导致 WS 异常，可设 `WS_DRIVER=auto` 回退默认实现。

### 与 Docker 方式的能力对照

| 能力 | Docker Compose | 二进制 + local |
|---|---|---|
| 需要 Docker | 是 | 否 |
| 需要外网 | 首次拉镜像需要 | 不需要（内核离线带入） |
| headless / headless-new | 支持 | 支持（推荐） |
| full + VNC 整窗 | 支持（镜像自带 Xvfb/VNC） | 需本机 Xvfb；否则用 CDP 抓屏 |
| CDP 抓屏 / DevTools / 抓包 / 注入 | 支持 | 完全一致 |
| 多主机 / 鉴权 / 分享 / 审计 / 备份 | 支持 | 完全一致 |
| 自动更新浏览器镜像 | 支持 | 改用 `browser_fetch.py download` 更新内核目录 |
| 平台 | 仅 x86_64 镜像 | 跟随内核架构（见上文平台支持说明） |

## 外部调用

每个实例都暴露标准的 Chrome DevTools Protocol（CDP）端点，任何实现 CDP 客户端的库都可以直接连接，无需针对本项目做适配。

连接信息从面板的实例详情里复制「CDP」地址，包含两部分：

- **HTTP 地址**：如 `https://你的域名/9222`，用于发现目标和读取元信息
  - `GET /json/version` —— 浏览器版本，以及 `webSocketDebuggerUrl`
  - `GET /json/list` —— 当前标签页列表，含每个页面的 `id` 与 `webSocketDebuggerUrl`
- **WebSocket 地址**：如 `wss://你的域名/9222/devtools/browser/...`（浏览器级）或 `wss://你的域名/9222/devtools/page/<id>`（页面级），连接后按 CDP 协议发送 `Page.navigate`、`Runtime.evaluate` 等命令即可。

**CDP 走 manager 同源代理**：面板显示的 CDP 地址是 `域名/端口`（不是 `域名:端口`）。manager 按路径里的端口找到对应实例，从容器内网访问真实 CDP，并把响应里的 WebSocket 地址改写成同源 `wss://...`。这样做的原因是反向代理通常只把 443 转给 manager、不转发浏览器的 CDP 端口，而且 Chrome 会拒绝 Host 非本机地址的直连。因此**只要能打开面板的域名，就能直接用同一域名连接 CDP**，无需暴露任何额外端口，也不必改动反向代理配置。直连宿主机 `http://IP:9222` 在宿主机本地仍可用。

三种方式的 CDP 端口与协议完全一致，连接代码不需要区分；无头实例只是不提供 VNC/noVNC 端口。

**VNC 画面同样走 manager 同源代理**：面板里 VNC 模式加载的是 `https://你的域名/<noVNC端口>/vnc_lite.html?...&path=<端口>/websockify`。manager 按路径里的端口找到对应实例，静态资源从容器内网 `:6080` 读取，WebSocket 通过 `/<端口>/websockify` 二进制透传到容器的 websockify。因此 VNC 和 CDP、抓屏一样，**共用面板域名、无需暴露额外端口、无需改反向代理**。抓屏本来就走 manager 的 `/ws/cast` 同源通道，域名下可直接用。若确实需要绕过代理，实例详情里仍保留了 `vnc_direct` / `novnc_direct` 直连地址字段（局域网直连场景）。

端口分配范围：CDP `9222~9322`，VNC `5901~6000`，noVNC `7901~7999`（无头内核只分配 CDP 端口）。页面显示的是宿主机端口，代理路由里的 `9222` / `7901` 就是该端口。

**旧客户端兼容**：同源代理是通过**新增字段**提供的，原有的连接字段格式保持不变，老项目无需任何改动：

| 字段 | 格式（未变） | 说明 |
| --- | --- | --- |
| `cdp_addr` | `主机:端口` | 如 `192.168.1.10:9222` |
| `cdp_http` | `http://主机:端口` | 直连式 CDP HTTP 地址 |
| `vnc_url` / `novnc_url` | `http://主机:端口` | 直连式 VNC/noVNC 地址 |

新版面板另用 `cdp_addr_proxy`、`cdp_http_proxy`、`vnc_url_proxy`、`novnc_url_proxy` 这四个字段访问同源代理（如 `https://域名/9222`）。`vnc_direct` / `novnc_direct` 是 `vnc_url` / `novnc_url` 的直连别名。也就是说：老脚本读旧字段走直连、新面板读新字段走域名代理，**两种方式并存、互不干扰**。宿主机端口映射始终保留，直连 `http://IP:9222` 不受影响。

实例详情栏会**同时列出两种 CDP 地址**（各自带「复制」按钮）：`CDP(域名)` 是同源代理地址，`CDP(直连)` 是旧格式直连地址；只有后端同时提供新旧字段时才显示两行，旧后端仍只显示一行。

详情栏末尾只有**一个画面按钮**，文字和点击都跟着当前画面模式走，不再有下拉或笼统的「画面」主按钮：切到 VNC 模式显示「**VNC画面 ↗**」、点它打开 noVNC 页面；切到抓屏模式显示「**抓屏画面 ↗**」、点它打开独立抓屏页。无头实例没有 VNC 服务，模式天然是抓屏，按钮也自然是抓屏画面。

- **VNC画面 ↗**：在新窗口打开该实例的 noVNC 独立网页（`vnc_lite.html` / `vnc.html`，跟随当前画质/缩放设置）。
- **抓屏画面 ↗**：在新窗口打开**独立抓屏页** `/cast?sid=..&tid=..`——纯画面 + 一条简易导航条（标签切换/关闭、地址栏回车跳转、后退/前进/刷新、新标签），鼠标键盘滚轮全部可用，像 `vnc_lite.html` 一样打开即看、不加载管理面板那一堆控件。它走 manager 的 `/ws/cast` 同源通道把帧画到 canvas，密钥与画质/方式/节奏设置从同源 localStorage 自动继承，也支持 URL 上的 `key` 参数（远端面板跳转时透传）。

两种画面**都不共用网页**：VNC画面是 noVNC 自带页面，抓屏画面是 manager 的 `/cast` 页面。实例为远端时，两者都**跳到那台主机自己的面板**（跟「远程」列表里的地址跳转一致，不经本机代理），本机实例用当前面板。

原来的「新窗口打开」在抓屏模式下实际给的是一段 JSON 却叫画面入口，容易误解，已移除；旧的管理页直达参数 `?sid=..&preview=cast` 也一并去掉，改由独立的 `/cast` 页面承担。**「CDP 信息 ↗」在左侧实例列表每项的右上角**（点击新标签打开该实例的 `/json/version`，不会切换当前实例）；VNC 画面由详情栏那个随模式变化的「VNC画面 ↗」按钮打开（快捷链接区已不再放 VNC/noVNC 链接）。实例列表项里的**远端主机徽章**（如 `156.233.226.94 ↗`）也可点击，新标签打开该主机的面板，点它不会切换当前实例。

详情栏第二行是**快捷链接区**，均基于当前实例对应主机的代理地址（远端实例也走代理，不暴露容器内网），点击新标签打开：

- **版本信息** `/json/version`：浏览器版本、协议版本、浏览器级 `webSocketDebuggerUrl`，脚本连接入口。
- **标签列表** `/json/list`：所有标签的 `id` / `url` / 页面级 `webSocketDebuggerUrl`，定位目标页面最常用。
- **协议定义** `/json/protocol`：完整 CDP 协议 JSON，查命令/事件参数用，文件较大、打开会慢。
- **协议文档**：Chrome 官方 CDP 协议站点外链，查协议说明用。
- **复制浏览器 WS**：读取版本信息并一键复制浏览器级 `webSocketDebuggerUrl`；跨源或剪贴板不可用时，会提示从「版本信息」页手动复制。
- **复制当前页 WS**：从 `/json/list` 取当前选中标签的页面级 `webSocketDebuggerUrl`，脚本要操作具体页面时用（与浏览器级 WS 互补）。
- **Python 代码**：点开一个类似 curlconverter 的交互面板——顶部是当前实例的 WS 地址（自动附上面板保存的 `API_KEY`，可手动改/复制），左侧选库，右侧实时生成该库的完整连接代码并一键复制。内置 5 套纯 Python 库：`pydoll`（✅ 已验证，`connect(ws)` 直接吃带 key 的 wss，无 Node/WebDriver）、`websocket-client`（✅ 零依赖裸 CDP）、`Playwright Python`（⚠️ `connect_over_cdp` 对带 key 的路径式 wss 需实测）、`nodriver`（⚠️ 连远程带 key wss 无可靠先例，可能要 SSH 隧道）、`DrissionPage`（⚠️ 只认 host:port、不认带 key 的 wss，需端口转发；商用需授权）。每套代码都带安装命令和注意事项，未验证的库在面板里有明确提示。后端在代理 `/json/*` 时已把 WS 地址改写为外网可连的 `wss://域名/<端口>/devtools/...`，生成代码时自动附 `API_KEY`（如有），不必手动替换内网地址。

左侧实例列表项右上角的「CDP 信息 ↗」打开的是**结构化弹窗**（浏览器 / 协议版本 / User-Agent / V8 / Blink / 浏览器 WS，每项带复制按钮），不再跳原始 JSON；想看 JSON 原文仍可点快捷链接区的「版本信息」。远端主机跨源读取失败时会给出提示，不会白屏。

弹窗里的「浏览器·原始」「UA·原始」来自 `/json/version`，是**浏览器进程写死的原始身份**——CDP 没有任何命令能覆盖它，里面带 `HeadlessChrome` 是必然的，**网站 JS 读不到这个值，不代表伪装失败**。真正反映反爬所见的是新增的「**页面 UA**」一行：弹窗会用 `Runtime.evaluate` 读取页面实际的 `navigator.userAgent`（走实例级 API，远端实例自动走对应主机），并标注 `[已伪装]`（不含 `HeadlessChrome`）或 `[未伪装]`。看到 `[未伪装]` 才说明守护没挂上，去 manager 日志搜 `[身份伪装]` 排查。

## 多主机统一操控

两台主机各跑一套 manager 时，可以在**同一个网页**里创建、切换、操控两台主机上的浏览器。

**架构**：浏览器只连接面板所在主机（A）。A 根据服务端配置把请求与 WebSocket 转发到远端主机（B），并把 B 返回的实例地址改写为 A 域名下的 `/remote/<主机ID>/...`。B 的 API 密钥只写在 A 的服务端配置里，前端拿不到，也不会出现在 URL 或 localStorage 中。这样不存在跨域、混合内容（HTTPS 页面连 HTTP 主机）问题，两台主机的浏览器端口都不需要对外暴露。

**方式一：面板互连（推荐，两端都不用改服务端配置）**

两台主机各自用上面的 `docker-compose.yml` 部署（**务必都带 `./manager-data:/app/data` 挂载**），然后：

1. **被控主机 B**：打开自己的面板 → 顶栏「远程」→ 点「生成接入令牌」→ 令牌列表立即刷新显示 → 填 B 的对外地址（如 `https://b.example.com`，必须能被 A 访问到）→ 复制生成的连接串 `地址|令牌`。
2. **控制主机 A**：打开自己的面板 → 顶栏「远程」→ 粘贴连接串 → 点「添加远程主机」。后端先试连 B 的 `/api/list` 验证，通过后立即出现在「新建实例 → 目标主机」下拉里。
3. 之后 A 面板即可创建并远控 B 的浏览器。接入关系与令牌分别持久化在 A、B 的 `./manager-data/`，容器重建不丢；可在「远程」面板随时删除（只移除关系，不影响 B 上已有实例）。「远程」面板的已接入主机列表里，点主机地址可在新标签页直接打开那台主机的面板。

> 若 B 设了 `API_KEY`，先用自己的密钥登录 B 面板才能生成令牌；令牌等同 B 的完整权限，只发给自己的其他主机。
> B 的面板地址必须是 A **服务器**能访问到的地址（不是 A 用户浏览器的地址），因为代理请求由 A 的 manager 发出。

**方式二：环境变量配置（在 A 的 `docker-compose.yml` 中设置）**

```yaml
environment:
  # A 自己的密钥：设置后打开面板需输入一次，保存在当前浏览器
  API_KEY: ${API_KEY:-}
  # JSON 数组：远端地址 + 远端密钥
  REMOTE_HOSTS: >-
    [{"id":"b","name":"主机B","base":"https://b.example.com","key":"B主机的API_KEY"}]
```

也支持简易格式（用 `;` 分隔多台，每段 `id|名称|base|密钥`）：

```yaml
REMOTE_HOSTS: "b|主机B|https://b.example.com|B主机的API_KEY;c|主机C|http://10.0.0.2:8000|"
```

> B 端若设了 `API_KEY`，这里的 `key` 就填它；未设则留空。环境变量方式也要在 B 挂 `./manager-data:/app/data` 吗？——不需要存令牌，但**两端都挂上最省事**，日后想切换成面板互连不用改 compose。

- `id` 只允许字母、数字、下划线、短横线，且不能是 `local`；不合法的条目会被忽略并写入运行日志。
- 未设置 `API_KEY` 时完全不启用鉴权；未设置 `REMOTE_HOSTS` 时只有「本机」，界面与单主机版本一致。
- 面板顶栏「密钥」按钮可重新输入本机密钥；远端不可达时该主机的实例会自动跳过，本机不受影响，错误记入运行日志。
- 多主机时新建弹窗会出现「目标主机」下拉；实例列表用徽标标出所属主机。CDP、VNC、抓屏地址均由后端改写为走 A 的代理，可直接复制使用。
- 持久目录列表、镜像更新与内置自测仍只针对**面板所在主机**；远端主机请到它自己的面板维护。实例级操作（新建 / 停止 / 标签 / 导航 / 抓屏）支持远端。
- **远端 base 地址校验（SSRF 防护）**：新增/导入远端主机时校验 base 地址——环回、链路本地与 `.internal` 主机名**默认拒绝**；私网地址默认放行（内网多 manager 是合法场景），设 `REMOTE_HOSTS_DENY_PRIVATE=1` 额外拒绝私网段，确有环回需求（本机联调、嵌套 manager）设 `REMOTE_HOSTS_ALLOW_LOOPBACK=1`。校验对 DNS 解析出的每个 IP 逐一检查，并禁止跨到未授权目标的 3xx 重定向（最多跟随 3 跳）。
- **CDP 命令白名单统一**：管理 API、注入脚本保存、自动注入守护、内联注入共用同一份 CDP 方法与域白名单（39 条命令）；保存含未授权命令的脚本直接返回 400（“不支持的 CDP 命令” / “域未授权”），守护线程遇到未授权命令只告警并跳过——不再出现「保存成功、执行时才失败」或绕过白名单的路径。
- **接入令牌吊销方式**：`DELETE /api/link/token` 支持 query `?token=`、`X-Token` 请求头、JSON body `{"token":"..."}` 三种方式（优先级 query < header < body，空值吊销全部）；前端已改走请求体，令牌不再落入访问日志。
- **远端响应大小上限**：manager 代理远端响应（普通 API、CDP /json、DevTools 静态资源、noVNC、抓屏回源）统一限制单次读取大小（默认 64MB，`REMOTE_MAX_BODY_BYTES` 可调），超限返回 413 而不是整份读进内存。
- **镜像状态检测去重**：多个面板同时刷新镜像更新状态时只放一个真正的 GHCR 检查出去（single-flight），其余拿缓存或显示「检测中」，避免并发放大远端请求。

**两种方式的关系**：环境变量 `REMOTE_HOSTS` 与面板接入的主机**合并生效**；同 id 时面板配置覆盖环境变量。环境变量配置的主机在界面上没有「删除」按钮，需在服务端修改并重建容器。令牌文件为 B 的 `/app/data/link_tokens.json`，远程主机列表为 A 的 `/app/data/remote_hosts.json`，都在 `./manager-data` 挂载下。

## 本地构建

```bash
# 两份 browser 镜像可单独构建，互不影响
docker build -f Dockerfile.browser         -t ghcr.io/forallcodesouls/cdp-browser-full:latest .
docker build -f Dockerfile.browser-headless -t ghcr.io/forallcodesouls/cdp-browser-headless:latest .
docker build -f Dockerfile.manager         -t ghcr.io/forallcodesouls/cdp-browser-manager:latest .

# 若改的是本地 tag，同步修改 compose 里的镜像名后再启动
docker compose up -d
```

**不用 Docker Compose、直接裸跑 manager**（开发调试 / systemd 服务场景）：依赖按 `requirements.lock` 安装后，启动命令必须显式带 WS 实现参数，与生产镜像的 CMD 保持一致：

```bash
pip install --require-hashes -r requirements.lock
uvicorn main:app --host 0.0.0.0 --port 8000 --ws websockets-sansio
```

- `--ws websockets-sansio` 不能省：websockets≥13 已移除 legacy API，漏掉会导致 `/ws/cast`、`/ws/state`、DevTools 代理整体失效。
- **端口预占锁**：用 uvicorn CLI 这样启动时 flock 锁会自动生效；若用 gunicorn、自定义 Python 入口或 systemd 里直接 `python -m ...` 启动（非 uvicorn CLI），需在环境变量里显式设 `MANAGER_PORT_LOCK=1`（systemd 中写 `Environment=MANAGER_PORT_LOCK=1`）才会抢锁，否则该防护不生效。
- **docker.sock 是 docker 后端的硬依赖**：默认 `RUNTIME_BACKEND=docker` 裸跑时，若没有可用 Docker 守护进程，面板能起，但创建实例、镜像列表等会返回 503。若目标机**没有 Docker**，改用 `RUNTIME_BACKEND=local` 本地进程后端（或二进制部署），此时不需要 docker.sock，详见「二进制部署」。

**构建二进制部署包**（无 Docker / 无外网目标机，产物为自包含 onedir 目录）：

```bash
python3 -m pip install -r requirements.txt pyinstaller
bash build_binary.sh                          # 只打 manager，内核离线另行带入
bash build_binary.sh --with-core headless      # 或联网连带打入内核
bash build_binary.sh --zip /path/chrome.zip --browser-mode headless --version <版本>  # 离线 zip 打入
# 内核工具也可单独用：python browser_fetch.py --help
```

## 修改后自检

改完代码可以先在本地跑一遍静态检查，确认没有低级错误再提交：

```bash
python -m py_compile app/*.py browser_fetch.py run_binary.py  # 后端语法（含全部拆分模块、features_core/extras_core/local_runtime_core）
python -m unittest discover -s . -p "test_*.py"  # 全部 Python 测试（含 monitor/prefs 同步、WS 心跳、增量 pull、回放健壮性、本地运行时/下载器/分派）
python -m unittest test_local_runtime -v          # 浏览器下载器 + 本地运行时单测（无需 Docker/真浏览器）
python -m unittest test_local_dispatch -v          # local/docker 两种后端的 CDP 地址分派契约
bash -n build_binary.sh                           # 二进制构建脚本语法
python test_multihost.py                          # 多主机/鉴权自测（纯逻辑；装了 fastapi+httpx 会连 mock 远端跑完整集成测试）
node test_devtools_ui.js                          # 原生 DevTools 入口/URL/语言热切换自检（需 npm i jsdom）
node test_monitor_sync_ui.js                      # 监控勾选跨主机同步自检
node test_prefs_sync_ui.js                        # 面板偏好跨主机同步 + WS 心跳回 pong 自检
node test_tickets_ui.js                           # 密钥票据化前端逻辑自检（票据优先、回退 key）
node test_instance_search_replay.js              # 实例搜索/重命名备注 + 组合键精确回放自检
node test_timezone_ui.js                         # 时区选择/记忆/提交/模板/详情展示自检
python -m unittest test_state_ws_heartbeat -v      # WS 心跳/增量 pull 契约（含在上条 discover 中）
python -m unittest test_audit_middleware -v        # 写操作审计全覆盖契约（含在上条 discover 中）
python -m unittest test_dt_persist -v              # DevTools 缓存落盘契约（含在上条 discover 中）
npm run test:ci                                   # 一键跑全部 16 个 jsdom 套件（= npm test，CI frontend-tests job 也用它）
node test_e2e_browser.js                          # 真浏览器 E2E 烟测（需 playwright-core + Edge/Chrome）
node test_e2e_multihost.js                        # 真浏览器双面板跨主机 E2E（需 playwright-core + Edge/Chrome）
bash -n start.sh upgrade.sh                       # 启动/升级脚本
docker compose config -q                          # Compose 配置
curl -fsS http://127.0.0.1:8000/api/health        # 启动后探针
```

> 源码断言类测试通过 `test_support.py` / `test_support.js` 读取「逻辑源码视图」（main.py + 拆分模块拼接），
> 因此 DevTools 纯逻辑拆到 `app/devtools_core.py` 后断言仍然有效。Dockerfile 用 `COPY app/ /app/`，
> 新模块随 manager 镜像一起部署，启动命令仍为 uvicorn（镜像 CMD 已显式 `--ws websockets-sansio`）。
>
> **CI 门禁**：`.github/workflows/docker-build.yml` 的 `frontend-tests` job 会在每次 push 用 Node 22 + `npm ci` 跑 `npm run test:ci`（16 个 jsdom 套件），与 Python 测试、manager smoke、浏览器库测试并列。`test_e2e_browser.js` / `test_e2e_multihost.js` 需真浏览器与 playwright-core，不在该 job 范围。`multihost-tests` job 按 `requirements.lock` 带 hash 安装（与生产镜像同一份 lock），`httpx` 单独一步安装——因为 lock 里的 `--hash` 会让 pip 隐式进入 `--require-hashes` 模式，无 hash 的包不能拼在同一条命令里。
> 依赖安装：镜像与 CI 均按 `requirements.lock` 精确安装（本地建议 `pip install -r requirements.lock` 与镜像保持一致）；
> `test_module_boundaries.py` 锁定模块导入兼容契约（含在 discover 中）。

## 故障排查

| 症状 | 原因 | 处理 |
|---|---|---|
| CDP 一直"未响应"，端口连不上 | browser 用旧镜像，缺 `--user-data-dir`，Chrome 136+ 静默忽略远程调试参数 | 执行 `MANAGER_ID=<部署ID> bash upgrade.sh`（会删旧容器并用新镜像重建） |
| 切换实例画面仍是上一个 | 目标实例容器卡死，iframe 加载失败保留旧画面 | 新版面板会显示"画面无法连接"并可重试；执行 `MANAGER_ID=<部署ID> bash upgrade.sh` 重建 |
| noVNC 打开是目录列表 | Debian novnc 包无根目录 index.html | 面板已自动用 `/vnc_lite.html` 或 `/vnc.html`，勿手动访问根路径 |
| VNC 一直显示 Connecting、看不到画面 | manager 的 WS 代理把浏览器发来的 RFB 二进制帧按文本帧转发，websockify 回 `Unsupported: Text frames are not supported` 并断连 | 新版代理对二进制帧显式用 BINARY opcode 转发，直连/同源代理均已实测完成 RFB 握手；确认已重建 manager |
| 原生 DevTools 弹「Debugging connection was closed」且提示 `--remote-allow-origins`（打开窗口就立刻弹、DOM 树空白） | **最常见（Chrome 158+）**：`?ws=` 参数传了完整 `ws://host:port/path`，而 DevTools frontend 会自行补 `ws://` 前缀，拼成 `ws://ws//host...`，DNS 解析失败（`ERR_NAME_NOT_RESOLVED`）。该提示是 frontend 的通用误导文案，与 origin 无关。次因：缓存/画面区旧标签 ID 已关闭 → 上游返回 `No such target id` | 新版 `devToolsTarget()` 的 `?ws=` 只传 `主机:端口/路径`（`host[:port]/port/devtools/page/<tid>`，含 key 时后接 `?key=`），由 frontend 按页面协议自行补 `ws://`/`wss://`；另 `devResolveTid()` 用实时 `/targets` 校验标签。若升级后仍复现旧格式 URL，是浏览器缓存了旧 JS：manager 现已在代理 inspector.html 时注入脚本自动剥掉 `ws=` 协议前缀（旧缓存也能用），主页面也加了 `no-store`。重建 `cdp-manager` 后重新打开即可 |
| 原生 DevTools 用一会儿才弹「Debugging connection was closed」 | 旧版透明代理把上游 WS 读超时当作断连：DevTools 空闲十几秒后代理就关闭连接 | 新版 DevTools / 远端 / VNC 代理统一用 1 秒短超时轮询，空闲超时继续等待；重建 `cdp-manager` 后重新打开原生 DevTools 窗口即可 |
| 抓屏一直没画面 | 标签页列表为空，或 WS 代理连不上容器 | 确认实例 CDP 已就绪；查看 manager 日志里 `/ws/cast` 是否有报错；无头内核与完整内核都已实测支持 screencast 帧 |
| 抓屏画面卡住/定格（静态页、验证码页） | 页面长时间无视觉变化，CDP 不推 screencast 帧 | Cast 模式按所选间隔（默认 0.5 秒）主动保底抓帧，静态页不会冻结；想更快可把间隔切到「快」0.2 秒；若 screencast 推帧异常，可切到 **Snap** 模式（纯定时截图，不依赖变化推帧） |
| 刷新按钮点了没反应 | 当前没有选中标签，或刷新命令下发失败 | 新版刷新会真实下发 `Page.reload` 并同步地址栏，失败会明确提示；先确认已选中一个标签页 |
| 关闭最后一个标签后画面断连（`Connection refused`） | 有头 Chrome 关掉唯一窗口会退出进程，容器随之重启，来不及补建标签 | 已改为**关闭前先补建保底空白页**，保证始终有窗口、Chrome 不退出；若仍因其他原因短暂断连，面板会自动重试最多 3 次并重连画面 |
| 无头实例点 VNC 没反应 | 无头模式没有 Xvfb/VNC 服务 | 属正常，切到「抓屏」模式 |
| CDP 脚本执行时标签老被抢走 / 前台被切 | VNC 模式的新标签自动切换会激活目标标签 | VNC 导航条的「自动切」保持默认「关」；执行脚本前打开**屏幕锁**可连兜底激活一起禁止，解锁后自动恢复原设置。抓屏模式不激活浏览器前台 |
| 老无头仍报 HeadlessChrome | manager 身份守护未挂上 | 确认 manager 已重建（守护代码在新版 manager 内），查看运行日志 `[身份伪装]` 条目；或改用新无头 headless-new |
| 创建实例报镜像不存在 | 本地未拉取对应内核镜像，或 compose 仍用旧的 `cdp-browser-browser` | 执行 `MANAGER_ID=<部署ID> bash upgrade.sh`（会 pull full/headless 两份镜像）；自定义部署需设 `BROWSER_IMAGE_FULL` / `BROWSER_IMAGE_HEADLESS` |
| 持久目录删除报「实例正在使用」 | 有实例挂载了该 Volume | 先停止使用该目录的实例，再删除 |
| 想彻底清理持久目录数据 | Volume 不会随容器自动删除 | 面板左侧「持久用户目录」点删除，或 `docker volume rm cdp-profile-*` |
| 同一数据目录再起一个 manager 立即退出 | uvicorn 启动时对 `DATA_DIR/port_<端口>.lock` 加 flock 独占锁，防误起双实例（Docker 多容器共享数据卷同样生效） | 属预期防护：确认没有其它实例在跑再启动；锁随进程退出自动释放，文件系统不支持 flock 或目录不可写时只告警放行 |
| WS 连接刚建立就被关闭（close code 1013） | 画面 / 远程 / DevTools / noVNC / 监控 WS 共享连接数上限被占满（`WS_MAX_CONNECTIONS`，默认 64） | 关闭多余面板 / 画面页释放名额，或调大该环境变量后重建 manager；连接异常退出会自动归还名额 |
| 后端重启后前端每秒疯狂重连刷屏 | 旧版固定间隔重连 | 已改为**指数退避** 1s→2s→4s→8s→16s→30s 封顶（状态 WS 与抓屏页共用策略），连上即归零；抓屏页最多重试 5 次 |
| 面板列表 / 画面偶发连不上（刷新后恢复） | 旧版启动时可能拿过期票据连状态 WS | 已修复：主面板先确保持有效短期票据再建连（含续期守卫）；重建 manager 并强刷页面 |
| 快速连点同屏工具页标签，画面停在上一个标签 | 旧版 activate 请求未取消，晚到的旧响应把画面拽回旧标签 | 已修复：连点标签时用 AbortController 取消未返回的 activate 请求；重建 manager / 强刷页面 |
| 想排查某个功能「好像没生效但没报错」 | 防御性 except 静默吞异常 | 已统一改为 `LOG_LEVEL=DEBUG` 可见 + `SWALLOWED_ERRORS` 计数器（按位置键名，如 `ws_state.ping_send`）；控制流不变，INFO 级别不增加噪音。计数可在「工具 → 全局日志」抽屉底部或 `GET /api/logs/global` 返回的 `swallowed` 字段按位置查看，无异常时该字段不出现 |
| 录制回放缺按键 / 结果不符 | `Ctrl+V` / 输入法组合输入无法完整录制 | 录制时已有提示；回放自动跳过并提示「已跳过 N 个无法回放的按键」，属预期行为 |
| 审计日志 / 运行日志里疑似出现凭据 | 旧版个别路径可能带出 | 已在审计写入单点统一掩码（`token=` / `api_key:` / `Authorization: Bearer` 等形态；≤16 字符全掩，长值保留前 10 后 6 位），前端令牌列表同步复用该格式 |
| 写接口报 500「内部异常」 | 旧版非法 JSON / 非对象 body 直接抛异常 | 已统一契约化 400（「请求体不是合法 JSON」/「请求体必须是 JSON 对象」），不再暴露内部异常 |
| 定时任务偶发不执行 / 配置丢失 | 旧版保存 API 与后台 tick 并发读写同一文件 | 已统一为同一把锁 + 合并回写，「保存→到期执行」路径有端到端测试覆盖 |
| 高频抓包 / 多标签时 manager CPU 偏高 | 旧版 DevTools 事件回放缓存取用线性扫描全部帧 | 已按 requestId 建骨架索引，重放语义不变（仍含 requestWillBeSent 骨架帧），取缓存不再线性扫描 |
| profile 导出/导入的临时容器残留 | 异常退出曾遗留临时容器 | 临时容器已带专属标签，manager 启动时自动清理**本 manager** 超过 `TEMP_PROFILE_TTL`（默认 3600 秒）的残留；不碰运行实例与其它 MANAGER_ID |
| 停止实例后 CDP 短暂仍可连（约 20 秒尾巴） | 旧版身份伪装守护退出最长阻塞 10 秒读 + 清理延迟 | 已修复：`stop()` 主动关闭 CDP WebSocket 立即打断阻塞读，无连接时调用安全；重建 manager 后生效 |
| 多 manager 共享数据卷时 JSON 配置互覆/损坏 | 旧版持久化写固定 `.tmp` 文件名、无 fsync | `remote_hosts.json` / `link_tokens.json` / `share.json` 已改原子替换 + fsync，临时文件名带 pid+随机串，不互相覆盖 |
| manager 启动报 docker 客户端初始化失败直接退出 | 旧版 import 期创建客户端无容错 | 已改惰性重试：Docker 暂不可用时仍能启动，首次真正用到时重连，仍失败返回 503 并给出明确错误 |
| 同屏工具页没选标签时切语言报错 | 旧版 tid 为空直接调用激活逻辑 | 已加空守卫：语言下拉任何时刻都可用 |
| 大量 401/403 时审计日志暴涨 / 磁盘被打满 | 旧版每个鉴权失败都逐条落盘审计 | 已改为聚合：每累计 `AUTH_FAIL_FLUSH_EVERY`（默认 50）次才写一条汇总，正常操作不受影响 |
| 高频请求收到 429 / `Too Many Requests` | 全局令牌桶限流生效 | 属预期防护：按 `Retry-After` 稍后重试；阈值可用 `RATE_LIMIT_DEFAULT`（600）/`RATE_LIMIT_TICKET`（300）/`RATE_LIMIT_BATCH`（300）调整，`RATE_LIMIT_ENABLED=0` 可整体关闭 |
| 定时任务并发过多拖慢 manager / 同一任务被重复触发 | 旧版无并发上限、无防重叠 | 已改为有界并发 `SCHEDULE_MAX_WORKERS=8` + 同任务防重叠 + 单命令超时 `SCHEDULE_CMD_TIMEOUT=30` 秒 |
| `/api/batch/exec` 长时间挂住 / 客户端已关仍在跑 | 旧版无整体时间预算 | 已加 `BATCH_EXEC_TIMEOUT=60` 秒整体预算，且客户端断开即取消 |
| Windows 上端口锁报难懂的并发/权限错误 | flock 相关错误未做平台化处理 | 已改为友好提示；文件系统不支持 flock 或目录不可写时仍只告警放行（可用性优先） |
| 两种 import 方式混用时 core 状态不一致 | `deps` 回退按模块名查找，双 main 实例可能取错副本 | 已改为按包归属解析：正常部署只用一种导入方式，不受影响；排障时确认没有在同一进程里混用 `import main` 与 `import app.main` |
| 没设 `API_KEY` 时有效票据被丢弃、连不上 | 旧版无 key 分支没复用票据 | 已修复：无 API key 时仍沿用有效一次性票据，刷新/重连不再掉线 |
| 遇到 401 提示「API 密钥无效」但其实换票就能恢复 | 旧版换票成功后未重试、且误报密钥问题 | 已修复：换票成功后自动重试一次原请求，仅在真正失败时提示「凭证已过期，请刷新页面」 |
| 下拉里用户数据（目录名、远端主机名）被误翻成英文 | i18n 遍历把所有中文串当 key 翻译 | 已加 `data-i18n-raw` 保护运行时数据 + 显式 `data-i18n` 标记静态项，用户数据保持原文 |
| 老录制在不同分辨率下回放点错位置 | 旧版回放坐标按录制时的绝对像素 | 已改为按视口比例换算；老录制无比例信息时降级为原像素（兼容旧数据） |
| 多台 manager 同 rev 时面板勾选状态来回跳 | 旧版同 rev 冲突裁决不确定 | 已改为按 host + 内容摘要确定性裁决；`/api/monitor/sids` 的 HTTP 响应新增 `host` 字段供排序，WS payload 契约不变 |
| 批量执行报 500 / 整个请求失败 | 旧版 `targets` 传入非数组或数组里混入畸形元素时会抛异常 | 已改：`targets` 非数组返回 400「targets 必须是数组」，数组内非法元素逐条标记失败、合法目标照常执行；畸形配置不再拖垮整个批量请求 |
| 定时任务里一条脏配置导致全部任务不跑 | 旧版单条任务的 `next_run` / `interval_sec` 畸形会让整轮停摆 | 已做归一化：坏数据只影响自身，其它正常任务照常触发 |
| 断网时界面弹英文「Failed to fetch」 | 浏览器原生网络错误文案直接透出 | 已统一为「网络连接失败，请检查网络后重试」中文提示；业务错误文案不变 |
| 弱网下偶尔误报「连接超时」 | 401 自动换票在超时重试时继承了已中止的请求信号 | 已修复：重试时重建请求控制器与计时，弱网换票慢不再误报超时 |
| 多个标签页之间配置 / 监控清单被旧数据覆盖 | 各标签页持有独立内存态，后写入的旧态覆盖新值 | 已加同源 `storage` 事件同步配置 / 监控清单 / 分组 / 主题 / lastView；`apiKey` 敏感项外部变更只提示刷新、不静默替换 |
| 键盘用户无法关闭弹窗 / 读屏软件读不到提示 | 弹窗无 dialog 语义、提示条无 live region | 全部弹窗支持 `Esc` 关闭（只关最上层、优先于输入框快捷键）并带 dialog 语义（`role="dialog"` / `aria-modal="true"`）与基础焦点管理；提示条加 `aria-live="polite"`、错误级置 `role="alert"` |
| 全局抓包偶发整实例请求中断 / 多实例时枚举明显变慢 | 旧版协调线程串行枚举 `/json/list`，单个实例 5 秒超时会误停该实例全部订阅 | 已改为有界并发枚举（`SNIFF_ENUM_WORKERS`，默认 8）+ 枚举瞬时失败保留现有订阅/共享连接，仅实例真正停止时才清理；重建 manager 生效 |
| 手机上打开 `/sniff` 列表被左侧筛选栏挤成窄条 | 旧版 860px 以下侧栏仍占 200px 并排 | 已改为 860px 以下筛选栏上置全宽、560px 以下收起次要列并增大按钮触控区；强刷页面即可 |
| 失联实例拖慢全局抓包协调 / 长跑后失联实例反复空等 | 枚举沿用 5 秒默认超时，失联实例每次重试都耗时且无退避 | 枚举改用独立短超时（`SNIFF_ENUM_TIMEOUT`，默认 2 秒），连续失败 3 次进入指数退避并在 `/api/sniff/status` 暴露 `enum_backoff`/`enum_failing`；重建 manager 生效 |
| 定时任务偶发失败后难以复盘现场 / 取证包长期堆积占盘 | 失败仅留一行审计，缺少失败窗口的请求与 CDP 调用上下文 | 失败自动生成脱敏取证包（默认 60 秒窗口），受 `FORENSICS_MAX_PACKS`（20）、`FORENSICS_MAX_BYTES`（16MB）、`FORENSICS_RETENTION_DAYS`（7 天）上限约束，可在 `/sniff`「取证包」查看下载 |
| 抓包页误点「清空」直接丢数据 / 抓包详情暴露凭据 | 一键即清；请求/响应头原样展示 Authorization、Cookie | 清空改为 3 秒内二次确认；敏感头脱敏默认开启（可在过滤规则关闭），API/WS/CSV 导出统一掩码；强刷 `/sniff` 生效 |
| 多标签后台长期打开时无效轮询 / 局部重载后定时器叠加 | 各页面独立管理 `setInterval`，部分无清理句柄 | 共享层提供 `registerTimer` / `clearTimers` / `onVisibleInterval`，后台暂停、回前台补刷、重复注册先清旧句柄；强刷各页面生效 |
| 抓包突发高并发时页面卡顿 / 导出只能在表格里复制 | 每条 WS 帧都全量重建表格；仅能导出 CSV | 改为 16ms 合并渲染；新增「导出 HAR」与详情「复制 / 下载」，JSON 响应自动缩进；强刷 `/sniff` 生效 |
| HAR 只有请求元数据、没有响应体 / 怕内联后文件与内存失控 | 第一阶段 HAR 不内联响应体 | 勾选顶栏「含响应体」或 `?bodies=1`，经原 CDP 会话按需内联 `content.text`（POST 等含 `postData`）；单条/总预算/条数/耗时四重上限，二进制跳过，每条结果见 `_body`；强刷 `/sniff` 生效 |
| 抓包详情「请求体」始终为空 | `getRequestPostData` 返回的字段是 `postData`，旧提取逻辑只读 `body` | `_extract_body` 兼容 `postData`，详情页请求体与 HAR `postData` 均能正常显示 |

### 「面板能开，但实例/CDP 连不上」的分层自查

按顺序做，**每步通过再进下一步**，不要一上来就删容器或重装：

1. **manager 健康**：`curl -fsS http://127.0.0.1:8000/api/health`。返回 503 → 看 detail：`Docker 不可用` 查 docker.sock，`DATA_DIR 不可写` 查 volume 挂载权限；连同 `warnings`（坏 JSON 文件）一起看。通过 → 下一步。
2. **容器在不在**：`docker compose ps` 与 `docker ps -a --filter label=cdp.browser.manager`。目标 browser 容器不存在或刚退出 → 查第 5 步日志；存在但状态异常 → 看端口映射。
3. **CDP 是否就绪**：实例卡片的 CDP 徽章应变为「CDP 已就绪」；也可在宿主机 `curl -fsS http://127.0.0.1:<调试端口>/json/version`。面板徽章绿但 `/json/version` 不通 → 多半是 socat 转发没起来（看日志里 `CDP forward`）。
4. **端口/防火墙**：创建实例时**只避让 Docker 已发布的端口，不检测宿主机上的普通进程**。若报 `port is already allocated`，用 `ss -lntp | grep -E '9222|5900|6080'`（Windows 用 `netstat -ano | findstr 9222`）查占用者；浏览器直连端口默认只绑 `127.0.0.1`，外部脚本直连需显式设 `BROWSER_PORTS_BIND=0.0.0.0` 并自行隔离。
5. **browser 日志**：查 FATAL 与启动前缀（见下表）。`CDP forward` 只表示转发进程已启动，**不代表 Chrome 已就绪**，之后仍要验证 `/json/version`。
6. **最后才重建**：确认以上都正常仍不通，再考虑停止/删除该实例重建；持久目录 Volume 不受容器删除影响，但**临时实例的临时目录会丢失**。

查看某个 browser 容器的日志（chrome 报错现在输出到 stdout，直接用 logs 即可）：

```bash
docker ps --filter label=cdp.browser.manager --format '{{.Names}}'
docker logs --tail 100 <容器名>
docker logs -f --tail 100 <容器名>                    # 实时跟
docker logs --since 10m <容器名> 2>&1 | \
  grep -E 'browser start|FATAL|VNC refresh|pydoll|CDP forward'
# 面板里也可以直接看：右上角「运行日志」开关，或 /api/logs/global 接口
```

| 日志前缀 | 含义 | 下一步 |
|---|---|---|
| `=== browser start: mode=... launcher=... stealth=...` | 启动参数已确定 | 对照实例配置核对 mode / launcher / 伪装开关 |
| `VNC refresh` | VNC 刷新档位已生效 | 画面模糊/卡顿才需要调 |
| `pydoll launch` / `pydoll stealth: on` | pydoll 启动器接管，伪装项已设 | 确认 webRTC / 语言偏好 |
| `CDP forward` | socat 转发进程已启动 | **仍需** `curl /json/version` 验 Chrome 就绪 |
| `FATAL` / `DevTools listening failed` | Chrome 自身启动失败 | 看上一行具体原因，通常是端口或 /dev/shm |

## 免责声明

在下载、部署、修改或使用本项目之前，请完整阅读以下条款：

### 1. 用途限制

本项目是通用的浏览器实例管理工具，仅用于**自有系统或已获得明确授权的目标**上的自动化测试、开发调试、演示与内网运维。它不提供、也不应被用于规避任何网站的安全措施。

### 2. 禁止用途

使用者**不得**将本项目或其衍生成果用于：

- 未经授权访问、爬取、抓取他人网站、系统或数据；
- 绕过验证码、反爬机制、风控策略、访问控制或付费限制；
- 批量注册、刷量、刷单、薅羊毛、制造虚假流量、群发垃圾信息；
- 钓鱼、仿冒、窃取账号凭证或个人隐私数据；
- 对他人系统发起扫描、攻击、渗透或其他破坏性操作；
- 任何违反目标网站服务条款、`robots.txt` 或适用法律法规的行为。

### 3. 责任归属

- 使用者是其所创建的实例、运行的脚本及产生的流量的**唯一责任人**，须自行确认已获得目标方授权，并遵守所在地法律法规与目标网站条款。
- 本项目按「原样」提供，不附带任何明示或暗示的担保（包括但不限于适销性、特定用途适用性、不侵权）。作者与维护者对因使用、滥用或无法使用本项目造成的任何直接、间接或连带损失及法律后果**不承担任何责任**。
- 因使用本项目引发的投诉、调查或诉讼，由使用者自行处理并承担全部费用与后果。

### 4. 安全提示

默认配置使用 `--no-sandbox`、挂载宿主机 Docker socket，且 CDP/VNC 端口无认证。**仅限可信内网使用，禁止直接暴露到公网**。如需公网部署，须自行配置认证、防火墙与访问控制，由此产生的入侵、数据泄露等风险由部署者自负。

生产部署建议（默认行为均不变，按需开启）：

- **启用 `API_KEY`**：未启用时管理面板与所有管理 API 完全无需认证，而 manager 挂载了 `docker.sock`（≈宿主机 root）——任何能打开面板的人都能间接控制宿主机。在 `docker-compose.yml` 中取消 `API_KEY` 注释并设置强密钥。**`API_KEY` 只保护经 manager 代理的路由，不保护宿主机上直接发布的浏览器端口**（9222 / 5900 / 6080）；只开放 8000 给面板即可，浏览器端口无需对外。
- **收紧 CDP/VNC 暴露面**：浏览器直连端口（CDP 9222、VNC 5900、noVNC 6080）现在默认只绑宿主回环（`BROWSER_PORTS_BIND=127.0.0.1`），面板经 manager 容器内网的代理链路不受影响。把 8000 置于带认证的反向代理之后即可对外提供面板；**不要**为了外部直连 VNC/CDP 就设 `BROWSER_PORTS_BIND=0.0.0.0`——若确有必要，须自行在网络层（防火墙 / 安全组 / VPN）限制来源，这些无鉴权端口一旦公网可达等于完全开放。
- **注意 manager 的 8000 端口仍默认全网卡绑定**：仓库自带 `docker-compose.yml` 写的是 `8000:8000`（未指定宿主地址，Docker 默认绑 `0.0.0.0`）。浏览器端口虽然收紧到回环，但**真正能操作 `docker.sock`（≈宿主机 root）的 8000 面板端口反而全网可达**。公网部署务必把它改成 `127.0.0.1:8000:8000`（仅本机 + 反代），或在前面加带认证的反向代理；只设 `API_KEY` 而把 8000 裸绑公网仍属明确不支持的用法。
- **跨主机聚合（SSRF 防护）**：远端 base 地址校验中，环回、链路本地与 `.internal` 主机名**默认拒绝**；私网地址默认放行（内网多 manager 是合法场景），设 `REMOTE_HOSTS_DENY_PRIVATE=1` 可额外拒绝私网段，确有环回需求（本机联调）设 `REMOTE_HOSTS_ALLOW_LOOPBACK=1`。校验对 DNS 解析出的每个 IP 逐一检查，并禁止跨到未授权目标的 3xx 重定向。**请求路径已改 fail-closed**：DNS 解析失败即拒（配置路径仍保留可用性放行），并在连接建立后用 TCP 对端 `peername` 做二次校验，堵住「初始 URL 不校验 + DNS rebinding」的绕过。
- **全局限流**：默认开启令牌桶限流（`RATE_LIMIT_ENABLED=1`），按来源对通用接口 / 换票 / 批量执行分别限额，超限返回 429 并带 `Retry-After`。默认阈值宽松（600/300/300 次每分钟），不影响正常使用，主要防暴力枚举与长耗时接口被打爆。
- **凭据不落日志 + 审计降噪**：审计日志写入单点统一掩码各类凭据形态；接入令牌吊销改走请求体 / 请求头（不再进 URL query）；票据化保证 URL 不携带长期 key；401/403 失败审计改为聚合（每 `AUTH_FAIL_FLUSH_EVERY` 次落一条），避免失败风暴打爆审计日志。
- **连接资源有界**：含 `/ws/state` 在内的全部 WS 共享 `WS_MAX_CONNECTIONS`（默认 64）上限；定时任务有界并发 8 + 单命令 30 秒超时；批量执行 60 秒整体预算且客户端断开即取消。
- **供应链可复现**：基础镜像按 digest 固定（`debian:bookworm-slim@sha256:…`）、Python 依赖按 `requirements.lock`（逐包带 sha256，安装启用 `--require-hashes`）精确安装、CI 第三方 Action 固定到 commit SHA、Chrome 自动更新走 Pull Request 人工合并；新增 `frontend-tests` job 把 16 个 jsdom 套件纳入 CI——详见「部署」章节与「修改后自检」。

### 5. 其他

作者与维护者有权拒绝为可疑或违规用途提供任何支持，并可随时修改或停止本项目的分发。若你不接受以上条款，请勿下载、部署或使用本项目；继续使用即视为已充分理解并同意本免责声明。

## 注意

- 浏览器使用 `--no-sandbox`，适合内网受控环境，不要裸奔公网（Docker 与本地进程后端都是）。
- Docker 部署的 manager 挂载了 `docker.sock`，等同于拥有宿主机 Docker 控制权，只能在可信内网使用；二进制本地模式不需要 docker.sock，但仍应设 `API_KEY` 并限制网络暴露。
- 三份镜像均由 GitHub Actions 自动构建推送至 ghcr.io；CI 里是三个独立步骤、独立构建缓存，改无头镜像不会重打完整镜像；同一分支的构建会排队，避免 `latest` 被旧 run 覆盖，也可在 Actions 页面手动触发重建。
- 每次构建成功后 CI 会自动做两类回归：manager 镜像启动并探测核心接口；full/headless 浏览器镜像分别启动容器，用几种独立的 Python 客户端连接 CDP，验证导航、DOM 读取、JS 执行和截图。测试脚本只在 CI 运行，不进入运行时镜像，也不会在本地开发机安装测试依赖。
- 创建实例时会扫描宿主机上所有 Docker 容器占用的端口，避让非本管理器创建的 9222/5900/6080 段端口。
- 旧镜像名 `cdp-browser-browser:latest` 已弃用；升级请按「部署」章节执行 `MANAGER_ID=<部署ID> bash upgrade.sh`（脚本会先做代码版本检查与镜像 digest 快照，删容器前需确认），或参考其中等价的手动命令。
- GHCR 仓库名必须全小写，因此镜像路径使用 `forallcodesouls`（对应 GitHub 账号 `ForAllCodeSouls`）。
- 若 GHCR 镜像为私有，先执行 `docker login ghcr.io -u ForAllCodeSouls` 再启动。
- 前端 localStorage 配置项键名与旧版本**完全一致**（M-63 收敛为 `CDMP_CONST` 常量引用，存储键值一个字符未改）：升级后老用户的密钥、语言、分组、监控清单等全部照常可读。
- 第 3+4/5 批改动说明已并入本文对应章节：后端（M-10/11/29/32/34/35/36/37/40/41/43/44/47/50/52 补充口径、`monitor_core.py` / `deps.py` 拆分、`SWALLOWED_ERRORS` 可观测性），前端（`00-shared.js` 共享层、i18n 全量 63→约 586 条、M-52/53/57 稳定性、转义统一、无障碍与响应式 CSS）。
- 第 6/7 批（第三轮审计修复）改动说明已并入本文对应章节：后端（浏览器端口默认绑 `127.0.0.1`、`/ws/state` 纳入 WS 上限、SSRF 请求路径 fail-closed + 连接后 peername 二次校验、401/403 审计聚合、全局令牌桶限流 429 + `Retry-After`、定时任务有界并发与超时、batch/exec 60 秒预算与断连取消、端口锁 Windows 友好提示、`deps` 按包归属回退消除双实例歧义、`/api/monitor/sids` 响应新增 `host` 字段）；前端（无 key 时保留有效票据、401 换票成功自动重试且不再误报、i18n 动态下拉 `data-i18n-raw` 防误翻、回放坐标按视口比例换算、同 rev 冲突按 host + 内容摘要确定性裁决、`share.html` 接入 `00-shared.js`、devtools 同屏页 640px 响应式）；CI 与供应链（新增 `frontend-tests` job 跑 10 个 jsdom 套件、full/headless 分别读各自 Dockerfile 的 `CHROME_VERSION` 打版本化 tag、`requirements.lock` 带 570 条 sha256 且 Dockerfile.manager 启用 `--require-hashes`、镜像 digest 人工复核、回滚窗口与 apt 包漂移的已知限制）。以上默认值均保持「零配置可跑」。
- 第四轮审计修复（部署侧）已并入本文对应章节：CI 增量构建判断补上 `requirements.lock` 与 `.dockerignore`（只改这两者也会触发对应镜像重建，避免 lock 更新后 manager 仍跑旧依赖）；明确浏览器镜像**仅支持 amd64/x86_64**、ARM 主机需 QEMU 或兼容方案；另补充五条真实运维口径——从旧版本升级的三个「看似坏了」的正常变化、回滚优先用 GHCR 版本化 tag（digest 快照仅本地缓存完好时可用、manager 无版本化 tag）、compose 默认 `8000:8000` 是全网卡绑定需按需收紧、裸跑完整启动命令与非 uvicorn CLI 下的 `MANAGER_PORT_LOCK=1`、`DT_PRECORE_MAX` 为硬编码常量不可配。
- 第四轮审计修复（后端健壮性）已并入本文：批量执行接口（`batch/exec`）的 `targets` 必须是数组，传字符串 / 对象 / 数字等非数组统一返回 400「targets 必须是数组」；数组里混入的非法元素不再把整个请求崩成 500，而是逐条给出明确失败结果、合法目标照常执行。定时任务对单条数据的 `next_run` / `interval_sec` 畸形（字符串、空值）做了归一化，一条脏配置只影响它自己，不再让整轮定时任务停摆，其它任务照常触发。
- 第八轮稳定性与资源治理（清单 1–7）：`app/resilience_core.py` 提供 cgroup 内存水位四级控制（超限排空空闲实例并拒绝新建）、磁盘配额与最旧优先清理、实例健康度三态、CDP 主动探针、批量并发闸门、崩溃自动拉起（默认关闭、限频）与优雅退出钩子；主面板「工具 → 运维治理 → 系统健康」可查看水位、探测实例、调整阈值与手动排空/清理。详见 `CHANGELOG-第八轮-稳定性与资源治理.md`。
- 第四轮审计修复（前端稳定性与可访问性）已并入本文：断网 / DNS / 跨域失败时统一显示中文提示「网络连接失败，请检查网络后重试」，不再露出英文「Failed to fetch」（业务错误文案不变）；提示条容器加了 `aria-live="polite"`、错误级提示动态置 `role="alert"`，读屏软件可播报；全部弹窗支持按 `Esc` 关闭并具备 dialog 语义与基础焦点管理，`Esc` 优先于输入框快捷键拦截、且只关最上层弹窗，纯键盘用户可开关任意弹窗；弱网下 401 自动换票在超时重试时重建请求控制器与计时，不继承已中止的信号，不再因换票慢误报超时；同源多标签页之间新增 `storage` 事件同步配置 / 监控清单 / 分组 / 主题 / lastView 等状态，避免旧内存态覆盖新写入，其中 `apiKey` 属敏感项——外部变更只提示刷新、不静默替换。
- **另行排期、本批明确不做**（如实记录，避免误认为已完成）：M-60（全 JS 收敛为 IIFE 全局命名空间）、M-61（前端加载顺序改为显式清单）、i18n 运行时拼装串的参数化翻译、640px 响应式布局的真机截图验证（当前仅有 CSS 规则与 jsdom 断言，未做真机多设备截图）；以及 **arm64 原生 Chrome for Testing 支持**（官方 arm64 包存在性未验证，本版本不做 `TARGETARCH` 分支，见「镜像精简说明」）。
