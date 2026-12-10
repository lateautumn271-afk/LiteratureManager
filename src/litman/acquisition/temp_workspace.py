"""Managed ``temp/`` workspace: owner-tagged slots, age/size rotation, no silent growth.

Rules (R5-32A / R6-34B / R7-45C / R7-46B, A-17/A-20/A-21):
    * every slot carries job_id / item_id / source / etag / created_at / active;
    * idle slots age out first, then the oldest idle slots are dropped;
    * a slot still in use is never deleted — the caller is asked to pause instead;
    * a single file that cannot fit the budget fails immediately with
      TEMP_BUDGET_EXCEEDED rather than looping between pause and cleanup;
    * one slot per *candidate URL*:同一 job/item/source 下的第二个候选绝不复用
      第一个候选的 ``.part``（见 :func:`TempWorkspace.allocate`）。
"""

from __future__ import annotations

import hashlib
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
#: 同一 ``(job, item, source)`` 最多为多少个不同候选各留一个槽位，超过就退化成
#: 时间戳命名的兜底名（避免病态页面抽出上百条候选时把 temp/ 撑满）。
SLOT_NAME_ATTEMPTS = 24


def slot_key(url) -> str:
    """把候选 URL 压成 10 位十六进制指纹（不落原文，避免 URL 里的凭证进 meta）。"""
    text = str(url or "").strip()
    if not text:
        return ""
    return hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()[:10]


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
                 declared_size: int | None = None, url: str | None = None) -> TempSlot:
        """为一次下载要一个槽位。

        ``url`` 只参与命名与续传判定（存的是指纹，不是原文）：同一个候选重试时
        拿回同一个槽位继续续传，**换一个候选就换一个槽位**。旧行为按
        ``(job_id, item_id, source)`` 命名，导致同一篇文献的第二个候选直接复用
        第一个候选的 ``.part``——第一个候选的 etag 被当成第二个候选的 etag，
        ``Range: bytes=<已有字节数>-`` 撞上已经完整的文件，服务器回 ``HTTP 416``，
        现场还留下一份 ``active=True`` 的假"可续传槽"。

        已 ``release()`` 的槽位（``active=False``）是校验失败的现场，它的路径写在
        ``state["worst"]["detail"]`` 里等着人工复核：**既不续传，也不覆盖、不删除**，
        只能另开新槽。
        """
        with self._lock:
            self._guard_single(declared_size)
            self.enforce_budget()
            base = "j%d-i%d-%s" % (job_id, item_id, abs(hash(source)) % 100000)
            url_key = slot_key(url)
            for name in self._slot_names(base, url_key):
                path = self.root / (name + DATA_SUFFIX)
                meta_path = self.root / (name + DATA_SUFFIX + META_SUFFIX)
                meta = {
                    "job_id": job_id, "item_id": item_id, "source": source,
                    "etag": None, "last_modified": None, "created_at": _now_iso(),
                    "active": True, "declared_size": declared_size, "bytes_written": 0,
                }
                if url_key:
                    meta["url_key"] = url_key
                if not path.exists() and not meta_path.exists():
                    path.touch()
                    slot = TempSlot(path, meta_path, meta)
                    slot.save_meta()
                    return slot
                existing = self._read_meta(meta_path)
                if not self._resumable(path, existing, url_key):
                    continue
                # 同一个候选的现场：接着用它的 etag / last_modified 续传。
                meta.update({k: v for k, v in existing.items()
                             if k in ("etag", "last_modified", "url_key")})
                meta["bytes_written"] = path.stat().st_size
                slot = TempSlot(path, meta_path, meta)
                slot.save_meta()
                return slot
            # 兜底：名字全被占且都不属于这个候选。给一个不会与任何既有文件重名的槽。
            name = "%s-%d" % (base, int(self._clock() * 1000))
            path = self.root / (name + DATA_SUFFIX)
            while path.exists():
                name = "%s-%d" % (name, int(self._clock() * 1000) % 1000)
                path = self.root / (name + DATA_SUFFIX)
            meta_path = self.root / (name + DATA_SUFFIX + META_SUFFIX)
            meta = {
                "job_id": job_id, "item_id": item_id, "source": source,
                "etag": None, "last_modified": None, "created_at": _now_iso(),
                "active": True, "declared_size": declared_size, "bytes_written": 0,
            }
            if url_key:
                meta["url_key"] = url_key
            path.touch()
            slot = TempSlot(path, meta_path, meta)
            slot.save_meta()
            return slot

    @staticmethod
    def _slot_names(base: str, url_key: str):
        """候选槽位名，按"先继承认领、再新开"的顺序产出。"""
        yield base
        if url_key:
            yield "%s-%s" % (base, url_key)
        for index in range(2, SLOT_NAME_ATTEMPTS + 1):
            yield "%s-%s-%d" % (base, url_key or "alt", index)

    @staticmethod
    def _read_meta(meta_path: Path) -> dict:
        try:
            return json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    @staticmethod
    def _resumable(path: Path, existing: dict, url_key: str) -> bool:
        """既有槽位能不能被这次分配接着用。"""
        try:
            if not path.is_file():
                return False
        except OSError:
            return False
        if existing.get("active") is False:
            # 已 release：成品或待人工复核的现场，绝不续传、绝不覆盖。
            return False
        recorded = existing.get("url_key")
        if url_key and recorded and recorded != url_key:
            # 同一条文献的另一个候选：换槽，别把两条候选的字节混在一个文件里。
            return False
        return True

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
