/**
 * Wave 50B-1：Stage-3 待补齐清单的三个菜单回调（复制单行 DOI / 复制已选 DOI /
 * 行内右键菜单）。
 *
 * 它们只读 props、只调 props 传进来的回调，搬出来不会改变任何时序；入口壳因此
 * 不必再持有 `copyRowDoi` / `copySelectedDois` 这两个只被菜单用到的中间量。
 */
import { useCallback } from "react";
import { Copy, ListX } from "lucide-react";
import { copyText, type MenuItem } from "../../components/ContextMenu";
import { playSound } from "../../sound";
import { isRealDoi } from "../../lib/workKey";
import type { Stage3Item } from "../../types";
import type { T } from "./constants";

export interface Stage3MenusOptions {
  t: T;
  onNotice: (text: string) => void;
  visibleItems: Stage3Item[];
  dismissSelected: Set<number>;
  selectedVisible: number[];
  dismissRows: (body: {
    job_item_ids?: number[];
    dois?: string[];
    dismiss_all?: boolean;
  }) => Promise<unknown>;
}

export function useStage3Menus({
  t,
  onNotice,
  visibleItems,
  dismissSelected,
  selectedVisible,
  dismissRows,
}: Stage3MenusOptions) {
  const copyRowDoi = useCallback(
    async (doi: string | null | undefined) => {
      const value = String(doi ?? "").trim();
      if (!value) return;
      /* V4.4-W35B：`cnki:…` / `fp:…` 不是 DOI——复制出去只会让人拿去查不到东西。 */
      if (!isRealDoi(value)) {
        playSound("warn");
        onNotice(t("这一条没有 DOI（中文文献常用 CNKI / 万方标识）"));
        return;
      }
      const ok = await copyText(value);
      playSound(ok ? "tap" : "warn");
      onNotice(ok ? t("已复制 {n} 条 DOI", { n: 1 }) : t("复制失败：剪贴板不可用"));
    },
    [onNotice, t],
  );

  /**
   * V4.2-W32B：复制已勾选条目的 DOI。
   *
   * 口径与「移除已选」一致：作用在**当前筛选**里被勾选的行，按 `visibleItems` 的
   * 顺序收集（不按勾选先后——用户要的是一份稳定的清单，不是一份点击顺序记录），
   * 去重、丢空值、一行一个。
   */
  const copySelectedDois = useCallback(async () => {
    const seen = new Set<string>();
    visibleItems.forEach((item) => {
      if (typeof item.job_item_id !== "number" || !dismissSelected.has(item.job_item_id)) {
        return;
      }
      const doi = isRealDoi(item.doi) ? String(item.doi ?? "").trim() : "";
      if (doi) seen.add(doi);
    });
    const dois = Array.from(seen);
    if (!dois.length) {
      playSound("warn");
      onNotice(t("选中的文献都没有 DOI（中文文献常用 CSTR / CNKI 标识）"));
      return;
    }
    const ok = await copyText(dois.join("\n"));
    playSound(ok ? "tap" : "warn");
    onNotice(
      ok ? t("已复制 {n} 条 DOI", { n: dois.length }) : t("复制失败：剪贴板不可用"),
    );
  }, [dismissSelected, onNotice, t, visibleItems]);

  /**
   * 行内右键菜单。
   *
   * V4.2-W32B：结构与 `LibraryPage.tsx` 的多选右键完全统一——**批量动作 → 分隔线 →
   * 单行动作**。作用域不能含糊：勾了 ≥2 条时批量动作出现在顶部，单行动作一律跟在
   * `separatorBefore` 之后，于是"我点的是这一条还是那一批"永远看得出。
   * 右键未勾选行时不给「移除已选」——那会替用户把一个没点过的行算进批次。
   */
  const unresolvedMenu = useCallback(
    (id: number | undefined, doi?: string | null): MenuItem[] => {
      const batch: MenuItem[] = [];
      const rowChecked = typeof id === "number" && dismissSelected.has(id);
      if (selectedVisible.length >= 2) {
        batch.push({
          id: "copy-selected-dois",
          label: t("复制已选 DOI ({n})", { n: selectedVisible.length }),
          icon: <Copy size={13} />,
          onSelect: () => void copySelectedDois(),
        });
        if (rowChecked) {
          batch.push({
            id: "dismiss-selected",
            label: t("移除已选 ({n})", { n: selectedVisible.length }),
            icon: <ListX size={13} />,
            onSelect: () => void dismissRows({ job_item_ids: selectedVisible }),
          });
        }
      }
      const single: MenuItem[] = [
        {
          id: "copy-doi",
          label: t("复制 DOI"),
          icon: <Copy size={13} />,
          disabled: !String(doi ?? "").trim() || !isRealDoi(doi),
          separatorBefore: batch.length > 0,
          onSelect: () => void copyRowDoi(doi),
        },
      ];
      if (typeof id === "number") {
        single.push({
          id: "dismiss",
          label: t("从待补齐列表移除"),
          icon: <ListX size={13} />,
          onSelect: () => void dismissRows({ job_item_ids: [id] }),
        });
      }
      return [...batch, ...single];
    },
    [copyRowDoi, copySelectedDois, dismissRows, dismissSelected, selectedVisible, t],
  );

  return { unresolvedMenu };
}
