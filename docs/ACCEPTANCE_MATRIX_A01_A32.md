# 验收矩阵 A-01 ～ A-32

**基线：** 仓库提交 `42ef72f` + 本卡（M5A）改动
**口径：** 只登记**实际运行过**的自动化测试。单元测试绿灯 ≠ 真机/真实网络验收。

- `COVERED_AUTOMATED`：有对应测试，且测试断言的是本条要求的核心行为
- `PARTIAL`：有覆盖但存在明确缺口（缺口写在该行）
- `PENDING_M5B`：本机条件不具备，尚未执行

| 编号 | 要求摘要 | 状态 | 证据（测试文件 :: 函数） | 缺口 |
|---|---|---|---|---|
| A-01 | 多格式 DOI 导入、同批去重、行级错误 | COVERED_AUTOMATED | `test_m1a_core_consolidation.py::IntakeParsing.test_mixed_formats_and_dedup` | — |
| A-02 | 旧历史有 DOI 但无有效 PDF → 待获取 | COVERED_AUTOMATED | `test_m5a_migration_export_and_docs.py::LegacyMigration.test_missing_pdf_is_listed_for_fetch` | — |
| A-03 | 文件移动后凭哈希重定位，避免重下 | COVERED_AUTOMATED | `test_m5a_migration_export_and_docs.py::LegacyMigration.test_relocated_file_found_by_hash` | — |
| A-04 | 损坏/零页/加密 PDF 被技术门禁拒绝 | COVERED_AUTOMATED | `test_m3_dual_validation.py::TechnicalGate.test_a04_*` | — |
| A-05 | HTTP 错误页/付费墙占位 → 可疑内容 | COVERED_AUTOMATED | `test_m3_dual_validation.py::TechnicalGate.test_a05_*` | — |
| A-06 | PDF 内含冲突 DOI → CONFLICT | COVERED_AUTOMATED | `test_m3_dual_validation.py::DualGate.test_a06_doi_conflict` | — |
| A-07 | 书/章、版次冲突 → CONFLICT | COVERED_AUTOMATED | `test_m3_dual_validation.py::DualGate.test_a07_*` | — |
| A-08 | 组合证据匹配；仅标题不足；扫描本不判坏 | COVERED_AUTOMATED | `test_m3_dual_validation.py::DualGate.test_a08_*` | — |
| A-09 | 损坏旧文件原子覆盖、不留备份 | COVERED_AUTOMATED | `test_m4_archive_and_approval.py::AtomicReplace.test_replace_succeeds_and_keeps_no_backup` | — |
| A-10 | 覆盖前哈希漂移 → 拒绝 | COVERED_AUTOMATED | `test_m4_archive_and_approval.py::AtomicReplace.test_drift_refused` | — |
| A-11 | 同名不同文献不覆盖；缺作者不捏造 | COVERED_AUTOMATED | `test_m4_archive_and_approval.py::NamingAndCollision.test_two_works_with_same_name_coexist` + `test_missing_author_is_refused` | — |
| A-12 | 同库同哈希冗余副本经审批删除 | COVERED_AUTOMATED | `test_m4_archive_and_approval.py::Dedup.test_identical_copies_dedup_after_approval` | — |
| A-13 | 同 DOI 不同字节绝不自动删 | COVERED_AUTOMATED | `test_m4_archive_and_approval.py::Dedup.test_different_bytes_never_deleted` | — |
| A-14 | 跨库复制，源库零改动，不跨库删 | COVERED_AUTOMATED | `test_m4_archive_and_approval.py::Dedup.test_cross_library_copy_leaves_source` | — |
| A-15 | 归档失败不得写 SUCCESS，保持 VERIFIED | COVERED_AUTOMATED | `test_m4_archive_and_approval.py::FailureAndRecovery.test_naming_failure_keeps_verified` | — |
| A-16 | 暂停 / 停止 / 崩溃恢复 | PARTIAL | `test_m2_download_and_resume.py::StreamingDownload.test_crash_then_resume_from_prepared_intent` | 崩溃恢复与续传已测；`pause()`/`stop()` 只有状态位与拒绝派发，未测「在途任务收尾」语义 |
| A-17 | 暂存文件带属主标记，避免无主增长 | COVERED_AUTOMATED | `test_m2_temp_and_parts.py::TempWorkspaceBudget.test_slot_metadata_and_owner_tags` | — |
| A-18 | 旧 `.part` 清理，防重解析点逃逸 | COVERED_AUTOMATED | `test_m2_temp_and_parts.py::LegacyPartCleanup.test_old_parts_deleted_recent_kept` + `test_reparse_escape_is_skipped` | — |
| A-19 | 占用/权限失败如实记录，不崩溃 | COVERED_AUTOMATED | `test_m2_temp_and_parts.py::LegacyPartCleanup.test_permission_error_is_recorded_not_raised` | — |
| A-20 | 超配额先清闲置，不删活动文件 | COVERED_AUTOMATED | `test_m2_temp_and_parts.py::TempWorkspaceBudget.test_idle_files_removed_before_active` + `test_active_only_over_quota_pauses_then_cleans` | — |
| A-21 | 单文件超预算立即失败，不死循环 | COVERED_AUTOMATED | `test_m2_temp_and_parts.py::TempWorkspaceBudget.test_single_file_over_budget_fails_fast` | — |
| A-22 | 旧配置迁移不泄露凭证 | COVERED_AUTOMATED | `test_m5a_migration_export_and_docs.py::LegacyMigration.test_config_secrets_never_persisted` | — |
| A-23 | 崩溃意图核对：补齐或停人工 | COVERED_AUTOMATED | `test_m4_archive_and_approval.py::FailureAndRecovery.test_reconcile_commits_when_disk_matches` + `test_reconcile_escalates_on_mismatch` | — |
| A-24 | 默认只整理根层，子目录只读 | COVERED_AUTOMATED | `test_m4_archive_and_approval.py::PlansAndApprovals.test_organize_only_touches_root_by_default` | — |
| A-25 | 递归整理需显式开关 + 一次性审批 | PARTIAL | `test_m4_archive_and_approval.py::PlansAndApprovals.test_organize_only_touches_root_by_default` | `recursive=True` 生成的动作已测，但未单独验证「递归计划必须另取审批」——当前与普通计划共用同一审批路径 |
| A-26 | 无审批/重用/篡改/跨库一律拒绝 | COVERED_AUTOMATED | `test_m4_archive_and_approval.py::PlansAndApprovals.test_apply_requires_valid_approval` | — |
| A-27 | 多实例并发保护 | COVERED_AUTOMATED | `test_m1b_product_db.py::ProductSchema.test_second_instance_is_refused` | — |
| A-28 | 换盘/换路径重绑定 | COVERED_AUTOMATED | `test_m1b_product_db.py::ProductSchema.test_library_register_and_relocate` | — |
| A-29 | Windows EXE 与源码版行为对比 | **PENDING_M5B** | 无 | 本机未安装 PyInstaller；打包与对比测试未执行 |
| A-30 | 大规模扫描性能基准报告 | **PENDING_M5B** | 无 | 未构造大规模语料；无耗时/内存基线 |
| A-31 | 零背景新用户隔离演练 | COVERED_AUTOMATED | `test_m5a_migration_export_and_docs.py::ZeroBackgroundDrill.test_init_to_export_with_samples_only` | 仅覆盖离线链路（不含真实下载） |
| A-32 | 真实外部来源实测 | PARTIAL | `test_m2_download_and_resume.py::SourceChainOrdering.*` | 只对 `127.0.0.1` 本地模拟源验证；真实 OpenAlex/Europe PMC 等未在授权范围内发起请求 |

## 统计

| 状态 | 数量 |
|---|---:|
| `COVERED_AUTOMATED` | **27** |
| `PARTIAL` | **3**（A-16、A-25、A-32） |
| `PENDING_M5B` | **2**（A-29、A-30） |
| 合计 | **32** |

## 必须一起读的三条限制

1. **27 条 COVERED 全部是离线自动化测试**，没有一条依赖真实外网；A-32 因此只能是 PARTIAL。
2. **A-16 与 A-25 的缺口是真实缺口**，不是措辞问题：前者缺「在途任务如何收尾」的断言，后者缺「递归计划是否需要独立审批」的断言。
3. **A-29 / A-30 未执行**，任何「A-01～A-32 全部通过」的表述都不成立。
