"""失败码 → 人话（V2.1-T2 页签 4 直接展示）。

流水线里每一个 ``error_code`` 都是给机器看的：``FORBIDDEN``、``HTML_NOT_PDF``、
``NO_OA_CANDIDATE`` 放在界面上等于没说。这里只做一件事——把码翻成用户能照着
行动的一句话，并且**不臆造原因**：码里没写的信息，这里也不会编出来。

约定：解释里不出现 URL、邮箱、密钥，也不承诺"重试一定能成"。
"""

from __future__ import annotations

# 码 → (中文原因, 用户可采取的动作)。两条分开写，界面可以只显示前者。
ERROR_EXPLANATIONS = {
    "NO_SOURCE_AVAILABLE": (
        "所有检索源都没能给出候选（可能全部被跳过或响应异常）。",
        "检查网络与代理设置；确认已启用至少一个合法开放源。",
    ),
    "NO_OA_CANDIDATE": (
        "这篇文献没有查到合法的开放获取全文；出版商侧可能需要订阅。",
        "确认 DOI 是否正确；或在机构网络/图书馆订阅下手工补入后放入待归档区。",
    ),
    "NO_CANDIDATE": (
        "检索源没有返回任何可下载的候选链接。",
        "确认 DOI 正确；稍后重试或换用其它篇目来源。",
    ),
    "FORBIDDEN": (
        "对方站点拒绝了这次下载（403）。通常是出版商反爬或需要登录。",
        "不要反复重试同一链接；改用开放仓储镜像，或手工下载后放入待归档区。",
    ),
    "HTML_NOT_PDF": (
        "链接返回的是网页而不是 PDF（多为落地页或风控验证页）。",
        "已自动跳过该候选；若全部镜像都是网页，需要手工下载。",
    ),
    "TRANSPORT_ERROR": (
        "网络连接失败或中断，没有拿到任何数据。",
        "检查网络、代理与防火墙后重试。",
    ),
    "TIMEOUT": (
        "请求超时，对端在限定时间内没有响应。",
        "换网络环境或降低并发后重试。",
    ),
    "RATE_LIMITED": (
        "请求过于频繁，被对方临时限流（429）。",
        "等一段时间再跑；不要连续重试同一来源。",
    ),
    "SERVICE_UNAVAILABLE": (
        "对方服务暂时不可用（5xx）。",
        "稍后重试即可，通常不是配置问题。",
    ),
    "HTTP_202": (
        "对方返回 202（已受理但内容未就绪），没有可下载的 PDF。",
        "稍后再试；若持续出现说明该链接只是异步处理入口。",
    ),
    "HTTP_401": (
        "对方要求身份认证（401），本次请求未携带凭证。",
        "本工具不代登录；请通过机构订阅手工获取该篇。",
    ),
    "INVALID_PDF": (
        "下载到的文件不是有效 PDF，无法通过技术校验。",
        "换一个镜像来源重试；若都失败则需手工补入。",
    ),
    "NEED_REVIEW": (
        "下载成功但身份校验存疑（作者/标题/DOI 对不上），已拦下等人工核对。",
        "在审阅页确认是否同一篇文献；确认后再放行归档。",
    ),
    "E_AUTHOR_MISSING": (
        "缺少第一作者信息，无法建立可信的归档路径与身份证据。",
        "在书目记录里补齐第一作者后重跑该条。",
    ),
    "E_AUTHOR_INVALID": (
        "第一作者字段不是人名（多为误把 DOI 或编号当成作者）。",
        "删掉该字段或改成真实姓氏后重跑；系统不会据此建目录或文件名。",
    ),
    "E_EXISTING_DAMAGED": (
        "目标库里该 DOI 已有登记文件，但文件损坏或哈希漂移。",
        "需要一次性人工审批替换，系统不会自动覆盖。",
    ),
    "E_EXISTING_MISSING": (
        "登记在册的文件已不在磁盘上，无法建立替换计划。",
        "确认文件是否被移动或删除；必要时重新采集该篇。",
    ),
    "E_STOPPED": (
        "作业被用户停止，该条未开始或未完成。",
        "重新执行队列即可从剩余条目继续。",
    ),
    "E_PAUSED": (
        "作业已暂停，该条未开始。",
        "点「继续」后从该条接着跑。",
    ),
    "TEMP_BUDGET_EXCEEDED": (
        "临时目录占用超出预算，下载被中止。",
        "清理临时目录或调大临时空间预算后重试。",
    ),
    "BLOCKED_PERMISSION": (
        "该来源没有参与本次检索（未启用，或影子库还没等到你确认）。",
        "先走 L1 合法渠道：期刊 OA 页面 / 预印本 / 聚合 API / 图书馆订阅 / 馆际互借与 NSTL。",
    ),
    "E_SHADOW_RISK_ACK_REQUIRED": (
        "开关 enable_shadow_library_fallback 默认关闭，打开前必须先确认风险告知（ADR-0005）。",
        "先跑完 L1 合法渠道并记录每条失败原因，再带 --acknowledge-risk 重新执行；程序不会自动抓取。",
    ),
    "SKIPPED_NO_EMAIL": (
        "该来源需要联系邮箱才能合规调用，当前未配置，已跳过。",
        "设置环境变量 UNPAYWALL_EMAIL 后重跑。",
    ),
    "SKIPPED_NO_KEY": (
        "该来源需要免费 API Key 才能调用，当前未配置，已跳过（未发起任何请求）。",
        "按需设置 CORE_API_KEY 或 BHL_API_KEY 后重跑；不配置也不影响其它来源。",
    ),
    "DOI_MISMATCH": (
        "来源返回的记录 DOI 与要查的不一致，已拒绝采信。",
        "检查 DOI 是否写错；不要强行使用该候选。",
    ),
    "E_SOURCE_LOOKUP": (
        "检索阶段抛出异常，未能得到候选列表。",
        "查看 logs/litman.log 中的异常类型；修好后重跑。",
    ),
    "E_DOWNLOAD": (
        "下载器内部异常，该候选未能完成传输。",
        "查看 logs/litman.log；换镜像重试。",
    ),
    "E_NO_SOURCE_CHAIN": (
        "未配置检索链或下载器（内部装配问题）。",
        "重启应用重新装配流水线。",
    ),
    "INVALID_RESPONSE": (
        "来源返回的内容不是可解析的 JSON。",
        "稍后重试；若持续出现说明接口有变更。",
    ),
    "NOT_FOUND": (
        "对方站点没有这个资源（404）。",
        "确认 DOI 正确；该链接可能已失效。",
    ),
}

# 已经成功、不需要"原因解释"的码：界面直接显示成功文案。
SUCCESS_CODES = {
    "SUCCESS": "已归档并完成双重校验。",
    "SUCCESS_EXISTING": "本库已有完好文件，未发起网络请求。",
    "SUCCESS_COPIED": "从其它学科库复制了已验证文件。",
    "DOWNLOADED": "文件已下载（尚未通过双重校验，还不是 SUCCESS）。",
    "QUEUED_OFFLINE": "离线模式：该条已入队，等联网后再跑。",
    "NEED_APPROVAL": "已生成一次性审批计划，等待人工确认。",
}


def explain_error_code(code: str) -> str:
    """把错误码翻成一句中文原因；未知码原样说明，绝不假装认识。"""
    key = str(code or "").strip()
    if not key:
        return "未提供错误码。"
    if key in SUCCESS_CODES:
        return SUCCESS_CODES[key]
    if key in ERROR_EXPLANATIONS:
        return ERROR_EXPLANATIONS[key][0]
    if key.startswith("HTTP_"):
        return "对方返回 HTTP %s，没有可用的 PDF 内容。" % key[5:]
    return "未识别的失败码（%s），详情见 logs/litman.log。" % key[:64]


def explain_error_code_with_action(code: str) -> str:
    """原因 + 建议动作，供需要在界面上给出下一步的场合使用。"""
    key = str(code or "").strip()
    reason = explain_error_code(key)
    action = ERROR_EXPLANATIONS.get(key, ("", ""))[1]
    return "%s 建议：%s" % (reason, action) if action else reason


__all__ = ["ERROR_EXPLANATIONS", "SUCCESS_CODES", "explain_error_code",
           "explain_error_code_with_action"]
