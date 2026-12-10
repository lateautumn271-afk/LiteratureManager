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

VALIDATOR_VERSION = "lm-pdf-val/1.1"
VALID_PDF_MAGIC = b"%PDF-"
RENDER_SCALE = 0.1
MIN_TEXT_CHARS = 20
BLANK_NONWHITE_RATIO = 0.001
SUSPICIOUS_TEXT_LIMIT = 4000
#: ``text_sample`` 的总预算（字符）。旧行为就是 [:5000]，这里只是给它一个名字。
TEXT_SAMPLE_LIMIT = 5000
#: 前导页（扉页/版权页）扩展的下限与范围：少于 10 页的文档前两页就是全文，
#: 没有"第 3–6 页才是标题页"这回事。索引严格限制在 2..5，绝不碰正文后半段。
FRONT_MATTER_MIN_PAGES = 10
FRONT_MATTER_PAGE_SPAN = (2, 5)
FRONT_MATTER_MAX_BUDGET = 1400
FRONT_MATTER_PER_PAGE = 350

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

#: 出版商"书籍预览"水印。MIT Press 的预览 PDF 每页页脚都是
#: ``Downloaded from http://direct.mit.edu/books/monograph/5138/bookpreview-pdf/2249878``
#: ——78 页预览冒充全书，正文远超 4000 字符，所以它**不受**
#: :data:`SUSPICIOUS_TEXT_LIMIT` 约束：预览就是预览，一个字都不能归档。
#: 只匹配明确的 URL 路径特征，绝不去匹配正文里讨论 "book preview" 的普通论文。
BOOK_PREVIEW_PATTERNS = (
    re.compile(r"bookpreview-pdf", re.I),
    re.compile(r"/bookpreview/", re.I),
    re.compile(r"bookpreview\.(?:pdf|aspx)", re.I),
)
#: 三个特征合并成一条，正文只扫一遍；单测可以单独断言每一条。
BOOK_PREVIEW_MARKERS = re.compile(
    "|".join(pattern.pattern for pattern in BOOK_PREVIEW_PATTERNS), re.I)
#: 判断"前两页里有没有版权/标识信号"的特征：有就不用再去翻扉页。
_FRONT_MATTER_SIGNS = (
    re.compile(r"\bisbn[\s:-]", re.I),
    re.compile(r"©|\(c\)\s*\d{4}|copyright\s*(©|\(c\))?\s*\d{4}", re.I),
    re.compile(r"all\s+rights\s+reserved", re.I),
    re.compile(r"library\s+of\s+congress", re.I),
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


def _front_matter_sample(texts: dict, pages: int, first: str, second: str) -> str:
    """补采前导扉页（第 3–6 页）里的版权/年份信息。

    只对多页文档生效（:data:`FRONT_MATTER_MIN_PAGES`）：少页文档的前两页就是全文，
    不存在"版权页在第 4 页"这回事。且一旦前两页已有 ISBN / © / All rights reserved
    等信号就不再翻页——牛津手册这类书的前两页常是半标题页与丛书页，版权年与
    ISBN 落在第 4–6 页，只采前两页会把 `2014` 彻底丢掉，进而把正确 PDF 判成
    ``INSUFFICIENT_EVIDENCE``。

    索引严格限制在 :data:`FRONT_MATTER_PAGE_SPAN`（2..5），**绝不**碰正文后半段，
    更不会碰末页参考文献区（那里的被引 DOI 会被下游误判成本文 DOI）。
    """
    if pages < FRONT_MATTER_MIN_PAGES:
        return ""
    head = (first or "") + "\n" + (second or "")
    if any(pattern.search(head) for pattern in _FRONT_MATTER_SIGNS):
        return ""
    start, stop = FRONT_MATTER_PAGE_SPAN
    budget = FRONT_MATTER_MAX_BUDGET
    last = min(stop, pages - 2)          # 永远给末页留一位，绝不采末页
    parts = []
    for index in range(start, last + 1):
        if budget <= 0:
            break
        text = (texts.get(index) or "").strip()
        if not text:
            continue
        chunk = text[:min(FRONT_MATTER_PER_PAGE, budget)]
        parts.append(chunk)
        budget -= len(chunk)
    return "\n".join(parts)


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
        # 书籍预览水印单独判定，**不受**上面那条 `len(combined) <= SUSPICIOUS_TEXT_LIMIT`
        # 守卫约束：MIT Press 的 78 页预览每页页脚都带 bookpreview 路径，正文远超
        # 4000 字符，但它不是全文——预览就是预览，一个字都不能归档。判定只依赖
        # 明确的 URL 路径特征，因此正文里讨论 "book preview" 的普通论文不会误伤。
        if BOOK_PREVIEW_MARKERS.search(combined):
            suspicious = True
            anomalies.append("BOOK_PREVIEW")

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
        # 前导扉页补采：仍是"只往前、不碰末页"的同一条原则。补采文本优先保全，
        # 总预算不够时截的是前两页那段（扉页里的版权年才是这次补采要救的东西）。
        front_matter = _front_matter_sample(texts, pages, first, second)
        base = "\n".join(sample_parts).strip()
        if front_matter:
            room = TEXT_SAMPLE_LIMIT - len(front_matter) - 1
            base = base[:max(room, 0)]
        text_sample = "\n".join(part for part in (base, front_matter) if part)
        return TechResult(
            status=status, page_count=pages, has_text_layer=has_text,
            is_image_scan=is_image_scan, anomalies=sorted(set(anomalies)),
            metadata={k: v for k, v in meta.items() if v},
            text_sample=text_sample.strip()[:TEXT_SAMPLE_LIMIT],
            sha256=digest, backend=backend.name, detail="rendered %d pages" % rendered,
        )
    finally:
        if doc is not None:
            backend.close(doc)
