# A-32 真实公开 OA 端到端实测报告

**日期：** 2026-11-27
**脚本：** `tools/verify_live_oa_a32.py --execute`
**结论：** **`COVERED_LIVE_BOUNDED`** —— 2 条固定公开 OA DOI 经 Mihomo 通道完成端到端（限定范围见 §7）

---

## 1. 第一轮故障与根因（保留作工程记录）

第一轮实测（提交 `e85ee55`）两条 DOI 均返回 `INVALID_RESPONSE`，0 候选，未进入下载。当轮未追加请求取证，只记录了现象。

**根因（单位错误，生产 Bug）：**
`sources.py::HttpTransport.get` 把耗时以**毫秒**写入 `oa_discovery.Response.elapsed_ticks`：

```python
int((time.monotonic() - started) * 1000)   # 例如 2500
```

但冻结契约 `oa_discovery.py:253` 要求 `1 <= elapsed_ticks <= 512`，单位为**秒**（`Budget.elapsed_ticks` 默认 32）。任何耗时 > 512 ms 的真实外网响应在解析 JSON **之前**就被判为非法 → `INVALID_RESPONSE`。

这解释了为什么本地 `127.0.0.1` 测试全绿（均在毫秒级），而真实网络必挂。

**修复：**

```python
ticks = max(1, min(512, math.ceil(time.monotonic() - started)))
```

同时补：请求头 `Accept-Encoding: identity`（避免网关返回未解压字节）、候选排序（`oa_pdf` 优先于 `oa_landing`）、`SourceResult` 携带 `work_id/title/year/http_status`。

**离线回归：** `tests/test_m5b_closing_gaps.py::OpenAlexTicksRegression` —— 用 `mock` 把单调时钟推进 2.5 s，断言 `elapsed_ticks == 3`（不是 2500），并验证该响应仍能产出 `CANDIDATES` 与 `DOI_MISMATCH`。

---

## 2. 通道预检（只读）

| 项 | 观测 |
|---|---|
| Windows 接口 42 | 存在（LUID `14918723538255872`） |
| 实际出站 | 本地代理 `127.0.0.1:55804`（Mihomo 混合端口） |
| TLS | 开启（urllib 默认 context，未降级） |
| API 密钥 | 未使用 |
| 请求预算 | 2 次元数据 GET（各 1 次）、PDF 候选 ≤3、单文件 ≤20 MiB |

## 3. 两条 DOI 的结果

| DOI | 来源链结论 | HTTP | 候选 | 耗时 |
|---|---|---|---:|---:|
| `10.7717/peerj.4375`（正例） | `CANDIDATES` | 200 | **6** | 2.84 s |
| `10.48550/arxiv.1102.1523`（反例） | `DOI_MISMATCH` | 200 | **0** | 5.41 s |

反例轨迹：`scihub → SKIPPED_DISABLED` → `openalex → DOI_MISMATCH (200)` → `generic_open_pdf → NO_CANDIDATE`。
**`mismatch_as_expected = true`**：OpenAlex 合并记录返回主 DOI `10.1109/mcse.2011.37`，与请求 DOI 不同，正确发布 0 候选。

## 4. 公开 PDF 下载尝试（正例，最多 3 个）

| # | 候选类型 | 域名（脱敏后） | 结果 | 字节 | 耗时 |
|---|---|---|---|---:|---:|
| 1 | `oa_pdf` | `pmc.ncbi.nlm.nih.gov/articles/PMC5815332/pdf/` | `TRANSPORT_ERROR` | 0 | 7.27 s |
| 2 | `oa_pdf` | `umontreal.scholaris.ca/bitstreams/…/download` | **`DOWNLOADED`（200）** | **2,433,346** | 23.39 s |

第 1 个候选（PMC）连接层失败，按规则切到下一个公开候选；第 2 个成功。**未尝试绕过任何验证码/付费墙/登录。**

## 5. 校验与归档

| 环节 | 结果 |
|---|---|
| M3 技术门禁 | `status = OK`，**23 页**逐页渲染通过 |
| M3 身份门禁 | `MATCHED_BY_DOI`（PDF 内含 DOI 文本） |
| 最终裁决 | **`VERIFIED`** |
| SHA-256 | `0e029360ee1ae53e8bcec7dfd0fa55196e52322d25ed491ca38e0258f2807bf8` |
| M4 归档路径 | `Va/Valley - 2018 - The state of OA a large-scale analysis of the prevalence and impact of Open Access articles.pdf` |
| 分类目录 | `Va`（第一作者姓氏前两字符） |
| 旧备份 | `old_backup_kept = false` |
| `job_items.state` | **`SUCCESS`** |

**元数据来源（未捏造）：** 标题/年份来自 OpenAlex；作者来自 PDF 文档自带元数据字段 `author = "River Valley"`，取姓氏 `Valley`。

> 诚实注记：`River Valley` 是排版商（River Valley Technologies），不是论文作者（Archambault 等）。程序按「PDF 自带元数据」取值，没有编造，但这个字段本身不可靠。这说明**自动命名依赖 PDF 元数据质量**；M4 的命名在真实数据上会受此影响——不是 bug，但值得后续加"元数据可信度"标记。

## 6. M5 导出核验

| 文件 | 内容 |
|---|---|
| `success_dois.txt` | `10.7717/peerj.4375` |
| `failed_dois.txt` | `10.48550/arxiv.1102.1523` |
| 反例是否进入成功清单 | **否**（`negative_excluded_from_success = true`） |

`job_items` 最终状态：`["SUCCESS", "PENDING"]` —— 正例 `SUCCESS`，反例停在 `PENDING`（从未下载），**没有任何条目被误标 SUCCESS**。

## 7. 限定与局限

| 项 | 说明 |
|---|---|
| 范围 | **仅 2 条固定公开 OA DOI**，经 Mihomo 本地代理 |
| 不代表 | 所有出版社、收费源、需登录/机构订阅的来源 |
| PMC 候选 | 连接层失败（`TRANSPORT_ERROR`），非策略拒绝；未深究原因 |
| 单次运行 | 未做多次抽样或稳定性统计 |
| 作者字段 | 见 §5 注记，PDF 元数据质量影响命名 |
| 请求数 | 2 次元数据 GET + 2 次 PDF 尝试，均在上限内 |

## 8. 复现

```powershell
cd E:\__Matters__\LiteratureManager
$env:PYTHONPATH = "src"
python -B tools/verify_live_oa_a32.py --execute
```
