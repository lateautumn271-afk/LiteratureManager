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
#: 待人工复核的现场单独放一个子目录（Wave 38A）。原因有两层：
#:
#: 1. ``temp/`` 的配额只该管"正在下载/刚下完"，而待核实文件可能要躺上几天等用户
#:    点一下——把它们算进配额，一次大批量就会因为几十个待核实文件把下载配额顶满，
#:    后面的正常条目全部 ``TEMP_BUDGET_EXCEEDED``；
#: 2. 配额清理（``enforce_budget`` / ``clean``）按"空闲且最老先删"轮转，待核实
#:    文件恰好是"空闲"的——留着它们在顶层，迟早会被当成垃圾删掉。
#:
#: 槽位扫描只看 ``temp/`` 顶层（``_slots()`` 用非递归 glob），所以这个子目录天然
#: 不参与配额统计与清理，不需要额外的排除逻辑。
REVIEW_HOLD_DIRNAME = "review_hold"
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

    # -- 单条收尾：立即清 / 移进待核实区 ------------------------------------

    @property
    def review_hold_root(self) -> Path:
        return self.root / REVIEW_HOLD_DIRNAME

    def discard_file(self, path) -> bool:
        """按路径删掉一个临时文件（连同它的 ``.meta.json``）；返回是否真的删了。

        只认 ``temp/`` 顶层与 ``review_hold/`` 之下的文件——传进来一个别处的路径
        直接拒掉，避免"某处拼错一个变量名就把用户库里的 PDF 删了"。
        """
        target = Path(str(path))
        with self._lock:
            if not self._owns(target):
                return False
            removed = False
            for candidate in (target, Path(str(target) + META_SUFFIX)):
                try:
                    if candidate.is_file():
                        candidate.unlink()
                        removed = True
                    elif candidate.exists():
                        candidate.unlink()
                        removed = True
                except OSError:
                    continue
            return removed

    def reclaim_stale_active(self, *, active_job_id: int | None = None,
                             max_age_seconds: float = 3600.0) -> dict:
        """回收僵尸 ``active=True`` 槽位：只标回空闲并写回元数据，不删文件。

        仅扫描 ``temp/`` 顶层的 ``*.part.meta.json``（绝不碰 ``review_hold/``
        与 ``ui_plans/``）。属于其它 job 的活跃槽位，或创建时间超过
        ``max_age_seconds`` 的活跃槽位，一律标记 ``active=False`` 并交给
        ``enforce_budget`` / ``purge_idle`` 统一决定去留。
        """
        reclaimed = 0
        reclaimed_bytes = 0
        with self._lock:
            for slot in self._slots():
                if slot.meta.get("active") is not True:
                    continue
                other_job = (active_job_id is not None
                             and slot.meta.get("job_id") != active_job_id)
                expired = self._age_seconds(slot) >= float(max_age_seconds)
                if not (other_job or expired):
                    continue
                size = slot.size
                slot.meta["active"] = False
                slot.meta["released_at"] = _now_iso()
                slot.meta["bytes_written"] = size
                try:
                    slot.save_meta()
                except OSError:
                    continue
                reclaimed += 1
                reclaimed_bytes += size
        return {"reclaimed": reclaimed, "reclaimed_bytes": reclaimed_bytes}

    def purge_idle(self) -> dict:
        """清空顶层所有空闲（``active == False``）临时槽位，供一键清理使用。

        不受 ``temp_max_age_days`` / ``temp_max_bytes`` 限制；绝不碰任何
        ``active == True`` 槽位、``review_hold/`` 待核实文件或 ``ui_plans/``。
        """
        with self._lock:
            removed: list = []
            freed = 0
            for slot in self._slots():
                if slot.meta.get("active"):
                    continue
                freed += self._remove(slot, removed)
            return {"removed": removed, "removed_count": len(removed),
                    "freed_bytes": freed, "usage_bytes": self.usage(),
                    "quota_bytes": self.config.temp_max_bytes}

    def hold_for_review(self, path, *, job_id=None, item_id=None) -> Path | None:
        """把"下到了但身份存疑"的现场移进 ``temp/review_hold/``，返回新路径。

        移动而不是复制：原文件已经不再参与任何续传（元数据 ``active=False``），
        留着它只会占配额；而删除它等于把"人工只要看一眼就能定案"的证据扔掉。
        移动失败（被占用/权限）时返回 ``None``，调用方保留原路径照常报错。
        """
        source = Path(str(path))
        with self._lock:
            if not self._owns(source) or not source.is_file():
                return None
            directory = self.review_hold_root
            try:
                directory.mkdir(parents=True, exist_ok=True)
            except OSError:
                return None
            destination = directory / source.name
            counter = 1
            while destination.exists():
                destination = directory / ("%s.%d%s" % (
                    source.stem, counter, source.suffix))
                counter += 1
            meta_source = Path(str(source) + META_SUFFIX)
            meta_target = Path(str(destination) + META_SUFFIX)
            try:
                os.replace(str(source), str(destination))
            except OSError:
                return None
            meta = self._read_meta(meta_source)
            meta.update({"active": False, "review_hold": True,
                         "held_at": _now_iso(), "bytes_written": destination.stat().st_size})
            if job_id is not None:
                meta.setdefault("job_id", job_id)
            if item_id is not None:
                meta.setdefault("item_id", item_id)
            try:
                meta_target.write_text(
                    json.dumps(meta, ensure_ascii=False, sort_keys=True), encoding="utf-8")
            except OSError:  # pragma: no cover - 元数据写不进去不影响文件本身
                pass
            try:
                meta_source.unlink(missing_ok=True)
            except OSError:
                pass
            return destination

    def _owns(self, path: Path) -> bool:
        """这个路径是否落在本工作区（``temp/`` 顶层或 ``review_hold/`` 下）。"""
        try:
            target = path.resolve()
            root = self.root.resolve()
            hold = self.review_hold_root.resolve()
        except OSError:  # pragma: no cover - Windows 上的畸形路径
            return False
        if target.parent == root:
            return True
        return hold == target.parent or hold in target.parents

    def review_hold(self) -> dict:
        """待核实区的只读清单（不进配额、不被清理）。"""
        directory = self.review_hold_root
        entries: list = []
        total = 0
        try:
            paths = sorted(directory.glob("*.part"))
        except OSError:  # pragma: no cover
            paths = []
        for path in paths:
            try:
                size = path.stat().st_size
            except OSError:
                size = 0
            total += size
            entries.append({"path": path.name, "bytes": size})
        return {"root": str(directory), "files": entries, "bytes": total}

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
            held = self.review_hold()
            return {
                "root": str(self.root),
                "usage_bytes": sum(slot.size for slot in slots),
                "quota_bytes": self.config.temp_max_bytes,
                "max_age_days": self.config.temp_max_age_days,
                "single_file_max_bytes": self.config.temp_single_file_max_bytes,
                # 待核实区独立计量：它不进配额、不被清理，但要能看见它有多大。
                "review_hold_bytes": held["bytes"],
                "review_hold_count": len(held["files"]),
                "files": [{"path": slot.path.name, "bytes": slot.size,
                           "active": bool(slot.meta.get("active")),
                           "job_id": slot.meta.get("job_id"), "item_id": slot.meta.get("item_id"),
                           "source": slot.meta.get("source"), "created_at": slot.meta.get("created_at")}
                          for slot in slots],
            }
