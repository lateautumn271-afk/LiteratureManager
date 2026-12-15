/**
 * Wave 50B-1：「文献详情」模块节点（选中条目的元数据 / 文件 / 外部 ID）。
 */
import { Ellipsis, FolderOpen, Zap } from "lucide-react";
import { type MenuItem, useContextMenu } from "../../components/ContextMenu";
import type { LibraryWork, LibraryWorkFile, ZoteroMatch } from "../../types";
import { EXTERNAL_ID_LABELS, LANGUAGE_LABEL, type T } from "./constants";

type OpenMenu = ReturnType<typeof useContextMenu>["openMenu"];

export interface LibraryDetailDrawerProps {
  t: T;
  selected: LibraryWork | null;
  selectedExternalIds: Array<[string, string]>;
  zoteroMatches: Record<string, ZoteroMatch>;
  openFile: (relPath: string) => Promise<unknown>;
  openInZotero: (match: ZoteroMatch) => Promise<unknown>;
  openMenu: OpenMenu;
  workMenu: (work: LibraryWork, file?: LibraryWorkFile) => MenuItem[];
}

export default function LibraryDetailDrawer({
  t, selected, selectedExternalIds, zoteroMatches, openFile, openInZotero, openMenu,
  workMenu,
}: LibraryDetailDrawerProps) {
  return (
    <div className="card">
      <div className="card-head">
        <span className="card-title">{t("详情")}</span>
        <span className="spacer" />
        {selected?.files[0]?.exists ? (
          <button
            className="btn subtle"
            onClick={() => void openFile(selected.files[0].rel_path)}
          >
            <FolderOpen size={13} /> {t("打开 PDF")}
          </button>
        ) : null}
      </div>
      {selected ? (
        <>
          <dl className="detail">
            <dt>{t("标题")}</dt>
            <dd>{selected.title || "—"}</dd>
            <dt>{t("作者")}</dt>
            <dd>{selected.authors.length ? selected.authors.join(", ") : "—"}</dd>
            <dt>{t("年份")}</dt>
            <dd className="mono">{selected.year ?? "—"}</dd>
            <dt>{t("期刊")}</dt>
            <dd>{selected.journal || "—"}</dd>
            <dt>DOI</dt>
            <dd className="mono">{selected.doi ?? "—"}</dd>
            {selectedExternalIds.length ? (
              <>
                <dt>{t("标识")}</dt>
                <dd className="id-badges">
                  {selectedExternalIds.map(([key, value]) => (
                    <span key={key} className="badge id-badge" title={`${key} ${value}`}>
                      <span className="id-badge-key">
                        {t(EXTERNAL_ID_LABELS[key] ?? key)}
                      </span>
                      <span className="mono id-badge-value">{value}</span>
                    </span>
                  ))}
                </dd>
              </>
            ) : null}
            {zoteroMatches[String(selected.work_id)] ? (
              <>
                <dt>Zotero</dt>
                <dd>
                  <span className="mono">
                    {zoteroMatches[String(selected.work_id)].item_key}
                  </span>
                  <span className="spacer" />
                  <button
                    className="btn tiny"
                    onClick={() =>
                      void openInZotero(zoteroMatches[String(selected.work_id)])
                    }
                  >
                    <Zap size={12} /> {t("在 Zotero 中打开")}
                  </button>
                </dd>
              </>
            ) : null}
            <dt>{t("类型")}</dt>
            <dd>{selected.kind}</dd>
            {selected.language ? (
              <>
                <dt>{t("语言")}</dt>
                <dd>{t(LANGUAGE_LABEL[selected.language] ?? selected.language)}</dd>
              </>
            ) : null}
          </dl>
          {selected.abstract ? (
            <details className="abstract">
              <summary>{t("摘要")}</summary>
              <p>{selected.abstract}</p>
            </details>
          ) : null}
          <div className="files">
            {selected.files.map((file) => (
              <div
                key={file.file_id}
                className="file-row is-clickable"
                onContextMenu={(event) =>
                  openMenu(event, workMenu(selected, file), file.rel_path)
                }
                onDoubleClick={() => {
                  if (file.exists) void openFile(file.rel_path);
                }}
              >
                <span className={`dot ${file.exists ? "ok" : "err"}`} />
                <span className="mono ellip" title={file.rel_path}>
                  {file.rel_path}
                </span>
                <span className="spacer" />
                <span className="badge">{file.validation_status}</span>
                {file.is_primary ? <span className="badge accent">{t("主")}</span> : null}
                <button
                  className="icon-btn"
                  title={t("更多操作")}
                  onClick={(event) => openMenu(event, workMenu(selected, file), file.rel_path)}
                >
                  <Ellipsis size={14} />
                </button>
              </div>
            ))}
          </div>
        </>
      ) : (
        <p className="empty-note">{t("选择一行")}</p>
      )}
    </div>
  );
}
