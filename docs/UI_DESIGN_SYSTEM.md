# UI 设计系统（v4.1 / Wave 26 起生效，Wave 27 推广到全部四页，Wave 29 补齐排版与工艺）

> 这份文档是**约束**，不是介绍。它写的是"界面必须长成什么样、代码必须怎么写、
> 哪些写法会被测试拦下来"。改界面前先读 §1、§2、§6；改样式前先读 §3、§7、§10。
>
> 相关文件：`ui/src/styles/fluent.css`（Fluent 2 层）、`ui/src/styles/base.css`（排版 /
> 墨色 / 语义 / 间距令牌）、`ui/src/styles/controls.css`（表格工艺 / 空状态 / 骨架屏）、
> `ui/src/sound.ts`（合成音）、`ui/src/components/PopoverMenu.tsx` /
> `CollapsibleBar.tsx` / `EmptyState.tsx`（三个原语）、
> `tests/test_v4_ui_governance.py`（本文件的机器可执行版本）、根目录 `AGENTS.md`。

---

## 0. V4.1（Wave 29）新增的四条硬法则

Wave 26/27 立的是"披露预算"，Wave 29 立的是**排版与工艺**——同样会被测试拦下：

| 法则 | 一句话 | 守卫 |
| --- | --- | --- |
| **Single-Primary-CTA** | 一个区块同时只能有一个 `.btn.primary` | `tests/test_v4_wave29.py` |
| **自然高度** | `autoHeight` 的单元不许跨行（`grid-row: auto`），不许留死空白 | `tests/test_v4_wave29.py` |
| **类型阶梯** | 六级字号全部走 `--lm-text-*`，标题必须压过等宽的 DOI | `tests/test_v4_ui_governance.py` |
| **空状态统一** | 空状态一律 `<EmptyState>`，不许再写裸 `<p className="empty-note">` 新文案 | `tests/test_v4_wave29.py` |

---

## 1. Single-Header Law（唯一标题法则）

**一个页面在任意时刻只能有一个 H1 级别的标题来源，就是顶栏 `.topbar-title`。**

- 页面组件里**禁止**再出现 `<h1 className="page-title">`。历史上的"顶栏写一遍
  「发现与导入」，页面里再写一遍「发现与导入」"是纯粹的视觉噪声：两行同样的字
  占掉 40px 垂直空间，还把用户的第一眼注意力从输入框引到一句废话上。
- 页面内的分组标题用 `<h2>`/`<h3>`，或者干脆用一句 `.cmd-title`（12px 600）。
- 顶栏标题取自 `NAV_TITLES[nav]`，与左侧导航同一份来源，改名只改一处。
- 例外：错误页（`fatal` 分支）没有导航，它自己就是整页，允许保留 `<h2 className="page-title">`。

**顶栏高度固定 44px**（`--lm-topbar: 44px`，见 `ui/src/styles/base.css`）。这是
Windows 11 标题栏的实测高度；超过 44px 会让内容区在 1080p 上少掉一整行表格。

---

## 2. 披露预算（Tier-1 / Tier-2）

界面上每个控件都要先回答一个问题：**它一年被点几次？**

| 层级 | 定义 | 呈现方式 | 允许的数量 |
| --- | --- | --- | --- |
| **Tier-1** | 每天都要点的（解析、送入队列、切页） | 直接可见，`.btn.primary` / `.btn` | 每屏 ≤ 3 个 |
| **Tier-2** | 偶尔改一次的（筛选、布局、解析选项、扫描范围） | 收进 `.cmd-trigger` + `PopoverMenu` | 不限，但**必须**收起来 |
| **Tier-3** | 一年点一次的（主题、音效、字体） | 进设置页，不占主界面 | — |

硬性规则：

1. **Tier-2 控件不允许平铺。** 输入条右边最多四个控件，其中只有一个是
   `.btn.primary`。筛选条件、布局预设、解析开关一律走 `PopoverMenu`。
2. **筛选生效时只留一个点。** `.dot-indicator`（5px 圆点）贴在触发按钮右上角，
   不允许把"已选 3 个筛选条件"写成三个药丸横在标题下面。
3. **统计数字用一句话，不用一摞徽章。** `.stat-inline` 的形态是
   `已选 <b>12</b>`，数字加粗、标签弱化；禁止再出现「已选 12」「共 240」「已确认 180」
   三个不同底色的大方块。
4. **低频面板默认收起。** Zotero 缺 PDF 面板、失败明细、原始引文这类"点开才看"
   的内容用 `CollapsibleBar`，收起时**一行 36px**：标题 + 一句摘要 + 徽章 + 动作。
5. **解析完成后输入条自动折叠成 36px 摘要行**，只保留"上一次解析了什么"和「展开输入」。
   用户第二次进来时，视线应该直接落在结果表上，而不是又看一遍空输入框。

**反例（Wave 26 之前真实存在过）**：发现页有 3 行堆叠的筛选药丸 + 1 行独立的
「均衡 ▾」布局行 + 1 行 Zotero 面板 + 顶栏 3 个徽章。仅"页面头部"就吃掉 260px。
现在的对应预算：**输入条 36px + 结果工具条 36px + 底栏 36px**。

### 2.1 四页的现状（Wave 27 起全量合规）

Wave 26 只把「发现与导入」改成了单行命令条，另外三页仍然顶着
`<h2 className="page-title">` + 一摞徽章 + 一排平铺按钮。Wave 27 把同一套预算
推广到**全部四页**，所以下面这张表就是"每一页第一行该长什么样"的答案：

| 页面 | 单行命令条（Tier-1） | 收进弹层（Tier-2） | 折叠面板 |
| --- | --- | --- | --- |
| 发现与导入 | 文件条 36px + 解析条 + 结果工具条 | 「筛选 ▾」+「选项 ▾」+ 布局图标 | Zotero 缺 PDF |
| 文献库 | 库选择 + 一句统计 + 视图分段 + 搜索 + 多选 + 刷新 | 「管理 ▾」＝登记库 / 扫描入库 / 打开目录 / 导入 Zotero / 删除库 / 布局预设 | 库维护（去重 / 整理） |
| 下载与补齐 | 目标库 + 队列数 + 开始 / 暂停 + 刷新 | 「更多工具 ▾」＝启动 Chrome / 置顶 / 导出清单 / 继续补齐 / 允许单页 / 清空未完成 / 布局预设 | — |
| 待核实与报告 | 作业选择 + 状态分段 + 一句统计 + 刷新 | 「导出 ▾」＝CSV / JSON / DOI 清单 / 未完成清单；「布局」图标 | — |

三条推论，写在这里免得下一波再讨论一遍：

1. **统计数字永远是一句 `.stat-inline`**。文献库的 `3 库 · 242 文献 · 260 文件`
   比三个不同底色的徽章好读，而且不随窗口宽度换行。
2. **布局预设不再独占一行**。`ModuleGrid` 的 `hideBar` 把自带工具条藏起来，
   预设入口搬进各页自己的弹层；切换仍然走同一个 `choosePreset`（`GridHandle`），
   持久化与拖拽编辑一字未改。
3. **折叠条只在有"整块低频面板"的页面出现**：发现页（Zotero 缺 PDF）、
   文献库（库维护）。下载页与报告页的面板本身就是主视野，折叠它们只会多一点点击。

---

## 3. Fluent 2 表面契约（`fluent.css`）

所有材质都从**现有主题变量**派生，绝不为某个主题写死颜色。这样 Dracula、Win11 Dark、
GitHub Light 三个主题共用同一套规则。

### 3.1 令牌

| 令牌 | 含义 | 来源 |
| --- | --- | --- |
| `--lm-ease-out` | 出场曲线（快进慢出） | `cubic-bezier(0.16, 1, 0.3, 1)` |
| `--lm-ease-spring` | 弹性曲线（轻微过冲） | `cubic-bezier(0.22, 1.12, 0.36, 1)` |
| `--lm-dur-fast` | 悬停/按压 | `140ms` |
| `--lm-dur-mid` | 展开/弹层 | `200ms` |
| `--lm-rim` | 顶部 1px 镜面细线 | `color-mix(in srgb, #fff 10%, transparent)` |
| `--lm-rim-strong` | Reveal 微光用 | `color-mix(in srgb, #fff 18%, transparent)` |
| `--lm-shadow-card` | 卡片：环境光 + 接触影 | 两层 `color-mix(#000 …)` |
| `--lm-shadow-flyout` | 弹层：再多一层扩散 | 两层 `color-mix(#000 …)` |
| `--lm-surface-elevated` | 卡片底 | 顶部微亮渐变 + `--lm-bg-card` |
| `--lm-surface-flyout` | 弹层底（Acrylic） | `color-mix(--lm-bg-card 88%, --lm-bg)` |

主题覆盖（都在 `fluent.css` 里，就近可读）：

- `:root[data-theme="light"]` → 白玻璃边必须更实（`rgba(255,255,255,0.65)`），阴影更浅。
  浅底上 10% 白的 1px 高光等于不存在。
- `:root[data-contrast="high"]` → 镜面线换成 `--lm-fg` 派生描边，层次从"透明度"改成"实线"。

### 3.2 三条视觉纪律

1. **材质 = 一条内高光 + 一条外描边。** `.card` / `.popover-flyout` / `.collapsible-bar`
   统一 `box-shadow: inset 0 1px 0 var(--lm-rim), var(--lm-shadow-card)`。
   不允许再给某个卡片单独写 `border: 1px solid #333`。
2. **Reveal 微光只给大目标。** `.btn.primary` / `.nav-item` / `.cmd-trigger` 三个选择器，
   由 `App.tsx` 里**一个** document 级 `pointermove` + rAF 合并写 `--rx` / `--ry`，
   CSS 用 `radial-gradient(120px circle at var(--rx, 50%) var(--ry, 50%), …)` 画。
   **表格行永远没有这一层**：500 行 × 1 个监听 = 滚动掉帧。
3. **按压反馈是 `scale(0.985)`。** 不是改背景色、不是加边框、不是 `translateY`。
   0.985 足够"有手感"，又不会让 12px 的中文抖成模糊。

---

## 4. 动效契约

| 场景 | 动画 | 时长/曲线 |
| --- | --- | --- |
| 弹层出现 | `lm-pop-in`：`translateY(-4px) scale(0.985)` → 无 | `--lm-dur-mid` / `--lm-ease-spring` |
| 折叠栏展开 | `grid-template-rows: 0fr → 1fr` | `--lm-dur-mid` / `--lm-ease-out` |
| 折叠栏箭头 | `rotate(0 → 90deg)` | `--lm-dur-mid` / `--lm-ease-spring` |
| 导航活动条 | `height` + `background` | `--lm-dur-mid` / `--lm-ease-spring` |
| 悬停/按压 | `background` / `border-color` / `transform` | `--lm-dur-fast` / `--lm-ease-out` |

**折叠动画必须用 `0fr → 1fr`，不许量高度。** 量高度（`scrollHeight` + 内联
`max-height`）在内容变化时会跳、在字体加载后会错、在 `ResizeObserver` 里会打环。

**收起的折叠内容必须真的离开 Tab 顺序。** `0fr` 只是视觉上没了，焦点还进得去，
所以 `.collapsible-inner` 在收起态写 `visibility: hidden`，展开态 `visible`。
不要用 `hidden` 属性——它会和 grid 动画打架（元素直接不进布局，动画无从谈起）。

### 4.1 两条减弱动效入口

必须**同时**支持，缺一条就是半个功能：

```css
@media (prefers-reduced-motion: reduce) { /* 系统偏好 */ }
:root[data-motion="reduced"] * { /* 设置里的「动效模式 = 减弱」 */ }
```

减弱时保留**淡入**（它帮用户理解"东西从哪来"），去掉**位移、缩放、旋转**。
`App.tsx` 在设置变化时把 `document.documentElement.dataset.motion` 同步成
`"reduced"` / `"full"`；`reducedMotion` 为真时 Reveal 微光的 `pointermove` 监听
**根本不挂**（既不测量也不写变量）。

---

## 5. 微交互音效契约（`ui/src/sound.ts`）

**纯合成，没有音频文件。** `OscillatorNode` + `GainNode`，Web Audio 现场算波形，
所以便携包里不需要多一个 `sounds/` 目录，也不会有采样率/解码失败。

```ts
configureSound({ enabled: boolean, volume: number }): void
playSound(kind: "tap" | "toggle" | "expand" | "success" | "warn"): void
disposeSound(): void
```

| kind | 用在哪 | 形态 |
| --- | --- | --- |
| `tap` | 切页、点动作按钮 | 1180→880Hz，18ms，triangle |
| `toggle` | 开关、终端坞开合 | 720Hz 再 1080Hz，共 28ms |
| `expand` | 展开弹层、展开折叠栏 | 420→780Hz，45ms，sine |
| `success` | 解析完成、裁决落地 | 587.33Hz 再 880Hz，120ms |
| `warn` | 解析失败、裁决失败 | 196Hz 再 165Hz，90ms |

**五条硬规则：**

1. **悬停与键盘输入永远静音。** 不允许给 `onMouseEnter`、`onKeyDown` 接音效——
   打字音是这类"精致感"设计的头号翻车点。
2. **`AudioContext` 懒建。** 第一次 `playSound` 才创建（浏览器的自动播放策略要求
   必须由用户手势触发），在此之前一切是 no-op。
3. **永不抛异常。** 浏览器不支持、上下文被挂起、`resume()` 被拒——全部吞掉。
   音效是装饰，装饰不能把主流程搞挂。
4. **24ms 最小间隔。** 连续点击不叠成噪音。
5. **音量与开关必须持久化。** `ui_sound_enabled` / `ui_sound_volume` 存在
   `portable.py` 的配置里，`0` 是合法值（不是"没设置"），所以读的时候
   要判 `typeof === "number"`，不能写 `value || 0.35`。

包络：6ms 起音 + 指数衰减。**不要**用线性 `linearRampToValueAtTime` 收尾——那是
"咔"一声，指数衰减才是"嗒"。

---

## 6. 原语清单（用现成的，别再造）

### `PopoverMenu`（`ui/src/components/PopoverMenu.tsx`）

```tsx
<PopoverMenu label="筛选" trigger="筛选" items={[{ id, label, checked, hint }]} onSelect={…} />
<PopoverMenu label="选项" iconOnly={<Settings2 size={14} />}>{children}</PopoverMenu>
```

- 面板 `createPortal` 到 `document.body`。**原因**：`.content` 带
  `container-type: inline-size`，它会让 `position: fixed` 的后代以它为包含块，
  直接渲染在树里会跟着内容区滚动/裁剪。
- 定位在 `useLayoutEffect` 里算：贴底时自动翻到上方，超出右边界时左移。
- 关闭：`pointerdown`（capture）点外面、`Escape`（并把焦点还给锚点）、`resize`。
- 打开播 `expand`，选中播 `tap`。
- `is-placed` 类名是动画开关：定位算完才加上，否则会看到弹层"先出现在错误位置再跳过去"。

### `CollapsibleBar`（`ui/src/components/CollapsibleBar.tsx`）

```tsx
<CollapsibleBar title="Zotero 缺 PDF" summary="缺 12 · 无附件 3" badge="12"
                actions={<button …/>} defaultOpen={false}>…</CollapsibleBar>
```

- 受控（`open` + `onOpenChange`）与非受控（`defaultOpen`）都支持。
- `summary` 是一句话现状，`badge` 是数字；**两者都不换行**，长了就省略。
- `actions` 放在标题右侧，点它不触发折叠（`stopPropagation` 在按钮自己身上）。

### 其它已存在的类

`.cmd-bar`（36px 单行命令条）、`.cmd-trigger`（紧凑触发按钮）、`.seg-control`
（无边框分段器，`is-active` 浮起一层）、`.stat-inline`（安静统计行）、
`.dot-indicator`（5px 状态点）。

---

## 7. CSS 天花板（硬约束，测试会拦）

**`ui/src/styles/` 下每张样式表必须严格少于 700 行。**

守卫在 `tests/test_v3_wave13.py`。它做三件事：

1. 遍历目录下每个 `.css`，断言 `len(lines) < 700`；
2. 断言 `app.css` 的 `@import` 列表**完全等于** `EXPECTED_CASCADE`（顺序也算）；
3. `tests/style_source.py::read_stylesheet()` 会把 `@import` 像打包器一样展开——
   也就是说测试读到的行数就是用户浏览器里那份 CSS 的行数。

### 为什么是 700 而不是"别太长"

`@import` 在 Vite 构建时是**内联**的，`app.css` 的 import 顺序**就是**层叠顺序。
一张 2000 行的表意味着：找一条规则要在两千行里滚、改一条规则无法判断它会被谁覆盖、
code review 时 diff 全是噪声。700 行大致等于"一屏半能看完一个主题域"。

### 新样式往哪放

| 内容 | 去处 |
| --- | --- |
| 新页面/新组件的独有规则 | 对应的 `pages.css` / `discover.css` / `library.css` |
| 跨页面的控件语言（按钮、分段器、弹层、折叠） | `fluent.css` |
| 主题令牌 | `themes.css` |
| 设置页专用 | `appearance.css` |

**加新表的三步**（缺一步测试就红）：

1. 建 `ui/src/styles/<name>.css`，控制在 500 行内；
2. 在 `app.css` 的 import 列表**末尾**追加 `@import "./<name>.css";`
   （放末尾是因为新表通常是对已有规则的增强，必须后写才能赢）；
3. 在 `tests/test_v3_wave13.py::EXPECTED_CASCADE` 末尾加 `"<name>"`。

### 提交前自检清单

- [ ] 每张表 `< 700` 行（`wc -l ui/src/styles/*.css`）
- [ ] 没有写死主题色：颜色要么是 `var(--lm-*)`，要么是 `color-mix()` 派生
- [ ] 新类名出现在 `fluent.css` 之前没有同名规则（否则你在和旧规则打架）
- [ ] 动效有减弱分支（两条入口都写）
- [ ] 折叠内容在收起态 `visibility: hidden`
- [ ] 没有给列表行加 `pointermove` 监听
- [ ] `cd ui && npx tsc --noEmit && npm run build` 通过
- [ ] 新增中文文案已进 `ui/src/i18n/en.ts`（`tests/test_v3_wave9.py` 会查重、查缺）

---

## 8. 可访问性与安全红线

- **焦点**：弹层 `Escape` 关闭后焦点回到锚点；折叠内容收起时不可 Tab 到。
- **对比度**：`data-contrast="high"` 下所有镜面线改用前景色派生，不允许只靠透明度分层。
- **不写用户文件**：任何 UI 操作都不得写 `zotero.sqlite`、`prefs.js`。
  Zotero 面板上的「只读扫描 · 不写 zotero.sqlite、不改 prefs.js」是**承诺**，
  不是装饰文案。
- **不做批量磁盘删除**：界面上不提供"清空/批量删除文件"的入口。归档、移动走审批门。
- **不硬编码个人路径**：用户名、桌面/文稿目录名、任何 `盘符:\` 形式的绝对路径，
  一律不得出现在源码与文档里（`tests/test_v4_ui_governance.py` 会扫）。
  路径从便携根派生，解释器从 `pyproject.toml` 声明的 `>=3.11` 取。

---

## 9. 机器可执行的清单（v4.0 全量）

`tests/test_v4_ui_governance.py` 是这份文档的"编译产物"。改界面前跑一遍它，
比读一遍本文更快。它现在守的是**四页共同**的六条：

| 断言 | 覆盖范围 | 违反时的症状 |
| --- | --- | --- |
| 页面里没有 `<h1>`，也没有 `className="page-title"` | 全部页面 / 四个常驻页 | 顶栏与页内两行同样的字 |
| 四页都 `import PopoverMenu` 且真的 `<PopoverMenu>` | 四个常驻页 | 二级控件又平铺成一行 |
| 发现页与文献库都用 `CollapsibleBar` | 两个密集页 | 低频面板常年占着半屏 |
| 四页都没有「均衡 ▾」独立行，且都传 `hideBar` | 四个常驻页 | 布局入口又长出一行 chrome |
| 四页都有 `cmd-bar` + `stat-inline` + `cmd-trigger` | 四个常驻页 | 统计退回一摞彩块 |
| 每张 `ui/src/styles/*.css` 严格 `< 700` 行 | 整个样式目录 | 找一条规则要滚两千行 |

Wave 27 的额外一条：**卫生断言本身不许包含个人路径的字面量**。测试文件里写死
用户名，等于为了让断言通过而先把不该提交的东西提交了一遍——所以
`test_v4_ui_governance.py` 与 `test_v4_wave26.py` 都改用三条通用正则
（用户目录 / 盘符根路径 / 凭据前缀），并且这两份文件**自己也在被扫的名单里**。

---

## 10. 排版、墨色与工艺（v4.1 / Wave 29）

这一节是 §3 的补集：§3 讲**材质**（表面、阴影、动效），这里讲**字、色、距、形**。
四者都从 `base.css` 的令牌出发，任何一处写死像素都会让下一波把它改回去。

### 10.1 类型阶梯（Type Ramp）

六级，全部在 `base.css` 里定义；**每一级同时钉住字重与行高**——只改字号不改字重，
"标题更醒目"这件事就只做了一半。

| 令牌 | 值 | 字重 | 用途 |
| --- | --- | --- | --- |
| `--lm-text-page` | 15px | 600 | 顶栏标题、设置页主标题（`letter-spacing: -0.01em`） |
| `--lm-text-section` | 13px | 600 | 卡片标题 / 分组标题 |
| `--lm-text-title` | 13.5px | 500 | **文献标题**——表格里的主信息（`line-height: 1.42`） |
| `--lm-text-body` | 13px | 400 | 正文（`line-height: 1.45`） |
| `--lm-text-meta` | 12px | 400 | 辅助说明 / 统计标签（`line-height: 1.4`） |
| `--lm-text-mono` | 12px | 400 | DOI / 文件名 / 哈希 |

**为什么标题必须压过 DOI**：一张文献表里，用户的任务是"认出这篇论文"，不是
"核对这串 `10.1016/j.xxx`"。原来的表格所有单元格同一个字号，于是等宽的 DOI
与中文标题一样重，眼睛每次都要先解析一遍哪些是 ID 才能找到标题。

落地形态（`controls.css`）：

```css
.table td.mono, .table td.c-year, .table td.c-num { font-size: var(--lm-text-mono); color: var(--lm-ink-2); }
.table td.c-title, .table td.ellip.is-title { font-size: var(--lm-text-title); font-weight: 500; color: var(--lm-ink-1); }
```

**数字一律 `tabular-nums`**：`td` / `th` / `.stat-inline` / `.c-year` / `.c-num` /
`.dist-count` / `.chip-n` / `.progress-pct`。数字列一歪，整列就难读。

### 10.2 四级墨色（4-Tier Ink）

全部用 `color-mix()` 从 `--lm-fg` 派生，所以 Dracula / Win11 Dark / Win11 Light /
高对比四套主题共用同一套规则，**不为任何一个主题写死颜色**。

| 令牌 | 派生 | 用途 |
| --- | --- | --- |
| `--lm-ink-1` | `var(--lm-fg)` | 主信息：标题、当前值 |
| `--lm-ink-2` | 80% | 次要信息：等宽 DOI、正文 |
| `--lm-ink-3` | 56% | 表头、辅助说明、页签 |
| `--lm-ink-4` | 38% | 计数角标、最弱一档 |

`:root[data-contrast="high"]` 把 2/3/4 级抬到 **92 / 78 / 62%**：高对比的诉求
恰恰是"弱化文字也要能看清"，而不是"把字调淡"。

### 10.3 双模语义色板（WCAG AA ≥ 4.5:1）

前景与底色**成对**定义，浅色与深色各一档，两档都要过 AA。深色档必须挂在
`:root[data-theme="dark"]` 上（主题引擎写的是属性，不是媒体查询），**同时**写
`prefers-color-scheme` 兜底——缺一条就是半个功能。

| 语义 | 浅色前景 | 深色前景 | 底色 |
| --- | --- | --- | --- |
| ok | `--lm-ok-fg` `#1f7a3d` | `#6fd98d` | `--lm-ok-bg` = `color-mix(#35c46a 16%)` |
| warn | `--lm-warn-fg` `#8a5a00` | `#f0c05a` | `--lm-warn-bg` = `color-mix(#f5b64b 18%)` |
| danger | `--lm-danger-fg` `#b3261e` | `#ff9d94` | `--lm-danger-bg` = `color-mix(#c62828 14%)` |
| info | `--lm-info-fg` `var(--lm-accent)` | 同左 | `--lm-info-bg` = `color-mix(--lm-accent 14%)` |

**字面色是允许的例外**：语义色必须跨主题保持同一个含义，跟着主题变反而错。

### 10.4 4/8px 间距标尺

`--lm-space-1: 4px` / `2: 8px` / `3: 12px` / `4: 14px` / `5: 16px`。

| 位置 | 值 |
| --- | --- |
| 卡片内边距 | 14px（`--lm-space-4`） |
| 区块之间（动作行 → 过滤条） | 12px（`--lm-space-3`） |
| 工具条到表格 | 10px |
| 按钮组内部 | 6px |

**禁止让两个不同职责的控件贴在一起**：Stage-3 的动作行与出版商过滤条之间必须
有 12px 的缝，否则用户会以为那是同一个控件的一部分。

### 10.5 Single-Primary-CTA Law（单一主按钮法则）

**一个区块在任意时刻只能有一个 `.btn.primary`。**

反例（Wave 28 的真实现场）：Stage-3 里「一键校园网补齐」和「批量校验归档」都是
实心主按钮。并排两个填充色块等于告诉用户"这两个一样重要"，于是两个都不重要。

正确做法是让主 CTA **跟着状态走**：Stage-3 里，`stagingPdfCount > 0` 时主按钮是
「批量校验归档」（下一步显然是归档），`=== 0` 时主按钮是「一键校园网补齐」
（下一步是去补齐），另一个渲染成干净的 `.btn`。

### 10.6 自然高度（`autoHeight` 不许跨行）

`ModuleGrid` 的 `.grid-cell` 默认用 `height: calc(--row-span * 112px + …)` 精确
等于它跨的行高。`autoHeight` 的单元是例外——**它必须 `grid-row: auto`**。

反例（Wave 28 的真实现场）：收起态的 `CollapsibleBar`（约 40px）被
`grid-row: span 2` 钉在 240px 的轨道里，下面留着约 200px 死空白；Acquisition 页
空闲态的 Stage-2 卡同理，在 Stage-3 上方顶出一个大空盒。

三处一起改才是修复：

1. `ModuleGrid.tsx`：`autoHeight` 时内联 `gridRow` 写成 `"auto"`（不跨行）；
2. `.grid-cell.is-auto-height { min-height: 0; align-self: start; grid-row: auto; }`；
3. `.grid-body:has(> .grid-cell.is-auto-height) { grid-auto-rows: auto; }`
   —— 轨道下限 112px 会让 36px 的收起条仍然占 112px。

### 10.7 Fluent 表格工艺（`controls.css`）

- **毛玻璃吸顶表头**：`position: sticky; top: 0; z-index: 2; backdrop-filter: blur(12px);
  background: color-mix(--lm-bg-card 88%, transparent); color: var(--lm-ink-3); 11.5px/600`。
  滚动的行从表头下面**透过去**而不是被一块实色切掉。
- **36px 舒适行高**：`12.5px` 的中文配 `6px` 内边距只有 28px，横向扫读时找不到下一行起点。
- **悬停染色 ≤ 3%**：4% 在深色主题下已经是一条明显的横条。
- **Win11 式选中指示**：`box-shadow: inset 2px 0 0 var(--lm-accent)` 的左侧 2px 强调条，
  **不是**整行换底色——整行底色会盖住单元格自己的语义色（状态徽章、错误码）。
- **横向滚动条不压最后一行**：`.table-wrap` 留 8px 底部内边距。

### 10.8 空状态标准（`<EmptyState>`）

四页共有十处空状态，各自长得不一样：有的贴左上角、有的居中、有的 12px、有的 13px，
读起来像是"程序没写完"而不是"这里暂时没有东西"。现在只有一种形态：

```tsx
<EmptyState icon={<Search size={18} />} title={t("无匹配文献")}
            hint={t("换一个搜索词，或放宽筛选条件再试")} action={<button …/>} compact? />
```

- 一枚 40px（`compact` 时 28px）的淡圆光晕图标 + 500 字重的标题（`--lm-ink-2`）
  + 12px 的安静提示（`--lm-ink-3`，`max-width: 42ch`）+ 可选动作。
- **文案仍由调用方过 `t()` 传入**：本组件只负责形态，不负责造句，
  `tests/test_v3_wave9.py` 的 i18n 契约一字不变。
- **骨架屏** `.skeleton-list` / `.skeleton-row`：与真实行同高的灰条 + 1400ms 横向微光。
  不用 spinner——spinner 只说"在转"，骨架屏说的是"马上会有一张表"。
  `@media (prefers-reduced-motion: reduce)` 与 `:root[data-motion="reduced"]`
  两条入口下**静止**（大面积闪烁对前庭敏感用户不友好）。

### 10.9 图标描边、滚动条与双层焦点环

- `.app svg.lucide { stroke-width: 1.6; }`：默认的 2 在 13px 字号旁边偏重，会抢标题的注意力。
- **滚动条 7px**：静止 16% 前景色（几乎看不见），悬停 40%，按压 54%；
  `::-webkit-scrollbar-corner` 透明，不留实色方块。
- **Fluent 2 双层焦点环**：`outline: 2px solid var(--lm-accent); outline-offset: 2px;`
  加一圈 `box-shadow: 0 0 0 2px color-mix(--lm-bg 88%)`。偏移那一圈让环与控件之间
  留一条底色缝，否则深色主题里强调色环会直接融进按钮边框。

### 10.10 新样式往哪放（Wave 29 的分配）

| 内容 | 去处 | 余量 |
| --- | --- | --- |
| 类型阶梯 / 四级墨色 / 语义色板 / 间距标尺 / 图标描边 / 滚动条 / 焦点环 | `base.css` | 378 行 |
| 表格工艺 / 空状态 / 骨架屏 | `controls.css` | 250 行 |
| `ModuleGrid` 自然高度 | `workspace.css` | 58 行 |
| Stage-3 间距与出版商过滤条 | `pipeline.css` | 158 行 |

**`fluent.css`（自帽 < 500）与 `library.css`（695 行）不许再增长**——它们离天花板
只剩 2 行与 5 行。
