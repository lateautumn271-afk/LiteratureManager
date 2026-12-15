/**
 * Wave 50B-2：反向回流——Zotero 里「有条目、却没有本地 PDF」的文献。
 *
 * 两个端点：`GET /api/zotero/missing-pdfs` 只读扫描（分类可筛），
 * `POST /api/zotero/import-missing` 只把这批条目的元数据与一个 QUEUED
 * 任务写进目标库——PDF 由 Stage-2/3 去拿，绝不在 Zotero 里搬文件。
 *
 * 全部只读：扫描是服务端复制快照读完即删，Zotero 那边一个字节都不动；
 * 分类下拉与目标库都只是「范围」，不是权限。
 */
import { useCallback, useEffect, useState } from "react";
import { ApiError, api } from "../../api";
import type {
  LibraryEntry,
  ZoteroCollection,
  ZoteroImportMissingPayload,
  ZoteroMissingPayload,
} from "../../types";
import type { T } from "./constants";

export function useDiscoverZotero({
  t,
  librariesVersion = 0,
}: {
  t: T;
  librariesVersion?: number;
}) {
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

  /**
   * 拉一次目标库清单。
   *
   * 首次挂载、文献库增删改（`librariesVersion` 变化）以及打开目标库闸门时都要调：
   * 页面常驻挂载，只在 `[]` 里拉一次会让新登记的库永远不出现。
   * 原选择仍存在就保持不动；库被删掉时退回第一个，避免停在已不存在的库上。
   */
  const refreshLibraries = useCallback(async () => {
    try {
      const payload = await api.get<{ ok: boolean; libraries: LibraryEntry[] }>(
        "/api/libraries",
      );
      const list = payload.libraries ?? [];
      setLibraries(list);
      setTargetLibrary((current) => (
        list.some((library) => library.id === current) ? current : (list[0]?.id ?? "")
      ));
    } catch {
      /* 库列表读不到就留空，导入按钮自然禁用 */
    }
  }, []);

  useEffect(() => {
    let cancelled = false;
    void (async () => {
      try {
        const payload = await api.zoteroCollections();
        if (!cancelled) setZoteroCollectionList(payload.collections ?? []);
      } catch {
        // 没装 Zotero = 空下拉；这是正常状态，不该在页面上喊错。
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    void refreshLibraries();
  }, [librariesVersion, refreshLibraries]);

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

  return {
    zoteroMissing,
    zoteroCollectionList,
    zoteroCollection,
    setZoteroCollection,
    zoteroPicked,
    zoteroBusy,
    zoteroNotice,
    zoteroImported,
    libraries,
    targetLibrary,
    setTargetLibrary,
    refreshLibraries,
    scanZoteroMissing,
    toggleZoteroItem,
    zoteroItemCount,
    zoteroAllPicked,
    pickAllZotero,
    openInZotero,
    importZoteroMissing,
  };
}
