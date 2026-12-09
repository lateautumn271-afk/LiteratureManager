"""Non-interactive CLI skeleton (stdlib argparse only, offline and read-only).

Exit codes are deterministic:
    0  success
    1  runtime failure (unexpected)
    2  usage refusal (missing flag, bad arguments)
    3  validation / incompleteness (root incomplete, input rejected, scan refused)

No command writes into a scanned library, downloads anything, or contacts the
network. ``scan`` requires ``--read-only`` explicitly.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from litman import __version__
from litman.portable import (
    SUBDIRS,
    PortableError,
    init_portable_root,
    load_config,
    write_settings,
)

EXIT_OK = 0
EXIT_RUNTIME = 1
EXIT_USAGE = 2
EXIT_INVALID = 3


class UsageError(RuntimeError):
    """命令行取值错误（选择器非法、参数组合冲突）。

    走 :func:`_fail` 的统一出口，因此 ``--json`` 调用方拿到的仍是结构化
    ``{"ok": false, "error": ..., "detail": ...}``，而不是裸 traceback。
    """

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__("%s: %s" % (code, detail) if detail else code)
        self.code = code
        self.detail = detail


def _configure_stdio_utf8() -> None:
    """把 stdout/stderr 切到 UTF-8，避免 Windows ``cp936`` 下的编码崩溃。

    实测：题目里带 ``\\xa0``（``Simurv\\xa04.1``）时作业其实已在 DB 里
    ``COMPLETED/DONE``，但 ``print(json.dumps(..., ensure_ascii=False))`` 在
    ``cp936`` 控制台抛 ``UnicodeEncodeError``，进程以 ``rc=1`` 退出且 JSON 为空。
    受限流（无 ``reconfigure``）时静默跳过——真正的兜底在 :func:`_print`。
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if not callable(reconfigure):
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError, ValueError):
            continue


def _encode_safe(text: str, stream=None) -> str:
    """把无法编码的字符就地替换掉，保证这一行一定能写出去。"""
    stream = stream or sys.stdout
    encoding = getattr(stream, "encoding", None) or "ascii"
    try:
        return str(text).encode(encoding, "replace").decode(encoding, "replace")
    except (LookupError, UnicodeError):
        return str(text).encode("ascii", "backslashreplace").decode("ascii")


def _print(text: str, *, ascii_variant: str | None = None, stream=None) -> None:
    """``print`` 的编码安全版本：失败时改写可编码版本，绝不向调用方抛异常。"""
    target = stream or sys.stdout
    try:
        print(text, file=target)
    except UnicodeEncodeError:
        print(ascii_variant if ascii_variant is not None else _encode_safe(text, target),
              file=target)


def _emit(payload: dict, as_json: bool) -> None:
    if as_json:
        # JSON 必须**永远合法**：受限流里退回 ensure_ascii 转义，而不是替换字符。
        _print(json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2),
               ascii_variant=json.dumps(payload, ensure_ascii=True, sort_keys=True, indent=2))
        return
    for key, value in payload.items():
        _print("%s: %s" % (key, value))


def cmd_init(args) -> int:
    try:
        paths = init_portable_root(args.portable_root)
        created = write_settings(paths)
    except PortableError as exc:
        _emit({"ok": False, "error": exc.code, "detail": exc.detail}, args.json)
        return EXIT_INVALID
    _emit({"ok": True, "version": __version__, "settings_created": created,
           "paths": paths.as_dict()}, args.json)
    return EXIT_OK


def cmd_status(args) -> int:
    root = Path(args.portable_root).expanduser()
    if not root.is_dir():
        _emit({"ok": False, "error": "E_PORTABLE_ROOT", "detail": "root does not exist"}, args.json)
        return EXIT_INVALID
    missing = [name for name in SUBDIRS if not (root / name).is_dir()]
    payload = {
        "ok": not missing,
        "root": str(root.resolve()),
        "missing": missing,
        "version": __version__,
    }
    if not missing:
        try:
            paths = init_portable_root(root)  # idempotent existence check only
            config = load_config(paths)
        except PortableError as exc:
            _emit({"ok": False, "error": exc.code, "detail": exc.detail}, args.json)
            return EXIT_INVALID
        payload["config"] = config.to_dict()
        payload["settings_present"] = paths.settings.exists()
    _emit(payload, args.json)
    return EXIT_OK if not missing else EXIT_INVALID


def cmd_intake(args) -> int:
    from litman.intake import batch
    from litman.intake.history import History

    source_path = Path(args.input).expanduser()
    if not source_path.is_file():
        _emit({"ok": False, "error": "E_INPUT_MISSING", "detail": str(source_path)}, args.json)
        return EXIT_INVALID
    suffix = source_path.suffix.lower().lstrip(".") or "txt"
    if suffix not in batch.FORMATS:
        _emit({"ok": False, "error": "E_SOURCE_FORMAT", "detail": suffix}, args.json)
        return EXIT_INVALID
    try:
        source = batch.Source(source_path.name, suffix, source_path.read_bytes())
        result = batch.ingest([source], target_library_id=args.library,
                              histories={args.library: History()})
    except batch.BatchError as exc:
        detail = getattr(exc, "detail", str(exc))
        _emit({"ok": False, "error": str(exc.code) if hasattr(exc, "code") else "E_BATCH",
               "detail": detail}, args.json)
        return EXIT_INVALID
    except OSError as exc:
        _emit({"ok": False, "error": "E_INPUT_UNREADABLE", "detail": str(exc)}, args.json)
        return EXIT_INVALID

    stats = result.queue.stats
    payload = {
        "ok": True,
        "library": args.library,
        "source": source_path.name,
        "format": suffix,
        "candidates": len(result.queue.items),
        "pending": len(result.queue.pending),
        "invalid_rows": len(result.queue.invalid_rows),
        "duplicate_rows": len(result.queue.duplicate_rows),
        "stats": {key: stats[key] for key in sorted(stats)} if isinstance(stats, dict) else stats,
        "verified_archived": result.verified_archived,
        "wrote_library": False,
    }
    _emit(payload, args.json)
    return EXIT_OK


def _open_db(args):
    from litman.db import Database
    return Database(Path(args.portable_root).expanduser().resolve())


def cmd_library_add(args) -> int:
    target = Path(args.path).expanduser()
    if not target.is_dir():
        _emit({"ok": False, "error": "E_LIBRARY_PATH", "detail": str(target)}, args.json)
        return EXIT_INVALID
    db = None
    try:
        db = _open_db(args)
        row = db.register_library(args.name, args.name, str(target.resolve()))
    except Exception as exc:  # noqa: BLE001
        _emit({"ok": False, "error": getattr(exc, "code", type(exc).__name__),
               "detail": getattr(exc, "detail", str(exc))}, args.json)
        return EXIT_INVALID
    finally:
        if db is not None:
            db.close()
    _emit({"ok": True, **row, "files_touched": 0}, args.json)
    return EXIT_OK


def cmd_library_list(args) -> int:
    db = None
    try:
        db = _open_db(args)
        rows = db.list_libraries()
    except Exception as exc:  # noqa: BLE001
        _emit({"ok": False, "error": getattr(exc, "code", type(exc).__name__),
               "detail": getattr(exc, "detail", str(exc))}, args.json)
        return EXIT_INVALID
    finally:
        if db is not None:
            db.close()
    _emit({"ok": True, "count": len(rows), "libraries": rows}, args.json)
    return EXIT_OK


def cmd_library_remove(args) -> int:
    from litman.adoption import remove_library

    db = None
    try:
        db = _open_db(args)
        result = remove_library(db, args.library_id,
                                reassign_children=bool(args.reassign_children))
    except Exception as exc:  # noqa: BLE001
        _emit({"ok": False, "error": getattr(exc, "code", type(exc).__name__),
               "detail": getattr(exc, "detail", str(exc))}, args.json)
        return EXIT_INVALID
    finally:
        if db is not None:
            db.close()
    _emit(result, args.json)
    return EXIT_OK


def cmd_adopt(args) -> int:
    """Phase A (in-place index) + optional Phase B (online completion)."""
    from litman.adoption import run_adoption

    db = None
    last = {"processed": -1}

    def progress(snapshot: dict) -> None:
        if args.json:
            return
        processed = int(snapshot.get("processed") or 0)
        total = int(snapshot.get("total") or 0)
        step = max(50, total // 10) if total else 50
        if processed != total and processed - last["processed"] < step:
            return
        last["processed"] = processed
        _print("[%s] %d/%d · 新增 %d · 更新 %d · 跳过 %d · 含 DOI %d · 异常 %d" % (
            snapshot.get("phase") or "A", processed, total,
            snapshot.get("adopted") or 0, snapshot.get("updated") or 0,
            snapshot.get("skipped") or 0, snapshot.get("with_doi") or 0,
            snapshot.get("corrupt") or 0))

    try:
        db = _open_db(args)
        if db.get_library(args.library_id) is None:
            _emit({"ok": False, "error": "E_LIBRARY_MISSING",
                   "detail": args.library_id}, args.json)
            return EXIT_INVALID
        result = run_adoption(
            db, args.portable_root, args.library_id,
            workers=args.workers, limit=args.limit, dry_run=bool(args.dry_run),
            enrich_bib=bool(args.enrich_bib), resolve_doi=bool(args.resolve_doi),
            enrich_only=bool(args.enrich_only), write_report=not args.no_report,
            on_progress=progress)
    except Exception as exc:  # noqa: BLE001
        _emit({"ok": False, "error": getattr(exc, "code", type(exc).__name__),
               "detail": getattr(exc, "detail", str(exc))}, args.json)
        return EXIT_INVALID
    finally:
        if db is not None:
            db.close()
    if not args.json:
        _print("入库完成：新增 %d · 更新 %d · 跳过 %d · 含 DOI %d · 无 DOI %d · 异常 %d" % (
            result.get("adopted", 0), result.get("updated", 0),
            result.get("skipped", 0), result.get("with_doi", 0),
            result.get("without_doi", 0), result.get("corrupt", 0)))
        if result.get("report_path"):
            _print("体检报告：%s" % result["report_path"])
        _print("磁盘改动：0 个文件（只读扫描）")
    _emit(result, args.json)
    return EXIT_OK


def cmd_db_backup(args) -> int:
    db = None
    try:
        db = _open_db(args)
        result = db.backup_database()
    except Exception as exc:  # noqa: BLE001
        _emit({"ok": False, "error": getattr(exc, "code", type(exc).__name__),
               "detail": getattr(exc, "detail", str(exc))}, args.json)
        return EXIT_INVALID
    finally:
        if db is not None:
            db.close()
    _emit({"ok": True, **result}, args.json)
    return EXIT_OK


def cmd_db_integrity(args) -> int:
    db = None
    try:
        db = _open_db(args)
        report = db.integrity_report()
    except Exception as exc:  # noqa: BLE001
        _emit({"ok": False, "error": getattr(exc, "code", type(exc).__name__),
               "detail": getattr(exc, "detail", str(exc))}, args.json)
        return EXIT_INVALID
    finally:
        if db is not None:
            db.close()
    ok = report.get("integrity") == "ok"
    _emit({"ok": ok, **report}, args.json)
    return EXIT_OK if ok else EXIT_INVALID


def cmd_ui(args) -> int:
    """Launch the v3.0 Win11 desktop shell (local-only server + WebView2 window)."""
    from litman.gui.launcher import run
    return run(getattr(args, "portable_root", None),
               browser=bool(getattr(args, "browser", False)),
               web_dir=getattr(args, "web_dir", None))


def _portable(args):
    from litman.portable import init_portable_root, load_config
    paths = init_portable_root(Path(args.portable_root).expanduser())
    return paths, load_config(paths)


def cmd_temp_status(args) -> int:
    try:
        paths, config = _portable(args)
        from litman.acquisition.temp_workspace import TempWorkspace
        report = TempWorkspace(paths, config).status()
    except Exception as exc:  # noqa: BLE001
        _emit({"ok": False, "error": getattr(exc, "code", type(exc).__name__),
               "detail": getattr(exc, "detail", str(exc))}, args.json)
        return EXIT_INVALID
    _emit({"ok": True, **report}, args.json)
    return EXIT_OK


def cmd_temp_clean(args) -> int:
    try:
        paths, config = _portable(args)
        from litman.acquisition.temp_workspace import TempWorkspace
        report = TempWorkspace(paths, config).clean()
    except Exception as exc:  # noqa: BLE001
        _emit({"ok": False, "error": getattr(exc, "code", type(exc).__name__),
               "detail": getattr(exc, "detail", str(exc))}, args.json)
        return EXIT_INVALID
    _emit({"ok": True, **report}, args.json)
    return EXIT_OK


def cmd_cleanup_parts(args) -> int:
    db = None
    try:
        from litman.acquisition.legacy_part_cleanup import cleanup_registered_parts
        paths, config = _portable(args)
        db = _open_db(args)
        report = cleanup_registered_parts(db, config)
    except Exception as exc:  # noqa: BLE001
        _emit({"ok": False, "error": getattr(exc, "code", type(exc).__name__),
               "detail": getattr(exc, "detail", str(exc))}, args.json)
        return EXIT_INVALID
    finally:
        if db is not None:
            db.close()
    _emit({"ok": True, **report}, args.json)
    return EXIT_OK


EXIT_NEED_REVIEW = 6
EXIT_INVALID_PDF = 7


def cmd_validate(args) -> int:
    from litman.validation import WorkTarget, ValidationBackendUnavailable, validate_candidate

    path = Path(args.file).expanduser()
    if not path.is_file():
        _emit({"ok": False, "error": "E_INPUT_MISSING", "detail": str(path)}, args.json)
        return EXIT_INVALID

    target = WorkTarget(doi=args.doi, title=args.title, first_author_family=args.author,
                        year=args.year, kind=args.kind, isbn=args.isbn, edition=args.edition)

    db = None
    try:
        if args.portable_root:
            db = _open_db(args)
        outcome = validate_candidate(path, target, db=db)
    except ValidationBackendUnavailable as exc:
        _emit({"ok": False, "error": exc.code, "detail": str(exc)}, args.json)
        return EXIT_INVALID
    except Exception as exc:  # noqa: BLE001
        _emit({"ok": False, "error": getattr(exc, "code", type(exc).__name__),
               "detail": getattr(exc, "detail", str(exc))}, args.json)
        return EXIT_INVALID
    finally:
        if db is not None:
            db.close()

    payload = {"ok": outcome.passed, "file": path.name, **outcome.as_dict()}
    _emit(payload, args.json)
    if outcome.decision == "VERIFIED":
        return EXIT_OK
    if outcome.decision == "INVALID_PDF":
        return EXIT_INVALID_PDF
    return EXIT_NEED_REVIEW


def _fail(args, exc) -> int:
    _emit({"ok": False, "error": getattr(exc, "code", type(exc).__name__),
           "detail": getattr(exc, "detail", str(exc))}, args.json)
    return EXIT_INVALID


def cmd_plan(args) -> int:
    from litman.archive import plan_dedup, plan_organize
    from litman.archive.planner import write_plan

    db = None
    try:
        db = _open_db(args)
        if args.kind == "dedup":
            plan = plan_dedup(db, args.library)
        else:
            plan = plan_organize(db, args.library, recursive=args.recursive,
                                 strict_rename=bool(getattr(args, "strict_rename", False)))
        write_plan(plan, args.output)
    except Exception as exc:  # noqa: BLE001
        return _fail(args, exc)
    finally:
        if db is not None:
            db.close()
    _emit({"ok": True, "plan_sha256": plan["plan_sha256"], "kind": plan["kind"],
           "library_id": plan["library_id"], "actions": len(plan["actions"]),
           "summary": plan["summary"], "plan_path": str(args.output)}, args.json)
    return EXIT_OK


def cmd_approve(args) -> int:
    from litman.archive.planner import read_plan

    db = None
    try:
        plan = read_plan(args.plan)
        db = _open_db(args)
        approval = db.record_plan_approval(plan["plan_sha256"], plan["library_id"],
                                           "%s plan with %d actions"
                                           % (plan["kind"], len(plan["actions"])),
                                           ttl_minutes=args.ttl_minutes)
    except Exception as exc:  # noqa: BLE001
        return _fail(args, exc)
    finally:
        if db is not None:
            db.close()
    _emit({"ok": True, "approval_id": approval["approval_id"],
           "expires_at": approval["expires_at"], "plan_sha256": plan["plan_sha256"]}, args.json)
    return EXIT_OK


def cmd_apply(args) -> int:
    from litman.archive import apply_plan
    from litman.archive.planner import read_plan

    db = None
    try:
        if not args.approval:
            _emit({"ok": False, "error": "E_APPROVAL_REQUIRED",
                   "detail": "--approval is mandatory; there is no --yes shortcut"}, args.json)
            return EXIT_USAGE
        plan = read_plan(args.plan)
        db = _open_db(args)
        result = apply_plan(db, plan, args.approval)
    except Exception as exc:  # noqa: BLE001
        return _fail(args, exc)
    finally:
        if db is not None:
            db.close()
    _emit({"ok": True, **result}, args.json)
    return EXIT_OK


def cmd_import_candidates(args) -> int:
    """``import-candidates`` — the headless half of the Wave 16 hand-off.

    只写元数据 + 建作业：不下载、不移动文件、不写 SUCCESS。清单文件本身由
    literature-discovery 技能产出（`lm.candidates.v1`），这里只做校验与落库，
    结构不合法就原样报出错误码，绝不"修一修再说"。
    """
    from litman.discovery.candidates import (
        DEFAULT_CANDIDATES_FILENAME, CandidateError, find_latest_candidates,
        import_candidates_into_db, STAGING_DISCOVERY_DIRNAME,
    )

    root = Path(args.portable_root).expanduser().resolve()
    try:
        explicit = str(getattr(args, "file", None) or "").strip()
        if explicit and not getattr(args, "latest", False):
            source = Path(explicit).expanduser()
            if not source.is_file():
                raise CandidateError("E_CANDIDATES_FILE", str(source))
        else:
            source = find_latest_candidates(root)
            if source is None:
                raise CandidateError(
                    "E_CANDIDATES_FILE",
                    "no %s under %s" % (DEFAULT_CANDIDATES_FILENAME,
                                        root / STAGING_DISCOVERY_DIRNAME))
        db = _open_db(args)
        try:
            result = import_candidates_into_db(db, source, args.library,
                                               create_job=not args.no_job)
        finally:
            db.close()
    except Exception as exc:  # noqa: BLE001 - 统一走 _fail 的 JSON 契约
        return _fail(args, exc)

    payload = {key: value for key, value in result.items() if key != "records"}
    payload["path"] = str(source)
    if not args.json:
        payload["records"] = result.get("records") or []
    _emit(payload, args.json)
    return EXIT_OK


def _zotero_service(args):
    """A ``ZoteroService`` bound to this portable root and its saved settings."""
    from litman.integrations.zotero import ZoteroService
    from litman.portable import init_portable_root, load_config

    root = Path(args.portable_root).expanduser().resolve()
    paths = init_portable_root(root)
    try:
        config = load_config(paths)
    except Exception:  # noqa: BLE001 - 坏配置也要能探测，只是没有手动覆盖
        from litman.portable import PortableConfig
        config = PortableConfig()
    return ZoteroService(root, config)


def cmd_zotero_status(args) -> int:
    """``zotero-status`` —— 只读探测 + ``baseAttachmentPath`` 体检。

    只回答「装了没 / 在哪 / 数据目录在哪 / 是否在运行 / 附件根目录对不对齐」，
    不复制 ``zotero.sqlite``、不写任何 Zotero 文件。
    """
    from litman.integrations.zotero import (
        check_base_attachment_alignment, ZOTERO_ANCHOR,
    )

    try:
        service = _zotero_service(args)
        status = service.detect()
        roots = _library_roots_for(args.portable_root)
        alignment = check_base_attachment_alignment(status, roots)
    except Exception as exc:  # noqa: BLE001 - 统一走 _fail
        return _fail(args, exc)

    payload = status.to_dict()
    payload.update({"ok": True, "alignment": alignment, "library_roots": roots,
                    "anchor": ZOTERO_ANCHOR})
    _emit(payload, args.json)
    return EXIT_OK


def _library_roots_for(portable_root) -> list:
    """已登记文献库的根路径；读不到就算空——体检本来就是建议性的。"""
    from litman.db.database import Database

    database = None
    try:
        database = Database(Path(portable_root).expanduser().resolve())
        rows = database._conn.execute(
            "SELECT root_path FROM libraries ORDER BY id").fetchall()
        return [str(row[0]) for row in rows if str(row[0] or "").strip()]
    except Exception:  # noqa: BLE001
        return []
    finally:
        if database is not None:
            try:
                database.close()
            except Exception:  # noqa: BLE001
                pass


def cmd_zotero_export(args) -> int:
    """``zotero-export`` —— 增量（默认）或全量 BibLaTeX / RIS。"""
    from litman.integrations.zotero import library_work_views
    from litman.db.database import Database

    database = None
    try:
        service = _zotero_service(args)
        root = Path(args.portable_root).expanduser().resolve()
        database = Database(root)
        library = database.get_library(args.library)
        if library is None:
            from litman.discovery.candidates import CandidateError
            raise CandidateError("E_LIBRARY_MISSING", args.library)
        works = library_work_views(database, args.library, library["root_path"])
        result = service.export(
            works, library_id=args.library, fmt=args.format,
            incremental_only=not args.all, output_path=args.output)
    except Exception as exc:  # noqa: BLE001
        return _fail(args, exc)
    finally:
        if database is not None:
            database.close()
    _emit(result, args.json)
    return EXIT_OK


def cmd_zotero_missing(args) -> int:
    """``zotero-missing`` —— 只读列出「Zotero 有条目、但没有本地 PDF」的文献。

    与 ``zotero-status`` / ``zotero-export`` 一样只读：复制一份快照、读完即删，
    不写 ``zotero.sqlite``、不改 ``prefs.js``。``--json`` 给出完整清单（含
    ``broken_paths``，用来排查到底是哪个路径找不到）。
    """
    try:
        service = _zotero_service(args)
        payload = service.scan_missing_pdfs(getattr(args, "collection", None) or None)
    except Exception as exc:  # noqa: BLE001 - 统一走 _fail 的 JSON 契约
        return _fail(args, exc)

    if args.json:
        _emit(payload, True)
        return EXIT_OK
    _print("缺 PDF: %d（无附件 %d / 断链 %d）；扫描条目 %d，来源 %s"
           % (payload["total"], payload["no_pdf_count"], payload["broken_link_count"],
              payload["scanned"], payload["source"]))
    for item in payload["items"]:
        reason = "无PDF" if item["missing_reason"] == "no_pdf" else "断链"
        _print("%-10s %-6s %-6s %s" % (item["item_key"], item["year"] or "", reason,
                                       item["title"] or "（无标题）"))
        if item["broken_paths"]:
            _print("           期望路径: %s" % item["broken_paths"][0])
    return EXIT_OK


def cmd_manual_import(args) -> int:
    db = None
    try:
        db = _open_db(args)
        folder = getattr(args, "dir", None)
        if folder:
            from litman.archive import import_manual_directory

            job_id = None
            if str(getattr(args, "job", "") or "").strip():
                job_id = _resolve_job_selector(db, args.job, None)
            result = import_manual_directory(
                db, Path(folder).expanduser(), args.library,
                job_id=job_id,
                manifest_path=(Path(args.manifest).expanduser()
                               if getattr(args, "manifest", None) else None),
                move_processed=bool(getattr(args, "move_processed", False)),
                allow_single_page=bool(getattr(args, "allow_single_page", False)))
            _emit({"ok": True, **result}, args.json)
            # 只有"归档本身出错"（E_* 运行时失败）才算命令失败；UNMATCHED /
            # NEED_APPROVAL / AMBIGUOUS 都是要人来判断的结果，已如实写进 items。
            failed = any(item.get("status") == "ERROR" for item in result.get("items", []))
            return EXIT_INVALID if failed else EXIT_OK

        from litman.archive import import_manual_pdf
        from litman.validation import WorkTarget

        target = WorkTarget(doi=args.doi, title=args.title, first_author_family=args.author,
                            year=args.year, kind=args.kind, isbn=args.isbn, edition=args.edition)
        result = import_manual_pdf(db, Path(args.file).expanduser(), target, args.library,
                                   job_item_id=args.job_item,
                                   reject_single_page=bool(
                                       getattr(args, "reject_single_page", False)))
    except Exception as exc:  # noqa: BLE001
        return _fail(args, exc)
    finally:
        if db is not None:
            db.close()
    _emit({"ok": True, **result}, args.json)
    return EXIT_OK


def cmd_reconcile(args) -> int:
    from litman.archive import reconcile_incomplete_operations

    db = None
    try:
        db = _open_db(args)
        report = reconcile_incomplete_operations(db)
    except Exception as exc:  # noqa: BLE001
        return _fail(args, exc)
    finally:
        if db is not None:
            db.close()
    _emit({"ok": True, **report}, args.json)
    return EXIT_OK


def cmd_migrate_legacy(args) -> int:
    from litman.migration import migrate_legacy

    db = None
    try:
        paths, config = _portable(args)
        db = _open_db(args)
        report = migrate_legacy(db, config, library_id=args.library,
                                doi_txt=args.doi_txt,
                                scihub_config=args.scihub_config,
                                openalex_config=args.openalex_config,
                                badpdf_xlsx=args.badpdf_xlsx)
    except Exception as exc:  # noqa: BLE001
        return _fail(args, exc)
    finally:
        if db is not None:
            db.close()
    _emit({"ok": True, **report}, args.json)
    return EXIT_OK


def _resolve_job_selector(db, raw, library_id: str | None = None) -> int:
    """把 ``--job`` 的两种写法统一成整数 id：``latest`` 或显式整数。"""
    text = str(raw if raw is not None else "").strip()
    if text.lower() in ("latest", "last"):
        job_id = db.get_latest_job_id(library_id)
        if job_id is None:
            raise UsageError("E_JOB_MISSING", "库里还没有任何作业，无法使用 --job latest")
        return job_id
    try:
        return int(text)
    except (TypeError, ValueError):
        raise UsageError("E_JOB_SELECTOR", "--job 只接受作业编号或 latest，收到 %r" % (raw,))


def cmd_export(args) -> int:
    from litman.reporting import (export_doi_lists, export_job_report,
                                  export_unresolved_manifest)

    db = None
    try:
        db = _open_db(args)
        library_id = getattr(args, "library", None) or None
        if args.format == "unresolved":
            job_id = _resolve_job_selector(db, args.job, library_id)
            result = export_unresolved_manifest(db, job_id, args.output)
        else:
            job_id = _resolve_job_selector(db, args.job, library_id)
            if args.format == "txt":
                result = export_doi_lists(db, job_id, args.output)
            else:
                result = export_job_report(db, job_id, fmt=args.format, output_path=args.output)
    except Exception as exc:  # noqa: BLE001
        return _fail(args, exc)
    finally:
        if db is not None:
            db.close()
    _emit({"ok": True, **result}, args.json)
    return EXIT_OK


def cmd_where(args) -> int:
    """Report the default portable root and whether we are frozen (diagnostics)."""
    import sys as _sys
    from litman.portable import default_portable_root
    root = default_portable_root()
    _emit({"ok": True, "frozen": bool(getattr(_sys, "frozen", False)),
           "portable_root": str(root), "writable": _writable_dir(root)}, args.json)
    return EXIT_OK


def cmd_mcp(args) -> int:
    """``mcp`` — 纯标准库 stdio MCP Server（V3.4 Wave 21）。

    stdout 是协议通道：这里**绝不**打印 banner、版本号或调试日志，任何异常都
    写到 stderr 并以非零码退出，否则客户端会把第一帧当成非法 JSON 直接断开。
    """
    from litman.mcp.server import serve_stdio
    from litman.portable import default_portable_root

    raw = getattr(args, "portable_root", None)
    root = Path(raw).expanduser() if raw else default_portable_root()
    try:
        return serve_stdio(root)
    except Exception as exc:  # noqa: BLE001 - stdout must stay clean
        print("litman mcp: %s: %s" % (type(exc).__name__, exc), file=sys.stderr)
        return EXIT_RUNTIME


def _pipeline_paths(args):
    """解析便携根：显式传入就用它，否则按冻结/源码规则取默认根。"""
    from litman.portable import default_portable_root, init_portable_root, load_config
    raw = getattr(args, "portable_root", None)
    paths = init_portable_root(Path(raw).expanduser() if raw else default_portable_root())
    return paths, load_config(paths)


def _discovery_summary(discovery) -> dict:
    if discovery is None:
        return {}
    payload = discovery.as_dict()
    # 流水线输出只留摘要；逐条明细由 counts / items 与批次文件承载。
    payload.pop("records", None)
    return payload


def cmd_discover(args) -> int:
    from litman.discovery import save_bib_batch
    from litman.pipeline import run_discovery

    source = Path(args.input).expanduser()
    if not source.is_file():
        _emit({"ok": False, "error": "E_INPUT_MISSING", "detail": str(source)}, args.json)
        return EXIT_INVALID
    try:
        paths, config = _pipeline_paths(args)
        discovery = run_discovery(source, paths=paths, config=config,
                                  use_grobid=args.grobid,
                                  offline=args.offline, proxy_url=config.proxy_url)
        batch_path = None
        if args.output:
            batch_path = str(save_bib_batch(discovery.records, args.output))
    except Exception as exc:  # noqa: BLE001
        _emit({"ok": False, "error": getattr(exc, "code", type(exc).__name__),
               "detail": getattr(exc, "detail", str(exc))}, args.json)
        return EXIT_INVALID

    payload = {"ok": True, "input_kind": discovery.input_kind,
               "source": discovery.source_path,
               "records": [r.to_dict() for r in discovery.records],
               "confirmed": len(discovery.confirmed),
               "review": len(discovery.review),
               "not_found": len(discovery.not_found),
               "tier_counts": dict(discovery.tier_counts),
               "grobid_used": discovery.grobid_used,
               "llm_summary": dict(discovery.llm_summary),
               "warnings": list(discovery.warnings),
               "batch_path": batch_path,
               "proxy_configured": bool(config.proxy_url),
               "wrote_library": False}
    _emit(payload, args.json)
    return EXIT_OK


def cmd_pipeline(args) -> int:
    from litman.pipeline import run_pipeline

    source = Path(args.input).expanduser()
    if not source.is_file():
        _emit({"ok": False, "error": "E_INPUT_MISSING", "detail": str(source)}, args.json)
        return EXIT_INVALID

    db = None
    try:
        paths, config = _pipeline_paths(args)
        db = _open_db(args)
        if db.get_library(args.library) is None:
            _emit({"ok": False, "error": "E_LIBRARY_MISSING", "detail": args.library}, args.json)
            return EXIT_INVALID
        result = run_pipeline(source, library_id=args.library, db=db, paths=paths,
                              config=config, mode=args.mode, use_grobid=args.grobid,
                              offline=args.offline,
                              batch_output=args.batch_output)
    except Exception as exc:  # noqa: BLE001
        _emit({"ok": False, "error": getattr(exc, "code", type(exc).__name__),
               "detail": getattr(exc, "detail", str(exc))}, args.json)
        return EXIT_INVALID
    finally:
        if db is not None:
            db.close()

    payload = {"ok": bool(result.ok), "stage": result.stage, "mode": result.mode,
               "library_id": result.library_id, "job_id": result.job_id,
               "counts": dict(result.counts), "items": list(result.items),
               "pending_approval_plans": list(result.pending_approval_plans),
               "batch_path": result.batch_path, "warnings": list(result.warnings),
               "discovery": _discovery_summary(result.discovery),
               "proxy_configured": bool(config.proxy_url)}
    _emit(payload, args.json)
    return EXIT_OK if result.ok else EXIT_INVALID


# --------------------------------------------------------------------------- #
# adjudicate：侧栏 Agent 裁决的文件协议（V3.5 Wave 24）
# --------------------------------------------------------------------------- #
def _offline_registry_lookup(_doi):
    """``--offline`` 的注入点：注册机构一律"查不到"，Class B 因此必然被拦下。"""
    return None


def _emit_adjudication_table(payload: dict) -> None:
    """批次页的人读版：Agent 走 ``--json``，终端里的人看这个。"""
    if not payload.get("found"):
        _print(payload.get("reason") or "还没有裁决请求")
        return

    counts = payload.get("counts") or {}
    _print("批次 %s ｜ 来源 %s ｜ 共 %d 条（裁决 %d / 补 DOI %d）"
           % (payload.get("batch_id") or "-", payload.get("source_name") or "-",
              payload.get("total") or 0, counts.get("decide") or 0,
              counts.get("recover") or 0))
    if payload.get("anchors"):
        _print("已在库锚点：%s" % " ｜ ".join(str(item) for item in payload["anchors"]))

    for index, item in enumerate(payload.get("items") or [], start=1):
        _print("")
        _print("[%d] row_id=%s  %s  （当前状态 %s）"
               % (index, item.get("row_id") or "-",
                  "裁决" if item.get("mode") == "decide" else "补 DOI",
                  item.get("confirmation_status") or "-"))
        _print("    原引用: %s" % (item.get("raw_citation") or "-"))
        if item.get("script_note"):
            _print("    脚本意见: %s" % item["script_note"])
        candidates = item.get("candidates") or []
        if not candidates:
            _print("    候选: 无（脚本没找到 DOI，只能靠原引用判断）")
        for cand in candidates:
            authors = cand.get("authors") or []
            _print("    - %s  题名分 %.2f ｜ %s %s ｜ %s %s:%s"
                   % (cand.get("doi") or "-", cand.get("title_score") or 0.0,
                      authors[0] if authors else "?", cand.get("year") or "?",
                      cand.get("venue") or "-", cand.get("volume") or "-",
                      cand.get("pages") or "-"))
            _print("      %s" % (cand.get("title") or "-"))

    _print("")
    _print("提交方式：写 {\"decisions\": [{\"row_id\": ..., \"doi\": ..., \"reason\": ...}]}，"
           "再执行 litman-cli adjudicate-submit --file <该文件> --batch-id %s --json"
           % (payload.get("batch_id") or "-"))


def cmd_adjudicate_show(args) -> int:
    """``adjudicate-show`` — 打印待裁决批次（无 MCP 时 Agent 的只读入口）。"""
    from litman.discovery.adjudication import read_adjudication_request

    try:
        paths, _config = _pipeline_paths(args)
        payload = read_adjudication_request(paths.root, batch_id=args.batch_id,
                                            offset=int(args.offset or 0),
                                            limit=int(args.limit or 25))
    except Exception as exc:  # noqa: BLE001
        return _fail(args, exc)
    if args.json:
        _emit(payload, True)
    else:
        _emit_adjudication_table(payload)
    return EXIT_OK


def cmd_adjudicate_submit(args) -> int:
    """``adjudicate-submit`` — 校验 Agent 的决定并落盘（ADR-0002 硬门只在这里）。"""
    from litman.discovery.adjudication import validate_and_save_adjudication

    source = Path(args.file).expanduser()
    if not source.is_file():
        _emit({"ok": False, "error": "E_INPUT_MISSING", "detail": str(source)}, args.json)
        return EXIT_INVALID
    offline = bool(getattr(args, "offline", False))
    try:
        raw = source.read_text(encoding="utf-8-sig")
        paths, config = _pipeline_paths(args)
        result = validate_and_save_adjudication(
            paths.root, args.batch_id, raw,
            proxy_url=None if offline else getattr(config, "proxy_url", None),
            lookup_fn=_offline_registry_lookup if offline else None)
    except Exception as exc:  # noqa: BLE001
        return _fail(args, exc)

    summary = result["summary"]
    if args.json:
        _emit({"ok": True, "batch_id": result["batch_id"],
               "result_path": result["result_path"], "summary": summary,
               "decisions": result["decisions"]}, True)
    else:
        _print("批次 %s 已校验并落盘：%s" % (result["batch_id"], result["result_path"]))
        _print("裁决 %d 条 ｜ 确认 %d（注册机构补回 %d）｜ 拒绝 %d ｜ 拦截 %d ｜ 忽略 %d"
               % (summary["decided"], summary["confirmed"], summary["recovered"],
                  summary["rejected"], summary["blocked"], summary["ignored"]))
        for decision in result["decisions"]:
            _print("  %-10s %-9s %-24s %s"
                   % (decision["row_id"], decision["verdict"],
                      decision["doi"] or "-", decision["reason"]))
    return EXIT_OK


def _writable_dir(path) -> bool:
    import tempfile as _tempfile
    try:
        path.mkdir(parents=True, exist_ok=True)
        with _tempfile.NamedTemporaryFile(dir=str(path), prefix=".probe-", delete=True):
            return True
    except OSError:
        return False


# --------------------------------------------------------------------------- #
# sources：自定义来源模块管理（V2.3-T1）
# --------------------------------------------------------------------------- #
def _emit_sources_table(entries: list) -> None:
    print("%-16s %-10s %-8s %-6s %s" % ("名称", "类型", "状态", "版本", "说明"))
    for row in entries:
        if row.get("last_resort"):
            state = "L2 已开启" if row.get("enabled") else "L2 关闭"
        elif row.get("effective_enabled"):
            state = "启用"
        elif row.get("enabled"):
            state = "启用(缺条件)"
        else:
            state = "停用"
        note = row.get("description") or ""
        if row.get("missing_env"):
            note += " ｜ 缺环境变量: %s" % ",".join(row["missing_env"])
        if row.get("load_error"):
            note += " ｜ 加载错误: %s" % row["load_error"]
        elif row.get("needs_validation"):
            note += " ｜ 需 sources validate 才能读取清单"
        print("%-16s %-10s %-8s %-6s %s" % (row.get("name", ""), row.get("kind", ""),
                                            state, row.get("version", ""), note))


def cmd_sources_list(args) -> int:
    from litman.acquisition.source_registry import list_sources

    try:
        paths, config = _pipeline_paths(args)
        entries = list_sources(paths, config)
    except PortableError as exc:
        _emit({"ok": False, "error": exc.code, "detail": exc.detail}, args.json)
        return EXIT_INVALID
    if args.json:
        _emit({"ok": True, "count": len(entries), "sources": entries}, True)
    else:
        _emit_sources_table(entries)
    return EXIT_OK


def cmd_sources_validate(args) -> int:
    from litman.acquisition.source_registry import validate_plugin_file

    report = validate_plugin_file(args.file)
    _emit({**report, "ok": bool(report["ok"])}, args.json)
    return EXIT_OK if report["ok"] else EXIT_INVALID


def cmd_sources_import(args) -> int:
    from litman.acquisition.source_registry import import_plugin_file

    try:
        paths, _config = _pipeline_paths(args)
        result = import_plugin_file(paths, args.file, overwrite=bool(args.overwrite))
    except PortableError as exc:
        _emit({"ok": False, "error": exc.code, "detail": exc.detail}, args.json)
        return EXIT_INVALID
    _emit(result, args.json)
    return EXIT_OK if result.get("ok") else EXIT_INVALID


def _toggle(args, enable: bool) -> int:
    from litman.acquisition.source_registry import set_source_enabled

    try:
        paths, config = _pipeline_paths(args)
        new_config, result = set_source_enabled(
            paths, config, args.name, enable,
            acknowledge_risk=bool(getattr(args, "acknowledge_risk", False)))
        payload = dict(result)
        payload["disabled_sources"] = list(new_config.disabled_sources)
        payload["enabled_custom_sources"] = list(new_config.enabled_custom_sources)
    except PortableError as exc:
        _emit({"ok": False, "error": exc.code, "detail": exc.detail}, args.json)
        return EXIT_INVALID
    _emit(payload, args.json)
    if payload.get("risk_notice"):
        # 强制输出：风险告知必须出现在任何"开关已打开"的输出之前/之内。
        print(payload["risk_notice"], file=sys.stderr)
    return EXIT_OK if result.get("ok") else EXIT_INVALID


def cmd_sources_enable(args) -> int:
    return _toggle(args, True)


def cmd_sources_disable(args) -> int:
    return _toggle(args, False)


def cmd_sources_remove(args) -> int:
    from litman.acquisition.source_registry import remove_custom_source

    try:
        paths, config = _pipeline_paths(args)
        new_config, result = remove_custom_source(paths, config, args.name)
        payload = dict(result)
        payload["enabled_custom_sources"] = list(new_config.enabled_custom_sources)
    except PortableError as exc:
        _emit({"ok": False, "error": exc.code, "detail": exc.detail}, args.json)
        return EXIT_INVALID
    _emit(payload, args.json)
    return EXIT_OK if result.get("ok") else EXIT_INVALID


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="litman", description="LiteratureManager offline CLI")
    parser.add_argument("--version", action="version", version="litman %s" % __version__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="create the portable root layout")
    p_init.add_argument("--portable-root", required=True)
    p_init.add_argument("--json", action="store_true")
    p_init.set_defaults(func=cmd_init)

    p_status = sub.add_parser("status", help="inspect the portable root (read-only)")
    p_status.add_argument("--portable-root", required=True)
    p_status.add_argument("--json", action="store_true")
    p_status.set_defaults(func=cmd_status)

    p_intake = sub.add_parser("intake", help="parse DOIs in memory (no writes)")
    p_intake.add_argument("--input", required=True)
    p_intake.add_argument("--library", required=True)
    p_intake.add_argument("--json", action="store_true")
    p_intake.set_defaults(func=cmd_intake)

    p_library = sub.add_parser("library", help="register or list libraries")
    library_sub = p_library.add_subparsers(dest="library_command", required=True)
    p_lib_add = library_sub.add_parser("add", help="register library metadata only")
    p_lib_add.add_argument("--portable-root", required=True)
    p_lib_add.add_argument("--name", required=True)
    p_lib_add.add_argument("--path", required=True)
    p_lib_add.add_argument("--json", action="store_true")
    p_lib_add.set_defaults(func=cmd_library_add)
    p_lib_list = library_sub.add_parser("list", help="list registered libraries")
    p_lib_list.add_argument("--portable-root", required=True)
    p_lib_list.add_argument("--json", action="store_true")
    p_lib_list.set_defaults(func=cmd_library_list)
    p_lib_remove = library_sub.add_parser(
        "remove", help="deregister a library (metadata only; files on disk are untouched)")
    p_lib_remove.add_argument("library_id")
    p_lib_remove.add_argument("--portable-root", required=True)
    p_lib_remove.add_argument("--reassign-children", action="store_true",
                              help="re-point files under a registered child library, then remove")
    p_lib_remove.add_argument("--json", action="store_true")
    p_lib_remove.set_defaults(func=cmd_library_remove)

    p_adopt = sub.add_parser(
        "adopt", help="index an existing PDF folder in place (read-only on disk)")
    p_adopt.add_argument("library_id")
    p_adopt.add_argument("--portable-root", required=True)
    p_adopt.add_argument("--workers", type=int, default=None,
                         help="parallel readers, 1..12 (default: min(6, CPU))")
    p_adopt.add_argument("--limit", type=int, default=None,
                         help="stop after N un-indexed files (trial runs)")
    p_adopt.add_argument("--dry-run", action="store_true",
                         help="parse everything, write nothing")
    p_adopt.add_argument("--enrich-bib", action="store_true",
                         help="Phase B1: fill journal/authors via OpenAlex, 50 DOIs per batch")
    p_adopt.add_argument("--resolve-doi", action="store_true",
                         help="Phase B2: look up missing DOIs with a strict confidence gate")
    p_adopt.add_argument("--enrich-only", action="store_true",
                         help="skip Phase A and run only the requested Phase B steps")
    p_adopt.add_argument("--no-report", action="store_true",
                         help="do not write the health report under reports/")
    p_adopt.add_argument("--json", action="store_true")
    p_adopt.set_defaults(func=cmd_adopt)

    p_db = sub.add_parser("db", help="database maintenance")
    db_sub = p_db.add_subparsers(dest="db_command", required=True)
    p_db_backup = db_sub.add_parser("backup", help="online backup with rotation")
    p_db_backup.add_argument("--portable-root", required=True)
    p_db_backup.add_argument("--json", action="store_true")
    p_db_backup.set_defaults(func=cmd_db_backup)
    p_db_check = db_sub.add_parser("integrity", help="run PRAGMA integrity_check")
    p_db_check.add_argument("--portable-root", required=True)
    p_db_check.add_argument("--json", action="store_true")
    p_db_check.set_defaults(func=cmd_db_integrity)

    for name, func, help_text in (
            ("temp-status", cmd_temp_status, "inspect the managed temp workspace"),
            ("temp-clean", cmd_temp_clean, "clean idle/expired temp files"),
            ("cleanup-parts", cmd_cleanup_parts, "delete stale .part files in registered libraries")):
        sub_parser = sub.add_parser(name, help=help_text)
        sub_parser.add_argument("--portable-root", required=True)
        sub_parser.add_argument("--json", action="store_true")
        sub_parser.set_defaults(func=func)

    p_validate = sub.add_parser("validate", help="dual PDF validation (technical + identity)")
    p_validate.add_argument("--file", required=True)
    p_validate.add_argument("--doi", default=None)
    p_validate.add_argument("--title", default=None)
    p_validate.add_argument("--author", default=None)
    p_validate.add_argument("--year", type=int, default=None)
    p_validate.add_argument("--kind", choices=["ARTICLE", "BOOK", "CHAPTER"], default="ARTICLE")
    p_validate.add_argument("--isbn", default=None)
    p_validate.add_argument("--edition", default=None)
    p_validate.add_argument("--portable-root", default=None)
    p_validate.add_argument("--json", action="store_true")
    p_validate.set_defaults(func=cmd_validate)

    p_plan = sub.add_parser("plan", help="read-only archive preflight (no changes)")
    p_plan.add_argument("--portable-root", required=True)
    p_plan.add_argument("--library", required=True)
    p_plan.add_argument("--kind", choices=["dedup", "organize"], required=True)
    p_plan.add_argument("--recursive", action="store_true")
    p_plan.add_argument("--strict-rename", action="store_true", dest="strict_rename",
                        help="rename files that already sit in the right folder "
                             "(default: leave a correctly named file alone)")
    p_plan.add_argument("--output", required=True)
    p_plan.add_argument("--json", action="store_true")
    p_plan.set_defaults(func=cmd_plan)

    p_approve = sub.add_parser("approve", help="record a one-shot human approval")
    p_approve.add_argument("--portable-root", required=True)
    p_approve.add_argument("--plan", required=True)
    p_approve.add_argument("--ttl-minutes", type=int, default=30)
    p_approve.add_argument("--json", action="store_true")
    p_approve.set_defaults(func=cmd_approve)

    p_apply = sub.add_parser("apply", help="execute a plan with a consumed approval")
    p_apply.add_argument("--portable-root", required=True)
    p_apply.add_argument("--plan", required=True)
    p_apply.add_argument("--approval", required=True)
    p_apply.add_argument("--json", action="store_true")
    p_apply.set_defaults(func=cmd_apply)

    p_manual = sub.add_parser(
        "manual-import",
        help="archive a hand-supplied PDF, or batch-claim a Stage-3 staging directory")
    p_manual.add_argument("--portable-root", required=True)
    p_manual.add_argument("--library", required=True)
    source = p_manual.add_mutually_exclusive_group(required=True)
    source.add_argument("--file", default=None, help="one PDF with explicit bibliographic flags")
    source.add_argument("--dir", default=None,
                        help="staging directory of PDFs claimed by filename/DOI/composite evidence")
    p_manual.add_argument("--doi", default=None)
    p_manual.add_argument("--title", default=None)
    p_manual.add_argument("--author", default=None)
    p_manual.add_argument("--year", type=int, default=None)
    p_manual.add_argument("--kind", choices=["ARTICLE", "BOOK", "CHAPTER"], default="ARTICLE")
    p_manual.add_argument("--isbn", default=None)
    p_manual.add_argument("--edition", default=None)
    p_manual.add_argument("--job-item", type=int, default=None)
    p_manual.add_argument("--job", default=None,
                          help="(--dir) job id or 'latest'; scopes the candidate catalogue")
    p_manual.add_argument("--manifest", default=None,
                          help="(--dir) lm.unresolved_manifest.v1 from 'export --format unresolved'")
    p_manual.add_argument("--allow-single-page", action="store_true",
                          help="(--dir) accept 1-page PDFs; preview pages are rejected by default")
    p_manual.add_argument("--move-processed", action="store_true",
                          help="(--dir) move successfully archived PDFs into <dir>/_imported")
    p_manual.add_argument("--reject-single-page", action="store_true",
                          help="(--file) refuse a 1-page PDF (likely a publisher preview)")
    p_manual.add_argument("--json", action="store_true")
    p_manual.set_defaults(func=cmd_manual_import)

    p_candidates = sub.add_parser(
        "import-candidates",
        help="import an lm.candidates.v1 file written by the literature-discovery skill")
    p_candidates.add_argument("file", nargs="?", default=None,
                              help="candidates.json; omit (or use --latest) to auto-detect")
    p_candidates.add_argument("--portable-root", required=True)
    p_candidates.add_argument("--library", required=True)
    p_candidates.add_argument("--latest", action="store_true",
                              help="ignore <file> and use staging_discovery/candidates.json")
    p_candidates.add_argument("--no-job", action="store_true",
                              help="import metadata only; do not create a download job")
    p_candidates.add_argument("--json", action="store_true")
    p_candidates.set_defaults(func=cmd_import_candidates)

    p_reconcile = sub.add_parser("reconcile", help="reconcile incomplete intents with disk")
    p_reconcile.add_argument("--portable-root", required=True)
    p_reconcile.add_argument("--json", action="store_true")
    p_reconcile.set_defaults(func=cmd_reconcile)

    p_migrate = sub.add_parser("migrate-legacy", help="snapshot and sanitise legacy data")
    p_migrate.add_argument("--portable-root", required=True)
    p_migrate.add_argument("--library", default=None)
    p_migrate.add_argument("--doi-txt", default=None)
    p_migrate.add_argument("--scihub-config", default=None)
    p_migrate.add_argument("--openalex-config", default=None)
    p_migrate.add_argument("--badpdf-xlsx", default=None)
    p_migrate.add_argument("--json", action="store_true")
    p_migrate.set_defaults(func=cmd_migrate_legacy)

    p_export = sub.add_parser("export", help="export job reports from the database")
    p_export.add_argument("--portable-root", required=True)
    p_export.add_argument("--job", required=True,
                          help="job id, or 'latest' for the newest job (optionally scoped by --library)")
    p_export.add_argument("--format", choices=["txt", "csv", "json", "unresolved"],
                          required=True,
                          help="'unresolved' emits lm.unresolved_manifest.v1 for the Stage-3 bridge")
    p_export.add_argument("--output", required=True)
    p_export.add_argument("--library", default=None,
                          help="only used to scope --job latest")
    p_export.add_argument("--json", action="store_true")
    p_export.set_defaults(func=cmd_export)

    p_zstatus = sub.add_parser(
        "zotero-status",
        help="probe a local Zotero (read-only) and audit its linked-attachment root")
    p_zstatus.add_argument("--portable-root", required=True)
    p_zstatus.add_argument("--json", action="store_true")
    p_zstatus.set_defaults(func=cmd_zotero_status)

    p_zexport = sub.add_parser(
        "zotero-export", help="export a library as BibLaTeX (default) or RIS for Zotero")
    p_zexport.add_argument("--portable-root", required=True)
    p_zexport.add_argument("--library", required=True)
    p_zexport.add_argument("--format", choices=["bib", "ris"], default="bib")
    p_zexport.add_argument("--all", action="store_true",
                           help="export everything, not just works Zotero does not have")
    p_zexport.add_argument("--output", default=None)
    p_zexport.add_argument("--json", action="store_true")
    p_zexport.set_defaults(func=cmd_zotero_export)

    p_zmissing = sub.add_parser(
        "zotero-missing",
        help="list Zotero items that have no usable local PDF (read-only)")
    p_zmissing.add_argument("--portable-root", required=True)
    p_zmissing.add_argument("--collection", default=None,
                            help="only scan one collection key (see zotero-status)")
    p_zmissing.add_argument("--json", action="store_true")
    p_zmissing.set_defaults(func=cmd_zotero_missing)

    p_where = sub.add_parser("where", help="show the default portable root (diagnostics)")
    p_where.add_argument("--json", action="store_true")
    p_where.set_defaults(func=cmd_where)

    p_mcp = sub.add_parser(
        "mcp", help="run the stdlib stdio MCP server (JSON-RPC 2.0, newline-delimited)")
    p_mcp.add_argument("--portable-root", default=None,
                       help="portable root the tools operate on (default: auto-detected)")
    p_mcp.set_defaults(func=cmd_mcp)

    p_discover = sub.add_parser("discover", help="stage 1: parse PDF/citations into BibRecords")
    p_discover.add_argument("--input", required=True)
    p_discover.add_argument("--portable-root", default=None)
    p_discover.add_argument("--grobid", dest="grobid", action="store_true", default=True,
                            help="use local GROBID when available (degrades silently)")
    p_discover.add_argument("--no-grobid", dest="grobid", action="store_false")
    p_discover.add_argument("--offline", action="store_true",
                            help="parse/tier only: no network at all")
    p_discover.add_argument("--output", default=None, help="write an lm.bib_batch.v1 file")
    p_discover.add_argument("--json", action="store_true")
    p_discover.set_defaults(func=cmd_discover)

    p_pipeline = sub.add_parser("pipeline", help="run the unified discovery/archive pipeline")
    p_pipeline.add_argument("--input", required=True)
    p_pipeline.add_argument("--library", required=True)
    p_pipeline.add_argument("--portable-root", default=None)
    p_pipeline.add_argument("--mode", choices=["two-stage", "unattended"], default=None)
    p_pipeline.add_argument("--grobid", dest="grobid", action="store_true", default=True)
    p_pipeline.add_argument("--no-grobid", dest="grobid", action="store_false")
    p_pipeline.add_argument("--offline", action="store_true")
    p_pipeline.add_argument("--batch-output", default=None,
                            help="write the stage-1 batch here (two-stage hand-off)")
    p_pipeline.add_argument("--json", action="store_true")
    p_pipeline.set_defaults(func=cmd_pipeline)

    p_adj_show = sub.add_parser(
        "adjudicate-show",
        help="print the pending Agent adjudication batch (lm.adjudicate_request.v1)")
    p_adj_show.add_argument("--portable-root", default=None)
    p_adj_show.add_argument("--batch-id", default=None,
                            help="only read the batch with this id (mismatch reads as empty)")
    p_adj_show.add_argument("--offset", type=int, default=0)
    p_adj_show.add_argument("--limit", type=int, default=25,
                            help="items per page, 1..50")
    p_adj_show.add_argument("--json", action="store_true")
    p_adj_show.set_defaults(func=cmd_adjudicate_show)

    p_adj_submit = sub.add_parser(
        "adjudicate-submit",
        help="validate an Agent's decisions and write lm.adjudicate_result.v1")
    p_adj_submit.add_argument("--portable-root", default=None)
    p_adj_submit.add_argument("--file", required=True,
                              help="JSON file holding {\"decisions\": [...]} (or a bare list)")
    p_adj_submit.add_argument("--batch-id", required=True,
                              help="the batch id printed by adjudicate-show")
    p_adj_submit.add_argument("--offline", action="store_true",
                              help="never contact a registration agency (Class B then blocks)")
    p_adj_submit.add_argument("--json", action="store_true")
    p_adj_submit.set_defaults(func=cmd_adjudicate_submit)

    p_sources = sub.add_parser("sources", help="manage built-in and custom OA sources")
    sources_sub = p_sources.add_subparsers(dest="sources_command", required=True)
    p_src_list = sources_sub.add_parser("list", help="list built-in, policy and custom sources")
    p_src_list.add_argument("--portable-root", required=True)
    p_src_list.add_argument("--json", action="store_true")
    p_src_list.set_defaults(func=cmd_sources_list)
    p_src_validate = sources_sub.add_parser("validate", help="check a plugin file offline")
    p_src_validate.add_argument("--file", required=True)
    p_src_validate.add_argument("--json", action="store_true")
    p_src_validate.set_defaults(func=cmd_sources_validate)
    p_src_import = sources_sub.add_parser("import", help="copy a validated plugin (disabled)")
    p_src_import.add_argument("--portable-root", required=True)
    p_src_import.add_argument("--file", required=True)
    p_src_import.add_argument("--overwrite", action="store_true")
    p_src_import.add_argument("--json", action="store_true")
    p_src_import.set_defaults(func=cmd_sources_import)
    for action_name, action_func, action_help in (
            ("enable", cmd_sources_enable, "enable a built-in or custom source"),
            ("disable", cmd_sources_disable, "disable a built-in or custom source"),
            ("remove", cmd_sources_remove, "delete a custom source file")):
        action_parser = sources_sub.add_parser(action_name, help=action_help)
        action_parser.add_argument("--portable-root", required=True)
        action_parser.add_argument("--name", required=True)
        action_parser.add_argument("--json", action="store_true")
        if action_name == "enable":
            action_parser.add_argument(
                "--acknowledge-risk", action="store_true",
                help="已知情并承担风险，打开 enable_shadow_library_fallback（ADR-0005）")
        action_parser.set_defaults(func=action_func)

    p_ui = sub.add_parser("ui", help="start the Win11 desktop GUI (local-only server)")
    p_ui.add_argument("--portable-root", default=None)
    p_ui.add_argument("--browser", action="store_true",
                      help="open an app-mode Edge/Chrome window instead of WebView2")
    p_ui.add_argument("--web-dir", default=None,
                      help="directory holding the built frontend (default: ui/dist)")
    p_ui.set_defaults(func=cmd_ui)
    return parser


def main(argv=None) -> int:
    _configure_stdio_utf8()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except BrokenPipeError:
        return EXIT_RUNTIME
    except Exception as exc:  # noqa: BLE001 - CLI must not traceback on users
        if getattr(args, "json", False):
            payload = {"ok": False, "error": type(exc).__name__, "detail": str(exc)}
            _print(json.dumps(payload, ensure_ascii=False, sort_keys=True),
                   ascii_variant=json.dumps(payload, ensure_ascii=True, sort_keys=True))
        else:
            _print("error: %s" % exc, stream=sys.stderr)
        return EXIT_RUNTIME


if __name__ == "__main__":
    raise SystemExit(main())
