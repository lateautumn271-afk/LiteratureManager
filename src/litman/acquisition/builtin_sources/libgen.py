"""LibGen 内置 L2 源（Wave 39A）：``PLUGIN_MANIFEST`` + 适配器 + 工厂。

它是**最后备选**，不是普通来源：``name`` 出现在 ``portable.LAST_RESORT_SOURCES``
里，因此 ``SourceChain`` 恒把它排在链尾、``collect_candidates()`` 永不调用它、
唯一入口是 ``collect_last_resort_candidates(..., l1_exhausted=True)``。适配器本身
还额外要求 ``enabled=True``（来自 ``enable_shadow_library_fallback``）。

本模块刻意**不进** ``builtin_sources.BUILTIN_NAMES``：那张表是 L1 合法渠道的装配
顺序，把影子库混进去会让"内置源"这个身份自相矛盾。它在
:data:`builtin_sources.LAST_RESORT_SPECS` 里单独登记。
"""

from __future__ import annotations

from ..sources import LastResortShadowAdapter

PLUGIN_MANIFEST = {
    "api_version": 1,
    "name": "libgen",
    "display_name": "LibGen (L2 最后备选)",
    "version": "1.0",
    "description": ("影子库最后备选（L2）：仅在 L1 合法渠道全部失败并留痕、且用户显式"
                    "打开 enable_shadow_library_fallback 之后解析镜像直链；命中验证码"
                    "即停手，绝不绕过。"),
    "required_env": [],
    "optional_env": ["LITMAN_LIBGEN_MIRRORS"],
    "homepage": "",
}


class LibgenShadowAdapter(LastResortShadowAdapter):
    """LibGen 版 L2 适配器：门控、映射、脱敏全部复用基类，只换内核。"""

    name = "libgen"

    def _mirrors_from_env(self) -> list:
        from ..shadow_libgen import mirrors_from_env

        return mirrors_from_env()

    def _resolve(self, doi: str, isbn: str = ""):
        from ..shadow_libgen import resolve_libgen_candidates

        pool, limiter = self._shared()
        return resolve_libgen_candidates(
            doi, isbn, transport=self.transport, pool=pool, limiter=limiter,
            mirrors=self.mirrors, max_mirrors=self.max_mirrors, retries=self.retries,
            sleep=self.sleep)


def create_source(context=None):
    """工厂：``enabled`` 由装配方（``build_source_chain``）按配置置位。"""
    return LibgenShadowAdapter(enabled=False, transport=getattr(context, "transport", None))


__all__ = ["PLUGIN_MANIFEST", "LibgenShadowAdapter", "create_source"]
