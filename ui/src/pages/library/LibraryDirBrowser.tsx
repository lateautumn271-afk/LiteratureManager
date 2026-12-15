/**
 * Wave 50B-1：「目录浏览」模块节点（面包屑 + `<VirtualRows>` 窗口化表格 + 多选）。
 *
 * `VirtualRows` 由入口壳注入：`test_v4_wave50a` 逐字断言入口文件里有
 * `import VirtualRows from "../components/VirtualRows";`，而子模块位于
 * `pages/library/`，相对深度不同——用 props 注入而不是在两处各写一条 import。
 */
import type { Dispatch, ReactNode, RefObject, SetStateAction } from "react";
import type { MouseEvent as ReactMouseEvent } from "react";
import { ChevronRight, Ellipsis, FileText, FolderOpen } from "lucide-react";
import EmptyState from "../../components/EmptyState";
import { type MenuItem, useContextMenu } from "../../components/ContextMenu";
import VirtualRows from "../../components/VirtualRows";
import type { BrowseDir, BrowseFile, LibraryBrowsePayload } from "../../types";
import { dirname, humanSize, type SelectedPdf, type T } from "./constants";
import { useMultiSelectControls } from "./useMultiSelectControls";

type OpenMenu = ReturnType<typeof useContextMenu>["openMenu"];
export type BrowseRow =
  | { kind: "dir"; dir: BrowseDir }
  | { kind: "file"; file: BrowseFile };

export interface LibraryDirBrowserProps {
  t: T;
  VirtualRows: typeof VirtualRows;
  libId: string;
  browse: LibraryBrowsePayload | null;
  browsePath: string;
  setBrowsePath: Dispatch<SetStateAction<string>>;
  browseBusy: boolean;
  browseRows: BrowseRow[];
  browseWrapRef: RefObject<HTMLDivElement>;
  brushKind: "works" | "browse" | null;
  multiSelect: boolean;
  setMultiSelect: Dispatch<SetStateAction<boolean>>;
  exitMultiSelect: () => void;
  mode: "works" | "browse";
  pageWorkIds: number[];
  allPageSelected: boolean;
  batchBar: ReactNode;
  batchOpen: boolean;
  allFilesSelected: boolean;
  pickedFiles: Map<string, SelectedPdf>;
  pickedFileList: SelectedPdf[];
  toggleFile: (file: BrowseFile) => void;
  togglePageFiles: () => void;
  togglePageWorks: () => void;
  handleFileClick: (event: ReactMouseEvent, file: BrowseFile) => void;
  handleFileCheckClick: (event: ReactMouseEvent, file: BrowseFile) => void;
  beginBrush: (kind: "works" | "browse", key: number | string, currentChecked: boolean) => void;
  brushEnter: (kind: "works" | "browse", key: number | string) => void;
  openDir: (relPath?: string) => Promise<unknown>;
  openMenu: OpenMenu;
  dirMenu: (name: string, relPath: string) => MenuItem[];
  batchMenu: () => MenuItem[];
  browseFileMenu: (name: string, relPath: string) => MenuItem[];
}

export default function LibraryDirBrowser({
  t, VirtualRows, libId, browse, browsePath, setBrowsePath, browseBusy, browseRows,
  browseWrapRef, brushKind, multiSelect, setMultiSelect, exitMultiSelect, mode,
  pageWorkIds, allPageSelected, batchBar, batchOpen,
  allFilesSelected, pickedFiles, pickedFileList, toggleFile, togglePageFiles,
  togglePageWorks,
  handleFileClick, handleFileCheckClick, beginBrush, brushEnter, openDir, openMenu,
  dirMenu, browseFileMenu, batchMenu,
}: LibraryDirBrowserProps) {
  const multiSelectControls = useMultiSelectControls({
    t, mode, multiSelect, setMultiSelect, exitMultiSelect, pageWorkIds, browse,
    togglePageWorks, togglePageFiles, allPageSelected, allFilesSelected,
  });
  return (
    <div className="card">
      <div className="card-head">
        <span className="card-title">{t("目录")}</span>
        <span className="spacer" />
        {multiSelectControls}
        {browseBusy ? <span className="hint-inline">{t("读取中")}</span> : null}
        <span className="badge">{browse?.dirs.length ?? 0} {t("文件夹")}</span>
        <span className="badge">{browse?.files.length ?? 0} PDF</span>
        <button
          className="icon-btn"
          title={t("在资源管理器打开当前目录")}
          disabled={!libId}
          onClick={() => void openDir(browsePath)}
        >
          <FolderOpen size={14} />
        </button>
      </div>

      <div className="crumbs">
        {(browse?.breadcrumbs ?? [{ name: t("库根"), rel_path: "" }]).map((crumb, index, all) => (
          <span key={crumb.rel_path || "root"} className="crumb-item">
            {index ? <ChevronRight size={12} className="crumb-sep" /> : null}
            <button
              className={`crumb${index === all.length - 1 ? " is-current" : ""}`}
              onClick={() => setBrowsePath(crumb.rel_path)}
            >
              {crumb.name}
            </button>
          </span>
        ))}
      </div>

      {batchBar}
      <div
        ref={browseWrapRef}
        className={`table-wrap tall${brushKind === "browse" ? " is-brush-selecting" : ""}`}
      >
        <table className="table">
          <thead>
            <tr>
              {multiSelect ? (
                <th className="c-check">
                  <input
                    type="checkbox"
                    className="row-check"
                    checked={allFilesSelected}
                    ref={(node) => {
                      if (node) {
                        node.indeterminate = pickedFileList.length > 0 && !allFilesSelected;
                      }
                    }}
                    title={t("全选本页（当前 {n} 个 PDF）", {
                      n: (browse?.files ?? []).length,
                    })}
                    aria-label={t("全选本页（当前 {n} 个 PDF）", {
                      n: (browse?.files ?? []).length,
                    })}
                    onChange={togglePageFiles}
                  />
                </th>
              ) : null}
              <th>{t("名称")}</th>
              <th className="c-year">{t("类型")}</th>
              <th className="c-files">{t("大小")}</th>
              <th className="c-op" />
            </tr>
          </thead>
          <tbody>
            <VirtualRows
              items={browseRows}
              scrollContainerRef={browseWrapRef}
              rowHeight={36}
              colSpan={multiSelect ? 5 : 4}
              renderRow={(row) => {
                if (row.kind === "dir") {
                  const dir = row.dir;
                  return (
                    <tr
                      key={dir.rel_path}
                      className="is-clickable"
                      onClick={() => setBrowsePath(dir.rel_path)}
                      onContextMenu={(event) => openMenu(event, dirMenu(dir.name, dir.rel_path))}
                      onDoubleClick={() => void openDir(dir.rel_path)}
                    >
                      {multiSelect ? <td className="c-check" /> : null}
                      <td className="ellip" title={dir.rel_path}>
                        <FolderOpen size={13} className="row-icon" /> {dir.name}
                      </td>
                      <td className="c-year">{t("文件夹")}</td>
                      <td className="c-files">—</td>
                      <td className="c-op">
                        <button
                          className="icon-btn"
                          title={t("更多操作")}
                          onClick={(event) => {
                            event.stopPropagation();
                            openMenu(event, dirMenu(dir.name, dir.rel_path));
                          }}
                        >
                          <Ellipsis size={14} />
                        </button>
                      </td>
                    </tr>
                  );
                }
                const file = row.file;
                const checked = pickedFiles.has(file.rel_path);
                return (
                  <tr
                    key={file.rel_path}
                    className={`is-clickable${checked ? " is-selected" : ""}`}
                    onClick={(event) => handleFileClick(event, file)}
                    onPointerEnter={() => brushEnter("browse", file.rel_path)}
                    onContextMenu={(event) => {
                      const single = browseFileMenu(file.name, file.rel_path);
                      const items =
                        batchOpen && checked
                          ? [...batchMenu(), ...single.map((entry, index) =>
                              index === 0 ? { ...entry, separatorBefore: true } : entry)]
                          : single;
                      openMenu(event, items, file.title ?? file.name);
                    }}
                    onDoubleClick={() => void openDir(dirname(file.rel_path))}
                  >
                    {multiSelect ? (
                      <td
                        className="c-check"
                        onPointerDown={(event) => {
                          if (event.button !== 0 || event.shiftKey) return;
                          beginBrush("browse", file.rel_path, checked);
                        }}
                      >
                        <input
                          type="checkbox"
                          className="row-check"
                          checked={checked}
                          aria-label={t("选中 {target}", { target: file.name })}
                          title={t("选中这一条")}
                          onClick={(event) => handleFileCheckClick(event, file)}
                          onChange={() => {}}
                          onKeyDown={(event) => {
                            if (event.key === " " || event.key === "Enter") {
                              event.preventDefault();
                              toggleFile(file);
                            }
                          }}
                        />
                      </td>
                    ) : null}
                    <td className="ellip" title={file.rel_path}>
                      <FileText size={13} className="row-icon" /> {file.name}
                    </td>
                    <td className="c-year">
                      {file.indexed ? <span className="badge ok">{t("已入库")}</span> : "PDF"}
                    </td>
                    <td className="c-files mono">{humanSize(file.size_bytes)}</td>
                    <td className="c-op">
                      <button
                        className="icon-btn"
                        title={t("更多操作")}
                        onClick={(event) => {
                          event.stopPropagation();
                          openMenu(event, browseFileMenu(file.name, file.rel_path), file.title ?? file.name);
                        }}
                      >
                        <Ellipsis size={14} />
                      </button>
                    </td>
                  </tr>
                );
              }}
            />
          </tbody>
        </table>
        {libId && !browseBusy && browse
          && browse.dirs.length === 0 && browse.files.length === 0 ? (
          <EmptyState
            icon={<FolderOpen size={18} />}
            title={t("这一层没有子文件夹或 PDF")}
            hint={t("点面包屑回到上一层，或换一个子文件夹")}
          />
        ) : null}
        {!libId ? (
          <EmptyState
            icon={<FolderOpen size={18} />}
            title={t("先登记一个库")}
            hint={t("在「管理 ▾」里登记一个文献库，文件夹树会出现在这里")}
          />
        ) : null}
      </div>
    </div>
  );
}
