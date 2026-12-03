"""First gate: structural, per-page rendering and suspicious-content checks (A-04/A-05).

Read-only by construction: the document is opened, rendered and read — never
saved, never modified, never renamed. SHA-256 is streamed from the original file.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

VALIDATOR_VERSION = "lm-pdf-val/1.0"
VALID_PDF_MAGIC = b"%PDF-"
RENDER_SCALE = 0.1
MIN_TEXT_CHARS = 20
BLANK_NONWHITE_RATIO = 0.001
SUSPICIOUS_TEXT_LIMIT = 4000

ANOMALY_PATTERNS = (
    ("HTTP_403", re.compile(r"\b403\s+forbidden\b", re.I)),
    ("HTTP_404", re.compile(r"\b404\s+not\s+found\b", re.I)),
    ("ACCESS_DENIED", re.compile(r"access\s+denied", re.I)),
    ("SIGN_IN_REQUIRED", re.compile(r"sign\s+in\s+to\s+access", re.I)),
    ("PURCHASE_PDF", re.compile(r"purchase\s+(this\s+)?pdf", re.I)),
    ("INSTITUTIONAL_ACCESS", re.compile(r"institutional\s+access", re.I)),
    ("CAPTCHA", re.compile(r"\bcaptcha\b", re.I)),
    ("PAYWALL", re.compile(r"\bsubscribe\s+to\s+(read|access)\b", re.I)),
)


class ValidationBackendUnavailable(RuntimeError):
    """Raised when the PDF backend is not installed; message carries the fix."""

    def __init__(self, detail: str = "") -> None:
        hint = ('PDF validation needs PyMuPDF: pip install "literature-manager[pdf]" '
                "or pip install \"PyMuPDF>=1.24\"")
        super().__init__(hint + (": " + detail if detail else ""))
        self.code = "E_VALIDATION_BACKEND"


@dataclass
class TechResult:
    status: str
    page_count: int = 0
    has_text_layer: bool = False
    is_image_scan: bool = False
    anomalies: list = field(default_factory=list)
    metadata: dict = field(default_factory=dict)
    text_sample: str = ""
    sha256: str = ""
    validator_version: str = VALIDATOR_VERSION
    backend: str = ""
    detail: str = ""

    def as_dict(self) -> dict:
        return {
            "status": self.status, "page_count": self.page_count,
            "has_text_layer": self.has_text_layer, "is_image_scan": self.is_image_scan,
            "anomalies": list(self.anomalies), "metadata": dict(self.metadata),
            "text_chars": len(self.text_sample), "sha256": self.sha256,
            "validator_version": self.validator_version, "backend": self.backend,
            "detail": self.detail,
        }


class PdfBackend(Protocol):
    name: str

    def open(self, path: str): ...
    def needs_password(self, doc) -> bool: ...
    def authenticate(self, doc, password: str) -> bool: ...
    def page_count(self, doc) -> int: ...
    def render(self, doc, index: int, scale: float): ...
    def page_text(self, doc, index: int) -> str: ...
    def has_images(self, doc, index: int) -> bool: ...
    def metadata(self, doc) -> dict: ...
    def close(self, doc) -> None: ...


class PyMuPdfBackend:
    """Lazy PyMuPDF backend; the core package stays dependency-free."""

    name = "pymupdf"

    def __init__(self) -> None:
        self.render_calls = 0
        self._module = None

    def module(self):
        if self._module is not None:
            return self._module
        try:
            import pymupdf  # type: ignore
        except ImportError:
            try:
                import fitz as pymupdf  # type: ignore
            except ImportError as exc:
                raise ValidationBackendUnavailable(str(exc)) from exc
        self._module = pymupdf
        return pymupdf

    def open(self, path: str):
        return self.module().open(path, filetype="pdf")

    def needs_password(self, doc) -> bool:
        return bool(doc.needs_pass)

    def authenticate(self, doc, password: str) -> bool:
        try:
            return bool(doc.authenticate(password))
        except Exception:  # noqa: BLE001 - an unusable document is a failure
            return False

    def page_count(self, doc) -> int:
        return int(doc.page_count)

    def render(self, doc, index: int, scale: float):
        self.render_calls += 1
        matrix = self.module().Matrix(scale, scale)
        page = doc.load_page(index)
        return page.get_pixmap(matrix=matrix, alpha=False)

    def page_text(self, doc, index: int) -> str:
        try:
            return doc.load_page(index).get_text("text") or ""
        except Exception:  # noqa: BLE001
            return ""

    def has_images(self, doc, index: int) -> bool:
        try:
            return bool(doc.load_page(index).get_images(full=True))
        except Exception:  # noqa: BLE001
            return False

    def metadata(self, doc) -> dict:
        try:
            return dict(doc.metadata or {})
        except Exception:  # noqa: BLE001
            return {}

    def close(self, doc) -> None:
        try:
            doc.close()
        except Exception:  # noqa: BLE001
            pass


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _pixmap_has_ink(pixmap) -> bool:
    samples = getattr(pixmap, "samples", b"") or b""
    if not samples:
        return False
    step = max(1, len(samples) // 4096)
    non_white = 0
    checked = 0
    for value in samples[::step]:
        checked += 1
        if value < 250:
            non_white += 1
    return checked > 0 and (non_white / checked) > BLANK_NONWHITE_RATIO


def _sample_indices(page_count: int) -> list:
    if page_count <= 6:
        return list(range(page_count))
    return [0, 1, 2, page_count - 2, page_count - 1]


def validate_pdf_technical(pdf_path, *, backend=None, scale: float = RENDER_SCALE) -> TechResult:
    backend = backend or PyMuPdfBackend()
    path = Path(pdf_path)
    if not path.is_file():
        return TechResult("INVALID_PDF", detail="file missing", backend=backend.name)
    if path.stat().st_size == 0:
        return TechResult("INVALID_PDF", detail="empty file", backend=backend.name)

    with open(path, "rb") as stream:
        head = stream.read(1024)
    if VALID_PDF_MAGIC not in head:
        return TechResult("INVALID_PDF", detail="missing %PDF- header", backend=backend.name)

    digest = sha256_of(path)
    doc = None
    try:
        try:
            doc = backend.open(str(path))
        except Exception as exc:  # noqa: BLE001 - a broken stream lands here
            return TechResult("INVALID_PDF", sha256=digest, detail=type(exc).__name__,
                              backend=backend.name)

        if backend.needs_password(doc) and not backend.authenticate(doc, ""):
            return TechResult("ENCRYPTED", sha256=digest, detail="password required",
                              backend=backend.name)

        pages = backend.page_count(doc)
        if pages <= 0:
            return TechResult("INVALID_PDF", sha256=digest, page_count=pages,
                              detail="zero pages", backend=backend.name)

        blank_pages = 0
        rendered = 0
        for index in range(pages):
            try:
                pixmap = backend.render(doc, index, scale)
            except Exception as exc:  # noqa: BLE001 - any page failure rejects the file
                return TechResult("INVALID_PDF", sha256=digest, page_count=pages,
                                  detail="page %d: %s" % (index, type(exc).__name__),
                                  backend=backend.name)
            width = getattr(pixmap, "width", 0)
            height = getattr(pixmap, "height", 0)
            if not width or not height:
                return TechResult("INVALID_PDF", sha256=digest, page_count=pages,
                                  detail="page %d rendered empty" % index, backend=backend.name)
            rendered += 1
            if not _pixmap_has_ink(pixmap):
                blank_pages += 1
            del pixmap

        texts = {index: backend.page_text(doc, index) for index in range(pages)}
        images = {index: backend.has_images(doc, index) for index in range(pages)}
        meta = backend.metadata(doc)

        combined = "\n".join(texts.values()).strip()
        has_text = len(combined) >= MIN_TEXT_CHARS
        is_image_scan = (not has_text) and any(images.values())

        anomalies = []
        lowered = combined.lower()
        for code, pattern in ANOMALY_PATTERNS:
            if pattern.search(lowered):
                anomalies.append(code)

        suspicious = False
        if not has_text and not is_image_scan:
            if blank_pages >= pages:
                suspicious = True
                anomalies.append("BLANK_PAGES")
        if anomalies:
            if not has_text or len(combined) <= SUSPICIOUS_TEXT_LIMIT:
                suspicious = True

        status = "SUSPICIOUS_CONTENT" if suspicious else "OK"
        # 采样只取"可读正文区"：第 0 页（必要时含其底栏）+ 第 1 页前部。
        # 绝不能拼接末页（pages - 1），因为末页几乎总是参考文献区，
        # 其中的被引 DOI 会被下游 identity 判定为"本文 DOI"从而误杀成 CONFLICT。
        # 但高密度双栏首页（Nature 单页 5600+ 字符）会把
        # `Vol 437|15 September 2005|doi:10.1038/nature03959` 这种**底栏**挤到
        # 3500 字符之后——只看头部等于把 DOI 与出版年一起丢掉，因此长首页必须
        # 额外保留尾部 500–590 字符（仍严格只碰第 0 页、第 1 页）。
        first = texts.get(0, "")
        second = texts.get(1, "") if pages > 1 else ""
        if len(first) <= 3500:
            sample_parts = [first]
            if second:
                sample_parts.append(second[:1500])
        elif pages > 1:
            sample_parts = [first[:3500], first[-500:], second[:990]]
        else:
            sample_parts = [first[:2900], first[-590:]]
        return TechResult(
            status=status, page_count=pages, has_text_layer=has_text,
            is_image_scan=is_image_scan, anomalies=sorted(set(anomalies)),
            metadata={k: v for k, v in meta.items() if v},
            text_sample="\n".join(sample_parts).strip()[:5000],
            sha256=digest, backend=backend.name, detail="rendered %d pages" % rendered,
        )
    finally:
        if doc is not None:
            backend.close(doc)
