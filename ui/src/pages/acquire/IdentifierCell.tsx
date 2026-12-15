/**
 * Wave 50B-1：标识列小组件（队列预览 / Stage-2 / Stage-3 三处共用）。
 */
import type { BibRecordDict } from "../../types";
import { identifierBadge, recordDegreeLabel, recordIdentifierBadge } from "../../lib/workKey";

/**
 * V4.4-W35B：标识列。
 *
 * 三个来源都是同一个问题——`doi` 位上可能是真 DOI，也可能是 `cnki:…` / `fp:…`
 * 这类平台键：真 DOI 原样显示，平台键显示紧凑徽章、完整键进 tooltip，没有就
 * 老老实实给一个 `—`（不再出现"有行、有题名、标识列却是空的"）。
 */
export interface IdentifierCellProps {
  /** Stage-2 / Stage-3 的 `doi` 位，或队列预览行的 `record.doi`。 */
  value?: string | null;
  /** 队列预览行：给整条记录时优先走 `recordIdentifierBadge`（含平台标识与学位）。 */
  record?: BibRecordDict;
  t: (key: string, vars?: Record<string, string | number>) => string;
}

export function IdentifierCell({ value, record, t }: IdentifierCellProps) {
  const text = String(value ?? "").trim();
  const badge = record ? recordIdentifierBadge(record, t) : identifierBadge(text, t);
  const degree = record ? recordDegreeLabel(record, t) : null;
  return (
    <>
      {text ? text : badge ? (
        <span className="badge id-badge" title={badge.title}>{badge.label}</span>
      ) : "—"}
      {degree ? (
        <span className="badge degree-badge" title={record?.institution ?? ""}>{degree}</span>
      ) : null}
    </>
  );
}
