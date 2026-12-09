# AGENTS.md — 给在本仓库里干活的智能体

本文件是**操作纪律**。任何改动（人写的或智能体写的）都要先过这一页。
界面相关的详细规则在 [`docs/UI_DESIGN_SYSTEM.md`](docs/UI_DESIGN_SYSTEM.md)，两者互为引用：
本文说"不许做什么"，那份文档说"应该做成什么样"。

---

## 0. 环境

| 项 | 值 |
| --- | --- |
| 解释器 | 任意 CPython ≥ 3.11（`pyproject.toml` 的 `requires-python`）；用本机约定的那个，别把绝对路径写进仓库 |
| 仓库根 | 本文件所在目录 |
| 前端 | `ui/`（Vite + React + TypeScript） |
| 测试 | 仅标准库 `unittest`，无 pytest 依赖 |

### 0.1 模型路由（操作者规定，两类任务不共用同一个模型）

| 任务类型 | 模型 | 思考强度 | 窗口 |
| --- | --- | --- | --- |
| 涉及前端（UI / 样式 / 组件 / 交互，含前后端联调） | `minimax-m4` | 高（high） | 600K |
| 纯后端（Python / CLI / MCP / 解析 / 管道 / 适配器 / 测试） | `deepseek-v4.1-flash` | 极致（max） | 600K |

判断口径：只要改动落到 `ui/` 或需要同时改前后端，就按前端档；只改 `src/`、`tests/`、
`tools/` 的，走后端档。不要在同一个波次里两个模型混跑同一条改动链。

常用命令（都在仓库根执行，`python` 指上面那个解释器）：

```bash
# 全量测试（约 4 分钟，2200+ 条）
python -m unittest discover -s tests -t .

# 单个模块
python -m unittest tests.test_v4_wave26 -v

# 前端类型检查 + 构建
cd ui && npx tsc --noEmit && npm run build

# 样式表行数（必须全部 < 700）
wc -l ui/src/styles/*.css
```

---

## 1. 安全与隐私红线（不可协商）

1. **不写用户的 Zotero 数据。** 永不写 `zotero.sqlite`、永不写 `prefs.js`、
   永不 `ATTACH` 到正在运行的 Zotero 库去改数据。只读快照必须复制到临时目录、
   以 `query_only` 打开、读完立刻删。
2. **文献获取规则（最高优先级）**：这条压过任何检索、下载任务。
   - **默认状态**：仅执行 L1 合法渠道——OA 页面、预印本库、机构库、校园数据库、
     Unpaywall、OpenAlex、NSTL、馆际互借等；**不调用任何影子库下载逻辑**。
   - **唯一开关**：`enable_shadow_library_fallback`（`settings.json` 布尔值，默认 `false`）。
     关闭时：影子库相关逻辑完全禁用，不做任何尝试。手动开启后：流程顺序不变——必须先依次
     跑完全部 L1 合法获取流程、记录每一条失败原因，确认全部无法获取之后，才走影子库下载
     备选链路。
   - **开启前强制输出风险告知**（`SHADOW_FALLBACK_RISK_NOTICE`，逐字输出，不许改写成
     "开启后可用"之类的软话术）：影子库资源未经版权许可，存在法律、安全风险，开启即代表
     使用者自行承担全部后果。
   - **禁止行为**：开关未打开时，不得自动接入 SciHubDownloader 逻辑。`_vendor/scihub_dl`
     目前只在 `intake/doi.py` 里做 DOI 归一化，与获取链路无关，不得把它接进下载。
   - **落地位置**：`set_source_enabled(..., acknowledge_risk=)` 是唯一闸门，缺确认返回
     `E_SHADOW_RISK_ACK_REQUIRED` 并原样带回风险告知；CLI 走 `--acknowledge-risk`，界面先弹
     告知再问一句。`SourceChain` 把 L2 恒排链尾，且 `collect_candidates()` 只查 L1
     （L2 记 `DEFERRED_UNTIL_L1_EXHAUSTED`）——L2 的唯一入口是
     `collect_last_resort_candidates(..., l1_exhausted=True)`，未穷尽 L1 时零请求。
     `LastResortShadowAdapter` + `acquisition/shadow_scihub.py`（纯标准库解析内核）受
     **`enable_shadow_library_fallback=True` + `l1_exhausted=True` 双重门控**才解析镜像；
     `pipeline/orchestrator.py` 只在阶段 A（快车道）+ 阶段 B（全量 L1）都没产出
     `VERIFIED` PDF 时才进阶段 C，且进之前先把 L1 失败补写进 `source_attempts`；
     `source == "scihub"` 的下载才换浏览器 UA + 同源 Referer，TLS 校验级别不变
     （证书失败按 `tls_cert` 硬故障熔断该镜像），验证码只回 `CAPTCHA_REQUIRED` 供人工处理；
     MCP 的 `run_oa_download` 先克隆配置并强制 `enable_shadow_library_fallback=False`，
     不暴露任何 L2 工具。
3. **不提供批量磁盘删除。** 界面上不允许出现"清空/批量删除文件"的入口。
   归档与移动一律走审批门（ADR-0003）。
4. **不硬编码个人路径与密钥。** 源码、测试、文档里都不得出现用户名、桌面/文稿
   目录名、任何 `盘符:\` 形式的绝对路径，也不得出现 token / key / cookie。
   路径一律从便携根派生（`litman.portable`），解释器取 `requires-python` 声明。
5. **不绕过人机验证。** 遇到验证码就停下来问用户，绝不自动处理。

---

## 2. 界面红线

细则见 [`docs/UI_DESIGN_SYSTEM.md`](docs/UI_DESIGN_SYSTEM.md)。这里只列"会被测试拦下"的：

1. **Single-Header Law**：页面组件里不许再出现 `<h1 className="page-title">`。
   标题的唯一来源是顶栏 `.topbar-title`。顶栏固定 44px。
2. **Tier-2 控件不许平铺**：筛选条件、布局预设、解析开关必须收进
   `PopoverMenu`（`.cmd-trigger` 触发），不许再摆一排药丸。
3. **不许重复 chrome**：顶栏不放主题名徽章、不放与当前页无关的计数徽章。
4. **CSS 天花板**：`ui/src/styles/*.css` 每张表 **严格 < 700 行**
   （`tests/test_v3_wave13.py`）。新样式优先扩现有表；确需新表时三步走：
   建表 → `app.css` 末尾 `@import` → `EXPECTED_CASCADE` 末尾加名字。
5. **动效必须有减弱分支**：`@media (prefers-reduced-motion: reduce)` 与
   `:root[data-motion="reduced"]` 两条都要写。
6. **音效只在点击/切换/展开/完成时响**：悬停与键盘输入永远静音；
   `AudioContext` 懒建、永不抛异常。
7. **新中文文案必须进 `ui/src/i18n/en.ts`**（键就是中文原句，一字不差，
   不许重复）。`tests/test_v3_wave9.py::I18nAuditTests` 会查缺查重。

---

## 3. 改代码的姿势

- **先读再改。** 尤其 `DiscoverPage.tsx`、`App.tsx`、`portable.py`——它们被十几条
  测试按字符串契约钉住（`tests/test_v3_wave*.py`、`tests/test_v30_*.py`）。
  删一个看似无用的 `t("…")` 文案，可能直接让某条契约测试变红。
- **契约测试优先于个人审美。** 如果确实要改一条只断言视觉形态的旧断言，
  必须在提交信息里写清"为什么这条断言过时了"。
- **不要顺手升版本号、不要重打包 EXE。** 版本号在 `pyproject.toml` /
  `ui/package.json` / `src/litman/__init__.py` 三处同步，由发布波次统一处理。
- **不要 `git push`。** 提交留在本地，由维护者决定何时推。
- **不要提交 `dist/`、`build/`、`.workbuddy/`、`governance/`、`nonproduction/`。**

---

## 4. 提交前检查清单

- [ ] 全量 `unittest discover` 通过
- [ ] `cd ui && npx tsc --noEmit && npm run build` 通过
- [ ] `wc -l ui/src/styles/*.css` 全部 < 700
- [ ] `git diff` 里没有个人路径、没有密钥、没有 `zotero.sqlite` 写入
- [ ] 新增中文文案已在 `en.ts` 里出现且仅出现一次
- [ ] 动效/音效开关在「减弱」与「静音」下都验证过
