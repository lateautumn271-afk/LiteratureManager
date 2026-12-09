# 来源模块开发标准（Source Plugin Spec）v1

> 适用版本：LiteratureManager v2.3.0 及以后 · `api_version = 1`
> 本文是**唯一权威**的自定义下载来源开发规范。示例模块见
> `docs/examples/custom_source_example.py`，可直接用 `litman sources validate` 校验。

---

## 1. 这是什么，管到哪儿

阶段二（全文下载）的下载链由若干个**来源模块**组成。每个模块回答一个问题：
"这个 DOI 有没有一份合法的开放获取 PDF，链接在哪？"

模块只做这一件事：

- ✅ 产出候选 URL（以及一个简短 `note`，如 `repo_pdf` / `oa_pdf`）
- ❌ 不下载文件
- ❌ 不碰数据库、不碰文献库路径、不写归档
- ❌ 不判断"这篇能不能入库"——那是双重校验与审批闸门的事

```
你的模块 ──候选 URL──► 归一化/排序 ──► 流式下载 ──► 技术上可渲染?
                                              └──► 文献身份匹配? ──► 归档
```

### 1.1 安全红线（违反即拒绝加载）

1. **只走合法开放渠道**。不绕过付费墙、不代登录、不碰 CAPTCHA、不接 Sci-Hub。
2. **只产候选 URL**。链接必须能被 `sanitize_url()` 脱敏；`file://`、`ftp://`、
   `javascript:` 等协议一律被丢弃，只接受 `http` / `https`。
3. **密钥只从环境变量读，且必须事先声明**。`context.env("X")` 只有在你把 `X`
   写进 `required_env` / `optional_env` 后才返回值，其它变量名一律拿到空串。
4. **绝不硬编码密钥**。配置文件、候选 URL、日志、报告里都不允许出现凭证。
5. **`scihub` 是保留名**：同名自定义模块会被拒（`E_PLUGIN_NAME_RESERVED`）。它本身
   由 `enable_shadow_library_fallback` 开关控制（默认关闭，开启前强制风险告知），且只
   登记不抓取、不进默认自动下载链。

### 1.2 目录与加载模型

| 项 | 值 |
|---|---|
| 落盘位置 | `<便携根>/config/source_plugins/<name>.py`（单文件） |
| 顶层目录 | 仍是 7 个（`config/data/cache/logs/reports/backups/temp`），不新增 |
| 导入后状态 | **默认停用**；要参与下载链必须显式启用 |
| 未启用时 | **连模块顶层代码都不执行**（列表只静态读取清单） |
| 加载方式 | 冻结 EXE 内置 Python 3.11，用 `importlib.util.spec_from_file_location` 按文件路径加载 |
| 体积上限 | 512 KiB |

---

## 2. `PLUGIN_MANIFEST` 字段规范

模块顶层必须有一个**字面量**字典（不要用函数拼装，否则"仅查看列表"时读不到元数据）：

```python
PLUGIN_MANIFEST = {
    "api_version": 1,
    "name": "my_repo",
    "display_name": "我的机构库",
    "version": "1.0",
    "description": "从机构库开放 JSON 接口取 PDF 直链。",
    "required_env": [],
    "optional_env": ["MY_REPO_BASE_URL"],
    "homepage": "https://example.org",
}
```

| 字段 | 类型 | 必填 | 规则 |
|---|---|---|---|
| `api_version` | int | ✅ | 必须是 `1`（其它值直接 `E_PLUGIN_API_VERSION`） |
| `name` | str | ✅ | 正则 `^[a-z][a-z0-9_-]{1,39}$`；小写开头；同时是文件名与配置里的 ID |
| `display_name` | str | ✅ | 界面上显示的名字，非空 |
| `version` | str | ✅ | 你自己模块的版本号，非空（升级时便于排查） |
| `description` | str | ✅ | 一句话说明数据来源与限制，会显示在来源表里 |
| `required_env` | list[str] | ❌ | 缺任一变量则该源"配置启用但实际不生效" |
| `optional_env` | list[str] | ❌ | 可选配置；不声明就读不到（最小权限） |
| `homepage` | str | ❌ | 数据来源主页 |
| `default_enabled` | bool | ❌ | 仅内置源使用；自定义模块导入后**永远默认停用** |

**保留名**（不可占用）：`scihub`、`chain`、`unknown`、`generic_open_pdf`，
以及九个内置源名 `openalex_content / europepmc / unpaywall / openaire / openalex /
semantic_scholar / core / bhl / internet_archive`。

环境变量名必须匹配 `^[A-Z][A-Z0-9_]*$`，且不能同时出现在 `required_env` 与
`optional_env` 里。

---

## 3. 两种合法入口

### 3.1 标准工厂（推荐）

```python
def create_source(context):
    return MyAdapter(context)      # 返回对象必须有 fetch(...)
```

适配器对象的 `fetch` 签名（全部关键字参数）：

```python
def fetch(self, *, doi, target="A", batch_id=None, item_id="0"):
    ...
```

适合：需要在 `create_source` 里做一次性配置解析（例如读 base URL、决定分页大小），
或希望返回带 `detail` / `skipped` 的精细 `SourceResult`。

### 3.2 简写函数（轻量）

```python
def fetch(doi, context):
    return ["https://repo.example.org/1/paper.pdf"]
```

适合几十行的薄适配。返回值见下一节。

---

## 4. `SourceContext` API

`context` 是你能拿到的**全部**能力，没有数据库句柄、没有库路径、没有写盘 API。

| 方法 | 说明 |
|---|---|
| `context.get_json(url, *, headers=None, max_body=512*1024)` | 返回 `(payload, error_code, http_status)`；成功时 `error_code is None`。内部已限长、已处理 HTTP 错误 |
| `context.open_stream(url, headers=None)` | 原始流（需要非 JSON 响应时用），调用方负责关闭 |
| `context.env(name, default="")` | **只在白名单内**读取环境变量；未声明返回 `default` |
| `context.sanitize_url(url)` | 与主程序同一套脱敏（去掉 `api_key` / `token` / `email` 等参数） |
| `context.make_candidate(url, *, doi=None, note="oa_pdf")` | 便捷构造候选 |
| `context.proxy_url` | 用户配置的共享代理（只读；不要自己改全局代理） |

### 4.1 返回值规范

允许三种形态，运行时都会被统一包装、过滤、脱敏：

1. `SourceResult(name, code, candidates, detail=...)` —— 推荐；
2. `list[str]` —— 字符串 URL 列表；
3. `list[dict]` —— `{"url": "...", "note": "repo_pdf"}`。

无论返回哪种形态，**每一条**候选都会再次经过：

- 协议白名单（只留 `http` / `https`，且必须有主机名）；
- `sanitize_url()`（剥离凭证类查询参数）；
- 归一化（PMC 文章页 → Europe PMC PDF 直链、`arxiv.org/abs/` → `/pdf/`、
  BMC `/counter/pdf/` → `/content/pdf/` 等）。

### 4.2 标准错误码

| 码 | 什么时候用 |
|---|---|
| `CANDIDATES` | 找到候选 |
| `NO_OA_CANDIDATE` | 查到了记录，但没有开放获取全文 |
| `DOI_MISMATCH` | 返回记录的 DOI 与查询不一致（**必须**核对，见 5.1） |
| `NOT_FOUND` | 接口明确没有这条记录（404） |
| `RATE_LIMITED` | 429 |
| `FORBIDDEN` | 403（反爬/需要登录） |
| `SERVICE_UNAVAILABLE` | 5xx |
| `TRANSPORT_ERROR` | 连接失败/超时 |
| `SKIPPED_NO_KEY` / `SKIPPED_NO_EMAIL` | 缺 Key / 缺邮箱，主动跳过 |
| `SOURCE_ERROR` | 未预期异常（主程序会自动把插件异常转成这个码） |

主程序的失败判定会保留"信息量最高"的码，所以**如实返回**比"都返回失败"更有用。

---

## 5. 编写要点（踩过的坑）

### 5.1 DOI 必须逐字核对（大小写无关）

```python
if record.get("doi", "").casefold() != doi.casefold():
    return SourceResult("my_repo", "DOI_MISMATCH", [])
```

错配一份 PDF 比缺一篇更糟：它会以"成功"的姿态进入文献库。宽松包含匹配
（`doi in record_doi`）同样危险，前缀相同的两篇论文会被判成同一篇。

### 5.2 别把网页当 PDF

`.../articles/PMC123` 是落地页，`.../pdf/PMC123.pdf` 才是文件。返回落地页
只会让下载器拿回一个 HTML，然后浪费一次尝试。能自己归一化就归一化，
不能就检查路径是否以 `.pdf` 结尾。

### 5.3 不要吞异常

主程序会把任何未捕获异常变成 `SOURCE_ERROR` 并继续问下一个源。你**不需要**
在插件里包一层 `try/except` 把所有错误变成空列表——那样只会让"为什么没查到"
彻底消失。

### 5.4 只读取自己声明过的环境变量

```python
base = context.env("MY_REPO_BASE_URL")     # 只有声明过才拿得到
leaked = context.env("OPENALEX_API_KEY")   # 未声明 → 永远是空串
```

这是防止自定义模块窥探其它来源密钥的硬边界，不是建议。

### 5.5 冻结 EXE 里能 import 什么

- 标准库：全部可用（`json` / `urllib.parse` / `re` …）。
- 主程序模块：可用，例如
  `from litman.acquisition.sources import Candidate, SourceResult`、
  `from litman.acquisition.source_sdk import SourceContext`。
- 第三方库：**只有随 EXE 打包的那些**（`pymupdf` 等）。
  需要其它库时，请改用标准库实现，或告诉用户你的模块有额外依赖。

### 5.6 别在模块顶层做重活

导入时会执行顶层代码（校验/启用时）。不要在顶层发起网络请求、写文件、
读大文件——校验阶段 `create_source` 拿到的上下文是一个"断网"的哑传输，
任何联网尝试都会让校验失败。

---

## 6. 管理命令与界面

### 6.1 命令行

```powershell
# 只读校验：不写盘、不联网、不调用 fetch
litman sources validate --file D:\my_repo_source.py --json

# 导入到 <便携根>/config/source_plugins/（默认停用）
litman sources import --portable-root D:\LM-Portable --file D:\my_repo_source.py --json

# 启用 / 停用（scihub 需带 --acknowledge-risk，否则 E_SHADOW_RISK_ACK_REQUIRED）
litman sources enable  --portable-root D:\LM-Portable --name my_repo --json
litman sources disable --portable-root D:\LM-Portable --name my_repo --json

# 查看全部来源（内置 + L2 兜底 + 自定义）与"实际是否生效"
litman sources list --portable-root D:\LM-Portable --json

# 删除自定义模块（文件与配置引用一起清理）
litman sources remove --portable-root D:\LM-Portable --name my_repo --json
```

### 6.2 界面

页签 `5 设置` →「下载来源模块」卡片：

1. 表格列出 `来源 ID / 名称 / 类型 / 配置 / 实际生效 / 说明`；
2. 选中一行 →「启用选中来源」/「停用选中来源」/「移除自定义来源」；
3. 下方填入 `.py` 路径 →「校验模块（只读）」→「导入自定义模块（默认停用）」；
4. 「刷新来源列表」重新读取（只读，不改配置）。

「实际生效」列区分了三件事：**配置里启用**、**缺必需环境变量**、**加载错误**。
一个源"配置为启用但实际不生效"，通常就是少了 `required_env` 里的某个变量。

---

## 7. 离线测试写法

模块不联网也能测：`SourceContext` 的传输是可注入的。

```python
from litman.acquisition.source_sdk import SourceContext
from litman.acquisition import source_registry

def test_validate(tmp_path):
    plugin = tmp_path / "my_repo.py"
    plugin.write_text(open("docs/examples/custom_source_example.py", encoding="utf-8").read(),
                      encoding="utf-8")
    report = source_registry.validate_plugin_file(plugin)
    assert report["ok"], report["errors"]
```

要点：

- 校验阶段用 `_NullTransport`（任何联网尝试立刻失败），所以"校验通过"本身
  就证明了模块没有在校验期偷跑网络；
- 想测解析逻辑，直接构造 `SourceContext(fake_transport, allowed_env=..., source_name=...)`，
  fake transport 返回预置 JSON；
- **绝不要**在测试里连真实接口——一旦对方挂掉，测试就变成随机数。

---

## 8. 提交前自查清单

- [ ] `PLUGIN_MANIFEST` 是字面量，`api_version == 1`，`name` 合法且不撞保留名
- [ ] 环境变量全部声明，代码里只读声明过的名字，没有硬编码密钥
- [ ] DOI 逐字比对（大小写无关），不一致返回 `DOI_MISMATCH`
- [ ] 只返回 `http` / `https` 链接；没有把落地页当 PDF
- [ ] 顶层没有副作用（联网/写盘/耗时计算）
- [ ] `litman sources validate --file ... --json` 返回 `ok: true`
- [ ] 导入后**先停用**，需要时才启用；用户能一键停用/移除
