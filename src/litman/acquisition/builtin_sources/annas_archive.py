"""Anna's Archive 内置 L2 源（Wave 39A）：``PLUGIN_MANIFEST`` + 适配器 + 工厂。

与 :mod:`litman.acquisition.builtin_sources.libgen` 同样的 L2 身份：恒排链尾、
``collect_candidates()`` 永不调用、唯一入口是 ``l1_exhausted=True`` 的那一次。

唯一多出来的一条：``ANNAS_ARCHIVE_SECRET_KEY`` 存在时走官方 Fast Download API，
此时它在 L2 里的顺序会被提到 ``libgen`` 之前（见 ``portable.last_resort_order``）。
key 由内核在发请求的那一刻从环境变量读，**不进配置、不进候选、不进日志**。
"""

from __future__ import annotations

from ..sources import LastResortShadowAdapter

PLUGIN_MANIFEST = {
    "api_version": 1,
    "name": "annas_archive",
    "display_name": "Anna's Archive (L2 最后备选)",
    "version": "1.0",
    "description": ("影子库最后备选（L2）：仅在 L1 合法渠道全部失败并留痕、且用户显式"
                    "打开 enable_shadow_library_fallback 之后检索镜像；有 "
                    "ANNAS_ARCHIVE_SECRET_KEY 时用官方 Fast Download API 换直链，"
                    "无 key 时只走慢速直链，命中人机验证即停手。"),
    "required_env": [],
    "optional_env": ["LITMAN_ANNAS_MIRRORS", "ANNAS_ARCHIVE_SECRET_KEY"],
    "homepage": "",
}


class AnnasArchiveShadowAdapter(LastResortShadowAdapter):
    """Anna's Archive 版 L2 适配器：门控与映射复用基类，只换内核。"""

    name = "annas_archive"

    def _mirrors_from_env(self) -> list:
        from ..shadow_annas import mirrors_from_env

        return mirrors_from_env()

    def _resolve(self, doi: str, isbn: str = ""):
        from ..shadow_annas import resolve_annas_candidates, secret_key_from_env

        pool, limiter = self._shared()
        return resolve_annas_candidates(
            doi, isbn, transport=self.transport, pool=pool, limiter=limiter,
            mirrors=self.mirrors, max_mirrors=self.max_mirrors, retries=self.retries,
            sleep=self.sleep, secret_key=secret_key_from_env())


def create_source(context=None):
    return AnnasArchiveShadowAdapter(enabled=False,
                                     transport=getattr(context, "transport", None))


__all__ = ["PLUGIN_MANIFEST", "AnnasArchiveShadowAdapter", "create_source"]
