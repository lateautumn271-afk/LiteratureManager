# A-29 源码版 vs Windows EXE 行为对比报告

**脚本：** `tools/build_portable_exe.py`、`tools/verify_exe_vs_source_a29.py`
**执行日期：** 2026-11-27（`sources.py` 单位修复后重新打包并复跑）
**结论：** 6/6 步一致（退出码 + 关键 JSON 字段）

---

## 1. 产物

| 项 | 值 |
|---|---|
| 路径 | `dist/LiteratureManager/LiteratureManager.exe` |
| 大小 | **25,371,902 字节（≈24.2 MiB）** |
| SHA-256 | `e57035780d441e632a9359a88e4e270c466b22d8e6c043c50fc6f262c9db8c53` |
| 形式 | `--onedir` 便携目录（`dist/LiteratureManager/` 整目录一起分发） |
| 打包工具 | PyInstaller 6.22.3（本机安装） |
| 重打包原因 | v1.0.1：新增 5 页签 TUI（设置/帮助）、修复无参启动未指定便携根目录 |
| 入口 | 仓库根 `main.py` |

`dist/` 与 `build/` 均在 `.gitignore` 内，**未提交**。

## 2. 打包时必须显式携带的资源

`package-data` 对冻结环境无效，以下资源靠 `--add-data` 进入包内：

| 资源 | 包内位置 |
|---|---|
| `src/litman/store/schema.sql` | `litman/store` |
| `src/litman/db/schema_v1.sql` | `litman/db` |
| `src/litman/tui/workbench.tcss` | `litman/tui` |
| `src/litman/_vendor/`（含 `scihub_dl`） | `litman/_vendor` |

## 3. 两次真实失败（如实记录）

| 现象 | 原因 | 处理 |
|---|---|---|
| EXE `intake` 报 `No module named 'scihub_dl'` | `_vendor` 不是 Python 包，`--collect-submodules litman` 不会收集它；而 `intake/doi.py` 运行时才把该目录加入 `sys.path` | 增加 `--add-data` 把 `_vendor` 作为数据随包 |
| 加了 `--paths src/litman/_vendor` 后报 `VendorIdentityError` | PyInstaller 把 `scihub_dl` 收集到了 `_internal/scihub_dl`（顶层），而 vendor 身份校验要求它必须位于 `litman/_vendor` 下 | **移除** `--paths`/`--hidden-import scihub_dl`，只保留数据随包 |

第二条值得强调：**vendor 身份校验在冻结环境里照样生效**，并且正确拒绝了路径不符的副本。这不是打包 bug，是安全属性起了作用。

## 4. 对比方法

两套环境各自独立：

- 工作目录：`<temp>/cwd-source` 与 `<temp>/cwd-exe`（**故意不同 CWD**，用来发现「偷偷写 CWD 或 AppData」的行为）
- 便携根：`<temp>/portable-source` 与 `<temp>/portable-exe`
- 语料：`docs/examples/sample_dois.txt` + 临时合成 PDF（含目标 DOI/作者/年份）

## 5. 六步结果

| 步骤 | 源码版退出码 | EXE 退出码 | 关键字段一致 |
|---|---:|---:|---|
| `init` | 0 | 0 | ✅ `ok`, `settings_created` |
| `library add` | 0 | 0 | ✅ `ok`, `files_touched` |
| `intake` | 0 | 0 | ✅ `ok`, `pending`, `invalid_rows` |
| `validate` | 0 | 0 | ✅ `ok`, `decision`（均为 `VERIFIED`） |
| `manual-import` | 0 | 0 | ✅ `ok`, `old_backup_kept`（均为 `false`） |
| `db integrity` | 0 | 0 | ✅ `ok`, `integrity`（均为 `ok`）, `tables_count`（均为 13） |

**合计：6/6 一致。**

两套便携根的目录结构完全一致：`backups, cache, config, data, logs, reports, temp` —— 七个都在便携根内，**没有向 `%APPDATA%` 写入任何东西**的迹象（两套 CWD 不同却得到相同结构，说明路径来自参数而非环境）。

## 6. 本次对比**没有**覆盖的

| 项 | 说明 |
|---|---|
| TUI 界面 | 只对比了 CLI 链路；Textual 界面未在 EXE 内启动验证 |
| 真实下载 | 全部离线；未发起任何外部网络请求 |
| 大规模语料 | 只用 5 条示例 DOI + 1 个合成 PDF |
| 干净机器 | 在本机（已装 Python/依赖）验证；未在无 Python 的机器上试运行 |
| 代码签名 | EXE 未签名，Windows SmartScreen 可能提示 |

## 7. 复现

```powershell
cd E:\__Matters__\LiteratureManager
python -m pip install pyinstaller
python -B tools/build_portable_exe.py --clean
python -B tools/verify_exe_vs_source_a29.py
```

> 注意：`--clean` 会删除 `build/` 与旧的 `dist/LiteratureManager/`。若目标目录已存在且文件数较多，本机会触发安全删除提示，需要先手动移走旧产物。

## 8. 冻结态便携根探测（v1.0.1）

新增诊断命令 `litman where --json`，用于确认冻结环境下的默认便携根：

```text
> dist\LiteratureManager\LiteratureManager.exe where --json
{
  "frozen": true,
  "ok": true,
  "portable_root": "E:////__Matters__////LiteratureManager////dist////LiteratureManager",
  "writable": true
}
```

结论：双击 EXE 时默认便携根 = **EXE 所在目录**（`dist/LiteratureManager`），可写，
不会再出现「启动失败：未指定便携根目录」。源码运行时为仓库根目录。

局限：该命令验证的是**路径推断**；GUI 首屏是否正常渲染由离线无头测试
（`tests/test_v101_tui_ux.py`）覆盖，未在无 Python 的干净机器上实机双击验证。

