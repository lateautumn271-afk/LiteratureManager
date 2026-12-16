/**
 * V4.5 Wave 55：一框式文献全景检索的控制器（表单 / 快速多源检索 / 历史 / 知网）。
 *
 * 网页 AI 与侧栏 Agent 的状态机在 `useDiscoverSearchWebAi.ts`，纯表单模型与
 * 参数构造在 `searchModel.ts`；本文件只做组合，保持 ≤450 行红线。所有定时器
 * 在卸载与重新发起时统一清理，绝不留下孤儿轮询；结果落库后回调
 * `onAdoptSession` 接管到结果表。
 */
import { useEffect, useRef, useState } from "react";
import { ApiError, api } from "../../api";
import { playSound } from "../../sound";
import type {
  DiscoverySessionSummary,
  SearchHistoryEntry,
  SearchParamsDict,
} from "../../types";
import type { T } from "./constants";
import {
  AI_TARGET_OPTIONS, QUICK_TARGET_OPTIONS, buildSearchParams, defaultSearchForm,
  defaultTargetCount, type EngineMode, type SearchFormState, type SearchQualityTier,
} from "./searchModel";
import { useDiscoverSearchWebAi } from "./useDiscoverSearchWebAi";

export interface DiscoverSearchOptions {
  t: T;
  /** 结果会话落库后接管到页面（sessionId + 可选摘要）。 */
  onAdoptSession: (sessionId: string, summary: DiscoverySessionSummary | null) => void;
  /** 把提示词送进侧栏 Agent（由 App 提供；终端起不来时抛错）。 */
  onSendToTerminal: (prompt: string) => Promise<void>;
}

export function useDiscoverSearch({
  t, onAdoptSession, onSendToTerminal,
}: DiscoverSearchOptions) {
  const [form, setForm] = useState<SearchFormState>(defaultSearchForm);
  const [engineMode, setEngineModeState] = useState<EngineMode>("quick");
  const [quickBusy, setQuickBusy] = useState(false);
  const [quickPhase, setQuickPhase] = useState("");
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [cnkiQuery, setCnkiQuery] = useState("");
  const [history, setHistory] = useState<SearchHistoryEntry[]>([]);

  const aliveRef = useRef(true);
  const quickTimerRef = useRef<number | null>(null);
  const quickBusyRef = useRef(false);
  const engineRef = useRef<EngineMode>("quick");
  const formRef = useRef(form);
  formRef.current = form;
  engineRef.current = engineMode;
  const adoptRef = useRef(onAdoptSession);
  adoptRef.current = onAdoptSession;

  const stopQuick = () => {
    if (quickTimerRef.current !== null) {
      window.clearTimeout(quickTimerRef.current);
      quickTimerRef.current = null;
    }
  };

  const refreshHistory = async () => {
    try {
      const payload = await api.discoverSearchHistory(20);
      if (aliveRef.current) setHistory(payload.history ?? []);
    } catch {
      /* 历史读不到不打扰检索本身 */
    }
  };

  useEffect(() => {
    aliveRef.current = true;
    void refreshHistory();
    return () => {
      aliveRef.current = false;
      stopQuick();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const buildParams = (): SearchParamsDict =>
    buildSearchParams(formRef.current, engineRef.current);

  const adopt = (sessionId: string, summary: DiscoverySessionSummary | null) => {
    if (!sessionId) return;
    adoptRef.current(sessionId, summary);
  };

  const webAi = useDiscoverSearchWebAi({
    t, getParams: buildParams, adopt, setCnkiQuery, setError, setNotice, refreshHistory,
    onSendToTerminal,
  });

  const updateForm = (patch: Partial<SearchFormState>) => {
    setForm((current) => ({ ...current, ...patch }));
  };

  const resetConditions = () => {
    const mode = engineRef.current;
    setForm((current) => ({
      ...defaultSearchForm(),
      query: current.query,
      targetCount: defaultTargetCount(mode),
    }));
    playSound("tap");
  };

  const setEngineMode = (mode: EngineMode) => {
    engineRef.current = mode;
    setEngineModeState(mode);
    setForm((current) => {
      const allowed: readonly number[] = mode === "ai" ? AI_TARGET_OPTIONS : QUICK_TARGET_OPTIONS;
      if (allowed.includes(current.targetCount)) return current;
      return { ...current, targetCount: defaultTargetCount(mode) };
    });
  };

  /* ---------------------------------------------------------- 快速多源检索 ---- */
  const quickFail = (caught: unknown) => {
    stopQuick();
    quickBusyRef.current = false;
    setQuickBusy(false);
    setQuickPhase("");
    setError(caught instanceof ApiError ? `${caught.code} ${caught.message}` : t("检索失败"));
    playSound("warn");
  };

  const acceptQuickResult = (payload: {
    session_id?: string; session?: DiscoverySessionSummary | null;
    cnki_query?: string; search_meta?: { quality_counts?: { total?: number } };
  }) => {
    const sessionId = String(payload.session_id || "");
    if (!sessionId) throw new ApiError("E_SEARCH_FAILED", t("服务端没有返回会话"), 500);
    if (payload.cnki_query) setCnkiQuery(payload.cnki_query);
    const summary = payload.session ?? null;
    adopt(sessionId, summary);
    stopQuick();
    quickBusyRef.current = false;
    setQuickBusy(false);
    setQuickPhase("");
    setError("");
    playSound("done");
    void refreshHistory();
  };

  const runQuickSearch = async () => {
    const params = buildParams();
    if (!params.query) {
      setError(t("请先输入研究问题或关键词"));
      playSound("warn");
      return;
    }
    if (quickBusyRef.current) return;
    stopQuick();
    quickBusyRef.current = true;
    setQuickBusy(true);
    setError("");
    setNotice("");
    setQuickPhase(t("正在多源检索…"));
    try {
      const started = await api.discoverSearchQuick({ params, async: true });
      if (!aliveRef.current) return;
      if (!started.task_id) {
        acceptQuickResult(started);
        return;
      }
      const taskId = String(started.task_id);
      const tick = async () => {
        try {
          const payload = await api.discoverSearchQuickTask(taskId);
          if (!aliveRef.current) return;
          const state = String(payload.task?.state ?? payload.state ?? "");
          if (state === "done" || payload.session_id) {
            acceptQuickResult(payload);
            return;
          }
          if (state === "error" || state === "cancelled") {
            throw new ApiError("E_SEARCH_FAILED",
              String(payload.detail || payload.task?.error || t("检索失败")), 500);
          }
          const done = Number(payload.task?.done ?? 0);
          const total = Number(payload.task?.total ?? 0);
          setQuickPhase(total > 0
            ? t("正在多源检索… {done}/{total}", { done, total })
            : t("正在多源检索…"));
          quickTimerRef.current = window.setTimeout(() => void tick(), 700);
        } catch (caught) {
          if (aliveRef.current) quickFail(caught);
        }
      };
      quickTimerRef.current = window.setTimeout(() => void tick(), 700);
    } catch (caught) {
      if (aliveRef.current) quickFail(caught);
    }
  };

  /* ------------------------------------------------ 知网检索式与历史回填 ---- */
  const openCnkiSearch = async (cnkiOverride?: string) => {
    const query = String(cnkiOverride ?? cnkiQuery ?? "").trim();
    const params = buildParams();
    if (!query && !params.query) {
      setError(t("请先输入研究问题或关键词"));
      playSound("warn");
      return;
    }
    setError("");
    try {
      const payload = await api.discoverSearchOpenCnki(
        query ? { cnki_query: query } : { params },
      );
      if (!aliveRef.current) return;
      if (payload.cnki_query) setCnkiQuery(payload.cnki_query);
      setNotice(t("已在 Chrome 打开知网检索页"));
      playSound("tap");
    } catch (caught) {
      const message = caught instanceof ApiError
        ? `${caught.code} ${caught.message}` : t("打开知网失败");
      setError(message);
      playSound("warn");
    }
  };

  const applyHistory = (entry: SearchHistoryEntry) => {
    const mode: EngineMode = entry.mode === "ai" ? "ai" : "quick";
    setEngineMode(mode);
    setForm((current) => {
      const allowed: readonly number[] = mode === "ai" ? AI_TARGET_OPTIONS : QUICK_TARGET_OPTIONS;
      const count = allowed.includes(entry.target_count)
        ? entry.target_count : defaultTargetCount(mode);
      const tier = ["loose", "standard", "strict"].includes(entry.quality_tier)
        ? (entry.quality_tier as SearchQualityTier) : "standard";
      return {
        ...current,
        query: entry.query || current.query,
        qualityTier: tier,
        targetCount: count,
      };
    });
    setCnkiQuery(entry.cnki_query || "");
    setNotice(t("已回填历史检索"));
    playSound("tap");
  };

  const defaultCount = defaultTargetCount(engineMode);
  const conditionsActive = form.yearPreset !== "any"
    || Boolean(form.yearFrom || form.yearTo)
    || form.language !== "bilingual"
    || form.qualityTier !== "standard"
    || form.workTypes !== "research_review"
    || form.targetCount !== defaultCount
    || Boolean(form.author.trim() || form.journal.trim());

  return {
    t,
    form,
    updateForm,
    resetConditions,
    engineMode,
    setEngineMode,
    conditionsActive,
    defaultCount,
    buildParams,
    quickBusy,
    quickPhase,
    runQuickSearch,
    openCnkiSearch,
    cnkiQuery,
    history,
    refreshHistory,
    applyHistory,
    ...webAi,
    error,
    notice,
    setNotice,
    setError,
  };
}

export type DiscoverSearchController = ReturnType<typeof useDiscoverSearch>;
