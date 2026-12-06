# LiteratureManager v3.0.0 (First Public Release)

> **v3.1 Wave 11 更名说明 / Renamed in v3.1 Wave 11**
> 从 v3.1 Wave 11 起，两个可执行文件按功能命名：`LiteratureManager.exe` 是桌面窗口（`console=False`，双击即开、无黑框），`litman-cli.exe` 是命令行工具（`console=True`）。下文写于 v3.0.0 发布当时，其中的 `LiteratureManagerUI.exe` 即今日的 `LiteratureManager.exe`，文中 `LiteratureManager.exe --tui` 所指的 TUI 工作台已在 Wave 11 移除。
> Since v3.1 Wave 11 the pair is named by function: `LiteratureManager.exe` is the windowed desktop app (`console=False`, double-click, no console) and `litman-cli.exe` is the CLI (`console=True`). The text below is the original v3.0.0 note: its `LiteratureManagerUI.exe` is today's `LiteratureManager.exe`, and the `--tui` workbench it mentions was removed in Wave 11.

本地优先的文献管理器首个公开版本：**免安装、便携、可审计**，把「找到 → 拿到 → 验过 → 归档」做成一条三阶段流水线。
The first public release of a local-first literature manager: **portable, auditable**, turning “find → fetch → verify → archive” into one three-stage pipeline.

---

## 下载 / Downloads

| 文件 / File | 说明 / Notes |
|---|---|
| `LiteratureManager-v3.0.0-win64-portable.zip` | Windows 10/11 64-bit 便携包，解压即用 / Portable build for Windows 10/11 64-bit, unzip and run |
| `SHA256SUMS.txt` | 校验值清单，请先核对再运行 / Checksums — verify before running |

```powershell
# Windows PowerShell 校验示例 / Verification example
Get-FileHash .\LiteratureManager-v3.0.0-win64-portable.zip -Algorithm SHA256
# 与 SHA256SUMS.txt 中的值逐字符比对 / compare with the value in SHA256SUMS.txt
```

---

## 核心亮点 / Highlights

### 中文

- **便携免安装**：配置、数据库、缓存、日志、报告、备份全部待在便携目录内，不写 `%APPDATA%`、不写注册表，整体拷走即可换机继续用。
- **三种外壳一份数据**：Win11 WebView2 桌面窗口、Textual 终端界面（`--tui`）、完整非交互 CLI，共用同一个便携根目录与数据库。
- **内置中／英双语**：界面语言支持「跟随系统 / 简体中文 / English」，切换即时生效并自动保存。
- **Stage 1 发现与导入**：DOI、引文、JSON 批次、PDF 参考文献提取；`DIRECT/A/B/C` 档位筛选；行内人工核实并经 Crossref / OpenAlex 补齐书目；一键复制已勾选 DOI。可选本机 GROBID 提升 PDF 解析精度。
- **Stage 2 自动获取与校验归档**：12 个内置合规来源 + 自定义源插件；本库/跨库复用；PDF 技术校验 + 书目身份校验；两段式与无人值守两种模式；单页预览自动拦截。
- **Stage 3 校园网补齐（可选增强）**：内置终端 <kbd>Ctrl</kbd> + <kbd>`</kbd>、专属隔离 Chrome/Edge（调试端口默认 `9333`，永不占用 `9222`）、按出版商分组、遇验证自动跳过并在右下角提醒、Pass-2 一键继续、批量校验归档。
- **文献库浏览与安全整理**：秒搜与目录浏览；「生成只读计划 → 审阅勾选 → 显式确认执行」的两阶段去重与整理。
- **首次公开即带新手引导**：「帮助与关于」提供环境自检（GROBID / 数据源 / CodeBuddy / 文献库数量）与 5 组图文教程；设置页每个数据源、GROBID、终端、CodeBuddy 都可一键跳转到对应教程。

### English

- **Portable, no installer**: config, database, cache, logs, reports and backups all live inside the portable folder — no `%APPDATA%`, no registry, copy the folder to move machines.
- **Three shells, one dataset**: a Windows 11–style WebView2 window, the Textual TUI (`--tui`), and a complete non-interactive CLI, all sharing one portable root and one database.
- **Bilingual out of the box**: follow the system, or pin Simplified Chinese or English; the switch applies immediately and saves itself.
- **Stage 1 · Discover & import**: DOIs, citations, JSON batches, PDF reference extraction; `DIRECT/A/B/C` tier filters; inline manual review with Crossref / OpenAlex bibliography fill; one-click copy of selected DOIs. Optional local GROBID improves PDF parsing.
- **Stage 2 · Automatic acquisition, validation, archiving**: 12 built-in compliant sources plus custom source plugins; same-library and cross-library reuse; technical PDF validation plus bibliographic identity validation; two-stage and unattended modes; single-page previews rejected.
- **Stage 3 · Campus-network completion (optional)**: built-in terminal (<kbd>Ctrl</kbd> + <kbd>`</kbd>), a dedicated isolated Chrome/Edge on debug port `9333` (never `9222`), publisher grouping, automatic skip with a non-intrusive corner notification on a verification wall, one-click Pass-2, and batch validate & archive.
- **Library browsing and safe tidying**: instant search and disk browsing; two-phase dedup and tidying — read-only plan → review and tick → explicit confirmation.
- **Onboarding ships with the first release**: **Help & about** provides an environment check (GROBID / sources / CodeBuddy / libraries) plus five illustrated tutorial groups, and every source, GROBID, terminal and CodeBuddy row has a `?` that jumps straight there.

---

## 首次使用 / First run

1. 解压 `LiteratureManager-v3.0.0-win64-portable.zip` 到任意可写目录（例如 `D:\LiteratureManager`）。/ Unzip into any writable folder, e.g. `D:\LiteratureManager`.
2. 双击 **`LiteratureManagerUI.exe`** 打开桌面窗口；需要终端界面时用 `LiteratureManager.exe --tui`。/
   Double-click **`LiteratureManagerUI.exe`** for the desktop window; use `LiteratureManager.exe --tui` for the terminal UI.
3. 零配置即可跑通：**① 文献库 → 登记库** → **② 发现与导入 → 解析** → **③ 下载与补齐 → 开始下载**。/
   Zero configuration is enough: **① Libraries → register a library** → **② Discover & import → Parse** → **③ Download & complete → Start download**.

首次运行会自动创建 `config` / `data` / `cache` / `logs` / `reports` / `backups` / `temp` 七个目录。
The first launch creates the seven folders `config` / `data` / `cache` / `logs` / `reports` / `backups` / `temp`.

---

## 安全与合规 / Security and compliance

- 仅监听回环 `127.0.0.1:0`，每次启动随机生成 256-bit 会话 Token，校验 `Origin` 并下发 CSP；外部主机无法访问。/
  Loopback-only `127.0.0.1:0` with a fresh 256-bit session token per launch, `Origin` validation and CSP; unreachable from outside.
- 密钥只从系统环境变量读取，永不写入 `settings.json`、日志、HTTP 响应或通知。/
  Keys are read from system environment variables only and never written to `settings.json`, logs, HTTP responses or notifications.
- 只对接合法开放获取与机构授权来源；`scihub` 永久策略锁定（`E_POLICY_LOCKED`），不提供任何绕行。/
  Lawful open-access and licensed sources only; `scihub` is permanently policy-locked (`E_POLICY_LOCKED`) with no workaround.
- 绝不自动点击验证码、不自动等待过关、不做反爬绕过；遇验证只跳过该出版商并提醒你人工处理。/
  No automatic CAPTCHA clicking, no automated waiting, no anti-bot circumvention — a wall makes the app skip that publisher and ask you.
- 绝不编造书目（ADR-0002）；破坏性操作必须显式审批（ADR-0003）；`archive_verified` 是 `SUCCESS` 唯一写入者。/
  No invented bibliography (ADR-0002); destructive work needs explicit approval (ADR-0003); `archive_verified` is the sole writer of `SUCCESS`.

---

## 系统要求 / System requirements

- **Windows 10 / 11, 64-bit**（Windows 11 推荐）；无需管理员权限。/ Windows 10 or 11, 64-bit (11 recommended); no admin rights needed.
- **Microsoft Edge WebView2 Runtime**：Windows 11 与打过更新的 Windows 10 通常已自带；若桌面窗口无法启动，请安装 Evergreen Runtime（或改用 `LiteratureManager.exe --tui`）。/
  **Microsoft Edge WebView2 Runtime**: usually present on Windows 11 and updated Windows 10; if the desktop window fails to start, install the Evergreen Runtime (or fall back to `LiteratureManager.exe --tui`).
- 可选：本机 GROBID（Docker 或 Java 11+）以提升 PDF 解析精度；可选：CodeBuddy CLI + 校园网登录态用于 Stage 3。/
  Optional: local GROBID (Docker or Java 11+) for better PDF parsing; optional: CodeBuddy CLI plus a campus login for Stage 3.

---

## 已知说明 / Notes

- Stage 3 依赖本机已配置的 CodeBuddy CLI 与校园网登录态，属于**可选增强**；不配置不影响 Stage 1 / Stage 2。/ Stage 3 depends on a locally configured CodeBuddy CLI and campus login; it is an **optional add-on** and Stages 1 / 2 work without it.
- 单个出版商接口的可用性取决于你的机构订阅与官方配额，缺密钥时该源显示为「未生效」，不影响其它源。/ Per-publisher availability depends on your institutional subscription and API quotas; a missing key only disables that source.
- 首次运行若被 SmartScreen 提示，请先核对 `SHA256SUMS.txt` 再决定是否放行。/ If SmartScreen warns on first run, verify `SHA256SUMS.txt` before deciding to proceed.

**License**: [MIT](../LICENSE) · Copyright (c) 2026 LiteratureManager Contributors (lateautumn271-afk)
