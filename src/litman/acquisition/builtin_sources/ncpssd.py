"""内置 L1 来源：国家哲学社会科学文献中心（NCPSSD）。

适配器本体在 :mod:`litman.acquisition.cn_oa`（与 PubScholar 共用一套中文检索
骨架）；这里只提供内置来源模块的标准三件套：``PLUGIN_MANIFEST`` + 适配器类 +
``create_source(context)``。
"""

from __future__ import annotations

from ..cn_oa import NcpssdAdapter

PLUGIN_MANIFEST = NcpssdAdapter.PLUGIN_MANIFEST

__all__ = ["NcpssdAdapter", "PLUGIN_MANIFEST", "create_source"]


def create_source(context):
    """按插件契约构造适配器：传输层来自 :class:`SourceContext`。"""
    return NcpssdAdapter(getattr(context, "transport", None),
                         proxy_url=getattr(context, "proxy_url", None))
