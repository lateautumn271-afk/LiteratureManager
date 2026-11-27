# A-32 真实公开 OA 端到端实测报告

**日期：** 2026-11-27
**脚本：** `tools/verify_live_oa_a32.py --execute`
**结论：** **`PARTIAL`** —— 在**元数据阶段**即被阻断，未进入下载/M3/M4/M5。
**请求计数：** 2 次元数据 GET（正例 1、反例 1），0 次 PDF 下载尝试。未超出授权上限。

---

## 1. Mihomo 通道预检（只读，未改任何系统设置）

| 项 | 观测值 |
|---|---|
| Windows 接口 42 是否存在 | **存在**（`ConvertInterfaceIndexToLuid` 返回 0，LUID `14918723538255872`） |
| 代理环境变量 | `HTTPS_PROXY` / `HTTP_PROXY` = `http://127.0.0.1:55804` |
| `NO_PROXY` | `127.0.0.1,localhost,::1` |
| TLS 校验 | **开启**（urllib 默认 context，未做任何降级） |
| API 密钥 | **未使用** |
| 解释器 / 平台 | Python 3.11.16 / `Windows-10-10.0.22631-SP0` |

实际出站路径：走本地代理端口 `127.0.0.1:55804`（Mihomo 混合端口），未直接绑定接口 42。

## 2. 两条 DOI 的真实结果

| DOI | 角色 | 来源链结论 | 候选数 | 耗时 |
|---|---|---|---:|---:|
| `10.7717/peerj.4375` | 正例 | `NO_SOURCE_AVAILABLE` | 0 | 2.14 s |
| `10.48550/arxiv.1102.1523` | 反例 | `NO_SOURCE_AVAILABLE` | 0 | 1.17 s |

### 来源链轨迹（两条完全相同）

```text
1. scihub           → SKIPPED_DISABLED          （默认禁用，未发起请求）
2. openalex         → INVALID_RESPONSE          （HTTP 响应不是可解析的 OpenAlex JSON）
3. generic_open_pdf → NO_CANDIDATE              （无注入 URL）
```

**关键事实：** 反例的 `DOI_MISMATCH` 预期**没有发生**——因为请求根本没走到「解析响应主 DOI」这一步。把这次结果写成「DOI_MISMATCH 已验证」会是造假，所以不写。

## 3. 未执行到的环节

| 环节 | 状态 | 原因 |
|---|---|---|
| 步骤 2 PDF 流式下载 | 未执行 | 0 个候选 URL |
| 步骤 3 M3 双重校验（逐页渲染 + 身份） | 未执行 | 无 PDF |
| 步骤 4 M4 归档（命名/分类/SUCCESS） | 未执行 | 未 VERIFIED |
| 步骤 5 M5 报告导出 | 未执行 | 无作业条目可导出 |

## 4. 阻断点分析（区分「远端拦截」与「本方缺陷」）

`INVALID_RESPONSE` 是 `oa_discovery.discover()` 对「响应体不是预期 JSON 结构」的判定。可能来源有三类：

1. 代理返回了 HTML 拦截/提示页（HTTP 200 但非 JSON）；
2. OpenAlex 返回了 JSON 错误对象（如缺少字段的错误信封）；
3. OpenAlex 侧策略变化（如要求 API key 或 `mailto`）。

**本次无法区分**：`oa_discovery` 只暴露结论码，未暴露 HTTP 状态与响应体前若干字节，而按授权上限（2 次元数据 GET）我已用尽，**没有追加第三次请求**去取证。

已为此补上能力（本次提交内，未发网络请求）：`SourceResult` 增加 `http_status` 字段，来源链轨迹现在记录 `http_status` 与 `detail`（截断 160 字符）。下一次运行可直接读出状态码。

## 5. 与「付费墙/下载被拦」无关

需要明确：本次失败**不是**被出版社拦截、也不是 PDF 下载受阻。链路在**元数据解析**就停了，PDF 候选数为 0。所以不能引用本报告说「公开 OA 下载不可用」。

## 6. 局限

| 局限 | 说明 |
|---|---|
| 仅 2 条固定 DOI | 不代表其他出版社/来源 |
| 单次运行 | 未做重试与多次抽样 |
| 通道单一 | 只走 `127.0.0.1:55804` 代理；未对比直连或 TUN 直出 |
| 无状态码取证 | 见 §4，受请求上限约束 |

## 7. 复现

```powershell
cd E:\__Matters__\LiteratureManager
$env:PYTHONPATH = "src"
python -B tools/verify_live_oa_a32.py              # dry-run，零请求
python -B tools/verify_live_oa_a32.py --execute    # 有界真实请求
```

## 8. 结论

- A-32 现状：**`PARTIAL`** —— 链路真实跑到「来源链调度 + 官方元数据查询」，在解析阶段失败。
- 已证实的部分：`scihub` 占位源被正确跳过（`SKIPPED_DISABLED`），未授权源不阻断流水线（A-32 的一半要求成立）。
- 未证实的部分：DOI 正例匹配、`DOI_MISMATCH` 反例、公开 PDF 下载、M3/M4/M5 全链路。
- 若要升级为 `COVERED_LIVE_BOUNDED`，需要一次带状态码取证的复跑授权（仍是 2 次元数据 GET + 至多 3 个 PDF 候选）。
