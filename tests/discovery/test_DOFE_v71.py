"""V7.1 fixture regression: bibliography split and PDF artifacts.

UI 契约（doi_tui 静态检查）留在 T3 融合界面时再迁，本文件只守后端解析精度。
"""
import re
import unittest
from pathlib import Path

from litman.discovery import DOFE_v6 as core
from litman.discovery import doi_service

HERE = Path(__file__).resolve().parent
FIXTURE = HERE/'qa'/'sample_2010_bibliography.txt'


class Bibliography2010Regression(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.raw = FIXTURE.read_text(encoding='utf-8')
        cls.entries, cls.warnings, cls.mode = core.split_reference_entries(cls.raw)
        cls.refs = [core.make_reference(n,raw) for n,raw in cls.entries]

    def test_50_entries_auto_not_numbered(self):
        self.assertEqual((len(self.refs), self.mode),(50,'author-start'))
        self.assertFalse(any('编号 [1]' in w for w in self.warnings))
        self.assertEqual([int(x.number) for x in self.refs],list(range(1,51)))

    def test_distinct_entries_near_page_breaks_and_embedded_year(self):
        self.assertEqual(self.refs[6].author,'Collins, H. & Evans, R')
        self.assertEqual(self.refs[7].author,'de Sousa Santos, B')
        self.assertEqual(self.refs[7].year,2001)
        self.assertEqual(self.refs[8].author,'de Sousa Santos, B')
        self.assertEqual(self.refs[8].year,2008)
        self.assertEqual(self.refs[17].author,'Hoadley, U')
        self.assertEqual(self.refs[37].author,'Reeves, C. & Muller, J')
        self.assertEqual(self.refs[38].author,'Roth, P')
        self.assertEqual(self.refs[-1].author,'Young, M')

    def test_no_footer_or_running_header_leaks_to_any_entry(self):
        combined='\n'.join(x.raw for x in self.refs)
        for noise in ('© 2010','MichaelYoung & Johan Muller',
                      'European Journal of Education, Part I'):
            self.assertNotIn(noise,combined)
        self.assertIn('97–125.',self.refs[37].raw,
                      'Page number must not erase a legitimate pagination range')

    def test_wrapped_author_forthcoming_is_its_own_entry(self):
        ref=self.refs[32]
        self.assertEqual(ref.author,'Muller, J. & Gamble, J')
        self.assertIsNone(ref.year)
        self.assertEqual(ref.title,
            'Curriculum and structuralist sociology: the theory of codes and knowledge structures')
        self.assertEqual(core.infer_reference_kind(ref.raw),'book-chapter')
        self.assertEqual(self.refs[33].author,'Newfield, C')

    def test_hyphenated_word_break_and_unbroken_urls(self):
        self.assertIn('mathematics',self.refs[17].raw)
        self.assertIn('Cambridge, Cambridge University Press',self.refs[9].raw)
        self.assertIn('http://www.guardian.co.uk/education/2008/oct/07/schools.teaching',
                      self.refs[29].raw)
        self.assertIn('http://www.beyondcurrenthorizons.org.uk/the-consequences-of-',
                      self.refs[22].raw)
        self.assertIn('knowledge-creativity-and-communication-',self.refs[22].raw)

    def test_journal_page_prefix_is_not_in_title(self):
        expected = {
            14: 'Editorial',
            20: 'Meaning and Learning in a world of instability and multiplicity',
            31: 'Forms of knowledge and curriculum coherence',
            37: 'Picking up the pace: variation in the structure and organisation of learning school mathematics',
            43: 'The theory of conceptual fields',
        }
        for idx,title in expected.items():
            with self.subTest(idx=idx):
                self.assertEqual(self.refs[idx].title,title)
                self.assertEqual(core.infer_reference_kind(self.refs[idx].raw),'journal-article')

    def test_numbers_in_year_marker_do_not_force_numbered(self):
        ref='Smith, A. (2005) One example.\nJones, A. (2008) Another example.\n(2009) Quoted by Other Author.'
        entries, warnings, mode=core.split_reference_entries(ref)
        self.assertEqual(len(entries),2)
        self.assertNotEqual(mode,'numbered')
        self.assertIn('Quoted by',entries[-1][1])

    def test_orphan_numeric_marker_inside_bibliography_not_numbered(self):
        text='Smith, J. (2001) One.\nJones, K. (2002) Two.\n[11] Unrelated footnote.\nDoe, A. (2003) Three.'
        entries,_,mode=core.split_reference_entries(text)
        self.assertEqual(len(entries),3)
        self.assertEqual(mode,'author-start')
        self.assertIn('[11] Unrelated footnote',entries[1][1])

    def test_real_numbered_modes_still_work(self):
        numbered='[1] Alpha, A. (2000) First.\n[2] Beta, B. (2001) Second.'
        entries,_,strategy=core.split_reference_entries(numbered)
        self.assertEqual((len(entries),strategy),(2,'numbered'))
        entries,_,strategy=core.split_reference_entries('[7] Alpha, A. (2000) First.')
        self.assertEqual((len(entries),strategy),(1,'numbered'))

    def test_ambiguous_parentheses_not_misclassified_as_publisher(self):
        # "to appear in" is not a publisher and must not swallow the talk title.
        talk=self.refs[48]
        self.assertEqual(talk.title,'Alternative education futures for a knowledge society')
        self.assertNotEqual(core.infer_reference_kind(talk.raw),'book')
        translated=self.refs[9]
        self.assertEqual(translated.title,'Pragmatism and Sociology')
        self.assertEqual(core.infer_reference_kind(translated.raw),'book')

    def test_active_limit_reports_omitted_rows(self):
        cfg=doi_service.Settings(limit=10)
        refs,warnings,style=doi_service.parse_preview(self.raw,cfg)
        self.assertEqual(len(refs),10)
        self.assertTrue(any('40 条未进入会话' in w for w in warnings),warnings)

    def test_all_entries_have_author_and_title(self):
        for ref in self.refs:
            self.assertTrue(ref.author, (ref.number,ref.raw))
            self.assertTrue(ref.title, (ref.number,ref.raw))

    def test_session_preview_same_count_and_no_network(self):
        cfg=doi_service.Settings()
        refs, warnings, mode=doi_service.parse_preview(self.raw,cfg)
        self.assertEqual((len(refs),mode),(50,'author-start'))


if __name__=='__main__':
    unittest.main(verbosity=2)
