"""v2.0 统一流水线：发现（DOFE）→ 短路 → 下载/双重校验/归档（LM）。

对外只暴露三件事：

* `run_discovery` —— 阶段一，输入 PDF / 引文文本 / DOI 列表 / `lm.bib_batch.v1`，
  产出 `BibRecord`（两段式在此停下等确认）。
* `execute_bib_records` —— 阶段二，只处理 confirmed 记录：全库短路优先，
  缺失项下载校验归档，破坏性动作硬停一次性审批。
* `run_pipeline` —— 总入口，按 `two-stage` / `unattended` 串联两段。

`resolve_work_target` 单独放在 `metadata.py`：ADR-0002 的权威顺序是这条流水线
最容易被悄悄破坏的规则（`"River Valley"` 事故），值得一个独立、可单独测试的文件。
"""

from .errors import explain_error_code, explain_error_code_with_action
from .metadata import resolve_work_target
from .orchestrator import (
    DiscoveryResult,
    PipelineResult,
    classify_input,
    execute_bib_records,
    run_discovery,
    run_pipeline,
)

__all__ = [
    "resolve_work_target",
    "explain_error_code",
    "explain_error_code_with_action",
    "DiscoveryResult",
    "PipelineResult",
    "classify_input",
    "run_discovery",
    "execute_bib_records",
    "run_pipeline",
]
