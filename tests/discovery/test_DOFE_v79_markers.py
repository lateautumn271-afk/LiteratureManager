"""v7.9：双栏 PDF 的 [n] 标记排在条目中间，导致整批解析失败。

真实事故：25 条参考文献全部"标题为空、类型=网页"，其中一条标题是 `42(3): 323-8`。
原因不是引文难，是编号标记被排到了条目第二行（上一行是标题前半句），
按编号切就把每条切成两半：前半段没有标题，后半段以句子中段开头。
"""
from __future__ import annotations

import pathlib
import sys
import unittest


from litman.discovery import DOFE_v6 as core
from litman.discovery.doi_service import Settings, parse_preview

CORPUS = '''Schober P, Boer C, Schwarte LA. Correlation coefficients:
[1]
appropriate use and interpretation. Anesth Analg 2018; 126(5):
1763-8.
http://dx.doi.org/10.1213/ANE.0000000000002864
PMID:
29481436
Newson R. Parameters behind “nonparametric” statistics:
[2]
Kendall’s tau, Somers’ D and median differences. Stata J 2002;
2(1): 45-64.
http://dx.doi.org/10.1177/1536867X0200200103
Almehrizi RS. Coefficient lambda for interrater agreement among
[3]
multiple raters: Correction for category prevalence. Educ Psychol
Meas 2025; 86(2): 00131644251380540.
Bergsma W. A bias-correction for Cramér’s and Tschuprow’s.
[4]
Korean Stat Soc 2013; 42(3): 323-8.
http://dx.doi.org/10.1016/j.jkss.2012.10.002
'''

NORMAL = '''[1] Schober P, Boer C, Schwarte LA. Correlation coefficients: appropriate use and
interpretation. Anesth Analg 2018; 126(5): 1763-8.
[2] Newson R. Parameters behind nonparametric statistics. Stata J 2002; 2(1): 45-64.
[3] Bergsma W. A bias-correction for Cramer's and Tschuprow's. J Korean Stat Soc 2013;
42(3): 323-8.
'''


class MidEntryMarkerTests(unittest.TestCase):
    def setUp(self):
        self.refs, self.warns, self.style = parse_preview(CORPUS, Settings())

    def test_titles_are_recovered(self):
        filled = [r for r in self.refs if r.title]
        self.assertGreaterEqual(len(filled), 4, [(r.number, r.title) for r in self.refs])
        for ref in filled:
            self.assertGreater(len(ref.title), 20, ref.title)

    def test_no_entry_is_just_a_page_range(self):
        for ref in self.refs:
            self.assertNotRegex(ref.title or '', r'^\d+\(\d*\)\s*:\s*\d', ref.title)

    def test_authors_are_attached_to_their_own_entry(self):
        schober = next((r for r in self.refs if 'Schober' in (r.author or '')), None)
        self.assertIsNotNone(schober)
        self.assertIn('Correlation coefficients', schober.title)
        self.assertEqual(schober.year, 2018)

    def test_warning_explains_what_happened(self):
        self.assertTrue(any('编号标记排在条目中间' in w for w in self.warns), self.warns)

    def test_kind_is_no_longer_web_only(self):
        kinds = {core.infer_reference_kind(r.raw) for r in self.refs}
        self.assertTrue(kinds - {'web'}, kinds)


class NormalNumberedListTests(unittest.TestCase):
    """标记在条目开头的正常列表不能被误删。"""

    def test_markers_are_kept(self):
        refs, warns, style = parse_preview(NORMAL, Settings())
        self.assertEqual(len(refs), 3)
        self.assertEqual(style, 'numbered')
        self.assertFalse(any('编号标记排在条目中间' in w for w in warns), warns)
        self.assertTrue(refs[0].title.startswith('Correlation coefficients'))

    def test_single_missing_period_does_not_trigger(self):
        text = NORMAL.replace('45-64.', '45-64')
        refs, warns, _ = parse_preview(text, Settings())
        self.assertEqual(len(refs), 3)
        self.assertFalse(any('编号标记排在条目中间' in w for w in warns), warns)


class MarkerHeuristicUnitTests(unittest.TestCase):
    def test_drops_only_when_majority_are_misplaced(self):
        lines = ['entry one ends here.', '[1]', 'second entry start', '[2]']
        out, dropped = core._drop_mid_entry_markers(lines)
        self.assertEqual(dropped, 1)      # 只有 [2] 前面缺句末标点
        # 1/2 达标（过半不算），不动
        lines2 = ['entry one ends here.', '[1]', 'second entry start', '[2]', 'third', '[3]']
        _, dropped2 = core._drop_mid_entry_markers(lines2)
        self.assertEqual(dropped2, 2)


if __name__ == '__main__':
    unittest.main(verbosity=2)
