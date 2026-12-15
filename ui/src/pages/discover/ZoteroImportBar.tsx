/**
 * Wave 50B-2：Zotero 缺 PDF 回流条（只读扫描）。
 *
 * 「只读扫描 · 不写 zotero.sqlite、不改 prefs.js」是**承诺**，不是装饰文案：
 * 扫描由服务端复制快照读完即删，导入只写目标库的元数据与一个 QUEUED 任务。
 */
import CollapsibleBar from "../../components/CollapsibleBar";
import EmptyState from "../../components/EmptyState";
import {
  CircleHelp,
  Download,
  ExternalLink,
  FolderOpen,
  Play,
  SearchCheck,
} from "lucide-react";
import type {
  LibraryEntry,
  ZoteroCollection,
  ZoteroImportMissingPayload,
  ZoteroMissingItem,
  ZoteroMissingPayload,
} from "../../types";
import type { T } from "./constants";

export interface ZoteroImportBarProps {
  t: T;
  onOpenHelp: (anchor: string) => void;
  onOpenQueue: () => void;
  zoteroMissing: ZoteroMissingPayload | null;
  zoteroCollectionList: ZoteroCollection[];
  zoteroCollection: string;
  setZoteroCollection: (value: string) => void;
  zoteroPicked: Set<string>;
  zoteroBusy: boolean;
  zoteroNotice: string;
  zoteroImported: ZoteroImportMissingPayload | null;
  libraries: LibraryEntry[];
  targetLibrary: string;
  setTargetLibrary: (value: string) => void;
  scanZoteroMissing: () => Promise<void>;
  toggleZoteroItem: (key: string) => void;
  zoteroAllPicked: boolean;
  pickAllZotero: () => void;
  openInZotero: (selectUri: string) => Promise<void>;
  importZoteroMissing: () => Promise<void>;
}

export default function ZoteroImportBar({
  t,
  onOpenHelp,
  onOpenQueue,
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
  scanZoteroMissing,
  toggleZoteroItem,
  zoteroAllPicked,
  pickAllZotero,
  openInZotero,
  importZoteroMissing,
}: ZoteroImportBarProps) {
  return (
    <CollapsibleBar
      title={t("从 Zotero 扫描缺 PDF")}
      summary={
        zoteroMissing
          ? t("缺 PDF {n} · 无附件 {m} · 断链 {k}", {
              n: zoteroMissing.total,
              m: zoteroMissing.no_pdf_count,
              k: zoteroMissing.broken_link_count,
            })
          : t("只读扫描 · 不写 zotero.sqlite、不改 prefs.js")
      }
      badge={zoteroPicked.size ? t("已选 {n} 条", { n: zoteroPicked.size }) : undefined}
      actions={(
        <button
          className="icon-btn mini help-dot"
          title={t("查看 Zotero 联动说明")}
          onClick={() => onOpenHelp("zotero-setup")}
        >
          <CircleHelp size={12} />
        </button>
      )}
    >
      <div className="card">
        <div className="card-head">
          <span className="card-title">{t("扫描范围")}</span>
          <span className="spacer" />
          <span className="hint-inline">
            {t("只读：不写 zotero.sqlite、不改 prefs.js")}
          </span>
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
                    <td className="ellip c-title" title={item.title}>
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
          <EmptyState
            compact
            icon={<FolderOpen size={15} />}
            title={
              zoteroMissing
                ? t("没有缺 PDF 的条目：这个范围里每条都有本地 PDF。")
                : t("还没扫描。先选分类，再点「扫描 Zotero 缺 PDF」。")
            }
          />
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
    </CollapsibleBar>
  );
}
