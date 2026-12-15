/**
 * Wave 50B-1：队列里可复制的真 DOI，以及「复制 DOI 列表」动作。
 *
 * 纯派生 + 一个动作，不持有 state；搬出来只是把入口壳里两段与渲染无关的逻辑挪走。
 */
import { useMemo } from "react";
import { api } from "../../api";
import { playSound } from "../../sound";
import { isRealDoi } from "../../lib/workKey";
import type { BibRecordDict, SessionQueueHandoff } from "../../types";
import type { T } from "./constants";

export interface QueueDoisOptions {
  t: T;
  onNotice: (text: string) => void;
  queue: BibRecordDict[];
  sessionQueue: SessionQueueHandoff | null;
}

export function useQueueDois({ t, onNotice, queue, sessionQueue }: QueueDoisOptions) {
  /** 队列里的裸 DOI，去重后按行复制：给别的工具或人工核对用。
   *  V4.4-W35B：只收真 DOI——`cnki:…` / `fp:…` 复制到别处查不到东西。 */
  const queueDois = useMemo(() => {
    const seen = new Set<string>();
    for (const record of queue) {
      const doi = isRealDoi(record.doi) ? String(record.doi ?? "").trim() : "";
      if (doi) seen.add(doi);
    }
    return Array.from(seen);
  }, [queue]);

  const copyQueueDois = async () => {
    try {
      /* V4.3-W34：会话队列的 DOI 由服务端在库里筛、在库里去重排序后整列返回——
       * 前端只有一张虚拟列表、没有全量记录，靠内存数组复制会漏掉没预览到的行。 */
      let dois: string[];
      if (sessionQueue) {
        const payload = await api.exportSessionDois(
          sessionQueue.session_id,
          sessionQueue.selection,
        );
        dois = payload.dois ?? [];
      } else {
        dois = queueDois;
      }
      if (!dois.length) return;
      await navigator.clipboard.writeText(dois.join("\n"));
      playSound("tap");
      onNotice(t("已复制 {n} 条 DOI", { n: dois.length }));
    } catch {
      playSound("warn");
      onNotice(t("无法写入剪贴板，请手动选中复制"));
    }
  };

  return { queueDois, copyQueueDois };
}
