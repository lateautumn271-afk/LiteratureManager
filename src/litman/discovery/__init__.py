"""DOFE v7.11 后端引擎（v2.0 融合版）。

本包是 DOFE（DOI Finder Engine）的**无人值守后端**：引文解析、五源检索、LLM
裁决 / 兜底 / 重识别、PDF A/B/C 分级、会话与导出。v2.0 只把引擎搬进来，界面
仍留在原处，等 T3 统一；因此这里刻意不导入 Textual，也不做任何终端交互。

对外稳定契约（按重要性）：

* `BibRecord` 及相关函数 —— DOFE → LM 的交接格式（ADR-0002）。下游只认它。
* `bind_portable_paths` —— 把 DOFE 的配置 / 缓存 / 日志收编进便携根的既有 7 个
  子目录（ADR-0001）；不存在 `.doi_finder_data/`。
* `detect_grobid_status` / `detect_dofe_env_status` —— 外挂依赖的只读健康检查，
  缺失即降级，不阻断主流程。
* `Settings` / `load_settings` / `save_settings` / `run_job` —— 无界面的作业入口。
* `Session` / `Entry` / `load_pdf` —— 会话与 PDF 导入。

子模块仍可直接按需导入（``from litman.discovery import doi_v7_service``），这里
的再导出只是为了让调用方不必记住十二个模块各自的名字。
"""
from __future__ import annotations

# 先导入语法核心：其余模块都依赖它。
from . import DOFE_v6  # noqa: F401  (包内其他模块通过它取 Reference/Result)

from .bib_record import (
    BATCH_SCHEMA,
    BibRecord,
    EXTERNAL_ID_DB_COLUMNS,
    EXTERNAL_ID_PRIORITY,
    bib_record_to_work_target,
    compute_work_key,
    entry_to_bib_record,
    external_ids_for_db,
    extract_first_author_family,
    load_bib_batch,
    map_dofe_kind,
    normalize_doi,
    normalize_external_ids,
    save_bib_batch,
    session_to_bib_records,
)
from .doi_service import (
    Settings,
    load_settings,
    run_job,
    save_settings,
)
from .doi_pdf_source import inspect_pdf, load_pdf
from .doi_session import Entry, Session
from .doi_storage import (
    bind_portable_paths,
    cache_file,
    config_file,
    is_bound,
    log_file,
    portable_root,
)
from .health import collect_status, detect_dofe_env_status, detect_grobid_status

__all__ = [
    # 交接契约
    "BibRecord",
    "BATCH_SCHEMA",
    "extract_first_author_family",
    "compute_work_key",
    "normalize_external_ids",
    "external_ids_for_db",
    "EXTERNAL_ID_PRIORITY",
    "EXTERNAL_ID_DB_COLUMNS",
    "map_dofe_kind",
    "normalize_doi",
    "entry_to_bib_record",
    "session_to_bib_records",
    "bib_record_to_work_target",
    "save_bib_batch",
    "load_bib_batch",
    # 便携存储
    "bind_portable_paths",
    "portable_root",
    "config_file",
    "cache_file",
    "log_file",
    "is_bound",
    # 健康检查
    "detect_grobid_status",
    "detect_dofe_env_status",
    "collect_status",
    # 作业与会话
    "Settings",
    "load_settings",
    "save_settings",
    "run_job",
    "Session",
    "Entry",
    # PDF 导入
    "load_pdf",
    "inspect_pdf",
]
