/**
 * V4.5 Wave 55：一框式文献全景检索面板（含折叠态 `DiscoverSearchSummary`）。
 *
 * 主检索栏 = `.search-box`（Search 图标 + 输入框 + 清空 + 历史 PopoverMenu）+
 * 引擎模式 `.seg-control`（快速检索 | AI 全景）+ 紧凑「条件」弹层 +
 * 主按钮 `.btn.primary` + 非默认条件摘要行；`AI 全景` 时渲染 `.search-ai-box`
 * 协作区（`SearchAiCollabBox.tsx`），条件弹层在 `SearchConditionsPopover.tsx`。
 * 悬停与键盘输入永远静音，只有点击、切换、展开与完成走 `playSound`。
 */
import { Search, Sparkles, X, History } from "lucide-react";
import PopoverMenu, { type PopoverEntry } from "../../components/PopoverMenu";
import { playSound } from "../../sound";
import type { T } from "./constants";
import { summarizeConditions } from "./searchModel";
import { ConditionsPopover } from "./SearchConditionsPopover";
import { AiCollabBox } from "./SearchAiCollabBox";
import type { DiscoverSearchController } from "./useDiscoverSearch";

export interface DiscoverSearchPanelProps {
  t: T;
  controller: DiscoverSearchController;
  /** 检索会话落库后折叠成一行摘要（点击「展开检索」回来改条件）。 */
  collapsed?: boolean;
  onExpand?: () => void;
}

/* ------------------------------------------------------------ 折叠态 ---- */

export function DiscoverSearchSummary({
  t, controller, onExpand,
}: {
  t: T;
  controller: DiscoverSearchController;
  onExpand: () => void;
}) {
  const query = controller.form.query.trim();
  return (
    <div className="cmd-bar search-summary">
      <Search size={13} className="muted" />
      <span className="cmd-title ellip search-summary-query">
        {query ? t("已检索：{q}", { q: query }) : t("文献全景检索")}
      </span>
      <span className="badge accent">
        {controller.engineMode === "ai" ? t("AI 全景") : t("快速检索")}
      </span>
      <span className="spacer" />
      <button
        type="button"
        className="btn tiny subtle"
        title={t("展开检索面板修改关键词或条件")}
        onClick={() => {
          playSound("tap");
          onExpand();
        }}
      >
        {t("展开检索")}
      </button>
    </div>
  );
}

/* ------------------------------------------------------------ 展开态 ---- */

function DiscoverSearchExpanded({
  t, controller,
}: {
  t: T;
  controller: DiscoverSearchController;
}) {
  const c = controller;
  const historyItems: PopoverEntry[] = c.history.length
    ? c.history.slice(0, 12).map((entry, index) => ({
        id: `hist-${entry.session_id || index}`,
        label: entry.query || entry.summary || t("未命名检索"),
        hint: entry.mode === "ai" ? t("AI 全景") : t("快速检索"),
        onSelect: () => c.applyHistory(entry),
      }))
    : [{
        id: "hist-empty",
        label: t("暂无检索历史"),
        disabled: true,
        onSelect: () => undefined,
      }];

  const submitSearch = () => {
    if (c.engineMode === "ai") {
      void c.sendToWebAi();
      return;
    }
    void c.runQuickSearch();
  };

  return (
    <div className="search-panel">
      <div className="search-main-row">
        <div className="search-box">
          <Search size={14} className="search-box-icon" />
          <input
            className="input bare"
            placeholder={t("输入研究问题或中英文关键词，回车开始检索…")}
            aria-label={t("检索关键词")}
            value={c.form.query}
            onChange={(event) => c.updateForm({ query: event.target.value })}
            onKeyDown={(event) => {
              if (event.key === "Enter" && !event.nativeEvent.isComposing) {
                submitSearch();
              }
            }}
          />
          {c.form.query ? (
            <button
              type="button"
              className="search-box-clear"
              title={t("清空关键词")}
              aria-label={t("清空关键词")}
              onClick={() => {
                playSound("tap");
                c.updateForm({ query: "" });
              }}
            >
              <X size={13} />
            </button>
          ) : null}
          <PopoverMenu
            label={t("检索历史")}
            iconOnly
            trigger={<History size={14} />}
            active={c.history.length > 0}
            width={300}
            align="end"
            items={historyItems}
          />
        </div>
        <div className="seg-control search-engine-seg" role="tablist" aria-label={t("检索引擎")}>
          {(["quick", "ai"] as const).map((mode) => (
            <button
              key={mode}
              role="tab"
              aria-selected={c.engineMode === mode}
              className={c.engineMode === mode ? "is-active" : ""}
              onClick={() => {
                if (c.engineMode !== mode) {
                  playSound("tap");
                  c.setEngineMode(mode);
                }
              }}
            >
              {mode === "ai" ? t("AI 全景") : t("快速检索")}
            </button>
          ))}
        </div>
        <ConditionsPopover t={t} controller={c} />
        <button
          type="button"
          className="btn primary search-run"
          disabled={c.engineMode === "quick" ? c.quickBusy : c.aiBusy}
          title={c.engineMode === "quick"
            ? t("开始多源快速检索")
            : t("发送提示词到首选网页 AI 并等待抓回")}
          onClick={submitSearch}
        >
          {c.engineMode === "quick" ? <Search size={13} /> : <Sparkles size={13} />}
          <span>
            {c.engineMode === "quick"
              ? (c.quickBusy ? t("检索中…") : t("开始检索"))
              : (c.aiBusy ? t("AI 检索中…") : t("开始 AI 全景检索"))}
          </span>
          {c.quickBusy ? <span className="search-spinner" aria-hidden /> : null}
        </button>
      </div>

      {c.conditionsActive ? (
        <div className="search-cond-summary">
          {summarizeConditions(c.form, c.engineMode, t)}
        </div>
      ) : null}

      {c.engineMode === "ai" ? <AiCollabBox t={t} controller={c} /> : null}

      {c.quickBusy ? (
        <div className="search-ai-status is-busy" role="status">
          <span className="badge accent">{t("多源检索中")}</span>
          <span className="ellip">{c.quickPhase || t("正在多源检索…")}</span>
        </div>
      ) : null}
      {c.error && !(c.engineMode === "ai" && c.aiStatus === "error"
        && c.error === (c.aiDetail || t("网页 AI 抓取失败"))) ? (
        <div className="search-ai-status is-error" role="alert">{c.error}</div>
      ) : null}
      {c.notice ? (
        <div className="search-ai-status is-notice" role="status">{c.notice}</div>
      ) : null}
    </div>
  );
}

export function DiscoverSearchPanel({
  t, controller, collapsed = false, onExpand,
}: DiscoverSearchPanelProps) {
  if (collapsed && onExpand) {
    return <DiscoverSearchSummary t={t} controller={controller} onExpand={onExpand} />;
  }
  return <DiscoverSearchExpanded t={t} controller={controller} />;
}

export default DiscoverSearchPanel;
