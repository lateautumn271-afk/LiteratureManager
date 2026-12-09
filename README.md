# LiteratureManager

**简体中文** | [English](README.en.md)

![Version](https://img.shields.io/badge/version-v3.0.0-blue)
![Platform](https://img.shields.io/badge/Windows%2010%2F11-portable-success)
![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB)
![License](https://img.shields.io/badge/license-MIT-green)

面向科研工作者的**本地优先**文献管理器：把「找到 → 拿到 → 验过 → 归档」这条链子做成一条可审计的流水线。
免安装、免注册、不写 `%APPDATA%`，整个程序连同数据都待在一个文件夹里，拷走就能用。

---

## 简介与核心亮点

- **本地优先、便携免安装**：所有配置、数据库、缓存、日志、报告、备份都在便携目录内，不写系统注册表、不写 `%APPDATA%`、不留后台服务。
- **两种外壳，一份数据**：Win11 风格的 WebView2 桌面窗口 + 完整非交互 CLI，共用同一个便携根目录与同一个数据库（`litman-cli.exe` 无参数启动时打开的也是这个窗口）。终端工作台 TUI 已在 v3.1 移除，命令行走 `litman-cli.exe` 的子命令。
- **内置中／英双语**：界面语言可选「跟随系统 / 简体中文 / English」，切换即时生效并自动保存。
- **Win11 主题与主题插件**：自带浅色/深色/跟随系统三档，支持放置自定义主题插件（`themes/` 目录）热重载。
- **L1 合法渠道是默认态**：OA 页面、预印本库（arXiv、bioRxiv 等）、机构库、校园数据库、Unpaywall、OpenAlex、NSTL、馆际互借——默认只走这些，**不调用任何影子库下载逻辑**；开关未打开时也不会自动接入 SciHubDownloader。绝不自动绕过或处理人机验证；绝不编造作者信息。

---

## 三阶段工作流

### Stage 1 · 发现与导入

- 输入方式：DOI 列表、原始引文、JSON 批次、本地 PDF（提取其中参考文献），支持拖拽与剪贴板一键导入。
- **档位筛选**：`DIRECT`（引文自带）/ `A`（自动确认）/ `B`（人工确认）/ `C`（未定），配合「已确认 / 待核实 / 未找到」状态筛选。
- **行内人工核实**：展开原始引文 → 改 DOI → 联网经 Crossref / OpenAlex 拉取书目 → 标记为已核实并勾选；也可撤销回到解析快照。
- **一键复制 DOI**：把当前勾选条目的裸 DOI 去重后按行复制，方便丢进别的工具。
- 可选 **本地 GROBID**：启用后 PDF 参考文献抽取精度明显提升；未启动时自动回退内置解析器，流程不中断。

### Stage 2 · 自动获取与校验归档

- 来源体系：**12 个内置合规来源**（OpenAlex 全文/元数据、Europe PMC、Unpaywall、OpenAIRE、Semantic Scholar、CORE、BHL、Internet Archive、Wiley TDM、Elsevier TDM、校园网直连等）+ **自定义源插件**。
- **本库 / 跨库复用**：同一 DOI 已在库内或别的库归档过，自动复用而不是重复下载。
- **双重校验**：PDF 技术校验（页数、文本层、扫描版、哈希、异常）+ 书目身份校验（标题相似度、作者姓氏、年份）。
- 两种运行模式：**两段式**（先跑开放获取，剩下的交人工/Stage 3）与**无人值守**；单页预览自动拦截，避免把试读页当全文。
- 队列可随时暂停/继续，进度、计数与失败原因实时可见。

### Stage 3 · 校园网浏览器补齐（可选增强组件）

> Stage 3 是**可选项**：不配置也能完整使用 Stage 1 与 Stage 2。

- **内置终端**：<kbd>Ctrl</kbd> + <kbd>`</kbd> 唤出，直接驱动 CodeBuddy CLI 完成补齐。
- **专属隔离浏览器**：独立的 Chrome/Edge 调试实例，调试端口默认 `9333`（**永不占用 `9222`**——那是你日常浏览器的调试端口），登录态持久化在该独立 profile 中。
- **按出版商分组**：Springer、Nature、IEEE 等排在前，Wiley、Elsevier 等常需登录的排在后。
- **遇验证/登录自动跳过**：Pass-1 记录并跳过该出版商，同时在 Windows 右下角弹一条不抢焦点的提醒；你人工过完验证后点「已验证，继续补齐」发出 **Pass-2**（已落盘的跳过，只重试仍需人工的部分）。
- **批量校验归档**：把 `staging` 里已有的 PDF 一次性校验入库，并给出通过/失败明细与错误码。

---

## 文献库浏览与安全整理

- **秒搜**：DOI / 标题 / 作者 / 年份 / 文件全覆盖，SQLite Schema v3 的 FTS5 索引让 15,000 篇的库也能毫秒级返回（实测 0.68 ms，旧版逐行 `LIKE` 为 183 ms）；也支持按磁盘目录逐层浏览。
- **保守整理（默认）**：只动「文件名里已经没有可信书目信息」的散落 PDF，已经归位且命名正确的文件一律不动。要按模板统一重命名时才勾选**「严格规范重命名」**（CLI `--strict-rename`）。
- **误抓 DOI 拦截**：入库与补书目时，若文件自带的作者/标题与查到的 DOI 记录对不上（`E_METADATA_MISMATCH`），一律不写入并转为「待核实」——宁可留白，也不把错的 DOI 落库。
- **两阶段安全整理**：先「生成计划」（**只读**，不改动任何文件）→ 审阅（逐条显示源路径与目标路径的差异）→ 显式填写确认摘要后才执行。去重与整理都走这条路径，破坏性操作永不需要「你猜」。
- **统一进度与安全中止**：解析、下载、入库、计划、执行都走同一条 SSE 进度通道，带阶段名、已用时间、预计剩余与当前条目；任何一步都能中止，中止只会停在已完成的条目上。
- **详情视图**：文件清单、缺失标记、校验报告、归档相对路径一屏可见；右键菜单支持复制路径/标题、在资源管理器定位、直接打开 PDF。
- **待核实与报告**：集中处理 Stage 2 的 `NEED_REVIEW` / `NEED_APPROVAL` 条目，导出 `CSV` / `JSON` / DOI 清单 / 未完成清单。

---

## 快速上手（便携版 · 推荐新用户）

1. 从 **GitHub Releases** 下载 `LiteratureManager-v3.0.0-win64-portable.zip`（同页附 `SHA256SUMS.txt`），解压到任意可写目录，例如 `D:\LiteratureManager`。
2. 选中解压出的文件夹，双击：

   | 可执行文件 | 用途 |
   |---|---|
   | `LiteratureManager.exe` | **桌面窗口**（无黑色控制台窗口），日常使用就点它 |
   | `litman-cli.exe` | 命令行工具：终端、脚本、CodeBuddy / Codex 调用；无参数时也会打开同一个窗口 |

3. 三步新手流程（零配置即可跑通）：
   - **① 建库**：「文献库」→「登记库」，填名称 + 一个空目录（如在 `D:\LiteratureManager\data` 下新建）。
   - **② 解析**：「发现与导入」→ 贴 DOI / 引文 / 拖入 PDF → 「开始解析」。
   - **③ 下载**：确认条目 → 「送入下载队列」→ 「下载与补齐」选目标库 → 「开始下载」。

   首次运行会自动创建数据目录；「设置 → 帮助与关于」里可看到**环境自检**（GROBID、数据源、CodeBuddy、文献库数量）与 5 组图文教程。

---

## 可选配置（全部通过系统环境变量）

密钥**只从系统环境变量读取**，永不写进 `settings.json`、日志或任何通知。配置完成后回到软件内「设置 → 数据源与密钥」点右上角刷新按钮，即可从注册表热加载，无需重启。

| 环境变量 | 用途 | 是否必需 |
|---|---|---|
| `UNPAYWALL_EMAIL` | Unpaywall 要求带联系邮箱，覆盖最广的开放获取定位 | 用 Unpaywall 时必需 |
| `OPENALEX_API_KEY` | OpenAlex 更高配额与稳定调用 | 可选 |
| `DOFE_S2_KEY` | Semantic Scholar 补充 OA PDF 位置 | 可选 |
| `CORE_API_KEY` | CORE 机构仓储聚合下载 | 用 CORE 时必需 |
| `BHL_API_KEY` | Biodiversity Heritage Library 老文献扫描件 | 用 BHL 时必需 |
| `WILEY_TDM_TOKEN` | Wiley 官方文本挖掘接口 | 用 Wiley TDM 时必需 |
| `ELSEVIER_KEY` | Elsevier 官方接口的个人 Key | 个人使用填这个 |
| `ELSEVIER_INSTTOKEN` | Elsevier **机构** Token | 机构用户填这个 |

> **Elsevier 个人 Key vs 机构 Token**：只有个人 Key 时，官方接口只返回**单页预览**，不足以归档全文；需要机构 `ELSEVIER_INSTTOKEN`，或明确设置 `ELSEVIER_PDF_OPT_IN=1` 接受单页归档（不推荐）。

PowerShell 示例（写入当前用户环境变量，重开终端生效）：

```powershell
setx UNPAYWALL_EMAIL "you@example.com"
setx OPENALEX_API_KEY "your-openalex-key"
setx CORE_API_KEY "your-core-key"
setx WILEY_TDM_TOKEN "your-wiley-token"
setx ELSEVIER_KEY "your-elsevier-key"
# 机构用户改用： setx ELSEVIER_INSTTOKEN "your-institutional-token"
```

每个内置源需要哪些变量、去哪申请，都在软件内「帮助与关于 → 数据源与 API 密钥配置」里逐条列出，并带**可一键复制**的 `setx` 命令；「数据源与密钥」每行右侧的 `?` 按钮也直达该源的说明。

---

## 可选组件：本地 GROBID

GROBID 负责从 PDF 抽取参考文献，开了它，引文核对精度明显提升；**没启动也不影响使用**（自动降级到内置解析器）。

```bash
docker run --rm -p 127.0.0.1:8070:8070 lfoppiano/grobid:0.8.1
```

- 启动后浏览器打开 `http://127.0.0.1:8070/api/isalive`，返回 `true` 即就绪，再回「发现与导入」打开 GROBID 开关。
- **安全边界**：只连本机回环 `127.0.0.1:8070`，绝不把你的 PDF 正文发给任何外部服务器；远程 GROBID 一律不认。
- 没有 Docker 也可以装 Java 11+ 后跑源码版（`./gradlew run`），同样让服务监听 8070。

---

## 安全、隐私与合规承诺

- **只监听回环**：HTTP 服务绑定 `127.0.0.1:0`（随机端口），每次启动生成 256-bit 会话 Token，并校验 `Origin`、下发 `CSP` 等安全头；外部主机无法访问。
- **密钥不出本机**：环境变量只在内存中读取，不进 HTTP 响应、不进日志、不进配置、不进通知；设置页只显示「已配置 / 缺密钥」，从不显示值。
- **影子库只有一个开关**：`enable_shadow_library_fallback`（默认 `false`）。关着的时候影子库逻辑完全禁用、不做任何尝试；你手动打开后，流程顺序也不变——必须先把 L1 全部跑完、每条失败原因都记录在案，确认全都拿不到，才轮到兜底链路。
- **开启前强制风险告知**：影子库资源未经版权许可，存在法律与安全风险，开启即代表你自行承担全部后果。CLI 用 `litman-cli sources enable --name scihub --acknowledge-risk`，界面会先弹这段告知；程序本身永不自动抓取。
- **绝不绕过人机验证**：不自动点击验证码、不自动等待过关、不做任何反爬绕过；遇到验证只会跳过该出版商并提醒你人工处理——这一步永远由你完成。
- **绝不编造书目**（ADR-0002）：查不到就留白并标记「待核实」，不用模型幻觉补作者、年份、期刊。
- **破坏性操作必须显式审批**（ADR-0003）：去重/整理/移动一律先出只读计划，人工勾选并确认后才执行。
- **`archive_verified` 是 `SUCCESS` 的唯一写入者**：只有通过双重校验的归档才能把条目状态置为成功。

---

## 便携目录结构

```text
D:\LiteratureManager\
├─ LiteratureManager.exe        # 桌面窗口（双击即用，无控制台）
├─ litman-cli.exe               # 命令行：litman-cli.exe where --json 等全部子命令
├─ _internal\                   # 运行时依赖（请勿手动改动）
├─ web\                         # 打包好的界面资源
├─ config\                      # settings.json 等用户配置
├─ data\                        # SQLite 数据库、文献库根目录
├─ cache\                       # 可安全删除的缓存
├─ logs\                        # 运行日志（不含密钥）
├─ reports\                     # 导出的 CSV / JSON / 清单
├─ backups\                     # 数据库在线备份（带轮转）
├─ temp\                        # 下载与暂存工作区
└─ themes\                      # 自定义主题插件（可选）
```

> `config` / `data` / `cache` / `logs` / `reports` / `backups` / `temp` 七个目录在**首次运行**时自动创建；`themes` 按需创建。

---

## 代码地图（v3.1）

```text
src/litman/
├─ cli.py                    # 全部 CLI 子命令
├─ discovery/
│  ├─ DOFE_v6.py             # 参考文献解析与联网核对（唯一实现，2.9k 行）
│  └─ dofe_facade.py         # 对外窄接口：包外只经这里调用 DOFE_v6
├─ adoption/                 # 存量 PDF 入库（扫描 → 提取 → 补书目）
├─ archive/                  # 命名、计划、执行、双阶段审批（ADR-0003）
├─ server/
│  ├─ app.py                 # 组装路由 + 安全头 + 静态资源
│  ├─ task_runner.py         # 统一任务引擎（SSE 进度、心跳、安全中止）
│  ├─ library_api.py         # 文献库接口门面：统一挂载 + re-export 三个切片
│  ├─ library_shared.py      # 三者共用的 JSON / DB 错误映射 / 限额 / AppKey
│  ├─ library_browse_api.py  # 登记、FTS5 检索、浏览、打开文件、未入库探测
│  ├─ library_plan_api.py    # /plan /apply 及其 /start 孪生（ADR-0003）
│  └─ library_adopt_api.py   # AdoptManager 与三个入库端点
└─ gui/                      # WebView2 窗口外壳

ui/src/styles/
├─ app.css                   # 入口：只有 @import，顺序即层叠顺序
└─ shell / controls / themes / help / terminal / pipeline /
   library / workspace / pages / appearance / tasks .css
```

> `ui/src/styles/app.css` 现在只有 11 行 `@import`，但**顺序就是层叠顺序**：挪一行等于改样式优先级。拆分前后 `index-*.css` 的构建产物字节完全一致，所以这次重构不需要任何 `!important` 兜底。

---

## 从源码运行与自行构建（开发者）

环境要求：**Python 3.11+**、**Node.js 18+**（仅构建界面时需要）。

```bash
git clone https://github.com/lateautumn271-afk/LiteratureManager.git
cd LiteratureManager

# 1) 构建前端界面
cd ui && npm install && npm run build && cd ..

# 2) 直接运行（源码模式）
python ui_main.py          # WebView2 桌面窗口
python main.py             # 同上：无参数启动 GUI
python main.py ui          # 同 litman-cli.exe ui
python main.py --help      # CLI 子命令：init / status / intake / library / adopt / db /
                           #   validate / plan / approve / apply / manual-import /
                           #   reconcile / migrate-legacy / export / where / discover /
                           #   pipeline / sources / ui

# 3) 严格规范重命名（默认是保守整理：已就位且命名正确的文件不动）
python main.py plan --portable-root D:\LM --library my-lib --kind organize \
    --strict-rename --output plan.json

# 4) 测试（全部离线）
python -m unittest discover -s tests -t .
#   Windows 建议：设置 PYTHONPATH=src，并加 -W error::ResourceWarning
```

构建便携包与一致性校验：

```bash
python tools/build_portable_exe.py --clean      # 产出 dist\LiteratureManager\（含两个 exe + web\）
python tools/verify_exe_vs_source_a29.py        # 校验 EXE 与源码的一致性（9 项）
```

---

## 贡献者与致谢

本项目由 [@lateautumn271-afk](https://github.com/lateautumn271-afk) 发起并主导产品设计、需求定义与验收，与 AI 工程协作伙伴 **Antigravity**（架构设计、审查与质量门禁）及 **WorkBuddy**（工程实现与测试）协同构建。

开源项目的成长同样离不开使用者：感谢每一位提交 Issue、反馈问题、提出建议的朋友，你们让这个工具变得更可靠、更好用。

## 开源协议

本项目使用 [MIT License](LICENSE) 发布。

Copyright (c) 2026 LiteratureManager Contributors (lateautumn271-afk)
