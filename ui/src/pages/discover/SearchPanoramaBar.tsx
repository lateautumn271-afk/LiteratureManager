/**
 * V4.5 Wave 55：结果表工具条下方的「检索全景概览条」（`SearchPanoramaBar`）。
 *
 * 仅当 `result.search_meta` 存在时渲染：
 * - 34px 可折叠头部：标题（AI 研究全景 / 多源检索概览）+ 通过/筛除计数 + 验真统计
 *   + 有 `cnki_query` 时的「在 Chrome 打开知网」/「复制知网检索式」微按钮；
 * - 展开区：`summary`（12.5px / 行高 1.55 / 最大 96px 可滚动）、`.search-chip-row`
 *   立场芯片（只显示计数 > 0 的 5 个立场）与质量分组芯片（联动 `stance` /
 *   `qualityFilter` 刷新虚拟滚动表）、快速模式的开放源命中概览（限流/超时柔和 muted）。
 */
import { useState } from "react";
import { ChevronDown, Copy, ExternalLink } from "lucide-react";
import { playSound } from "../../sound";
import type { SearchMeta, SearchSourceStatus } from "../../types";
import type { T } from "./constants";
import { STANCE_CHIP, STANCE_ORDER } from "./searchModel";

export interface SearchPanoramaBarProps {
  t: T;
  meta: SearchMeta;
  stance: string;
  setStance: (value: string) => void;
  qualityFilter: string;
  setQualityFilter: (value: string) => void;
  onOpenCnki: () => void;
  onCopyCnki: () => void;
}

const SOURCE_LABELS: Record<string, string> = {
  openalex: "OpenAlex",
  semantic_scholar: "S2",
  crossref: "Crossref",
  europepmc: "Europe PMC",
  pubscholar: "PubScholar",
};

function sourceText(
  t: T, key: string, status: SearchSourceStatus,
): { key: string; label: string; muted: boolean } {
  const name = SOURCE_LABELS[key] ?? String(status.source || key);
  switch (String(status.status || "")) {
    case "ok":
      return { key, label: `${name} ${Number(status.count ?? 0)}`, muted: false };
    case "empty":
      return { key, label: `${name} 0`, muted: true };
    case "rate_limited":
      return { key, label: t("{name} 限流", { name }), muted: true };
    case "timeout":
      return { key, label: t("{name} 超时", { name }), muted: true };
    case "captcha_required":
      return { key, label: t("{name} 需人工", { name }), muted: true };
    case "skipped":
      return { key, label: t("{name} 跳过", { name }), muted: true };
    default:
      return { key, label: t("{name} 失败", { name }), muted: true };
  }
}

export default function SearchPanoramaBar({
  t, meta, stance, setStance, qualityFilter, setQualityFilter, onOpenCnki, onCopyCnki,
}: SearchPanoramaBarProps) {
  const [open, setOpen] = useState(true);
  if (!meta) return null;
  const isAi = meta.mode === "ai";
  const quality = meta.quality_counts ?? {};
  const passed = Number(quality.passed ?? 0);
  const filtered = Number(quality.filtered ?? 0);
  const verified = Number(meta.verified_counts?.verified ?? 0);
  const unverified = Number(meta.verified_counts?.unverified ?? 0);
  const cnkiQuery = String(meta.cnki_query || "").trim();
  const stanceCounts = meta.stance_counts ?? {};
  const sourceItems = Object.entries(meta.sources ?? {}).map(([key, status]) =>
    sourceText(t, key, status ?? {}));

  return (
    <div className="search-panorama">
      <div className="cmd-bar search-panorama-head">
        <button
          type="button"
          className={`search-panorama-toggle${open ? " is-open" : ""}`}
          aria-expanded={open}
          title={open ? t("收起全景概览") : t("展开全景概览")}
          onClick={() => {
            playSound(open ? "tap" : "expand");
            setOpen((value) => !value);
          }}
        >
          <ChevronDown size={13} />
        </button>
        <span className="cmd-title">
          {isAi ? t("AI 研究全景") : t("多源检索概览")}
        </span>
        <span className="stat-inline is-ok">
          {t("已通过 {passed} · 已筛除低质 {filtered}", { passed, filtered })}
        </span>
        {verified + unverified > 0 ? (
          <span className="stat-inline">
            {t("已验真 {v} · 待验真 {u}", { v: verified, u: unverified })}
          </span>
        ) : null}
        <span className="spacer" />
        {cnkiQuery ? (
          <>
            <button
              type="button"
              className="btn tiny subtle"
              title={t("在 Chrome 打开知网并带上检索式")}
              onClick={() => {
                playSound("tap");
                onOpenCnki();
              }}
            >
              <ExternalLink size={12} /> {t("在 Chrome 打开知网")}
            </button>
            <button
              type="button"
              className="btn tiny subtle"
              title={cnkiQuery}
              onClick={() => {
                playSound("tap");
                onCopyCnki();
              }}
            >
              <Copy size={12} /> {t("复制知网检索式")}
            </button>
          </>
        ) : null}
      </div>
      {open ? (
        <div className="search-panorama-body">
          {meta.summary ? (
            <div className="search-panorama-summary">{meta.summary}</div>
          ) : null}
          <div className="search-chip-row" role="group" aria-label={t("按立场与质量筛选")}>
            <button
              type="button"
              className={`search-chip${stance === "" ? " is-active" : ""}`}
              onClick={() => {
                if (stance !== "") playSound("tap");
                setStance("");
              }}
            >
              {t("全部")}
            </button>
            {STANCE_ORDER.map((key) => {
              const count = Number(stanceCounts[key] ?? 0);
              if (count <= 0) return null;
              const active = stance === key;
              return (
                <button
                  key={key}
                  type="button"
                  className={`search-chip stance-chip-${key}${active ? " is-active" : ""}`}
                  onClick={() => {
                    playSound("tap");
                    setStance(active ? "" : key);
                  }}
                >
                  {t(STANCE_CHIP[key] ?? key)}
                  <span className="search-chip-n">{count}</span>
                </button>
              );
            })}
            <span className="search-chip-sep" aria-hidden />
            <button
              type="button"
              className={`search-chip${qualityFilter === "" || qualityFilter === "all" ? " is-active" : ""}`}
              onClick={() => {
                if (qualityFilter !== "" && qualityFilter !== "all") playSound("tap");
                setQualityFilter("");
              }}
            >
              {t("全部质量")}
            </button>
            <button
              type="button"
              className={`search-chip${qualityFilter === "passed" ? " is-active" : ""}`}
              onClick={() => {
                if (qualityFilter !== "passed") playSound("tap");
                setQualityFilter("passed");
              }}
            >
              {t("仅看已通过")}
            </button>
            <button
              type="button"
              className={`search-chip${qualityFilter === "filtered" ? " is-active" : ""}`}
              onClick={() => {
                if (qualityFilter !== "filtered") playSound("tap");
                setQualityFilter("filtered");
              }}
            >
              {t("仅看已筛除低质 ({n})", { n: filtered })}
            </button>
          </div>
          {!isAi && sourceItems.length ? (
            <div className="search-source-row">
              {sourceItems.map((item, index) => (
                <span
                  key={item.key}
                  className={`search-source-item${item.muted ? " is-muted" : ""}`}
                >
                  {index > 0 ? <span className="search-source-sep"> · </span> : null}
                  {item.label}
                </span>
              ))}
            </div>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}
