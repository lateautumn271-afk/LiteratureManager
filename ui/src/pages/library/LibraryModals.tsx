/**
 * Wave 50B-1：三个 portal 弹窗（执行计划审批 / 取消登记文献库 / 从库移除记录）
 * 与跨库迁移弹窗。
 *
 * 全部走 `createPortal`：`.content` 是查询容器，同时也是 fixed 子元素的包含块，
 * 渲染在它里面的弹窗会跟着页面滚走。
 */
import type { Dispatch, SetStateAction } from "react";
import { createPortal } from "react-dom";
import { Trash2, Unlink } from "lucide-react";
import MigrateLibraryModal from "../../components/MigrateLibraryModal";
import { PlanInspector } from "../../components/PlanInspector";
import type {
  LibraryEntry,
  LibraryWork,
  LibraryWorksPayload,
  PlanPayload,
  TaskSnapshot,
} from "../../types";
import type { T } from "./constants";

export interface LibraryModalsProps {
  t: T;
  onChanged: () => void;
  onNotice: (text: string) => void;
  libId: string;
  libraries: LibraryEntry[];
  busy: boolean;
  plan: PlanPayload | null;
  planStep: string;
  applyOpen: boolean;
  setApplyOpen: Dispatch<SetStateAction<boolean>>;
  applyTask: TaskSnapshot | null;
  abortTask: (taskId: string | undefined) => Promise<unknown>;
  aborting: boolean;
  confirmed: boolean;
  setConfirmed: Dispatch<SetStateAction<boolean>>;
  applyPlan: () => Promise<unknown>;
  applyError: string;
  migrateKeys: string[];
  migrateOpen: boolean;
  setMigrateOpen: Dispatch<SetStateAction<boolean>>;
  loadLibraries: (select?: string) => Promise<unknown>;
  loadWorks: () => Promise<unknown>;
  clearSelection: () => void;
  removeOpen: boolean;
  setRemoveOpen: Dispatch<SetStateAction<boolean>>;
  removeError: string;
  removing: boolean;
  removeTarget: {
    entry: LibraryEntry | null;
    counts: LibraryWorksPayload["counts"] | null;
  } | null;
  removeLibraryNow: () => Promise<unknown>;
  removeTargets: LibraryWork[] | null;
  setRemoveTargets: Dispatch<SetStateAction<LibraryWork[] | null>>;
  removingWorks: boolean;
  removeWorksNow: () => Promise<unknown>;
  rootPath: string;
  openDir: (relPath?: string) => Promise<unknown>;
  openFile: (relPath: string) => Promise<unknown>;
}

export default function LibraryModals({
  t, onChanged, onNotice, libId, libraries, busy, plan, planStep, applyOpen, setApplyOpen,
  applyTask, abortTask, aborting, confirmed, setConfirmed, applyPlan, applyError,
  migrateKeys, migrateOpen, setMigrateOpen, loadLibraries, loadWorks, clearSelection,
  removeOpen, setRemoveOpen, removeError, removing, removeTarget, removeLibraryNow,
  removeTargets, setRemoveTargets, removingWorks, removeWorksNow, rootPath, openDir,
  openFile,
}: LibraryModalsProps) {
  return (
    <>
    {/* The overlay lives in a portal: .content is a query container, which also
        makes it the containing block for fixed children — a modal rendered
        inside it would scroll away with the page. */}
    {applyOpen && plan
      ? createPortal(
          <PlanInspector
            plan={plan}
            busy={busy}
            planStep={planStep}
            confirmed={confirmed}
            onConfirmedChange={setConfirmed}
            onCancel={() => setApplyOpen(false)}
            onSubmit={() => void applyPlan()}
            onNotice={onNotice}
            error={applyError}
            task={applyTask}
            aborting={aborting}
            onAbort={() => void abortTask(applyTask?.task_id)}
            onOpenFile={openFile}
            onOpenDir={openDir}
          />,
          document.body,
        )
      : null}

    {/* V3.4-W20：取消登记的二次确认。与审批面板同理走 portal——`.content` 是
        查询容器，也是 fixed 子元素的包含块，留在这里会跟着页面滚走。 */}
    {removeOpen && libId
      ? createPortal(
          <div
            className="modal-back"
            role="presentation"
            onClick={() => {
              if (!removing) setRemoveOpen(false);
            }}
          >
            <div
              className="modal"
              role="dialog"
              aria-modal="true"
              aria-label={t("取消登记文献库")}
              onClick={(event) => event.stopPropagation()}
            >
              <div className="modal-head">
                <div className="modal-title-row">
                  <span className="card-title">{t("取消登记文献库")}</span>
                  <span className="badge warn">{t("不删文件")}</span>
                </div>
                <div className="modal-summary">
                  <span className="summary-item summary-grow">
                    <span className="summary-key">{t("库名")}</span>
                    <span className="summary-val ellip">
                      {removeTarget?.entry?.name ?? libId}
                    </span>
                  </span>
                  <span className="summary-item">
                    <span className="summary-key">{t("已索引文件")}</span>
                    <span className="summary-val mono">
                      {removeTarget?.counts?.files ?? "—"}
                    </span>
                  </span>
                  <span className="summary-item">
                    <span className="summary-key">{t("文献")}</span>
                    <span className="summary-val mono">
                      {removeTarget?.counts?.works ?? "—"}
                    </span>
                  </span>
                </div>
                <p
                  className="hint-inline mono ellip"
                  title={removeTarget?.entry?.root_path ?? rootPath}
                >
                  {removeTarget?.entry?.root_path ?? rootPath}
                </p>
              </div>
              <div className="modal-body">
                <div className="danger-note">
                  <strong>{t("仅取消库登记与索引记录")}</strong>
                  <span>
                    {t("硬盘上的 PDF 与文件夹一个都不会被删除，也不会被移动或改名。")}
                  </span>
                </div>
                <p className="field-hint">
                  {removeTarget?.counts?.files === 0
                    ? t("这个库还没有索引文件：取消登记会直接移除登记，不产生数据库备份。")
                    : t("取消登记前会自动创建一份数据库在线备份；落在子库目录下的文件会改归子库。")}
                </p>
                {removeError ? <p className="hint-inline err">{removeError}</p> : null}
              </div>
              <div className="modal-foot">
                <span className="hint-inline">
                  {t("确认后这个库会从列表消失，但文件仍在原处，可随时重新登记。")}
                </span>
                <span className="spacer" />
                <button
                  className="btn subtle"
                  disabled={removing}
                  onClick={() => setRemoveOpen(false)}
                >
                  {t("取消")}
                </button>
                <button
                  className="btn danger"
                  disabled={removing}
                  onClick={() => void removeLibraryNow()}
                >
                  <Trash2 size={13} />{" "}
                  {removing ? t("处理中…") : t("确认取消登记")}
                </button>
              </div>
            </div>
          </div>,
          document.body,
        )
      : null}

    {/* V4.3.2-W47B：从库移除记录的二次确认。
        复用 `.modal-back` / `.modal` / `.danger-note`——零新样式，不碰
        `library.css` / `fluent.css`。措辞里**不许出现"删除"**：这个动作只摘
        数据库索引，磁盘上的 PDF 一个字节都不动（AGENTS.md §1.3）。 */}
    {removeTargets?.length
      ? createPortal(
          <div
            className="modal-back"
            role="presentation"
            onClick={() => {
              if (!removingWorks) setRemoveTargets(null);
            }}
          >
            <div
              className="modal"
              role="dialog"
              aria-modal="true"
              aria-label={t("从当前文献库移除记录")}
              onClick={(event) => event.stopPropagation()}
            >
              <div className="modal-head">
                <div className="modal-title-row">
                  <span className="card-title">{t("从当前文献库移除记录")}</span>
                  <span className="badge warn">{t("不删文件")}</span>
                </div>
                <div className="modal-summary">
                  <span className="summary-item summary-grow">
                    <span className="summary-key">{t("文献")}</span>
                    <span className="summary-val mono">{removeTargets.length}</span>
                  </span>
                  <span className="summary-item">
                    <span className="summary-key">{t("缺文件")}</span>
                    <span className="summary-val mono">
                      {removeTargets.filter((work) =>
                        work.files.length > 0 && work.files.every((file) => !file.exists),
                      ).length}
                    </span>
                  </span>
                </div>
              </div>
              <div className="modal-body">
                <div className="danger-note">
                  <strong>{t("仅从当前文献库移除数据库索引记录，绝不删除磁盘上的任何 PDF 文件；仍在磁盘上的文件下次扫描时可重新入库。")}</strong>
                </div>
                <p className="field-hint">
                  {t("将移除 {n} 篇文献记录", { n: removeTargets.length })}
                </p>
                {removeTargets.some((work) =>
                  work.files.length > 0 && work.files.every((file) => !file.exists),
                ) ? (
                  <p className="hint-inline err">
                    {t("其中 {m} 篇当前磁盘文件缺失（0/1）", {
                      m: removeTargets.filter((work) =>
                        work.files.length > 0 && work.files.every((file) => !file.exists),
                      ).length,
                    })}
                  </p>
                ) : null}
              </div>
              <div className="modal-foot">
                <span className="hint-inline">
                  {t("移除后这些文献不再出现在当前库里，磁盘文件仍在原处。")}
                </span>
                <span className="spacer" />
                <button
                  className="btn subtle"
                  disabled={removingWorks}
                  onClick={() => setRemoveTargets(null)}
                >
                  {t("取消")}
                </button>
                <button
                  className="btn"
                  disabled={removingWorks}
                  onClick={() => void removeWorksNow()}
                >
                  <Unlink size={13} />{" "}
                  {removingWorks ? t("处理中…") : t("确认仅移除索引")}
                </button>
              </div>
            </div>
          </div>,
          document.body,
        )
      : null}

    {/* V4.3.1-W43B：跨库迁移弹窗（先 plan 再 execute，approved 必须显式 true）。 */}
    {migrateOpen ? (
      <MigrateLibraryModal
        libraries={libraries}
        workKeys={migrateKeys}
        currentLibraryId={libId}
        onClose={() => setMigrateOpen(false)}
        onNotice={onNotice}
        onDone={() => {
          setMigrateOpen(false);
          clearSelection();
          void loadLibraries();
          void loadWorks();
          onChanged();
        }}
      />
    ) : null}
    </>
  );
}
