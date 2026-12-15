"""知网（CNKI）确定性 CDP 引擎（V4.0 Wave 37A）。

三段能力，共用一个前提：**用户已经在校园网里的 Chrome 上打开了知网，并且已经
自己过了登录 / 机构认证**。本模块不碰登录、不碰验证码、不碰付费墙，只驱动那个
已经合法的标签页做"人本来会手动做的那几下点击"。

* :func:`capture_cnki_tab` —— 把当前知网检索结果页 / 详情页读成 ``BibRecord``
  并落进 ``DiscoverySessionStore``（能力 A）。
* :class:`CnkiEnrichManager` —— 对会话里缺元数据的中文条目做按需补查（能力 B）。
* :class:`CnkiStage3Manager` —— 对 Stage-3 未完成的中文条目逐条下 PDF、归档入库
  （能力 C）。

三条不可协商的边界：

1. **绝不绕过任何人机校验。** :func:`detect_cnki_block_signal` 只做识别：认出
   验证码 / 登录墙 / 限流 / 无权限就停下来，把原因交给界面，由人去点。没有任何
   "自动打码""自动登录""换个 UA 再试"的分支。
2. **绝不碰 L1/L2 获取链。** 这里不调用 ``SourceChain``、不查 Unpaywall、不碰
   影子库开关。知网是用户自己的校园订阅，走的是用户自己已认证的浏览器会话。
3. **绝不占着数据库锁下载。** 候选清单用 ``short_db`` 读一次就释放；下载期间
   ``.litman.lock`` 不在我们手里，归档那一刻才短暂重新取锁。

礼貌节流（``cnki_delay_min..cnki_delay_max``，硬地板 2 秒）不是性能参数：知网对
连续翻页与连续下载有频率风控，触发一次就得请人来过验证码，整批停摆。
"""

from __future__ import annotations

# P2 Wave 49A：实现已按职责拆到 cnki_scripts / cnki_parser / cnki_tasks，
# 本模块保留为薄兼容门面，完整 re-export 全部原有公开与内部符号（含 __all__）。
import asyncio  # noqa: F401
import json  # noqa: F401
import random  # noqa: F401
import time  # noqa: F401
import uuid  # noqa: F401
from pathlib import Path  # noqa: F401
from urllib.parse import parse_qs, quote, urlsplit  # noqa: F401

from litman.discovery.bib_record import (  # noqa: F401
    EXTERNAL_ID_PRIORITY,
    BibRecord,
    normalize_external_ids,
)
from litman.portable import (  # noqa: F401
    CNKI_DELAY_FLOOR,
    DEFAULT_CNKI_DELAY_MAX,
    DEFAULT_CNKI_DELAY_MIN,
    PortableConfig,
    PortableError,
    init_portable_root,
    load_config,
)
from litman.validation.identity import (  # noqa: F401
    cjk_title_similarity,
    extract_cn_first_author,
    has_cjk,
    title_similarity,
)

from .cdp_client import CdpClient, CdpError  # noqa: F401
from .cnki_parser import (  # noqa: F401
    BLOCK_CAPTCHA,
    BLOCK_LOGIN,
    BLOCK_PAYWALL,
    BLOCK_RATE_LIMIT,
    BUSY_STATES,
    CNKI_HOSTS,
    CNKI_SEARCH_URL,
    ENRICH_STAGING_NAME,
    INTERRUPT_SLICE,
    PDF_TIMEOUT,
    RENDER_POLL,
    RENDER_TIMEOUT,
    STAGING_DIRNAME,
    STATE_DONE,
    STATE_ERROR,
    STATE_IDLE,
    STATE_PAUSED,
    STATE_RUNNING,
    STATE_STOPPED,
    STATE_USER_PAUSED,
    STEP_ARCHIVING,
    STEP_CLICKING_PDF,
    STEP_DONE,
    STEP_IDLE,
    STEP_LOCATING,
    STEP_PAUSED,
    STEP_PAUSED_NEED_HUMAN,
    STEP_STOPPED,
    STEP_WAITING_DOWNLOAD,
    STEP_WAITING_INTERVAL,
    STEP_WAITING_RENDER,
    TITLE_MATCH_THRESHOLD,
    CnkiError,
    _CAPTCHA_TOKENS,
    _CNKI_DBCODES,
    _LOGIN_STRONG,
    _LOGIN_WEAK,
    _PAYWALL_TOKENS,
    _RATE_LIMIT_TOKENS,
    _author_matches,
    _authors_of,
    _block_or_none,
    _chrome_port,
    _config_for,
    _dbcode_prefix,
    _detail_of,
    _diagnose,
    _first_hit,
    _first_title,
    _haystacks,
    _hint_from_database,
    _int_or_none,
    _is_cnki_url,
    _looks_like_detail,
    _need_human,
    _page_diagnostics,
    _page_state,
    _pick_tab,
    _positive,
    _reason_of,
    _resolve_delays,
    _signal_flags,
    _text,
    _thesis_degree,
    _wait_page_change,
    capture_cnki_tab,
    cnki_item_to_bib_record,
    cnki_search_url,
    detect_cnki_block_signal,
    is_cnki_candidate_item,
    parse_cnki_id_from_url,
    pick_cnki_match,
)
from .cnki_scripts import (  # noqa: F401
    JS_BODY_TEXT,
    JS_DETAIL,
    JS_DOWNLOAD_BUTTONS,
    JS_EXTRACT_SEARCH_RESULTS,
    JS_NEXT_PAGE,
    JS_PAGE_DIAGNOSTIC,
    JS_PAGE_NO,
    JS_SEARCH_ROWS,
    _LM_VISIBILITY_HELPERS,
    _click_js,
    _eval_click,
)
from .cnki_tasks import (  # noqa: F401
    CnkiEnrichManager,
    CnkiStage3Manager,
    _STATUS_KEYS,
    _UNSAFE_FILENAME,
    _CnkiTaskBase,
    _is_int,
    _item_result_view,
    _item_view,
    _overlay_block,
    _rename_download,
    _resolve_job_id,
    _snapshot_files,
)

__all__ = [
    "BLOCK_CAPTCHA",
    "BLOCK_LOGIN",
    "BLOCK_PAYWALL",
    "BLOCK_RATE_LIMIT",
    "CNKI_HOSTS",
    "CnkiEnrichManager",
    "CnkiError",
    "CnkiStage3Manager",
    "JS_EXTRACT_SEARCH_RESULTS",
    "JS_PAGE_DIAGNOSTIC",
    "TITLE_MATCH_THRESHOLD",
    "capture_cnki_tab",
    "cnki_item_to_bib_record",
    "cnki_search_url",
    "detect_cnki_block_signal",
    "is_cnki_candidate_item",
    "parse_cnki_id_from_url",
    "pick_cnki_match",
]


# --------------------------------------------------------------------------- #
# 兼容层：让针对 cnki_cdp 的 monkeypatch 继续作用于拆出的实现模块
# --------------------------------------------------------------------------- #
import sys as _sys
import types as _types


class _CnkiFacadeModule(_types.ModuleType):
    """Mirror attribute patches on the facade into the implementation modules.

    Existing tests import symbols from ``cnki_cdp`` and may monkeypatch them
    there; after the Wave 49A split the call sites live in ``cnki_scripts`` /
    ``cnki_parser`` / ``cnki_tasks``.  Mirroring keeps both spellings live
    without adding proxy lookups on the hot path.
    """

    _TARGETS = (
        "litman.acquisition.cnki_scripts",
        "litman.acquisition.cnki_parser",
        "litman.acquisition.cnki_tasks",
    )

    def __setattr__(self, name, value):  # noqa: D105 - tiny module hook
        self.__dict__[name] = value
        if name == "__class__":
            return
        for module_name in self._TARGETS:
            module = _sys.modules.get(module_name)
            if module is not None and name in vars(module):
                setattr(module, name, value)


_sys.modules[__name__].__class__ = _CnkiFacadeModule
