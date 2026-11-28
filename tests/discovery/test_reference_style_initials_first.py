#!/usr/bin/env python3
"""「名在前」体例（A. Bykhovskaya and V. Gorin. Title. Journal, 50(3): 1–2, 2022.）的回归。

背景：数学/统计/经济学刊物的参考文献以缩写打头，APA / Vancouver / NAME_YEAR / NLM
四条既有分支全部不命中。实测 Bykhovskaya 2024（CCA review）整篇 67 条只切出 2 条、
题名全空；修复后 61 条、52 条有题名。

运行：python -m unittest tests.test_reference_style_initials_first -v
"""
import unittest

from litman.discovery import DOFE_v6 as core

JOURNAL_STYLE = [
    'A. Bykhovskaya and V. Gorin. Cointegration in large VARs. '
    'Annals of Statistics, 50(3): 1593–1617, 2022.',
    'I. Choi, R. Lin, and Y. Shin. Canonical correlation-based model selection for '
    'high-dimensional factor models. Journal of Econometrics, 2021.',
    'J. D. Hamilton. Time series analysis. Princeton university press, 1994.',
]
# PDF 常把标题折到下一行，作者块独占一行
WRAPPED = (
    'A. Bykhovskaya and V. Gorin.\n'
    'High-dimensional canonical correlation analysis.\n'
    'preprint arXiv:2306.16393, 2023.\n'
    'A. Bykhovskaya and V. Gorin.\n'
    'Asymptotics of cointegration tests.\n'
    'Review of Economics and Statistics, 48(3), 2024.\n'
)
# 章节里的编辑者续行不能当成新条目
APA_CHAPTER = (
    'Alim, H. S. (2007). “The Whig Party don’t exist in my hood”: Knowledge and reality. '
    'In\nH. S. Alim & J. Baugh (Eds.), Talkin Black talk: Language and social change '
    '(pp. 15–29). New York: Teachers College Press.\n'
    'Alim, H. S., Ibrahim, A., & Pennycook, A. (Eds.). (2009). Global linguistic flows. '
    'London: Routledge.\n'
)


class InitialsFirstStyle(unittest.TestCase):
    def test_splits_and_fills_fields(self):
        refs = core.parse_references('\n'.join(JOURNAL_STYLE))
        self.assertEqual(len(refs), 3)
        first = refs[0]
        self.assertEqual(first.title, 'Cointegration in large VARs')
        self.assertEqual(first.author, 'A. Bykhovskaya and V. Gorin')
        self.assertEqual(first.journal, 'Annals of Statistics')
        self.assertEqual(first.volume, '50')
        self.assertEqual(first.pages, '1593–1617')
        self.assertEqual(first.year, 2022)
        self.assertTrue(all(r.title for r in refs), [(r.author, r.title) for r in refs])

    def test_wrapped_author_block_counts_as_boundary(self):
        refs = core.parse_references(WRAPPED)
        self.assertEqual(len(refs), 2, [(r.author, r.title) for r in refs])
        self.assertEqual(refs[0].title, 'High-dimensional canonical correlation analysis')
        self.assertIn('arXiv:2306.16393', refs[0].journal)
        self.assertEqual(refs[0].year, 2023)
        self.assertEqual(refs[1].volume, '48')
        self.assertEqual(refs[1].year, 2024)

    def test_book_publisher_tail(self):
        refs = core.parse_references(JOURNAL_STYLE[2], style='auto')
        self.assertEqual(len(refs), 1)
        self.assertEqual(refs[0].title, 'Time series analysis')
        self.assertEqual(refs[0].year, 1994)

    def test_editor_continuation_is_not_a_new_entry(self):
        refs = core.parse_references(APA_CHAPTER)
        self.assertEqual(len(refs), 2, [(r.author, r.title) for r in refs])
        self.assertIn('Whig Party', refs[0].title)


if __name__ == '__main__':
    unittest.main(verbosity=2)
