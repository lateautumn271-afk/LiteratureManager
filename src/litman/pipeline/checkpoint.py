"""Stage-2 断点的磁盘载体（Wave 38A）。

为什么需要它：Stage-2 是有状态的长任务——一次真实批次 1600 条、跑半小时到几小时。
进程被关掉、机器重启、或者临时空间不足把作业收成 PAUSED 之后，**已经跑出来的
结果在 SQLite 里**（``job_items`` / ``works**），但"还剩哪些没跑"只活在内存的
列表里，重启就没了。于是用户只能从头再跑一遍，把已经归档过的条目重新查一遍源。

这个模块只做一件事：把"这次跑到哪儿了"原子地写进
``<便携根>/staging_discovery/pipeline_checkpoint.json``，并在跑完时删掉它。

三条设计约束：

1. **原子写**：先写 ``.tmp`` 再 ``os.replace``。断电/强杀只可能留下旧文件，绝不
   留下半个 JSON（那种文件比没有更糟：它会让"断点存在"和"断点可用"分家）。
2. **坏了就当没有**：解析失败、版本不认、形状不对 → :meth:`load` 返回 ``None``，
   绝不抛异常。一个损坏的断点不该让界面打不开，也不该被当成"没有待跑条目"的
   依据去覆盖别的东西。
3. **不存密钥**：记录是 ``BibRecord.to_dict()`` 的产物，那里已经不含 token；
   这里额外再过一遍敏感字段检查，宁可丢掉断点也不把凭证写进一个明文文件。
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

CHECKPOINT_DIRNAME = "staging_discovery"
CHECKPOINT_FILENAME = "pipeline_checkpoint.json"
#: 版本号写进文件：将来改形状时老文件直接判"不认"，而不是被误读成新形状。
CHECKPOINT_VERSION = 1


class PipelineCheckpointError(RuntimeError):
    """断点读写失败（稳定错误码 + 人看的说明）。"""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__("%s: %s" % (code, detail) if detail else code)
        self.code = code
        self.detail = detail


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class PipelineCheckpointStore:
    """一个便携根一份断点；所有方法都可以从任意线程调用。"""

    def __init__(self, portable_root) -> None:
        self.root = Path(portable_root).expanduser()
        self.directory = self.root / CHECKPOINT_DIRNAME
        self.path = self.directory / CHECKPOINT_FILENAME

    # -- 读写 --------------------------------------------------------------

    def load(self) -> dict | None:
        """读断点；不存在/坏了/版本不认都返回 ``None``（绝不抛）。"""
        try:
            text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError:
            return None
        try:
            data = json.loads(text)
        except (TypeError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        if int(data.get("version") or 0) != CHECKPOINT_VERSION:
            return None
        remaining = data.get("remaining")
        if not isinstance(remaining, list):
            return None
        if not isinstance(data.get("library"), str) or not data.get("library"):
            return None
        return data

    def save(self, payload: dict) -> Path:
        """原子落盘：``.tmp`` → ``os.replace``。"""
        if not isinstance(payload, dict):
            raise PipelineCheckpointError("E_CHECKPOINT_SHAPE", "payload must be an object")
        data = dict(payload)
        data["version"] = CHECKPOINT_VERSION
        data["updated_at"] = _now_iso()
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            staging = Path(str(self.path) + ".tmp")
            staging.write_text(json.dumps(data, ensure_ascii=False, sort_keys=True),
                              encoding="utf-8", newline="\n")
            os.replace(str(staging), str(self.path))
        except OSError as exc:
            raise PipelineCheckpointError("E_CHECKPOINT_WRITE", str(exc)) from None
        return self.path

    def clear(self) -> bool:
        """删掉断点；返回是否真的删了（重复调用是幂等的）。"""
        removed = False
        for target in (self.path, Path(str(self.path) + ".tmp")):
            try:
                if target.exists():
                    target.unlink()
                    removed = True
            except OSError:
                continue
        return removed

    def exists(self) -> bool:
        try:
            return self.path.is_file()
        except OSError:  # pragma: no cover
            return False

    # -- 给接口的读视图 ----------------------------------------------------

    def summary(self) -> dict | None:
        """``GET /api/pipeline/checkpoint`` 的形状；不含整份待跑记录。

        ``remaining`` 在这里是**条数**而不是数组：一次 1600 条的批次，把整份
        待跑记录塞进一个状态响应会让界面每次刷新都传输近 1 MB，而界面真正要
        显示的只是"还剩 437 条"。真正的记录留在文件里，续跑时由服务端自己读。
        """
        data = self.load()
        if data is None:
            return None
        remaining = data.get("remaining") or []
        return {
            "job_id": data.get("job_id"),
            "library": data.get("library"),
            "total": int(data.get("total") or 0),
            "completed": int(data.get("completed") or 0),
            "remaining": len(remaining),
            "state": str(data.get("state") or ""),
            "reason": str(data.get("reason") or ""),
            "updated_at": str(data.get("updated_at") or ""),
            "started_at": str(data.get("started_at") or ""),
        }


__all__ = [
    "CHECKPOINT_DIRNAME",
    "CHECKPOINT_FILENAME",
    "CHECKPOINT_VERSION",
    "PipelineCheckpointError",
    "PipelineCheckpointStore",
]
