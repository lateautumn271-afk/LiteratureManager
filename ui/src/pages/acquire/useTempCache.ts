/**
 * Wave 50B-1：`temp/` 临时缓存的用量读取与一键清理。
 *
 * 用量**只在 `E_TEMP_BUDGET` 暂停/断点时才拉一次**；清理只动临时目录，待核实
 * 文件与文献库里的 PDF 都不碰。
 */
import { useCallback, useEffect, useState } from "react";
import { api } from "../../api";
import { playSound } from "../../sound";
import type {
  PipelineCheckpoint,
  PipelineSnapshot,
  PipelineTempStatusPayload,
} from "../../types";
import { toMib, type T } from "./constants";

export interface TempCacheOptions {
  t: T;
  onNotice: (text: string) => void;
  snapshot: PipelineSnapshot | null;
  checkpoint: PipelineCheckpoint | null;
}

export function useTempCache({ t, onNotice, snapshot, checkpoint }: TempCacheOptions) {
  /**
   * V4.4-W48B：`temp/` 缓存用量。**只在 `E_TEMP_BUDGET` 暂停/断点时才拉一次**——
   * 平时这个数字没人关心，而每条进度帧都问一遍等于白烧一个往返。
   */
  const [tempStatus, setTempStatus] = useState<PipelineTempStatusPayload | null>(null);
  const [cleaningTemp, setCleaningTemp] = useState(false);
  /* V4.4-W48B：`E_TEMP_BUDGET` 有两个来源——本次运行暂停（`snapshot.pause_reason`）
     与跨重启断点（`checkpoint.reason`）。两者都意味着"temp/ 缓存把配额吃满了"，
     所以要拉一次用量，好让横幅说清楚指的是哪个目录、还能腾多少。 */
  const tempBudgetPaused =
    (snapshot?.state === "PAUSED" && snapshot.pause_reason === "E_TEMP_BUDGET")
    || checkpoint?.reason === "E_TEMP_BUDGET";

  useEffect(() => {
    if (!tempBudgetPaused) return;
    let alive = true;
    void (async () => {
      try {
        const payload = await api.pipelineTempStatus();
        if (alive) setTempStatus(payload);
      } catch {
        /* 读不到就不显示数字：横幅本身已经把原因说清楚了 */
      }
    })();
    return () => {
      alive = false;
    };
  }, [tempBudgetPaused]);
  /**
   * V4.4-W48B：一键清理 `temp/` 里的**空闲**下载缓存。
   *
   * 这一步只动临时目录：待核实文件与文献库里的 PDF 都不碰（服务端 `purge_idle()`
   * 本身也不碰 `review_hold`）。清理完立刻重读用量——用户要的是"腾出了多少"，
   * 而不是按钮转一圈之后横幅上还是旧数字。
   */
  const cleanTemp = useCallback(async () => {
    setCleaningTemp(true);
    try {
      const payload = await api.cleanPipelineTemp();
      try {
        setTempStatus(await api.pipelineTempStatus());
      } catch {
        /* 重读失败就退回清理响应里的数字，总比留着旧值强 */
        setTempStatus((current) => ({
          ok: true,
          usage_bytes: payload.usage_bytes,
          quota_bytes: payload.quota_bytes,
          file_count: current?.file_count ?? 0,
          active_count: current?.active_count ?? 0,
          review_hold_bytes: payload.review_hold_bytes,
          review_hold_count: payload.review_hold_count,
          root: current?.root ?? "",
        }));
      }
      playSound("success");
      if (payload.removed_count > 0) {
        onNotice(
          t("已清理 {n} 个临时缓存文件，释放 {mb} MiB（待核实文件与文献库未动）", {
            n: payload.removed_count,
            mb: toMib(payload.freed_bytes),
          }),
        );
      } else {
        onNotice(t("当前没有可清理的空闲临时缓存"));
      }
    } catch (caught) {
      playSound("warn");
      onNotice(
        t("清理临时缓存失败：{reason}", {
          reason: caught instanceof Error ? caught.message : String(caught),
        }),
      );
    } finally {
      setCleaningTemp(false);
    }
  }, [onNotice, t]);

  return { tempStatus, cleaningTemp, cleanTemp };
}
