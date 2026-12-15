import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Copy, Ellipsis, FileText, FolderOpen, Hash, Type } from "lucide-react";
import { api } from "../api";
import { useT } from "../i18n";
import type { PlanAction, PlanOpenResult, PlanPayload, PlanReviewItem, TaskSnapshot } from "../types";
import { ContextMenu, copyText, useContextMenu, type MenuItem } from "./ContextMenu";
import { TaskProgressBar } from "./TaskProgressBar";
import VirtualRows from "./VirtualRows";

/**
 * ADR-0003 审批面板（V3.1 Wave 7）。
 *
 * 这个弹窗是"最后一道人工闸门"，所以它只做三件事，且每件都必须做对：
 *
 * 1. **让人真的看得见**：900 条动作不是一张长表。搜索 + 操作类型过滤 + 每页 50
 *    条分页，路径按库根裁成相对路径（完整路径放 `title`），一眼能判断"这是不是
 *    我预期的那些文件"。
 * 2. **不撒谎**：`需人工处理` 是独立一页，按原因分组计数；那些文件**不会**被本
 *    次计划处理，把它们混进动作表会让人以为已经覆盖了。
 * 3. **不偷偷提交**：勾选框是硬门槛，`确认审批并执行` 在勾选前不可用；切换 tab
 *    或过滤条件不会重置勾选（那不是新的审批），但换计划会重置（那是新的决策）。
 *
 * 组件本身**不**建 portal：``.content`` 是 query container，也就是 fixed 子元素的
 * containing block，所以弹层必须由页面 portal 到 ``document.body``。把这一步留在
 * 调用方，是为了让"哪个页面盖住了什么"始终在页面文件里读得到。
 *
 * V3.3 Wave 19：审批人核对「需人工处理」时最常问的两个问题是"这两个文件是不是
 * 同一篇"和"这到底是哪个文件"。为此这一页接了与文献库同一套右键菜单
 * （``useContextMenu`` + ``<ContextMenu>``），但**只提供只读操作**：打开 PDF、
 * 在资源管理器里定位、复制路径/文件名/标题/DOI。ADR-0003 的红线没有被这条近路
 * 绕开——菜单里没有一个能改名、移动或删除文件的项，审批的执行路径仍然只有
 * 底部那一个「确认审批并执行」。
 */

/* V4.3.1-W45B：每页从 50 提到 200。动作表接了 `VirtualRows`，200 行里真正
 * 画出来的只有视口那二三十行，翻页次数却少了四倍。小计划（< 80 个动作）
 * 仍然直出——`VirtualRows` 的阈值就是 80，窗口化对小表只是多两次 scroll 监听。 */
const PAGE_SIZE = 200;
const KIND_LABEL: Record<string, string> = { dedup: "去重", organize: "整理" };
const OP_LABEL: Record<string, string> = {
  MOVE: "移动",
  DELETE: "删除副本",
  REPLACE: "替换",
};
const OP_FILTERS = ["ALL", "MOVE", "DELETE", "REPLACE"] as const;
type OpFilter = (typeof OP_FILTERS)[number];

/** 原因码 → 中文说明。未知码原样显示：后端加了新原因也不会变成空白。 */
const REASON_LABEL: Record<string, string> = {
  E_NOT_REGISTERED: "未登记到本库（先做一次入库扫描）",
  E_AUTHOR_MISSING: "缺第一作者，无法安全命名",
  E_AUTHOR_INVALID: "作者名无效（如 DOI 或编号）",
  E_PATH_TOO_LONG: "目标路径超出长度上限",
  E_TEMPLATE: "命名模板不受支持",
  E_TARGET_EXISTS: "目标路径已存在同名文件（已跳过以避免覆盖）",
  // V3.1-W12：参考文献 DOI 被误抓成正文 DOI 时的最后一道拦截。
  E_METADATA_MISMATCH: "文件名与识别到的书目严重不符（疑似误抓参考文献 DOI）",
};

const TABS = ["actions", "review"] as const;
type Tab = (typeof TABS)[number];

interface Props {
  plan: PlanPayload;
  busy: boolean;
  planStep: string;
  confirmed: boolean;
  onConfirmedChange: (value: boolean) => void;
  onCancel: () => void;
  onSubmit: () => void;
  onNotice?: (message: string) => void;
  /** V3.1-W9：``/apply`` 失败的原文——必须留在对话框里，不能藏在遮罩后面。 */
  error?: string;
  /** V3.1-W12：执行中的后台任务快照；`null` 表示还没开始。 */
  task?: TaskSnapshot | null;
  /** 中止请求已发出、任务尚未落地。 */
  aborting?: boolean;
  /** 点「中止」：后端逐动作检查取消标志，已落盘的不回滚。 */
  onAbort?: () => void;
  /** 中止之后的结果说明（已完成 / 剩余未改动）。 */
  abortNote?: string;
  /**
   * V3.3-W19：只读定位。相对库根路径，与 ``LibraryPage`` 的 ``open-file`` /
   * ``open-dir`` 端点一一对应。两个都是可选的——审批面板在没有它们的宿主里
   * 仍然能用，只是菜单里少了那两个入口。
   */
  onOpenFile?: (relPath: string) => void;
  onOpenDir?: (relPath: string) => void;
}

function sha12(value: string): string {
  return (value || "").slice(0, 12);
}

/** 把绝对路径裁成相对库根的样子；裁不动就原样返回。 */
function relativeTo(path: string | null, root: string | undefined): string {
  const text = String(path ?? "");
  if (!text) return "";
  const base = String(root ?? "").replace(/[\\/]+$/, "");
  if (!base) return text;
  const normalised = text.replace(/\\/g, "/");
  const prefix = base.replace(/\\/g, "/") + "/";
  if (normalised.toLowerCase().startsWith(prefix.toLowerCase())) {
    return normalised.slice(prefix.length);
  }
  return text;
}

function matches(haystack: string, needle: string): boolean {
  if (!needle) return true;
  return haystack.toLowerCase().includes(needle);
}

/** ``Zh/a.pdf`` → ``Zh``；根目录的文件得到 ``""``（``open-dir`` 的空串即库根）。 */
function dirOf(relPath: string): string {
  const index = relPath.lastIndexOf("/");
  return index < 0 ? "" : relPath.slice(0, index);
}

/** ``Zh/a.pdf`` → ``a.pdf``。 */
function baseOf(relPath: string): string {
  const index = relPath.lastIndexOf("/");
  return index < 0 ? relPath : relPath.slice(index + 1);
}

/** 拼回绝对路径：菜单里的「复制完整路径」是给人粘到资源管理器地址栏的。 */
function joinFull(root: string | undefined, relPath: string): string {
  const base = String(root ?? "").replace(/[\\/]+$/, "");
  if (!base) return relPath;
  if (!relPath) return base;
  const sep = base.includes("\\") ? "\\" : "/";
  return `${base}${sep}${relPath.replace(/[\\/]+/g, sep)}`;
}

/* --------------------------------------------------- 字符级路径差异高亮 ---- */

/**
 * 一条动作的「源」与「目标」在 50 字符后被 `...` 截断，于是两列看起来一模
 * 一样，审批人以为计划什么都没改——这是 Wave 11 真实发生过的误判。
 *
 * 这里的做法是：先算一次字符级 LCS，再分别渲染到左右两格（左边显示
 * `same + del`，右边显示 `same + ins`），差异部分着色。字符级（而非词级）是
 * 故意的：`Adiego-Pérez` → `Adiego-Perez`、`2017` → `2018` 这种单字符差别
 * 必须看得见，词级 diff 会把它整词标红反而糊掉。
 */

type DiffType = "same" | "del" | "ins";
interface DiffOp {
  type: DiffType;
  text: string;
}

/** LCS 是 O(n·m)；超过这个规模就退化成分段对齐，避免一次渲染卡住。 */
const DIFF_BUDGET = 240_000;
/** 未展开时单侧最多显示的字符数（窗口以第一处差异为中心）。 */
const DIFF_WINDOW = 52;

function fallbackDiff(left: string, right: string): DiffOp[] {
  let head = 0;
  const limit = Math.min(left.length, right.length);
  while (head < limit && left[head] === right[head]) head += 1;
  let tail = 0;
  while (
    tail < limit - head &&
    left[left.length - 1 - tail] === right[right.length - 1 - tail]
  ) {
    tail += 1;
  }
  const ops: DiffOp[] = [];
  if (head) ops.push({ type: "same", text: left.slice(0, head) });
  const leftMid = left.slice(head, left.length - tail);
  const rightMid = right.slice(head, right.length - tail);
  if (leftMid) ops.push({ type: "del", text: leftMid });
  if (rightMid) ops.push({ type: "ins", text: rightMid });
  if (tail) ops.push({ type: "same", text: left.slice(left.length - tail) });
  return ops;
}

function diffChars(left: string, right: string): DiffOp[] {
  const n = left.length;
  const m = right.length;
  if (!n || !m) {
    const ops: DiffOp[] = [];
    if (n) ops.push({ type: "del", text: left });
    if (m) ops.push({ type: "ins", text: right });
    return ops;
  }
  if ((n + 1) * (m + 1) > DIFF_BUDGET) return fallbackDiff(left, right);

  const width = m + 1;
  // 后缀 LCS 表：dp[i][j] = LCS(left[i:], right[j:])。从后往前填，回溯时就能
  // 顺序产出操作，不必再反转整个列表。
  const dp = new Uint32Array((n + 1) * width);
  for (let i = n - 1; i >= 0; i -= 1) {
    const row = i * width;
    const next = (i + 1) * width;
    const leftCode = left.charCodeAt(i);
    for (let j = m - 1; j >= 0; j -= 1) {
      dp[row + j] =
        leftCode === right.charCodeAt(j)
          ? dp[next + j + 1] + 1
          : Math.max(dp[next + j], dp[row + j + 1]);
    }
  }

  const ops: DiffOp[] = [];
  const push = (type: DiffType, ch: string) => {
    const last = ops[ops.length - 1];
    if (last && last.type === type) last.text += ch;
    else ops.push({ type, text: ch });
  };
  let i = 0;
  let j = 0;
  while (i < n && j < m) {
    if (left[i] === right[j]) {
      push("same", left[i]);
      i += 1;
      j += 1;
    } else if (dp[(i + 1) * width + j] >= dp[i * width + j + 1]) {
      push("del", left[i]);
      i += 1;
    } else {
      push("ins", right[j]);
      j += 1;
    }
  }
  while (i < n) {
    push("del", left[i]);
    i += 1;
  }
  while (j < m) {
    push("ins", right[j]);
    j += 1;
  }
  return ops;
}

interface Side {
  ops: DiffOp[];
  /** 第一处差异在本侧渲染文本中的字符偏移；全等时为 -1。 */
  first: number;
  length: number;
}

function projectSide(ops: DiffOp[], side: "left" | "right"): Side {
  const keep: DiffType = side === "left" ? "del" : "ins";
  const shown: DiffOp[] = [];
  let first = -1;
  let cursor = 0;
  for (const op of ops) {
    if (op.type === "same" || op.type === keep) {
      if (op.type === keep && first === -1) first = cursor;
      shown.push(op);
      cursor += op.text.length;
    } else if (first === -1) {
      // 对侧独有的片段：本侧没有字符，但差异点就落在这里。
      first = cursor;
    }
  }
  return { ops: shown, first, length: cursor };
}

/** 以差异点为中心裁窗口；差异必须永远可见，否则这个高亮就白做了。 */
function windowSlice(side: Side): { ops: DiffOp[]; clippedHead: boolean; clippedTail: boolean } {
  if (side.length <= DIFF_WINDOW || side.first < 0) {
    return { ops: side.ops, clippedHead: false, clippedTail: false };
  }
  const start = Math.max(0, Math.min(side.first - Math.floor(DIFF_WINDOW / 2), side.length - DIFF_WINDOW));
  const end = start + DIFF_WINDOW;
  const out: DiffOp[] = [];
  let cursor = 0;
  for (const op of side.ops) {
    const opStart = cursor;
    const opEnd = cursor + op.text.length;
    cursor = opEnd;
    if (opEnd <= start || opStart >= end) continue;
    out.push({ type: op.type, text: op.text.slice(Math.max(0, start - opStart), end - opStart) });
  }
  return { ops: out, clippedHead: start > 0, clippedTail: end < side.length };
}

function DiffCell({
  side,
  full,
  expanded,
  onToggle,
}: {
  side: Side;
  full: string;
  expanded: boolean;
  onToggle: () => void;
}) {
  const view = expanded
    ? { ops: side.ops, clippedHead: false, clippedTail: false }
    : windowSlice(side);
  return (
    <span
      className={`path-diff${expanded ? " is-open" : ""}`}
      title={expanded ? undefined : full}
      onClick={onToggle}
      role="button"
      tabIndex={0}
      onKeyDown={(event) => {
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          onToggle();
        }
      }}
    >
      {view.clippedHead ? <span className="path-diff-cut">…</span> : null}
      {view.ops.map((op, index) => (
        <span key={index} className={`path-diff-${op.type}`}>
          {op.text}
        </span>
      ))}
      {view.clippedTail ? <span className="path-diff-cut">…</span> : null}
    </span>
  );
}

/** 一行动作的两列 diff：共享一次 LCS，左删右插。 */
function PathDiffRow({ source, target }: { source: string; target: string }) {
  const [expanded, setExpanded] = useState(false);
  const toggle = useCallback(() => setExpanded((value) => !value), []);
  const ops = useMemo(() => diffChars(source, target), [source, target]);
  const left = useMemo(() => projectSide(ops, "left"), [ops]);
  const right = useMemo(() => projectSide(ops, "right"), [ops]);
  return (
    <>
      <td className={`mono${expanded ? "" : " ellip"}`}>
        <DiffCell side={left} full={source} expanded={expanded} onToggle={toggle} />
      </td>
      <td className={`mono${expanded ? "" : " ellip"}`}>
        {target ? (
          <DiffCell side={right} full={target} expanded={expanded} onToggle={toggle} />
        ) : (
          "—"
        )}
      </td>
    </>
  );
}

export function PlanInspector({
  plan,
  busy,
  planStep,
  confirmed,
  onConfirmedChange,
  onCancel,
  onSubmit,
  onNotice,
  error,
  task = null,
  aborting = false,
  onAbort,
  abortNote,
  onOpenFile,
  onOpenDir,
}: Props) {
  const t = useT();
  const { menu, openMenu, closeMenu } = useContextMenu();
  const [tab, setTab] = useState<Tab>("actions");
  const [query, setQuery] = useState("");
  const [opFilter, setOpFilter] = useState<OpFilter>("ALL");
  const [page, setPage] = useState(0);
  const [reviewPage, setReviewPage] = useState(0);
  const [reasonFilter, setReasonFilter] = useState<string>("ALL");
  const [reviewQuery, setReviewQuery] = useState("");
  const [copyState, setCopyState] = useState<"idle" | "ok" | "fail">("idle");
  const [openError, setOpenError] = useState("");
  const panelRef = useRef<HTMLDivElement | null>(null);
  /** V4.3.1-W45B：动作表的滚动容器——`VirtualRows` 要靠它算可见区间。 */
  const actionsWrapRef = useRef<HTMLDivElement | null>(null);

  const root = plan.library_root;
  const total = plan.actions.length;

  // 过滤条件变了就回第一页——留在第 7 页看一个只有 2 页结果的过滤是纯粹的困惑。
  useEffect(() => {
    setPage(0);
  }, [query, opFilter, tab, plan.plan_sha256]);

  useEffect(() => {
    setReviewPage(0);
  }, [reasonFilter, reviewQuery, plan.plan_sha256]);

  // Esc 关闭（但不绕过勾选）：急停永远可用，提交仍然需要显式确认。
  //
  // V3.3-W19：右键菜单开着时 Esc 只该关那个浮层。菜单自己会处理 Esc，但它只
  // preventDefault、不阻断冒泡，所以这个 window 监听器同样会收到那次按键——不
  // 加判断就会出现"想撤掉一个菜单，结果把整张审批单关掉、勾选也一起丢了"。
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      if (menu) {
        event.preventDefault();
        event.stopPropagation();
        closeMenu();
        return;
      }
      event.stopPropagation();
      onCancel();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [closeMenu, menu, onCancel]);

  useEffect(() => {
    try {
      panelRef.current?.focus({ preventScroll: true });
    } catch {
      /* an unfocusable dialog is not worth an exception */
    }
  }, []);

  const opCounts = useMemo(() => {
    const counts: Record<string, number> = {};
    for (const action of plan.actions) {
      counts[action.op_type] = (counts[action.op_type] ?? 0) + 1;
    }
    return counts;
  }, [plan.actions]);

  const filteredActions = useMemo(() => {
    const needle = query.trim().toLowerCase();
    return plan.actions.filter((action: PlanAction) => {
      if (opFilter !== "ALL" && action.op_type !== opFilter) return false;
      if (!needle) return true;
      return (
        matches(action.source_path, needle) ||
        matches(action.target_path ?? "", needle) ||
        matches(action.work_doi ?? "", needle)
      );
    });
  }, [plan.actions, opFilter, query]);

  const pageCount = Math.max(1, Math.ceil(filteredActions.length / PAGE_SIZE));
  const safePage = Math.min(page, pageCount - 1);
  const pageRows = filteredActions.slice(safePage * PAGE_SIZE, safePage * PAGE_SIZE + PAGE_SIZE);

  const reasonGroups = useMemo(() => {
    const counts = new Map<string, number>();
    for (const item of plan.review_required) {
      const key = String(item.reason || "E_UNKNOWN");
      counts.set(key, (counts.get(key) ?? 0) + 1);
    }
    return [...counts.entries()].sort((left, right) => right[1] - left[1]);
  }, [plan.review_required]);

  const filteredReview = useMemo(() => {
    const needle = reviewQuery.trim().toLowerCase();
    return plan.review_required.filter((item: PlanReviewItem) => {
      if (reasonFilter !== "ALL" && String(item.reason || "E_UNKNOWN") !== reasonFilter) {
        return false;
      }
      if (!needle) return true;
      return matches(item.path ?? "", needle) || matches(item.title ?? "", needle);
    });
  }, [plan.review_required, reasonFilter, reviewQuery]);

  const reviewPageCount = Math.max(1, Math.ceil(filteredReview.length / PAGE_SIZE));
  const safeReviewPage = Math.min(reviewPage, reviewPageCount - 1);
  const reviewRows = filteredReview.slice(
    safeReviewPage * PAGE_SIZE,
    safeReviewPage * PAGE_SIZE + PAGE_SIZE,
  );

  const copyPath = useCallback(async () => {
    const ok = await copyText(plan.plan_path);
    setCopyState(ok ? "ok" : "fail");
    window.setTimeout(() => setCopyState("idle"), 1600);
  }, [plan.plan_path]);

  const openPlan = useCallback(async () => {
    setOpenError("");
    try {
      await api.post<PlanOpenResult>("/api/libraries/plans/open", {
        plan_sha256: plan.plan_sha256,
      });
    } catch (error) {
      const message = error instanceof Error ? error.message : String(error);
      setOpenError(message);
      onNotice?.(message);
    }
  }, [plan.plan_sha256, onNotice]);

  const copy = useCallback(
    async (value: string | null | undefined, label: string) => {
      const ok = await copyText(String(value ?? ""));
      if (ok) onNotice?.(t("已复制 {item}", { item: t(label) }));
      else onNotice?.(t("复制失败：剪贴板不可用"));
    },
    [onNotice, t],
  );

  /**
   * 「需人工处理」一行的菜单。
   *
   * 这一页存在的理由就是"这两个文件到底是不是同一篇"——所以当计划里带了被占用
   * 的目标路径（``E_TARGET_EXISTS`` 的 ``target``）时，菜单会把两个文件都变成
   * 可定位的：先看源、再看目标，或者干脆把两份都打开对比。全都是只读动作。
   */
  const reviewMenu = useCallback(
    (item: PlanReviewItem): MenuItem[] => {
      const rel = relativeTo(item.path ?? "", root);
      const conflict = relativeTo(item.target ?? "", root);
      const entries: MenuItem[] = [
        {
          id: "open",
          label: t("打开 PDF"),
          icon: <FileText size={13} />,
          disabled: !onOpenFile || !rel,
          onSelect: () => {
            if (onOpenFile && rel) onOpenFile(rel);
          },
        },
        {
          id: "reveal",
          label: t("在资源管理器打开所在文件夹"),
          icon: <FolderOpen size={13} />,
          disabled: !onOpenDir || !rel,
          onSelect: () => {
            if (onOpenDir && rel) onOpenDir(dirOf(rel));
          },
        },
      ];
      if (conflict) {
        entries.push(
          {
            id: "open-conflict",
            label: t("打开冲突目标 PDF"),
            icon: <FileText size={13} />,
            separatorBefore: true,
            disabled: !onOpenFile,
            onSelect: () => {
              if (onOpenFile) onOpenFile(conflict);
            },
          },
          {
            id: "reveal-conflict",
            label: t("打开目标所在文件夹"),
            icon: <FolderOpen size={13} />,
            disabled: !onOpenDir,
            onSelect: () => {
              if (onOpenDir) onOpenDir(dirOf(conflict));
            },
          },
        );
      }
      entries.push(
        {
          id: "path",
          label: t("复制完整路径"),
          icon: <Copy size={13} />,
          separatorBefore: true,
          disabled: !rel,
          onSelect: () => void copy(joinFull(root, rel), t("完整路径")),
        },
        {
          id: "name",
          label: t("复制文件名"),
          icon: <Type size={13} />,
          disabled: !rel,
          onSelect: () => void copy(baseOf(rel), t("文件名")),
        },
      );
      if (item.title) {
        entries.push({
          id: "title",
          label: t("复制标题"),
          icon: <Type size={13} />,
          onSelect: () => void copy(item.title, t("标题")),
        });
      }
      if (item.doi) {
        entries.push({
          id: "doi",
          label: t("复制 DOI"),
          icon: <Hash size={13} />,
          onSelect: () => void copy(item.doi, " DOI"),
        });
      }
      return entries;
    },
    [copy, onOpenDir, onOpenFile, root, t],
  );

  /** 「动作明细」一行的菜单：源永远有，目标只有 MOVE/REPLACE 才有。 */
  const actionMenu = useCallback(
    (action: PlanAction): MenuItem[] => {
      const source = relativeTo(action.source_path, root);
      const target = action.target_path ? relativeTo(action.target_path, root) : "";
      const entries: MenuItem[] = [
        {
          id: "open-source",
          label: t("打开源文件 PDF"),
          icon: <FileText size={13} />,
          disabled: !onOpenFile || !source,
          onSelect: () => {
            if (onOpenFile && source) onOpenFile(source);
          },
        },
        {
          id: "reveal-source",
          label: t("在资源管理器打开源文件所在文件夹"),
          icon: <FolderOpen size={13} />,
          disabled: !onOpenDir || !source,
          onSelect: () => {
            if (onOpenDir && source) onOpenDir(dirOf(source));
          },
        },
      ];
      if (target && onOpenDir) {
        entries.push({
          id: "reveal-target",
          label: t("打开目标所在文件夹"),
          icon: <FolderOpen size={13} />,
          onSelect: () => onOpenDir(dirOf(target)),
        });
      }
      entries.push({
        id: "copy-source",
        label: t("复制源完整路径"),
        icon: <Copy size={13} />,
        separatorBefore: true,
        disabled: !source,
        onSelect: () => void copy(joinFull(root, source), t("完整路径")),
      });
      if (target) {
        entries.push({
          id: "copy-target",
          label: t("复制目标完整路径"),
          icon: <Copy size={13} />,
          onSelect: () => void copy(joinFull(root, target), t("完整路径")),
        });
      }
      if (action.work_doi) {
        entries.push({
          id: "copy-doi",
          label: t("复制 DOI"),
          icon: <Hash size={13} />,
          onSelect: () => void copy(action.work_doi, " DOI"),
        });
      }
      return entries;
    },
    [copy, onOpenDir, onOpenFile, root, t],
  );

  /** 双击=打开那份 PDF；没有回调就什么都不做（绝不假装打开）。 */
  const openPdf = useCallback(
    (path: string | null | undefined) => {
      if (!onOpenFile || !path) return;
      const rel = relativeTo(path, root);
      if (rel) onOpenFile(rel);
    },
    [onOpenFile, root],
  );

  const summaryBits = Object.entries(plan.summary.by_type ?? {})
    .filter(([, count]) => count)
    .map(([name, count]) => `${name} ${count}`)
    .join(" · ");

  return (
    <div
      className="modal-back"
      // 只有点在遮罩*本身*上才算「取消」。右键菜单是 portal 到 body 的，而在
      // React 的事件树里它仍然是这个 div 的后代，所以不比对 target 的话，点一下
      // 菜单项就会被当成"点了遮罩"，先把审批弹窗关掉再执行菜单动作。
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onCancel();
      }}
      data-testid="plan-inspector"
    >
      <div
        ref={panelRef}
        className="modal modal-wide"
        role="dialog"
        aria-modal="true"
        aria-label={t("审批执行")}
        tabIndex={-1}
        onMouseDown={(event) => event.stopPropagation()}
      >
        <header className="modal-head">
          <div className="modal-title-row">
            <span className="card-title">{t("审批执行")}</span>
            <span className="badge warn">ADR-0003</span>
            <span className="badge mono" title={plan.plan_sha256}>
              {sha12(plan.plan_sha256)}
            </span>
            <span className="spacer" />
            <button className="btn tiny subtle" onClick={() => void copyPath()}>
              {copyState === "ok"
                ? t("已复制")
                : copyState === "fail"
                  ? t("复制失败")
                  : t("复制计划路径")}
            </button>
            <button className="btn tiny subtle" onClick={() => void openPlan()}>
              {t("打开计划 JSON")}
            </button>
          </div>
          <div className="modal-summary">
            <span className="summary-item">
              <span className="summary-key">{t("类型")}</span>
              <span className="summary-val">{t(KIND_LABEL[plan.kind] ?? plan.kind)}</span>
            </span>
            <span className="summary-item">
              <span className="summary-key">{t("动作")}</span>
              <span className="summary-val mono">{plan.summary.total}</span>
            </span>
            <span className="summary-item summary-grow">
              <span className="summary-key">{t("分布")}</span>
              <span className="summary-val mono ellip" title={summaryBits}>
                {summaryBits || "—"}
              </span>
            </span>
            <span className="summary-item">
              <span className="summary-key">{t("影响 MiB")}</span>
              <span className="summary-val mono">
                {(plan.summary.bytes / 1048576).toFixed(1)}
              </span>
            </span>
            <span className={`summary-item${plan.review_required.length ? " is-warn" : ""}`}>
              <span className="summary-key">{t("需人工")}</span>
              <span className="summary-val mono">{plan.review_required.length}</span>
            </span>
            {(plan.summary.skipped_unchanged ?? 0) > 0 ? (
              <span className="summary-item">
                <span className="summary-key">{t("已跳过无变化")}</span>
                <span className="summary-val mono">{plan.summary.skipped_unchanged}</span>
              </span>
            ) : null}
          </div>
          {openError ? <p className="hint-inline err ellip">{openError}</p> : null}
        </header>

        <div className="modal-tabs">
          {TABS.map((name) => (
            <button
              key={name}
              className={`tab${tab === name ? " is-active" : ""}`}
              onClick={() => setTab(name)}
            >
              {name === "actions"
                ? t("动作明细（{n}）", { n: total })
                : t("需人工处理（{n}）", { n: plan.review_required.length })}
            </button>
          ))}
        </div>

        {tab === "actions" ? (
          <>
            <div className="modal-filter">
              <input
                className="input modal-search"
                value={query}
                placeholder={t("搜索路径或 DOI")}
                onChange={(event) => setQuery(event.target.value)}
              />
              <div className="chips">
                {OP_FILTERS.map((name) => (
                  <button
                    key={name}
                    className={`chip${opFilter === name ? " is-active" : ""}`}
                    onClick={() => setOpFilter(name)}
                  >
                    {name === "ALL" ? t("全部") : t(OP_LABEL[name] ?? name)}
                    {name !== "ALL" ? (
                      <span className="chip-n">{opCounts[name] ?? 0}</span>
                    ) : (
                      <span className="chip-n">{total}</span>
                    )}
                  </button>
                ))}
              </div>
            </div>
            <div className="modal-body" ref={actionsWrapRef}>
              <table className="table">
                <thead>
                  <tr>
                    <th className="c-op">{t("动作")}</th>
                    <th>{t("源")}</th>
                    <th>{t("目标")}</th>
                    <th className="c-menu" />
                  </tr>
                </thead>
                <tbody>
                  {/* V4.3.1-W45B：动作表接虚拟滚动。
                      整理/去重计划动辄上千个动作，全量画出来就是上千 × 3 个 `<td>`，
                      切一次操作类型筛选就整表重排。右键菜单与「更多操作」一字未改。 */}
                  <VirtualRows
                    items={pageRows}
                    scrollContainerRef={actionsWrapRef}
                    colSpan={4}
                    rowHeight={36}
                    renderRow={(action, index) => (
                      <tr
                        key={`${action.source_path}-${safePage}-${index}`}
                        onContextMenu={(event) =>
                          openMenu(event, actionMenu(action), baseOf(
                            relativeTo(action.source_path, root)))
                        }
                      >
                        <td className="c-op">
                          <span className={`badge${action.op_type === "DELETE" ? " warn" : ""}`}>
                            {t(OP_LABEL[action.op_type] ?? action.op_type)}
                          </span>
                        </td>
                        <PathDiffRow
                          source={relativeTo(action.source_path, root)}
                          target={action.target_path ? relativeTo(action.target_path, root) : ""}
                        />
                        <td className="c-menu">
                          <button
                            className="icon-btn"
                            title={t("更多操作")}
                            onClick={(event) => {
                              event.stopPropagation();
                              openMenu(event, actionMenu(action), baseOf(
                                relativeTo(action.source_path, root)));
                            }}
                          >
                            <Ellipsis size={14} />
                          </button>
                        </td>
                      </tr>
                    )}
                  />
                </tbody>
              </table>
              {filteredActions.length === 0 ? (
                <p className="empty-note">{t("没有匹配的动作")}</p>
              ) : null}
            </div>
            {filteredActions.length > PAGE_SIZE ? (
              <div className="pager">
                <button
                  className="btn tiny"
                  disabled={safePage === 0}
                  onClick={() => setPage(Math.max(0, safePage - 1))}
                >
                  {t("上一页")}
                </button>
                <span className="pager-status">
                  {t("第 {page} / {pages} 页 · 共 {n} 条", {
                    page: safePage + 1,
                    pages: pageCount,
                    n: filteredActions.length,
                  })}
                </span>
                <button
                  className="btn tiny"
                  disabled={safePage >= pageCount - 1}
                  onClick={() => setPage(Math.min(pageCount - 1, safePage + 1))}
                >
                  {t("下一页")}
                </button>
              </div>
            ) : null}
          </>
        ) : (
          <>
            <div className="modal-filter">
              <input
                className="input modal-search"
                value={reviewQuery}
                placeholder={t("搜索未处理文件")}
                onChange={(event) => setReviewQuery(event.target.value)}
              />
              <div className="chips">
                <button
                  className={`chip${reasonFilter === "ALL" ? " is-active" : ""}`}
                  onClick={() => setReasonFilter("ALL")}
                >
                  {t("全部 {n}", { n: plan.review_required.length })}
                </button>
                {reasonGroups.map(([reason, count]) => (
                  <button
                    key={reason}
                    className={`chip${reasonFilter === reason ? " is-active" : ""}`}
                    title={reason}
                    onClick={() => setReasonFilter(reason)}
                  >
                    {t(REASON_LABEL[reason] ?? reason)}
                    <span className="chip-n">{count}</span>
                  </button>
                ))}
              </div>
            </div>
            <div className="modal-body">
              {plan.review_required.length === 0 ? (
                <p className="empty-note">{t("没有需要人工处理的文件")}</p>
              ) : (
                <table className="table">
                  <thead>
                    <tr>
                      <th>{t("文件")}</th>
                      <th className="c-op">{t("原因")}</th>
                      <th className="c-menu" />
                    </tr>
                  </thead>
                  <tbody>
                    {reviewRows.map((item, index) => {
                      const rel = relativeTo(item.path ?? "", root);
                      const label = item.title ?? baseOf(rel);
                      return (
                        <tr
                          key={`${item.path ?? item.work_id ?? index}-${safeReviewPage}`}
                          className="is-clickable"
                          onContextMenu={(event) => openMenu(event, reviewMenu(item), label)}
                          onDoubleClick={() => openPdf(item.path)}
                        >
                          <td className="mono ellip" title={item.path ?? ""}>
                            <div>{rel || "—"}</div>
                            {item.target ? (
                              <div className="review-target ellip" title={item.target}>
                                → {relativeTo(item.target, root)}
                              </div>
                            ) : null}
                          </td>
                          <td className="c-op">
                            <span className="badge warn">
                              {t(REASON_LABEL[String(item.reason)] ?? String(item.reason))}
                            </span>
                          </td>
                          <td className="c-menu">
                            <button
                              className="icon-btn"
                              title={t("更多操作")}
                              onClick={(event) => {
                                event.stopPropagation();
                                openMenu(event, reviewMenu(item), label);
                              }}
                              onDoubleClick={(event) => event.stopPropagation()}
                            >
                              <Ellipsis size={14} />
                            </button>
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              )}
              {plan.review_required.length > 0 ? (
                <p className="empty-note">
                  {t("这些文件不在本次动作列表内：先处理掉，再重新生成计划。")}
                </p>
              ) : null}
            </div>
            {filteredReview.length > PAGE_SIZE ? (
              <div className="pager">
                <button
                  className="btn tiny"
                  disabled={safeReviewPage === 0}
                  onClick={() => setReviewPage(Math.max(0, safeReviewPage - 1))}
                >
                  {t("上一页")}
                </button>
                <span className="pager-status">
                  {t("第 {page} / {pages} 页 · 共 {n} 条", {
                    page: safeReviewPage + 1,
                    pages: reviewPageCount,
                    n: filteredReview.length,
                  })}
                </span>
                <button
                  className="btn tiny"
                  disabled={safeReviewPage >= reviewPageCount - 1}
                  onClick={() => setReviewPage(Math.min(reviewPageCount - 1, safeReviewPage + 1))}
                >
                  {t("下一页")}
                </button>
              </div>
            ) : null}
          </>
        )}

        {error ? <p className="hint-inline err modal-error">{error}</p> : null}

        {task ? (
          <div className="modal-progress">
            <TaskProgressBar
              task={task}
              onAbort={onAbort}
              aborting={aborting}
              note={abortNote}
              compact
            />
          </div>
        ) : null}

        <footer className="modal-foot">
          {!task && planStep ? <span className="hint-inline ellip">{planStep}</span> : null}
          <label className="toggle">
            <input
              type="checkbox"
              checked={confirmed}
              onChange={(event) => onConfirmedChange(event.target.checked)}
            />
            {t("已核对动作列表")}
          </label>
          <span className="spacer" />
          <button className="btn" onClick={onCancel}>
            {t("取消")}
          </button>
          <button
            className="btn primary"
            disabled={!confirmed || busy || !plan.summary.total}
            onClick={onSubmit}
          >
            {t("确认审批并执行")}
          </button>
        </footer>
      </div>

      {/* 挂在同一个 React 子树里（DOM 上它 portal 到 body，``.ctx-menu`` 的
          ``z-index: 9000`` 高于 ``.modal-back`` 的 40），所以菜单永远在弹层之上；
          遮罩的 onMouseDown 已经按 target 比对过，点菜单项不会顺手关掉审批窗。 */}
      <ContextMenu menu={menu} onClose={closeMenu} />
    </div>
  );
}
