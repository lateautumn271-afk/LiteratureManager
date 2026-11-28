"""离线回归测试：解析格式全覆盖，不联网。

迁移到 v2.0 后，被测模块就是包内的 ``litman.discovery.DOFE_v6``，不再需要用
``spec_from_file_location`` 另起一个模块名——那条弯路原本只是为了避免把真正的
模块从 ``sys.modules`` 顶掉。两个 CLI 用例也从「另起子进程跑脚本」改成在进程内
调 ``command_line()``：包内模块不能被当成脚本执行（相对导入会失败），而在进程内
调用同样覆盖了参数解析、解析、导出这条链路。
"""
import contextlib
import csv
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from litman.discovery import DOFE_v6 as D

APA = '''References
Alim, H. S. (2007). “The Whig Party don’t exist in my hood”:
Knowledge, reality, and education in the Hip Hop Nation. In
H. S. Alim & J. Baugh (Eds.), Talkin Black talk: Language, educa-
tion, and social change (pp. 15–29). New York: Teachers College
Press.
Alim, H. S., Ibrahim, A., & Pennycook, A. (Eds.). (2009). Global lin-
guistic flows: Hip hop cultures, youth identities, and the politics of lan-
guage. London: Routledge.'''
NUMBERED = '''REFERENCES
[1]
60 minutes. 2016. 60 Minutes/Vanity Fair poll:
Artificial Intelligence.
[2]
Edith Ackermann. 2004. Constructing knowledge and
transforming the world. A learning zone of one’s
own: Sharing representations and flow in
collaborative learning environments 1: 15–37.
[3]
ACM. 2017. Statement on Algorithmic Transparency
and Accountability. Retrieved from
https://www.acm.org/binaries/content/assets/public-
policy/2017_usacm_statement_algorithms.pdf
[4]
Adam Agassi, Hadas Erel, Iddo Yehoshua Wald, and
Oren Zuckerman. 2019. Scratch Nodes ML: A
Playful System for Children to Create Gesture
Recognition Classifiers. In Extended Abstracts of the
2019 CHI Conference on Human Factors in
Computing Systems.'''


class ParseTests(unittest.TestCase):
    def count(self, sample, expected):
        refs = D.parse_references(sample)
        self.assertEqual(len(refs), expected, [(r.author, r.title) for r in refs])
        return refs

    def test_user_apa(self):
        refs = self.count(APA, 2)
        self.assertEqual([r.year for r in refs], [2007, 2009])
        self.assertEqual(refs[0].title, 'The Whig Party don’t exist in my hood: Knowledge, reality, and education in the Hip Hop Nation')
        self.assertEqual(refs[1].title, 'Global linguistic flows: Hip hop cultures, youth identities, and the politics of language')

    def test_user_numbered(self):
        refs = self.count(NUMBERED, 4)
        self.assertEqual([r.year for r in refs], [2016, 2004, 2017, 2019])
        self.assertEqual(refs[3].title, 'Scratch Nodes ML: A Playful System for Children to Create Gesture Recognition Classifiers')

    def test_apa_authors_spanning_lines(self):
        refs = self.count('Smith, J., Brown, K.,\n& Doe, A. (2018). Effects of X on Y. Science.\nZhao, S.,\nLee, H., & Doe, J. (2019). A second paper. Journal.', 2)
        self.assertEqual(refs[0].author, 'Smith, J., Brown, K., & Doe, A')
        self.assertEqual(refs[1].author, 'Zhao, S., Lee, H., & Doe, J')

    def test_apa_year_suffix(self):
        refs = self.count('Smith, A. (2018a). A first example. Journal.\nSmith, A. (2018b). A second example. Journal.', 2)
        self.assertEqual([r.title for r in refs], ['A first example', 'A second example'])

    def test_harvard_and_chicago(self):
        refs = self.count('Smith, J. 2010. The first paper. Journal A.\nDoe, K. 2011. The second paper. Journal B.', 2)
        self.assertEqual([r.title for r in refs], ['The first paper', 'The second paper'])
        refs = self.count('Smith, John. 2011. A history of food. Oxford.\nAnderson, Jane. 2012. History of books. London.', 2)
        self.assertEqual([r.title for r in refs], ['A history of food', 'History of books'])

    def test_mla(self):
        refs = self.count('Smith, Jane. “Something about education.” Journal of Language 12 (2015): 24–35.\nJones, William. “Other things on learning.” Review 9 (2020): 4–20.', 2)
        self.assertEqual([r.title for r in refs], ['Something about education', 'Other things on learning'])
        self.assertEqual([r.year for r in refs], [2015, 2020])

    def test_vancouver(self):
        refs = self.count('Smith AB, Jones CD. The effects of some medication. Journal. 2018;12(3):55-60.\nDoe M, Brown T. Another finding on medicine. Journal. 2019;3(4):23-44.', 2)
        self.assertEqual([r.title for r in refs], ['The effects of some medication', 'Another finding on medicine'])
        self.assertEqual(D.first_surname(refs[0].author), 'smith')

    def test_numbered_variants(self):
        for labels in [('1.', '2.'), ('1)', '2)'), ('(1)', '(2)'), ('[1]', '[2]')]:
            with self.subTest(labels=labels):
                refs = self.count(f'{labels[0]} Smith J. First example. Journal. 2018;2:1.\n{labels[1]} Doe T. Another example. Journal. 2019;2:2.', 2)
                self.assertEqual([r.number for r in refs], ['1', '2'])

    def test_paragraph_override(self):
        txt = 'One oddly formatted source without a year.\nIn Library.\n\nAnother odd citation.\nFrom a webpage.'
        entries, warning, mode = D.split_reference_entries(txt, 'paragraph')
        self.assertEqual(len(entries), 2)
        self.assertEqual(mode, 'paragraph')

    def test_line_override(self):
        txt = 'One citation.\nAnother citation.\nThird citation.'
        self.assertEqual(len(D.parse_references(txt, 'line')), 3)

    def test_doi_only_and_standardization(self):
        txt = '10.1145/2157136.2157152\n10.1109/BLOCKS.2017.8120416\nhttps://doi.org/10.1145/3287560.3287566'
        refs = self.count(txt, 3)
        self.assertTrue(all(not r.title and not r.author for r in refs))
        self.assertEqual(refs[1].embedded_dois, ['10.1109/blocks.2017.8120416'])

    def test_doi_in_citation(self):
        r = self.count('Smith, J. (2019). A paper on science. Science. https://doi.org/10.1145/3287560.3287566', 1)[0]
        self.assertEqual(r.title, 'A paper on science')
        self.assertEqual(r.embedded_dois, ['10.1145/3287560.3287566'])

    def test_author_surname(self):
        self.assertEqual(D.first_surname('Smith, J. S., & White, P.'), 'smith')
        self.assertEqual(D.first_surname('Jane Smith'), 'smith')
        self.assertEqual(D.first_surname('Smith AB, Brown CD'), 'smith')

    def test_confirmation_logic(self):
        r = self.count('Smith, J. (2018). A comprehensive overview of genetic research. Journal.', 1)[0]
        candidate = {'doi': '10.1234/foo', 'title': r.title, 'authors': ['John Smith'], 'year': 2018, 'source': 'Crossref', 'kind': 'journal-article'}
        self.assertTrue(D.assess(r, candidate)['confirmed'])
        candidate['authors'] = ['John Jones']
        self.assertFalse(D.assess(r, candidate)['confirmed'])

    def test_cli_parse_export_offline(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td, 'refs.txt'); src.write_text(APA, encoding='utf-8')
            pre = Path(td, 'check')
            out = io.StringIO()
            with patch.object(sys, 'argv',
                              ['litman.discovery.DOFE_v6', str(src), '--parse-only',
                               '--out-prefix', str(pre)]):
                with contextlib.redirect_stdout(out):
                    D.command_line()
            self.assertIn('识别到 2 条参考文献', out.getvalue())
            path = Path(td, 'check_parsed.csv')
            with path.open(encoding='utf-8-sig', newline='') as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[1]['year'], '2009')

    def test_cli_extract_offline(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td, 'refs.txt')
            src.write_text('https://doi.org/10.1145/2157136.2157152\nOther 10.1145/3287560.3287566', encoding='utf-8')
            out = io.StringIO()
            with patch.object(sys, 'argv',
                              ['litman.discovery.DOFE_v6', str(src), '--extract']):
                with contextlib.redirect_stdout(out):
                    D.command_line()
            printed = out.getvalue()
            self.assertIn('10.1145/2157136.2157152', printed)
            self.assertIn('10.1145/3287560.3287566', printed)


if __name__ == '__main__':
    unittest.main(verbosity=2)
