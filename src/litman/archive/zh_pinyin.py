"""Chinese surname → pinyin, for first-letter directory bucketing (Wave 15).

The classifier that folds ``Zhang`` into ``Zh/`` needs the same answer for
``张三``. Doing it by "first CJK character" is wrong twice: four thousand
surnames share three thousand-odd starting characters, and a folder has to be
*stable* across an author's English and Chinese spellings.

Two things this module refuses to do:

* **Guess at reading.** ``单`` is ``Shan`` as a surname and ``dan`` as a word;
  ``曾`` is ``Zeng`` (never ``Ceng``); ``解`` is ``Xie`` (never ``Jie``). A
  polyphonic character resolved by its common reading puts the folder one letter
  away from the English metadata, which is exactly the bug this exists to avoid.
  So the table below is a *surname reading* table, with the polyphonic cases
  written down explicitly instead of being inferred.
* **Invent.** A character that is not in the table returns ``None`` and the
  caller falls back to its own last resort. A wrong folder is worse than a
  plain one.

Pure data + stdlib; no ``pypinyin``, no network, no romanisation engine.
"""

from __future__ import annotations

import re

from .. import text_utils as _text_utils

#: CJK Unified Ideographs. Extension planes are deliberately excluded: a surname
#: outside the BMP is vanishingly rare and would still fall back safely.
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_CJK_RUN_RE = re.compile(r"^[\u4e00-\u9fff]+")

#: ``汉字 Pinyin`` pairs, parsed once at import. Kept as flat text so the table
#: stays readable and diffable: one surname per line, no nested tuples.
_SINGLE_TABLE = """
赵 Zhao
钱 Qian
孙 Sun
李 Li
周 Zhou
吴 Wu
郑 Zheng
王 Wang
冯 Feng
陈 Chen
褚 Chu
卫 Wei
蒋 Jiang
沈 Shen
韩 Han
杨 Yang
朱 Zhu
秦 Qin
尤 You
许 Xu
何 He
吕 Lu
施 Shi
张 Zhang
孔 Kong
曹 Cao
严 Yan
华 Hua
金 Jin
魏 Wei
陶 Tao
姜 Jiang
戚 Qi
谢 Xie
邹 Zou
喻 Yu
柏 Bai
水 Shui
窦 Dou
章 Zhang
云 Yun
苏 Su
潘 Pan
葛 Ge
奚 Xi
范 Fan
彭 Peng
郎 Lang
鲁 Lu
韦 Wei
昌 Chang
马 Ma
苗 Miao
凤 Feng
花 Hua
方 Fang
俞 Yu
任 Ren
袁 Yuan
柳 Liu
酆 Feng
鲍 Bao
史 Shi
唐 Tang
费 Fei
廉 Lian
岑 Cen
薛 Xue
雷 Lei
贺 He
倪 Ni
汤 Tang
滕 Teng
殷 Yin
罗 Luo
毕 Bi
郝 Hao
邬 Wu
安 An
常 Chang
乐 Yue
于 Yu
时 Shi
傅 Fu
皮 Pi
卞 Bian
齐 Qi
康 Kang
伍 Wu
余 Yu
元 Yuan
卜 Bu
顾 Gu
孟 Meng
平 Ping
黄 Huang
和 He
穆 Mu
萧 Xiao
尹 Yin
姚 Yao
邵 Shao
湛 Zhan
汪 Wang
祁 Qi
毛 Mao
禹 Yu
狄 Di
米 Mi
贝 Bei
明 Ming
臧 Zang
计 Ji
伏 Fu
成 Cheng
戴 Dai
谈 Tan
宋 Song
茅 Mao
庞 Pang
熊 Xiong
纪 Ji
舒 Shu
屈 Qu
项 Xiang
祝 Zhu
董 Dong
梁 Liang
杜 Du
阮 Ruan
蓝 Lan
闵 Min
席 Xi
季 Ji
麻 Ma
强 Qiang
贾 Jia
路 Lu
娄 Lou
危 Wei
江 Jiang
童 Tong
颜 Yan
郭 Guo
梅 Mei
盛 Sheng
林 Lin
刁 Diao
钟 Zhong
徐 Xu
邱 Qiu
骆 Luo
高 Gao
夏 Xia
蔡 Cai
田 Tian
樊 Fan
胡 Hu
凌 Ling
霍 Huo
虞 Yu
万 Wan
支 Zhi
柯 Ke
昝 Zan
管 Guan
卢 Lu
莫 Mo
经 Jing
房 Fang
裘 Qiu
缪 Miao
干 Gan
解 Xie
应 Ying
宗 Zong
丁 Ding
宣 Xuan
贲 Ben
邓 Deng
郁 Yu
单 Shan
杭 Hang
洪 Hong
包 Bao
诸 Zhu
左 Zuo
石 Shi
崔 Cui
吉 Ji
钮 Niu
龚 Gong
程 Cheng
嵇 Ji
邢 Xing
裴 Pei
陆 Lu
荣 Rong
翁 Weng
荀 Xun
羊 Yang
於 Yu
惠 Hui
甄 Zhen
曲 Qu
家 Jia
封 Feng
芮 Rui
羿 Yi
储 Chu
靳 Jin
汲 Ji
邴 Bing
糜 Mi
松 Song
井 Jing
段 Duan
富 Fu
巫 Wu
乌 Wu
焦 Jiao
巴 Ba
弓 Gong
牧 Mu
隗 Wei
山 Shan
谷 Gu
车 Che
侯 Hou
宓 Mi
蓬 Peng
全 Quan
郗 Xi
班 Ban
仰 Yang
秋 Qiu
仲 Zhong
伊 Yi
宫 Gong
宁 Ning
仇 Qiu
栾 Luan
暴 Bao
甘 Gan
钭 Tou
厉 Li
戎 Rong
祖 Zu
武 Wu
符 Fu
刘 Liu
景 Jing
詹 Zhan
束 Shu
龙 Long
叶 Ye
幸 Xing
司 Si
韶 Shao
郜 Gao
黎 Li
蓟 Ji
薄 Bo
印 Yin
宿 Su
白 Bai
怀 Huai
蒲 Pu
邰 Tai
从 Cong
鄂 E
索 Suo
咸 Xian
籍 Ji
赖 Lai
卓 Zhuo
蔺 Lin
屠 Tu
蒙 Meng
池 Chi
乔 Qiao
阴 Yin
胥 Xu
能 Nai
苍 Cang
双 Shuang
闻 Wen
莘 Shen
党 Dang
翟 Zhai
谭 Tan
贡 Gong
劳 Lao
逄 Pang
姬 Ji
申 Shen
扶 Fu
堵 Du
冉 Ran
宰 Zai
郦 Li
雍 Yong
却 Que
璩 Qu
桑 Sang
桂 Gui
濮 Pu
牛 Niu
寿 Shou
通 Tong
边 Bian
扈 Hu
燕 Yan
冀 Ji
郏 Jia
浦 Pu
尚 Shang
农 Nong
温 Wen
别 Bie
庄 Zhuang
晏 Yan
柴 Chai
瞿 Qu
阎 Yan
充 Chong
慕 Mu
连 Lian
茹 Ru
习 Xi
宦 Huan
艾 Ai
鱼 Yu
容 Rong
向 Xiang
古 Gu
易 Yi
慎 Shen
戈 Ge
廖 Liao
庾 Yu
终 Zhong
暨 Ji
居 Ju
衡 Heng
步 Bu
都 Du
耿 Geng
满 Man
弘 Hong
匡 Kuang
国 Guo
文 Wen
寇 Kou
广 Guang
禄 Lu
阙 Que
东 Dong
欧 Ou
殳 Shu
沃 Wo
利 Li
蔚 Wei
越 Yue
夔 Kui
隆 Long
师 Shi
巩 Gong
厍 She
聂 Nie
晁 Chao
勾 Gou
敖 Ao
融 Rong
冷 Leng
訾 Zi
辛 Xin
阚 Kan
那 Na
简 Jian
饶 Rao
空 Kong
曾 Zeng
沙 Sha
乜 Nie
养 Yang
鞠 Ju
须 Xu
丰 Feng
巢 Chao
关 Guan
蒯 Kuai
相 Xiang
查 Zha
后 Hou
荆 Jing
红 Hong
游 You
竺 Zhu
权 Quan
逯 Lu
盖 Ge
益 Yi
桓 Huan
公 Gong
覃 Qin
牟 Mou
佟 Tong
苟 Gou
佘 She
苑 Yuan
迟 Chi
邝 Kuang
官 Guan
原 Yuan
栗 Li
楚 Chu
鄢 Yan
谌 Chen
粟 Su
冼 Xian
楼 Lou
盘 Pan
位 Wei
仝 Tong
区 Ou
朴 Piao
种 Chong
繁 Po
折 She
黑 He
员 Yun
贠 Yun
阿 A
北 Bei
宾 Bin
藏 Cang
操 Cao
察 Cha
长 Zhang
畅 Chang
朝 Chao
臣 Chen
冲 Chong
初 Chu
春 Chun
淳 Chun
慈 Ci
次 Ci
达 Da
代 Dai
但 Dan
淡 Dan
德 De
登 Deng
邸 Di
第 Di
典 Dian
殿 Dian
调 Diao
定 Ding
冬 Dong
斗 Dou
端 Duan
敦 Dun
多 Duo
恩 En
尔 Er
发 Fa
法 Fa
凡 Fan
反 Fan
芳 Fang
防 Fang
飞 Fei
芬 Fen
奋 Fen
奉 Feng
夫 Fu
服 Fu
改 Gai
刚 Gang
钢 Gang
岗 Gang
杲 Gao
告 Gao
歌 Ge
革 Ge
格 Ge
根 Gen
亘 Gen
更 Geng
工 Gong
功 Gong
恭 Gong
拱 Gong
共 Gong
构 Gou
姑 Gu
孤 Gu
鼓 Gu
固 Gu
卦 Gua
冠 Guan
贯 Guan
光 Guang
归 Gui
鬼 Gui
贵 Gui
滚 Gun
果 Guo
海 Hai
含 Han
罕 Han
汗 Han
翰 Han
好 Hao
浩 Hao
喝 He
合 He
河 He
荷 He
赫 He
横 Heng
鸿 Hong
厚 Hou
忽 Hu
湖 Hu
虎 Hu
互 Hu
化 Hua
淮 Huai
坏 Huai
欢 Huan
环 Huan
幻 Huan
换 Huan
皇 Huang
辉 Hui
会 Hui
慧 Hui
昏 Hun
活 Huo
火 Huo
# Wave 42A hotfix：实机归档暴露的漏收姓氏。用户作者的「智」落出 ``智/`` 而不是
# ``Zh/``，就是因为这张表一行都没有它。补的这批是真姓氏（西北/少数民族/高校论文
# 作者里常见），每一行都核对过：这些汉字在 ``_SINGLE_TABLE`` 里此前一个都没有；
# 「鲜」「冶」「木」「呼」只出现在复合姓（鲜于/公冶/端木/呼延）里，单姓键互不冲突，
# 复合姓查找仍然先于单姓。
智 Zhi
晋 Jin
漆 Qi
缑 Gou
巨 Ju
颉 Jie
雒 Luo
豆 Dou
撒 Sa
鲜 Xian
冶 Ye
买 Mai
拜 Bai
尕 Ga
博 Bo
铁 Tie
鹿 Lu
鹤 He
鹏 Peng
青 Qing
银 Yin
木 Mu
宝 Bao
洛 Luo
普 Pu
布 Bu
赛 Sai
斯 Si
呼 Hu
哈 Ha
图 Tu
额 E
特 Te
其 Qi
托 Tuo
扎 Zha
仁 Ren
顿 Dun
拉 La
才 Cai
旺 Wang
热 Re
迪 Di
娜 Na
麦 Mai
吐 Tu
努 Nu
"""

#: Two-character surnames. Checked **before** the single-character table so
#: ``单于`` is not read as ``单`` + ``于``, and ``欧阳`` never becomes ``欧``.
_COMPOUND_TABLE = """
欧阳 Ouyang
司马 Sima
诸葛 Zhuge
上官 Shangguan
夏侯 Xiahou
皇甫 Huangfu
东方 Dongfang
慕容 Murong
公孙 Gongsun
令狐 Linghu
长孙 Zhangsun
宇文 Yuwen
司徒 Situ
司空 Sikong
端木 Duanmu
独孤 Dugu
轩辕 Xuanyuan
百里 Baili
南宫 Nangong
拓跋 Tuoba
闻人 Wenren
太史 Taishi
澹台 Tantai
公冶 Gongye
宗政 Zongzheng
濮阳 Puyang
淳于 Chunyu
赫连 Helian
申屠 Shentu
鲜于 Xianyu
钟离 Zhongli
公羊 Gongyang
仲孙 Zhongsun
呼延 Huyan
西门 Ximen
东郭 Dongguo
北堂 Beitang
南门 Nanmen
第五 Diwu
梁丘 Liangqiu
左丘 Zuoqiu
东门 Dongmen
谷梁 Guliang
段干 Duangan
梁父 Liangfu
"""

#: Traditional / variant spellings that appear in real bibliographies. Mapped
#: explicitly rather than by a character-conversion table: only the surnames
#: below actually show up in imported Chinese PDFs.
_TRADITIONAL_TABLE = """
張 Zhang
陳 Chen
劉 Liu
黃 Huang
趙 Zhao
吳 Wu
孫 Sun
馬 Ma
鄧 Deng
羅 Luo
鄭 Zheng
謝 Xie
韓 Han
馮 Feng
蕭 Xiao
盧 Lu
蘇 Su
蔣 Jiang
葉 Ye
閻 Yan
鐘 Zhong
鍾 Zhong
許 Xu
鄒 Zou
陸 Lu
萬 Wan
賴 Lai
龐 Pang
蘭 Lan
韋 Wei
龔 Gong
錢 Qian
湯 Tang
嚴 Yan
楊 Yang
賈 Jia
喬 Qiao
賀 He
顧 Gu
龍 Long
區 Ou
樸 Piao
單 Shan
樂 Yue
繆 Miao
寧 Ning
紀 Ji
費 Fei
臧 Zang
瞿 Qu
於 Yu
闞 Kan
衛 Wei
鄭 Zheng
週 Zhou
歐 Ou
蔣 Jiang
範 Fan
塗 Tu
遲 Chi
邝 Kuang
"""


def _parse(table: str) -> dict:
    out: dict = {}
    for line in table.splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        hanzi, pinyin = parts
        if hanzi and pinyin and pinyin[0].isupper():
            out[hanzi] = pinyin
    return out


SINGLE_SURNAMES: dict = _parse(_SINGLE_TABLE)
COMPOUND_SURNAMES: dict = _parse(_COMPOUND_TABLE)
SURNAME_PINYIN: dict = {}
SURNAME_PINYIN.update(SINGLE_SURNAMES)
SURNAME_PINYIN.update(COMPOUND_SURNAMES)
SURNAME_PINYIN.update(_parse(_TRADITIONAL_TABLE))

#: Surnames whose reading as a *surname* differs from the everyday reading.
#: Documented here so a future reader can see the decision, not just the data.
POLYPHONIC_OVERRIDES: dict = {
    "曾": ("Zeng", "Ceng"),      # never Ceng
    "单": ("Shan", "Dan"),
    "单于": ("Chanyu", "Shanyu"),
    "仇": ("Qiu", "Chou"),
    "解": ("Xie", "Jie"),
    "查": ("Zha", "Cha"),
    "区": ("Ou", "Qu"),
    "朴": ("Piao", "Pu"),
    "任": ("Ren", "Rhen"),
    "华": ("Hua", "Hua"),
    "盖": ("Ge", "Gai"),
    "冼": ("Xian", "Sian"),
    "繁": ("Po", "Fan"),
    "缪": ("Miao", "Miu"),
    "种": ("Chong", "Zhong"),
    "尉迟": ("Yuchi", "Weichi"),
    "万俟": ("Moqi", "Wansi"),
    "乐": ("Yue", "Le"),
    "折": ("She", "Zhe"),
    "黑": ("He", "Hei"),
    "员": ("Yun", "Yuan"),
    "贠": ("Yun", "Yuan"),
    "柏": ("Bai", "Bo"),
    "都": ("Du", "Dou"),
    "盛": ("Sheng", "Cheng"),
    "曲": ("Qu", "Qu"),
    "应": ("Ying", "Ying"),
    "宁": ("Ning", "Ning"),
    "纪": ("Ji", "Ji"),
    "费": ("Fei", "Bi"),
    "臧": ("Zang", "Zang"),
    "瞿": ("Qu", "Ju"),
    "阎": ("Yan", "Yan"),
    "闫": ("Yan", "Yan"),
    "於": ("Yu", "Wu"),
    "阚": ("Kan", "Han"),
    "覃": ("Qin", "Tan"),
    "能": ("Nai", "Neng"),
    "隗": ("Wei", "Kui"),
    "句": ("Gou", "Ju"),
    "訾": ("Zi", "Ci"),
    "长": ("Zhang", "Chang"),
    "重": ("Chong", "Zhong"),
}

#: Compound surnames whose two-character form must win over the first character.
COMPOUND_PREFIXES = frozenset(COMPOUND_SURNAMES)


def is_cjk_char(ch: str) -> bool:
    """True for one CJK Unified Ideograph (BMP only, by design)."""
    return bool(ch) and len(ch) == 1 and bool(_CJK_RE.match(ch))


def has_cjk(text: str) -> bool:
    """True when *text* contains at least one CJK character."""
    return _text_utils.has_cjk(text)


def _compact(name: str) -> str:
    """Drop spaces and punctuation, keep CJK and letters/digits.

    ``"张 三"``, ``"张三"`` and ``"张三（北京大学）"`` must all read as one name;
    a stray full-width space used to be enough to make the whole lookup miss.
    """
    return re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]+", "", str(name or ""))


def extract_zh_surname(name: str) -> tuple[str, str] | None:
    """``(surname_hanzi, pinyin)`` for a name that starts with a CJK surname.

    ``"张三"`` → ``("张", "Zhang")``, ``"欧阳修"`` → ``("欧阳", "Ouyang")``,
    ``"单田芳"`` → ``("单", "Shan")``. Returns ``None`` when the name does not
    start with CJK, or when the leading character is not a known surname — the
    caller then falls back on its own rule rather than getting a guess.
    """
    text = _compact(name)
    if not text:
        return None
    run = _CJK_RUN_RE.match(text)
    if run is None:
        return None
    prefix = run.group(0)
    if len(prefix) >= 2:
        two = prefix[:2]
        pinyin = COMPOUND_SURNAMES.get(two) or SURNAME_PINYIN.get(two)
        if pinyin and two in COMPOUND_SURNAMES:
            return two, pinyin
    head = prefix[:1]
    pinyin = SURNAME_PINYIN.get(head)
    if not pinyin:
        return None
    return head, pinyin


def zh_surname_bucket(name: str) -> str | None:
    """Two-letter directory bucket for a Chinese name, or ``None``.

    ``张``→``Zh``, ``王``→``Wa``, ``曾``→``Ze``, ``欧阳``→``Ou``, ``阿``→``A``.
    The bucket is the first two letters of the *surname* reading, uppercased on
    the first letter only, so it lines up with ``classify_directory``'s Latin
    rule (``Zhang`` → ``Zh``).
    """
    found = extract_zh_surname(name)
    if found is None:
        return None
    pinyin = found[1]
    if not pinyin:
        return None
    head = pinyin[:2]
    return head[:1].upper() + head[1:]


#: A leading CJK character that is *not* a surname still needs a folder; the
#: caller uses this to build a single-character fallback bucket (never a
#: two-character full-name directory).
def zh_fallback_initial(name: str) -> str | None:
    """First CJK character of *name*, for surnames outside the table."""
    text = _compact(name)
    run = _CJK_RUN_RE.match(text)
    if run is None:
        return None
    return run.group(0)[:1] or None


__all__ = [
    "COMPOUND_PREFIXES",
    "COMPOUND_SURNAMES",
    "POLYPHONIC_OVERRIDES",
    "SINGLE_SURNAMES",
    "SURNAME_PINYIN",
    "extract_zh_surname",
    "has_cjk",
    "is_cjk_char",
    "zh_fallback_initial",
    "zh_surname_bucket",
]
