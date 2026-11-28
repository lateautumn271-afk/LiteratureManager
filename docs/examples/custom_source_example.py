"""示例自定义来源模块：从**开放机构库**的 JSON 接口取 PDF 直链。

这个文件既可以直接被校验/导入，也是一份可照抄的模板：

    litman sources validate --file docs/examples/custom_source_example.py --json
    litman sources import   --portable-root D:\\LM-Portable \\
                            --file docs/examples/custom_source_example.py --json
    litman sources enable   --portable-root D:\\LM-Portable --name my_repo --json

它演示了这些约定：

* ``PLUGIN_MANIFEST`` 是**字面量**（列表页只静态读取它，不执行模块）；
* 推荐的 ``create_source(context)`` 工厂 + 适配器对象形态；
* 只读自己声明过的环境变量（``MY_REPO_BASE_URL``），读别的名字只会得到空串；
* DOI 逐字比对（大小写无关），对不上就返回 ``DOI_MISMATCH``，绝不硬塞候选；
* 只返回接口里明确给出的 ``http(s)`` + ``.pdf`` 直链，且先过 ``sanitize_url``。

它**不**下载文件、不碰数据库、不写归档，也不绕过任何付费墙。

配套的（假想）开放接口契约——换成你所在机构库的真实字段即可：

    GET {MY_REPO_BASE_URL}/records?doi=10.1234/abc
    → {"records": [
          {"doi": "10.1234/abc",
           "files": [{"url": "https://repo.example.org/bitstream/1/paper.pdf"}]}
       ]}
"""

from __future__ import annotations

import urllib.parse

from litman.acquisition.sources import SourceResult

PLUGIN_MANIFEST = {
    "api_version": 1,
    "name": "my_repo",
    "display_name": "我的机构库（示例）",
    "version": "1.0",
    "description": "从开放机构库 JSON 接口按 DOI 取 PDF 直链（示例模板，需自备接口）。",
    # 这个模块不需要任何密钥；只声明一个可选的接口地址覆盖项。
    "required_env": [],
    "optional_env": ["MY_REPO_BASE_URL"],
    "homepage": "https://example.org/repository",
}

# 未配置 MY_REPO_BASE_URL 时使用的默认接口地址（换成你的机构库即可）。
DEFAULT_BASE_URL = "https://repo.example.org/api"


class OpenRepositoryAdapter:
    """只做一件事：把 DOI 换成该机构库里的 PDF 直链。"""

    name = PLUGIN_MANIFEST["name"]

    def __init__(self, context) -> None:
        self.context = context
        base = context.env("MY_REPO_BASE_URL") or DEFAULT_BASE_URL
        self.base_url = base.rstrip("/")

    def fetch(self, *, doi, target="A", batch_id=None, item_id="0"):
        if not doi:
            return SourceResult(self.name, "NO_OA_CANDIDATE", [], "DOI 为空")

        url = "%s/records?doi=%s" % (self.base_url,
                                     urllib.parse.quote(doi, safe=""))
        payload, error, status = self.context.get_json(url)
        if error:
            # 如实返回错误码：主程序会记录这次尝试并继续问下一个源。
            return SourceResult(self.name, error, [], "机构库请求失败",
                                http_status=status)
        if not isinstance(payload, dict):
            return SourceResult(self.name, "INVALID_RESPONSE", [], "返回不是 JSON 对象")

        rows = []
        for record in payload.get("records") or []:
            if not isinstance(record, dict):
                continue
            record_doi = str(record.get("doi") or "").strip()
            # 大小写无关、逐字一致才采信：前缀相同的两篇论文不是同一篇。
            if record_doi.casefold() != doi.casefold():
                continue
            for item in record.get("files") or []:
                if not isinstance(item, dict):
                    continue
                link = str(item.get("url") or "").strip()
                if not link.startswith(("http://", "https://")):
                    continue
                if not urllib.parse.urlsplit(link).path.lower().endswith(".pdf"):
                    continue        # 落地页不是 PDF，交给别的源去试
                rows.append({"url": self.context.sanitize_url(link),
                             "note": "repo_pdf"})

        if not rows:
            return SourceResult(self.name, "NO_OA_CANDIDATE", [], "机构库无公开 PDF")
        return SourceResult(self.name, "CANDIDATES", rows)


def create_source(context):
    """标准工厂：把上下文交给适配器（这里不做任何联网或写盘）。"""
    return OpenRepositoryAdapter(context)
