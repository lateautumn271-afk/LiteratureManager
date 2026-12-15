import { Suspense, lazy, useCallback, useEffect, useRef, useState } from "react";
import {
  Bell,
  Compass,
  Download,
  Library,
  Settings as SettingsIcon,
  ShieldCheck,
  SquareTerminal,
} from "lucide-react";
import { api } from "./api";
import { loadUiState, saveTerminalSize } from "./lib/uiState";
import type { TerminalHandle } from "./components/TerminalDock";
import { LayoutMenu, LayoutRegistryProvider } from "./components/LayoutRegistry";
import AcquirePage from "./pages/AcquirePage";
import DiscoverPage from "./pages/DiscoverPage";
import LibraryPage from "./pages/LibraryPage";
import { I18nProvider, makeT, resolveLanguage } from "./i18n";
import { configureSound, playSound } from "./sound";
import { applyTheme, SYSTEM_QUERY, systemPrefersDark } from "./theme";
import type {
  BibRecordDict,
  Health,
  NavId,
  Overview,
  SessionQueueHandoff,
  SettingsSection,
  Stage3Attention,
  ThemesPayload,
  UiSettings,
} from "./types";

// 导航的 label 存中文原文键，渲染时过 `t()`：语言一换整个壳子跟着换。
const NAV = [
  { id: "discover" as NavId, label: "发现与导入", icon: Compass },
  { id: "download" as NavId, label: "下载与补齐", icon: Download },
  { id: "library" as NavId, label: "文献库", icon: Library },
  { id: "review" as NavId, label: "待核实与报告", icon: ShieldCheck },
];

const NAV_TITLES: Record<NavId, string> = {
  discover: "发现与导入",
  download: "下载与补齐",
  library: "文献库",
  review: "待核实与报告",
};

/**
 * V4.0-W26：终端坞展开时，窄窗口自动收起导航栏的阈值。
 *
 * 1440px 是"横向还能同时容下 248px 导航 + 右侧终端 + 一张 9 列表格"的下限；
 * 比它窄就让导航退成 56px 图标条，把 192px 还给工作区。用户手动点 `LM` 标记
 * 永远优先——那一次点击会把 `autoCollapsed` 清掉，直到终端再次开合才重新判定。
 */
const NAV_AUTO_COLLAPSE_WIDTH = 1440;

/** 系统级"减少动效"偏好：与设置里的 `ui_motion` 走同一条 CSS 分支。 */
const REDUCED_MOTION_QUERY = "(prefers-reduced-motion: reduce)";

function initialNav(): NavId {
  const raw =
    new URLSearchParams(location.search).get("page") ?? location.hash.replace("#", "");
  return NAV.some((item) => item.id === raw) ? (raw as NavId) : "discover";
}

// ---------------------------------------------------------------- lazy dock --
// The terminal is ~290 kB of xterm plus its stylesheet, and most sessions never
// open it. Wave 11 makes it a separate chunk: the first paint ships the shell
// only, and the chunk is fetched the first time the dock is needed.
const loadTerminalDock = () => import("./components/TerminalDock");
const LazyTerminalDock = lazy(loadTerminalDock);

/* V4.3.1-W45B：低频页面挪出首屏包。
 * 「复核报告」要用户主动切过去才看得到；「设置」是覆盖层，平时是关着的。
 * 两者的代码都不该让首屏 `index-*.js` 付代价——首屏只该付「用户马上会看到的」那些。 */
const LazyReviewReportsPage = lazy(() => import("./pages/ReviewReportsPage"));
const LazySettingsShell = lazy(() => import("./pages/SettingsShell"));

/** Wait until the lazy chunk has mounted and published its imperative handle. */
async function waitForTerminalHandle(
  ref: { current: TerminalHandle | null },
  timeoutMs = 8000,
): Promise<TerminalHandle | null> {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (ref.current) return ref.current;
    await new Promise((resolve) => window.setTimeout(resolve, 25));
  }
  return ref.current;
}

export default function App() {
  const [nav, setNav] = useState<NavId>(initialNav);
  const [attention, setAttention] = useState<Stage3Attention | null>(null);
  /** 用户自己按下的折叠（`LM` 标记）：永久有效，除非再点一次。 */
  const [userCollapsed, setUserCollapsed] = useState(false);
  /** 窄窗口 + 终端坞展开时的**自动**折叠：终端一关就还原。 */
  const [autoCollapsed, setAutoCollapsed] = useState(false);
  const collapsed = userCollapsed || autoCollapsed;
  /** V4.2-W33B：收放过渡的 220ms 瞬态标记，见 `shell.css` 的 `.nav.is-toggling`。 */
  const [navToggling, setNavToggling] = useState(false);
  const navMountedRef = useRef(false);
  useEffect(() => {
    // 首帧不触发：只有真正的收放切换才值得短暂牺牲毛玻璃。
    if (!navMountedRef.current) {
      navMountedRef.current = true;
      return;
    }
    setNavToggling(true);
    const timer = window.setTimeout(() => setNavToggling(false), 220);
    return () => window.clearTimeout(timer);
  }, [collapsed]);
  const [themes, setThemes] = useState<ThemesPayload | null>(null);
  const [settings, setSettings] = useState<UiSettings | null>(null);
  const [health, setHealth] = useState<Health | null>(null);
  const [overview, setOverview] = useState<Overview | null>(null);
  const [systemDark, setSystemDark] = useState(systemPrefersDark);
  const [termOpen, setTermOpen] = useState(false);
  // Mounted on the first open and kept mounted afterwards: closing the dock must
  // not tear down live PTY tabs, only hide them.
  const [dockMounted, setDockMounted] = useState(false);
  /** V4.3.1-W43B：服务端 UI 状态读回来之前不写回去，否则会把"上次是展开"覆盖成 false。 */
  const uiStateReady = useRef(false);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [section, setSection] = useState<SettingsSection>("appearance");
  const [queue, setQueue] = useState<BibRecordDict[]>([]);
  /**
   * V4.3-W34：会话队列——与 `queue` 互斥。
   *
   * 它只带一个 `session_id + selection`（几百字节），完整数据留在服务端
   * `sessions.sqlite3` 里；`previewRows` 纯粹给下载页画首屏预览。
   * 两者互斥的原因：Stage-2 一次只跑一批，混着送等于让用户以为两批会一起跑。
   */
  const [sessionQueue, setSessionQueue] = useState<SessionQueueHandoff | null>(null);
  /** 两种队列的合计口径：会话队列用它自己的 `totalCount`，不是预览行数。 */
  const queuedCount = sessionQueue ? sessionQueue.totalCount : queue.length;
  /**
   * V4.3.1-W43B：**下载目标文献库**的唯一持有者。
   *
   * 默认空串——不默默选中第一个库。两页（发现与导入 / 下载与补齐）共用它，
   * 任何一页都不许自己再存一份；Stage-2 跑完时由下载页清空。
   */
  const [downloadLibraryId, setDownloadLibraryId] = useState("");
  /**
   * 文献库清单版本号：发现页与下载页全程挂载（只切 `hidden`），库新增 / 删除 /
   * 重命名后靠它变化触发两页重新拉 `/api/libraries`。
   */
  const [librariesVersion, setLibrariesVersion] = useState(0);

  /** 从会话队列里移出一行：改的是 `selection`，不是内存里的数组。 */
  const removeSessionRow = useCallback((rowId: string) => {
    setSessionQueue((current) => {
      if (!current || !rowId) return current;
      const rowIds = new Set(current.selection.row_ids ?? []);
      let mode = current.selection.mode;
      if (mode === "include_row_ids") {
        rowIds.delete(rowId);
        // 显式点名的集合空了就等于什么都不选，直接清空整个会话队列。
        if (!rowIds.size) return null;
      } else if (mode === "all_confirmed") {
        // 「全部已确认」排除一行要换成 `exclude_row_ids`，服务端不认"从全部里删一个"。
        mode = "exclude_row_ids";
        rowIds.add(rowId);
      } else {
        rowIds.add(rowId);
      }
      const totalCount = Math.max(0, current.totalCount - 1);
      if (!totalCount) return null;
      return {
        ...current,
        selection: { mode, row_ids: Array.from(rowIds) },
        totalCount,
        previewRows: current.previewRows.filter((row) => row.row_id !== rowId),
      };
    });
  }, []);

  /**
   * 「加载更多预览」拉回来的行。
   *
   * 服务端只能按「已确认且有 DOI」翻页，它不知道前端这份选择集排除了谁，所以两件事
   * 必须在这一层做：
   *  1. 去重按 `row_id`——用户可能在预览已经翻过几页之后才改选择集，单纯 `concat`
   *     会出现同一行画两遍、而移除按钮只删掉其中一份的错位；
   *  2. 按 `selection` 过滤——`exclude_row_ids` 里的行不该出现在"我要下载什么"的
   *     预览里，`include_row_ids` 时则只认点过名的那几行。
   */
  const appendSessionPreview = useCallback((rows: BibRecordDict[]) => {
    if (!rows.length) return;
    setSessionQueue((current) => {
      if (!current) return current;
      const picked = new Set(current.selection.row_ids ?? []);
      const mode = current.selection.mode;
      const seen = new Set(current.previewRows.map((row) => String(row.row_id ?? "")));
      const extra = rows.filter((row) => {
        const id = String(row.row_id ?? "");
        if (!id || seen.has(id)) return false;
        if (mode === "include_row_ids" && !picked.has(id)) return false;
        if (mode === "exclude_row_ids" && picked.has(id)) return false;
        seen.add(id);
        return true;
      });
      if (!extra.length) return current;
      return { ...current, previewRows: [...current.previewRows, ...extra] };
    });
  }, []);

  /** 手动入队与送会话队列共用一个出口：来一方就清另一方。 */
  const clearQueues = useCallback(() => {
    setQueue([]);
    setSessionQueue(null);
  }, []);
  const [busy, setBusy] = useState(false);
  const [status, setStatus] = useState("");
  const [fatal, setFatal] = useState("");
  /** 系统「减少动效」偏好：与 `ui_motion` 一起决定是否挂 Reveal 微光。 */
  const [systemReducedMotion, setSystemReducedMotion] = useState(() => {
    if (typeof window === "undefined" || !window.matchMedia) return false;
    return window.matchMedia(REDUCED_MOTION_QUERY).matches;
  });
  /**
   * V3.6-W25：「文献库 → 发现与导入」的一次性交接。
   *
   * `id` 是防重放令牌：发现页消费后立刻回调清空，所以重新切到发现页绝不会用旧
   * 路径覆盖用户当前已暂存的文件。两个页面都常驻挂载，交接必须走 App 这一层。
   */
  const [discoverHandoff, setDiscoverHandoff] = useState<{
    id: number;
    paths: string[];
  } | null>(null);
  // 帮助页的定位锚点：任何页面的 `?` 都通过它跳到具体教程小节。
  const [helpAnchor, setHelpAnchor] = useState("");
  const terminalRef = useRef<TerminalHandle>(null);

  // App 自己不在 Provider 内部（它持有 settings），所以单独算一份 t。
  const lang = resolveLanguage(settings?.ui_language);
  const t = makeT(lang);

  const loadThemes = useCallback(async () => {
    setThemes(await api.get<ThemesPayload>("/api/themes"));
  }, []);

  const loadOverview = useCallback(async () => {
    try {
      const payload = await api.get<Overview>("/api/overview");
      // V3.1-W9：锁冲突时后端返回 200 + ``{ok:false}``。直接 setOverview 会把
      // 顶栏的"15k 文献"抹成"0 文献 · 0 文件"，用户以为库空了。只有真正的
      // 快照才允许覆盖。
      if (payload && payload.ok) setOverview(payload);
    } catch {
      /* a Stage-2 run owns the DB; the acquire page streams progress instead */
    }
  }, []);

  useEffect(() => {
    let alive = true;
    // Theme + settings decide the first frame, so they are fetched together and
    // applied the moment they land (~5 ms). /api/overview counts 15k works and
    // must never sit in front of them: it is fired independently below.
    (async () => {
      try {
        const [themePayload, settingsPayload] = await Promise.all([
          api.get<ThemesPayload>("/api/themes"),
          api.get<{ ok: boolean; settings: UiSettings }>("/api/settings/ui"),
        ]);
        if (!alive) return;
        setThemes(themePayload);
        setSettings(settingsPayload.settings);
      } catch (error) {
        if (!alive) return;
        setFatal(error instanceof Error ? error.message : t("无法连接本地服务"));
      }
    })();
    // Health only feeds the status dot; its failure must not blank the shell.
    (async () => {
      try {
        const healthPayload = await api.get<Health>("/api/health");
        if (alive) setHealth(healthPayload);
      } catch {
        /* cosmetic */
      }
    })();
    void loadOverview();
    return () => {
      alive = false;
    };
  }, [loadOverview]);

  useEffect(() => {
    const query = window.matchMedia(SYSTEM_QUERY);
    const handler = (event: MediaQueryListEvent) => setSystemDark(event.matches);
    query.addEventListener("change", handler);
    return () => query.removeEventListener("change", handler);
  }, []);

  useEffect(() => {
    const query = window.matchMedia(REDUCED_MOTION_QUERY);
    const handler = (event: MediaQueryListEvent) => setSystemReducedMotion(event.matches);
    query.addEventListener("change", handler);
    return () => query.removeEventListener("change", handler);
  }, []);

  /* V4.0-W26：设置加载/保存后立刻同步装饰层。
   *
   * 两条线必须**同时**落地：`data-motion` 决定 CSS 走哪条动效分支，`configureSound`
   * 决定 `sound.ts` 是否合成。少一条就会出现"动效关了但还有声音"这种半成品状态。 */
  useEffect(() => {
    const root = document.documentElement;
    const motion = settings?.ui_motion === "reduced" ? "reduced" : "full";
    root.dataset.motion = motion;
    configureSound({
      enabled: settings?.ui_sound_enabled !== false,
      volume: Number(settings?.ui_sound_volume ?? 0.35),
    });
  }, [settings?.ui_motion, settings?.ui_sound_enabled, settings?.ui_sound_volume]);

  /* V4.0-W26：Reveal 微光。
   *
   * **一个** document 级 `pointermove` + rAF 合并，只给命中的那一个元素写 `--rx` /
   * `--ry`。绝不给表格行逐行挂监听：500 行时那是 500 个处理器，滚一下掉帧。
   * 减少动效时直接不挂（既不测量，也不写变量）。 */
  const reducedMotion = systemReducedMotion || settings?.ui_motion === "reduced";
  useEffect(() => {
    if (reducedMotion) return undefined;
    let frame = 0;
    let pending: { x: number; y: number; target: EventTarget | null } | null = null;
    const apply = () => {
      frame = 0;
      const event = pending;
      pending = null;
      if (!event) return;
      const node = (event.target as Element | null)?.closest?.(
        ".btn.primary, .nav-item, .cmd-trigger",
      );
      if (!(node instanceof HTMLElement)) return;
      const rect = node.getBoundingClientRect();
      if (!rect.width || !rect.height) return;
      node.style.setProperty("--rx", `${event.x - rect.left}px`);
      node.style.setProperty("--ry", `${event.y - rect.top}px`);
    };
    const onMove = (event: PointerEvent) => {
      pending = { x: event.clientX, y: event.clientY, target: event.target };
      if (!frame) frame = window.requestAnimationFrame(apply);
    };
    document.addEventListener("pointermove", onMove, { passive: true });
    return () => {
      document.removeEventListener("pointermove", onMove);
      if (frame) window.cancelAnimationFrame(frame);
    };
  }, [reducedMotion]);

  /* 终端坞开合 → 窄窗口自动收起导航。
   *
   * 只在**状态翻转的那一次**动手（`lastTermOpen` 闸门）：否则用户手动点开导航后，
   * 这个 effect 会因为 `collapsed` 变化再跑一遍，又把导航收回去。 */
  const lastTermOpen = useRef(termOpen);
  useEffect(() => {
    if (lastTermOpen.current === termOpen) return;
    lastTermOpen.current = termOpen;
    playSound("toggle");
    if (termOpen) {
      if (!collapsed && window.innerWidth < NAV_AUTO_COLLAPSE_WIDTH) setAutoCollapsed(true);
    } else {
      setAutoCollapsed(false);
    }
  }, [termOpen, collapsed]);

  useEffect(() => {
    if (!themes?.theme) return;
    applyTheme(themes.theme, systemDark, {
      contrast: settings?.ui_contrast,
      fontFamily: settings?.ui_font_family,
      fontSize: settings?.ui_font_size,
      overrides: settings?.ui_theme_overrides,
    });
  }, [themes, systemDark, settings]);

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.ctrlKey && event.key === "`") {
        event.preventDefault();
        setTermOpen((current) => !current);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  const dock = settings?.ui_terminal_dock ?? "bottom";

  const selectTheme = useCallback(async (id: string) => {
    setBusy(true);
    try {
      await api.post("/api/themes/select", { id });
      /* V4.0.1（Wave 28）：换主题必须同时清掉自定义配色。
       *
       * 线上故障是「Dracula → Win11 浅色」之后背景仍停在 `#252732`：上一套主题的
       * `--lm-bg` 覆盖原样留在 `ui_theme_overrides` 里，叠在新主题上就是深底配深字，
       * 整页读不出来。反向（浅色覆盖叠在 Dracula 上）同样成立。覆盖是**针对某一套
       * 主题**的微调，不是跨主题的全局偏好——换主题就该回到新主题自己的配色。 */
      if (Object.keys(settings?.ui_theme_overrides ?? {}).length) {
        const payload = await api.patch<{ ok: boolean; settings: UiSettings }>(
          "/api/settings/ui",
          { ui_theme_overrides: {} },
        );
        setSettings(payload.settings);
      }
      await loadThemes();
      setStatus(t("已切换 · {id}", { id }));
    } catch (error) {
      setStatus(error instanceof Error ? error.message : t("切换失败"));
    } finally {
      setBusy(false);
    }
  }, [loadThemes, settings?.ui_theme_overrides, t]);

  const reloadThemes = useCallback(async () => {
    setBusy(true);
    try {
      const payload = await api.post<{ ok: boolean; themes: unknown[] }>(
        "/api/themes/reload",
      );
      await loadThemes();
      setStatus(t("已重载 · {n} 套主题", { n: payload.themes.length }));
    } catch (error) {
      setStatus(error instanceof Error ? error.message : t("重载失败"));
    } finally {
      setBusy(false);
    }
  }, [loadThemes]);

  const exportTemplate = useCallback(async () => {
    setBusy(true);
    try {
      const payload = await api.post<{ ok: boolean; path: string }>(
        "/api/themes/template",
        {},
      );
      await loadThemes();
      setStatus(t("模板已生成 · {path}", { path: payload.path }));
    } catch (error) {
      setStatus(error instanceof Error ? error.message : t("生成失败"));
    } finally {
      setBusy(false);
    }
  }, [loadThemes]);

  const openThemeDir = useCallback(async () => {
    try {
      await api.post("/api/themes/open-dir", {});
      setStatus(t("已打开主题目录"));
    } catch (error) {
      setStatus(error instanceof Error ? error.message : t("打开失败"));
    }
  }, []);

  const saveSettings = useCallback(async (patch: Partial<UiSettings>) => {
    setBusy(true);
    try {
      const payload = await api.patch<{ ok: boolean; settings: UiSettings }>(
        "/api/settings/ui",
        patch,
      );
      setSettings(payload.settings);
      await loadThemes();
      setStatus(t("已保存"));
    } catch (error) {
      setStatus(error instanceof Error ? error.message : t("保存失败"));
    } finally {
      setBusy(false);
    }
  }, [loadThemes]);

  const sendPromptToTerminal = useCallback(async (prompt: string) => {
    setTermOpen(true);
    // Kick the chunk off first: `termOpen` alone only renders the Suspense
    // fallback, so the handle is not there yet. Waiting for it is what makes the
    // Stage-3 handoff work on a cold window where the dock never opened before.
    void loadTerminalDock();
    const handle = await waitForTerminalHandle(terminalRef);
    // V3.1-W7: hands the prompt to the user's *default* engine, whatever it is.
    // ``lang`` (not the ``t`` closure) is the dependency so the error text stays
    // in the current language without a new callback identity on every render.
    const sessionId = await handle?.openAgent(prompt);
    if (!sessionId) throw new Error(makeT(lang)("终端不可用"));
  }, [lang]);

  useEffect(() => {
    if (termOpen) setDockMounted(true);
  }, [termOpen]);

  /* V4.3.1-W43B（Q4）：终端展开态跨重启保持。
     读回来之前不写（`uiStateReady`），否则第一次渲染的 `false` 会把"上次是展开"
     覆盖掉——那正是"重启就丢"的另一个入口。 */
  useEffect(() => {
    let alive = true;
    void loadUiState().then((state) => {
      if (!alive) return;
      uiStateReady.current = true;
      if (state.terminalSizes?.open === true) {
        setTermOpen(true);
        setDockMounted(true);
      }
    });
    return () => {
      alive = false;
    };
  }, []);

  useEffect(() => {
    if (!uiStateReady.current) return;
    saveTerminalSize("open", termOpen);
  }, [termOpen]);

  const refreshOverview = useCallback(() => {
    void loadOverview();
  }, [loadOverview]);

  /** 文献库页 `onChanged`：既刷新顶栏概览，也通知两个常驻页重拉库列表。 */
  const handleLibraryChanged = useCallback(() => {
    refreshOverview();
    setLibrariesVersion((v) => v + 1);
  }, [refreshOverview]);

  /**
   * 文献库把选中的 PDF 交出来：切到发现页，并把载荷挂上。
   *
   * 顺序是有意的——先设载荷再切页，发现页挂载/更新时一定能看到它；如果反过来，
   * 页面已经渲染完而 effect 只跑一次，就会漏掉这一批。
   */
  const sendToDiscover = useCallback((paths: string[]) => {
    const clean = Array.from(new Set(paths.map((item) => String(item || "").trim())))
      .filter(Boolean);
    if (!clean.length) return;
    setDiscoverHandoff({ id: Date.now(), paths: clean });
    setNav("discover");
  }, []);

  const openSettings = useCallback((next: SettingsSection) => {
    setSection(next);
    setSettingsOpen(true);
  }, []);

  /** `?` 按钮的统一入口：切到帮助页并带上锚点（帮助页自己负责滚动与高亮）。 */
  const openHelp = useCallback((anchor: string) => {
    setHelpAnchor(String(anchor || ""));
    setSection("help");
    setSettingsOpen(true);
  }, []);

  // Live pages stay mounted: switching tabs must not drop a parsed list, a
  // selected work, or tear down the /ws/pipeline subscription.
  useEffect(() => {
    let cancelled = false;
    const load = async () => {
      /* V4.3.1-W45B：后台窗口不轮询。
         这个徽章只回答"现在有没有活儿要人处理"，窗口在后台时没人看它——每 15 秒
         打一次本机服务纯属浪费。重新可见时立刻补一次，用户切回来就是最新的。 */
      if (document.visibilityState !== "visible") return;
      try {
        const payload = await api.get<{ ok: boolean; attention: Stage3Attention }>(
          "/api/stage3/attention",
        );
        if (!cancelled) setAttention(payload.attention);
      } catch {
        /* the badge is cosmetic: never surface a poll failure */
      }
    };
    void load();
    const timer = window.setInterval(() => void load(), 15000);
    const onVisible = () => {
      if (document.visibilityState === "visible") void load();
    };
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", onVisible);
    };
  }, [nav]);

  const panes = (
    <>
      <div className="pane" hidden={nav !== "discover"}>
        <DiscoverPage
          onOpenHelp={openHelp}
          onOpenSettings={openSettings}
          onSendToTerminal={sendPromptToTerminal}
          handoff={discoverHandoff}
          onHandoffConsumed={() => setDiscoverHandoff(null)}
          onQueue={(records) => {
            setSessionQueue(null);
            setQueue(records);
            setNav("download");
            setStatus(t("已入队 {n} 条", { n: records.length }));
          }}
          onQueueSession={(handoff) => {
            setQueue([]);
            setSessionQueue(handoff);
            setNav("download");
            setStatus(t("已入队 {n} 条", { n: handoff.totalCount }));
          }}
          onOpenQueue={() => setNav("download")}
          targetLibraryId={downloadLibraryId}
          onTargetLibraryChange={setDownloadLibraryId}
          librariesVersion={librariesVersion}
        />
      </div>
      <div className="pane" hidden={nav !== "download"}>
        <AcquirePage
          queue={queue}
          sessionQueue={sessionQueue}
          queuedCount={queuedCount}
          libraryCount={overview?.libraries ?? 0}
          onOpenLibrary={() => setNav("library")}
          onOpenHelp={openHelp}
          onConsumed={clearQueues}
          onRemoveQueued={(index) =>
            setQueue((current) => current.filter((_, position) => position !== index))
          }
          onRemoveSessionRow={removeSessionRow}
          onAppendSessionPreview={appendSessionPreview}
          onClearQueue={clearQueues}
          onSendPrompt={sendPromptToTerminal}
          onNotice={setStatus}
          onOverviewRefresh={refreshOverview}
          targetLibraryId={downloadLibraryId}
          onTargetLibraryChange={setDownloadLibraryId}
          librariesVersion={librariesVersion}
        />
      </div>
      <div className="pane" hidden={nav !== "library"}>
        <LibraryPage
          onChanged={handleLibraryChanged}
          onNotice={setStatus}
          onOpenHelp={openHelp}
          onSendToDiscover={sendToDiscover}
        />
      </div>
      <div className="pane" hidden={nav !== "review"}>
        <Suspense fallback={null}>
          <LazyReviewReportsPage onNotice={setStatus} onOpenSettings={openSettings} />
        </Suspense>
      </div>
    </>
  );

  if (fatal) {
    return (
      <div className="page" style={{ padding: 32 }}>
        <h2 className="page-title">{t("无法连接本地服务")}</h2>
        <p className="empty-note">{fatal}</p>
      </div>
    );
  }

  return (
    <I18nProvider language={settings?.ui_language ?? "auto"}>
      <LayoutRegistryProvider>
      <div className="app">
        <aside className={`nav${collapsed ? " is-collapsed" : ""}${navToggling ? " is-toggling" : ""}`}>
          <div className="nav-head">
            <button
              type="button"
              className="nav-mark"
              title={collapsed ? t("展开导航") : t("收起导航")}
              onClick={() => {
                playSound("tap");
                // 手动点击永远优先：清掉自动折叠标记，再翻转用户的显式选择。
                setAutoCollapsed(false);
                setUserCollapsed((current) => !(current || autoCollapsed));
              }}
            >
              LM
            </button>
            <span className="nav-wordmark">LiteratureManager</span>
          </div>
          <div className="nav-items">
            {NAV.map((item) => {
              const Icon = item.icon;
              return (
                <button
                  key={item.id}
                  className={`nav-item${nav === item.id ? " is-active" : ""}`}
                  onClick={() => {
                    if (nav !== item.id) playSound("tap");
                    setNav(item.id);
                  }}
                  title={t(item.label)}
                >
                  <Icon size={16} />
                  <span className="nav-label">{t(item.label)}</span>
                </button>
              );
            })}
          </div>
          <div className="nav-settings">
            <button
              className="nav-item"
              onClick={() => openSettings("appearance")}
              title={t("设置")}
            >
              <SettingsIcon size={16} />
              <span className="nav-label">{t("设置")}</span>
            </button>
          </div>
          <div className="nav-foot">
            <span className={`dot ${health?.db_locked ? "warn" : "ok"}`} />
            <span className="nav-foot-text">{health?.version ?? "—"}</span>
          </div>
        </aside>

        <div className="shell">
          {/* V4.0-W26：44px 单行顶栏。
           *
           * 顶栏是**唯一**的页面标题来源（Single-Header Law）：页面里不再重复 H1。
           * 原来那三个粗徽章（当前主题名 + 文献数 + 文件数）是纯装饰——主题名在
           * 设置里看得见，两个计数与导航无关，只在该页需要时才以一句灰字出现。 */}
          <header className="topbar">
            <span className="topbar-title">{t(NAV_TITLES[nav])}</span>
            {nav === "library" ? (
              <span className="topbar-count">{t("{n} 文献", { n: overview?.works ?? 0 })}</span>
            ) : null}
            {nav === "download" ? (
              <span className="topbar-count">{t("{n} 文件", { n: overview?.files ?? 0 })}</span>
            ) : null}
            <span className="topbar-spacer" />
            {attention?.active && nav !== "download" ? (
              <button
                className="attention-badge"
                title={t("{who} 有 {n} 篇需要人工处理，点击前往", {
                  who: attention.publisher, n: attention.count,
                })}
                onClick={() => setNav("download")}
              >
                <Bell size={12} />
                {attention.count ? t("{n} 篇待处理", { n: attention.count }) : t("需要人工处理")}
              </button>
            ) : null}
            <div className="topbar-actions">
              {status ? <span className="hint-inline ellip topbar-status">{status}</span> : null}
              {/* V4.0.1（Wave 28）：四页共用的「⊞ 布局」。
                  顶栏是唯一在四个页面上位置与外观都完全相同的地方——它不挤窄分栏、
                  不与任何页面自己的命令条抢宽度，切页时自动换成那一页的预设。 */}
              <LayoutMenu page={nav} />
              <button
                className={`icon-btn${termOpen ? " is-on" : ""}`}
                title={t("终端 (Ctrl+`)")}
                onClick={() => setTermOpen((current) => !current)}
              >
                <SquareTerminal size={16} />
              </button>
            </div>
          </header>

          <div className="body">
            <div className="content">
              {panes}
            </div>
          </div>

          {dockMounted ? (
            <Suspense fallback={null}>
              <LazyTerminalDock
                ref={terminalRef}
                open={termOpen}
                dock={dock}
                onDockChange={(next) => void saveSettings({ ui_terminal_dock: next })}
                onClose={() => setTermOpen(false)}
                onRequestOpen={() => setTermOpen(true)}
                themeKey={themes?.active ?? "win11-system"}
                onNotice={setStatus}
                onAttention={(next) => setAttention(next as Stage3Attention)}
              />
            </Suspense>
          ) : null}
        </div>
      </div>

      {settingsOpen ? (
        <Suspense fallback={null}>
          <LazySettingsShell
            section={section}
            onSection={setSection}
            onClose={() => setSettingsOpen(false)}
            themes={themes}
            systemDark={systemDark}
            settings={settings}
            health={health}
            busy={busy}
            targetAnchor={helpAnchor}
            onOpenHelp={openHelp}
            onSelectTheme={(id) => void selectTheme(id)}
            onReloadThemes={() => void reloadThemes()}
            onTemplate={() => void exportTemplate()}
            onOpenDir={() => void openThemeDir()}
            onSave={(patch) => void saveSettings(patch)}
            onNotice={setStatus}
            onBusy={setBusy}
          />
        </Suspense>
      ) : null}
      </LayoutRegistryProvider>
    </I18nProvider>
  );
}
