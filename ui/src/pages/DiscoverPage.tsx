import { Fragment, useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Bot,
  CheckCheck,
  ChevronDown,
  ClipboardPaste,
  CircleHelp,
  Copy,
  Download,
  ExternalLink,
  FileText,
  Filter,
  FolderOpen,
  Pause,
  Play,
  RefreshCw,
  Search,
  SearchCheck,
  Settings2,
  ShieldCheck,
  Square,
  Undo2,
  Upload,
  X,
} from "lucide-react";
import { ApiError, api, streamTask } from "../api";
import ActivityBar from "../components/ActivityBar";
import CollapsibleBar from "../components/CollapsibleBar";
import EmptyState from "../components/EmptyState";
import { useLayoutSlot } from "../components/LayoutRegistry";
import ModuleGrid, { type GridHandle, type GridPreset } from "../components/ModuleGrid";
import PopoverMenu, { type PopoverEntry } from "../components/PopoverMenu";
import { formatDuration } from "../components/TaskProgressBar";
import { playSound } from "../sound";
import type {
  AdjudicationResultPayload,
  BibRecordDict,
  DiscoverPayload,
  DiscoverTaskSnapshot,
  DiscoveryCandidatesPayload,
  GrobidStatus,
  LibraryEntry,
  LookupPayload,
  SettingsSection,
  ZoteroCollection,
  ZoteroImportMissingPayload,
  ZoteroMissingItem,
  ZoteroMissingPayload,
} from "../types";
import { useT } from "../i18n";

interface Props {
  onQueue: (records: BibRecordDict[]) => void;
  onOpenHelp: (anchor: string) => void;
  /** 「配置启动途径」直接跳设置页的常规 tab（GROBID 卡就在那儿）。 */
  onOpenSettings: (section: SettingsSection) => void;
  /** Zotero 回流导入后直接跳到下载页：任务已经在库里，不需要再入队一遍。 */
  onOpenQueue: () => void;
  /**
   * V3.5-W24：把一段提示词送进侧栏 Agent。
   *
   * 裁决不是进程内 LLM：脚本只写批次文件，真正的判断发生在用户看得见的侧栏里，
   * 结论再由服务端复核。终端起不来时调用方会抛错，页面据此给出「手动粘贴」的提示。
   */
  onSendToTerminal: (prompt: string) => Promise<void>;
  /**
   * V3.6-W25：文献库交过来的一批本地 PDF 路径。
   *
   * `id` 是防重放令牌——同一个载荷只会被消费一次，消费完立刻回调清空。这样
   * 用户再次切回发现页时，看到的是自己上一次的暂存状态，而不是一份被"重放"的旧
   * 选择。
   */
  handoff?: { id: number; paths: string[] } | null;
  onHandoffConsumed?: () => void;
}

type Status = "confirmed" | "review" | "not_found";

const STATUS_LABEL: Record<Status, string> = {
  confirmed: "已确认",
  review: "待核实",
  not_found: "未找到",
};

const STATUS_CLASS: Record<Status, string> = {
  confirmed: "badge ok",
  review: "badge warn",
  not_found: "badge",
};

/** 芯片顺序固定：DIRECT（引文自带）→ A（自动）→ B（人工/模型）→ C（未定）。 */
const TIER_ORDER: ReadonlyArray<string> = ["DIRECT", "A", "B", "C"];

/** 与后端 `MAX_BATCH_FILES` 同一个上限：超出的部分在前端就挡掉，不发请求。 */
const MAX_STAGE_FILES = 50;

/** 任务落地状态：SSE 收到其中之一就立刻收尾并断开流。 */
const TERMINAL_STATES = new Set(["done", "cancelled", "error"]);

const PRESETS: GridPreset[] = [
  {
    id: "balanced",
    label: "均衡",
    hint: "上下排布，结果撑满下方",
    sizes: {
      input: { w: 12, h: 2 },
      zotero: { w: 12, h: 2 },
      results: { w: 12, h: 4 },
    },
  },
  {
    id: "split",
    label: "宽屏分栏",
    hint: "左输入 5 · 右结果 7",
    sizes: {
      input: { w: 5, h: 6 },
      zotero: { w: 7, h: 3 },
      results: { w: 7, h: 6 },
    },
  },
  {
    id: "list",
    label: "列表优先",
    hint: "精简输入，超大结果表",
    sizes: {
      input: { w: 12, h: 2 },
      zotero: { w: 12, h: 2 },
      results: { w: 12, h: 6 },
    },
  },
];

/** "Copy as path" wraps the value in quotes; nobody wants those in the request. */
function cleanPath(raw: string): string {
  let text = String(raw ?? "").replace(/[\u200b\ufeff]/g, "").trim();
  for (let round = 0; round < 3; round += 1) {
    const edge = text[0];
    if (text.length >= 2 && edge === text[text.length - 1] && (edge === '"' || edge === "'")) {
      text = text.slice(1, -1).trim();
    } else {
      break;
    }
  }
  return text;
}

function looksLikePath(text: string): boolean {
  const value = cleanPath(text);
  return /^[A-Za-z]:[\\/]/.test(value) || value.startsWith("\\\\") || value.startsWith("/");
}

/** 「https://doi.org/10.x/y」「doi:10.x/y」→「10.x/y」；核对面板的输入框只收裸 DOI。 */
function stripDoiPrefix(raw: string): string {
  return String(raw ?? "")
    .trim()
    .replace(/^https?:\/\/(?:dx\.)?doi\.org\//i, "")
    .replace(/^doi:\s*/i, "")
    .trim();
}

/** 与后端 `dofe.is_doi` 同形状：看不懂的就别送去联网查询。 */
const DOI_SHAPE = /^10\.\d{4,9}\/\S{1,255}$/;

function isDoiLike(raw: string): boolean {
  return DOI_SHAPE.test(stripDoiPrefix(raw));
}

/** 默认勾选＝后端已经确认过且带 DOI 的条目；待核实的必须人工过手。 */
function defaultSelection(rows: BibRecordDict[]): Set<number> {
  const picked = new Set<number>();
  rows.forEach((record, index) => {
    if (record.confirmation_status === "confirmed" && record.doi) picked.add(index);
  });
  return picked;
}

/**
 * V4.0-W26：这一行**还没有**任何正式裁决结论。
 *
 * 修复的线上故障：一批 378 条待核实引文，第一批裁决 100 条（8 确认 / 92 拒绝）
 * 之后，前端仍然只按 `confirmation_status !== "confirmed"` 数待裁决，于是那 92 条
 * 被拒条目留在池子里，第二次点击又原样重发同一批，游标永远停在 370。判定必须
 * 同时看 `adjudication_verdict`——`rejected` / `blocked` 也是结论。
 */
function isUnadjudicated(record: BibRecordDict): boolean {
  return record.confirmation_status !== "confirmed" && !record.adjudication_verdict;
}

/** 已经有结论、但结论不是"确认"的行（被拒 / 被拦）：可以随时回看理由。 */
function isAdjudicatedRejected(record: BibRecordDict): boolean {
  return record.adjudication_verdict === "rejected" || record.adjudication_verdict === "blocked";
}

/** 路径的显示名：`…\Papers\ref.pdf` → `ref.pdf`（两种分隔符都认）。 */
function baseName(path: string): string {
  const normalized = cleanPath(path).replace(/[\\/]+$/, "");
  const cut = Math.max(normalized.lastIndexOf("/"), normalized.lastIndexOf("\\"));
  return cut === -1 ? normalized : normalized.slice(cut + 1) || normalized;
}

/** 同一个文件被拖两次不该变成两份上传：按名字+大小+修改时间认身份。 */
function fileKey(file: File): string {
  return `${file.name}::${file.size}::${file.lastModified}`;
}

/**
 * 入队时剥掉批量专用字段。
 *
 * Stage-2 只认 `BibRecord` 的字段，`row_id` / `sources` / `candidates` 是发现页
 * 自己的账本；留在请求体里虽然会被后端过滤掉，但没有理由让它上路。
 *
 * V4.0-W26：`adjudication_verdict` 与 `adjudication_reason` 同样剥掉——它们是
 * 这一页的**游标与说明**，不是书目字段，更不该跟着条目进下载队列。
 */
function toQueueRecord(record: BibRecordDict): BibRecordDict {
  const { row_id: _rowId, sources: _sources, source_count: _count,
    candidates: _candidates, script_note: _note,
    adjudication_verdict: _verdict, adjudication_reason: _reason, ...rest } = record;
  return rest;
}

export default function DiscoverPage({
  onQueue,
  onOpenHelp,
  onOpenSettings,
  onOpenQueue,
  onSendToTerminal,
  handoff = null,
  onHandoffConsumed,
}: Props) {
  const t = useT();
  const [text, setText] = useState("");
  /* V3.5-W23：一次可以选多份文件、多个路径，或者一个文件夹（三选一）。
     混着选没有语义——后端每个任务只认一种输入，界面也就不假装能混。 */
  const [files, setFiles] = useState<File[]>([]);
  const [paths, setPaths] = useState<string[]>([]);
  const [folder, setFolder] = useState("");
  const [recursive, setRecursive] = useState(false);
  const [pathDraft, setPathDraft] = useState("");
  const [capNotice, setCapNotice] = useState("");
  const [useGrobid, setUseGrobid] = useState(true);
  const [offline, setOffline] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [result, setResult] = useState<DiscoverPayload | null>(null);

  /* 长任务：task_id 非空 = 正在跑；快照来自 SSE，暂停/继续/中止都靠它渲染。 */
  const [taskId, setTaskId] = useState("");
  const [task, setTask] = useState<DiscoverTaskSnapshot | null>(null);
  const [aborting, setAborting] = useState(false);
  const [runNotice, setRunNotice] = useState("");
  const [runTone, setRunTone] = useState<"ok" | "warn">("ok");
  const [failures, setFailures] = useState<{ name: string; error: string }[]>([]);

  /* V3.1 Wave 8：GROBID 的实时状态。开着开关却连不上服务，是这一页最常见的
     "为什么解析不出 PDF 字段"——所以状态要直接摆在开关旁边。 */
  const [grobidStatus, setGrobidStatus] = useState<GrobidStatus | null>(null);
  const [grobidStarting, setGrobidStarting] = useState(false);
  const autoStartRef = useRef(false);

  /* 结果行是可编辑的（人工确认 / 撤销 / 补 DOI），但原始快照要留着才撤销得回来。 */
  const [records, setRecords] = useState<BibRecordDict[]>([]);
  const [pristine, setPristine] = useState<BibRecordDict[]>([]);
  const [selected, setSelected] = useState<Set<number>>(new Set());
  const [tier, setTier] = useState("all");
  const [status, setStatus] = useState<"all" | Status>("all");
  const [query, setQuery] = useState("");
  /** 批量结果的「来源文件」筛选：`all` 或某个文件名。 */
  const [sourceFilter, setSourceFilter] = useState("all");
  const [dropping, setDropping] = useState(false);
  /**
   * V4.0-W26：「Agent 已拒 (N)」筛选。
   *
   * 被拒/被拦的行不再回到待裁决池，但它们**没有消失**——理由要能随时回看。这个
   * 开关是唯一的入口，所以它出现在「筛选 ▾」里而不是常驻（低频，且会改变口径）。
   */
  const [showRejected, setShowRejected] = useState(false);
  /**
   * 解析结果落地后，输入卡自动收成 36px 摘要条。
   *
   * 这是"结果表拿 65% 视口"的关键：552 条结果时，输入区再占 300px 就是纯浪费。
   * 用户点「展开输入」可以随时改文件重跑，`clearAll` 会复位。
   */
  const [inputCollapsed, setInputCollapsed] = useState(false);
  /** 当前布局预设（网格条被藏起来后，由命令条里的图标负责切换）。 */
  const [gridPreset, setGridPreset] = useState("balanced");
  const gridRef = useRef<GridHandle>(null);

  /* ---------------------------------------------- V3.5-W24 / V4.0-W26 ----
   * 侧栏 Agent 裁决的全部状态。声明放在这里（而不是裁决代码块旁边）是因为
   * `applyTerminal` 需要调用 `resetAdjudicationState()`，而它定义得更早——
   * `useCallback` 的依赖数组在渲染期求值，后声明的 `const` 会撞上 TDZ。
   */
  const [autoAdjudicate, setAutoAdjudicate] = useState(false);
  const [adjudicateBusy, setAdjudicateBusy] = useState(false);
  const [adjudicateNotice, setAdjudicateNotice] = useState("");
  const [adjudicateBatch, setAdjudicateBatch] = useState("");
  const [adjudication, setAdjudication] = useState<AdjudicationResultPayload | null>(null);
  const [adjudicateApplied, setAdjudicateApplied] = useState(false);
  const autoAdjudicatedRef = useRef<DiscoverPayload | null>(null);

  /** 一批新结果落地 / 清空时归零：批次、结果、提示语、自动裁决闸门全部复位。 */
  const resetAdjudicationState = useCallback(() => {
    setAdjudicateBatch("");
    setAdjudication(null);
    setAdjudicateApplied(false);
    setAdjudicateNotice("");
    autoAdjudicatedRef.current = null;
  }, []);

  /**
   * V4.0-W26：清掉**非 confirmed** 行上的裁决标记。
   *
   * 只给"我想把被拒的再送一遍"这种显式选择用。confirmed 的行不动：它们的
   * `adjudication_verdict === "confirmed"` 与 `confirmation_status` 是同一件事，
   * 清掉就等于把已确认的条目重新变成待核实。
   */
  const resetAdjudicationMarks = useCallback(() => {
    let cleared = 0;
    setRecords((current) => current.map((record) => {
      if (record.confirmation_status === "confirmed" || !record.adjudication_verdict) {
        return record;
      }
      cleared += 1;
      const { adjudication_verdict: _verdict, adjudication_reason: _reason, ...rest } = record;
      return rest;
    }));
    setShowRejected(false);
    resetAdjudicationState();
    setNote(t("已重置 {n} 条裁决标记", { n: cleared }));
    playSound("tap");
  }, [resetAdjudicationState, t]);

  /* 核对面板：一次只展开一条，草稿 DOI 与查询结果跟着它走。 */
  const [openIndex, setOpenIndex] = useState<number | null>(null);
  const [draftDoi, setDraftDoi] = useState("");
  const [lookupBusy, setLookupBusy] = useState(false);
  const [lookup, setLookup] = useState<LookupPayload | null>(null);
  const [note, setNote] = useState("");

  const inputRef = useRef<HTMLInputElement | null>(null);

  const probeGrobid = useCallback(async (): Promise<GrobidStatus | null> => {
    try {
      const next = await api.get<GrobidStatus>("/api/grobid/status");
      setGrobidStatus(next);
      return next;
    } catch {
      return null;
    }
  }, []);

  /* 开关一打开就探一次；关掉时不打扰（用户明确说了这一轮不用 GROBID）。 */
  useEffect(() => {
    if (useGrobid) void probeGrobid();
  }, [useGrobid, probeGrobid]);

  /* 服务真的起来了就把两个"进行中"标记复位，下次掉线还能再拉一次。 */
  useEffect(() => {
    if (grobidStatus?.available) {
      autoStartRef.current = false;
      setGrobidStarting(false);
    }
  }, [grobidStatus?.available]);

  /* 启动最多等 60 秒：轮询不能无限跑下去，否则一个永远起不来的脚本会让页面
     每秒发一次请求。 */
  useEffect(() => {
    if (!grobidStarting) return;
    const timer = window.setTimeout(() => setGrobidStarting(false), 60_000);
    return () => window.clearTimeout(timer);
  }, [grobidStarting]);

  useEffect(() => {
    if (!grobidStarting && !grobidStatus?.starting) return;
    if (grobidStatus?.available) return;
    const timer = window.setInterval(() => void probeGrobid(), 2000);
    return () => window.clearInterval(timer);
  }, [grobidStarting, grobidStatus?.starting, grobidStatus?.available, probeGrobid]);

  /* 自动启动：只在"本来可用 → 现在不可用"的这一次里触发一次（ref 闸门），
     否则每次状态刷新都会再 POST 一遍。
     必须配了启动脚本才动手：没有脚本时静默什么也不做，界面上给按钮。 */
  useEffect(() => {
    if (!useGrobid || offline) return;
    const status = grobidStatus;
    if (!status || status.available) return;
    if (!status.auto_start || !status.launch_configured) return;
    if (autoStartRef.current) return;
    autoStartRef.current = true;
    setGrobidStarting(true);
    void api
      .post<GrobidStatus>("/api/grobid/start", {})
      .then((next) => setGrobidStatus(next))
      .catch(() => {
        autoStartRef.current = false;
        setGrobidStarting(false);
      });
  }, [useGrobid, offline, grobidStatus]);

  const startGrobidManually = async () => {
    setGrobidStarting(true);
    try {
      const next = await api.post<GrobidStatus>("/api/grobid/start", {});
      setGrobidStatus(next);
    } catch (exc) {
      setGrobidStarting(false);
      setError(exc instanceof Error ? exc.message : String(exc));
    }
  };

  /* 预设只存中文键，渲染前过一遍 t()：语言一换布局菜单也跟着换。 */
  const presets = PRESETS.map((preset) => ({
    ...preset,
    label: t(preset.label),
    hint: preset.hint ? t(preset.hint) : undefined,
  }));

  const resetDerived = () => {
    setTier("all");
    setStatus("all");
    setQuery("");
    setSourceFilter("all");
    setShowRejected(false);
    setOpenIndex(null);
    setLookup(null);
    setNote("");
  };

  /* --------------------------------------------------------- V3.5-W23 ----
   * 三种输入共用一个暂存区：选文件 / 选文件夹 / 贴多行路径都只是"换一种来源"。
   * 切换来源时清掉另外两种，因为一个发现任务只认一种输入；留着会让人以为
   * 会一起跑。
   */
  const stageFiles = useCallback((incoming: File[]) => {
    setError("");
    setPaths([]);
    setFolder("");
    setCapNotice("");
    if (!incoming.length) return;
    setFiles((current) => {
      const known = new Set(current.map(fileKey));
      const accepted: File[] = [];
      let dropped = 0;
      for (const item of incoming) {
        const key = fileKey(item);
        if (known.has(key)) continue;
        if (current.length + accepted.length >= MAX_STAGE_FILES) {
          dropped += 1;
          continue;
        }
        known.add(key);
        accepted.push(item);
      }
      if (dropped) {
        setCapNotice(t("最多 {n} 个文件，已忽略多出的 {m} 个", {
          n: MAX_STAGE_FILES,
          m: dropped,
        }));
      }
      return accepted.length ? [...current, ...accepted] : current;
    });
  }, [t]);

  const stagePaths = useCallback((incoming: string[]) => {
    const cleaned = incoming.map(cleanPath).filter(Boolean);
    if (!cleaned.length) return;
    setError("");
    setFiles([]);
    setFolder("");
    setCapNotice("");
    setPaths((current) => {
      const merged = [...current];
      let dropped = 0;
      for (const item of cleaned) {
        if (merged.includes(item)) continue;
        if (merged.length >= MAX_STAGE_FILES) {
          dropped += 1;
          continue;
        }
        merged.push(item);
      }
      if (dropped) {
        setCapNotice(t("最多 {n} 个文件，已忽略多出的 {m} 个", {
          n: MAX_STAGE_FILES,
          m: dropped,
        }));
      }
      return merged;
    });
  }, [t]);

  const stageFolder = useCallback((path: string) => {
    const value = cleanPath(path);
    if (!value) return;
    setError("");
    setFiles([]);
    setPaths([]);
    setFolder(value);
    setRecursive(false);
    setCapNotice("");
  }, []);

  /* V3.6-W25：文献库交过来的一批 PDF。
   *
   * 只做两件事：把它们放进暂存区（复用 `stagePaths`，所以去重、50 条上限、超限
   * 提示全都与手工粘贴一致），然后**立刻清掉交接令牌**。清令牌是重点——不清的话
   * 用户下次切回发现页会看到暂存区被"重放"成旧选择，而他本人什么都没做。
   */
  useEffect(() => {
    if (!handoff || !handoff.paths.length) return;
    stagePaths(handoff.paths);
    setRunTone("ok");
    setRunNotice(t("已接收文献库的 {n} 个 PDF，点「解析」开始", { n: handoff.paths.length }));
    onHandoffConsumed?.();
  }, [handoff, stagePaths, onHandoffConsumed, t]);

  const removeFile = (index: number) => {
    setFiles((current) => current.filter((_item, position) => position !== index));
    setCapNotice("");
  };

  const removePath = (index: number) => {
    setPaths((current) => current.filter((_item, position) => position !== index));
    setCapNotice("");
  };

  const pickFolder = useCallback(async () => {
    try {
      const payload = await api.pickFolder(folder || undefined);
      if (payload?.cancelled) return;
      if (payload?.path) stageFolder(payload.path);
    } catch (caught) {
      setError(caught instanceof ApiError ? `${caught.code} ${caught.message}` : t("无法打开文件夹选择框"));
    }
  }, [folder, stageFolder, t]);

  const commitPathDraft = useCallback(() => {
    const lines = pathDraft.split(/[\r\n]+/).map(cleanPath).filter(Boolean);
    if (!lines.length) return;
    stagePaths(lines);
    setPathDraft("");
  }, [pathDraft, stagePaths]);

  /* 结果落地：一次把 result / records / pristine / selected 全部对齐。 */
  const applyTerminal = useCallback((snapshot: DiscoverTaskSnapshot) => {
    setTaskId("");
    setTask(snapshot);
    setBusy(false);
    setAborting(false);
    const payload = (snapshot.result ?? null) as DiscoverPayload | null;
    if (payload && Array.isArray(payload.records)) {
      setResult(payload);
      setRecords(payload.records);
      setPristine(payload.records);
      setSelected(defaultSelection(payload.records));
      resetDerived();
      // V4.0-W26：结果一落地就把输入卡收成摘要条——新的一批记录本身不带
      // `adjudication_verdict`，所以裁决标记在这里**自动**归零，不需要额外清理。
      setInputCollapsed(payload.records.length > 0);
      resetAdjudicationState();
    }
    setFailures(payload?.failed_files ?? []);
    if (snapshot.state === "error") {
      setRunTone("warn");
      setRunNotice(snapshot.message || t("解析失败"));
      playSound("warn");
      return;
    }
    const stopped = snapshot.state === "cancelled" || Boolean(payload?.cancelled);
    if (stopped) {
      setRunTone("warn");
      setRunNotice(t("已中止 · 已保留已完成条目（{n} 条）", {
        n: payload?.records?.length ?? 0,
      }));
      playSound("warn");
      return;
    }
    setRunTone("ok");
    setRunNotice(t("解析完成：{n} 条", { n: payload?.records?.length ?? 0 }));
    playSound("success");
  }, [t, resetAdjudicationState]);

  /* SSE 断线的兜底：先补一次快照，还没落地就按 1 秒轮询，直到终态或卸载。 */
  const refetchTask = useCallback(async (id: string) => {
    try {
      const payload = await api.get<{ ok: boolean; task: DiscoverTaskSnapshot }>(
        `/api/tasks/${encodeURIComponent(id)}`,
      );
      if (!payload?.task) throw new Error("missing task");
      setTask(payload.task);
      if (TERMINAL_STATES.has(payload.task.state)) applyTerminal(payload.task);
      return payload.task.state;
    } catch {
      return "";
    }
  }, [applyTerminal]);

  /**
   * 跟随一个发现任务到终态。
   *
   * 必须真的断开：`streamTask` 返回的是 abort 函数，卸载或换任务时调用它，
   * 否则服务端会一直轮询到任务结束，页面切走也停不下来。
   */
  useEffect(() => {
    if (!taskId) return undefined;
    let closed = false;
    let detach: (() => void) | null = null;
    let timer: number | null = null;

    const stop = () => {
      closed = true;
      if (timer !== null) window.clearTimeout(timer);
      detach?.();
    };

    const poll = async () => {
      if (closed) return;
      const state = await refetchTask(taskId);
      if (closed || TERMINAL_STATES.has(state)) return;
      timer = window.setTimeout(() => void poll(), 1000);
    };

    detach = streamTask(taskId, {
      onEvent: (event, raw) => {
        if (closed) return;
        const snapshot = raw as DiscoverTaskSnapshot;
        if (!snapshot || typeof snapshot.state !== "string") return;
        setTask(snapshot);
        const terminal = TERMINAL_STATES.has(snapshot.state)
          || event === "done" || event === "cancelled" || event === "error";
        if (terminal) {
          stop();
          applyTerminal(snapshot);
        }
      },
      onClose: () => {
        if (!closed) void poll();
      },
      onError: () => {
        if (!closed) void poll();
      },
    });

    return stop;
  }, [taskId, applyTerminal, refetchTask]);

  const parse = useCallback(async () => {
    const stagedCount = files.length + paths.length;
    if (!stagedCount && !folder && !text.trim()) {
      setError(t("请粘贴路径、选择文件或输入内容"));
      return;
    }
    setBusy(true);
    setError("");
    setRunNotice("");
    setFailures([]);
    setAborting(false);
    setResult(null);
    setRecords([]);
    setPristine([]);
    setSelected(new Set());
    resetDerived();
    try {
      let payload;
      if (files.length) {
        const form = new FormData();
        for (const item of files) form.append("file", item);
        form.append("use_grobid", useGrobid ? "1" : "0");
        form.append("offline", offline ? "1" : "0");
        payload = await api.discoverStartUpload(form);
      } else if (folder) {
        payload = await api.discoverStart({
          folder_path: folder,
          recursive,
          use_grobid: useGrobid,
          offline,
        });
      } else if (paths.length) {
        payload = await api.discoverStart({
          file_paths: paths,
          use_grobid: useGrobid,
          offline,
        });
      } else {
        payload = await api.discoverStart({
          text,
          use_grobid: useGrobid,
          offline,
        });
      }
      setTask(payload.task);
      setTaskId(payload.task_id);
      // 新的一轮解析：输入卡必须是展开的（用户刚点的就是它），裁决状态归零。
      setInputCollapsed(false);
      resetAdjudicationState();
    } catch (caught) {
      setBusy(false);
      setError(caught instanceof Error ? caught.message : t("解析失败"));
      playSound("warn");
    }
  }, [files, paths, folder, recursive, text, useGrobid, offline, t, resetAdjudicationState]);

  const togglePause = useCallback(async () => {
    if (!taskId) return;
    try {
      if (task?.paused) await api.resumeTask(taskId);
      else await api.pauseTask(taskId);
    } catch (caught) {
      setError(caught instanceof ApiError
        ? `${caught.code} ${caught.message}`
        : t("无法切换暂停状态"));
    }
  }, [taskId, task?.paused, t]);

  const abortTask = useCallback(async () => {
    if (!taskId || aborting) return;
    setAborting(true);
    try {
      await api.cancelTask(taskId);
    } catch (caught) {
      setAborting(false);
      setError(caught instanceof ApiError
        ? `${caught.code} ${caught.message}`
        : t("中止解析失败"));
    }
  }, [taskId, aborting, t]);

  /** One icon, three inputs: local paths are staged, everything else (DOI list,
      citation, JSON batch) is appended to the text area. */
  const pasteClipboard = useCallback(async () => {
    let raw = "";
    try {
      raw = (await navigator.clipboard.readText()) ?? "";
    } catch {
      setError(t("无法读取剪贴板，请直接粘贴到下方输入框"));
      return;
    }
    const value = raw.trim();
    if (!value) {
      setError(t("剪贴板是空的"));
      return;
    }
    const lines = value.split(/[\r\n]+/).map(cleanPath).filter(Boolean);
    if (lines.length && lines.every(looksLikePath)) {
      stagePaths(lines);
      return;
    }
    setFiles([]);
    setPaths([]);
    setFolder("");
    setText((current) => (current.trim() ? `${current.trim()}\n${value}` : value));
    setError("");
  }, [stagePaths]);

  const clearAll = () => {
    setText("");
    setPathDraft("");
    setFiles([]);
    setPaths([]);
    setFolder("");
    setRecursive(false);
    setCapNotice("");
    setResult(null);
    setRecords([]);
    setPristine([]);
    setSelected(new Set());
    setFailures([]);
    setRunNotice("");
    setError("");
    setInputCollapsed(false);
    resetDerived();
    resetAdjudicationState();
  };

  /* 统计一律从当前 records 现算：后端给的 counts/tier_counts 是解析那一刻的
     快照，人工确认后不跟着变，芯片上就会出现「已确认 7」但表里只有 6 行。 */
  const counts = useMemo(() => {
    const out = { total: records.length, confirmed: 0, review: 0, not_found: 0 };
    for (const record of records) {
      if (record.confirmation_status === "review") out.review += 1;
      else if (record.confirmation_status === "not_found") out.not_found += 1;
      else out.confirmed += 1;
    }
    return out;
  }, [records]);

  const tierCounts = useMemo(() => {
    const out: Record<string, number> = {};
    for (const record of records) {
      const key = record.tier ?? "C";
      out[key] = (out[key] ?? 0) + 1;
    }
    return out;
  }, [records]);

  const tiers = useMemo(() => {
    const known = TIER_ORDER.filter((name) => tierCounts[name]);
    const extra = Object.keys(tierCounts).filter((name) => !TIER_ORDER.includes(name));
    return [...known, ...extra];
  }, [tierCounts]);

  /** 批量结果的来源清单：后端给的顺序就是合并顺序，不重排。 */
  const sourceNames = useMemo(() => result?.sources ?? [], [result]);

  /* 只有在"确实是批量"时才多画一列：单文件解析多一列空白纯属噪音。 */
  const showSourceColumn = useMemo(
    () => sourceNames.length > 1 || records.some((record) => (record.source_count ?? 0) >= 2),
    [sourceNames, records],
  );

  const rows = useMemo(() => {
    const needle = query.trim().toLowerCase();
    const out: Array<{ record: BibRecordDict; index: number }> = [];
    records.forEach((record, index) => {
      // V4.0-W26：「Agent 已拒」是一个**口径**，不是叠加的第三层芯片。开启时只
      // 看被拒/被拦的行，其余筛选条件照常生效（用户可以再按档位收窄）。
      if (showRejected && !isAdjudicatedRejected(record)) return;
      if (tier !== "all" && (record.tier ?? "C") !== tier) return;
      if (status !== "all" && record.confirmation_status !== status) return;
      if (sourceFilter !== "all" && !(record.sources ?? []).includes(sourceFilter)) return;
      if (needle) {
        const hay = `${record.doi ?? ""} ${record.title ?? ""} ${record.raw_citation ?? ""}`
          .toLowerCase();
        if (!hay.includes(needle)) return;
      }
      out.push({ record, index });
    });
    return out;
  }, [records, tier, status, query, sourceFilter, showRejected]);

  const selectable = (record: BibRecordDict) =>
    record.confirmation_status === "confirmed" && Boolean(record.doi);

  const toggle = (index: number) => {
    playSound("toggle");
    setSelected((current) => {
      const next = new Set(current);
      if (next.has(index)) next.delete(index);
      else next.add(index);
      return next;
    });
  };

  const selectAllConfirmed = () => {
    setSelected(defaultSelection(records));
  };

  /** 人工判定：状态→confirmed、来源→human、档位→B，并顺手勾上（下一步就是入队）。 */
  const confirmRow = (index: number) => {
    setRecords((current) => current.map((record, i) => (i === index
      ? { ...record, confirmation_status: "confirmed", decided_by: "human", tier: "B" }
      : record)));
    setSelected((current) => new Set(current).add(index));
    setNote(t("已标记为人工确认"));
  };

  /** 撤销＝回滚到解析那一刻的这条原始记录，不猜「上一版」。 */
  const undoRow = (index: number) => {
    const source = pristine[index];
    if (!source) return;
    setRecords((current) => current.map((record, i) => (i === index ? { ...source } : record)));
    setSelected((current) => {
      const next = new Set(current);
      if (selectable(source)) next.add(index);
      else next.delete(index);
      return next;
    });
    setLookup(null);
    setDraftDoi(stripDoiPrefix(source.doi ?? ""));
    setNote(t("已撤销人工确认"));
  };

  const toggleReview = (index: number) => {
    if (openIndex === index) {
      setOpenIndex(null);
      setNote("");
      return;
    }
    setOpenIndex(index);
    setDraftDoi(stripDoiPrefix(records[index]?.doi ?? ""));
    setLookup(null);
    setNote("");
  };

  const copyDoi = async (doi: string) => {
    try {
      await navigator.clipboard.writeText(doi);
      setNote(t("已复制 DOI"));
    } catch {
      setNote(t("无法写入剪贴板，请手动选中复制"));
    }
  };

  /** 联网只查注册接口（Crossref→OpenAlex），查到什么就填什么，查不到留白。 */
  const lookupRow = async (index: number) => {
    const doi = stripDoiPrefix(draftDoi);
    if (!isDoiLike(doi)) {
      setNote(t("DOI 形状不合法：应以 10.xxxx/ 开头"));
      return;
    }
    setLookupBusy(true);
    setNote("");
    try {
      const payload = await api.post<LookupPayload>("/api/discover/lookup-doi", { doi });
      setLookup(payload);
      if (!payload.found) {
        setNote(t("注册接口没有返回书目，仍需人工核对"));
        return;
      }
      const meta = payload.metadata;
      setRecords((current) => current.map((record, i) => {
        if (i !== index) return record;
        const patched: BibRecordDict = { ...record, doi: payload.doi };
        if (meta.title) patched.title = meta.title;
        if (meta.first_author_family) patched.first_author_family = meta.first_author_family;
        if (meta.authors.length) patched.authors = meta.authors;
        if (typeof meta.year === "number") patched.year = meta.year;
        if (meta.journal) patched.journal = meta.journal;
        if (meta.volume) patched.volume = meta.volume;
        if (meta.pages) patched.pages = meta.pages;
        if (meta.kind) patched.kind = meta.kind;
        return patched;
      }));
      setNote(t("已按注册接口补全书目"));
    } catch (caught) {
      setLookup(null);
      setNote(caught instanceof ApiError
        ? t("查询失败：{msg}", { msg: caught.message })
        : t("查询失败：网络不可用"));
    } finally {
      setLookupBusy(false);
    }
  };

  /** 人工核实落定：合法 DOI 就顺手写回去，然后确认＋勾选。 */
  const markVerified = (index: number) => {
    const doi = stripDoiPrefix(draftDoi);
    setRecords((current) => current.map((record, i) => {
      if (i !== index) return record;
      return {
        ...record,
        ...(isDoiLike(doi) ? { doi } : {}),
        confirmation_status: "confirmed",
        decided_by: "human",
        tier: "B",
      };
    }));
    setSelected((current) => new Set(current).add(index));
    setNote(t("已核实并勾选"));
  };

  /** 已勾选条目里的裸 DOI，去重后按行输出：丢进别的工具一次粘完。 */
  const pickedDois = useMemo(() => {
    const out: string[] = [];
    records.forEach((record, index) => {
      if (!selected.has(index) || !selectable(record)) return;
      const doi = stripDoiPrefix(record.doi ?? "");
      if (doi && !out.includes(doi)) out.push(doi);
    });
    return out;
  }, [records, selected]);

  const copyPickedDois = async () => {
    if (!pickedDois.length) return;
    try {
      await navigator.clipboard.writeText(pickedDois.join("\n"));
      setNote(t("已复制 {n} 条 DOI", { n: pickedDois.length }));
    } catch {
      setNote(t("无法写入剪贴板，请手动选中复制"));
    }
  };

  const queue = useCallback(() => {
    const picked = records
      .filter((record, index) => selected.has(index) && selectable(record))
      .map(toQueueRecord);
    if (!picked.length) return;
    onQueue(picked);
  }, [records, selected, onQueue]);

  /* --------------------------------------------------------- V3.5-W24 ----
   * 侧栏 Agent 裁决：脚本只写一个批次文件，真正的判断发生在用户看得见的侧栏里，
   * 结论回来还要过服务端的 ADR-0002 硬门。这一页只做三件事：送提示词、轮询结果、
   * 把 confirmed 的行应用到列表（`pristine` 一个字节都不动，撤销随时能回滚）。
   *
   * 没有这一层时，"模型说这篇是它"就等于"入库"，那是 v7.2–v7.7 那条子进程链路的
   * 老毛病；现在 blocked / rejected 也是正式结论，页面上必须如实显示。
   *
   * 状态声明在文件靠上的位置（与 records 同组）：`applyTerminal` 需要在这里
   * 调用 `resetAdjudicationState()`，而它比本段更早定义。
   */

  /** V4.0-W26：只数**还没有结论**的行。被拒/被拦的行不再回到池子里。 */
  const pendingCount = useMemo(() => records.filter(isUnadjudicated).length, [records]);

  /** 被拒 + 被拦的总数：「筛选 ▾」里的入口与徽章都用它。 */
  const adjudicatedRejectedCount = useMemo(
    () => records.filter(isAdjudicatedRejected).length,
    [records],
  );

  const startAdjudication = useCallback(async () => {
    if (!records.length || adjudicateBusy) return;
    // `row_id` 是这一轮唯一的对账键。缺了就先补一个（后端对缺省值用同一个公式），
    // 否则 Agent 提交回来的结论无法安全落回某一行——宁可当场补齐，不做模糊匹配。
    const staged = records.map((record, index) => (
      record.row_id
        ? record
        : { ...record, row_id: `r${String(index + 1).padStart(4, "0")}` }
    ));
    if (staged.some((record, index) => record !== records[index])) setRecords(staged);
    // V4.0-W26：**只发还没有结论的行**。这是"同一批被拒条目被无限重发"的正面修复：
    // 游标必须真的前进（378 → 278 → 178 → 78 → 0），否则第二次点击就是在重放。
    const pending = staged.filter(isUnadjudicated);
    // 锚点仍然取**全部**已确认标题：它们提供"同一份参考目录里已确认的著作"上下文，
    // 与被裁决的行是不是同一批无关。
    const anchors = staged
      .filter((record) => record.confirmation_status === "confirmed" && record.title)
      .map((record) => String(record.title));
    const excludeRowIds = staged
      .filter((record) => Boolean(record.adjudication_verdict) && record.row_id)
      .map((record) => String(record.row_id));
    if (!pending.length) {
      setAdjudicateNotice(t("没有待裁决条目：全部都有结论了"));
      return;
    }

    setAdjudicateBusy(true);
    setAdjudicateNotice("");
    setAdjudication(null);
    setAdjudicateApplied(false);
    try {
      const payload = await api.adjudicatePrepare({
        records: pending,
        source_name: result?.source_name ?? "",
        anchors,
        exclude_row_ids: excludeRowIds,
      });
      setAdjudicateBatch(payload.batch_id);
      setAdjudicateNotice(
        t("裁决批次已就绪：{n} 条（择一 {d} / 补 DOI {r}）", {
          n: payload.total,
          d: payload.decide_count,
          r: payload.recover_count,
        }),
      );
      try {
        await onSendToTerminal(payload.prompt);
      } catch {
        // 批次已经落盘了：终端起不来不影响 Agent 自己按技能去读。
        setAdjudicateNotice(t("批次已写好，但侧栏终端不可用：请手动把提示词粘贴进终端"));
      }
    } catch (caught) {
      setAdjudicateNotice(caught instanceof ApiError
        ? `${caught.code} ${caught.message}`
        : t("写裁决批次失败"));
      playSound("warn");
    } finally {
      setAdjudicateBusy(false);
    }
  }, [records, result, onSendToTerminal, adjudicateBusy, t]);

  /* 2.5 秒一轮：Agent 提交是个外部事件，除了轮询没有别的信号。
     found 一次就停——结果不会原地改写，用户还没点「应用到列表」时更不该再拉。 */
  useEffect(() => {
    if (!adjudicateBatch) return undefined;
    let closed = false;
    let timer: number | null = null;
    const tick = async () => {
      if (closed) return;
      let landed = false;
      try {
        const payload = await api.adjudicateResult(adjudicateBatch);
        if (closed) return;
        if (payload.found && (payload.decisions?.length ?? 0) > 0) {
          setAdjudication(payload);
          setAdjudicateNotice("");
          landed = true;
        }
      } catch {
        // 轮询失败不打扰：Agent 可能正写到一半，下一轮再试。
      }
      if (closed || landed) return;
      timer = window.setTimeout(() => void tick(), 2500);
    };
    void tick();
    return () => {
      closed = true;
      if (timer !== null) window.clearTimeout(timer);
    };
  }, [adjudicateBatch]);

  /* 打开「解析后自动唤起侧栏裁决」时，一次解析只自动发起一次（ref 闸门防重入）。 */
  useEffect(() => {
    if (!autoAdjudicate || !result) return;
    if (autoAdjudicatedRef.current === result) return;
    autoAdjudicatedRef.current = result;
    if (records.some(isUnadjudicated)) {
      void startAdjudication();
    }
  }, [autoAdjudicate, result, records, startAdjudication]);

  const applyAdjudication = useCallback(() => {
    const decisions = adjudication?.decisions ?? [];
    if (!decisions.length) return;
    const byRow = new Map(decisions.map((decision) => [decision.row_id, decision]));
    // 先算清楚"哪几行真的会变成 confirmed"：setState 的 updater 是延迟执行的，
    // 在里面累加计数会在 StrictMode 下重复，也会让提示语永远是 0。
    const acceptedIndexes = new Set<number>();
    records.forEach((record, index) => {
      const decision = record.row_id ? byRow.get(record.row_id) : undefined;
      if (decision?.verdict === "confirmed" && decision.doi) acceptedIndexes.add(index);
    });
    setRecords((current) => current.map((record) => {
      const decision = record.row_id ? byRow.get(record.row_id) : undefined;
      if (!decision) return record;
      // V4.0-W26：**三种结论都要落标记**。`rejected` / `blocked` 也是结论——只记
      // 理由而不记 verdict，下一批就会把它们重新算进"待裁决"，这正是游标卡死的
      // 原因。`adjudication_verdict` 是游标，`adjudication_reason` 是给人看的说明。
      const verdict = decision.verdict;
      const reason = decision.reason;
      if (verdict !== "confirmed" || !decision.doi) {
        return { ...record, adjudication_verdict: verdict, adjudication_reason: reason };
      }
      const meta = decision.metadata ?? {};
      const patched: BibRecordDict = {
        ...record,
        doi: decision.doi,
        confirmation_status: "confirmed",
        decided_by: "llm",
        tier: "B",
        adjudication_verdict: "confirmed",
        adjudication_reason: reason,
      };
      if (meta.title) patched.title = meta.title;
      if (meta.first_author_family) patched.first_author_family = meta.first_author_family;
      if (meta.authors?.length) patched.authors = meta.authors;
      if (typeof meta.year === "number") patched.year = meta.year;
      if (meta.journal) patched.journal = meta.journal;
      if (meta.volume) patched.volume = meta.volume;
      if (meta.pages) patched.pages = meta.pages;
      if (meta.kind) patched.kind = meta.kind;
      return patched;
    }));
    setSelected((current) => {
      const next = new Set(current);
      acceptedIndexes.forEach((index) => next.add(index));
      return next;
    });
    setAdjudicateApplied(true);
    setAdjudicateNotice(t("已应用 Agent 裁决：确认 {n} 条，其余保留原状态", {
      n: acceptedIndexes.size,
    }));
    playSound("success");
    // 这一批的结论已经落回列表：批次文件不再需要轮询，避免下一次解析被旧批次干扰。
    setAdjudicateBatch("");
  }, [adjudication, records, t]);

  const dismissAdjudication = useCallback(() => {
    setAdjudication(null);
    setAdjudicateBatch("");
    setAdjudicateApplied(false);
    setAdjudicateNotice(t("已忽略这批裁决"));
  }, [t]);

  /* --------------------------------------------------------- V3.2-W16 ----
   * Agent hand-off: `literature-discovery` writes `staging_discovery/candidates.json`;
   * we detect it once on mount, and the user can pull it into this table with one
   * click. Nothing is imported behind their back — the file is only *detected*.
   */
  const [candidates, setCandidates] = useState<DiscoveryCandidatesPayload | null>(null);
  const [candidateBusy, setCandidateBusy] = useState(false);
  const [candidateNotice, setCandidateNotice] = useState("");

  const checkCandidates = useCallback(async () => {
    setCandidateBusy(true);
    try {
      const payload = await api.discoveryCandidates();
      setCandidates(payload);
      setCandidateNotice(
        payload.found && payload.summary
          ? t("Agent 清单：{n} 篇（中文 {zh} / 英文 {en}，含 DOI {doi}）", {
              n: payload.summary.total,
              zh: payload.summary.zh_count,
              en: payload.summary.en_count,
              doi: payload.summary.with_doi,
            })
          : "",
      );
    } catch (caught) {
      // A missing file is not an error (found:false); a *parse* failure is, and
      // the server's code is what the user can act on.
      setCandidates(null);
      setCandidateNotice(
        caught instanceof ApiError ? `${caught.code} ${caught.message}` : t("清单解析失败"),
      );
    } finally {
      setCandidateBusy(false);
    }
  }, [t]);

  useEffect(() => {
    void checkCandidates();
  }, [checkCandidates]);

  const loadCandidates = useCallback(() => {
    const incoming = candidates?.records ?? [];
    if (!incoming.length) return;
    setRecords(incoming);
    setPristine(incoming);
    setSelected(new Set(incoming.map((_record, index) => index)));
    setTier("all");
    setStatus("all");
    setQuery("");
    setNote(t("已从清单载入 {n} 条", { n: incoming.length }));
    onQueue(incoming);
  }, [candidates, onQueue, t]);

  /* --------------------------------------------------------- V3.3-W18 ----
   * 反方向：Zotero 里「有条目、却没有本地 PDF」的文献回流进下载队列。
   *
   * 两个端点：`GET /api/zotero/missing-pdfs` 只读扫描（分类可筛），
   * `POST /api/zotero/import-missing` 只把这批条目的元数据与一个 QUEUED
   * 任务写进目标库——PDF 由 Stage-2/3 去拿，绝不在 Zotero 里搬文件。
   *
   * 全部只读：扫描是服务端复制快照读完即删，Zotero 那边一个字节都不动；
   * 分类下拉与目标库都只是「范围」，不是权限。
   */
  const [zoteroMissing, setZoteroMissing] = useState<ZoteroMissingPayload | null>(null);
  const [zoteroCollectionList, setZoteroCollectionList] = useState<ZoteroCollection[]>([]);
  const [zoteroCollection, setZoteroCollection] = useState("");
  const [zoteroPicked, setZoteroPicked] = useState<Set<string>>(new Set());
  const [zoteroBusy, setZoteroBusy] = useState(false);
  const [zoteroNotice, setZoteroNotice] = useState("");
  const [zoteroImported, setZoteroImported] = useState<ZoteroImportMissingPayload | null>(
    null,
  );
  const [libraries, setLibraries] = useState<LibraryEntry[]>([]);
  const [targetLibrary, setTargetLibrary] = useState("");

  useEffect(() => {
    let cancelled = false;
    void (async () => {
      try {
        const payload = await api.zoteroCollections();
        if (!cancelled) setZoteroCollectionList(payload.collections ?? []);
      } catch {
        // 没装 Zotero = 空下拉；这是正常状态，不该在页面上喊错。
      }
      try {
        const payload = await api.get<{ ok: boolean; libraries: LibraryEntry[] }>(
          "/api/libraries",
        );
        if (!cancelled) {
          setLibraries(payload.libraries ?? []);
          setTargetLibrary((current) => current || payload.libraries?.[0]?.id || "");
        }
      } catch {
        /* 库列表读不到就留空，导入按钮自然禁用 */
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  const scanZoteroMissing = useCallback(async () => {
    setZoteroBusy(true);
    setZoteroNotice("");
    setZoteroImported(null);
    try {
      const payload = await api.zoteroMissingPdfs(zoteroCollection || undefined);
      setZoteroMissing(payload);
      setZoteroCollectionList(payload.collections ?? []);
      setZoteroPicked(new Set((payload.items ?? []).map((item) => item.item_key)));
      setZoteroNotice(
        t("缺 PDF {total} · 无附件 {no_pdf} · 断链 {broken}", {
          total: payload.total,
          no_pdf: payload.no_pdf_count,
          broken: payload.broken_link_count,
        }),
      );
    } catch (caught) {
      setZoteroMissing(null);
      setZoteroPicked(new Set());
      setZoteroNotice(
        caught instanceof ApiError ? `${caught.code} ${caught.message}` : t("扫描失败"),
      );
    } finally {
      setZoteroBusy(false);
    }
  }, [t, zoteroCollection]);

  const toggleZoteroItem = useCallback((key: string) => {
    setZoteroPicked((current) => {
      const next = new Set(current);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  }, []);

  const zoteroItemCount = zoteroMissing?.items.length ?? 0;
  const zoteroAllPicked = zoteroItemCount > 0 && zoteroPicked.size === zoteroItemCount;
  const pickAllZotero = useCallback(() => {
    setZoteroPicked(
      zoteroAllPicked
        ? new Set()
        : new Set((zoteroMissing?.items ?? []).map((item) => item.item_key)),
    );
  }, [zoteroAllPicked, zoteroMissing]);

  const openInZotero = useCallback(
    async (selectUri: string) => {
      try {
        await api.zoteroOpen(selectUri);
      } catch (caught) {
        setZoteroNotice(
          caught instanceof ApiError ? `${caught.code} ${caught.message}`
            : t("无法唤起 Zotero"),
        );
      }
    },
    [t],
  );

  const importZoteroMissing = useCallback(async () => {
    if (!targetLibrary || !zoteroPicked.size) return;
    setZoteroBusy(true);
    setZoteroNotice("");
    try {
      const payload = await api.zoteroImportMissing({
        library_id: targetLibrary,
        item_keys: Array.from(zoteroPicked),
        collection_key: zoteroCollection || undefined,
      });
      setZoteroImported(payload);
      setZoteroNotice(
        t("已导入 {n} 篇（已存在 {m}，跳过 {k}）", {
          n: payload.imported,
          m: payload.skipped_existing,
          k: payload.rejected,
        }),
      );
    } catch (caught) {
      setZoteroImported(null);
      setZoteroNotice(
        caught instanceof ApiError ? `${caught.code} ${caught.message}`
          : t("导入失败"),
      );
    } finally {
      setZoteroBusy(false);
    }
  }, [t, targetLibrary, zoteroCollection, zoteroPicked]);

  const stagedCount = files.length + paths.length + (folder ? 1 : 0);
  const hasLocalInput = stagedCount > 0;
  const stageText = hasLocalInput
    ? offline
      ? t("正在离线本地解析文件…")
      : useGrobid
        ? t("正在解析文件（GROBID → 交叉核验）…")
        : t("正在解析文件…")
    : offline
      ? t("正在离线本地解析…")
      : t("正在解析 DOI / 引文…");

  /* --------------------------------------------------------- V3.5-W23 ----
   * 双层进度：文件层（第几份 / 共几份）与条目层（当前文件里核验到第几条）。
   *
   * 进度条按"已完成文件数 + 当前文件内的比例"折算——引文总数要等每份 PDF
   * 解析完才知道，拿不到就别假装有分母。解析（extract）阶段一律走不确定波纹。
   */
  const live = Boolean(taskId);
  const meta = (task?.meta ?? {}) as Record<string, unknown>;
  const metaNumber = (key: string): number => {
    const value = Number(meta[key]);
    return Number.isFinite(value) ? value : 0;
  };
  const fileIndex = metaNumber("file_index");
  const fileTotal = metaNumber("file_total") || Number(task?.total) || 0;
  const refDone = metaNumber("ref_done");
  const refTotal = metaNumber("ref_total");
  const filePhase = String(meta["file_phase"] ?? "");
  const fileName = String(meta["file_name"] ?? "") || (task?.current_item ?? "");
  const extracting = live && (filePhase === "extract" || task?.state === "queued");
  const livePercent = (() => {
    if (!fileTotal) return 0;
    const fraction = refTotal > 0 ? Math.min(1, refDone / refTotal) : 0;
    const completed = Math.max(0, fileIndex - 1) + fraction;
    return Math.round(Math.min(1, completed / fileTotal) * 100);
  })();
  const paused = Boolean(task?.paused) || task?.state === "paused";
  const stopping = aborting || Boolean(task?.cancelled);

  const grobidDot = !grobidStatus
    ? "dot"
    : grobidStatus.available
      ? "dot ok"
      : grobidStarting || grobidStatus.starting
        ? "dot warn"
        : "dot err";
  /* 只在"这一轮要用 GROBID"时提示不可用：用户勾了「离线」还说 GROBID 没开
     就是纯噪音。 */
  const grobidOffline = Boolean(
    useGrobid && !offline && grobidStatus && !grobidStatus.available,
  );
  const grobidWarming = Boolean(grobidStarting || grobidStatus?.starting);

  /* ------------------------------------------------------------- 菜单项 ---- */

  /* 「筛选 ▾」的全部二级条件。一级只留"状态分段 + 搜索"两件，其余收进弹层：
     档位、来源文件、被拒口径、重置标记——它们都是低频且会改变结果口径的操作。 */
  const filterItems: PopoverEntry[] = [
    {
      id: "tier-all",
      label: t("全档"),
      checked: tier === "all",
      onSelect: () => setTier("all"),
    },
    ...tiers.map((name) => ({
      id: `tier-${name}`,
      label: name,
      hint: String(tierCounts[name] ?? 0),
      checked: tier === name,
      onSelect: () => setTier(name),
    })),
    ...(sourceNames.length > 1
      ? [
          { id: "src-sep", divider: true } as PopoverEntry,
          {
            id: "src-all",
            label: t("全部来源"),
            checked: sourceFilter === "all",
            onSelect: () => setSourceFilter("all"),
          } as PopoverEntry,
          ...sourceNames.map((name) => ({
            id: `src-${name}`,
            label: baseName(name),
            hint: String(
              records.filter((record) => (record.sources ?? []).includes(name)).length,
            ),
            checked: sourceFilter === name,
            onSelect: () => setSourceFilter(name),
          } as PopoverEntry)),
        ]
      : []),
    { id: "reject-sep", divider: true } as PopoverEntry,
    {
      id: "rejected",
      label: t("Agent 已拒 ({n})", { n: adjudicatedRejectedCount }),
      checked: showRejected,
      disabled: !adjudicatedRejectedCount,
      onSelect: () => setShowRejected((current) => !current),
    },
    {
      id: "reset-marks",
      label: t("重置裁决标记"),
      icon: <Undo2 size={13} />,
      disabled: !adjudicatedRejectedCount,
      onSelect: resetAdjudicationMarks,
    },
  ];

  /* 布局预设：网格自带的工具条被藏起来，入口由顶栏的「⊞ 布局」统一提供
     （V4.0.1 Wave 28：四页同一个位置、同一个按钮，不再各藏各的）。 */
  useLayoutSlot({
    page: "discover",
    presets,
    presetId: gridPreset,
    choose: (id) => {
      const preset = presets.find((item) => item.id === id);
      if (preset) gridRef.current?.choosePreset(preset.id);
    },
  });

  /* 二级筛选是否生效：决定「筛选 ▾」右上角那个小圆点。 */
  const filterActive = tier !== "all" || sourceFilter !== "all" || showRejected;

  /* 解析选项里是否有非默认值：决定 ⚙ 上的小圆点（离线 / 关 GROBID / 自动裁决）。 */
  const optionsActive = offline || !useGrobid || autoAdjudicate;

  const statusOptions: Array<{ id: "all" | Status; label: string; n: number }> = [
    { id: "all", label: t("全部"), n: counts.total },
    { id: "confirmed", label: t("已确认"), n: counts.confirmed },
    { id: "review", label: t("待核实"), n: counts.review },
    { id: "not_found", label: t("未找到"), n: counts.not_found },
  ];

  /* ---------------------------------------------------------- 输入卡 ------ */

  const stagedChips = (
    <div className="cmd-bar file-bar">
      <span className="cmd-meta">{t("{n} 个文件", { n: stagedCount })}</span>
      {folder ? (
        <label className="file-check" title={t("连同子文件夹一起解析")}>
          <input
            type="checkbox"
            checked={recursive}
            disabled={live}
            onChange={(event) => setRecursive(event.target.checked)}
          />
          {t("包含子文件夹")}
        </label>
      ) : null}
      <div className="chips file-chips">
        {files.map((item, index) => (
          <span className="chip file-chip" key={fileKey(item)} title={item.name}>
            <span className="file-chip-name">{item.name}</span>
            {live ? null : (
              <button className="chip-x" title={t("移除")} onClick={() => removeFile(index)}>
                <X size={10} />
              </button>
            )}
          </span>
        ))}
        {paths.map((item, index) => (
          <span className="chip file-chip mono" key={item} title={item}>
            <span className="file-chip-name">{baseName(item)}</span>
            {live ? null : (
              <button className="chip-x" title={t("移除")} onClick={() => removePath(index)}>
                <X size={10} />
              </button>
            )}
          </span>
        ))}
        {folder ? (
          <span className="chip file-chip" title={folder}>
            <FolderOpen size={11} />
            <span className="file-chip-name">{baseName(folder)}</span>
            {live ? null : (
              <button
                className="chip-x"
                title={t("移除")}
                onClick={() => {
                  setFolder("");
                  setRecursive(false);
                }}
              >
                <X size={10} />
              </button>
            )}
          </span>
        ) : null}
      </div>
      {capNotice ? <span className="cmd-meta is-warn">{capNotice}</span> : null}
    </div>
  );

  const inputSummary = (
    <div className="cmd-bar">
      <FileText size={13} className="muted" />
      <span className="cmd-title">{t("已解析")}</span>
      <span className="cmd-meta" title={result?.source_name || undefined}>
        {t("{n} 条", { n: counts.total })}
        {failures.length ? ` · ${t("含 {n} 份失败", { n: failures.length })}` : ""}
        {result?.source_name ? ` · ${result.source_name}` : ""}
      </span>
      {runTone === "warn" && runNotice ? (
        <span className="cmd-meta is-warn ellip" title={runNotice}>{runNotice}</span>
      ) : null}
      <span className="spacer" />
      <button
        className="cmd-trigger"
        onClick={() => {
          playSound("expand");
          setInputCollapsed(false);
        }}
      >
        <ChevronDown size={13} /> {t("展开输入")}
      </button>
      <button className="cmd-trigger" onClick={clearAll}>
        <X size={13} /> {t("清空")}
      </button>
    </div>
  );

  const inputExpanded = (
    <>
      {/* V4.0.1（Wave 28）：宽屏分栏下左卡只有 5 列宽，这条命令条必须**自己换行**，
          而不是把「开始解析」压成竖排的「始 / 解」。路径框先缩（`flex: 1 1 140px`），
          按钮 `flex-shrink: 0`，空间不够时整条折成两行。 */}
      <div className="cmd-bar discover-cmd">
        <label className="search is-grow" title={t("本地文件完整路径（可多行）")}>
          <FileText size={13} />
          <input
            className="input bare mono"
            placeholder={t("粘贴本地路径，多行可批量，如 …\\Papers\\ref.pdf")}
            value={pathDraft}
            spellCheck={false}
            disabled={live}
            onChange={(event) => setPathDraft(event.target.value)}
            onPaste={(event) => {
              const pasted = event.clipboardData.getData("text");
              const lines = pasted.split(/[\r\n]+/).map(cleanPath).filter(Boolean);
              if (!lines.length || !lines.every(looksLikePath)) return;
              event.preventDefault();
              stagePaths(lines);
              setPathDraft("");
            }}
            onKeyDown={(event) => {
              if (event.key === "Enter") {
                event.preventDefault();
                commitPathDraft();
              }
              if (event.key === "Escape") setPathDraft("");
            }}
          />
          {pathDraft ? (
            <button className="icon-btn mini" title={t("清空")} onClick={() => setPathDraft("")}>
              <X size={12} />
            </button>
          ) : null}
        </label>
        <button
          className="icon-btn"
          title={t("选择文件（PDF / TXT / JSON，可多选）")}
          disabled={live}
          onClick={() => inputRef.current?.click()}
        >
          <Upload size={15} />
        </button>
        <input
          ref={inputRef}
          className="sr-only"
          type="file"
          multiple
          accept=".pdf,.txt,.json"
          onChange={(event) => {
            stageFiles(Array.from(event.target.files ?? []));
            event.target.value = "";
          }}
        />
        <button
          className="icon-btn"
          title={t("选择文件夹（批量解析其中的 PDF / TXT / JSON）")}
          disabled={live}
          onClick={() => void pickFolder()}
        >
          <FolderOpen size={15} />
        </button>
        <button
          className="icon-btn"
          title={t("从剪贴板导入（路径 / DOI / 引文 / JSON）")}
          disabled={live}
          onClick={() => void pasteClipboard()}
        >
          <ClipboardPaste size={15} />
        </button>
        <button
          className="btn primary"
          onClick={() => void parse()}
          disabled={live}
          title={hasLocalInput
            ? t("批量解析：逐份解析后合并去重，可暂停 / 中止")
            : t("解析粘贴的 DOI / 引文")}
        >
          <FileText size={13} /> {hasLocalInput ? t("开始批量解析") : t("开始解析")}
        </button>

        {/* ⚙ 解析选项：GROBID / 离线 / 自动裁决 / Agent 清单 / 清空。
            这些开关一天改不了一次，没有理由各占一行。 */}
        <PopoverMenu
          label={t("解析选项")}
          iconOnly
          active={optionsActive}
          trigger={<Settings2 size={15} />}
          width={300}
          panelClassName="is-options"
        >
          <div className="popover-row">
            <span className="popover-row-label">GROBID</span>
            <span
              className={grobidDot}
              title={!grobidStatus
                ? t("尚未检测")
                : grobidStatus.available
                  ? t("GROBID 已就绪")
                  : grobidWarming
                    ? t("GROBID 正在启动")
                    : t("GROBID 未连接")}
            />
            <button
              className={`switch${useGrobid ? " is-on" : ""}`}
              role="switch"
              aria-checked={useGrobid}
              title={t(useGrobid ? "PDF 走 GROBID 解析：开启" : "PDF 走 GROBID 解析：关闭")}
              onClick={() => {
                playSound("toggle");
                setUseGrobid((value) => !value);
              }}
            >
              <span className="knob" />
            </button>
          </div>
          <p className="popover-note">
            {!grobidStatus
              ? t("尚未检测")
              : grobidStatus.available
                ? t("GROBID 已就绪")
                : grobidWarming
                  ? t("正在后台启动 GROBID…（首次启动要几十秒）")
                  : t("GROBID 未连接：PDF 会退回内置解析器")}
          </p>
          {grobidOffline ? (
            <div className="popover-row">
              {grobidStatus?.launch_configured ? (
                <button className="btn tiny primary" onClick={() => void startGrobidManually()}>
                  <Play size={11} /> {t("启动 GROBID")}
                </button>
              ) : (
                <button className="btn tiny" onClick={() => onOpenSettings("general")}>
                  {t("配置启动途径")}
                </button>
              )}
              <button className="btn tiny subtle" onClick={() => void probeGrobid()}>
                <RefreshCw size={11} /> {t("重新检测")}
              </button>
              <button
                className="icon-btn mini help-dot"
                title={t("查看 GROBID 配置教程")}
                onClick={() => onOpenHelp("grobid-setup")}
              >
                <CircleHelp size={12} />
              </button>
            </div>
          ) : null}

          <div className="popover-row">
            <span className="popover-row-label">{t("离线")}</span>
            <button
              className={`switch${offline ? " is-on" : ""}`}
              role="switch"
              aria-checked={offline}
              title={t(offline ? "离线仅本地解析：开启" : "离线仅本地解析：关闭")}
              onClick={() => {
                playSound("toggle");
                setOffline((value) => !value);
              }}
            >
              <span className="knob" />
            </button>
          </div>

          <div className="popover-row">
            <span
              className="popover-row-label"
              title={t("解析完成后自动写下裁决批次，并把提示词送进侧栏 Agent")}
            >
              {t("解析后自动唤起侧栏裁决")}
            </span>
            <button
              className={`switch${autoAdjudicate ? " is-on" : ""}`}
              role="switch"
              aria-checked={autoAdjudicate}
              disabled={live}
              title={t("解析完成后自动写下裁决批次，并把提示词送进侧栏 Agent")}
              onClick={() => {
                playSound("toggle");
                setAutoAdjudicate((value) => !value);
              }}
            >
              <span className="knob" />
            </button>
          </div>

          <div className="popover-sep" />
          <button
            className="popover-item"
            disabled={candidateBusy}
            title={t("读取 staging_discovery/candidates.json（Agent 调研清单）")}
            onClick={() => {
              playSound("tap");
              void checkCandidates();
            }}
          >
            <span className="popover-icon"><SearchCheck size={13} /></span>
            <span className="popover-label">{t("检测 Agent 调研清单")}</span>
            {candidateBusy ? <RefreshCw size={12} className="popover-hint" /> : null}
          </button>
          <button
            className="popover-item"
            disabled={live}
            onClick={() => {
              playSound("tap");
              clearAll();
            }}
          >
            <span className="popover-icon"><X size={13} /></span>
            <span className="popover-label">{t("清空")}</span>
          </button>
        </PopoverMenu>
      </div>

      {stagedCount ? stagedChips : null}

      <textarea
        className="input area"
        rows={3}
        placeholder={t("DOI、引文或 JSON 批次")}
        value={text}
        spellCheck={false}
        disabled={live}
        onChange={(event) => setText(event.target.value)}
      />

      {/* Agent 调研清单只在**真的存在**时占一行：没有时它只是 ⚙ 里的一个动作。 */}
      {candidates?.found && candidates.summary ? (
        <div className="cmd-bar candidate-bar">
          <span className="badge accent" title={candidates.path}>
            {t("Agent 清单：{n} 篇（中文 {zh} / 英文 {en}，含 DOI {doi}）", {
              n: candidates.summary.total,
              zh: candidates.summary.zh_count,
              en: candidates.summary.en_count,
              doi: candidates.summary.with_doi,
            })}
          </span>
          <span className="spacer" />
          <button
            className="btn tiny"
            disabled={!candidates.records.length}
            onClick={loadCandidates}
            title={t("把清单里的条目放进本页并转交下载队列，仅导入元数据，不下载")}
          >
            <Download size={12} /> {t("导入到下载队列")}
          </button>
        </div>
      ) : null}
      {candidateNotice && !candidates?.found ? (
        <span className="cmd-meta is-warn">{candidateNotice}</span>
      ) : null}

      {error ? <span className="hint-inline err">{error}</span> : null}

      {/* V3.5-W23：活进度条。两层标签（文件 / 条目）+ 暂停 + 中止。 */}
      {live ? (
        <div
          className={`task-bar${paused ? " is-paused" : ""}${stopping ? " is-cancelled" : ""}`}
          data-testid="discover-progress"
          data-state={task?.state ?? "running"}
        >
          <div className="task-bar-row">
            <span className={`badge ${paused ? "warn" : "accent"}`}>
              {paused ? t("已暂停") : extracting ? t("正在解析文件") : t("正在联网核验")}
            </span>
            {fileTotal > 0 ? (
              <span className="badge mono task-bar-count">
                {t("文件 {done}/{total}", { done: Math.max(1, fileIndex), total: fileTotal })}
              </span>
            ) : null}
            {fileName ? (
              <span className="hint-inline ellip task-bar-msg" title={fileName}>
                {fileName}
              </span>
            ) : null}
            <span className="spacer" />
            <span className="task-bar-time mono">
              {t("已用 {elapsed}", { elapsed: formatDuration(task?.elapsed_ms) })}
            </span>
            {task?.pausable ? (
              <button
                className="btn tiny"
                onClick={() => void togglePause()}
                title={paused
                  ? t("继续：从暂停处接着核验")
                  : t("暂停：在下一个条目之前停下，已完成的不会丢")}
              >
                {paused ? <Play size={11} /> : <Pause size={11} />}
                {paused ? t("继续") : t("暂停")}
              </button>
            ) : null}
            {stopping ? (
              <span className="badge warn">{t("正在中止…")}</span>
            ) : task?.cancellable ? (
              <button
                className="btn tiny"
                onClick={() => void abortTask()}
                title={t("中止：保留已完成条目，未开始的保持不动")}
              >
                <Square size={10} /> {t("中止")}
              </button>
            ) : null}
          </div>

          <div
            className={`progress task-bar-track${extracting && !paused ? " is-indeterminate" : ""}`}
            role="progressbar"
            aria-valuemin={0}
            aria-valuemax={100}
            aria-valuenow={extracting ? undefined : livePercent}
          >
            <div
              className="progress-fill"
              style={extracting ? { width: "38%" } : { width: `${livePercent}%` }}
            />
          </div>

          <div className="task-bar-row">
            <span className="badge mono">
              {t("联网核验 {done}/{total}", {
                done: refDone,
                total: refTotal || 0,
              })}
            </span>
            <span className="badge ok">{t("已确认 {n}", { n: metaNumber("confirmed") })}</span>
            <span className="badge warn">{t("待核实 {n}", { n: metaNumber("review") })}</span>
            <span className="badge">{t("未找到 {n}", { n: metaNumber("not_found") })}</span>
            <span className="spacer" />
            {String(task?.current_item ?? "") && !extracting ? (
              <span className="hint-inline ellip mono" title={String(task?.current_item ?? "")}>
                {String(task?.current_item ?? "")}
              </span>
            ) : null}
          </div>
        </div>
      ) : busy ? (
        <ActivityBar label={stageText} />
      ) : null}

      {runNotice ? (
        <div className={`run-strip${runTone === "warn" ? " is-warn" : " is-ok"}`}>
          <span className={`badge ${runTone === "warn" ? "warn" : "ok"}`}>{runNotice}</span>
          {failures.length ? (
            <span
              className="hint-inline ellip"
              title={failures.map((item) => `${item.name}: ${item.error}`).join("\n")}
            >
              {t("有 {n} 份文件解析失败", { n: failures.length })}
            </span>
          ) : null}
          <span className="spacer" />
          <button className="btn tiny subtle" onClick={() => setRunNotice("")}>
            {t("收起")}
          </button>
        </div>
      ) : null}
      {grobidOffline ? (
        <div className="grobid-strip">
          <span className={`dot ${grobidWarming ? "warn" : "err"}`} />
          <span className="grobid-text">
            {grobidWarming
              ? t("正在后台启动 GROBID…（首次启动要几十秒）")
              : t("GROBID 未打开：PDF 会退回内置解析器，字段可能不全")}
          </span>
          <span className="spacer" />
          {grobidWarming ? null : (
            <>
              {grobidStatus?.launch_configured ? (
                <button className="btn tiny primary" onClick={() => void startGrobidManually()}>
                  <Play size={11} /> {t("启动 GROBID")}
                </button>
              ) : (
                <button className="btn tiny" onClick={() => onOpenSettings("general")}>
                  {t("配置启动途径")}
                </button>
              )}
              <button className="btn tiny subtle" onClick={() => void probeGrobid()}>
                <RefreshCw size={11} /> {t("重新检测")}
              </button>
            </>
          )}
        </div>
      ) : null}
    </>
  );

  /* ---------------------------------------------------------- 结果表 ------ */

  const resultBody = result ? (
    <div className="card grow discover-results">
      {/* 单行筛选条：状态分段 + 搜索 + 「筛选 ▾」。
          原来是四行（页头徽章 + 状态芯片 + 档位芯片 + 来源下拉 + 搜索框），
          光筛选就吃掉 160px 高度。 */}
      <div className="cmd-bar result-bar">
        <div className="seg-control" role="tablist" aria-label={t("按状态筛选")}>
          {statusOptions.map((option) => (
            <button
              key={option.id}
              role="tab"
              aria-selected={status === option.id}
              className={status === option.id ? "is-active" : ""}
              onClick={() => {
                if (status !== option.id) playSound("tap");
                setStatus(option.id);
              }}
            >
              {option.label}
              <span className="seg-n">{option.n}</span>
            </button>
          ))}
        </div>
        <label className="search">
          <Search size={13} />
          <input
            className="input bare"
            placeholder={t("过滤 DOI / 标题")}
            value={query}
            onChange={(event) => setQuery(event.target.value)}
          />
        </label>
        <span className="spacer" />
        {showRejected ? (
          <span className="stat-inline is-warn">{t("只看 Agent 已拒")}</span>
        ) : null}
        {result.file_count && result.file_count > 1 ? (
          <span className="stat-inline" title={(result.sources ?? []).join("\n")}>
            {t("{n} 个文件", { n: result.file_count })}
          </span>
        ) : null}
        <PopoverMenu
          label={t("筛选")}
          trigger={<><Filter size={13} /> {t("筛选")}</>}
          active={filterActive}
          items={filterItems}
          width={260}
          align="end"
        />
      </div>

      {/* V3.5-W24：Agent 交回结论后的摘要条。拦截数必须显示——
          它才是"模型给了 DOI 但没过门"的可见证据。 */}
      {adjudication?.summary ? (
        <div className="cmd-bar adjudicate-bar">
          <Bot size={13} className="muted" />
          <span
            className="badge accent"
            title={adjudication.path ? String(adjudication.path) : undefined}
          >
            {t("Agent 已裁决：确认 {ok} · 恢复 {recovered} · 拒绝 {rejected} · 拦截 {blocked}", {
              ok: adjudication.summary.confirmed,
              recovered: adjudication.summary.recovered,
              rejected: adjudication.summary.rejected,
              blocked: adjudication.summary.blocked,
            })}
          </span>
          {adjudication.auto_validated ? (
            <span
              className="badge warn"
              title={t("这份结果不是通过工具提交的，服务端已就地重新过了一遍 ADR-0002 硬门")}
            >
              {t("已自动复核")}
            </span>
          ) : null}
          <span className="spacer" />
          {adjudicateNotice ? <span className="hint-inline ellip">{adjudicateNotice}</span> : null}
          <button
            className="btn tiny primary"
            disabled={adjudicateApplied}
            title={t("把 confirmed 的行写进列表并勾选；拦截与拒绝只留理由，状态不变")}
            onClick={applyAdjudication}
          >
            <CheckCheck size={12} /> {adjudicateApplied ? t("已应用") : t("应用到列表")}
          </button>
          <button className="btn tiny subtle" onClick={dismissAdjudication}>
            {t("忽略")}
          </button>
        </div>
      ) : adjudicateBatch || adjudicateNotice ? (
        <div className="cmd-bar adjudicate-bar">
          <Bot size={13} className="muted" />
          {adjudicateNotice ? (
            <span className="hint-inline ellip">{adjudicateNotice}</span>
          ) : null}
          <span className="spacer" />
          {adjudicateBatch && !adjudicateNotice ? (
            <span className="badge">{t("等待侧栏 Agent 提交裁决…")}</span>
          ) : null}
          {adjudicateBatch ? (
            <button className="btn tiny subtle" onClick={dismissAdjudication}>
              {t("停止等待")}
            </button>
          ) : null}
        </div>
      ) : null}

      <div className="table-wrap">
        <table className="table">
          <thead>
            <tr>
              <th className="c-check" />
              <th className="c-num">#</th>
              <th className="c-tier">{t("档")}</th>
              <th className="c-status">{t("状态")}</th>
              <th>DOI</th>
              <th>{t("标题")}</th>
              {showSourceColumn ? <th className="c-source">{t("来源")}</th> : null}
              <th className="c-year">{t("年")}</th>
              <th className="c-ops">{t("操作")}</th>
            </tr>
          </thead>
          <tbody>
            {rows.map(({ record, index }) => {
              const canPick = selectable(record);
              const statusKey = record.confirmation_status as Status;
              const isOpen = openIndex === index;
              const canConfirm = Boolean(record.doi) && isDoiLike(record.doi ?? "");
              return (
                <Fragment key={`row-${index}`}>
                  <tr className={`${canPick ? "" : "is-muted"}${isOpen ? " is-open" : ""}`}>
                    <td className="c-check">
                      <input
                        type="checkbox"
                        checked={canPick && selected.has(index)}
                        disabled={!canPick}
                        title={canPick ? "" : t("未确认或无 DOI，不可入队")}
                        onChange={() => toggle(index)}
                      />
                    </td>
                    <td className="c-num">{index + 1}</td>
                    <td className="c-tier">
                      <span className="badge tier">{record.tier ?? "C"}</span>
                    </td>
                    <td className="c-status">
                      <span className={STATUS_CLASS[statusKey] ?? "badge"}>
                        {t(STATUS_LABEL[statusKey] ?? statusKey)}
                      </span>
                    </td>
                    <td className="mono ellip" title={record.doi ?? ""}>
                      {record.doi ?? "—"}
                    </td>
                    <td className="ellip c-title" title={record.title ?? ""}>
                      {record.title || record.raw_citation || "—"}
                      {isAdjudicatedRejected(record) ? (
                        <span className="badge reject-tag" title={record.adjudication_reason}>
                          {record.adjudication_verdict === "blocked" ? t("已拦截") : t("已拒")}
                        </span>
                      ) : null}
                    </td>
                    {showSourceColumn ? (
                      <td className="c-source">
                        {(record.sources?.length ?? 0) > 0 ? (
                          <span
                            className="badge source-badge"
                            title={(record.sources ?? []).join("\n")}
                          >
                            {(record.sources?.length ?? 0) >= 2
                              ? `×${record.sources?.length}`
                              : baseName(record.sources?.[0] ?? "")}
                          </span>
                        ) : null}
                      </td>
                    ) : null}
                    <td className="c-year">{record.year ?? ""}</td>
                    <td className="c-ops">
                      <div className="row-ops">
                        {record.decided_by === "human" ? (
                          <>
                            <span className="badge ok" title={t("由人工核实确认")}>
                              {t("已确认")} · {t("人工")}
                            </span>
                            <button
                              className="icon-btn mini"
                              title={t("撤销人工确认，回到解析结果")}
                              onClick={() => undoRow(index)}
                            >
                              <Undo2 size={12} />
                            </button>
                          </>
                        ) : record.decided_by === "llm" ? (
                          <>
                            <span
                              className="badge ok"
                              title={record.adjudication_reason
                                || t("由侧栏 Agent 裁决确认（已过服务端硬门）")}
                            >
                              {t("已确认")} · Agent
                            </span>
                            <button
                              className="icon-btn mini"
                              title={t("撤销 Agent 确认，回到解析结果")}
                              onClick={() => undoRow(index)}
                            >
                              <Undo2 size={12} />
                            </button>
                          </>
                        ) : record.confirmation_status === "review" ? (
                          <button
                            className="btn tiny"
                            disabled={!canConfirm}
                            title={canConfirm
                              ? t("人工确认这条 DOI（档位记为 B）")
                              : t("先补一个合法 DOI 才能确认")}
                            onClick={() => confirmRow(index)}
                          >
                            <ShieldCheck size={12} /> {t("确认")}
                          </button>
                        ) : null}
                        <button
                          className={`btn tiny subtle${isOpen ? " is-on" : ""}`}
                          title={t("展开原始引文、改 DOI、联网核对")}
                          onClick={() => toggleReview(index)}
                        >
                          <SearchCheck size={12} /> {t("核对")}
                        </button>
                      </div>
                    </td>
                  </tr>
                  {isOpen ? (
                    <tr className="review-row">
                      <td colSpan={showSourceColumn ? 9 : 8}>
                        <div className="review-panel">
                          <div className="review-block">
                            <span className="review-label">{t("原始引文")}</span>
                            <p className="review-raw">
                              {record.raw_citation || t("（该条目没有留下原始引文）")}
                            </p>
                          </div>
                          {record.adjudication_reason ? (
                            <div className="review-block">
                              <span className="review-label">{t("Agent 裁决理由")}</span>
                              <p className="review-meta">{record.adjudication_reason}</p>
                            </div>
                          ) : null}
                          <div className="review-block">
                            <span className="review-label">DOI</span>
                            <div className="toolbar">
                              <label className="search is-grow">
                                <Search size={13} />
                                <input
                                  className="input bare mono"
                                  placeholder="10.xxxx/xxxxx"
                                  value={draftDoi}
                                  spellCheck={false}
                                  onChange={(event) => setDraftDoi(event.target.value)}
                                  onKeyDown={(event) => {
                                    if (event.key === "Enter") {
                                      event.preventDefault();
                                      void lookupRow(index);
                                    }
                                  }}
                                />
                              </label>
                              <button
                                className="btn tiny"
                                disabled={lookupBusy}
                                onClick={() => void lookupRow(index)}
                              >
                                <RefreshCw size={12} /> {t("联网拉取书目")}
                              </button>
                              <button
                                className="btn tiny subtle"
                                disabled={!stripDoiPrefix(draftDoi)}
                                onClick={() => void copyDoi(stripDoiPrefix(draftDoi))}
                              >
                                <Copy size={12} /> {t("复制 DOI")}
                              </button>
                              <button
                                className="btn tiny subtle"
                                disabled={!isDoiLike(draftDoi)}
                                onClick={() => window.open(
                                  `https://doi.org/${stripDoiPrefix(draftDoi)}`,
                                  "_blank",
                                  "noopener",
                                )}
                              >
                                <ExternalLink size={12} /> doi.org
                              </button>
                            </div>
                          </div>
                          {lookup?.found ? (
                            <div className="review-block">
                              <span className="review-label">{t("注册接口")}</span>
                              <p className="review-meta">
                                <strong>{lookup.metadata.title || t("（无标题）")}</strong>
                                <br />
                                {[
                                  lookup.metadata.authors.join(", "),
                                  lookup.metadata.journal,
                                  lookup.metadata.year,
                                  lookup.metadata.volume
                                    ? `vol. ${lookup.metadata.volume}`
                                    : "",
                                  lookup.metadata.pages,
                                  lookup.metadata.kind,
                                ].filter(Boolean).join(" · ") || t("（无作者/期刊信息）")}
                              </p>
                            </div>
                          ) : null}
                          {lookup && !lookup.found ? (
                            <div className="review-block">
                              <span className="review-label">{t("注册接口")}</span>
                              <p className="review-meta">
                                {lookup.doi} {t("查不到，请核对 DOI 或原始引文后再确认")}
                              </p>
                            </div>
                          ) : null}
                          <div className="toolbar">
                            {note ? <span className="hint-inline">{note}</span> : null}
                            <span className="spacer" />
                            <button
                              className="btn tiny subtle"
                              onClick={() => setOpenIndex(null)}
                            >
                              {t("收起")}
                            </button>
                            <button
                              className="btn tiny primary"
                              onClick={() => markVerified(index)}
                            >
                              <ShieldCheck size={12} /> {t("标记为已核实并勾选")}
                            </button>
                          </div>
                        </div>
                      </td>
                    </tr>
                  ) : null}
                </Fragment>
              );
            })}
          </tbody>
        </table>
        {rows.length === 0 ? (
          <EmptyState
            compact
            icon={<Filter size={15} />}
            title={t("无匹配条目")}
            hint={t("放宽筛选条件，或点「重置」回到全部条目")}
          />
        ) : null}
      </div>

      {result.warnings.length ? (
        <p className="empty-note" title={result.warnings.join("\n")}>
          {result.warnings[0]}
        </p>
      ) : null}

      {/* 紧凑底栏：左边"选了多少"，右边三个动作。 */}
      <div className="cmd-bar result-foot">
        <span className="stat-inline">
          {t("已选")} <b>{selected.size}</b>
        </span>
        <button className="cmd-trigger" onClick={selectAllConfirmed}>
          <CheckCheck size={13} /> {t("全选已确认")}
        </button>
        {note ? <span className="hint-inline ellip">{note}</span> : null}
        <span className="spacer" />
        <button
          className="btn tiny subtle"
          disabled={!pickedDois.length}
          onClick={() => void copyPickedDois()}
        >
          <Copy size={12} /> {t("复制 DOI 列表")}
        </button>
        <button
          className="btn tiny"
          disabled={adjudicateBusy || !pendingCount}
          title={pendingCount
            ? t("把这 {n} 条待核实引文写成裁决批次，并唤起侧栏 Agent（结论仍由服务端复核）", {
                n: pendingCount,
              })
            : t("没有待核实条目：全部已确认或未找到之外无需裁决")}
          onClick={() => void startAdjudication()}
        >
          <Bot size={12} />{" "}
          {adjudicateBusy
            ? t("正在写裁决批次…")
            : t("侧栏 Agent 裁决（{n} 条待核实）", { n: pendingCount })}
        </button>
        <button className="btn primary" disabled={!selected.size} onClick={queue}>
          <Download size={13} /> {t("送入下载队列 ({n})", { n: selected.size })}
        </button>
      </div>
    </div>
  ) : (
    <div className="card">
      <div className="card-head">
        <span className="card-title">{t("解析结果")}</span>
      </div>
      {/* V4.1-W29：角落里那句孤零零的灰字换成居中的空状态。文案一字未改——
          i18n 契约与既有断言要求它原样存在——变的只是形态。 */}
      <EmptyState
        icon={<Search size={18} />}
        title={t("解析结果会显示在这里")}
        hint={t("粘贴 DOI、引文或拖入文件后，这里会列出解析出的每一条书目")}
      />
    </div>
  );

  return (
    <div className="page discover-page">
      <ModuleGrid
        ref={gridRef}
        page="discover"
        hideBar
        presets={presets}
        onPresetChange={setGridPreset}
        modules={[
          {
            id: "input",
            title: t("导入与解析"),
            minW: 4,
            minH: 1,
            /* V4.1-W29：解析完成后输入条折叠成 36px 摘要行。折叠态必须**自然高度**，
               否则 `grid-row: span 2` 会给它留 240px，摘要行下面挂着一大块死空白。 */
            autoHeight: true,
            node: (
              <div
                className={`card discover-input${dropping ? " is-hot" : ""}${
                  inputCollapsed && result ? " is-collapsed" : ""
                }`}
                onDragOver={(event) => {
                  event.preventDefault();
                  setDropping(true);
                }}
                onDragLeave={() => setDropping(false)}
                onDrop={(event) => {
                  event.preventDefault();
                  setDropping(false);
                  const dropped = Array.from(event.dataTransfer.files ?? []);
                  if (dropped.length) stageFiles(dropped);
                }}
              >
                {inputCollapsed && result ? inputSummary : inputExpanded}
              </div>
            ),
          },
          {
            id: "zotero",
            title: t("Zotero 缺 PDF 回流"),
            minW: 4,
            minH: 2,
            autoHeight: true,
            node: (
              <CollapsibleBar
                title={t("从 Zotero 扫描缺 PDF")}
                summary={
                  zoteroMissing
                    ? t("缺 PDF {n} · 无附件 {m} · 断链 {k}", {
                        n: zoteroMissing.total,
                        m: zoteroMissing.no_pdf_count,
                        k: zoteroMissing.broken_link_count,
                      })
                    : t("只读扫描 · 不写 zotero.sqlite、不改 prefs.js")
                }
                badge={zoteroPicked.size ? t("已选 {n} 条", { n: zoteroPicked.size }) : undefined}
                actions={(
                  <button
                    className="icon-btn mini help-dot"
                    title={t("查看 Zotero 联动说明")}
                    onClick={() => onOpenHelp("zotero-setup")}
                  >
                    <CircleHelp size={12} />
                  </button>
                )}
              >
                <div className="card">
                  <div className="card-head">
                    <span className="card-title">{t("扫描范围")}</span>
                    <span className="spacer" />
                    <span className="hint-inline">
                      {t("只读：不写 zotero.sqlite、不改 prefs.js")}
                    </span>
                  </div>

                  <div className="toolbar">
                    <select
                      className="input select"
                      value={zoteroCollection}
                      disabled={zoteroBusy}
                      title={t("只扫描这个分类")}
                      onChange={(event) => setZoteroCollection(event.target.value)}
                    >
                      <option value="">{t("全部分类")}</option>
                      {zoteroCollectionList.map((entry) => (
                        <option key={entry.key} value={entry.key}>
                          {entry.name}（{entry.item_count}）
                        </option>
                      ))}
                    </select>
                    <button
                      className="btn"
                      disabled={zoteroBusy}
                      title={t("只读扫描：Zotero 里有条目、但磁盘上没有可用 PDF 的文献")}
                      onClick={() => void scanZoteroMissing()}
                    >
                      <SearchCheck size={13} /> {t("扫描 Zotero 缺 PDF")}
                    </button>
                    <span className="spacer" />
                    {zoteroBusy ? (
                      <span className="hint-inline">{t("正在只读扫描 Zotero…")}</span>
                    ) : null}
                    {zoteroNotice ? <span className="hint-inline">{zoteroNotice}</span> : null}
                  </div>

                  {zoteroMissing && zoteroMissing.items.length ? (
                    <div className="table-wrap">
                      <table className="table">
                        <thead>
                          <tr>
                            <th className="c-check">
                              <input
                                type="checkbox"
                                checked={zoteroAllPicked}
                                title={t("全选 / 取消全选")}
                                onChange={pickAllZotero}
                              />
                            </th>
                            <th>{t("标题")}</th>
                            <th className="c-year">{t("年")}</th>
                            <th>DOI</th>
                            <th className="c-status">{t("原因")}</th>
                            <th className="c-ops">{t("操作")}</th>
                          </tr>
                        </thead>
                        <tbody>
                          {zoteroMissing.items.map((item: ZoteroMissingItem) => (
                            <tr key={item.item_key}>
                              <td className="c-check">
                                <input
                                  type="checkbox"
                                  checked={zoteroPicked.has(item.item_key)}
                                  onChange={() => toggleZoteroItem(item.item_key)}
                                />
                              </td>
                              <td className="ellip c-title" title={item.title}>
                                {item.title || t("（无标题）")}
                                <br />
                                <span className="hint-inline">
                                  {[item.authors.slice(0, 2).join(", "), item.year ?? ""]
                                    .filter(Boolean)
                                    .join(" · ") || t("（无作者）")}
                                  {item.venue ? ` · ${item.venue}` : ""}
                                </span>
                              </td>
                              <td className="c-year">{item.year ?? ""}</td>
                              <td className="mono ellip" title={item.doi ?? ""}>
                                {item.doi ?? "—"}
                              </td>
                              <td className="c-status">
                                <span
                                  className={item.missing_reason === "no_pdf" ? "badge warn"
                                    : "badge err"}
                                  title={item.broken_paths.join("\n") || undefined}
                                >
                                  {item.missing_reason === "no_pdf" ? t("无 PDF") : t("链接失效")}
                                </span>
                              </td>
                              <td className="c-ops">
                                <button
                                  className="btn tiny subtle"
                                  title={t("用 zotero://select 精确定位到这一条")}
                                  onClick={() => void openInZotero(item.select_uri)}
                                >
                                  <ExternalLink size={12} /> {t("在 Zotero 中打开")}
                                </button>
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  ) : (
                    <EmptyState
                      compact
                      icon={<FolderOpen size={15} />}
                      title={
                        zoteroMissing
                          ? t("没有缺 PDF 的条目：这个范围里每条都有本地 PDF。")
                          : t("还没扫描。先选分类，再点「扫描 Zotero 缺 PDF」。")
                      }
                    />
                  )}

                  <div className="toolbar">
                    <span className="badge">{t("已选 {n} 条", { n: zoteroPicked.size })}</span>
                    {zoteroMissing?.truncated ? (
                      <span className="badge warn">
                        {t("已截断到 {n} 条", { n: zoteroMissing.limit })}
                      </span>
                    ) : null}
                    <span className="spacer" />
                    <select
                      className="input select"
                      value={targetLibrary}
                      disabled={zoteroBusy || !libraries.length}
                      title={t("目标库：导入到这个库的下载队列")}
                      onChange={(event) => setTargetLibrary(event.target.value)}
                    >
                      {libraries.length === 0 ? <option value="">{t("（无库）")}</option> : null}
                      {libraries.map((library) => (
                        <option key={library.id} value={library.id}>
                          {library.name}
                        </option>
                      ))}
                    </select>
                    <button
                      className="btn primary"
                      disabled={zoteroBusy || !zoteroPicked.size || !targetLibrary}
                      title={t("只导入元数据并入队：不下载、不写 SUCCESS")}
                      onClick={() => void importZoteroMissing()}
                    >
                      <Download size={13} /> {t("导入已选条目到下载队列")}
                    </button>
                    {zoteroImported ? (
                      <button className="btn" onClick={onOpenQueue}>
                        <Play size={12} /> {t("去下载队列（Stage 2/3）")}
                      </button>
                    ) : null}
                  </div>
                </div>
              </CollapsibleBar>
            ),
          },
          {
            id: "results",
            title: t("解析结果"),
            minW: 4,
            minH: 3,
            node: resultBody,
          },
        ]}
      />
    </div>
  );
}
