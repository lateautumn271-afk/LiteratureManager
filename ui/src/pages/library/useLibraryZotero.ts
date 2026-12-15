/**
 * Wave 50B-1：从 `LibraryPage.tsx` 抽出的 Zotero 只读联动。
 *
 * 这里只有 state + effect + 三个回调，行为与拆分前逐字一致：探测失败仍然只是
 * "没有联动"，绝不打断文献库本身。
 */
import { useCallback, useEffect, useState } from "react";
import { ApiError, api } from "../../api";
import { playSound } from "../../sound";
import type {
  LibraryWorksPayload,
  ZoteroExportPayload,
  ZoteroMatch,
  ZoteroStatusPayload,
} from "../../types";
import type { T } from "./constants";

export interface UseLibraryZoteroParams {
  libId: string;
  data: LibraryWorksPayload | null;
  t: T;
  onNotice: (text: string) => void;
  setError: (text: string) => void;
}

export function useLibraryZotero({
  libId, data, t, onNotice, setError,
}: UseLibraryZoteroParams) {
  /* V3.3 Wave 17：Zotero 只读联动。匹配表按库加载一次；导出的文件落在
     portable_root/reports/ 下，推送只走 Zotero 自己的本地 connector。 */
  const [zotero, setZotero] = useState<ZoteroStatusPayload | null>(null);
  const [zoteroMatches, setZoteroMatches] = useState<Record<string, ZoteroMatch>>({});
  const [zoteroPanel, setZoteroPanel] = useState(false);
  const [zoteroBusy, setZoteroBusy] = useState(false);
  const [zoteroNote, setZoteroNote] = useState("");
  const [zoteroFormat, setZoteroFormat] = useState<"bib" | "ris">("bib");
  const [zoteroIncremental, setZoteroIncremental] = useState(true);
  const [zoteroExported, setZoteroExported] = useState<ZoteroExportPayload | null>(null);

  /** Zotero 面板的作用域：非空时只导出/直推这些 work_id，空表示整库。 */
  const [zoteroScope, setZoteroScope] = useState<number[] | null>(null);

  /* V3.3 Wave 17 —— 只读：探测状态 + 当前库的批配表。没有 Zotero 就安静地跳过。 */
  useEffect(() => {
    let alive = true;
    if (!libId) {
      setZotero(null);
      setZoteroMatches({});
      return () => {
        alive = false;
      };
    }
    void (async () => {
      try {
        const status = await api.zoteroStatus();
        if (!alive) return;
        setZotero(status);
        if (!status.sqlite_exists && !status.running) {
          setZoteroMatches({});
          return;
        }
        const payload = await api.zoteroMatches(libId);
        if (alive) setZoteroMatches(payload.matches ?? {});
      } catch {
        // 探测失败只是"没有联动"，绝不该打断文献库本身。
        if (alive) setZoteroMatches({});
      }
    })();
    return () => {
      alive = false;
    };
  }, [libId]);

  const openInZotero = useCallback(
    async (match: ZoteroMatch) => {
      try {
        await api.zoteroOpen(match.select_uri);
      } catch (caught) {
        setError(caught instanceof Error ? caught.message : t("打开失败"));
      }
    },
    [t],
  );

  const exportToZotero = useCallback(async () => {
    if (!libId) return;
    setZoteroBusy(true);
    setZoteroNote("");
    try {
      const payload = await api.zoteroExport({
        library_id: libId,
        // 有作用域就只导这些；没有就是整库（旧行为一字未改）。
        ...(zoteroScope?.length ? { work_ids: zoteroScope } : {}),
        format: zoteroFormat,
        incremental_only: zoteroIncremental,
      });
      setZoteroExported(payload);
      playSound("success");
      onNotice(
        t("已导出 {n} 篇，跳过 Zotero 已有的 {m} 篇", {
          n: payload.exported,
          m: payload.skipped_existing,
        }),
      );
    } catch (caught) {
      playSound("warn");
      setZoteroNote(
        caught instanceof ApiError ? `${caught.code} ${caught.message}` : t("操作失败"),
      );
    } finally {
      setZoteroBusy(false);
    }
  }, [libId, onNotice, t, zoteroFormat, zoteroIncremental, zoteroScope]);

  const pushToZotero = useCallback(async () => {
    if (!libId) return;
    // 作用域优先：从「批量导入到 Zotero」进来时只推选中的那几篇；否则沿用
    // "当前筛选结果的前 50 篇"这条既有规则。
    const ids = zoteroScope?.length
      ? zoteroScope.slice(0, 50)
      : (data?.items ?? []).slice(0, 50).map((item) => item.work_id);
    if (!ids.length) return;
    setZoteroBusy(true);
    setZoteroNote("");
    try {
      const payload = await api.zoteroPush({ library_id: libId, work_ids: ids });
      playSound("success");
      onNotice(t("已推送 {n} 篇到 Zotero", { n: payload.pushed }));
    } catch (caught) {
      playSound("warn");
      setZoteroNote(
        caught instanceof ApiError ? `${caught.code} ${caught.message}` : t("操作失败"),
      );
    } finally {
      setZoteroBusy(false);
    }
  }, [data?.items, libId, onNotice, t, zoteroScope]);

  return {
    zotero, zoteroMatches, zoteroPanel, setZoteroPanel, zoteroBusy,
    zoteroNote, setZoteroNote, zoteroFormat, setZoteroFormat,
    zoteroIncremental, setZoteroIncremental, zoteroExported,
    zoteroScope, setZoteroScope,
    openInZotero, exportToZotero, pushToZotero,
  };
}
