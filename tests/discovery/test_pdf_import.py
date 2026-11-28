#!/usr/bin/env python3
"""PDF 导入（PDFIMPORT-01）的单元测试。

只覆盖后端契约本身：切分、状态机、tier/searchable 不变量、降级、只读、会话装载。
不联网、不调 GROBID（用 `use_grobid=False` 或死端口），fixture 在临时目录现场生成。

运行：python -m unittest tests.test_pdf_import -v
"""
import hashlib
import pathlib
import shutil
import tempfile
import unittest

from litman.discovery import DOFE_v6 as core
from litman.discovery import doi_session
from litman.discovery import doi_pdf_source as src

ENTRIES = [
    'Abbott JR, Bell K. Alpha assembly of chromatin domains in dividing cells. J Test Biol 2019; 12(3): 101-110.',
    'Bianchi M. Beta signalling in the root meristem of Arabidopsis plants. Plant Test 2018; 5: 21-29.',
    'Chen W, Diaz R. Gamma phase separation of nuclear proteins in vitro. Cell Test 2020; 33(2): 45-58.',
    'Dubois P. Delta folding kinetics of small globular proteins. J Mol Test 2017; 9: 301-312.',
    'Evans T, Frank H. Epsilon transport across lipid membranes. Biophys Test 2021; 44(1): 7-19.',
    'Fischer L. Zeta potential measurements of colloidal suspensions. Colloid Test 2016; 2: 88-96.',
    'Gupta S, Haas D. Eta pathway reconstruction in engineered strains. Metab Test 2015; 11(4): 233-241.',
    'Hansen B. Theta rhythm analysis during slow wave sleep. Neuro Test 2014; 7: 55-63.',
    'Ivanov K. Iota receptor binding assays for cardiac tissue. Biochem Test 2013; 3: 145-152.',
    'Jensen O, Kraus M. Kappa chain assembly in plasma cells. Immunol Test 2012; 8(2): 67-75.',
    'Kimura A. Lambda phage integration into host chromosomes. Virol Test 2011; 6: 199-207.',
    'Lopez G, Meyer N. Mu element mobility under heat stress. Genet Test 2010; 4(1): 12-20.',
]
CHAPTER = ('Smith J. Ribosome assembly in bacteria. In: Molecular Machines. '
           'Oxford: IRL Press; 1990. pp. 113-151.')


def _wrap(text, width):
    lines, cur = [], ''
    for word in text.split():
        if len(cur) + len(word) + 1 > width and cur:
            lines.append(cur)
            cur = word
        else:
            cur = f'{cur} {word}'.strip()
    if cur:
        lines.append(cur)
    return lines


def _build(path, entries, *, two_column, heading='References'):
    import pymupdf
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    y = 60.0
    if heading:
        page.insert_text((40, y), heading, fontsize=11, fontname='helv')
        y += 26
    if not two_column:
        for item in entries:
            for i, line in enumerate(_wrap(item, 90)):
                page.insert_text((40 if i == 0 else 48, y), line, fontsize=9, fontname='helv')
                y += 12
            y += 4
    else:
        half = (len(entries) + 1) // 2
        for items, x_first, x_next in ((entries[:half], 40, 48), (entries[half:], 310, 318)):
            cy = y
            for item in items:
                for i, line in enumerate(_wrap(item, 56)):
                    page.insert_text((x_first if i == 0 else x_next, cy), line,
                                     fontsize=9, fontname='helv')
                    cy += 12
                cy += 5
    doc.save(str(path))
    doc.close()


class PdfImportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            import pymupdf  # noqa: F401
        except ModuleNotFoundError:
            raise unittest.SkipTest('缺少 pymupdf，跳过 PDF 导入测试')
        cls.tmp = pathlib.Path(tempfile.mkdtemp(prefix='pdfimport_test_'))
        cls.two_col = cls.tmp / 'two_column.pdf'
        cls.mixed = cls.tmp / 'mixed.pdf'
        cls.no_text = cls.tmp / 'no_text.pdf'
        _build(cls.two_col, ENTRIES, two_column=True)
        _build(cls.mixed, [CHAPTER] + ENTRIES, two_column=False)
        import pymupdf
        doc = pymupdf.open()
        for _ in range(2):
            page = doc.new_page(width=595, height=842)
            page.draw_rect(pymupdf.Rect(60, 60, 520, 760), fill=(0.85, 0.85, 0.85))
        doc.save(str(cls.no_text))
        doc.close()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    # --- 状态机 ---------------------------------------------------------- #
    def test_two_column_entries_and_order(self):
        imp = src.load_pdf(self.two_col, use_grobid=False)
        self.assertEqual(imp.status, 'ok')
        self.assertTrue(imp.degraded)                       # use_grobid=False 视为降级
        self.assertEqual(len(imp.entries), len(ENTRIES))
        self.assertEqual([e.ref.number for e in imp.entries],
                         [str(i) for i in range(1, len(ENTRIES) + 1)])
        firsts = [e.raw.split()[0] for e in imp.entries]
        self.assertEqual(firsts, [e.split()[0] for e in ENTRIES])

    def test_no_text_pdf_is_reported_not_raised(self):
        imp = src.load_pdf(self.no_text, use_grobid=False)
        self.assertEqual(imp.status, 'no_text')
        self.assertEqual(imp.entries, [])
        self.assertTrue(imp.message.strip())

    def test_missing_file_reports_error(self):
        imp = src.load_pdf(self.tmp / 'nope.pdf', use_grobid=False)
        self.assertEqual(imp.status, 'error')
        self.assertEqual(imp.entries, [])
        self.assertIn('找不到文件', imp.message)

    def test_missing_pymupdf_is_error_not_crash(self):
        # 迁入包后，被阻断的是 `litman.discovery.*` 下的同名模块；顶层裸名已不存在。
        # 只清 sys.modules 不够：`from . import pdf_text` 会先命中包对象上的同名属性，
        # 拿回那个已经 import 过 pymupdf 的旧模块，所以属性也要一并摘掉。
        import sys
        import litman.discovery as pkg
        blocked = ('pdf_text', 'pdf_refs', 'pdf_grobid', 'pdf_title')
        full = tuple('litman.discovery.' + n for n in blocked)
        saved = {name: sys.modules.get(name) for name in ('pymupdf',) + full}
        saved_attrs = {n: getattr(pkg, n, None) for n in blocked}
        try:
            sys.modules['pymupdf'] = None                   # 阻断导入
            for name, name_full in zip(blocked, full):
                sys.modules.pop(name_full, None)
                if hasattr(pkg, name):
                    delattr(pkg, name)
            imp = src.load_pdf(self.two_col, use_grobid=False)
            self.assertEqual(imp.status, 'error')
            self.assertIn('pymupdf', imp.message)
            self.assertEqual(src.inspect_pdf(self.two_col),
                             {'pages': 0, 'has_text': False, 'chars': 0})
        finally:
            for name, mod in saved.items():
                if mod is None:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = mod
            for name, mod in saved_attrs.items():
                if mod is not None:
                    setattr(pkg, name, mod)

    def test_grobid_dead_port_falls_back(self):
        imp = src.load_pdf(self.two_col, use_grobid=True, base='http://127.0.0.1:1')
        self.assertEqual(imp.status, 'ok')
        self.assertTrue(imp.degraded)
        self.assertEqual(len(imp.entries), len(ENTRIES))
        self.assertTrue(all(e.raw.strip() for e in imp.entries))

    # --- 不变量 ---------------------------------------------------------- #
    def test_tier_and_searchable_invariants(self):
        imp = src.load_pdf(self.two_col, use_grobid=False)
        for entry in imp.entries:
            want = bool(entry.ref.title) and entry.title_source in ('grobid', 'grobid-weak')
            self.assertEqual(entry.searchable, want, entry.raw[:40])
            if entry.title_source == 'dofe':
                self.assertIn(entry.tier, ('B', 'C'))
            if entry.tier == 'A':
                self.assertGreaterEqual(len(entry.raw), 20)

    def test_tier_counts_matches_entries(self):
        imp = src.load_pdf(self.two_col, use_grobid=False)
        counts = src.tier_counts(imp)
        self.assertEqual(sum(counts.values()), len(imp.entries))
        for tier in ('A', 'B', 'C'):
            self.assertEqual(counts[tier], sum(1 for e in imp.entries if e.tier == tier))

    def test_kind_classification(self):
        imp = src.load_pdf(self.mixed, use_grobid=False)
        self.assertEqual(imp.status, 'ok')
        self.assertEqual(imp.entries[0].ref.kind, 'chapter')
        self.assertEqual(imp.entries[1].ref.kind, 'article')

    # --- 会话契约 -------------------------------------------------------- #
    def test_references_can_be_loaded_into_session(self):
        imp = src.load_pdf(self.two_col, use_grobid=False)
        refs = src.references_of(imp)
        self.assertTrue(all(isinstance(r, core.Reference) for r in refs))
        session = doi_session.Session()
        session.replace(refs)
        self.assertEqual(len(session.entries), len(refs))
        self.assertEqual([e.ref.number for e in session.entries], [r.number for r in refs])
        self.assertEqual([e.ref.title for e in session.entries], [r.title for r in refs])

    def test_only_searchable_filters(self):
        imp = src.load_pdf(self.two_col, use_grobid=False)
        only = src.references_of(imp, only_searchable=True)
        self.assertEqual(len(only), sum(1 for e in imp.entries if e.searchable))
        self.assertTrue(all(r.title for r in only))

    def test_append_keeps_existing_entries(self):
        imp = src.load_pdf(self.two_col, use_grobid=False)
        session = doi_session.Session()
        session.append(src.references_of(imp)[:3])
        session.append(src.references_of(imp)[3:5])
        self.assertEqual(len(session.entries), 5)

    # --- 只读 ------------------------------------------------------------ #
    def test_pdf_is_not_modified(self):
        before = hashlib.sha256(self.two_col.read_bytes()).hexdigest()
        mtime = self.two_col.stat().st_mtime_ns
        snap = {p.name for p in self.tmp.iterdir()}
        src.load_pdf(self.two_col, use_grobid=False)
        self.assertEqual(hashlib.sha256(self.two_col.read_bytes()).hexdigest(), before)
        self.assertEqual(self.two_col.stat().st_mtime_ns, mtime)
        self.assertEqual({p.name for p in self.tmp.iterdir()}, snap)

    # --- 预检 ------------------------------------------------------------ #
    def test_inspect_pdf_reports_pages_and_text(self):
        info = src.inspect_pdf(self.two_col)
        self.assertGreaterEqual(info['pages'], 1)
        self.assertTrue(info['has_text'])
        self.assertGreater(info['chars'], 100)
        blank = src.inspect_pdf(self.no_text)
        self.assertFalse(blank['has_text'])
        self.assertEqual(blank['chars'], 0)


if __name__ == '__main__':
    unittest.main(verbosity=2)
