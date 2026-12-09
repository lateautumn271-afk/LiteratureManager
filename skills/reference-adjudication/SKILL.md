---
name: reference-adjudication
description: Sidebar-agent adjudication of LiteratureManager discovery batches — read an lm.adjudicate_request.v1 batch, decide each unresolved citation (Class A pick one real candidate DOI, Class B recover a DOI that a registration agency actually returns), and submit the verdicts back; the server re-checks every verdict against ADR-0002 and blocks anything unproven. Never invents a DOI.
version: 4.0.0
license: internal
targets: [codebuddy, codex, claude]
---

# Reference Adjudication (portable)

> 这一层替代了旧版 `DOFE_LLM_CMD` 子进程裁决。区别只有一个但很关键：**裁决发生在
> 用户眼前的侧栏里，Agent 的每一条结论都要过服务端的 ADR-0002 硬门。** 你不再
> 是"最后一道关"，你只是"提出意见的人"——能不能入库由脚本复核决定。

本技能只做三件事：**读批次 → 逐条给结论 → 提交**。不下载 PDF，不改文献库，不改
任何本地文件。

## Runtime contract (read this first)

Everything below comes from environment variables the desktop app injects into the
embedded terminal. No absolute path belongs in this file: the same instructions must
work from a repo checkout, from `dist/`, and from a USB root.

| Variable | Meaning | Fallback when unset |
| --- | --- | --- |
| `LITMAN_PORTABLE_ROOT` | the portable root that owns `data/`, `config/`, `staging_discovery/` | current working directory |
| `LITMAN_CLI` | the CLI executable to drive | `<portable_root>/litman-cli.exe` |
| `LITMAN_DISCOVERY_DIR` | where `adjudicate_request.json` / `adjudicate_result.json` live | `<portable_root>/staging_discovery` |

**Use these three variables and nothing else.** MCP always comes first: when the
`litman` server is connected, ``litman_get_adjudication_batch`` and
``litman_submit_adjudication`` take structured arguments and need no shell at all.
The CLI form below is the *fallback*, and it must always be written like this
(PowerShell, because that is the shell the side panel gives you):

```powershell
& $env:LITMAN_CLI adjudicate-show --portable-root $env:LITMAN_PORTABLE_ROOT --batch-id <batch_id> --json
& $env:LITMAN_CLI adjudicate-submit --portable-root $env:LITMAN_PORTABLE_ROOT --file <path> --batch-id <batch_id> --json
```

Two rules that exist because both failures actually happened:

1. **Never search other drives for `litman-cli.exe`.** ``Get-ChildItem -Recurse`` over
   `D:`/`E:`/`F:` finds an old copy from a previous install, and that copy points at a
   *different* portable root — so it reports "no batch" while the real batch sits in
   `$env:LITMAN_DISCOVERY_DIR`. If `$env:LITMAN_CLI` is empty, fall back to
   `<portable_root>/litman-cli.exe`; nothing else.
2. **Never omit `--portable-root`.** Without it the CLI guesses its own default root
   (usually the directory it happens to live in), which is the same wrong-root failure
   with a different symptom.

The batch file itself is `<LITMAN_DISCOVERY_DIR>/adjudicate_request.json`; the prompt
you were handed carries the exact `request_path`, so read that path rather than
reconstructing it.

---

## 1. 什么时候用

用户在「发现与导入」里点了 **侧栏 Agent 裁决**（或打开了"解析后自动唤起侧栏裁决"），
脚本会写好 `lm.adjudicate_request.v1` 并把提示词送到侧栏。提示词里带着 `batch_id`。
看到这类提示、或用户说"这批引文帮我核实一下"，就用本技能。

批次只装**待核实**的条目（`confirmation_status` 为 `review` / `not_found`）。
`confirmed` 的条目不会出现在这里——它们已经有权威 DOI 了。

---

## 2. 先读批次

**MCP 优先**（桌面端已接入 MCP 时）：

```
litman_get_adjudication_batch(batch_id="<提示词里的 batch_id>", limit=25, offset=0)
```

**没有 MCP 时走 CLI**（便携 EXE 与源码运行都适用）：

```powershell
& $env:LITMAN_CLI adjudicate-show --portable-root $env:LITMAN_PORTABLE_ROOT --batch-id <batch_id> --limit 25 --json
```

`--portable-root` 一律显式传 `$env:LITMAN_PORTABLE_ROOT`，不要自己编路径、也不要
省略它让 CLI 去猜默认根。翻页用 `--offset`，一次最多 50 条。

**这两条都不可用时**：直接读 `<LITMAN_DISCOVERY_DIR>/adjudicate_request.json`
（提示词里带着它的 `request_path`），它的 schema 就是
`lm.adjudicate_request.v1`，结构和下面的返回值一模一样。但**提交时仍然必须走 MCP
或 CLI**——手工写 `adjudicate_result.json` 会被服务端发现 `validated != true` 并
整份重新校验，白写。

每条的字段：

| 字段 | 含义 |
| --- | --- |
| `row_id` | 这一条的稳定 id，提交时必须原样带回 |
| `mode` | `decide`（有真实候选，从里面挑一个）/ `recover`（没有候选，自己找） |
| `confirmation_status` | 当前状态：`review` / `not_found` |
| `raw_citation` | 原文里那条引文的原貌，最重要的一手证据 |
| `parsed` | 脚本解析出的书目字段（`title` / `authors` / `year` / `journal` / `volume` / `pages` / `kind`） |
| `script_note` | 脚本的自我怀疑说明，往往直接指出哪里错了 |
| `candidates[]` | **真实候选白名单**，每条含 `doi` / `title` / `authors` / `year` / `venue` / `volume` / `pages` / `abstract` / `title_score` / `author_ok` / `year_gap` |
| `anchors`（批次级） | 库里已确认的题名，用来判断"这条是不是同一篇" |

`candidates` 是白名单，不是"参考列表"：`mode=decide` 的条目**只能**从里面选 DOI。

---

## 3. 两条硬门（ADR-0002，服务端强制）

### Class A — `mode=decide`：从候选择一

1. 只能选 `candidates[]` 里出现过的 DOI。**从别处搜来的、自己拼的、把原文里的
   DOI 直接搬过来的，一律会被拦截**（`DOI 不在真实候选列表中，已拦截`）。
2. 逐字段比对 `raw_citation` / `parsed` 与候选：题名、作者、年份、刊名、卷、起始页。
   题名与卷页年份全对、只是作者写法不同（缩写、音译、顺序）→ 可以选。
3. 候选的作者**明确不一致**时（`author_ok: false`），只有三项**同时**成立才允许推翻：

   ```
   题名相似度 >= 0.98   且   年份差 == 0   且   卷号/起始页一致
   ```

   缺一项就是 `blocked`（`模型选择了作者不一致的候选，但题名/卷页/年份三项未同时一致，已拦截`）。
   这不是"建议"，是 `override_allowed()` 的代码——不要试着绕过，也不要写一段
   reason 解释"其实可以算一致"，服务端不看你的解释。
4. 一个都不像 → `doi: null` + `verdict` 自然落到 `rejected`，reason 写清冲突在哪
   （"候选 2 题名一致但年份差 3"比"都不匹配"有用得多）。

### Class B — `mode=recover`：没有候选，自己找

1. 先按 `raw_citation` + `parsed` **修好书目字段**。绝大多数 `not_found` 是解析错
   （题名截断、年份串到卷号、作者进了标题），不是这篇论文不存在。
2. 再用真实检索确认：Crossref 优先，OpenAlex 兜底，生命科学可加 Europe PMC。
3. 只有注册机构**实际返回了这条 DOI 的书目记录**，这个 DOI 才算存在。返回 404、
   返回空壳、超时、只有 DOI 没有题名——都等于查不到，结果是 `blocked`
   （`注册机构无法核验该 DOI，已拦截`）。
4. **绝不猜。** 不要按 DOI 编号规律推（`10.1016/j.xxxx.2020.01.001` 这种拼接是
   编造），不要拿"看起来很像"的另一篇顶上，不要把搜索结果里的第一条当答案。
   找不到就 `doi: null`，让这条留在待处理清单里——那是诚实的结果，不是失败。
5. Class B 采纳后，入库的书目字段**只认注册机构返回的那一份**，你在 `reason` 里
   写的任何字段都不会被采用。

### 两条都适用

- `doi` 传 `null` / `""` / `"null"` / `"N/A"` 一律视为"没有结论" → `rejected`。
- 同一 `row_id` 重复提交：第一条算数，后面的忽略（`ignored`）。
- 提交以前的任何一行字，用户都能在结果栏里看到。写人话，不要写 `ok` / `done`。

---

## 4. 提交

**MCP：**

```
litman_submit_adjudication(batch_id="<batch_id>", decisions=[
  {"row_id": "r0001", "doi": "10.1038/nature14539", "reason": "题名/作者/年份/卷页四项一致", "confidence": 0.97},
  {"row_id": "r0002", "doi": null, "reason": "三条候选的年份都差 2 年以上，判为不同著作", "confidence": 0.9}
])
```

**CLI：** 把同样的 `{"decisions": [...]}` 写成文件再提交：

```powershell
& $env:LITMAN_CLI adjudicate-submit --portable-root $env:LITMAN_PORTABLE_ROOT --file decisions.json --batch-id <batch_id> --json
```

`--offline` 会关掉注册机构联网核验，此时所有 Class B 条目必然 `blocked`；只在明确
要求断网时使用。

返回：`{ok, batch_id, result_path, summary, decisions[]}`。

```
summary = {total, decided, confirmed, recovered, rejected, blocked, ignored}
```

`decisions[]` 里每条带 `verdict`（`confirmed` / `rejected` / `blocked`）、`doi`、
`override_used`、`recovered`、`metadata`、`reason`。`metadata` 才是将来入库的那份
书目——`confirmed` 时直接来自候选或注册机构。

**一次有用的提交 = 每一条待核实条目都有结论。** 只提交一半，剩下的会留在结果栏里
等下一次；用户看到的"确认 X · 恢复 Y · 拒绝 Z · 拦截 W"必须能对上你的决定。

---

## 5. 结果怎么回到界面

提交成功后脚本把 `lm.adjudicate_result.v1` 落盘，前端每 2.5 秒轮询一次，出现摘要条：

```
Agent 已裁决：确认 X · 恢复 Y · 拒绝 Z · 拦截 W   [应用到列表]  [忽略]
```

点"应用到列表"时只有 `confirmed` 的行会写进列表（`confirmation_status:
"confirmed"`、`decided_by: "llm"`、`tier: "B"`），`blocked` / `rejected` 原样留着
并附 `adjudication_reason`，用户仍可撤销。**所以：`blocked` 不是"你错了"，它只是
"这条没过门"，如实报告比硬凑一个 DOI 有用。**

---

## 6. 硬性禁止

- 不修改本地文件（唯一例外：你为 `adjudicate-submit --file` 写的那个 decisions 文件）。
- 不下载 PDF、不碰文献库、不调用 `apply` / 归档 / 删除类工具。
- 不把 `candidates` 里没有的 DOI 写进 `decide` 条目。
- 不在 `reason` 里粘贴整段摘要或原文；一句话说清依据即可（≤ 300 字）。
- 不因为"批次太大"就跳过条目、也不虚构 `row_id` 来凑数（会被记进 `ignored`）。
- **不到别的盘符或备份目录里搜 `litman-cli.exe`**。`$env:LITMAN_CLI` 空着就用
  `<LITMAN_PORTABLE_ROOT>/litman-cli.exe`；搜出来的旧副本连着另一个便携根，会让
  "没有批次"这种假故障看起来像真的。
- **不省略 `--portable-root`**，也不把它写成猜出来的路径：一律
  `$env:LITMAN_PORTABLE_ROOT`。

---

## 7. 出错时

| 现象 | 处理 |
| --- | --- |
| `E_ADJUDICATE_REQUEST` 裁决请求不存在 | 用户还没点"侧栏 Agent 裁决"（或换了便携根）。请用户先点，不要自己造批次。 |
| `E_ADJUDICATE_BATCH` batch_id 不匹配 | 批次已被新一次发现覆盖。重新 `adjudicate-show` 拿当前 batch_id。 |
| `E_ADJUDICATE_JSON` / `E_ADJUDICATE_SCHEMA` | 你的 decisions 文件不是合法 JSON 或根节点不是对象。 |
| `E_ADJUDICATE_DECISIONS` | `decisions` 不是数组。 |
| 大量 `blocked` | 先看 reason：白名单外的 DOI、超时的注册机构、形状不合法的 DOI。按第 3 节重做，别重试同样的值。 |
| `E_DB_BUSY` | 桌面端正在写库。等几秒重试一次；仍失败就告知用户，不要循环重试。 |

---

## 8. 最小完整流程

```
1. litman_get_adjudication_batch(batch_id="adj-20261208T151516Z-7dcfe7")
   → 2 条：r0001（decide，1 个候选）、r0002（recover，无候选）
2. 逐条判断：
   r0001 题名/作者/年份/卷页全部一致            → doi=10.1038/nature14539
   r0002 检索 Crossref 无记录，OpenAlex 也无     → doi=null，reason 写清查过哪两个源
3. litman_submit_adjudication(batch_id="adj-20261208T151516Z-7dcfe7", decisions=[...])
   → summary: total=2 confirmed=1 rejected=1 blocked=0
4. 向用户复述：确认 1 条（附 DOI），1 条没有真实 DOI 留待人工。
```

零 MCP 环境的等价写法：

```powershell
& $env:LITMAN_CLI adjudicate-show --portable-root $env:LITMAN_PORTABLE_ROOT --batch-id adj-20261208T151516Z-7dcfe7 --json
& $env:LITMAN_CLI adjudicate-submit --portable-root $env:LITMAN_PORTABLE_ROOT --file decisions.json --batch-id adj-20261208T151516Z-7dcfe7 --json
```
