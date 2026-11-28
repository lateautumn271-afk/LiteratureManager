# A-29 源码版 vs Windows EXE 行为对比报告

**脚本：** `tools/build_portable_exe.py`、`tools/verify_exe_vs_source_a29.py`
**执行日期：** 2026-11-27（v2.0.0 重打包后复跑）
**结论：** **9/9 步一致**（退出码 + 关键 JSON 字段），四套目录零 `.doi_finder_data/`，`robocopy` 实盘同步通过

---

## 1. 产物（v2.0.0）

| 项 | 值 |
|---|---|
| 路径 | `dist/LiteratureManager/LiteratureManager.exe` |
| EXE 大小 | **25,677,317 字节（≈24.49 MiB）** |
| EXE SHA-256 | `d6d04ea59288ae40f7c5c1cf836a878ec2381b1ff7bb5e665df7afa6c3a64e26` |
| 整目录大小 | **213,592,866 字节（≈203.70 MiB）**，**895 个文件**（含 `_internal/`） |
| 形式 | `--onedir` 便携目录（`dist/LiteratureManager/` 整目录一起分发） |
| 打包工具 | PyInstaller 6.22.3（本机 CPython 3.11.16） |
| 入口 | 仓库根 `main.py` |
| 版本 | `litman --version` → `litman 2.0.0` |
| 重打包原因 | v2.0：迁入 DOFE 引擎（`litman.discovery`）、统一流水线（`litman.pipeline`）、6 页签 TUI（`litman.tui`） |

`dist/` 与 `build/` 均在 `.gitignore` 内，**未提交**。旧产物被整体移入 `%TEMP%` 归档目录而非批量删除，避免触发安全删除拦截。

## 2. 打包时必须显式携带的资源

`package-data` 对冻结环境无效，以下资源靠 `--add-data` 进入包内：

| 资源 | 包内位置 | v2.0 是否变化 |
|---|---|---|
| `src/litman/store/schema.sql` | `litman/store` | 否 |
| `src/litman/db/schema_v1.sql` | `litman/db` | 否 |
| `src/litman/tui/workbench.tcss` | `litman/tui` | 是（6 页签样式，6,523 字节） |
| `src/litman/_vendor/`（含 `scihub_dl`） | `litman/_vendor` | 否 |

`litman.discovery` / `litman.pipeline` / `litman.tui` 的全部子模块由 `--collect-submodules litman` 收集；`textual` 子模块与 `pymupdf`、`sqlite3` 一并打入。**`_vendor` 绝不加 `--paths` 或 `--hidden-import scihub_dl`**（原因见第 3 节）。

实测确认包内 `_internal/litman/tui/workbench.tcss`、`_internal/litman/_vendor/{scihub_dl,VENDOR_MANIFEST.json,LICENSE}`、`_internal/pymupdf/`、`textual-8.2.8.dist-info` 全部到位。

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

## 6. `robocopy` 实盘同步演练（真实 v2.0 产物）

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

## 7. 冻结态便携根探测（v2.0.0）

```text
> dist\LiteratureManager\LiteratureManager.exe where --json
{
  "frozen": true,
  "ok": true,
  "portable_root": "E:\\__Matters__\\LiteratureManager\\dist\\LiteratureManager",
  "writable": true
}
```

结论：双击 EXE 时默认便携根 = **EXE 所在目录**（`dist/LiteratureManager`），可写，不会再出现「启动失败：未指定便携根目录」。源码运行时为仓库根目录。

补充实测：在无终端环境下直接启动 EXE（`LiteratureManager.exe`，25 s 后被超时终止，无任何 traceback / `ModuleNotFoundError`），进程持续存活，说明 `textual 8.2.8` 与 `pymupdf` 在冻结包内可正常导入；同一次启动自动创建了 7 个便携子目录，**且未生成 `.doi_finder_data/`**。这不等于「TUI 可视化交互已在 EXE 内验证」，见下节。

## 8. 本次对比**没有**覆盖的

| 项 | 说明 |
|---|---|
| TUI 可视化交互 | 只验证了冻结包内 `textual` / `pymupdf` 可导入、进程不崩；**未**在 EXE 内逐页签点击、未用 Pilot 驱动冻结版 UI |
| 真实下载 | 九步全部离线；未发起任何外部网络请求，未验证真实 DOI 下载链 |
| 真实 GROBID | 全部带 `--no-grobid`；未接本地 GROBID 实机验证 |
| 大规模语料 | 5 条示例 DOI + 2 个合成 PDF + 1 条批次记录 |
| 干净机器 | 在本机（已装 Python/依赖）验证；未在无 Python 的机器上试运行 |
| 代码签名 | EXE 未签名，Windows SmartScreen 可能提示「未知发布者」 |
| 真实用户目录 | 同步演练只在临时目录进行，未对 `F:\PapersBack\` 等真实库演练 |

## 9. 复现

```powershell
cd E:\__Matters__\LiteratureManager
python -m pip install pyinstaller
python -B tools/build_portable_exe.py          # 若 dist/build 已存在，先整体移出，别批量删除
python -B tools/verify_exe_vs_source_a29.py    # 源码版 vs EXE 九步对比
powershell -ExecutionPolicy Bypass -File tools\sync_portable_dist.ps1 -Target <临时目录>
```

> 注意：`--clean` 会删除 `build/` 与旧的 `dist/LiteratureManager/`。若目标目录已存在且文件数较多，本机会触发安全删除提示，建议先把旧产物整体移到别处再打包。
