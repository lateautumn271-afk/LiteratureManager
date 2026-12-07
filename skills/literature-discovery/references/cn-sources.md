# 中文文献来源 — 查询路径与边界

中文文献的特殊之处不在"语言"，而在**标识**：大量期刊论文没有 DOI，只有 `CSTR`
（科技资源标识）或论文首页印的 `文章编号`。没有标识的中文条目在 Litman 里并非不可
入库，它靠"标题 + 第一作者 + 年份"算出的指纹（`fp:`）作身份，命名字段照常走拼音分
桶。所以这一页的重点是：**把标识抄对**，把"能不能拿到 PDF"和"是不是合法"分开。

三条路径，按可靠性排：

| 路径 | 能拿到什么 | 是否合法/可自动 |
| --- | --- | --- |
| A. OpenAlex `language:zh` | 标题、作者、年份、部分 DOI、是否 OA | 是，纯 API |
| B. Crossref 中文 DOI | DOI、标题、作者、年份、期刊 | 是，纯 API |
| C. 校园 Chrome 看 CNKI/万方/维普详情页 | 标题、作者、摘要、CSTR、文章编号、页面可见的 PDF 入口 | 是，但**只读页面**，零绕过 |

## A. OpenAlex `language:zh`

```
https://api.openalex.org/works?filter=language:zh,publication_year:2016-2026&search=<关键词>&per-page=25&mailto=<email>
```

- `language:zh` 是 OpenAlex 自己的字段，不是我们猜的：它只覆盖被其收录的中文刊，
  命中率不高，但每条都带结构化字段。
- 中文标题在 OpenAlex 里常常是 `title` 原文，也可能是拼音/英文译名；**两者都照抄**，
  不要自己翻译。
- 如果 `abstract_inverted_index` 存在，按 `references/en-apis.md` 的方法重建。

## B. Crossref 里的中文 DOI

中文期刊的 DOI 前缀集中在若干出版社/期刊社，常见形如 `10.11975/…`、`10.3864/…`、
`10.11707/…`（以 Crossref 实际返回为准，不要背前缀表）：

```
https://api.crossref.org/works?query.bibliographic=<关键词>&filter=from-pub-date:2016-01-01&rows=20&mailto=<email>
```

判断一条是不是中文文献：`title[0]` 里含 CJK，或 `container-title[0]` 是中文刊名。
此时 `language` 记 `zh`，`journal` 抄 `container-title[0]` 原文。

> Crossref 对中文刊的 `abstract` 经常为空。空就是空，不要从标题编摘要。

## C. 校园 Chrome 只读页面（可选）

前提：用户自己已在浏览器里登录了机构账号。我们的边界是**看**，不是**过**。

打开方式（端口绝不使用 `9222`）：

```powershell
# 由 LiteratureManager 启动的校园浏览器；端口来自环境变量，默认 9333
$port = if ($env:LITMAN_CHROME_PORT) { $env:LITMAN_CHROME_PORT } else { "9333" }
# 通过 CDP 连接该端口时，只做导航与读取，不注入脚本、不改 UA、不点验证码
```

允许做的事：

- 打开详情页（`https://kns.cnki.net/…`、`https://d.wanfangdata.com.cn/…`、
  `https://www.cqvip.com/…`），读页面上**可见**的标题、作者、摘要；
- 抄下页面印出的 `CSTR: 32123.14.…` 与 `文章编号: 0578-1752(2024)03-0001-10`；
- 记录 PDF 入口的 URL 作为 `landing_url`（**不点下载**）。

绝对不做的事（做了就是违反 ADR 与用户信任）：

- 不解验证码、不点"我不是机器人"、不拖动滑块；
- 不代填账号密码、不代替用户接受任何许可/条款弹窗；
- 不伪造 UA / Referer / Cookie，不改页面 JS，不请求隐藏的 PDF 接口；
- 不碰 Sci-Hub 及任何影子图书馆；
- 不碰 CDP 端口 `9222`（那是别的工具的默认端口，连上去等于劫持别人的浏览器）。

遇到登录墙或验证码：**这一条到此为止**，标记 `campus`，在最终报告里说清楚"需要在
campus-literature-download 阶段由你本人完成验证"。

## 标识的抄写规则

| 页面上的样子 | 写进 `external_ids` |
| --- | --- |
| `CSTR: 32123.14.2024.0301` | `{"cstr": "32123.14.2024.0301"}` |
| `文章编号: 0578-1752(2024)03-0001-10` | `{"article_no": "0578-1752(2024)03-0001-10"}` |
| CNKI 详情页 URL 里的 `dbcode`/`filename` | `{"cnki_id": "<filename>"}` |
| 万方 id（`d.wanfangdata.com.cn/periodical/<id>`） | `{"wanfang_id": "<id>"}` |
| 维普 id | `{"vip_id": "<id>"}` |
| `10.xxxx/…` | `doi`（顶层），同时保留 `external_ids` 里不带它 |

`article_no` 只作线索保存，不参与身份判定（它不是稳定的跨库键）。真正让条目可去重、
可归档的是 `cstr` / `cnki_id` / `wanfang_id` / `vip_id`，其次是标题+作者+年份指纹。

## 中文条目的 `language` 与命名

- `language`：标题含 CJK 就是 `zh`，不要因为期刊有英文摘要就写成 `en`。
- 归档命名会按**姓氏读音**分桶：`张三` → `Zh/`，`欧阳修` → `Ou/`，
  罕见姓氏回退单字目录。这不是你要决定的事，但你可以在报告里提一句，让用户知道
  中文与英文文献会落在同一个字母目录下。

## 汇报口径（中文场景专用）

```
中文候选 4 条：3 条有 CSTR（可直接归档），1 条只有 CNKI 文件名（靠指纹去重）。
其中 2 条页面可见 PDF 入口，需要在 campus-literature-download 阶段由你确认后抓取。
```

不要写"已下载"、"已入库"——这一阶段只产出 `candidates.json`。

## 归属说明

中文路径的查询与抄写规范，参考了开源项目 `O0000-code/awesome-academic-skills`
（`paper-search-pro`，MIT）的中英双语检索约定；具体来源与许可见仓库根目录的
`THIRD_PARTY_NOTICES.md`。本文件为改写文本，未复制其代码。
