---
name: literature-search
description: AI-assisted panoramic literature search for LiteratureManager — read the current search brief with litman_get_search_brief, run lawful L1 multi-source quick searches with litman_search_academic (up to 50 papers, never shadow libraries), and submit AI-suggested candidates through litman_submit_search_result for mandatory server-side verification. Never invents DOIs, authors, years or venues, never bypasses CAPTCHAs or logins, and never writes Zotero.
version: 4.5.0
license: internal
targets: [codebuddy, codex, claude]
---

# Literature Search (portable)

本技能负责一条**从检索简报出发、以服务端验真收尾**的 AI 检索闭环：读简报 →
（可选的 L1 多源快检）→ 产出结构化候选 → 提交服务端**逐条强制验真**后落进发现会话。
AI 只负责"提名单"，能不能成为 `confirmed` 由服务端对 DOI/注册机构的核验决定；
本技能不下载 PDF、不改文献库、不写 Zotero、不碰任何影子库。

## Runtime contract (read this first)

所有位置都来自桌面端注入到内嵌终端的环境变量，本文件不含任何绝对路径：
同一套指令必须能在仓库检出、`dist/` 与便携 U 盘根目录下通用。

| Variable | Meaning | Fallback when unset |
| --- | --- | --- |
| `LITMAN_PORTABLE_ROOT` | 拥有 `data/`、`config/`、`staging_discovery/` 的便携根 | 当前工作目录 |
| `LITMAN_CLI` | 要驱动的 CLI 可执行文件 | `<portable_root>/litman-cli.exe` |
| `LITMAN_DISCOVERY_DIR` | 简报（`search_brief.json`）与历史（`search_history.json`）所在目录 | `<portable_root>/staging_discovery` |

只用这三个变量定位文件；不要扫别的盘符去找旧副本。检索简报固定是
`<LITMAN_DISCOVERY_DIR>/search_brief.json`，提示词里带的 `brief_id` 必须原样回传。

## MCP first（唯一推荐路径）

桌面端已接入 `litman` MCP 服务时，用以下三个工具完成整条链路，全部结构化参数、
返回紧凑 JSON，不需要 shell：

| 步骤 | MCP 工具 | 作用 |
| --- | --- | --- |
| 1. 读简报 | `litman_get_search_brief` | 读取 `brief_id` / `query` / `params` / `cnki_query` / 起止标记与完整提示词 |
| 2. 辅助快检 | `litman_search_academic` | 五源 L1 合法公开库（OpenAlex / Semantic Scholar / Crossref / Europe PMC / PubScholar）并发检索，最多 50 篇 |
| 3. 提交候选 | `litman_submit_search_result` | 提交 `{brief_id, summary, cnki_query, items, quality_tier, offline}`，服务端逐条验真并落盘 |

**没有 MCP 时**：可以手工读 `<LITMAN_DISCOVERY_DIR>/search_brief.json` 拿提示词；
产出结果后交回用户在 LiteratureManager 的「文献发现」页用「导入 AI 候选」
（等价于 `POST /api/discover/search/import-ai`）提交。手工写会话库文件没有意义——
服务端会对每一条重新验真，绕过验真的数据进不了 `confirmed`。

---

## 1. 什么时候用

用户在「文献发现」里点了 **生成全景提示词** / **发送到网页 AI** / **快速检索**，
或侧栏收到带 `<<<LITMAN_SEARCH_V1>>>` 标记的提示词、或用户说"帮我做一轮全景检索"时，
就用本技能。提示词里的 `brief_id` 是这次任务的凭证。

---

## 2. 先读简报

```
litman_get_search_brief(brief_id="<提示词里的 brief_id>")
```

返回 `{ok, found, brief_id, submitted, submitted_session_id, brief}`。`brief` 里：

| 字段 | 含义 |
| --- | --- |
| `brief_id` | 本次检索的稳定 id，提交时必须原样带回 |
| `query` | 研究主题 / 检索式 |
| `params` | 服务端归一化后的检索参数（年份、语言、篇数上限 50、质量档位、作者/期刊等） |
| `cnki_query` | 供知网专业检索使用的检索式 |
| `start_marker` / `end_marker` | 回答必须包裹的起止标记 |
| `submitted_session_id` | 非空表示这份简报已经提交过、并已落进发现会话 |
| `prompt` | 完整全景提示词（网页 AI 与本地 Agent 共用） |

若 `brief_id` 对不上或磁盘上没有简报，工具会报 `E_BRIEF_MISSING`：请用户先在界面点
「生成全景提示词」，**不要自己伪造 `brief_id` 或手写 `search_brief.json`**。

---

## 3. 可选：先用 L1 多源快检垫底

```
litman_search_academic(query="CRISPR crop breeding", year_from=2020, year_to=2026,
                       language="bilingual", quality_tier="standard", target_count=30)
```

- 只查 L1 合法公开源（`openalex` / `semantic_scholar` / `crossref` / `europepmc` /
  `pubscholar`），**永远不包含影子库**，可用 `sources` 限定其中几个。
- `target_count` 上限 50；返回 `{ok, query, count, items, sources, stats, cnki_query, offline}`，
  每条含 `title / doi / authors / year / journal / kind / quality_filtered / quality_score / sources`。
- `offline=true` 时不发任何网络请求（每个源会如实标 `error: offline`），用于断网环境。
- 这些结果只是**候选**：把它们与网页 AI 给出的名单合并时仍要逐条判断，不要把搜索结果的
  第一条当成答案。

---

## 4. 全景回答的格式（给网页 AI / 本地 Agent 的硬约束）

回答必须把**一份 JSON** 包在起止标记之间，标记之外可以有人话：

```
<<<LITMAN_SEARCH_V1>>>
{
  "summary": "150–300 字中文综述，说明该主题的脉络、共识与分歧",
  "cnki_query": "供知网专业检索使用的一条检索式",
  "items": [
    {
      "title": "真实的论文标题",
      "doi": "10.xxxx/xxxxx 或空字符串",
      "authors": ["First Author", "Second Author"],
      "year": 2023,
      "journal": "期刊 / 会议 / 预印本平台",
      "stance": "seminal | review | support | oppose | recent",
      "ai_reason": "一句话说明为什么选它（≤ 500 字）",
      "ai_quality_flag": "ok | low",
      "ai_filter_reason": "标 low 时写清理由（水刊/非研究性/主题不符等）"
    }
  ]
}
<<<END_LITMAN_SEARCH_V1>>>
```

硬性规则（服务端与解析器都会检查）：

1. **严禁编造 DOI，严禁编造论文。** 拿不准 DOI 就写 `""`，不要按编号规律拼
   （`10.1016/j.xxx.2024.01.001` 这种拼接就是编造）；标题与 DOI 都空的条目会被直接丢弃。
2. **五类立场必须覆盖**：`seminal`（奠基）、`review`（综述）、`support`（实证支持）、
   `oppose`（质疑/反例）、`recent`（近两年新进展）；`stance` 只能取这五个值。
3. **主动筛除低质水文**：判断为低质时把 `ai_quality_flag` 设为 `"low"` 并写
   `ai_filter_reason`；服务端仍会验真并保留在列表里（标记为筛除），由用户决定。
4. `summary` 用中文写 150–300 字，不要粘贴大段摘要；`cnki_query` 只写一条。
5. 只输出**一对**有效标记；不要在提问模板示例的占位 JSON 上改写。解析器取最后一个
   含真实候选的闭合块，未闭合会被判为"仍在生成"。
6. 条目上限 50 篇，与简报里的 `params.target_count` 保持一致。

---

## 5. 提交（服务端强制验真）

```
litman_submit_search_result(
  brief_id="<brief_id>",
  summary="...",
  cnki_query="...",
  items=[{"title": "...", "doi": "10.1038/nature14539", "authors": ["..."],
          "year": 2015, "journal": "Nature", "stance": "seminal",
          "ai_reason": "...", "ai_quality_flag": "ok", "ai_filter_reason": ""}],
  quality_tier="standard",
  offline=false
)
```

服务端会做这些事，**你写的字段不是最终结论**：

- 用简报里的 `params` 建立带目标上限的检索会话（`DiscoverySessionStore`）；
- 对每条候选调 `verify_ai_search_result`：有 DOI 的走注册机构 / DOI 解析，没 DOI 的走
  题名检索；核验通过才 `confirmed`，查无实据的留在 `review`，撤稿或主题不符的记
  `quality_filtered`；
- 把会话号写回 `search_brief.json` 的 `submitted_session_id`（以及 `submitted_at`）；
- 返回 `{ok, session_id, brief_id, submitted, summary, cnki_query, stats, session, wrote_library}`。

`offline=true` 会关掉联网核验：所有候选都会是"未验真"状态，只在用户明确要求断网时用；
它不会让候选变成 `confirmed`。`quality_tier` 可选 `loose` / `standard` / `strict`，
缺省沿用简报里的档位。

**提交后向用户复述**：会话号、候选总数、通过质量档位的数量、已验真/未验真数量，
以及需要人工复核的条目（绝不说"已下载"——本技能不下载任何 PDF）。

等价的手工导入路径（无 MCP 时）：把带标记的完整回答贴进界面「导入 AI 候选」，
或 POST 到 `/api/discover/search/import-ai`，请求体带 `raw_text`、`brief_id` 与 `params`。

---

## 6. 遇到红线就停下

| 现象 | 你必须做什么 |
| --- | --- |
| 网页 AI 出现登录页 / 扫码登录 | 立刻停止，告知用户 `NEED_HUMAN`，等用户自己登录后重试；不要尝试代填账号密码或扫码 |
| 出现 Cloudflare / Turnstile / 人机验证 / 验证码 | 立刻停止，返回 `CAPTCHA_REQUIRED` 的中文指引，交给用户手动完成；**绝不绕过、不自动求解** |
| 页面要求付费/订阅 | 停止，告诉用户去本校图书馆或馆际互借渠道处理 |
| 请求失败、来源不可用 | 如实说"部分来源不可用"，用剩余来源继续；不要静默重试到超时 |
| `E_BRIEF_MISSING` | 让用户先「生成全景提示词」；不要伪造简报或 `brief_id` |
| `E_ITEMS_REQUIRED` | 你的 `items` 是空的或不是数组；至少给一条有标题或 DOI 的候选 |
| `E_QUERY_REQUIRED` / `E_PARAM` | 简报或查询参数不合法；把报错原文给用户，不要猜一个 query 填上 |
| `E_SEARCH_FAILED` | 服务端验真或落盘失败；把错误摘要给用户，不要重复提交同一批 |

---

## 7. 硬性禁止

- **不编造 DOI、论文、作者、年份、期刊或摘要**；不确定就留空或省略该条。
- **不绕过验证码 / 登录页 / 付费墙**；遇到就停，交给用户。
- **不调用任何影子库（L2）逻辑**：只能走 L1 合法源（ADR-0005）；L2 永远不是自动步骤。
- **不写 Zotero**（不碰 `zotero.sqlite` / `prefs.js`），不修改文献库，不归档、不删除文件。
- 不修改 `search_brief.json` 里除提交结果以外的内容，不手工改写发现会话库。
- 不在回答里贴整段论文摘要或原文；每条 `ai_reason` 一句话即可。
- 不硬编码任何本机盘符路径；一律用第 1 节的三个环境变量。

---

## 8. 最小完整流程

```
1. litman_get_search_brief(brief_id="brief-20261208T120000Z-ab12cd")
   → brief.query = "CRISPR 作物育种"；submitted = false
2. litman_search_academic(query="CRISPR 作物育种", year_from=2020, target_count=20,
                          offline=true)  # 断网示例；联网时省略 offline
   → 12 条 L1 候选（含 DOI 8 条）
3. 结合 AI 回答挑出 15 条，覆盖 seminal / review / support / oppose / recent
4. litman_submit_search_result(brief_id="brief-20261208T120000Z-ab12cd",
     summary="…", cnki_query="…", items=[…], offline=true)
   → {ok: true, session_id: "…", submitted: true, stats: {items: 15, verified: 0, …}}
5. 向用户复述：15 条候选已入会话（离线未验真 15 条），可在「文献发现」里按立场/质量筛选。
```
