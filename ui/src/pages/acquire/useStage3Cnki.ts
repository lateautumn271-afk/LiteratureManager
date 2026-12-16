/**
 * Wave 50B-1：Stage-3 知网确定性批量下 PDF（CDP）的状态、四个动作与轮询。
 *
 * 与「一键校园网补齐」互补：知网走单标签页串行 + 随机间隔的确定性通道，外文
 * 出版商与异常兜底仍然交给侧栏 Agent。
 */
import { useCallback, useEffect, useState } from "react";
import { api } from "../../api";
import { playSound } from "../../sound";
import type { CnkiStage3Status } from "../../types";
import type { T } from "./constants";

export interface Stage3CnkiOptions {
  t: T;
  setError: (text: string) => void;
  stage3JobId: number | undefined;
  stage3LibraryId: string | undefined;
  loadStage3: () => Promise<unknown>;
}

export function useStage3Cnki({
  t,
  setError,
  stage3JobId,
  stage3LibraryId,
  loadStage3,
}: Stage3CnkiOptions) {
  /* -------------------------------------------------------- V4.4-W37B ----
   * Stage-3 知网确定性批量下 PDF（CDP）。与「一键校园网补齐」**互补**：知网走
   * 单标签页串行 + 随机间隔的确定性通道，外文出版商与异常兜底仍然交给侧栏 Agent。 */
  const [cnki, setCnki] = useState<CnkiStage3Status | null>(null);
  const [cnkiBusy, setCnkiBusy] = useState(false);
  /** Wave 56A：知网启动/控制失败的面板内局部报错（不再只藏在页面最顶端）。 */
  const [cnkiError, setCnkiError] = useState("");
  /** 逐条结果/诊断明细的展开态：有失败时自动展开——用户此刻最想知道的就是"为什么没下下来"。 */
  const [cnkiDiagOpen, setCnkiDiagOpen] = useState(false);

  const startStage3Cnki = useCallback(async (jobItemIds?: number[]) => {
    if (cnkiBusy) return;
    setCnkiBusy(true);
    setCnkiError("");
    setError("");
    try {
      setCnki(await api.startStage3Cnki({
        job_id: stage3JobId ?? undefined,
        library_id: stage3LibraryId ?? undefined,
        job_item_ids: jobItemIds && jobItemIds.length ? jobItemIds : undefined,
      }));
      playSound("tap");
    } catch (caught) {
      const message = caught instanceof Error ? caught.message : t("启动知网批量下载失败");
      setCnkiError(message);
      playSound("warn");
      setError(message);
    } finally {
      setCnkiBusy(false);
    }
  }, [cnkiBusy, stage3JobId, stage3LibraryId, t]);

  /** V4.3.1-W42A：用户主动暂停（落 `PAUSED`），与"等你去过验证码"分开。 */
  const pauseStage3Cnki = useCallback(async () => {
    if (cnkiBusy) return;
    setCnkiBusy(true);
    setCnkiError("");
    try {
      setCnki(await api.pauseStage3Cnki());
      playSound("tap");
    } catch (caught) {
      const message = caught instanceof Error ? caught.message : t("暂停知网批量下载失败");
      setCnkiError(message);
      playSound("warn");
      setError(message);
    } finally {
      setCnkiBusy(false);
    }
  }, [cnkiBusy, t]);

  const resumeStage3Cnki = useCallback(async () => {
    if (cnkiBusy) return;
    setCnkiBusy(true);
    setCnkiError("");
    try {
      setCnki(await api.resumeStage3Cnki());
      playSound("tap");
    } catch (caught) {
      const message = caught instanceof Error ? caught.message : t("继续知网批量下载失败");
      setCnkiError(message);
      playSound("warn");
      setError(message);
    } finally {
      setCnkiBusy(false);
    }
  }, [cnkiBusy, t]);

  const stopStage3Cnki = useCallback(async () => {
    if (cnkiBusy) return;
    setCnkiBusy(true);
    setCnkiError("");
    try {
      setCnki(await api.stopStage3Cnki());
      playSound("tap");
    } catch (caught) {
      const message = caught instanceof Error ? caught.message : t("停止知网批量下载失败");
      setCnkiError(message);
      playSound("warn");
      setError(message);
    } finally {
      setCnkiBusy(false);
    }
  }, [cnkiBusy, t]);

  const cnkiState = cnki?.state ?? "IDLE";

  /**
   * V4.3.1-W43B：**挂载即同步**。
   *
   * 之前只有用户在这台机器上手动点过「知网批量下 PDF（CDP）」，页面才知道任务存在；
   * 切到别的页再回来（组件卸载重挂）控制入口就消失了，而后台任务还在跑。
   * 所以挂载时无条件问一次状态——有没有任务都问，没任务时它就是 `IDLE`。
   */
  useEffect(() => {
    let alive = true;
    void (async () => {
      try {
        const next = await api.getStage3CnkiStatus();
        if (alive) setCnki(next);
      } catch {
        /* 读不到就当没有任务：控制面板不出现，比显示一个假进度安全 */
      }
    })();
    return () => {
      alive = false;
    };
  }, []);

  /** 有失败就自动展开逐条明细：用户此刻只想知道"为什么没下下来"。 */
  useEffect(() => {
    if ((cnki?.failed ?? 0) > 0) setCnkiDiagOpen(true);
  }, [cnki?.failed]);

  /** 运行/暂停态每 1.5 秒问一次：暂停要等用户在 Chrome 里做完验证。 */
  useEffect(() => {
    if (cnkiState !== "RUNNING" && cnkiState !== "PAUSED_NEED_HUMAN"
      && cnkiState !== "PAUSED") return;
    let alive = true;
    const timer = window.setInterval(() => {
      void (async () => {
        try {
          const next = await api.getStage3CnkiStatus();
          if (alive) setCnki(next);
        } catch {
          /* 轮询失败不打扰用户 */
        }
      })();
    }, 1500);
    return () => {
      alive = false;
      window.clearInterval(timer);
    };
  }, [cnkiState]);

  /** 跑完就重读未完成清单：已归档的立刻消失，CAJ_ONLY 立刻更新。 */
  useEffect(() => {
    if (cnkiState !== "DONE" && cnkiState !== "STOPPED") return;
    void loadStage3();
  }, [cnkiState, loadStage3]);

  return {
    cnki,
    cnkiBusy,
    cnkiError,
    cnkiDiagOpen,
    setCnkiDiagOpen,
    cnkiState,
    startStage3Cnki,
    pauseStage3Cnki,
    resumeStage3Cnki,
    stopStage3Cnki,
  };
}
