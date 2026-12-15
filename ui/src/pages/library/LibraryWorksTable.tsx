/**
 * Wave 50B-1：「文献列表」模块节点。
 *
 * 纯展示：state 与回调一律由入口壳传入；`multiSelectControls` / `batchBar` 两块
 * 共享控件由入口壳渲染后以 ReactNode 传进来（列表卡与目录卡共用同一份）。
 */
import type { Dispatch, ReactNode, SetStateAction } from "react";
import type { MouseEvent as ReactMouseEvent } from "react";
import { Ellipsis, FolderOpen, Search } from "lucide-react";
import EmptyState from "../../components/EmptyState";
import { type MenuItem, useContextMenu } from "../../components/ContextMenu";
import type {
  LibraryBrowsePayload,
  LibraryWork,
  LibraryWorkFile,
  LibraryWorksPayload,
  ZoteroMatch,
} from "../../types";
import { PAGE_SIZE, type SelectedWork, type T } from "./constants";
import { useMultiSelectControls } from "./useMultiSelectControls";

type OpenMenu = ReturnType<typeof useContextMenu>["openMenu"];

export interface LibraryWorksTableProps {
  t: T;
  data: LibraryWorksPayload | null;
  libId: string;
  offset: number;
  setOffset: Dispatch<SetStateAction<number>>;
  setSelectedId: Dispatch<SetStateAction<number | null>>;
  pageCount: number;
  pageIndex: number;
  totalWorks: number;
  busy: boolean;
  planBusy: boolean;
  brushKind: "works" | "browse" | null;
  selectedId: number | null;
  pageWorkIds: number[];
  multiSelect: boolean;
  setMultiSelect: Dispatch<SetStateAction<boolean>>;
  exitMultiSelect: () => void;
  mode: "works" | "browse";
  browse: LibraryBrowsePayload | null;
  batchBar: ReactNode;
  batchOpen: boolean;
  allPageSelected: boolean;
  allFilesSelected: boolean;
  pickedWorks: Map<number, SelectedWork>;
  pickedWorkList: SelectedWork[];
  zoteroMatches: Record<string, ZoteroMatch>;
  toggleWork: (item: LibraryWork) => void;
  togglePageWorks: () => void;
  togglePageFiles: () => void;
  handleWorkClick: (event: ReactMouseEvent, item: LibraryWork) => void;
  handleWorkCheckClick: (event: ReactMouseEvent, item: LibraryWork) => void;
  beginBrush: (kind: "works" | "browse", key: number | string, currentChecked: boolean) => void;
  brushEnter: (kind: "works" | "browse", key: number | string) => void;
  openFile: (relPath: string) => Promise<unknown>;
  openMenu: OpenMenu;
  workMenu: (work: LibraryWork, file?: LibraryWorkFile) => MenuItem[];
  batchMenu: () => MenuItem[];
}

export default function LibraryWorksTable({
  t, data, libId, offset, setOffset, setSelectedId, pageCount, pageIndex, totalWorks,
  busy, planBusy, brushKind, selectedId, pageWorkIds, multiSelect, setMultiSelect,
  exitMultiSelect, mode, browse, batchBar, batchOpen,
  allPageSelected, allFilesSelected, pickedWorks, pickedWorkList, zoteroMatches, toggleWork,
  togglePageWorks, togglePageFiles, handleWorkClick, handleWorkCheckClick, beginBrush,
  brushEnter,
  openFile, openMenu, workMenu, batchMenu,
}: LibraryWorksTableProps) {
  const multiSelectControls = useMultiSelectControls({
    t, mode, multiSelect, setMultiSelect, exitMultiSelect, pageWorkIds, browse,
    togglePageWorks, togglePageFiles, allPageSelected, allFilesSelected,
  });
  return (
    <div className="card">
      <div className="card-head">
        <span className="card-title">{t("文献")}</span>
        <span className="badge">{data?.total ?? 0}</span>
        <span className="spacer" />
        {multiSelectControls}
        {planBusy ? <span className="hint-inline">{t("生成中")}</span> : null}
      </div>
      {batchBar}
      <div
        className={`table-wrap tall${brushKind === "works" ? " is-brush-selecting" : ""}`}
      >
        <table className="table">
          <thead>
            <tr>
              {multiSelect ? (
                <th className="c-check">
                  <input
                    type="checkbox"
                    className="row-check"
                    checked={allPageSelected}
                    ref={(node) => {
                      if (node) {
                        node.indeterminate = pickedWorkList.length > 0 && !allPageSelected;
                      }
                    }}
                    title={t("全选本页（当前 {n} 行）", { n: pageWorkIds.length })}
                    aria-label={t("全选本页（当前 {n} 行）", { n: pageWorkIds.length })}
                    onChange={togglePageWorks}
                  />
                </th>
              ) : null}
              <th>DOI</th>
              <th>{t("标题")}</th>
              <th className="c-author">{t("作者")}</th>
              <th className="c-year">{t("年")}</th>
              <th className="c-files">{t("文件")}</th>
              <th className="c-op" />
            </tr>
          </thead>
          <tbody>
            {(data?.items ?? []).map((item) => {
              const present = item.files.filter((file) => file.exists).length;
              const primary =
                item.files.find((file) => file.exists) ?? item.files[0] ?? null;
              const checked = pickedWorks.has(item.work_id);
              return (
                <tr
                  key={item.work_id}
                  className={`is-clickable${item.work_id === selectedId ? " is-selected" : ""}`}
                  onClick={(event) => handleWorkClick(event, item)}
                  onPointerEnter={() => brushEnter("works", item.work_id)}
                  onContextMenu={(event) => {
                    setSelectedId(item.work_id);
                    // 右键一条已在批量选择里的行 → 先给批量动作，再给单行动作。
                    // 两组之间必须有分隔线，否则"打开 PDF"看起来像是批量的第
                    // 五个动作，那是会出事的误读。
                    const single = workMenu(item);
                    const items =
                      batchOpen && checked
                        ? [...batchMenu(), ...single.map((entry, index) =>
                            index === 0 ? { ...entry, separatorBefore: true } : entry)]
                        : single;
                    openMenu(event, items, item.title ?? undefined);
                  }}
                  onDoubleClick={() => {
                    if (primary?.exists) void openFile(primary.rel_path);
                  }}
                >
                  {multiSelect ? (
                    <td
                      className="c-check"
                      onPointerDown={(event) => {
                        if (event.button !== 0 || event.shiftKey) return;
                        beginBrush("works", item.work_id, checked);
                      }}
                    >
                      <input
                        type="checkbox"
                        className="row-check"
                        checked={checked}
                        aria-label={t("选中 {target}", { target: item.title ?? item.doi ?? item.work_id })}
                        title={t("选中这一条")}
                        onClick={(event) => handleWorkCheckClick(event, item)}
                        onChange={() => {}}
                        onKeyDown={(event) => {
                          if (event.key === " " || event.key === "Enter") {
                            event.preventDefault();
                            toggleWork(item);
                          }
                        }}
                      />
                    </td>
                  ) : null}
                  <td className="mono ellip" title={item.doi ?? ""}>
                    {item.doi ?? "—"}
                  </td>
                  <td className="ellip c-title" title={item.title ?? ""}>
                    {zoteroMatches[String(item.work_id)] ? (
                      <span
                        className="badge accent"
                        title={`Zotero ${zoteroMatches[String(item.work_id)].item_key}`}
                      >
                        Z
                      </span>
                    ) : null}{" "}
                    {item.title || "—"}
                  </td>
                  <td className="ellip c-author">{item.first_author_family || "—"}</td>
                  <td className="c-year">{item.year ?? ""}</td>
                  <td className="c-files">
                    <span className={`badge${present ? " ok" : " warn"}`}>
                      {present}/{item.files.length}
                    </span>
                  </td>
                  <td className="c-op">
                    <button
                      className="icon-btn"
                      title={t("更多操作")}
                      onClick={(event) => {
                        event.stopPropagation();
                        openMenu(event, workMenu(item), item.title ?? undefined);
                      }}
                    >
                      <Ellipsis size={14} />
                    </button>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
        {libId && (data?.items.length ?? 0) === 0 ? (
          busy ? (
            /* V4.1-W29：读取中不再是三个字，而是一叠与真实行同高的骨架条——
               它说的是"马上会有一张表"，而不是"这里没有东西"。 */
            <div className="skeleton-list" aria-busy="true" aria-live="polite">
              <span className="skeleton-row" />
              <span className="skeleton-row" />
              <span className="skeleton-row is-short" />
              <span className="skeleton-row" />
              <span className="skeleton-row is-short" />
            </div>
          ) : (
            <EmptyState
              icon={<Search size={18} />}
              title={t("无匹配文献")}
              hint={t("换一个搜索词，或放宽筛选条件再试")}
            />
          )
        ) : null}
        {!libId ? (
          <EmptyState
            icon={<FolderOpen size={18} />}
            title={t("先登记一个库")}
            hint={t("在「管理 ▾」里登记一个文献库，文献表会出现在这里")}
          />
        ) : null}
      </div>
      {libId && totalWorks > 0 ? (
        <div className="pager">
          <button
            type="button"
            className="btn subtle"
            disabled={busy || offset <= 0}
            onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}
          >
            {t("上一页")}
          </button>
          <span className="pager-status">
            {t("第 {page} / {pages} 页 · 共 {n} 篇", {
              page: pageIndex, pages: pageCount, n: totalWorks,
            })}
          </span>
          <button
            type="button"
            className="btn subtle"
            disabled={busy || offset + PAGE_SIZE >= totalWorks}
            onClick={() => setOffset(offset + PAGE_SIZE)}
          >
            {t("下一页")}
          </button>
        </div>
      ) : null}
    </div>
  );
}
