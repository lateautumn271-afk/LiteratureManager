/**
 * V4.5 Wave 55：网页 AI（Chrome :9333）与侧栏 Agent 的协作状态机。
 *
 * 负责 `send / watch / capture / cancel` 的实时状态条、`brief/status` 轮询、
 * 提示词复制、粘贴回答导入，以及网页 AI 预设与自定义站点的增删保存。
 * 所有定时器在本钩子卸载时统一清理——`useDiscoverSearch.ts` 只做表单、快检
 * 与历史回填的组合，保持两个文件都在各自行数红线内。
 */
import { useEffect, useRef, useState } from "react";
import { ApiError, api } from "../../api";
import { playSound } from "../../sound";
import type {
  DiscoverySessionSummary,
  SearchParamsDict,
  SearchResultPayload,
  WebAiPreset,
  WebAiWatchSnapshot,
} from "../../types";
import type { T } from "./constants";
import {
  FALLBACK_SITES, WATCH_POLL_MS, isAiBusyStatus,
  type SearchAiStatus,
} from "./searchModel";

export interface SearchWebAiDeps {
  t: T;
  /** 读当前表单构造的检索参数（每次调用取最新值）。 */
  getParams: () => SearchParamsDict;
  /** 会话落库后接管结果表（由 `useDiscoverSearch` 提供）。 */
  adopt: (sessionId: string, summary: DiscoverySessionSummary | null) => void;
  setCnkiQuery: (value: string) => void;
  setError: (value: string) => void;
  setNotice: (value: string) => void;
  refreshHistory: () => void;
  onSendToTerminal: (prompt: string) => Promise<void>;
}

export function useDiscoverSearchWebAi(deps: SearchWebAiDeps) {
  const { t } = deps;
  const [aiStatus, setAiStatus] = useState<SearchAiStatus>("idle");
  const [aiDetail, setAiDetail] = useState("");
  const [aiImportedCount, setAiImportedCount] = useState(0);
  const [presets, setPresets] = useState<WebAiPreset[]>(FALLBACK_SITES);
  const [customSites, setCustomSites] = useState<WebAiPreset[]>([]);
  const [siteId, setSiteId] = useState("deepseek");
  const [defaultSiteId, setDefaultSiteId] = useState("");
  const [autoSend, setAutoSend] = useState(true);
  /** Wave 56A：默认开启「临时/复用对话」——ChatGPT/Claude 进临时无痕，其余复用同对话。 */
  const [ephemeral, setEphemeral] = useState(true);

  const aliveRef = useRef(true);
  const briefTimerRef = useRef<number | null>(null);
  const webTimerRef = useRef<number | null>(null);
  const briefIdRef = useRef("");
  const depsRef = useRef(deps);
  depsRef.current = deps;

  const stop = (ref: { current: number | null }) => {
    if (ref.current !== null) {
      window.clearTimeout(ref.current);
      ref.current = null;
    }
  };

  useEffect(() => {
    aliveRef.current = true;
    void (async () => {
      try {
        const payload = await api.discoverSearchPresets();
        if (!aliveRef.current) return;
        const loaded = payload.presets ?? [];
        if (loaded.length) setPresets(loaded);
        setCustomSites(payload.custom ?? []);
        setDefaultSiteId(payload.default_id || "");
        setSiteId((current) => {
          if (loaded.some((item) => item.id === current)) return current;
          return payload.default_id || loaded[0]?.id || "deepseek";
        });
      } catch {
        /* 预设拉不到就保留内置七家兜底 */
      }
    })();
    return () => {
      aliveRef.current = false;
      stop(briefTimerRef);
      stop(webTimerRef);
    };
  }, []);

  /** 结果落库后的统一收尾：写入计数、切 imported、播完成音、刷新历史。 */
  const finishImport = (
    sessionId: string, result: SearchResultPayload | null, knownCount?: number,
  ) => {
    const summary = result?.session ?? null;
    const view = depsRef.current;
    if (result?.cnki_query) view.setCnkiQuery(result.cnki_query);
    view.adopt(sessionId, summary);
    setAiImportedCount(knownCount ?? summary?.counts?.total
      ?? result?.search_meta?.quality_counts?.total ?? 0);
    setAiStatus("imported");
    setAiDetail("");
    view.setError("");
    view.setNotice("");
    playSound("done");
    view.refreshHistory();
  };

  /* ---------------------------------------------- 网页 AI 状态机与抓回 ---- */
  const applyWatch = (snapshot: WebAiWatchSnapshot | null | undefined) => {
    if (!snapshot) return;
    const status = String(snapshot.status || "idle");
    if (status === "imported") {
      const sid = String(snapshot.session_id || "");
      const result = (snapshot.result ?? null) as SearchResultPayload | null;
      if (sid) {
        finishImport(sid, result, result?.session?.counts?.total);
      } else {
        setAiStatus("imported");
        setAiDetail("");
        playSound("done");
      }
      return;
    }
    if (status === "need_human" || status === "captcha_required") {
      setAiStatus(status);
      setAiDetail(String(snapshot.detail || ""));
      playSound("warn");
      return;
    }
    if (status === "error") {
      const message = String(snapshot.detail || snapshot.error || t("网页 AI 抓取失败"));
      setAiStatus("error");
      setAiDetail(message);
      depsRef.current.setError(message);
      playSound("warn");
      return;
    }
    if (status === "idle") {
      setAiStatus("idle");
      setAiDetail("");
      return;
    }
    if (isAiBusyStatus(status)) {
      setAiStatus(status as SearchAiStatus);
      setAiDetail(String(snapshot.detail || ""));
    }
  };

  const pollWebWatch = () => {
    stop(webTimerRef);
    const tick = async () => {
      try {
        const snapshot = await api.discoverSearchWebAiStatus();
        if (!aliveRef.current) return;
        applyWatch(snapshot);
        const status = String(snapshot.status || "");
        if (["imported", "need_human", "captcha_required", "error"].includes(status)) {
          webTimerRef.current = null;
          return;
        }
        if (!snapshot.running) {
          if (status === "idle") applyWatch(snapshot);
          webTimerRef.current = null;
          return;
        }
        webTimerRef.current = window.setTimeout(() => void tick(), WATCH_POLL_MS);
      } catch {
        if (!aliveRef.current) return;
        webTimerRef.current = window.setTimeout(() => void tick(), WATCH_POLL_MS);
      }
    };
    webTimerRef.current = window.setTimeout(() => void tick(), WATCH_POLL_MS);
  };

  const requireQuery = (): SearchParamsDict | null => {
    const params = depsRef.current.getParams();
    if (!params.query) {
      depsRef.current.setError(t("请先输入研究问题或关键词"));
      playSound("warn");
      return null;
    }
    return params;
  };

  const resetFlow = () => {
    stop(briefTimerRef);
    stop(webTimerRef);
    depsRef.current.setError("");
    depsRef.current.setNotice("");
  };

  const sendToWebAi = async () => {
    const params = requireQuery();
    if (!params) return;
    resetFlow();
    setAiStatus("sending");
    setAiDetail(t("正在把提示词送入网页 AI…"));
    try {
      const payload = await api.discoverSearchWebAiSend({
        site_id: siteId, params, auto_send: autoSend, watch: true, ephemeral,
      });
      if (!aliveRef.current) return;
      if (payload.brief_id) briefIdRef.current = payload.brief_id;
      if (payload.watch) applyWatch(payload.watch);
      else {
        setAiStatus("waiting");
        setAiDetail(t("等待网页 AI 生成回答…"));
      }
      pollWebWatch();
    } catch (caught) {
      if (caught instanceof ApiError && caught.status === 409) {
        const body = caught.payload as { watch?: WebAiWatchSnapshot; detail?: string };
        const status = String(body.watch?.status || "");
        setAiStatus(status === "captcha_required" ? "captcha_required" : "need_human");
        setAiDetail(String(body.detail || body.watch?.detail || caught.message || ""));
        playSound("warn");
        return;
      }
      const message = caught instanceof ApiError
        ? `${caught.code} ${caught.message}` : t("发送到网页 AI 失败");
      setAiStatus("error");
      setAiDetail(message);
      depsRef.current.setError(message);
      playSound("warn");
    }
  };

  const captureWebAi = async () => {
    const params = requireQuery();
    if (!params) return;
    resetFlow();
    setAiStatus("verifying");
    setAiDetail(t("正在读取当前 AI 页并服务端验真…"));
    try {
      const payload = await api.discoverSearchWebAiCapture({
        site_id: siteId, params, brief_id: briefIdRef.current || undefined, import: true,
      });
      if (!aliveRef.current) return;
      const captureStatus = String(
        (payload.capture as { status?: string } | undefined)?.status || "",
      );
      if (payload.imported && payload.session_id) {
        finishImport(payload.session_id, payload.result ?? null,
          payload.result?.session?.counts?.total);
        return;
      }
      if (captureStatus === "generating" || captureStatus === "waiting") {
        setAiStatus("generating");
        setAiDetail(t("网页 AI 还在生成，稍等片刻再点「读取当前 AI 页」"));
        return;
      }
      setAiStatus("idle");
      setAiDetail("");
      depsRef.current.setNotice(t("当前页没有可导入的完整回答，请确认 AI 已输出到结束标记"));
      playSound("tap");
    } catch (caught) {
      if (caught instanceof ApiError && caught.status === 409) {
        const body = caught.payload as { error?: string; detail?: string };
        setAiStatus(String(body.error || "").includes("CAPTCHA")
          ? "captcha_required" : "need_human");
        setAiDetail(String(body.detail || caught.message || ""));
        playSound("warn");
        return;
      }
      const message = caught instanceof ApiError
        ? `${caught.code} ${caught.message}` : t("读取当前 AI 页失败");
      setAiStatus("error");
      setAiDetail(message);
      depsRef.current.setError(message);
      playSound("warn");
    }
  };

  /* -------------------------------------------- 侧栏 Agent 简报轮询 ---- */
  const sendToLocalAgent = async () => {
    const params = requireQuery();
    if (!params) return;
    resetFlow();
    setAiStatus("sending");
    setAiDetail(t("正在准备检索简报并唤起侧栏 Agent…"));
    try {
      const payload = await api.discoverSearchPrompt({ params, for_local_agent: true });
      if (!aliveRef.current) return;
      briefIdRef.current = payload.brief_id;
      if (payload.cnki_query) depsRef.current.setCnkiQuery(payload.cnki_query);
      await depsRef.current.onSendToTerminal(payload.prompt);
      if (!aliveRef.current) return;
      setAiStatus("waiting");
      setAiDetail(t("等待侧栏 Agent 提交结果…"));
      playSound("tap");
      const briefId = payload.brief_id;
      const tick = async () => {
        try {
          const status = await api.discoverSearchBriefStatus(briefId);
          if (!aliveRef.current) return;
          const landed = String(status.submitted_session_id || "");
          if (landed) {
            briefTimerRef.current = null;
            finishImport(landed, null);
            return;
          }
          briefTimerRef.current = window.setTimeout(() => void tick(), WATCH_POLL_MS);
        } catch {
          if (!aliveRef.current) return;
          briefTimerRef.current = window.setTimeout(() => void tick(), WATCH_POLL_MS);
        }
      };
      briefTimerRef.current = window.setTimeout(() => void tick(), WATCH_POLL_MS);
    } catch (caught) {
      if (!aliveRef.current) return;
      const message = caught instanceof ApiError
        ? `${caught.code} ${caught.message}`
        : (caught instanceof Error ? caught.message : t("无法唤起侧栏 Agent"));
      setAiStatus("error");
      setAiDetail(message);
      depsRef.current.setError(message);
      playSound("warn");
    }
  };

  const cancelWebAi = async () => {
    stop(briefTimerRef);
    stop(webTimerRef);
    try {
      await api.discoverSearchWebAiCancel();
    } catch {
      /* 取消失败不阻塞界面复位 */
    }
    setAiStatus((current) => (isAiBusyStatus(current) ? "idle" : current));
    setAiDetail("");
    playSound("tap");
  };

  const dismissAiStatus = () => {
    setAiStatus("idle");
    setAiDetail("");
  };

  /* ------------------------------------------------ 兜底：复制 / 粘贴 ---- */
  const copyPrompt = async () => {
    const params = requireQuery();
    if (!params) return;
    depsRef.current.setError("");
    depsRef.current.setNotice("");
    try {
      const payload = await api.discoverSearchPrompt({ params, for_local_agent: false });
      briefIdRef.current = payload.brief_id;
      if (payload.cnki_query) depsRef.current.setCnkiQuery(payload.cnki_query);
      await navigator.clipboard.writeText(payload.prompt);
      depsRef.current.setNotice(t("已复制提示词：粘贴到任意网页 AI 即可"));
      playSound("tap");
    } catch (caught) {
      if (caught instanceof ApiError) {
        depsRef.current.setError(`${caught.code} ${caught.message}`);
        playSound("warn");
      } else {
        depsRef.current.setNotice(t("无法写入剪贴板，请手动选中复制"));
      }
    }
  };

  const importPastedAi = async (rawText: string) => {
    const params = requireQuery();
    if (!params) return;
    if (!rawText.trim()) {
      depsRef.current.setError(t("请先把 AI 回答粘贴进来"));
      playSound("warn");
      return;
    }
    resetFlow();
    setAiStatus("verifying");
    setAiDetail(t("服务端验真中…"));
    try {
      const payload = await api.discoverSearchImportAi({
        raw_text: rawText, params, brief_id: briefIdRef.current || undefined,
      });
      if (!aliveRef.current) return;
      if (payload.session_id) {
        finishImport(payload.session_id, payload, payload.session?.counts?.total);
        return;
      }
      throw new Error(t("导入的文本里没有可解析的候选文献"));
    } catch (caught) {
      const message = caught instanceof ApiError
        ? `${caught.code} ${caught.message}`
        : (caught instanceof Error ? caught.message : t("导入 AI 回答失败"));
      setAiStatus("error");
      setAiDetail(message);
      depsRef.current.setError(message);
      playSound("warn");
    }
  };

  /* ------------------------------------------------ 自定义站点管理 ---- */
  const savePresets = async (nextSites: WebAiPreset[], nextDefault: string) => {
    try {
      const payload = await api.discoverSearchSavePresets({
        sites: nextSites, default_id: nextDefault,
      });
      if (!aliveRef.current) return false;
      const loaded = payload.presets ?? [];
      if (loaded.length) setPresets(loaded);
      setCustomSites(payload.custom ?? []);
      setDefaultSiteId(payload.default_id || "");
      if (nextDefault) setSiteId(nextDefault);
      depsRef.current.setError("");
      return true;
    } catch (caught) {
      depsRef.current.setError(caught instanceof ApiError
        ? `${caught.code} ${caught.message}` : t("保存自定义站点失败"));
      playSound("warn");
      return false;
    }
  };

  const addCustomSite = async (name: string, url: string) => {
    const trimmedUrl = url.trim();
    if (!trimmedUrl) {
      depsRef.current.setError(t("请填写站点 URL"));
      playSound("warn");
      return false;
    }
    const next: WebAiPreset[] = [
      ...customSites,
      { id: "", name: name.trim() || trimmedUrl, url: trimmedUrl },
    ];
    const ok = await savePresets(next, defaultSiteId);
    if (ok) playSound("tap");
    return ok;
  };

  const removeCustomSite = async (id: string) => {
    const next = customSites.filter((item) => item.id !== id);
    const nextDefault = defaultSiteId === id ? "" : defaultSiteId;
    if (defaultSiteId === id) setSiteId(presets.find((item) => item.builtin)?.id ?? "deepseek");
    if (await savePresets(next, nextDefault)) playSound("tap");
  };

  const setDefaultSite = async (id: string) => {
    if (await savePresets(customSites, id)) {
      setSiteId(id);
      playSound("tap");
    }
  };

  return {
    aiStatus,
    aiDetail,
    aiImportedCount,
    aiBusy: isAiBusyStatus(aiStatus),
    sendToLocalAgent,
    sendToWebAi,
    captureWebAi,
    cancelWebAi,
    dismissAiStatus,
    copyPrompt,
    importPastedAi,
    presets,
    customSites,
    siteId,
    setSiteId,
    defaultSiteId,
    autoSend,
    setAutoSend,
    ephemeral,
    setEphemeral,
    addCustomSite,
    removeCustomSite,
    setDefaultSite,
  };
}

export type DiscoverSearchWebAiController = ReturnType<typeof useDiscoverSearchWebAi>;
