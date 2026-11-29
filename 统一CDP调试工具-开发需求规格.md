# 统一 CDP 调试工具 · 开发需求规格

> 版本：v1.0（2026-11-29）｜状态：需求已与需求方确认，待开发

> ⚠️ **最终决策（2026-11-29，需求方确认）**：文档第 ③ 条「自研 DevTools 面板」已**废弃**。需求方实测后确认自研面板功能完整度远不及原生 DevTools（缺元素编辑、断点、性能火焰图、内存堆快照等），最终改为**右侧内嵌原生 `inspector.html?ws=` DevTools**。同屏壳（左侧 CDP 抓屏、顶部标签栏、导航条、60/40 分栏）保留不变。本文档保留作为需求基线存档，第 ③ 条与第 4.3/4.4/5 节中关于自研面板的规格**不再作为开发依据**；以仓库 `README.md` 与 `app/templates/devtools.html` 的原生方案为当前实现基准。第 ① ② 条（统一 CDP 抓屏、标签页切换）已按本文实现并保留。

> **落地适配说明（开发专家注）**：本工具在现有 `cdp-browser-manager` 仓库内实现，不作为独立 Electron 项目另起炉灶——被调试实例由该 manager 统一管理（含远程主机），且已有抓屏流、标签管理、多主机代理、鉴权全套能力。第 5 节技术栈"可按专家习惯调整"，故沿用 FastAPI + 原生 JS。第 4.1 节的 flat session + sessionId 路由调整为**每标签一条 WS 连 `/devtools/page/{tid}`**（page-level session，无需 sessionId），能力等价。CDP 命令通道复用已有 `/ws/inspect/{sid}/{tid}?domain=all`（已启用 Runtime/Log/Network/DOM/CSS/Page 等事件域，支持前端下发任意 CDP 命令按 id 回推 result）。

---

## 1. 一句话目标

做一个**自定义 DevTools 调试窗口**：无论目标浏览器是有头还是无头，一律通过 **CDP（Chrome DevTools Protocol）** 连接；窗口内用 **CDP 抓屏**显示页面画面，配**标签页切换**，并内置一套**以有头官方 DevTools 为蓝本改造的自研 DevTools 面板**，按钮全部映射为 CDP 命令，让无头浏览器也能获得接近有头 DevTools 的操作体验。

## 2. 核心设计原则

1. **统一走 CDP**：不依赖目标浏览器的真实窗口。有头 / 无头只是被连接对象不同，工具侧的代码、UI 完全同一套。
2. **画面只来自抓屏**：预览画面一律来自 CDP 抓屏（screencast / 截图），即使连接的是有头浏览器，也不读取真实窗口画面。
3. **DevTools 面板自研**：不内嵌官方 DevTools 前端，每个按钮自研 UI、背后映射一条（组）CDP 命令。功能集向有头官方 DevTools 看齐，弥补无头场景 DevTools 工具链弱的问题。

## 3. 总体架构

```
┌──────────────────────────────────────────────────────┐
│                  统一 CDP 调试窗口                      │
│  ┌────────────────────────────────────────────────┐  │
│  │ ① 标签页栏（targets 列表，点击切换调试对象）        │  │
│  ├──────────────────────────────┬─────────────────┤  │
│  │ ② 抓屏画面（主预览区）          │ ③ DevTools 面板   │  │
│  │ screencast 实时流 / 单帧截图    │ 仿有头 DevTools UI│  │
│  │                              │ 按钮 → CDP 命令   │  │
│  └──────────────────────────────┴─────────────────┘  │
└───────────────────────────┬──────────────────────────┘
                            │ WebSocket（CDP，如 :9222）
              ┌─────────────┴─────────────┐
        有头浏览器（headed）          无头浏览器（headless）
        （两种模式连接方式与 UI 完全一致）
```

## 4. 模块规格

### 4.1 CDP 连接管理（底层）

- 支持两种接入方式：
  - 连接已启动的浏览器：`http://127.0.0.1:9222/json` 拿 target 列表与 webSocketDebuggerUrl；
  - 由工具代为拉起浏览器：`chrome --headless=new --remote-debugging-port=9222`（无头）或 `chrome --remote-debugging-port=9222`（有头），有头/无头仅启动参数不同。
- 使用 **flat session**（`Target.attachToTarget` + `sessionId`）在一条 WebSocket 上管理多个 target，避免每标签一条连接的开销。
- 断线自动重连；重连后恢复当前选中的 target 会话。

### 4.2 ① 标签页栏

- 调 `Target.getTargets` 列出所有 `type=page` 的 target（后续可扩展 iframe / worker 的展示，第一版只需 page）。
- 监听 `Target.targetCreated / targetDestroyed / targetInfoChanged`，实时增删改标签，新开页面自动出现、关闭页面自动移除。
- 点击标签 = 对该 target `attachToTarget`，②③ 两个区域的所有 CDP 通信全部路由到当前选中 target 的 sessionId。
- 标签显示页面标题 + favicon（可由 `Page.getNavigationHistory` 或 targetInfo.url 提取），超长省略。

### 4.3 ② 抓屏画面（主预览区）

- 实时流：`Page.startScreencast { format: jpeg, quality, maxWidth, maxHeight, everyNthFrame }`，收到 `Page.screencastFrame` 即把 base64 数据渲染到 `<canvas>`，回执 `Page.screencastFrameAck`（**必须 ack，否则不再推帧**）。
- 单帧抓屏：`Page.captureScreenshot`（可带 clip），供"保存截图"按钮使用。
- 注意：screencast 只在页面**发生视觉变化时**推帧，静止页面没有新帧是正常现象；可在连接/切标签后先主动 `captureScreenshot` 一帧作为初始画面。
- `metadata.deviceWidth/Height` 用于把帧缩放绘制到画布并保持宽高比；窗口尺寸变化时用 `Page.setScreencastSize`（或重连 screencast）适配。
- 切换标签时：旧 target `Page.stopScreencast`，新 target `Page.startScreencast` 并立即抓一帧。
- 无头与有头逻辑**完全相同**（无差别，都是 CDP 抓屏）。

### 4.4 ③ DevTools 面板（有头蓝本 · 按钮映射 CDP）

UI 按有头官方 DevTools 的布局与图标风格设计（顶部工具栏 + 面板主体）。每个按钮不内嵌官方前端，而是自研组件、映射 CDP 命令。第一版功能范围（按优先级）：

| 功能 | 主要 CDP 命令 | 说明 |
|---|---|---|
| Console 控制台 | `Runtime.enable`、`Runtime.evaluate`、`Runtime.consoleAPICalled`、`Runtime.exceptionThrown` | 输入 JS、显示日志与异常，最优先 |
| Network 网络 | `Network.enable`、`Network.requestWillBeSent`、`Network.responseReceived`、`Network.getResponseBody` | 请求列表、状态码、耗时、响应体查看 |
| Elements 元素 | `DOM.enable`、`DOM.getDocument`、`DOM.getBoxModel`、`CSS.enable`、`CSS.getMatchedStylesForNode` | DOM 树查看 + 匹配样式查看（第一版只读即可，编辑为二期） |
| 设备仿真 | `Emulation.setDeviceMetricsOverride`、`Emulation.setTouchEmulationEnabled`、`Emulation.setUserAgentOverride` | 见下方模式开关 |
| 抓屏控制 | `Page.startScreencast` / `Page.stopScreencast` | 见下方模式开关 |
| 常用操作 | `Page.navigate`、`Page.reload`、`Page.captureScreenshot` | 地址栏 + 刷新 + 截图保存 |

**两个模式开关（面板上的唯一差异点）：**

- 连接**无头**浏览器时：该位置显示**抓屏开关**，默认开启（控制 ② 的 screencast 流开/关）。
- 连接**有头**浏览器时：该位置显示**设备仿真**开关（模拟手机分辨率 / UA / 触摸）。
- 除这两个开关外，两种模式的面板功能、布局、行为完全一致。

> 二期可扩展：DOM 编辑、断点调试（`Debugger` 域）、Performance（`Tracing` 域）、Application（Storage 域）。本期不实现。

## 5. 技术栈建议（供开发专家参考，可按其习惯调整）

- **推荐**：Electron 或纯 Web + 本地 Node 服务；前端任意（Vue/React 均可），CDP 通信用 `chrome-remote-interface`（Node）或直连 WebSocket 自行封装。
- 核心依赖能力只有三个：HTTP（拿 target 列表）、WebSocket（CDP 双向消息，含 sessionId 路由）、Canvas（渲染抓屏帧）。
- 无需 Playwright/Puppeteer 封装层——本工具直接裸用 CDP 协议，以便精确控制每个按钮的映射命令。

## 6. 验收标准

1. 分别对 `--headless=new` 与有头模式启动的 Chrome 连接成功，除两个模式开关外 UI 与行为完全一致。
2. 标签页栏实时反映浏览器的开/关页，点击切换后 1 秒内抓屏与 DevTools 面板跟随切换到新 target。
3. 无头模式下主预览区持续显示页面画面；页面静止时保持最后一帧，变化时自动更新。
4. Console 能执行 JS 并回显日志/异常；Network 能列出请求并查看响应体；Elements 能浏览 DOM 树与匹配样式。
5. 有头模式打开设备仿真开关后，抓屏画面按模拟分辨率渲染（`Emulation.setDeviceMetricsOverride` 生效）。
6. 断开浏览器后给出明确提示，浏览器重启后可一键重连并恢复状态。

## 7. 已知注意点（开发时避坑）

- `Page.screencastFrame` 必须 ack，否则推帧会停。
- screencast 的 `scale` 需按 deviceWidth/drawSize 换算鼠标坐标，二期做"点击画面操作页面"时要用到（本期仅预览可不实现）。
- `--headless=new` 与旧 `--headless` 的能力有差异，建议固定要求新版模式。
- 一条 WebSocket 多 sessionId 时，**每条消息必须带 sessionId**，否则会落到浏览器级会话而报错或无效。
- 无头模式下没有真实窗口事件，页面加载完成的感知依赖 `Page.loadEventFired` / `Page.frameStoppedLoading`。
