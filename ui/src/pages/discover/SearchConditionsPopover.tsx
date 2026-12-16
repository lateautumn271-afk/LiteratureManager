/**
 * V4.5 Wave 55：紧凑「条件」弹层（Tier-2 筛选统一收进 `PopoverMenu`）。
 *
 * 2 列微网格宽 ~320px：年份预设 + 自定义起止年、语言、质量门槛、文献类型、
 * 目标篇数（快速 / AI 档位不同）、可选作者、可选期刊；底部右对齐「重置默认」。
 */
import type { ReactNode } from "react";
import { SlidersHorizontal } from "lucide-react";
import PopoverMenu from "../../components/PopoverMenu";
import type { T } from "./constants";
import {
  AI_TARGET_OPTIONS, LANGUAGE_OPTIONS, QUALITY_OPTIONS, QUICK_TARGET_OPTIONS,
  WORK_TYPE_OPTIONS, YEAR_PRESET_OPTIONS,
  type SearchLanguage, type SearchQualityTier, type SearchWorkTypes,
  type SearchYearPreset,
} from "./searchModel";
import type { DiscoverSearchController } from "./useDiscoverSearch";

export interface SearchConditionsPopoverProps {
  t: T;
  controller: DiscoverSearchController;
}

function CondField({ label, children }: { label: string; children: ReactNode }) {
  return (
    <label className="search-cond-field">
      <span className="field-label">{label}</span>
      {children}
    </label>
  );
}

export function ConditionsPopover({ t, controller }: SearchConditionsPopoverProps) {
  const c = controller;
  const targetOptions = c.engineMode === "ai" ? AI_TARGET_OPTIONS : QUICK_TARGET_OPTIONS;
  return (
    <PopoverMenu
      label={t("检索条件")}
      className="cmd-trigger"
      trigger={<><SlidersHorizontal size={13} /> {t("条件")}</>}
      active={c.conditionsActive}
      width={320}
      panelClassName="search-cond-panel"
      heading={t("检索条件")}
    >
      <div className="search-cond-grid">
        <CondField label={t("年份")}>
          <select
            className="input"
            value={c.form.yearPreset}
            onChange={(event) => c.updateForm({
              yearPreset: event.target.value as SearchYearPreset,
            })}
          >
            {YEAR_PRESET_OPTIONS.map(([value, label]) => (
              <option key={value} value={value}>{t(label)}</option>
            ))}
          </select>
        </CondField>
        {c.form.yearPreset === "custom" ? (
          <div className="search-cond-years">
            <input
              className="input"
              type="number"
              placeholder={t("起始年")}
              aria-label={t("起始年")}
              value={c.form.yearFrom}
              onChange={(event) => c.updateForm({ yearFrom: event.target.value })}
            />
            <span className="muted">–</span>
            <input
              className="input"
              type="number"
              placeholder={t("结束年")}
              aria-label={t("结束年")}
              value={c.form.yearTo}
              onChange={(event) => c.updateForm({ yearTo: event.target.value })}
            />
          </div>
        ) : null}
        <CondField label={t("语言")}>
          <select
            className="input"
            value={c.form.language}
            onChange={(event) => c.updateForm({
              language: event.target.value as SearchLanguage,
            })}
          >
            {LANGUAGE_OPTIONS.map(([value, label]) => (
              <option key={value} value={value}>{t(label)}</option>
            ))}
          </select>
        </CondField>
        <CondField label={t("质量门槛")}>
          <select
            className="input"
            value={c.form.qualityTier}
            onChange={(event) => c.updateForm({
              qualityTier: event.target.value as SearchQualityTier,
            })}
          >
            {QUALITY_OPTIONS.map(([value, label]) => (
              <option key={value} value={value}>{t(label)}</option>
            ))}
          </select>
        </CondField>
        <CondField label={t("文献类型")}>
          <select
            className="input"
            value={c.form.workTypes}
            onChange={(event) => c.updateForm({
              workTypes: event.target.value as SearchWorkTypes,
            })}
          >
            {WORK_TYPE_OPTIONS.map(([value, label]) => (
              <option key={value} value={value}>{t(label)}</option>
            ))}
          </select>
        </CondField>
        <CondField label={t("目标篇数")}>
          <select
            className="input"
            value={c.form.targetCount}
            onChange={(event) => c.updateForm({
              targetCount: Number(event.target.value) || c.defaultCount,
            })}
          >
            {targetOptions.map((count) => (
              <option key={count} value={count}>{t("{n} 篇", { n: count })}</option>
            ))}
          </select>
        </CondField>
        <CondField label={t("作者（可选）")}>
          <input
            className="input"
            placeholder={t("限某位作者")}
            value={c.form.author}
            onChange={(event) => c.updateForm({ author: event.target.value })}
          />
        </CondField>
        <CondField label={t("期刊（可选）")}>
          <input
            className="input"
            placeholder={t("限某本期刊")}
            value={c.form.journal}
            onChange={(event) => c.updateForm({ journal: event.target.value })}
          />
        </CondField>
      </div>
      <div className="search-cond-footer">
        <button
          type="button"
          className="btn tiny subtle"
          title={t("把条件恢复为默认值（保留关键词）")}
          onClick={c.resetConditions}
        >
          {t("重置默认")}
        </button>
      </div>
    </PopoverMenu>
  );
}

export default ConditionsPopover;
