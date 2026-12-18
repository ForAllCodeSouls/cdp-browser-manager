# 变更说明：主题中心完善 · 暗色立绘 · 图标主题化 · 全页面覆盖

> 同步给团队用。涉及提交：主题中心 `432c294`、细节修复 `6eed71f`、健壮性补强 `24cc04b`，以及本次「暗色立绘 + 图标 + 页面覆盖」提交。
> 适用范围：管理页与 4 个独立页面（抓屏 / 同屏 DevTools / 低暴露抓包 / 只读分享），Docker 与免 Docker 二进制两种部署形态。

## 一、这次改了什么

### 1. 主题中心（6 套主题）
- 入口：管理页顶栏「工具 → 切换主题」，打开主题中心弹窗。
- 主题：深色 / 浅色（基础）+ 4 套二次元少女角色主题——樱·初雪、星野·夜曲、绯月·夜宴、青柠·夏日。
- 每套主题 = 一组 CSS 颜色变量 +（角色主题）右下角立绘装饰层 `.theme-art`。
  - 立绘为纯 CSS 渐隐遮罩、不拦截指针事件；正在观看实例画面、打开运行日志抽屉或监控主面板时自动淡到近乎无形，窄屏隐藏。
  - 深色 / 浅色卡片用主题自身配色画迷你界面预览，角色主题卡片直接用立绘缩略图。
- 持久化与同步：存 `localStorage.uiTheme`（白名单校验，脏值回退深色），随 UI 偏好经 `/api/prefs` 跨主机同步；`storage` 事件只改本页 DOM 不写回，避免多标签页 ping-pong；同浏览器内其它标签页切换主题时实时跟随。
- 无障碍与多语言：卡片有 `aria-pressed`，切换后焦点保留在选中卡片；卡片的主题名 / 描述 / 「使用中」角标随中 / 英 / 日切换；`color-scheme` 让原生控件（下拉选项弹层 / 复选框 / 日期选择器 / 滚动条）跟随明暗。
- 健壮性：`localStorage` 被禁用（沙箱 iframe / 隐私模式）时自动回落深色，不影响其它初始化。

### 2. 立绘：统一暗色调（本次重做）
- `app/static/themes/` 下 4 张立绘全部重新生成为**暗色调低亮度版本**（低高光、氛围光），深色主题下不再刺眼；`mint` 原先是明亮夏日风，现已改为深青夜景。
- 仍为本项目自制生成的**原创角色**，不取自任何既有作品 / IP，仅作界面装饰；版权归生成素材本身，项目不主张任何第三方角色版权。
- 输出为主图 `*.webp`（宽 760）+ 卡片缩略图 `*-thumb.webp`（宽 420），Pillow 压缩，单文件 30–120 KB；PNG 原图不入库。
- 浅色系主题（light / mint）下立绘层自动降低存在感，避免干扰阅读。

### 3. 图标主题化（本次新增）
- **浏览器标签 favicon**：内联 SVG，按当前主题切换窗口描边色——深色 `#5b8cff`、浅色 `#3b6fe0`、樱 `#ff7eb6`、星野 `#4fc8ff`、绯月 `#e2495c`、青柠 `#16a88a`；标签圆点与锁形用对应暖色点缀。管理页与 4 个独立页面均已接入。
- **桌面程序图标**：新增 `app/static/favicon.ico`（深底 + 蓝框 + 琥珀色锁，固定深色主题样式，多尺寸 16/32/48/64/128/256），PyInstaller 打包时写入 Windows exe（`cdp-manager.spec` 的 `icon=`），非 Windows 平台由 PyInstaller 自动忽略。

### 4. 四个独立页面接入主题（本次新增）
- 页面：`/cast`（抓屏）、`/devtools`（同屏 DevTools）、`/quiet`（低暴露抓包）、`/share`（只读分享）。此前各自内联一套固定深色变量，不跟随主题中心。
- 新增 `app/static/theme-vars.css`：定义 light + 4 角色主题的 `html[data-theme]` 变量块，覆盖通用变量与各页特有的 `--bar / --on / --ok / --ok-bg / --warn-bg / --danger-bg`；深色不设 `data-theme`，沿用各页原 `:root` 深色值。
- 新增 `app/static/js/theme-init.js`：启动时读本地主题偏好并写 `data-theme`、换 favicon 色；监听 `storage` 事件跨标签页跟随；暴露 `window.CDMP_THEME_INIT` 供页面按需调用。
- 页面里原先写死的深色块已改为语义变量（如 cast / share 的舞台背景 `#0c0e14` → `var(--surface-2)`，devtools 的状态药丸 `#303134` → `var(--on)`，share 的徽标 → `var(--accent)` + `var(--accent-soft)`）。`share.html` 全屏看图的纯黑底与深工具栏属刻意设计，保留。

## 二、文件清单

| 文件 | 变更 |
| --- | --- |
| `app/static/themes/*.webp`、`*-thumb.webp` | 4 张立绘重做暗色调并重新压缩 |
| `app/static/favicon.ico` | 新增：深色主题 exe 图标（多尺寸 ICO） |
| `app/static/theme-vars.css` | 新增：独立页面共享主题变量（light + 4 角色主题） |
| `app/static/js/theme-init.js` | 新增：独立页面主题引导 + favicon 换色 |
| `app/templates/cast.html` / `devtools.html` / `quiet.html` / `share.html` | 引入主题样式与脚本；写死深色改为语义变量 |
| `app/templates/index.html` | 引入主题引导脚本；主题中心弹窗与 i18n 文案 |
| `app/static/js/06-boot.js` | 主题中心渲染 / 切换 / 焦点 / 脏值回退 / storage 去重 / favicon 同步 |
| `app/static/js/01b-i18n-extra.js` | 主题名 / 描述 / 「使用中」等中英日词条 |
| `app/static/panel.css` | 角色主题变量块、立绘层、卡片预览与 hover、color-scheme |
| `cdp-manager.spec` | 写入 exe 图标；打包包含主题新资源 |
| `README.md` / `功能说明.md` | 主题中心、立绘、图标、页面覆盖说明 |
| `test_theme_ui.js` / `test_theme_pages.js` | 主题中心与主题覆盖回归测试（均已接入 `npm run test:ci`） |

## 三、验证结果

- 前端 `npm run test:ci`：**全套件 EXIT=0**（含 `test_theme_ui.js` 109 项、`test_theme_pages.js` 55 项）。
- 后端 `python -m unittest discover -p "test_*.py"`：**全部通过**（7 项按环境跳过）。
- 真实浏览器（Edge 无头）实测：
  - 主题中心在英文界面下标题、6 张卡片名 / 描述 / 「In use」全部翻译正确，切回中文还原；
  - `color-scheme` 随主题在 `dark` / `light` 间切换；刷新后主题与 localStorage 保持；
  - 6 套主题 × 4 个独立页面：背景色与强调色逐项比对全部正确，无 JS 异常；
  - storage 事件跨标签页跟随且不写回 localStorage。

## 四、注意事项（给团队）

1. **新增主题的方法**：在 `panel.css` 加 `html[data-theme="<id>"]` 变量块与 `.theme-art` 规则，在 `06-boot.js` 的 `THEMES` 数组登记，放入 `app/static/themes/<id>.webp` 与 `<id>-thumb.webp`；若希望独立页面也支持，还要在 `theme-vars.css` 加对应变量块，并在 `theme-init.js` 的 `IDS` / `PALETTE` 中登记。
2. **favicon 与 exe 图标的关系**：favicon 随主题换色（内联 SVG），exe 图标为固定深色（`.ico`），二者刻意不同——桌面快捷方式不该随网页主题变色。
3. **独立页面不提供主题切换 UI**：它们跟随管理页写入的本地偏好；在独立页面内改主题请回管理页操作。
4. **RGB 顺序**：立绘文件 Png 原图不入库，仓库只保留 webp；如需调整亮度请在生成阶段处理，不要在运行时用 CSS 滤镜叠加（会有性能与一致性问题）。
5. **版权**：4 张立绘为项目自制原创插画，不对应任何既有 IP；对外分发时请保留 README 中的原创声明。
