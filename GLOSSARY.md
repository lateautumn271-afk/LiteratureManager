# 术语表（Glossary）

本表是 LiteratureManager v2.0 的通用语言。一个概念只有一个名字，代码、配置、界面、报告一律使用本表左侧的中文名与括号内的英文键。
**粗体**表示本表内的互引术语；每条术语末尾的 `_Avoid_` 列出禁止使用的同义说法——出现同义说法即视为表述不一致，需改回本表用词。

---

## Portable Root（便携根目录）

程序全部可写状态（**Discipline Library** 登记表、数据库、缓存、日志、报告、备份、临时工作区）的唯一落点。只有两个合法取值：源码运行时为仓库根，冻结运行时为 EXE 所在目录。**Portable Root** 不可写时必须报错并停下，绝不静默回落到系统用户目录。

_Avoid_：AppData 目录、系统安装目录

---

## Discipline Library（学科库）

用户显式登记的一个学科 PDF 文件夹，是**Verified Archive** 的组织单元与去重边界。登记只记录路径，程序不改动其中既有文件；写入只发生在**Approval Plan** 获批之后。两个**Discipline Library** 之间不共享去重结论。

_Avoid_：全局文件夹、默认目录

---

## Citation Entry（引文条目）

待查证的一条参考文献记录，检索与裁决的最小单位。它承载参考文献区的原始串与已解析出的结构化字段，并携带一个 **Searchability Tier**。一条 **Citation Entry** 的终态由 **Confirmation Decision** 表达。

_Avoid_：原始行、待查文本

---

## Searchability Tier（可检索分级 A/B/C）

判断一条 **Citation Entry** 是否值得自动送检索的三档口径。A 档字段来源可靠、题名完整，可直接自动检索；B 档有题名但字段来源薄弱，实测命中率低且单条耗时高，默认不自动检索、需人工确认后才查；C 档无题名或为切分碎片，不可检索。分档只回答"能不能自动查"，不表达"查到的有多对"。

_Avoid_：置信度打分

---

## BibRecord（权威书目记录）

**Citation Entry** 完成核验后交接给下载与归档环节的结构化权威记录：题名、作者、年份、期刊/出版物、卷期页、DOI、每条字段的来源与证据标记。字段冲突时按「外部核验结构化元数据 > PDF 内嵌元数据」定序，缺作者不得补齐。它是跨环节唯一被信任的书目事实来源。

_Avoid_：裸 DOI 字符串、PDF 内嵌属性

---

## Confirmation Decision（确认裁决）

一条 **Citation Entry** 的核验结论，取三值之一：`confirmed`（有可复核证据认定与目标著作同一）、`review`（证据不足或互相冲突，留待人工）、`not_found`（检索无命中）。只有 `confirmed` 可以进入下载与归档；三者之外的模糊结论一律归入 `review`。

_Avoid_：模糊匹配通过

---

## Two-Stage Mode（两段式模式）

默认交互模式：第一段产出候选与裁决草稿供人看，第二段在人工确认后才执行下载与归档。人工确认是**Approval Plan** 之外的日常闸门；两段之间不落盘任何未确认的库内改动。

_Avoid_：手动模式

---

## Unattended Mode（一键无人值守模式）

一条命令跑完整个链路的模式：A 档检索 → 可选 LLM 裁决 → 已确认条目的**Library Short-Circuit** → 缺失项的下载、**Dual Validation Gate** 校验与安全新增归档。它只自动化"新增"路径；任何覆盖、替换或删除在两种模式下都同样停在**Approval Plan**，无人值守不等于放弃审批。

_Avoid_：全自动模式、免确认模式

---

## Library Short-Circuit（全库已有短路）

在检索与下载之前先查**Discipline Library**：若该著作已有 `confirmed` 且通过**Dual Validation Gate** 的副本，则跳过检索与下载，只记录一次复用。短路只对已验证副本生效，未校验或校验未过的同名文件不足以触发。

_Avoid_：跳过重复、已有文件不再下载

---

## Dual Validation Gate（双重校验门禁）

下载物入库前必须同时通过的两道独立校验：技术校验（文件是可用、未加密、内容不异常的 PDF）与身份校验（与 **BibRecord** 的 DOI 或复合证据一致）。任一道不过即停在待人工复核或判定为无效，绝不写入**Verified Archive**。通过校验是 `SUCCESS` 的必要条件，而非下载完成的自然结果。

_Avoid_：下载成功即入库

---

## Approval Plan（一次性审批计划）

对破坏性动作的只读预检产物：逐条列出将发生的移动、删除、替换，以及执行时必须在磁盘上找到的预期内容指纹。计划一经消费即失效，磁盘状态与预期不符则整批拒绝执行。任何模式、任何参数都不存在绕过该计划的静默放行路径。

_Avoid_：`--yes` 静默放行

---

## Verified Archive（已验证归档 / `SUCCESS`）

一条**Citation Entry** 的最终成功态：文件字节已落盘、**Dual Validation Gate** 已通过、归档记录与库内路径已一致登记，三者齐备才置 `SUCCESS`。此前的任何中间态（已下载、已校验未登记）都不是 **Verified Archive**，也不可作为"已完成"对外汇报。

_Avoid_：已下载文件、历史 TXT 记录
