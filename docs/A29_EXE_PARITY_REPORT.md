# A-29 源码版 vs Windows EXE 行为对比报告

> **v3.1 Wave 11 更新**：本报告的历史数字来自 v2.4.0 打包。自 Wave 11 起，被对比的命令行产物更名为
> `dist/LiteratureManager/litman-cli.exe`（`console=True`），桌面主程序为
> `dist/LiteratureManager/LiteratureManager.exe`（`console=False`）；`tools/verify_exe_vs_source_a29.py`
> 已改为对比前者，并额外断言后者存在、旧的 `LiteratureManagerUI.exe` 不再产出。

**脚本：** `tools/build_portable_exe.py`、`tools/verify_exe_vs_source_a29.py`
**执行日期：** 2026-11-28（v2.4.0 重打包复跑）
**结论：** **9/9 步一致**（退出码 + 关键 JSON 字段），四套目录零 `.doi_finder_data/`

---

## 1. 产物（v2.4.0）

| 项 | 值 |
|---|---|
| 路径 | `dist/LiteratureManager/LiteratureManager.exe` |
| EXE 大小 | **25,823,276 字节（≈24.63 MiB）** |
| EXE SHA-256 | `6d356234aa3dcd1d3a10bb9b3409c8a1634f6331b0ba81eafd8e2f00a0198aab` |
| 整目录大小 | **213,739,396 字节（≈203.84 MiB）**，**895 个文件**（含 `_internal/`） |
| 形式 | `--onedir` 便携目录（`dist/LiteratureManager/` 整目录一起分发） |
| 打包工具 | PyInstaller 6.22.3（本机 CPython 3.11.16） |
| 入口 | 仓库根 `main.py` |
| 版本 | `litman --version` → `litman 2.4.0` |
| 重打包原因 | v2.4.0：阶段二 10× 提速（OpenAlex 批量预取 + 快车道短路 + 多源并行扇出 + 滑窗预取）、Elsevier 逐词换行标题修复、HTTP 超时 10s→8s、`prefetch_concurrency` 设置项 |

### 1.1 v2.4.0 相对 v2.3.1 的变化（本票）

| # | 用户可见变化 | 落点 |
|---|---|---|
| 1 | 44 篇查源时间由 ~33 秒/篇降到秒级：OpenAlex 一次批量查 50 条 DOI | `builtin_sources/openalex_content.py` |
| 2 | 快车道：命中 OpenAlex 官方托管 PDF 即下载归档，其余 8 个源一次不问 | `pipeline/orchestrator.py` |
| 3 | 多源并行扇出（最多 6 线程）+ 滑窗预取（默认 4 条前瞻，可调 1–8） | `acquisition/sources.py`、`orchestrator.py` |
| 4 | Elsevier 逐词换行 PDF 不再误判：按词滑窗比对标题（`sim 0.17 → 1.0`） | `validation/identity.py` |
| 5 | HTTP 超时 10s → 8s；`prefetch_concurrency` 进设置页与 `settings.json` | `acquisition/sources.py`、`portable.py`、`tui/settings_view.py` |

回归测试：全量 **820 条**（798 基线 + 22 条 `tests/test_v24_speed_and_wordwrap_validation.py`），纯离线、100% 通过。

### 1.2 v2.3.1 相对 v2.3.0 的变化（历史，保留）

| # | 用户可见变化 | 落点 |
|---|---|---|
| 1 | 新增内置源 `openalex_content`：取 OpenAlex 官方托管的合法全文，绕开出版商 403 | `builtin_sources/openalex_content.py` |
| 2 | `OPENALEX_API_KEY` 只按域名发给 `content.openalex.org`，绝不发给第三方站点、绝不进 URL/日志/DB | `acquisition/downloader.py` |
| 3 | 新增内置源 `internet_archive`：按精确 DOI 找公开扫描 PDF（免 Key） | `builtin_sources/internet_archive.py` |
| 4 | 公开 OA 落地页里的 `<meta name="citation_pdf_url">` 会被轻提取一次并重试（只一跳、不碰出版商、不递归） | `acquisition/sources.py`、`pipeline/orchestrator.py` |
| 5 | 内置源从 7 个扩到 9 个，`content.openalex.org` 位于最高优先级 | `builtin_sources/__init__.py`、`sources.py` |

回归测试：全量 **798 条**（777 基线 + 21 条 `tests/test_v231_openalex_content_and_landing.py`），纯离线、100% 通过。

### 1.3 v2.3.0 相对 v2.2.0 的变化（历史，保留）

| # | 用户可见变化 | 落点 |
|---|---|---|
| 1 | 7 个内置 OA 源拆成独立模块，可单独停用/恢复（`config.disabled_sources`） | `acquisition/builtin_sources/`、`source_registry.py` |
| 2 | 自定义来源插件：单文件 `.py` + `PLUGIN_MANIFEST` + `create_source(context)`，导入落在 `<便携根>/config/source_plugins/` | `acquisition/source_sdk.py` |
| 3 | **导入默认停用**；未启用模块在列表与装配中零执行（只读 AST 字面量） | `source_registry.py` |
| 4 | `litman sources list/validate/import/enable/disable/remove` | `cli.py` |
| 5 | TUI 页签 5「下载来源模块」表格 + 校验/导入/启停/移除 | `tui/settings_view.py` |
| 6 | 审计修复：缺 Key/邮箱的内置源不再被强行 `enabled=True`；`../` 路径穿越拒绝；删除自定义源同时清理配置残留 | `source_registry.py` |

回归测试：全量 **777 条**（766 基线 + 11 条新增），纯离线、100% 通过。

### 1.4 v2.2.0 相对 v2.1.0 的变化（历史，保留）

| # | 用户可见变化 | 落点 |
|---|---|---|
| 1 | HAL / 机构库封面页的 `⟨10.x/y⟩` 不再被当成 DOI 冲突，按 DOI 精确匹配通过 | `validation/identity.py` |
| 2 | 出版年允许 ±1 年（online-first vs 卷期印刷年），并在证据里记 `year_exact` / `year_tolerance_used` | `validation/identity.py` |
| 3 | 首页折行成 2–3 行的长标题能被正确比对，不再因折行被判证据不足 | `validation/identity.py` |
| 4 | 封面同时印着数据集 DOI（Dryad/Zenodo/Figshare…）时，高置信同篇论文不再被一票否决 | `validation/identity.py` |
| 5 | 已下载但身份存疑的候选停在「待核实」，不会被后续镜像的 403 淹没成「失败」 | `pipeline/orchestrator.py` |
| 6 | 单条文献最多试 10 个镜像；新增 OpenAIRE（免 Key）/ CORE / BHL，PMC 双直链，BMC 直链归一化 | `acquisition/sources.py` |
| 7 | **V2.2-T1b 线上级修复**：OpenAIRE 按 COAR 词表识别 `accessRight.code = "c_abf2"`（此前只看 label，实网 100% 开放链接被静默跳过）；`pid` 带 `https://doi.org/` / `doi:` 前缀时先清洗再比对 | `acquisition/sources.py` |

回归测试：全量 **733 条**（702 基线 + 31 条 `tests/test_v22_validation_and_oa_sources.py`），纯离线、100% 通过。

### 1.5 v2.1.0 相对 v2.0.1 的变化（历史，保留）

| # | 用户可见变化 | 落点 |
|---|---|---|
| 1 | 下载链一次问四个官方免费源，PMC/HAL/arXiv 落地页自动转 PDF 直链，HTML 响应立刻跳过并换镜像 | `acquisition/sources.py`、`acquisition/downloader.py` |
| 2 | GROBID 复选框默认勾选，离线预览与联网检索都生效；回环强制直连不吃代理；本机没起时秒级降级 | `tui/discovery_view.py`、`discovery/pdf_grobid.py` |
| 3 | 页签 1「一键无人值守运行」变真端到端（无确认结果时从输入跑完整条链），逐条 `[i/N]` 进度 | `tui/discovery_view.py` |
| 4 | 页签 1 / 2 共享一把全局作业锁，同一时刻只允许一个批次作业；按钮同步置灰/恢复 | `tui/app.py`、两个页签视图 |
| 5 | 页签 4「说明」列给出中文原因 + 原始错误码，标题列用 `works` 表补全；摘要指向 `logs/litman.log` | `tui/review_report_view.py`、`pipeline/errors.py` |
| 6 | `jobs.stage` 不再永远 `QUEUED`（`RUNNING` → `COMPLETED` / `PAUSED`） | `db/database.py`、`pipeline/orchestrator.py` |

回归测试：全量 **702 条**（694 基线 + 8 条 `tests/test_v21_tui_ux_and_progress.py`），纯离线、100% 通过。

`dist/` 与 `build/` 均在 `.gitignore` 内，**未提交**。旧产物（v2.3.1）与 `_vendor` 下的陈旧 `__pycache__` 被整体移入 `%TEMP%\lm-v231-archive-20261128-223134` 归档目录而非批量删除，避免触发安全删除拦截。

### 1.6 v2.0.1 相对 v2.0.0 的四处根治（历史，保留）

| # | 生产缺陷 | 根治手法 |
|---|---|---|
| Fix 1 | 页签 2 切学科库无限死循环 + 主线程全盘 `rglob` 卡死 | 程序侧 `Select` 赋值一律 `with select.prevent(Select.Changed)`；选项列表缓存，未变不 `set_options`；`app.set_target_library` 值相同直接返回；页签 3 改为**后台线程单次 `os.walk`** + `generation` 防旧结果覆盖 |
| Fix 2 | 硬关终端后 `.litman.lock` 残留，6 小时内打不开库 | 锁载荷改 JSON（`pid`/`process_started_at`/`created_at`/`exe`），兼容老式纯数字；`OpenProcess`+`GetProcessTimes` 判活并识别 **Windows PID 复用**（启动时间差 > 5 s）；死锁立即回收，活锁严格 `E_DB_LOCKED`；`atexit` + `SetConsoleCtrlHandler` 兜底释放 |
| Fix 3 | `E_DB_LOCKED` 时 `paths`/`config` 没赋值，设置页误报「便携目录尚未初始化」 | `_open()` 拆两段：先便携根+配置+DOFE 收编，再开数据库；新增全页签可见 `#startup-banner`（含错误码 + 「重试打开数据库」）；依赖数据库的方法返回消息带出真实原因 |
| Fix 4 | 用户关窗后无从排查 | 新增 `litman/runtime_log.py`：`<便携根>/logs/litman.log`，脱敏 URL 凭证 / `api_key=` / `Bearer`，>5 MiB 轮转 `.1`，不可写时静默 `None` |

回归测试：`tests/test_v201_lock_and_tui_perf.py`（19 条，全离线）。

## 2. 打包时必须显式携带的资源

`package-data` 对冻结环境无效，以下资源靠 `--add-data` 进入包内：

| 资源 | 包内位置 | v2.4.0 是否变化 |
|---|---|---|
| `src/litman/store/schema.sql` | `litman/store` | 否 |
| `src/litman/db/schema_v1.sql` | `litman/db` | 否 |
| `src/litman/tui/workbench.tcss` | `litman/tui` | 否（仍为 7,094 字节；本票未改样式） |
| `src/litman/_vendor/`（含 `scihub_dl`） | `litman/_vendor` | 否 |

`litman.discovery` / `litman.pipeline` / `litman.tui` / `litman.runtime_log` 的全部子模块由 `--collect-submodules litman` 收集；`textual` 子模块与 `pymupdf`、`sqlite3` 一并打入。**`_vendor` 绝不加 `--paths` 或 `--hidden-import scihub_dl`**（原因见第 3 节）。

实测确认包内 `_internal/litman/tui/workbench.tcss`（7,094 字节，与源一致）、`_internal/litman/_vendor/{scihub_dl,VENDOR_MANIFEST.json,LICENSE}`、`_internal/pymupdf/`、`textual-8.2.8.dist-info` 全部到位。

## 3. 两次真实失败（v1.0.1 历史，如实保留）

| 现象 | 原因 | 处理 |
|---|---|---|
| EXE `intake` 报 `No module named 'scihub_dl'` | `_vendor` 不是 Python 包，`--collect-submodules litman` 不会收集它；而 `intake/doi.py` 运行时才把该目录加入 `sys.path` | 增加 `--add-data` 把 `_vendor` 作为数据随包 |
| 加了 `--paths src/litman/_vendor` 后报 `VendorIdentityError` | PyInstaller 把 `scihub_dl` 收集到了 `_internal/scihub_dl`（顶层），而 vendor 身份校验要求它必须位于 `litman/_vendor` 下 | **移除** `--paths`/`--hidden-import scihub_dl`，只保留数据随包 |

第二条值得强调：**vendor 身份校验在冻结环境里照样生效**，并且正确拒绝了路径不符的副本。这不是打包 bug，是安全属性起了作用。

## 4. 对比方法

两套环境各自独立：

- 工作目录：`<temp>/cwd-source` 与 `<temp>/cwd-exe`（**故意不同 CWD**，用来发现「偷偷写 CWD 或 AppData」的行为）
- 便携根：`<temp>/portable-source` 与 `<temp>/portable-exe`
- 学科库：`<temp>/lib-source` 与 `<temp>/lib-exe`
- 语料：
  - `docs/examples/sample_dois.txt`（5 条 DOI，`intake` 用）
  - 临时合成单页 PDF（含 DOI/作者/年份/标题，`validate` / `manual-import` 用）
  - 临时合成单页 PDF（`References` 标题 + **8 条**参考文献，`discover` / `pipeline` 用）
  - 临时生成 `lm.bib_batch.v1` 批次（1 条已归档 DOI，`pipeline` 无人值守用）

三条 v2.0 新步骤全部带 `--offline --no-grobid`，**不发起任何网络请求**。

## 5. 九步结果

| # | 步骤 | 源码退出码 | EXE 退出码 | 关键字段（两侧相同） |
|---:|---|---:|---:|---|
| 1 | `init` | 0 | 0 | ✅ `ok=true`, `settings_created=true` |
| 2 | `library add` | 0 | 0 | ✅ `ok=true`, `files_touched=0` |
| 3 | `intake` | 0 | 0 | ✅ `ok=true`, `pending=5`, `invalid_rows=0` |
| 4 | `validate` | 0 | 0 | ✅ `ok=true`, `decision=VERIFIED` |
| 5 | `manual-import` | 0 | 0 | ✅ `ok=true`, `old_backup_kept=false` |
| 6 | `db integrity` | 0 | 0 | ✅ `ok=true`, `integrity=ok`, `tables_count=13` |
| 7 | `discover`（PDF 离线） | 0 | 0 | ✅ `ok=true`, `input_kind=pdf`, `total=8`, `tier_counts={A:0,B:8,C:0}` |
| 8 | `pipeline --mode two-stage` | 0 | 0 | ✅ `ok=true`, `mode=two-stage`, `stage=AWAITING_CONFIRMATION` |
| 9 | `pipeline --mode unattended`（短路） | 0 | 0 | ✅ `ok=true`, `stage=COMPLETED`, `counts.short_circuited_existing=1` |

**合计：9/9 一致。**

### 5.1 v2.0 新增三步说明

- **第 7 步 `discover`**：验证 DOFE 引文/PDF 解析入口在冻结环境里同样可用。8 条参考文献全部解析成 `B` 档（离线模式不做接口核验，故无 `A` 档），两侧分级计数逐项相同。
- **第 8 步 `pipeline --mode two-stage`**：验证两段式在此处**必须停在 `AWAITING_CONFIRMATION`**，既不下载也不写目标库；两侧 `stage` 相同即为通过。
- **第 9 步 `pipeline --mode unattended`（短路）**：档案已由第 5 步 `manual-import` 归档，此时喂入含同一 DOI 的已确认批次，必须命中「本库短路」——`short_circuited_existing=1`、`stage=COMPLETED`、**零下载**。这是「已归档的文献绝不重复下载」在 EXE 内的实证。

两套便携根的目录结构完全一致：`backups, cache, config, data, logs, reports, temp` —— 七个都在便携根内，**没有向 `%APPDATA%` 写入任何东西**的迹象（两套 CWD 不同却得到相同结构，说明路径来自参数而非环境）。

### 5.2 零 `.doi_finder_data/` 验证

脚本在两侧跑完后扫描 `portable-source`、`portable-exe`、`cwd-source`、`cwd-exe` 四棵目录树，查找 `.doi_finder_data/`：

```text
"doi_finder_data_dirs": [],
"no_doi_finder_data": true
```

结论：DOFE 的配置/缓存/日志已完全收编到 `<便携根>/config|data|cache|logs|reports`，v1 那种「在工作目录旁边偷偷建 `.doi_finder_data/`」的行为在源码版与 EXE 版**都不再存在**。

## 6. `robocopy` 实盘同步演练（v2.0.0 产物，方法未变）

> **诚实边界**：本节耗时数据来自 2026-11-27 的 v2.0.0 产物演练。v2.0.1 的产物
> 文件数（895）与体量（203.72 MiB）与 v2.0.0 几乎一致，`sync_portable_dist.ps1`
> 本身未改动，故未重跑；若需要 v2.0.1 的独立耗时基线，按第 9 节命令重跑一次即可。

用 `tools/sync_portable_dist.ps1` 对**真实构建产物** `dist/LiteratureManager/` 做增量镜像，目标为临时目录（**未触碰 `F:\PapersBack\` 或任何真实用户目录**）。

**准备**：目标目录预置 8 个用户数据样例文件

| 目录 | 样例文件 |
|---|---|
| `config/` | `settings.json`、`dofe_settings.json` |
| `data/` | `litman.sqlite3` |
| `cache/` | `dofe_metadata.json` |
| `logs/` | `dofe_technical.log` |
| `reports/` | `rehearsal-report.txt` |
| `backups/` | `litman-0001.sqlite3` |
| `temp/` | `download.tmp` |

外加一个模拟 v1.0.1 遗留的冗余程序文件 `_internal/stale_v101_dummy.dll`（4096 字节）。

| 轮次 | 耗时 | 退出码 | 复制 | 跳过 | 删除 | 受保护目录 | 目标 EXE SHA-256 |
|---|---:|---:|---:|---:|---:|---|---|
| 第 1 次（全量镜像） | **9.33 s** | 0 | 895 个文件（新增 895 / 更新 0） | 0 | **1**（`stale_v101_dummy.dll` 被精确删除） | 8 个文件全部字节一致，7 个目录未触碰 | 与源一致 ✅ |
| 第 2 次（无改动增量） | **1.86 s** | 0 | 0 | 895 | 0 | 未触碰 | 未变化（903 个文件零漂移） |

**结论：**

1. **秒级增量**成立——无改动时 1.86 s 完成（其中绝大部分是两次全目录快照哈希与进程启动开销，`robocopy` 本身复制 0 个文件）。
2. **冗余旧程序文件被精确删除**：只删源中已不存在的 `_internal/stale_v101_dummy.dll`，计数为 1，与脚本自身前后快照比对一致。
3. **用户数据零损伤**：7 个受保护目录的 8 个样例文件在两次同步前后 SHA-256 与字节数完全一致，脚本「红线核对」全部输出「未触碰」。
4. 第 1 次耗时 9.33 s 是跨卷（`E:` → `D:`）复制约 204 MiB / 895 个小文件的开销；同一磁盘内的实际升级会更短。

> 说明：`dist/LiteratureManager/` 在打包后被手工启动过一次（见第 7 节），`data/` 下因此留下过一份空库。该文件已在演练前移出到 `%TEMP%` 归档目录，保证分发目录干净；`/XD` 对 `data/` 的排除与演练结论一致。

## 7. 冻结态便携根探测（v2.4.0）

```text
> dist\LiteratureManager\LiteratureManager.exe --version
litman 2.4.0

> dist\LiteratureManager\LiteratureManager.exe where --json
{
  "frozen": true,
  "ok": true,
  "portable_root": "E:\\__Matters__\\LiteratureManager\\dist\\LiteratureManager",
  "writable": true
}
```

结论：双击 EXE 时默认便携根 = **EXE 所在目录**（`dist/LiteratureManager`），可写，不会再出现「启动失败：未指定便携根目录」。源码运行时为仓库根目录。

分发目录本身干净：`dist/LiteratureManager/` 只有 `LiteratureManager.exe` 与 `_internal/`，**没有 `data/` 残留**（A-29 的探针便携根都在系统临时目录里，不写发布目录）。

补充实测（v2.0.0 时记录，v2.0.1 未变）：在无终端环境下直接启动 EXE（25 s 后被超时终止，无任何 traceback / `ModuleNotFoundError`），进程持续存活，说明 `textual 8.2.8` 与 `pymupdf` 在冻结包内可正常导入；同一次启动自动创建了 7 个便携子目录，**且未生成 `.doi_finder_data/`**。这不等于「TUI 可视化交互已在 EXE 内验证」，见下节。

### 7.1 冻结 EXE 加载外部来源插件（v2.3.0 实证，历史保留）

用新打出的 EXE，在临时便携根（`%TEMP%\lm-v230-probe`）里跑通"外部 `.py` 来源模块"全链路：

| 步骤 | 命令 | 结果 |
|---|---|---|
| 1 | `sources validate --file docs/examples/custom_source_example.py --json` | `ok=true`，清单解析出 `name=my_repo`、`optional_env=[MY_REPO_BASE_URL]`，`sha256=1693fabf…` |
| 2 | `sources list --portable-root <tmp> --json` | `count=8`（`scihub` + 7 个内置）；`scihub.kind=policy_stub`、`policy_locked=true` |
| 3 | `sources import --portable-root <tmp> --file …` | `ok=true`、`enabled=false`，文件落到 `<tmp>/config/source_plugins/my_repo.py` |
| 4 | `sources enable --name my_repo --json` | `enabled_custom_sources=["my_repo"]`、`effective_enabled=true` |
| 5 | `sources list --json` | `count=9`；`my_repo custom enabled=true effective=true` |
| 6 | `sources disable` → `sources remove` | 停用后 `effective_enabled=false`；删除后 `source_plugins/` 为空（0 个文件） |

结论：**冻结包内的 Python 3.11 能通过 `importlib.util.spec_from_file_location` 正确加载外部单文件模块**，
插件里 `from litman.acquisition.sources import SourceResult` 在 EXE 内同样可用（第 1 步即证明：
校验会真正 `exec_module` 并调用 `create_source`）。

第 5 步同时印证了审计修复：`unpaywall` / `core` / `bhl` 显示
`enabled=true, effective=false`——配置里是启用的，但缺 `UNPAYWALL_EMAIL` /
`CORE_API_KEY` / `BHL_API_KEY`，因此实际不参与下载链。

### 7.2 冻结 EXE 的来源清单（v2.3.1 实证）

`dist\LiteratureManager\LiteratureManager.exe sources list --portable-root <tmp> --json`
在临时便携根上返回 `count=10`（`scihub` 策略占位 + 9 个内置源）：

| 来源 | 类型 | 配置 | 实际生效 |
|---|---|---|---|
| `scihub` | policy_stub | 策略锁定 | 否 |
| `openalex_content` | builtin | 启用 | 否（未配 `OPENALEX_API_KEY`） |
| `europepmc` | builtin | 启用 | 是 |
| `unpaywall` | builtin | 启用 | 否（缺邮箱） |
| `openaire` | builtin | 启用 | 是 |
| `openalex` | builtin | 启用 | 是 |
| `semantic_scholar` | builtin | 启用 | 是 |
| `core` | builtin | 启用 | 否（缺 `CORE_API_KEY`） |
| `bhl` | builtin | 启用 | 否（缺 `BHL_API_KEY`） |
| `internet_archive` | builtin | 启用 | 是 |

结论：两个新增内置模块已随 EXE 正确打包，且"配置启用 / 实际生效"两列如实区分了
"缺 Key 自动跳过"的状态（`openalex_content` 在无 Key 时 `effective=false`）。

## 8. 本次对比**没有**覆盖的

| 项 | 说明 |
|---|---|
| TUI 可视化交互（含 v2.3 来源管理卡片） | 只验证了冻结包内 `textual` / `pymupdf` 可导入、进程不崩；**未**在 EXE 内逐页签点击、未用 Pilot 驱动冻结版 UI。页签 5 的来源模块表格与启停操作由源码侧 Pilot 测试覆盖，**未**在冻结 EXE 里重跑 |v2.1 的一键无人值守、全局防重入、实时进度、页签 4 中文原因均由 **源码侧 Pilot 测试**（`tests/test_v21_tui_ux_and_progress.py`，8 条）覆盖，**未**在冻结 EXE 里重跑这 8 条 |
| 真实下载 | 九步全部离线；未发起任何外部网络请求，未验证真实 DOI 下载链 |
| 真实 GROBID | 全部带 `--no-grobid`；未接本地 GROBID 实机验证 |
| 大规模语料 | 5 条示例 DOI + 2 个合成 PDF + 1 条批次记录 |
| 干净机器 | 在本机（已装 Python/依赖）验证；未在无 Python 的机器上试运行 |
| 代码签名 | EXE 未签名，Windows SmartScreen 可能提示「未知发布者」 |
| 真实用户目录 | 同步演练只在临时目录进行，未对 `F:\PapersBack\` 等真实库演练 |
| 锁回收的实机验证 | 死 PID / PID 复用 / 活锁拒绝由 19 条离线单测覆盖（含 mock 进程探测），**未**在 EXE 内手工制造"硬关终端"现场 |
| 启动横幅的实机验证 | 横幅逻辑由 Pilot 测试覆盖（预置 `E_DB_LOCKED` → 横幅可见 → 释放锁 → 重试恢复），**未**在真实 EXE 窗口里肉眼确认配色与排版 |
| 崩溃时的锁释放 | `atexit` / `SetConsoleCtrlHandler` 是"尽力而为"：任务管理器强杀进程（`TerminateProcess`）不给任何清理机会，此时依赖下次启动的**死 PID 自动回收**兜底 |

## 9. 复现

```powershell
cd E:\__Matters__\LiteratureManager
python -m pip install pyinstaller
python -B tools/build_portable_exe.py          # 若 dist/build 已存在，先整体移出，别批量删除
python -B tools/verify_exe_vs_source_a29.py    # 源码版 vs EXE 九步对比
powershell -ExecutionPolicy Bypass -File tools\sync_portable_dist.ps1 -Target <临时目录>
```

> 注意：`--clean` 会删除 `build/` 与旧的 `dist/LiteratureManager/`。若目标目录已存在且文件数较多，本机会触发安全删除提示，建议先把旧产物整体移到别处再打包。
