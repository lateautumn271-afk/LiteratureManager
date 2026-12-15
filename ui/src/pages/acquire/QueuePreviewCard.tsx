/**
 * Wave 50B-1：手动队列的预览卡（会话队列卡留在入口壳里，见那边的注释）。
 */
import { memo, useMemo, useRef } from "react";
import { Copy } from "lucide-react";
import VirtualRows from "../../components/VirtualRows";
import { useT } from "../../i18n";
import type { BibRecordDict } from "../../types";
import { IdentifierCell } from "./IdentifierCell";

/* V4.3-W33B：待下载队列抽成 `React.memo` 子组件 + 虚拟滚动。
 *
 * 两个原因必须拆出去：
 *  1. Stage-2 的 WebSocket 每秒推一次进度，`AcquirePage` 整棵重渲染。队列有
 *     1,500 条时，那 1,500 行就是每秒一次的全量 diff——而它们一个字节都没变。
 *     `memo` 之后队列只在 `queue` 引用真的变了才重渲染。
 *  2. 即使重渲染，也不该真的画 1,500 行。`VirtualRows` 让真实 DOM 恒定在
 *     二三十行，滚动与列宽对齐全部沿用原生 `<table>`。 */
export interface QueuePreviewProps {
  queue: BibRecordDict[];
  doisCount: number;
  onCopyDois: () => void;
  onRemoveQueued: (index: number) => void;
  onClearQueue: () => void;
}

export const QueuePreviewCard = memo(function QueuePreviewCard({
  queue,
  doisCount,
  onCopyDois,
  onRemoveQueued,
  onClearQueue,
}: QueuePreviewProps) {
  const t = useT();
  const wrapRef = useRef<HTMLDivElement>(null);
  /** 带上原始下标：移除按钮要按**队列**下标删，不是按可见行删。 */
  const rows = useMemo(
    () => queue.map((record, index) => ({ record, index })),
    [queue],
  );
  return (
    <div className="queue-preview" data-testid="download-queue">
      <div className="queue-head">
        <span className="card-title">{t("待下载队列（{n} 条）", { n: queue.length })}</span>
        <span className="queue-hint">
          {t("已就绪，点击上方「开始下载」启动 Stage-2 自动下载")}
        </span>
        <span className="spacer" />
        <button
          className="btn"
          disabled={!doisCount}
          title={t("复制 DOI 列表")}
          onClick={onCopyDois}
        >
          <Copy size={13} /> {t("复制 DOI")}
        </button>
        <button className="btn" onClick={onClearQueue}>
          {t("清空队列")}
        </button>
      </div>
      <div className="table-wrap" ref={wrapRef}>
        <table className="table">
          <thead>
            <tr>
              <th>DOI</th>
              <th>{t("标题")}</th>
              <th className="c-year">{t("年份")}</th>
              <th className="c-act" aria-label={t("移除")} />
            </tr>
          </thead>
          <tbody>
            <VirtualRows
              items={rows}
              scrollContainerRef={wrapRef}
              colSpan={4}
              rowHeight={36}
              renderRow={({ record, index }) => (
                <tr key={`${record.doi ?? record.work_key ?? "row"}-${index}`}>
                  <td className="mono ellip" title={record.doi ?? record.work_key ?? ""}>
                    <IdentifierCell value={record.doi} record={record} t={t} />
                  </td>
                  <td className="ellip c-title" title={record.title ?? record.raw_citation ?? ""}>
                    {record.title || record.raw_citation || "—"}
                  </td>
                  <td className="c-year mono">{record.year ?? "—"}</td>
                  <td className="c-act">
                    <button
                      className="queue-remove"
                      title={t("从队列移除")}
                      aria-label={t("移除 {target}", { target: record.doi ?? t("该条") })}
                      onClick={() => onRemoveQueued(index)}
                    >
                      ×
                    </button>
                  </td>
                </tr>
              )}
            />
          </tbody>
        </table>
      </div>
    </div>
  );
});

/* V4.3-W34：会话队列预览。
 *
 * 与 `QueuePreviewCard` **并存而不是替换**——手动队列的每一个字面契约
 * （`onClick={() => onRemoveQueued(index)}`、`t("待下载队列（{n} 条）", { n: queue.length })`、
 * `() => queue.map((record, index) => ({ record, index }))`）都被旧测试按字符串钉死，
 * 改它等于改历史。这一张只多做两件事：
 *  1. 移除按 `row_id` 而不是下标——前端数组只是预览，服务端选择集才是真相；
 *  2. 预览没拉全时给出「已预览 {shown} / 共 {total} 条 · 加载更多预览」。 */
