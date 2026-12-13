import { getUiSettings, patchUiSetting } from "../api";

/**
 * V4.3.1-W43B（Q4）：页面布局与终端尺寸的**服务端**持久化。
 *
 * 为什么要有这一层：布局以前只写 `localStorage`，而桌面端每次启动都换一个随机端口，
 * 浏览器把 origin 当成新的——重启一次，布局就回到默认值。这里把同一份数据写进
 * `settings.json`（`ui_page_layouts` / `ui_terminal_sizes`），换端口也照样在。
 *
 * 三条规矩：
 *  1. **一个请求**：`loadUiState()` 带 in-flight 去重与缓存，ModuleGrid 与
 *     TerminalDock 同时挂载也只打一次 `/api/settings/ui`。
 *  2. **合并写**：每个写入点只 PATCH 自己那一个键，但键的值是"缓存里的整张表 +
 *     自己的那一格"。谁后写都不会吃掉别人的页面。
 *  3. **防抖 350ms**：拖拽重排/调尺寸每帧都在改状态，一帧一个 PATCH 会把
 *     本机服务打爆。
 */

type Dict = Record<string, unknown>;

export interface UiState {
  pageLayouts: Dict;
  terminalSizes: Dict;
}

const EMPTY: UiState = { pageLayouts: {}, terminalSizes: {} };

let cache: UiState | null = null;
let inflight: Promise<UiState> | null = null;

function asDict(value: unknown): Dict {
  return value && typeof value === "object" && !Array.isArray(value)
    ? { ...(value as Dict) }
    : {};
}

/** 读一次（并发去重）。读不到就回空表——调用方各自有 localStorage 兜底。 */
export function loadUiState(): Promise<UiState> {
  if (cache) return Promise.resolve(cache);
  if (inflight) return inflight;
  inflight = getUiSettings()
    .then((payload) => {
      const next: UiState = {
        pageLayouts: asDict(payload.settings?.ui_page_layouts),
        terminalSizes: asDict(payload.settings?.ui_terminal_sizes),
      };
      cache = next;
      return next;
    })
    .catch(() => {
      /* 读不到就当没有：localStorage 兜底仍然有效，界面不该为此报错 */
      cache = EMPTY;
      return EMPTY;
    })
    .finally(() => {
      inflight = null;
    });
  return inflight;
}

/** 同步读缓存（尚未加载完成时回 `null`，调用方继续用本地兜底）。 */
export function peekUiState(): UiState | null {
  return cache;
}

const timers = new Map<string, number>();

function schedule(key: string, write: () => void): void {
  const previous = timers.get(key);
  if (previous !== undefined) window.clearTimeout(previous);
  const timer = window.setTimeout(() => {
    timers.delete(key);
    write();
  }, 350);
  timers.set(key, timer);
}

/** 记下某页布局（内存缓存先更新，写盘走防抖）。 */
export function savePageLayout(page: string, layout: unknown): void {
  const state = cache ?? (cache = { pageLayouts: {}, terminalSizes: {} });
  state.pageLayouts = { ...state.pageLayouts, [page]: layout };
  schedule("ui_page_layouts", () => {
    void patchUiSetting("ui_page_layouts", { ...state.pageLayouts }).catch(() => {
      /* 写失败不打断用户：下一次改动会再写一次 */
    });
  });
}

/** 记下终端尺寸/停靠态（内存缓存先更新，写盘走防抖）。 */
export function saveTerminalSize(slot: string, value: unknown): void {
  const state = cache ?? (cache = { pageLayouts: {}, terminalSizes: {} });
  state.terminalSizes = { ...state.terminalSizes, [slot]: value };
  schedule("ui_terminal_sizes", () => {
    void patchUiSetting("ui_terminal_sizes", { ...state.terminalSizes }).catch(() => {
      /* 同上：写失败不打断用户 */
    });
  });
}
