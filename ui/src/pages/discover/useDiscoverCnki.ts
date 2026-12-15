/**
 * Wave 50B-2：知网 Chrome :9333 确定性 CDP（V4.4-W37B）。
 *
 * 能力 A 读用户**已经打开**的那一页；能力 B 按需补查元数据。两者都不检索——检索是
 * 人做的，机器只负责抄；遇到登录 / 验证码就停下来等用户，绝不绕过人机验证。
 */
import { useCallback, useEffect, useMemo, useState } from "react";
import { ApiError, api } from "../../api";
import { playSound } from "../../sound";
import { hasCjk } from "../../lib/workKey";
import type {
  BibRecordDict,
  CnkiCaptureResult,
  CnkiEnrichStatus,
  DiscoverPayload,
  DiscoverySessionSummary,
} from "../../types";
import type { T } from "./constants";

export interface DiscoverCnkiOptions {
  t: T;
  sessionId: string | null;
  records: BibRecordDict[];
  payloadOfSession: (summary: DiscoverySessionSummary) => DiscoverPayload;
  setSession: (value: DiscoverySessionSummary | null) => void;
  setResult: (value: DiscoverPayload | null) => void;
  setSessionId: (value: string | null) => void;
  setAllConfirmedSelected: (value: boolean) => void;
  setExcludedRowIds: (value: Set<string>) => void;
  setIncludedRowIds: (value: Set<string>) => void;
  setFailures: (value: { name: string; error: string }[]) => void;
  setInputCollapsed: (value: boolean) => void;
  setRunTone: (tone: "ok" | "warn") => void;
  setRunNotice: (value: string) => void;
  setNote: (value: string) => void;
  loadSessionPage: (append: boolean) => Promise<void>;
  refreshSession: (id: string) => Promise<void>;
  sessionOffsetRef: { current: number };
  setServerCounts: (value: DiscoverPayload["counts"] | null) => void;
  setServerTierCounts: (value: Record<string, number> | null) => void;
}

export function useDiscoverCnki({
  t,
  sessionId,
  records,
  payloadOfSession,
  setSession,
  setResult,
  setSessionId,
  setAllConfirmedSelected,
  setExcludedRowIds,
  setIncludedRowIds,
  setFailures,
  setInputCollapsed,
  setRunTone,
  setRunNotice,
  setNote,
  loadSessionPage,
  refreshSession,
  sessionOffsetRef,
  setServerCounts,
  setServerTierCounts,
}: DiscoverCnkiOptions) {
  const [cnkiPages, setCnkiPages] = useState(1);
  const [cnkiBusy, setCnkiBusy] = useState(false);
  const [cnkiNotice, setCnkiNotice] = useState("");
  /** 409 `E_CNKI_NEED_HUMAN`：不是失败，是"该你上一步了"。 */
  const [cnkiNeedHuman, setCnkiNeedHuman] = useState<{ reason: string; detail: string } | null>(null);
  const [enrich, setEnrich] = useState<CnkiEnrichStatus | null>(null);
  const [enrichBusy, setEnrichBusy] = useState(false);

  /** 能力 A：读当前知网标签页，并把它**接管**为当前会话（与文件解析同一条路）。 */
  const captureCnki = useCallback(async () => {
    if (cnkiBusy) return;
    setCnkiBusy(true);
    setCnkiNeedHuman(null);
    setCnkiNotice("");
    try {
      const payload: CnkiCaptureResult = await api.captureCnkiTab({ max_pages: cnkiPages });
      const summary = payload.session;
      setSession(summary);
      setResult(payloadOfSession(summary));
      setSessionId(payload.session_id);
      // 新会话接管：统计立刻同步成这份摘要的真值，不残留上一轮会话的计数。
      setServerCounts(summary.counts);
      setServerTierCounts(summary.tier_counts);
      setAllConfirmedSelected(true);
      setExcludedRowIds(new Set());
      setIncludedRowIds(new Set());
      setFailures([]);
      setInputCollapsed(true);
      setRunTone("ok");
      setRunNotice(t("已从知网页面读取 {n} 条", { n: payload.captured_count }));
      setCnkiNotice(t("读取 {n} 页 · {title}", {
        n: payload.pages_captured,
        title: payload.page_title || payload.page_url,
      }));
      playSound("success");
    } catch (caught) {
      playSound("warn");
      if (caught instanceof ApiError && caught.status === 409) {
        setCnkiNeedHuman({ reason: caught.pauseReason || "login", detail: caught.message });
      } else {
        setCnkiNotice(caught instanceof ApiError
          ? `${caught.code} ${caught.message}`
          : t("读取知网页面失败"));
      }
    } finally {
      setCnkiBusy(false);
    }
  }, [cnkiBusy, cnkiPages, payloadOfSession, setServerCounts, setServerTierCounts, t]);

  /** 把校园网 Chrome 切回前台：验证/登录只能在用户自己的浏览器里做。 */
  const focusChrome = useCallback(async () => {
    try {
      await api.post("/api/stage3/focus-chrome", {});
      playSound("tap");
    } catch {
      playSound("warn");
    }
  }, []);

  const startCnkiEnrich = useCallback(async () => {
    if (!sessionId || enrichBusy) return;
    setEnrichBusy(true);
    try {
      setEnrich(await api.startCnkiEnrich(sessionId, {}));
      playSound("tap");
    } catch (caught) {
      playSound("warn");
      setNote(caught instanceof ApiError
        ? `${caught.code} ${caught.message}`
        : t("补查知网元数据失败"));
    } finally {
      setEnrichBusy(false);
    }
  }, [sessionId, enrichBusy, t]);

  const resumeCnkiEnrich = useCallback(async () => {
    if (!sessionId || enrichBusy) return;
    setEnrichBusy(true);
    try {
      setEnrich(await api.resumeCnkiEnrich(sessionId));
      playSound("tap");
    } catch (caught) {
      playSound("warn");
      setNote(caught instanceof ApiError ? `${caught.code} ${caught.message}` : t("继续补查失败"));
    } finally {
      setEnrichBusy(false);
    }
  }, [sessionId, enrichBusy, t]);

  const stopCnkiEnrich = useCallback(async () => {
    if (!sessionId || enrichBusy) return;
    setEnrichBusy(true);
    try {
      setEnrich(await api.stopCnkiEnrich(sessionId));
      playSound("tap");
    } catch (caught) {
      playSound("warn");
      setNote(caught instanceof ApiError ? `${caught.code} ${caught.message}` : t("停止补查失败"));
    } finally {
      setEnrichBusy(false);
    }
  }, [sessionId, enrichBusy, t]);

  const enrichState = enrich?.state ?? "IDLE";

  /** 运行中每 1.5 秒问一次；暂停态也问——用户做完验证后服务端不一定自己醒。 */
  useEffect(() => {
    if (!sessionId) return;
    if (enrichState !== "RUNNING" && enrichState !== "PAUSED_NEED_HUMAN") return;
    let alive = true;
    const timer = window.setInterval(() => {
      void (async () => {
        try {
          const next = await api.getCnkiEnrichStatus(sessionId);
          if (alive) setEnrich(next);
        } catch {
          /* 轮询失败不打扰用户：下一次再问 */
        }
      })();
    }, 1500);
    return () => {
      alive = false;
      window.clearInterval(timer);
    };
  }, [sessionId, enrichState]);

  /** 跑完就重读会话：补出来的题名/作者/年份必须立刻出现在表里。 */
  useEffect(() => {
    if (!sessionId) return;
    if (enrichState !== "DONE" && enrichState !== "STOPPED") return;
    sessionOffsetRef.current = 0;
    void loadSessionPage(false);
    void refreshSession(sessionId);
  }, [sessionId, enrichState]);

  /** 结果里有没有中文行——「补查知网元数据」只在有中文行时才出现。 */
  const hasChineseRows = useMemo(
    () => records.some((record) => hasCjk(record.title) || Boolean(record.external_ids?.cnki)),
    [records],
  );

  return {
    cnkiPages,
    setCnkiPages,
    cnkiBusy,
    cnkiNotice,
    cnkiNeedHuman,
    enrich,
    enrichBusy,
    enrichState,
    captureCnki,
    focusChrome,
    startCnkiEnrich,
    resumeCnkiEnrich,
    stopCnkiEnrich,
    hasChineseRows,
  };
}
