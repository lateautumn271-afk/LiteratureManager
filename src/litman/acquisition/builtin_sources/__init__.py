"""内置合法 OA 来源模块（V2.3-T1）。

每个内置来源都是一个**可拆卸模块**，与用户自定义插件遵循完全相同的标准：

* 模块级 ``PLUGIN_MANIFEST``（``api_version == 1``）
* 一个适配器类（``fetch(doi=..., target=..., batch_id=..., item_id=...)``）
* ``create_source(context)`` 工厂

`BUILTIN_NAMES` 的顺序就是默认装配顺序（先开放仓储、后聚合站与高风控出版商）。
"""

from __future__ import annotations

from . import (
    annas_archive,
    bhl,
    campus_direct,
    core_oa,
    elsevier_tdm,
    europepmc,
    internet_archive,
    libgen,
    ncpssd,
    openaire,
    openalex,
    openalex_content,
    pubscholar,
    semantic_scholar,
    unpaywall,
    wiley_tdm,
)

# 顺序即默认优先级：OpenAlex 官方托管 → PMC/机构库 → 免 Key 聚合 → 元数据源 →
# 需 Key 的补充源 → 公开档案 → 机构 TDM（V2.9，配额最贵，排最后）→ 中文公益平台
# （V4.0 Wave 36A，只在中文目标上工作，非中文零请求）→ 校园网直连（V3.0，零网络、
# 只在 OA 与机构 TDM 都没结果时才轮到它，因此恒排最末）。
BUILTIN_NAMES = ("openalex_content", "europepmc", "unpaywall", "openaire", "openalex",
                 "semantic_scholar", "core", "bhl", "internet_archive",
                 "wiley_tdm", "elsevier_tdm", "ncpssd", "pubscholar", "campus_direct")

BUILTIN_SPECS = (
    {"name": "openalex_content", "module": openalex_content,
     "adapter": openalex_content.OpenAlexContentAdapter},
    {"name": "europepmc", "module": europepmc,
     "adapter": europepmc.EuropePMCSourceAdapter},
    {"name": "unpaywall", "module": unpaywall,
     "adapter": unpaywall.UnpaywallSourceAdapter},
    {"name": "openaire", "module": openaire,
     "adapter": openaire.OpenAireOAAdapter},
    {"name": "openalex", "module": openalex,
     "adapter": openalex.OpenAlexSourceAdapter},
    {"name": "semantic_scholar", "module": semantic_scholar,
     "adapter": semantic_scholar.SemanticScholarOAAdapter},
    {"name": "core", "module": core_oa,
     "adapter": core_oa.CoreOAAdapter},
    {"name": "bhl", "module": bhl,
     "adapter": bhl.BhlOAAdapter},
    {"name": "internet_archive", "module": internet_archive,
     "adapter": internet_archive.InternetArchiveOAAdapter},
    {"name": "wiley_tdm", "module": wiley_tdm,
     "adapter": wiley_tdm.WileyTDMAdapter},
    {"name": "elsevier_tdm", "module": elsevier_tdm,
     "adapter": elsevier_tdm.ElsevierTDMAdapter},
    {"name": "ncpssd", "module": ncpssd, "adapter": ncpssd.NcpssdAdapter},
    {"name": "pubscholar", "module": pubscholar,
     "adapter": pubscholar.PubScholarAdapter},
    {"name": "campus_direct", "module": campus_direct,
     "adapter": campus_direct.CampusDirectAdapter},
)

_BY_NAME = {spec["name"]: spec for spec in BUILTIN_SPECS}

#: L2 最后备选的内置模块（Wave 39A）。**刻意不并进** :data:`BUILTIN_NAMES`：
#: 那张表的语义是"默认装配的 L1 合法渠道"，影子库混进去会让"内置源"这个身份
#: 自相矛盾（也会让 ``sources`` 页把它们当普通开关列出来）。它们在这里单独登记，
#: 由 ``source_registry.build_source_chain`` 按 ``portable.last_resort_order()``
#: 装配——顺序仍然只是"先试谁"，进门仍要过开关与 ``l1_exhausted`` 两道闸刀。
LAST_RESORT_SPECS = (
    {"name": "scihub", "module": None, "adapter": None},
    {"name": "libgen", "module": libgen, "adapter": libgen.LibgenShadowAdapter},
    {"name": "annas_archive", "module": annas_archive,
     "adapter": annas_archive.AnnasArchiveShadowAdapter},
)

_LAST_RESORT_BY_NAME = {spec["name"]: spec for spec in LAST_RESORT_SPECS}


def last_resort_spec_for(name: str) -> dict | None:
    return _LAST_RESORT_BY_NAME.get(str(name or "").strip().casefold())



def spec_for(name: str) -> dict | None:
    """按来源名取内置模块的装配描述；不是内置源时返回 ``None``。"""
    return _BY_NAME.get(str(name or "").strip().casefold())


def manifest_for(name: str) -> dict | None:
    spec = spec_for(name)
    return dict(spec["module"].PLUGIN_MANIFEST) if spec else None


__all__ = ["BUILTIN_NAMES", "BUILTIN_SPECS", "LAST_RESORT_SPECS",
           "last_resort_spec_for", "spec_for", "manifest_for"]
