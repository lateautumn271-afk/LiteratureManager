/**
 * Wave 50B-1：从 `LibraryPage.tsx` 抽出的批量动作清单、「管理 ▾」条目、批量操作栏
 * 与三张右键菜单。
 *
 * 批量条与右键菜单**共用同一份** `batchMenu`，免得两处文案 / 顺序漂移；「管理 ▾」
 * 一个条目都不许删（登记库、扫描入库、打开目录、导入 Zotero、删除库都在里面），
 * 顺序按"建设性 → 破坏性"排。
 */
import { useCallback } from "react";
import type { Dispatch, SetStateAction } from "react";
import {
  ChevronRight,
  Copy,
  FileText,
  FolderOpen,
  FolderTree,
  Hash,
  Plus,
  ScanLine,
  Search,
  Trash2,
  Type,
  Unlink,
  X,
  Zap,
} from "lucide-react";
import { copyText, type MenuItem } from "../../components/ContextMenu";
import type { PopoverEntry } from "../../components/PopoverMenu";
import { playSound } from "../../sound";
import type { LibraryWork, LibraryWorkFile } from "../../types";
import { dirname, MAX_BATCH_FILES, type SelectedPdf, type SelectedWork, type T } from "./constants";

export interface UseLibraryMenusParams {
  t: T;
  libId: string;
  mode: "works" | "browse";
  browsePath: string;
  setBrowsePath: Dispatch<SetStateAction<string>>;
  selectedCount: number;
  batchOpen: boolean;
  pickedWorkList: SelectedWork[];
  pickedFileList: SelectedPdf[];
  migrateKeys: string[];
  clearSelection: () => void;
  openRemoveWorksModal: (workIds: number[]) => void;
  openFile: (relPath: string) => Promise<void>;
  openDir: (relPath?: string) => Promise<void>;
  fullPath: (relPath: string) => string;
  onNotice: (text: string) => void;
  onSendToDiscover: (paths: string[]) => void;
  setError: Dispatch<SetStateAction<string>>;
  setZoteroScope: Dispatch<SetStateAction<number[] | null>>;
  setZoteroNote: Dispatch<SetStateAction<string>>;
  setZoteroPanel: Dispatch<SetStateAction<boolean>>;
  register: boolean;
  setRegister: Dispatch<SetStateAction<boolean>>;
  adoptOpen: boolean;
  setAdoptOpen: Dispatch<SetStateAction<boolean>>;
  zoteroPanel: boolean;
  setRemoveError: Dispatch<SetStateAction<string>>;
  setRemoveOpen: Dispatch<SetStateAction<boolean>>;
  setMigrateOpen: Dispatch<SetStateAction<boolean>>;
}

export function useLibraryMenus({
  t, libId, mode, browsePath, setBrowsePath, selectedCount, batchOpen, pickedWorkList, pickedFileList,
  migrateKeys, clearSelection, openRemoveWorksModal, openFile, openDir, fullPath,
  onNotice, onSendToDiscover, setError, setZoteroScope, setZoteroNote,
  setZoteroPanel, register, setRegister, adoptOpen, setAdoptOpen, zoteroPanel,
  setRemoveError, setRemoveOpen, setMigrateOpen,
}: UseLibraryMenusParams) {
  /** 复制路径：只复制真实存在的绝对路径，并把"跳过了几条"如实说出来。 */
  const copySelectedPaths = useCallback(async () => {
    const source = mode === "works" ? pickedWorkList : pickedFileList;
    const paths = source.map((item) => String(item.abs_path ?? "").trim()).filter(Boolean);
    const skipped = source.length - paths.length;
    if (!paths.length) {
      onNotice(t("选中的条目都没有本地 PDF 路径，没有可复制的路径"));
      return;
    }
    const ok = await copyText(paths.join("\n"));
    if (!ok) {
      playSound("warn");
      onNotice(t("复制失败：剪贴板不可用"));
      return;
    }
    playSound("tap");
    onNotice(
      skipped
        ? t("已复制 {n} 条路径，{m} 条没有本地 PDF 已跳过", { n: paths.length, m: skipped })
        : t("已复制 {n} 条路径", { n: paths.length }),
    );
  }, [mode, onNotice, pickedFileList, pickedWorkList, t]);

  /** 复制 DOI：去重、丢掉空值，一行一个。 */
  const copySelectedDois = useCallback(async () => {
    const seen = new Set<string>();
    pickedWorkList.forEach((item) => {
      const doi = String(item.doi ?? "").trim();
      if (doi) seen.add(doi);
    });
    const dois = Array.from(seen);
    if (!dois.length) {
      onNotice(t("选中的文献都没有 DOI（中文文献常用 CSTR / CNKI 标识）"));
      return;
    }
    const ok = await copyText(dois.join("\n"));
    playSound(ok ? "tap" : "warn");
    onNotice(
      ok ? t("已复制 {n} 条 DOI", { n: dois.length }) : t("复制失败：剪贴板不可用"),
    );
  }, [onNotice, pickedWorkList, t]);

  /**
   * 送去「发现与导入」批量解析。
   *
   * 三件事必须同时成立才算交接成功：去重后的路径非空、条数不超过
   * `MAX_BATCH_FILES`、App 真的切到了发现页。所以"0 条"与"超过上限"都在这里
   * 明确说出来，而不是安静地跳过去让用户以为点了没反应。
   */
  const sendSelectedToDiscover = useCallback(() => {
    const source = mode === "works" ? pickedWorkList : pickedFileList;
    const seen = new Set<string>();
    source.forEach((item) => {
      const path = String(item.abs_path ?? "").trim();
      if (path) seen.add(path);
    });
    const paths = Array.from(seen);
    if (!paths.length) {
      onNotice(t("选中的文献都没有本地 PDF，无法送去解析"));
      return;
    }
    if (paths.length > MAX_BATCH_FILES) {
      const trimmed = paths.slice(0, MAX_BATCH_FILES);
      onSendToDiscover(trimmed);
      playSound("tap");
      onNotice(
        t("最多一次送入 {n} 个 PDF，已送入前 {n} 个（共 {m} 个）", {
          n: MAX_BATCH_FILES,
          m: paths.length,
        }),
      );
      return;
    }
    onSendToDiscover(paths);
    playSound("tap");
    onNotice(t("已送去「发现与导入」{n} 个 PDF", { n: paths.length }));
  }, [mode, onNotice, onSendToDiscover, pickedFileList, pickedWorkList, t]);

  /** 批量导入 Zotero：打开既有面板，并把作用域预置为选中的 work_id。 */
  const openZoteroForSelection = useCallback(() => {
    const ids = pickedWorkList.map((item) => item.work_id);
    if (!ids.length) {
      onNotice(t("请先在「已入库」里选择文献"));
      return;
    }
    setZoteroScope(ids);
    setZoteroNote("");
    setZoteroPanel(true);
  }, [onNotice, pickedWorkList, t]);

  /** 批量动作清单：工具条与右键菜单共用同一份，避免两处文案/顺序漂移。 */
  const batchMenu = useCallback(
    (): MenuItem[] => {
      const items: MenuItem[] = [
        {
          id: "copy-paths",
          label: t("批量复制路径"),
          icon: <Copy size={13} />,
          onSelect: () => void copySelectedPaths(),
        },
        {
          id: "to-discover",
          label: t("送去「发现与导入」批量解析"),
          icon: <Search size={13} />,
          onSelect: () => sendSelectedToDiscover(),
        },
      ];
      if (mode === "works") {
        items.push({
          id: "copy-dois",
          label: t("批量复制 DOI"),
          icon: <Hash size={13} />,
          onSelect: () => void copySelectedDois(),
        });
      items.push({
        id: "to-zotero",
        label: t("批量导入到 Zotero"),
        icon: <Zap size={13} />,
        separatorBefore: true,
        onSelect: () => openZoteroForSelection(),
      });
      /* V4.3.2-W47B：仅在已入库视图提供；`mode === "browse"` 下选的是文件不是文献。 */
      items.push({
        id: "remove-from-library",
        label: t("从库移除记录"),
        icon: <Unlink size={13} />,
        separatorBefore: true,
        onSelect: () => openRemoveWorksModal(pickedWorkList.map((work) => work.work_id)),
      });
    }
    items.push({
      id: "clear",
      label: t("清空已选"),
      icon: <X size={13} />,
      separatorBefore: true,
      onSelect: () => clearSelection(),
    });
    return items;
    },
    [
      clearSelection, copySelectedDois, copySelectedPaths, mode,
      openRemoveWorksModal, openZoteroForSelection, pickedWorkList,
      sendSelectedToDiscover, t,
    ],
  );

  /**
   * 「管理 ▾」的全部条目。
   *
   * 这一页原来的九个按钮里，只有「刷新」与「多选」是一天点几次的；剩下七个
   * 一年点几次。按披露预算（Tier-2）它们必须收起来——但**一个都不许删**：
   * 登记库、扫描入库、打开目录、导入 Zotero、删除库（取消登记）都在这里，顺序按
   * "建设性 → 破坏性"排，删除库前后各有分隔线。
   *
   * V4.0.1（Wave 28）：三个布局预设**搬走了**——它们搬进顶栏那个四页共用的
   * 「⊞ 布局」。放在弹层里等于没有：用户的原话是"另外两页的布局按钮被删了"。
   */
  const manageItems: PopoverEntry[] = [
    {
      id: "register",
      label: t("登记库"),
      icon: <Plus size={13} />,
      checked: register,
      onSelect: () => setRegister((current) => !current),
    },
    {
      id: "adopt",
      label: t("扫描入库"),
      icon: <ScanLine size={13} />,
      checked: adoptOpen,
      disabled: !libId,
      onSelect: () => setAdoptOpen((current) => !current),
    },
    {
      id: "open-dir",
      label: t("打开目录"),
      icon: <FolderTree size={13} />,
      disabled: !libId,
      onSelect: () => void openDir(mode === "browse" ? browsePath : ""),
    },
    {
      id: "zotero",
      label: t("导入到 Zotero"),
      icon: <Zap size={13} />,
      checked: zoteroPanel,
      disabled: !libId,
      // 从命令条打开＝整库。批量入口（右键/批量条）会自己把作用域设好。
      onSelect: () => {
        setZoteroScope(null);
        setZoteroPanel((current) => !current);
      },
    },
    { id: "sep-destructive", divider: true },
    {
      id: "remove",
      label: t("删除库（取消登记）"),
      icon: <Trash2 size={13} />,
      danger: true,
      disabled: !libId,
      onSelect: () => {
        setRemoveError("");
        setRemoveOpen(true);
      },
    },
  ];

  /**
   * 批量操作栏。两个视图共用同一份 DOM，所以「已选 N 项」这个数字在哪一屏都
   * 指的是当前视图的选择——不存在"我在目录页却复制的文献库路径"。
   *
   * 门槛：`selectedCount >= 2`，或复选框模式下 `>= 1`（用户已经明确进入多选
   * 意图，一条也该给动作）。
   */
  const batchBar = batchOpen ? (
    <div className="batch-bar" role="region" aria-label={t("批量操作")}>
      <span className="batch-count">{t("已选 {n} 项", { n: selectedCount })}</span>
      <div className="batch-actions">
        <button
          className="btn tiny"
          title={t("复制所选 PDF 的绝对路径，一行一个")}
          onClick={() => void copySelectedPaths()}
        >
          <Copy size={12} /> {t("批量复制路径")}
        </button>
        <button
          className="btn tiny"
          title={t("把所选 PDF 交给「发现与导入」批量解析（一次最多 {n} 个）", {
            n: MAX_BATCH_FILES,
          })}
          onClick={() => sendSelectedToDiscover()}
        >
          <Search size={12} /> {t("送去「发现与导入」批量解析")}
        </button>
        {mode === "works" ? (
          <>
            <button
              className="btn tiny"
              title={t("复制所选文献的 DOI，去重后一行一个")}
              onClick={() => void copySelectedDois()}
            >
              <Hash size={12} /> {t("批量复制 DOI")}
            </button>
            <button
              className="btn tiny"
              title={t("只导出/直推所选的 {n} 篇到 Zotero", { n: selectedCount })}
              onClick={() => openZoteroForSelection()}
            >
              <Zap size={12} /> {t("批量导入到 Zotero")}
            </button>
            {/* V4.3.1-W43B：迁错库的事后补救。走 ADR-0003——先看计划，再审批执行。 */}
            <button
              className="btn tiny"
              disabled={!migrateKeys.length}
              title={
                migrateKeys.length
                  ? t("把所选的 {n} 篇文献迁到另一个文献库（先预览计划，确认后再执行）", {
                      n: migrateKeys.length,
                    })
                  : t("所选文献没有可用于迁移的标识（DOI 或指纹）")
              }
              onClick={() => setMigrateOpen(true)}
            >
              <FolderTree size={12} /> {t("迁移到其他库")}
            </button>
            {/* V4.3.2-W47B：只摘索引，不删磁盘文件——图标用 Unlink 而不是 Trash。 */}
            <button
              className="btn tiny"
              title={t("把所选的 {n} 篇文献从当前库移除（仅删数据库索引，不删磁盘 PDF）", {
                n: selectedCount,
              })}
              onClick={() => openRemoveWorksModal(pickedWorkList.map((work) => work.work_id))}
            >
              <Unlink size={12} /> {t("从库移除记录")}
            </button>
          </>
        ) : null}
      </div>
      <span className="spacer" />
      <button className="btn tiny subtle" onClick={() => clearSelection()}>
        <X size={12} /> {t("清空已选")}
      </button>
    </div>
  ) : null;

  const copy = useCallback(
    async (value: string | null | undefined, label: string) => {
      const ok = await copyText(String(value ?? ""));
      if (ok) onNotice(t("已复制 {item}", { item: t(label) }));
      else setError(t("复制失败：剪贴板不可用"));
    },
    [onNotice, t],
  );

  const workMenu = useCallback(
    (work: LibraryWork, file?: LibraryWorkFile): MenuItem[] => {
      const target = file ?? work.files.find((item) => item.exists) ?? work.files[0] ?? null;
      return [
        {
          id: "open",
          label: t("打开 PDF"),
          icon: <FileText size={13} />,
          disabled: !target?.exists,
          onSelect: () => {
            if (target?.exists) void openFile(target.rel_path);
          },
        },
        {
          id: "folder",
          label: t("打开所在文件夹"),
          icon: <FolderOpen size={13} />,
          disabled: !target,
          onSelect: () => {
            if (target) void openDir(dirname(target.rel_path));
          },
        },
        {
          id: "path",
          label: t("复制完整路径"),
          icon: <Copy size={13} />,
          disabled: !target,
          onSelect: () => void copy(fullPath(target?.rel_path ?? ""), t("完整路径")),
        },
        {
          id: "doi",
          label: t("复制 DOI"),
          icon: <Hash size={13} />,
          separatorBefore: true,
          disabled: !work.doi,
          onSelect: () => void copy(work.doi, " DOI"),
        },
        {
          id: "title",
          label: t("复制标题"),
          icon: <Type size={13} />,
          disabled: !work.title,
          onSelect: () => void copy(work.title, t("标题")),
        },
        /* V4.3.2-W47B：单行移除入口。只摘索引，磁盘 PDF 原样留在原处。 */
        {
          id: "remove-from-library",
          label: t("从库移除记录"),
          icon: <Unlink size={13} />,
          separatorBefore: true,
          onSelect: () => openRemoveWorksModal([work.work_id]),
        },
      ];
    },
    [copy, fullPath, openDir, openFile, openRemoveWorksModal],
  );


  const dirMenu = useCallback(
    (name: string, relPath: string): MenuItem[] => [
      {
        id: "enter",
        label: t("进入文件夹"),
        icon: <ChevronRight size={13} />,
        onSelect: () => setBrowsePath(relPath),
      },
      {
        id: "reveal",
        label: t("在资源管理器打开"),
        icon: <FolderOpen size={13} />,
        onSelect: () => void openDir(relPath),
      },
      {
        id: "path",
        label: t("复制完整路径"),
        icon: <Copy size={13} />,
        separatorBefore: true,
        onSelect: () => void copy(fullPath(relPath), t("完整路径")),
      },
      {
        id: "name",
        label: t("复制文件夹名"),
        icon: <Type size={13} />,
        onSelect: () => void copy(name, t("文件夹名")),
      },
    ],
    [copy, fullPath, openDir, setBrowsePath],
  );


  const browseFileMenu = useCallback(
    (name: string, relPath: string): MenuItem[] => [
      {
        id: "open",
        label: t("打开 PDF"),
        icon: <FileText size={13} />,
        onSelect: () => void openFile(relPath),
      },
      {
        id: "reveal",
        label: t("在资源管理器打开所在文件夹"),
        icon: <FolderOpen size={13} />,
        onSelect: () => void openDir(dirname(relPath)),
      },
      {
        id: "path",
        label: t("复制完整路径"),
        icon: <Copy size={13} />,
        separatorBefore: true,
        onSelect: () => void copy(fullPath(relPath), t("完整路径")),
      },
      {
        id: "name",
        label: t("复制文件名"),
        icon: <Type size={13} />,
        onSelect: () => void copy(name, t("文件名")),
      },
    ],
    [copy, fullPath, openDir, openFile],
  );

  return { batchMenu, manageItems, batchBar, copy, workMenu, dirMenu, browseFileMenu };
}
