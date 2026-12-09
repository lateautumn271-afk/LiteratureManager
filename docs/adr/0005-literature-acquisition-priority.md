# ADR 0005 — 文献获取的两级优先级：合法渠道优先，影子库兜底

- 状态：已接受（v3：L2 解析内核已落地，双重门控 + 零 TLS 降级；见「实现状态」）
- 日期：2026-12-09
- 取代：ADR 0004 第 8 条中「`scihub` 永不参与」的**策略结论**（该条描述的
  其余机制（保留名、装配位置）仍然有效；`SciHubPolicyStubAdapter` 与 `E_POLICY_LOCKED`
  已按本 ADR 换成 `LastResortShadowAdapter` 与 `E_SHADOW_RISK_ACK_REQUIRED`）
- 相关：`AGENTS.md` §1.2、`docs/配置与维护.md` §2、`docs/SOURCE_PLUGIN_SPEC.md` §1.1

## 背景

旧策略把 `scihub` 写成「永久策略锁」，等于把「这套软件永远拿不到」当成结论。真实场景
不是这样：一篇文献可能在合法渠道里存在，只是要按对的顺序去找——期刊自己的 OA 页面、
预印本、机构库、图书馆订阅、馆际互借、NSTL。旧写法没有描述这个顺序，只描述了一个禁令，
结果是「遇到付费墙就放弃」，而用户会绕过软件自己在浏览器里做完剩下的部分。

需求其实是**顺序**而不是**禁令**：先把合法渠道穷尽，再谈非常规渠道。

## 决定

**这四条规则优先级最高，压过任何检索、下载任务。**

### 1. 默认状态：只跑 L1

仅执行 L1 合法渠道：OA 页面、预印本库（arXiv、bioRxiv、medRxiv、ChinaXiv、SSRN）、
机构库与作者主页（绿色 OA）、校园数据库与机构订阅、Unpaywall、OpenAlex、欧洲 PMC /
OpenAIRE / Semantic Scholar / CORE / BHL、NSTL、馆际互借。

**不调用任何影子库下载逻辑。**

### 2. 唯一开关：`enable_shadow_library_fallback`

`settings.json` 里的布尔值，默认 `false`。

| 状态 | 行为 |
|---|---|
| 关闭（默认） | 影子库相关逻辑完全禁用，不做任何尝试；链装配时 `LastResortShadowAdapter.enabled=False`，只留一条 `SKIPPED_DISABLED` |
| 由用户手动开启 | **流程顺序不变**：必须依次跑完全部 L1 合法获取流程、把每一条失败原因写进 `source_attempts`，确认全部无法获取之后，才走影子库下载备选链路 |

开关打开只是「允许尝试」，**不是「立刻尝试」**。真正发起镜像解析还要第二道门控：
`SourceChain.collect_last_resort_candidates(..., l1_exhausted=True)`——调用方必须明示
「L1 已全部跑完并留痕」。`l1_exhausted=False` 时立即返回
`SKIPPED_L1_NOT_EXHAUSTED`，零请求。

`SourceChain` 把 L2 恒排链尾——`source_order` 只能调整 L1 内部的先后，不能把兜底源提到
合法渠道前面。`collect_candidates()`（L1 聚合）**永不把 L2 放进并行扇出列表**：开启时在
trail 里记 `DEFERRED_UNTIL_L1_EXHAUSTED`，关闭时记 `SKIPPED_DISABLED`。

### 3. 开关开启前：强制输出风险告知

`SHADOW_FALLBACK_RISK_NOTICE`（`portable.py`，单一常量，逐字输出，不许改写成软话术）：
影子库资源未经版权许可，存在法律、安全风险，开启即代表使用者自行承担全部后果。

没有 `acknowledge_risk` 就返回 `E_SHADOW_RISK_ACK_REQUIRED`，并把告知全文与 L1 六步一起
带回；CLI 用 `--acknowledge-risk`，界面先弹告知再问一句。

### 4. 禁止行为

开关未打开时，**不得自动接入 SciHubDownloader 逻辑**。`_vendor/scihub_dl` 目前唯一的
合法用途是 `intake/doi.py` 的 DOI 归一化；任何第二处导入都等于把下载路径接了进来
（`tests/test_v23_source_plugins.py` 与 `tests/test_v4_wave30_shadow_scihub.py` 各有一条
契约测试专门钉这件事）。

另外四条同样不可协商：

- **不绕过人机验证**：命中验证码立即停止对该镜像的尝试、给镜像记过、返回
  `CAPTCHA_REQUIRED`，由人工在自己的浏览器里处理。
- **不降级 TLS 校验**：L2 复用 `HttpTransport` / `KeepAlivePool`（`ssl.create_default_context()`）。
  镜像证书过期/自签名只会被分类为 `tls_cert` 硬故障并熔断，换下一个健康镜像。
- **不开放给 MCP**：`run_oa_download` 先克隆配置并强制
  `enable_shadow_library_fallback=False` 再执行；工具列表仍是 14 个，
  `FORBIDDEN_TOOL_HINTS` 不变。
- **不并行提前触发 L2**：`collect_candidates()` 只查 L1，L2 另走
  `collect_last_resort_candidates()`。

### 实现状态

| 位置 | 现在是什么 |
|---|---|
| `portable.py` | `enable_shadow_library_fallback: bool = False`（to_dict/from_dict 往返）；旧配置里 `enabled_custom_sources` 含 `scihub` 时自动迁移成开关 |
| `source_registry.set_source_enabled(..., acknowledge_risk=)` | 缺确认 → `E_SHADOW_RISK_ACK_REQUIRED` + 风险告知 + L1 六步；带确认 → 置位开关 |
| CLI | `litman sources enable --name scihub --acknowledge-risk`（风险告知同时写 stderr） |
| 界面 | 设置页开关可点，先弹风险告知；列表标 `kind=last_resort`、`last_resort=true` |
| `acquisition/shadow_scihub.py`（新增） | 纯标准库解析内核：11 个默认镜像 + `SCIHUB_MIRRORS` 覆盖、`MirrorPool`（硬故障一次熔断 / 软故障阈值 2 / 指数冷却 90s→600s / 单飞半开）、`RateLimiter`（锁内占片、锁外 sleep）、6 条链接提取与打分、`classify_page`（英俄双语未收录标记）、`classify_error`（dns/tls_cert/tls/timeout/conn_refused/conn_reset/http_4xx/http_5xx/other）、`resolve_scihub_candidates()` |
| `LastResortShadowAdapter` | 三重门控：`enabled=False` → `SKIPPED_DISABLED`；`l1_exhausted=False` → `NO_CANDIDATE`+`skipped`；无 `transport`/无 DOI → `NO_CANDIDATE`。满足三条件才解析，映射为 `CANDIDATES` / `NOT_FOUND` / `CAPTCHA_REQUIRED` / `NO_CANDIDATE` / `TRANSPORT_ERROR` |
| `SourceChain` | `has_enabled_last_resort` 只读属性；`collect_last_resort_candidates(l1_exhausted=)` 是唯一 L2 入口；`run()` 走到 L2 时显式传 `l1_exhausted=True` |
| `pipeline/orchestrator.py` | 阶段 A（快车道）→ 阶段 B（全量 L1 + 逐镜像校验）→ 阶段 C（L2，独立子预算 `L2_MAX_MIRRORS=3`）。进阶段 C 前先把 L1 查源 trail 的失败补写进 `source_attempts`；开关关闭时完全不进阶段 C、不额外写任何行 |
| `acquisition/downloader.py` | `source == "scihub"` 的请求才换 `BROWSER_UA` 并补同源 `Referer`；L1 请求头逐字节不变，鉴权头仍按域隔离 |
| `mcp/tools.py` | `_l1_only_config()` 克隆配置并强制关开关（磁盘配置不受影响） |
| `source_sdk.RESERVED_SOURCE_NAMES` | 仍保留 `scihub`：同名自定义模块导入被拒 |
| MCP `FORBIDDEN_TOOL_HINTS` | 仍保留 `scihub`：自动化面不得出现 L2 工具 |

**没有做的事**：没有引入第三方向下加载器，没有搬运 v1.4.3 的 `oa.py` / `gui/` / `cli.py` /
`naming.py` / `metadata.py`，`_vendor/scihub_dl` 仍只服务 `intake/doi.py`；下载、校验、
归档仍全部走 `StreamDownloader` + `validate_candidate` + `archive_verified`。

## 理由

- **禁令不等于流程**。「不许用 X」不告诉用户「那该用什么」，新旧文档的区别就在这里。
- **顺序本身就是合规**：大多数「拿不到」是没找对地方，而不是真的不存在。把 L1 的六个
  次序写清楚，命中率提升主要发生在 L1 内部，而不是靠 L2。
- **把兜底写成有条件的**，比写成禁止更接近真实行为：用户不会因为软件写着「永久锁定」
  就真的不去别处拿，只会绕开软件，把过程变得不可见、不可审计。
- **L2 必须由人触发**，是唯一能同时满足「可用」与「不批量侵权」的形态。

## 权衡与代价

- **两步落地带来的中间态**：本次先改文字、再改代码，中间那段时间文档描述的是目标策略而
  构建物仍是锁定。代价已经付过，教训留给下次：策略与实现要么同一次改，要么在落点显式标注
  「实现状态」。
- **L2 的合规风险转移给使用者**：软件从「替你判断合法性」退到「按你的判断执行」。这条
  风险真实存在，写在 AGENTS.md 与 README 里，不藏在附注。
- **审计变难**：以前「不可能发生」，现在「可能发生但留痕」。需要在 `source_attempts` 里
  记清 L1 的失败原因，否则「确认无果」无法自证。
- **顺序维护成本**：L1 的渠道会变（接口改版、库订阅变更），这份表要跟着改。

## 被否决的方案

| 方案 | 为什么否掉 |
|---|---|
| 维持「永久锁定」不动 | 把「软件拿不到」当结论，用户绕开软件自己做，反而失去可审计性 |
| 用「每条文献逐次确认」代替总开关 | 逐条确认无法表达"我已经知道风险"这一层含义；开关 + 一次性风险告知才是用户真正要的心智模型 |
| 开关开启后把 L2 提到链首 | 顺序一变就等于默认走影子库，违反第 2 条；L2 必须恒排链尾 |
| 把 L2 放进自动下载链的默认顺序 | 批量巡库会把个别补救变成系统性侵权，且拖慢合法链路 |
| 只改代码、不改文档 | 用户看不到顺序，行为变了但没有解释，等于悄悄扩大能力边界 |
| 把 L2 写成「无条件的备选」 | 没有 L1 穷尽的前置条件，「备选」就退化成默认，越级无法判定 |
| 在 MCP 侧提供 L2 工具 | 自动化接口 + 非常规渠道 = 无法由人逐条确认，与本 ADR 第 2 条直接冲突 |
