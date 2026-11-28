#!/usr/bin/env python3
"""v7.5：PDF 页脚/页眉剥离 + 尾部出处格式解析。

两件事各有一组用例：
1. 页脚（Page 10 of 10）与期刊页眉（Koonin and Makarova BMC Biology (2024) 22:295）
   不得粘进相邻文献，更不得劫持年份。
2. 五种尾部格式都要能取到刊名/卷/页：
   A 刊名. 年;卷(期):页 / C 刊名 卷(期):页 / F2 刊名(含点号). 卷:页 /
   F3 刊名 年, 卷:页 / NLM 刊名 卷, 页 (年)

运行：python test_DOFE_v75_parsing.py
"""
import unittest

from litman.discovery import DOFE_v6 as core
from litman.discovery.doi_service import Settings, parse_preview

# 用户报告的真实片段：第 35 条后面粘着页脚与页眉
FOOTER_BLOB = """34.
Strecker J, Ladha A, Gardner Z. RNA-guided DNA insertion with CRISPR-associated transposases. Science. 2019;365(6448):48-53.
35.
Benler S, Faure G, Altae-Tran H, Shmakov S, Zheng F, Koonin E. Cargo Genes of Tn7-Like Transposons Comprise an Enormous Diversity of Defense Systems. mBio. 2021;12(6):e0293821.
Page 10 of 10
Koonin and Makarova BMC Biology (2024) 22:295
36.
Rybarski JR, Hu K, Hill AM. Metagenomic discovery of CRISPR-associated transposons. Proc Natl Acad Sci USA. 2021;118(49):e2112279118."""


class PageFurnitureTests(unittest.TestCase):
    def test_footer_and_running_head_are_stripped(self):
        refs, warnings, _style = parse_preview(FOOTER_BLOB, Settings())
        self.assertEqual([r.number for r in refs], ['34', '35', '36'])
        self.assertTrue(any('页脚' in w for w in warnings), warnings)
        for ref in refs:
            self.assertNotIn('Page 10 of 10', ref.raw)
            self.assertNotIn('BMC Biology', ref.raw)

    def test_year_is_not_hijacked_by_the_running_head(self):
        """页眉里的 (2024) 曾把 2021 顶掉，导致这条永远确认不了。"""
        refs, _warnings, _style = parse_preview(FOOTER_BLOB, Settings())
        target = next(r for r in refs if r.number == '35')
        self.assertEqual(target.year, 2021)
        self.assertEqual(target.journal, 'mBio')
        self.assertEqual((target.volume, target.pages), ('12', 'e0293821'))

    def test_running_head_outside_a_reference_gap_survives(self):
        """不在两条编号文献之间时不得误删——宁可漏删，也不动正文。"""
        text = ('Koonin and Makarova BMC Biology (2024) 22:295\n'
                '1. Smith J. A study of something. Nature. 2001;1:1-2.')
        cleaned, stripped = core.strip_page_furniture(text)
        self.assertEqual(stripped, 0)
        self.assertIn('Koonin and Makarova', cleaned)

    def test_inline_furniture_from_a_single_line_paste(self):
        raw = ('Benler S, Koonin E. Cargo Genes of Tn7-Like Transposons. mBio. '
               '2021;12(6):e0293821. Page 10 of 10 Koonin and Makarova BMC Biology (2024) 22:295')
        ref = core.make_reference('35', raw)
        self.assertEqual(ref.year, 2021)
        self.assertEqual(ref.journal, 'mBio')
        self.assertNotIn('Page 10', ref.raw)

    def test_page_marker_variants(self):
        for marker in ('Page 3 of 12', 'Page 3/12'):
            cleaned, stripped = core.strip_page_furniture(f'x.\n{marker}\n1. next')
            self.assertEqual(stripped, 1, marker)
            self.assertNotIn(marker, cleaned)


class TailFormatTests(unittest.TestCase):
    """五种尾部格式都要拿到刊名/卷/页，且不能把标题尾句吃进刊名。"""

    CASES = {
        'A 刊名. 年;卷(期):页': (
            'A virocentric perspective on the evolution of life. '
            'Nat Rev Microbiol. 2014;12(7):479-92.',
            dict(journal='Nat Rev Microbiol', volume='12', pages='479-92', year=2014)),
        'C 刊名 卷(期):页': (
            'A novel sequence common to centromere regions. '
            'Pediatr Blood Cancer 72(11):e31982.',
            dict(journal='Pediatr Blood Cancer', volume='72', pages='e31982')),
        'F2 刊名含点号': (
            'Bacterial elicitation and evasion of plant innate immunity. '
            'Nat. Rev. Mol. Cell Biol. 7:601-11',
            dict(journal='Nat. Rev. Mol. Cell Biol', volume='7', pages='601-11')),
        'F3 刊名 年, 卷:页': (
            'How do base-pairing small RNAs evolve? '
            'FEMS Microbiol Rev 2015, 39:379-391.',
            dict(journal='FEMS Microbiol Rev', volume='39', pages='379-391', year=2015)),
        'NLM 刊名 卷, 页 (年)': (
            'Mapping of conserved RNA secondary structures. Nature 447, 799-816 (2007).',
            dict(journal='Nature', volume='447', pages='799-816')),
    }

    def test_all_five_shapes(self):
        for label, (text, expected) in self.CASES.items():
            with self.subTest(label):
                parsed = core.tail_fields(text)
                self.assertIsNotNone(parsed, label)
                for key, value in expected.items():
                    self.assertEqual(parsed[key], value, f'{label} / {key}')

    def test_title_tail_is_not_eaten_by_the_journal(self):
        parsed = core.tail_fields(
            'Cargo Genes of Tn7-Like Transposons Comprise an Enormous Diversity. '
            'mBio. 2021;12(6):e0293821.')
        self.assertEqual(parsed['journal'], 'mBio')
        self.assertTrue(parsed['head'].endswith('Enormous Diversity'))

    def test_dotted_abbreviation_chain_is_kept_whole(self):
        parsed = core.tail_fields(
            'Structural basis of DNA targeting. Proc. Natl. Acad. Sci. USA 83, 8253-8257 (1986).')
        self.assertEqual(parsed['journal'], 'Proc. Natl. Acad. Sci. USA')

    def test_page_range_split_by_a_line_break(self):
        parsed = core.tail_fields(
            'Conformational landscape of the assembly. Mol Cell. 2024;84(12):2353- 2367.e2355.')
        self.assertEqual(parsed['pages'], '2353-2367.e2355')

    def test_in_press_suffix(self):
        parsed = core.tail_fields(
            'Diversity of the nucleases. Proc Natl Acad Sci USA. 2023;120(48):e2308224120 in press.')
        self.assertEqual((parsed['journal'], parsed['pages']),
                         ('Proc Natl Acad Sci USA', 'e2308224120'))

    def test_colon_author_block(self):
        ref = core.make_reference(
            '1', 'Updegrove TB, Shabalina SA, Storz G: How do base-pairing small RNAs evolve? '
                 'FEMS Microbiol Rev 2015, 39:379-391.')
        self.assertEqual(ref.author, 'Updegrove TB, Shabalina SA, Storz G')
        self.assertEqual(ref.title, 'How do base-pairing small RNAs evolve?')
        self.assertEqual(ref.year, 2015)
        self.assertEqual((ref.journal, ref.volume, ref.pages), ('FEMS Microbiol Rev', '39', '379-391'))


class NoRegressionTests(unittest.TestCase):
    def test_nlm_sample_still_fully_parsed(self):
        import pathlib
        text = (pathlib.Path(__file__).resolve().parent / 'qa' / 'sample_nlm_nature38.txt').read_text(
            encoding='utf-8')
        refs, _warnings, _style = parse_preview(text, Settings())
        self.assertEqual(len(refs), 38)
        missing = [r.number for r in refs if not (r.journal and r.volume and r.pages)]
        self.assertEqual(missing, [])


if __name__ == '__main__':
    unittest.main()
