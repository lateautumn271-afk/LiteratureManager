"""内置 L1 来源：中科院 PubScholar 公益学术平台。

适配器本体在 :mod:`litman.acquisition.cn_oa`；这里只提供内置来源模块的标准三件套：
``PLUGIN_MANIFEST`` + 适配器类 + ``create_source(context)``。
"""

from __future__ import annotations

from ..cn_oa import PubScholarAdapter

PLUGIN_MANIFEST = PubScholarAdapter.PLUGIN_MANIFEST

__all__ = ["PubScholarAdapter", "PLUGIN_MANIFEST", "create_source"]


def create_source(context):
    """按插件契约构造适配器：传输层来自 :class:`SourceContext`。"""
    return PubScholarAdapter(getattr(context, "transport", None),
                             proxy_url=getattr(context, "proxy_url", None))
