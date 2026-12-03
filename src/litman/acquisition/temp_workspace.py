"""Managed ``temp/`` workspace: owner-tagged slots, age/size rotation, no silent growth.

Rules (R5-32A / R6-34B / R7-45C / R7-46B, A-17/A-20/A-21):
    * every slot carries job_id / item_id / source / etag / created_at / active;
    * idle slots age out first, then the oldest idle slots are dropped;
    * a slot still in use is never deleted — the caller is asked to pause instead;
    * a single file that cannot fit the budget fails immediately with
      TEMP_BUDGET_EXCEEDED rather than looping between pause and cleanup.
"""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from ..portable import PortableConfig, PortablePaths

META_SUFFIX = ".meta.json"
DATA_SUFFIX = ".part"


class TempBudgetExceeded(RuntimeError):
    """The declared or observed size cannot fit the configured budget."""

    code = "TEMP_BUDGET_EXCEEDED"

    def __init__(self, detail: str, suggestion: str) -> None:
        super().__init__("%s: %s" % (self.code, detail))
        self.detail = detail
        self.suggestion = suggestion


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


@dataclass
class TempSlot:
    path: Path
    meta_path: Path
    meta: dict

    @property
    def size(self) -> int:
        try:
            return self.path.stat().st_size
        except OSError:
            return 0

    def save_meta(self) -> None:
        self.meta_path.write_text(json.dumps(self.meta, ensure_ascii=False, sort_keys=True),
                                  encoding="utf-8")


class TempWorkspace:
    def __init__(self, paths: PortablePaths, config: PortableConfig,
                 *, pause_callback=None, clock=time.time) -> None:
        self.paths = paths
        self.root = paths.temp
        self.config = config
        self.pause_callback = pause_callback
        self._clock = clock
        # V2.8：Stage-2 有界并发会让多个线程同时 allocate/release/discard。
        # RLock 只保护「槽位元数据 + 目录扫描」这类短临界区；网络流读取期间
        # 绝不持锁（否则并发下载会退化成串行）。
        self._lock = threading.RLock()
        self.root.mkdir(parents=True, exist_ok=True)

    # -- slot lifecycle ----------------------------------------------------

    def allocate(self, *, job_id: int, item_id: int, source: str,
                 declared_size: int | None = None) -> TempSlot:
        with self._lock:
            self._guard_single(declared_size)
            self.enforce_budget()
            name = "j%d-i%d-%s" % (job_id, item_id, abs(hash(source)) % 100000)
            path = self.root / (name + DATA_SUFFIX)
            meta_path = self.root / (name + DATA_SUFFIX + META_SUFFIX)
            meta = {
                "job_id": job_id, "item_id": item_id, "source": source,
                "etag": None, "last_modified": None, "created_at": _now_iso(),
                "active": True, "declared_size": declared_size, "bytes_written": 0,
            }
            if path.exists():
                # Same job/item/source slot already on disk: adopt it instead of
                # truncating, so a crash can be resumed by name.
                try:
                    existing = json.loads(meta_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    existing = {}
                meta.update({k: v for k, v in existing.items()
                             if k in ("etag", "last_modified")})
                meta["bytes_written"] = path.stat().st_size
            else:
                path.touch()
            slot = TempSlot(path, meta_path, meta)
            slot.save_meta()
            return slot

    def adopt(self, path: Path, meta: dict) -> TempSlot:
        meta_path = Path(str(path) + META_SUFFIX)
        return TempSlot(Path(path), meta_path, dict(meta))

    def release(self, slot: TempSlot) -> None:
        with self._lock:
            slot.meta["active"] = False
            slot.meta["released_at"] = _now_iso()
            slot.meta["bytes_written"] = slot.size
            slot.save_meta()

    def discard(self, slot: TempSlot) -> None:
        with self._lock:
            for path in (slot.path, slot.meta_path):
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass

    def find_resumable(self, *, job_id: int, item_id: int, source: str) -> TempSlot | None:
        with self._lock:
            for slot in self._slots():
                meta = slot.meta
                if (meta.get("job_id") == job_id and meta.get("item_id") == item_id
                        and meta.get("source") == source and slot.size > 0):
                    return slot
            return None

    # -- budget ------------------------------------------------------------

    def usage(self) -> int:
        with self._lock:
            return sum(slot.size for slot in self._slots())

    def _slots(self) -> list:
        slots = []
        for meta_path in sorted(self.root.glob("*" + DATA_SUFFIX + META_SUFFIX)):
            data_path = Path(str(meta_path)[: -len(META_SUFFIX)])
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                meta = {"active": False, "created_at": "1970-01-01T00:00:00Z", "unreadable": True}
            slots.append(TempSlot(data_path, meta_path, meta))
        return slots

    def _age_seconds(self, slot: TempSlot) -> float:
        stamp = slot.meta.get("created_at")
        try:
            created = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return float("inf")
        return (datetime.now(timezone.utc) - created).total_seconds()

    def _guard_single(self, declared_size: int | None) -> None:
        if declared_size is None:
            return
        single = self.config.temp_single_file_max_bytes
        if single is not None and declared_size > single:
            raise TempBudgetExceeded(
                "single file %d bytes exceeds temp_single_file_max_bytes=%d" % (declared_size, single),
                "raise temp_single_file_max_bytes or temp_max_bytes in config/settings.json")
        if declared_size > self.config.temp_max_bytes:
            raise TempBudgetExceeded(
                "single file %d bytes exceeds temp_max_bytes=%d" % (declared_size, self.config.temp_max_bytes),
                "raise temp_max_bytes in config/settings.json")

    def check_growth(self, current: int, incoming: int) -> None:
        """Called while streaming; refuses to keep reading past the budget."""
        self._guard_single(current + incoming)
        if current + incoming > self.config.temp_max_bytes:
            raise TempBudgetExceeded(
                "workspace would exceed temp_max_bytes=%d" % self.config.temp_max_bytes,
                "raise temp_max_bytes, or let idle slots expire (temp_max_age_days)")

    def enforce_budget(self) -> dict:
        with self._lock:
            limit = self.config.temp_max_bytes
            freed = 0
            removed = []
            paused = False

            for slot in self._idle_oldest_first():
                if self.usage() <= limit:
                    break
                freed += self._remove(slot, removed)

            if self.usage() > limit and self.pause_callback is not None:
                self.pause_callback("temp budget exceeded; active flights must release")
                paused = True
                for slot in self._idle_oldest_first():
                    if self.usage() <= limit:
                        break
                    freed += self._remove(slot, removed)

            if self.usage() > limit:
                raise TempBudgetExceeded(
                    "temp usage %d bytes still exceeds temp_max_bytes=%d after clearing idle slots"
                    % (self.usage(), limit),
                    "wait for active downloads to finish, raise temp_max_bytes, or shorten temp_max_age_days")
            return {"freed_bytes": freed, "removed": removed, "paused": paused}

    def _idle_oldest_first(self) -> list:
        idle = [slot for slot in self._slots() if not slot.meta.get("active")]
        expired_days = self.config.temp_max_age_days * 86400
        return sorted(idle, key=lambda slot: (self._age_seconds(slot) < expired_days,
                                             -self._age_seconds(slot)))

    def _remove(self, slot: TempSlot, removed: list) -> int:
        size = slot.size
        try:
            slot.path.unlink(missing_ok=True)
            slot.meta_path.unlink(missing_ok=True)
        except OSError:
            return 0
        removed.append({"path": str(slot.path), "bytes": size})
        return size

    # -- reporting ---------------------------------------------------------

    def clean(self) -> dict:
        with self._lock:
            limit = self.config.temp_max_bytes
            freed = 0
            removed = []
            for slot in self._idle_oldest_first():
                if self.usage() <= limit and self._age_seconds(slot) < self.config.temp_max_age_days * 86400:
                    continue
                freed += self._remove(slot, removed)
            return {"removed": removed, "freed_bytes": freed, "usage_bytes": self.usage(),
                    "quota_bytes": limit}

    def status(self) -> dict:
        with self._lock:
            slots = self._slots()
            return {
                "root": str(self.root),
                "usage_bytes": sum(slot.size for slot in slots),
                "quota_bytes": self.config.temp_max_bytes,
                "max_age_days": self.config.temp_max_age_days,
                "single_file_max_bytes": self.config.temp_single_file_max_bytes,
                "files": [{"path": slot.path.name, "bytes": slot.size,
                           "active": bool(slot.meta.get("active")),
                           "job_id": slot.meta.get("job_id"), "item_id": slot.meta.get("item_id"),
                           "source": slot.meta.get("source"), "created_at": slot.meta.get("created_at")}
                          for slot in slots],
            }
