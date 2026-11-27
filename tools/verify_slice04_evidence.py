"""CLI: Slice04 R1-V3 source/evidence audit, always read-only and fail-closed."""
from __future__ import annotations
import argparse
import json
from pathlib import Path
import sys

# No installed package or PYTHONPATH required: load exact local source tree.
SRC = Path(__file__).resolve().parents[1] / 'src'
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))
from literature_manager.slice04_evidence_chain import verify


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--repo', type=Path, required=True)
    p.add_argument('--evidence', type=Path, required=True)
    p.add_argument('--v3-manifest', type=Path, required=True)
    p.add_argument('--integration-manifest', type=Path, required=True)
    p.add_argument('--collector', type=Path, required=True)
    a = p.parse_args(argv)
    result = verify(a.evidence, a.repo, a.v3_manifest, a.integration_manifest, a.collector)
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return 0 if result['current_source_verified'] is True else 2


if __name__ == '__main__':
    raise SystemExit(main())
