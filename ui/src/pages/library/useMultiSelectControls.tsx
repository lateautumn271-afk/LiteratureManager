/**
 * Wave 50B-1：「多选 / 全选本页」控件。
 *
 * Wave 33B 把它们搬进两张列表卡的 `.card-head`——作用域是**这一张表**，不是整页。
 * 两个视图共用同一份 JSX，语义完全一致，所以做成一个 hook，由两张卡各自调用一次。
 */
import type { Dispatch, SetStateAction } from "react";
import { playSound } from "../../sound";
import type { LibraryBrowsePayload } from "../../types";
import type { T } from "./constants";

export interface MultiSelectControlsOptions {
  t: T;
  mode: "works" | "browse";
  multiSelect: boolean;
  setMultiSelect: Dispatch<SetStateAction<boolean>>;
  exitMultiSelect: () => void;
  pageWorkIds: number[];
  browse: LibraryBrowsePayload | null;
  togglePageWorks: () => void;
  togglePageFiles: () => void;
  allPageSelected: boolean;
  allFilesSelected: boolean;
}

export function useMultiSelectControls({
  t,
  mode,
  multiSelect,
  setMultiSelect,
  exitMultiSelect,
  pageWorkIds,
  browse,
  togglePageWorks,
  togglePageFiles,
  allPageSelected,
  allFilesSelected,
}: MultiSelectControlsOptions) {
  const multiSelectControls = (
    <>
      <button
        className={`cmd-trigger${multiSelect ? " is-open" : ""}`}
        title={
          multiSelect
            ? t("退出多选并清空已选")
            : t("多选：显示勾选框，可批量复制路径 / 送去解析 / 导入 Zotero")
        }
        onClick={() => {
          if (multiSelect) exitMultiSelect();
          else {
            playSound("toggle");
            setMultiSelect(true);
          }
        }}
      >
        {multiSelect ? t("退出多选") : t("多选")}
      </button>
      {multiSelect ? (
        <button
          className="cmd-trigger"
          disabled={mode === "works" ? !pageWorkIds.length : !(browse?.files ?? []).length}
          title={t("只勾选当前这一页可见的行")}
          onClick={() => (mode === "works" ? togglePageWorks() : togglePageFiles())}
        >
          {mode === "works"
            ? allPageSelected
              ? t("取消全选本页")
              : t("全选本页")
            : allFilesSelected
              ? t("取消全选本页")
              : t("全选本页")}
        </button>
      ) : null}
    </>
  );

  return multiSelectControls;
}
