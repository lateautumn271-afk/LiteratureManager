/**
 * Wave 50B-1：从 `LibraryPage.tsx` 抽出的「本地快扫入库」（adopt）。
 *
 * 两条既有纪律原样保留：页面刷新后必须立刻接管后台还在跑的扫描（否则用户会
 * 看到空库再点一次，两个扫描抢锁）；取消必须"按下去就有反应"——乐观阶段先按
 * 本地按下的时刻自己走秒。
 */
import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, api } from "../../api";
import { playSound } from "../../sound";
import type { AdoptProbe, AdoptStatus } from "../../types";
import { friendlyError, type T } from "./constants";

export interface UseLibraryAdoptParams {
  libId: string;
  t: T;
  onNotice: (text: string) => void;
  onChanged: () => void;
  loadWorks: () => Promise<void>;
}

export function useLibraryAdopt({
  libId, t, onNotice, onChanged, loadWorks,
}: UseLibraryAdoptParams) {
  const [probe, setProbe] = useState<AdoptProbe | null>(null);
  const [adoptOpen, setAdoptOpen] = useState(false);
  const [adoptStatus, setAdoptStatus] = useState<AdoptStatus | null>(null);
  const [adoptEnrich, setAdoptEnrich] = useState(false);
  const [adoptResolve, setAdoptResolve] = useState(false);
  const [adoptError, setAdoptError] = useState("");
  // Wave 13.1: a slow disk keeps the POST open long enough for a second
  // click to lose the race and come back as 409 E_ADOPT_BUSY.
  const [adoptStarting, setAdoptStarting] = useState(false);
  /* V3.4.1：中止必须"按下去就有反应"。后端要等当前网络请求返回、当前批次落盘
     才能真的停下，所以按钮先乐观切到「正在中止…」，再由 `adopt.cancelling`
     接管；两者任一为真即视为取消中。 */
  const [adoptCancelPending, setAdoptCancelPending] = useState(false);
  const [cancelWaitMs, setCancelWaitMs] = useState(0);
  const cancelRequestedAtRef = useRef(0);

  // V3.1-W9：页面刷新后如果后台还有入库扫描在跑，必须立刻把进度条与「中止」
  // 显示出来——否则用户只看到一张"空库"，会重新点一次入库，两个扫描抢锁。
  useEffect(() => {
    let alive = true;
    void api
      .get<AdoptStatus>("/api/libraries/adopt/status")
      .then((payload) => {
        if (!alive || !payload.running) return;
        setAdoptStatus(payload);
        setAdoptOpen(true);
      })
      .catch(() => undefined);
    return () => {
      alive = false;
    };
  }, []);

  const loadProbe = useCallback(async () => {
    if (!libId) {
      setProbe(null);
      return;
    }
    try {
      const payload = await api.get<AdoptProbe>(
        `/api/libraries/${encodeURIComponent(libId)}/unindexed-probe`,
      );
      setProbe(payload);
    } catch {
      setProbe(null);
    }
  }, [libId]);

  useEffect(() => {
    void loadProbe();
  }, [loadProbe]);

  const refreshAfterAdopt = useCallback(async () => {
    await loadWorks();
    await loadProbe();
    onChanged();
  }, [loadWorks, loadProbe, onChanged]);

  useEffect(() => {
    if (!adoptStatus?.running) return;
    const timer = window.setInterval(() => {
      void api
        .get<AdoptStatus>("/api/libraries/adopt/status")
        .then((payload) => {
          setAdoptStatus(payload);
          if (!payload.running) {
            window.clearInterval(timer);
            setAdoptCancelPending(false);
            // 一次入库扫描是"完成了"而不是"点了什么"：这里给 success 音。
            playSound(payload.error ? "warn" : "success");
            void refreshAfterAdopt();
          }
        })
        .catch(() => undefined);
    }, 1200);
    return () => window.clearInterval(timer);
  }, [adoptStatus?.running, refreshAfterAdopt]);

  /* V3.4.1：取消一旦被受理，界面必须"活着"——「已等待 3s」得真的在动。
     权威值来自后端 `cancel_elapsed_ms`；乐观阶段（POST 还没回来）先按本地按下
     的时刻自己走秒，这样即使后端要等 10 秒网络超时，用户也立刻看到时间在走。 */
  const adoptCancelLive = Boolean(
    adoptStatus?.running && (adoptCancelPending || adoptStatus?.cancelling),
  );
  useEffect(() => {
    if (!adoptCancelLive) {
      setCancelWaitMs(0);
      return undefined;
    }
    const startedAt = cancelRequestedAtRef.current || Date.now();
    const tick = () => setCancelWaitMs(Math.max(0, Date.now() - startedAt));
    tick();
    const timer = window.setInterval(tick, 500);
    return () => window.clearInterval(timer);
  }, [adoptCancelLive]);

  const startAdopt = useCallback(
    async (enrichOnly = false) => {
      if (!libId || adoptStarting) return;
      setAdoptError("");
      setAdoptStarting(true);
      setAdoptCancelPending(false);
      cancelRequestedAtRef.current = 0;
      try {
        const payload = await api.post<{ ok: boolean; status: AdoptStatus }>(
          `/api/libraries/${encodeURIComponent(libId)}/adopt`,
          {
            workers: 6,
            enrich_bib: adoptEnrich,
            resolve_doi: adoptResolve,
            enrich_only: enrichOnly,
          },
        );
        setAdoptStatus(payload.status);
        setAdoptOpen(true);
      } catch (caught) {
        // Wave 13.1: "already running" is not a failure to report and forget —
        // adopt the live status so the bar and the 中止 button appear, instead
        // of leaving a start button that can only ever answer 409 again.
        const code = caught instanceof ApiError ? caught.code : "";
        if (code === "E_ADOPT_BUSY") {
          try {
            const live = await api.get<AdoptStatus>("/api/libraries/adopt/status");
            if (live.running) {
              setAdoptStatus(live);
              setAdoptOpen(true);
              return;
            }
          } catch {
            /* the plain message below is still better than nothing */
          }
        }
        setAdoptError(friendlyError(caught, t) || t("启动入库失败"));
      } finally {
        setAdoptStarting(false);
      }
    },
    [libId, adoptEnrich, adoptResolve, adoptStarting],
  );

  const cancelAdopt = useCallback(async () => {
    // 乐观响应：先让按钮变成「正在中止…」并开始计时，再等后端确认。后端要等
    // 在途请求返回 + 当前批次落盘，这几秒里界面绝不能看起来没反应。
    setAdoptCancelPending(true);
    cancelRequestedAtRef.current = Date.now();
    try {
      const payload = await api.post<{ ok: boolean; cancelled: boolean; status?: AdoptStatus }>(
        "/api/libraries/adopt/cancel",
      );
      if (payload.status) setAdoptStatus(payload.status);
      if (!payload.cancelled) {
        setAdoptCancelPending(false);
        cancelRequestedAtRef.current = 0;
        onNotice(t("没有正在运行的入库任务"));
      }
    } catch (caught) {
      setAdoptCancelPending(false);
      cancelRequestedAtRef.current = 0;
      setAdoptError(caught instanceof Error ? caught.message : t("中止失败"));
    }
  }, [onNotice]);

  const adoptRunning = Boolean(adoptStatus?.running);
  /* V3.4.1：`running && (乐观本地 || 后端 cancelling)`。真正的「已中止」只有
     `!running && cancelled` —— 一个还在收尾的任务不许冒充"已经停下"。 */
  const adoptCancelling = Boolean(
    adoptRunning && (adoptCancelPending || adoptStatus?.cancelling),
  );
  // V3.1-W12：百分比、ETA、当前文件都由服务端派生。前端再算一次的结果必然
  // 与进度条不一致，而 walk 阶段（total 尚为 0）前端只能算出 0%——就是那个
  // 让人以为死机的「0/0」。
  const adoptPercent = adoptStatus?.percent ?? null;
  // 取消中不显示「预计剩余」：一个正在退出的任务没有"剩余"，只有"还要等几秒"。
  const adoptEta = adoptCancelling ? null : adoptStatus?.eta_ms ?? null;
  const adoptCancelSecs = adoptCancelling
    ? Math.max(
        Math.floor(cancelWaitMs / 1000),
        Math.floor((adoptStatus?.cancel_elapsed_ms ?? 0) / 1000),
      )
    : 0;
  const adoptCurrent = adoptStatus?.current_item ?? "";
  const adoptReportName = adoptStatus?.report_path
    ? adoptStatus.report_path.split(/[\\/]/).pop() ?? adoptStatus.report_path
    : "";

  return {
    probe, adoptOpen, setAdoptOpen, adoptStatus,
    adoptEnrich, setAdoptEnrich, adoptResolve, setAdoptResolve,
    adoptError, adoptStarting,
    adoptRunning, adoptCancelling, adoptCancelSecs,
    adoptPercent, adoptEta, adoptCurrent, adoptReportName,
    startAdopt, cancelAdopt, loadProbe,
  };
}
