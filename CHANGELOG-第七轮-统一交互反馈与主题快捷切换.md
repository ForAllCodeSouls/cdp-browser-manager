# 第七轮：统一交互反馈与主题快捷切换

> 基线：`b3351de`（第六轮，P1-3 会话取证包完成，P0/P1-1~P1-4 全部收口）。
> 目标：按产品打磨规则落地「全站交互反馈统一、深/浅一键切换、高危操作二次确认、小屏适配与可访问性」，只优化现有功能，不新增业务功能。

## 一、共享反馈原语（`00-shared.js`）

新增 `CDMP_SHARED.toast(msg, type, opts)` 与 `CDMP_SHARED.ask(opts)`，样式只注入一次（`<style id="cdmp-shared-ui-style">`），颜色全部走主题变量，深浅主题自动跟随，不引入任何外部依赖。

| 原语 | 行为 |
|---|---|
| `toast` | 成功绿（`ok`）/ 警告黄（`warn`）/ 错误红（`error`），默认主色；停留 2600 / 3600 / 4600ms；`warn`、`error` 使用 `role=alert` 立即播报，其余 `status`；小屏（≤560px）改为底部通栏 |
| `ask` | 统一确认 / 输入弹窗，返回 Promise：确认类 `true/false`，输入类 `string/null`；Esc 取消、Enter 确认；危险确认默认焦点在「取消」，回车不误执行；Tab 焦点循环、点击遮罩取消、`aria-modal` / `role=dialog` |

## 二、独立页面不再使用原生弹窗

| 页面 | 改造前 | 改造后 |
|---|---|---|
| `/cast` | `prompt()` 新建标签 | `CDMP_SHARED.ask` 输入弹窗（默认 `about:blank`） |
| `/devtools` | `prompt()` 新建标签、`confirm()` 关闭标签、`alert()` 凭证过期 | 共享 `ask`（关闭为危险确认）/ 共享 `toast` |
| `/sniff` | `alert()` / `confirm()` 提示与删除 | 共享 `toast` / `ask`（删除取证包等二次确认） |
| 主面板新建标签（`03-instances.js`） | `prompt()` | `CDMP_SHARED.ask`，与全站风格一致 |

`07-sniff.js` 的 `askBox` 改为约定式调用共享层，原 `window.confirm` 降级分支删除（共享层必定先加载）。

## 三、深色 / 浅色一键切换

- 主面板顶栏新增 `#btnThemeQuick`（线性日/月图标 + 当前明暗文字），点击在深色与浅色之间切换；角色主题视为浅色系，点击回到深色。图标同步切换 `#i-sun` / `#i-moon`，标签写入 `data-i18n` 以跟随语言切换。
- `theme-init.js` 新增 `current()` / `isLight()` / `toggleDarkLight()`，并维护所有 `[data-theme-toggle]` 按钮的 `aria-pressed`；写入 `localStorage` 后其它页面通过 `storage` 事件自动跟随。
- `cast / quiet / share / devtools / sniff` 五个独立页面顶栏统一接入 `.theme-tgl` 按钮（同一线性太阳图标）。
- 主题切换瞬间挂 `html.theme-anim` 约 260–300ms 做颜色/边框/阴影过渡，避免硬切闪变；`prefers-reduced-motion: reduce` 下不启用。首屏初始化不加动画。

## 四、体验与适配细节

| 项 | 改动 |
|---|---|
| 工具菜单越界 | `toggleToolMenu` 打开后按 `getBoundingClientRect` 判断：底部空间不足加 `.up` 向上展开，左侧不足加 `.left`；菜单最大高度 `calc(100vh - 76px)` 可滚动 |
| 审计日志 | 新增搜索框（输入防抖 160ms、纯前端过滤动作/sid/主机/详情/时间）；显示「匹配 x / 总数」；「复制」按钮复制当前筛选结果并 Toast 提示；加载失败/无匹配给出明确空状态 |
| 高危删除二次确认 | 删除脚本片段、实例模板、定时任务、录制、保险库密钥统一改为 `ask(..., {danger:true})`，成功/失败均有 Toast 反馈；定时任务切换增加失败捕获与不存在提示 |
| Toast 时长与语义 | 管理页与共享层一致：成功 2600ms、警告 3600ms、错误 4600ms；`warn` 升为 `role=alert`；小屏 Toast 通栏居中 |
| `/quiet` 重连 | 切换实例/标签重新连接时清空旧请求列表与详情文本，避免串页和 requestId 碰撞 |
| `/share` 倒计时 | `setInterval` 改由 `CDMP_SHARED.registerTimer("shareExpire", ...)` 登记，避免重复初始化叠加 |
| 可访问性 | 独立页面按钮/输入/下拉/链接统一 `:focus-visible` 焦点环；取证弹窗补 `aria-label` |
| 视觉一致性 | 顶栏按钮沿用 `btn-icon`；弹窗按钮圆角、hover/focus 过渡与主面板一致 |

## 五、风险点与兼容性

- `newTarget()` 不再回退原生 `prompt()`：`00-shared.js` 在所有相关页面均为前置脚本，若人为移除该脚本，按钮会直接返回而不弹窗（安全失败），不会报错。
- `setTheme` 会在非主题中心打开状态下也重绘主题网格并尝试聚焦隐藏卡片，`focus()` 对隐藏元素不生效且已 `try/catch`，无副作用；如需可后续加 `if (themeMask.open)` 守卫。
- `theme-anim` 期间用 `!important` 覆盖过渡，仅维持 220ms，不会影响悬停/展开等常态动画。
- 共享弹窗支持多实例：若前一个 `ask` 未结束又触发新的 `ask`，两个弹窗会同时存在；实际交互中均有焦点与键盘闭环，后续如有需要可加单例队列。

## 六、验证结果

| 项 | 结果 |
|---|---|
| `node test_shared_ui.js`（新增） | **72 通过 / 0 失败**：共享 Toast 类型/时长/`role`、`ask` 确认/输入/危险默认焦点/Esc/Enter/遮罩点击、五个独立页接入与一键按钮、页面引包、原生弹窗清零、审计搜索/复制、删除确认等 |
| `node test_sniff_ui.js` | **144 通过 / 0 失败**（新增 15 项：脱敏即时保存、关键字防抖、取证包时间与大小、Esc 关闭、交互无 JS 异常） |
| `node test_devtools_page.js` | **74 通过 / 0 失败**（新建/关闭标签改走共享弹窗、不再使用原生 prompt/confirm） |
| `npm run test:ci` | 全量通过，0 失败（已纳入 `test_shared_ui.js`） |
| `python -m unittest discover -p "test_*.py"` | **867 通过 / 7 跳过**，与第六轮持平（本轮未改后端） |

## 七、自检建议

1. 主面板顶栏点「深色/浅色」按钮：立即切换、无闪变，图标与文案同步；刷新后保持；打开 `/sniff`、`/cast`、`/devtools`、`/quiet`、`/share` 应跟随同一主题，且各页顶栏按钮可独立切换并回写。
2. 主面板删除脚本片段/模板/定时任务/录制/密钥：弹出自定义确认框，默认焦点在「取消」，按 Esc 取消、按 Enter 不删除；确认后出现绿色成功 Toast。
3. `/sniff` 点取证包删除：出现危险确认框；确认后列表刷新并提示。正常路径不再出现浏览器原生弹窗。
4. 窄屏（≤560px）触发 Toast 应贴底通栏；打开「工具」菜单在窗口底部时应向上展开且可滚动。
5. 打开审计日志：输入关键字过滤计数正确，点「复制」粘贴应为当前筛选结果。
