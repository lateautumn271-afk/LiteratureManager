import { Fragment, useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  CheckCheck,
  ClipboardPaste,
  CircleHelp,
  Copy,
  Download,
  ExternalLink,
  FileText,
  Filter,
  Play,
  RefreshCw,
  Search,
  SearchCheck,
  ShieldCheck,
  Undo2,
  Upload,
  X,
} from "lucide-react";
import { ApiError, api } from "../api";
import ActivityBar from "../components/ActivityBar";
import ModuleGrid, { type GridPreset } from "../components/ModuleGrid";
import type {
  BibRecordDict,
  DiscoverPayload,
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

export default function DiscoverPage({
  onQueue,
  onOpenHelp,
  onOpenSettings,
  onOpenQueue,
}: Props) {
  const t = useT();
  const [text, setText] = useState("");
  const [filePath, setFilePath] = useState("");
  const [file, setFile] = useState<File | null>(null);
  const [useGrobid, setUseGrobid] = useState(true);
  const [useLlm, setUseLlm] = useState(false);
  const [offline, setOffline] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [result, setResult] = useState<DiscoverPayload | null>(null);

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
  const [dropping, setDropping] = useState(false);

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

  const pickFile = (next: File | null) => {
    setFile(next);
    if (next) setFilePath("");
    setError("");
  };

  const usePath = (value: string) => {
    setFile(null);
    setFilePath(value);
    setError("");
  };

  const resetDerived = () => {
    setTier("all");
    setStatus("all");
    setQuery("");
    setOpenIndex(null);
    setLookup(null);
    setNote("");
  };

  const parse = useCallback(async () => {
    const path = cleanPath(filePath);
    if (!file && !path && !text.trim()) {
      setError(t("请粘贴路径、选择文件或输入内容"));
      return;
    }
    setBusy(true);
    setError("");
    try {
      let payload: DiscoverPayload;
      if (file) {
        const form = new FormData();
        form.append("file", file);
        form.append("use_grobid", useGrobid ? "1" : "0");
        form.append("use_llm", useLlm ? "1" : "0");
        form.append("offline", offline ? "1" : "0");
        payload = await api.upload<DiscoverPayload>("/api/discover", form);
      } else if (path) {
        payload = await api.post<DiscoverPayload>("/api/discover", {
          file_path: path,
          use_grobid: useGrobid,
          use_llm: useLlm,
          offline,
        });
      } else {
        payload = await api.post<DiscoverPayload>("/api/discover", {
          text,
          use_grobid: useGrobid,
          use_llm: useLlm,
          offline,
        });
      }
      setResult(payload);
      setRecords(payload.records);
      setPristine(payload.records);
      setSelected(defaultSelection(payload.records));
      resetDerived();
    } catch (caught) {
      setResult(null);
      setRecords([]);
      setPristine([]);
      setSelected(new Set());
      resetDerived();
      setError(caught instanceof Error ? caught.message : t("解析失败"));
    } finally {
      setBusy(false);
    }
  }, [file, filePath, text, useGrobid, useLlm, offline]);

  /** One icon, three inputs: a local path goes to the path box, everything else
      (DOI list, citation, JSON batch) is appended to the text area. */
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
    if (looksLikePath(value)) {
      usePath(cleanPath(value));
      return;
    }
    setFile(null);
    setText((current) => (current.trim() ? `${current.trim()}\n${value}` : value));
    setError("");
  }, []);

  const clearAll = () => {
    setText("");
    pickFile(null);
    setFilePath("");
    setResult(null);
    setRecords([]);
    setPristine([]);
    setSelected(new Set());
    setError("");
    resetDerived();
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

  const rows = useMemo(() => {
    const needle = query.trim().toLowerCase();
    const out: Array<{ record: BibRecordDict; index: number }> = [];
    records.forEach((record, index) => {
      if (tier !== "all" && (record.tier ?? "C") !== tier) return;
      if (status !== "all" && record.confirmation_status !== status) return;
      if (needle) {
        const hay = `${record.doi ?? ""} ${record.title ?? ""} ${record.raw_citation ?? ""}`
          .toLowerCase();
        if (!hay.includes(needle)) return;
      }
      out.push({ record, index });
    });
    return out;
  }, [records, tier, status, query]);

  const selectable = (record: BibRecordDict) =>
    record.confirmation_status === "confirmed" && Boolean(record.doi);

  const toggle = (index: number) => {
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
    const picked = records.filter(
      (record, index) => selected.has(index) && selectable(record),
    );
    if (!picked.length) return;
    onQueue(picked);
  }, [records, selected, onQueue]);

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

  const hasLocalInput = Boolean(file || filePath.trim());
  const stageText = [
    hasLocalInput
      ? offline
        ? t("正在离线本地解析文件…")
        : useGrobid
          ? t("正在解析文件（GROBID → 交叉核验）…")
          : t("正在解析文件…")
      : offline
        ? t("正在离线本地解析…")
        : t("正在解析 DOI / 引文…"),
    useLlm ? t("→ LLM 裁决") : "",
  ]
    .filter(Boolean)
    .join(" ");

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

  return (
    <div className="page">
      <div className="page-head">
        <h2 className="page-title">{t("发现与导入")}</h2>
        {result ? <span className="badge accent">{result.source_name}</span> : null}
        {result ? <span className="badge">{result.input_kind}</span> : null}
      </div>

      <ModuleGrid
        page="discover"
        presets={presets}
        modules={[
          {
            id: "input",
            title: t("导入与解析"),
            minW: 4,
            minH: 1,
            node: (
      <div
        className={`card${dropping ? " is-hot" : ""}`}
        onDragOver={(event) => {
          event.preventDefault();
          setDropping(true);
        }}
        onDragLeave={() => setDropping(false)}
        onDrop={(event) => {
          event.preventDefault();
          setDropping(false);
          const dropped = event.dataTransfer.files?.[0] ?? null;
          if (dropped) pickFile(dropped);
        }}
      >
        <div className="toolbar">
          <label className="search is-grow" title={t("本地文件完整路径")}>
            <FileText size={13} />
            <input
              className="input bare mono"
              placeholder={t("粘贴或输入本地路径，如 F:\Papers\ref.pdf")}
              value={file ? file.name : filePath}
              spellCheck={false}
              onChange={(event) => usePath(event.target.value)}
              onPaste={(event) => {
                const pasted = event.clipboardData.getData("text");
                if (!looksLikePath(pasted)) return;
                event.preventDefault();
                usePath(cleanPath(pasted));
              }}
              onKeyDown={(event) => {
                if (event.key === "Enter") {
                  event.preventDefault();
                  void parse();
                }
                if (event.key === "Escape") usePath("");
              }}
            />
            {file || filePath ? (
              <button
                className="icon-btn mini"
                title={t("清空")}
                onClick={() => {
                  pickFile(null);
                  setFilePath("");
                }}
              >
                <X size={12} />
              </button>
            ) : null}
          </label>
          <button
            className="icon-btn"
            title={t("从剪贴板导入（路径 / DOI / 引文 / JSON）")}
            onClick={() => void pasteClipboard()}
          >
            <ClipboardPaste size={15} />
          </button>
          <button
            className="icon-btn"
            title={t("选择文件（PDF / TXT / JSON）")}
            onClick={() => inputRef.current?.click()}
          >
            <Upload size={15} />
          </button>
          <input
            ref={inputRef}
            className="sr-only"
            type="file"
            accept=".pdf,.txt,.json"
            onChange={(event) => {
              pickFile(event.target.files?.[0] ?? null);
              event.target.value = "";
            }}
          />
        </div>

        <textarea
          className="input area"
          rows={4}
          placeholder={t("DOI、引文或 JSON 批次")}
          value={text}
          spellCheck={false}
          onChange={(event) => setText(event.target.value)}
        />

        {/* V3.2-W16: the agent's shortlist. Compact when absent, one click when present. */}
        <div className="toolbar candidate-bar">
          {candidates?.found && candidates.summary ? (
            <>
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
                className="btn"
                disabled={!candidates.records.length}
                onClick={loadCandidates}
                title={t("把清单里的条目放进本页并转交下载队列，仅导入元数据，不下载")}
              >
                <Download size={13} /> {t("导入到下载队列")}
              </button>
              <button
                className="icon-btn"
                title={t("刷新检测")}
                disabled={candidateBusy}
                onClick={() => void checkCandidates()}
              >
                <RefreshCw size={14} />
              </button>
            </>
          ) : (
            <>
              <button
                className="btn subtle"
                disabled={candidateBusy}
                onClick={() => void checkCandidates()}
                title={t("读取 staging_discovery/candidates.json（Agent 调研清单）")}
              >
                <SearchCheck size={13} /> {t("检测 Agent 调研清单")}
              </button>
              <span className="spacer" />
            </>
          )}
          {candidateNotice && !candidates?.found ? (
            <span className="badge warn">{candidateNotice}</span>
          ) : null}
        </div>

        <div className="toolbar">
          <div className="seg">
            <button
              className={`seg-item${useGrobid ? " is-on" : ""}`}
              onClick={() => setUseGrobid((value) => !value)}
              title={t(useGrobid ? "PDF 走 GROBID 解析：开启" : "PDF 走 GROBID 解析：关闭")}
            >
              <span
                className={grobidDot}
                title={
                  !grobidStatus
                    ? t("尚未检测")
                    : grobidStatus.available
                      ? t("GROBID 已就绪")
                      : grobidWarming
                        ? t("GROBID 正在启动")
                        : t("GROBID 未连接")
                }
              />
              GROBID
            </button>
            <button
              className="icon-btn mini help-dot"
              title={t("查看 GROBID 配置教程")}
              onClick={() => onOpenHelp("grobid-setup")}
            >
              <CircleHelp size={12} />
            </button>
            <button
              className={`seg-item${useLlm ? " is-on" : ""}`}
              onClick={() => setUseLlm((value) => !value)}
              title={t(useLlm ? "LLM 兜底裁决：开启" : "LLM 兜底裁决：关闭")}
            >
              LLM
            </button>
            <button
              className={`seg-item${offline ? " is-on" : ""}`}
              onClick={() => setOffline((value) => !value)}
              title={t(offline ? "离线仅本地解析：开启" : "离线仅本地解析：关闭")}
            >
              {t("离线")}
            </button>
          </div>
          <span className="spacer" />
          {error ? <span className="hint-inline err">{error}</span> : null}
          <button className="btn" onClick={clearAll} disabled={busy}>
            {t("清空")}
          </button>
          <button className="btn primary" onClick={() => void parse()} disabled={busy}>
            <FileText size={13} /> {t("开始解析")}
          </button>
        </div>
        {busy ? <ActivityBar label={stageText} /> : null}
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
                  <button
                    className="btn tiny primary"
                    onClick={() => void startGrobidManually()}
                  >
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
      <div className="card">
        <div className="card-head">
          <span className="card-title">{t("从 Zotero 扫描缺 PDF 条目")}</span>
          {zoteroMissing ? (
            <>
              <span className="badge">{t("缺 PDF {n}", { n: zoteroMissing.total })}</span>
              <span className="badge warn">
                {t("无附件 {n}", { n: zoteroMissing.no_pdf_count })}
              </span>
              <span className="badge err">
                {t("断链 {n}", { n: zoteroMissing.broken_link_count })}
              </span>
            </>
          ) : null}
          <span className="spacer" />
          <span className="hint-inline">
            {t("只读：不写 zotero.sqlite、不改 prefs.js")}
          </span>
          <button
            className="icon-btn mini help-dot"
            title={t("查看 Zotero 联动说明")}
            onClick={() => onOpenHelp("zotero-setup")}
          >
            <CircleHelp size={12} />
          </button>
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
                    <td className="ellip" title={item.title}>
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
          <p className="empty-note">
            {zoteroMissing
              ? t("没有缺 PDF 的条目：这个范围里每条都有本地 PDF。")
              : t("还没扫描。先选分类，再点「扫描 Zotero 缺 PDF」。")}
          </p>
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
            ),
          },
          {
            id: "results",
            title: t("解析结果"),
            minW: 4,
            minH: 3,
            node: result ? (
      <div className="card grow">
          <div className="card-head">
            <span className="card-title">{t("解析结果")}</span>
            <span className="badge">{counts.total}</span>
            <span className="badge ok">{counts.confirmed}</span>
            <span className="badge warn">{counts.review}</span>
            <span className="badge">{counts.not_found}</span>
            <span className="spacer" />
            <button className="btn subtle" onClick={selectAllConfirmed}>
              <CheckCheck size={13} /> {t("全选已确认")}
            </button>
          </div>

          <div className="toolbar">
            <Filter size={13} className="muted" />
            <div className="chips">
              <button
                className={`chip${status === "all" ? " is-active" : ""}`}
                onClick={() => setStatus("all")}
                title={t("不按状态筛选")}
              >
                {t("全部")}
                <span className="chip-n">{counts.total}</span>
              </button>
              <button
                className={`chip${status === "confirmed" ? " is-active" : ""}`}
                onClick={() => setStatus("confirmed")}
              >
                {t("已确认")}
                <span className="chip-n">{counts.confirmed}</span>
              </button>
              <button
                className={`chip${status === "review" ? " is-active" : ""}`}
                onClick={() => setStatus("review")}
              >
                {t("待核实")}
                <span className="chip-n">{counts.review}</span>
              </button>
              <button
                className={`chip${status === "not_found" ? " is-active" : ""}`}
                onClick={() => setStatus("not_found")}
              >
                {t("未找到")}
                <span className="chip-n">{counts.not_found}</span>
              </button>
            </div>
            <span className="chip-sep" />
            <div className="chips">
              <button
                className={`chip${tier === "all" ? " is-active" : ""}`}
                onClick={() => setTier("all")}
                title={t("不按档位筛选")}
              >
                {t("全档")}
              </button>
              {tiers.map((name) => (
                <button
                  key={name}
                  className={`chip${tier === name ? " is-active" : ""}`}
                  onClick={() => setTier(name)}
                >
                  {name}
                  <span className="chip-n">{tierCounts[name]}</span>
                </button>
              ))}
            </div>
            <span className="spacer" />
            <label className="search">
              <Search size={13} />
              <input
                className="input bare"
                placeholder={t("过滤 DOI / 标题")}
                value={query}
                onChange={(event) => setQuery(event.target.value)}
              />
            </label>
          </div>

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
                      <tr
                        className={
                          `${canPick ? "" : "is-muted"}${isOpen ? " is-open" : ""}`
                        }
                      >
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
                        <td className="ellip" title={record.title ?? ""}>
                          {record.title || record.raw_citation || "—"}
                        </td>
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
                          <td colSpan={8}>
                            <div className="review-panel">
                              <div className="review-block">
                                <span className="review-label">{t("原始引文")}</span>
                                <p className="review-raw">
                                  {record.raw_citation || t("（该条目没有留下原始引文）")}
                                </p>
                              </div>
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
            {rows.length === 0 ? <p className="empty-note">{t("无匹配条目")}</p> : null}
          </div>

          {result.warnings.length ? (
            <p className="empty-note" title={result.warnings.join("\n")}>
              {result.warnings[0]}
            </p>
          ) : null}

          <div className="toolbar">
            <span className="badge">{selected.size} {t("已选")}</span>
            {note ? <span className="hint-inline">{note}</span> : null}
            <span className="spacer" />
            <button className="btn" disabled={!pickedDois.length} onClick={() => void copyPickedDois()}>
              <Copy size={13} /> {t("复制 DOI 列表")}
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
                <p className="empty-note">{t("解析结果会显示在这里")}</p>
              </div>
            ),
          },
        ]}
      />
    </div>
  );
}
