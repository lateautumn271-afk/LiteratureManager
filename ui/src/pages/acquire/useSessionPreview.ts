/**
 * Wave 50B-1：会话队列的「加载更多预览」。
 *
 * 三样东西一起搬：两个 state、游标 ref、翻页回调与换批复位 effect——它们只在
 * 这一条链上互相引用，留在入口壳里只会让壳更长。
 */
import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "../../api";
import { playSound } from "../../sound";
import type { BibRecordDict, SessionQueueHandoff } from "../../types";
import type { T } from "./constants";

export interface SessionPreviewOptions {
  t: T;
  setError: (text: string) => void;
  sessionQueue: SessionQueueHandoff | null;
  onAppendSessionPreview: (rows: BibRecordDict[]) => void;
}

export function useSessionPreview({
  t,
  setError,
  sessionQueue,
  onAppendSessionPreview,
}: SessionPreviewOptions) {
  /* V4.3-W34：会话队列的「加载更多预览」。
   *
   * 游标按**服务端已消费行数**推进，而不是按 `previewRows.length`：追加回来的行
   * 还要过一遍选择集过滤（`exclude_row_ids` 的行不能进预览），过滤后数组长度会
   * 小于服务端这一页的行数，拿它当 offset 会原地打转、永远拉不到下一段。 */
  const [previewBusy, setPreviewBusy] = useState(false);
  const [previewMore, setPreviewMore] = useState(true);
  const previewCursor = useRef<{ sessionId: string; offset: number }>({
    sessionId: "",
    offset: 0,
  });
  /* V4.3-W34：按需把预览往后翻一页。
   *
   * 口径与 `export-dois` 一致——「已确认且有 DOI」，因为 Stage-2 只对这一类有意义。
   * 追加回来的行交给 App 统一持有：去重与选择集过滤都在那一层做，这里不碰数组。 */
  const loadMorePreview = useCallback(async () => {
    if (!sessionQueue || previewBusy) return;
    if (previewCursor.current.sessionId !== sessionQueue.session_id) {
      previewCursor.current = {
        sessionId: sessionQueue.session_id,
        offset: sessionQueue.previewRows.length,
      };
      setPreviewMore(true);
    }
    const cursor = previewCursor.current;
    setPreviewBusy(true);
    try {
      const page = await api.discoverSessionRows(sessionQueue.session_id, {
        status: "confirmed",
        /* V4.4-W35B：口径换成 `only_queueable`——原来的 only_with_doi: true, 会把
           无 DOI 的中文文献整条挡在预览之外，而它们现在**是**能进队列的
           （后端按 `is_queueable` 精确判定）。 */
        only_queueable: true,
        offset: cursor.offset,
        limit: 1000,
      });
      cursor.offset += page.rows.length;
      setPreviewMore(cursor.offset < page.total);
      onAppendSessionPreview(page.rows);
    } catch (caught) {
      playSound("warn");
      setError(caught instanceof Error ? caught.message : t("读取预览失败"));
    } finally {
      setPreviewBusy(false);
    }
  }, [sessionQueue, previewBusy, onAppendSessionPreview, t]);

  /** 换了一批会话就把"还能不能翻页"复位，否则上一批拉到底的状态会误禁用这一批。 */
  useEffect(() => {
    setPreviewMore(true);
  }, [sessionQueue?.session_id]);

  return { previewBusy, previewMore, loadMorePreview };
}
