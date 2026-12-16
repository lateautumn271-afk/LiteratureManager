/**
 * Wave 50B-1：Stage-3 模块节点。
 *
 * 含：校园网补齐主操作栏、知网 CDP 批量下载运行态控制面板（含逐条诊断）、
 * 「更多工具」弹层、出版商筛选条、归档失败明细表、待补齐清单（多选 + 右键菜单）。
 *
 * 纯展示：state 与回调一律由入口壳传入。
 */
import { type Dispatch, type ReactNode, type SetStateAction } from "react";
import {
  Chrome,
  ClipboardCopy,
  Download,
  FileDown,
  Hammer,
  ListX,
  Pin,
  RefreshCw,
  ShieldAlert,
  ShieldCheck,
  Wrench,
} from "lucide-react";
import { type MenuItem, useContextMenu } from "../../components/ContextMenu";
import EmptyState from "../../components/EmptyState";
import PopoverMenu from "../../components/PopoverMenu";
import useMultiSelect from "../../hooks/useMultiSelect";
import { playSound } from "../../sound";
import type {
  CnkiRunState,
  CnkiStage3ItemResult,
  CnkiStage3Status,
  PublisherGroup,
  Stage3Attention,
  Stage3ExportPayload,
  Stage3ImportPayload,
  Stage3Item,
  Stage3Payload,
} from "../../types";
import { failureRows, type T } from "./constants";
import { IdentifierCell } from "./IdentifierCell";
import Stage3CnkiPanel from "./Stage3CnkiPanel";

type OpenMenu = ReturnType<typeof useContextMenu>["openMenu"];
type Stage3Select = ReturnType<typeof useMultiSelect>;

export interface Stage3PanelProps {
  t: T;
  stage3: Stage3Payload | null;
  exported: Stage3ExportPayload | null;
  imported: Stage3ImportPayload | null;
  attention: Stage3Attention | null;
  cnki: CnkiStage3Status | null;
  busy: string;
  stage3Bar: ReactNode;
  cnkiCandidates: Stage3Item[];
  cnkiState: CnkiRunState;
  cnkiTotal: number;
  cnkiDone: number;
  cnkiPercent: number;
  cnkiStepText: string;
  cnkiBusy: boolean;
  cnkiError?: string;
  cnkiCanPause: boolean;
  cnkiCanResume: boolean;
  cnkiCanStop: boolean;
  cnkiItems: CnkiStage3ItemResult[];
  cnkiFailedItems: CnkiStage3ItemResult[];
  cnkiDiagOpen: boolean;
  setCnkiDiagOpen: Dispatch<SetStateAction<boolean>>;
  stagingPdfCount: number;
  cnkiCount: number;
  cnkiRunning: boolean;
  allowSinglePage: boolean;
  setAllowSinglePage: Dispatch<SetStateAction<boolean>>;
  confirmClear: boolean;
  setConfirmClear: Dispatch<SetStateAction<boolean>>;
  dismissBusy: boolean;
  publisherFilter: string;
  setPublisherFilter: Dispatch<SetStateAction<string>>;
  publisherGroups: PublisherGroup[];
  inlinePublishers: PublisherGroup[];
  overflowPublishers: PublisherGroup[];
  overflowActive: boolean;
  stage3Items: Stage3Item[];
  visibleItems: Stage3Item[];
  selectableIds: number[];
  dismissSelected: Set<number>;
  selectedVisible: number[];
  allVisibleSelected: boolean;
  stage3Select: Stage3Select;
  toggleDismissOne: (id: number, event?: { shiftKey: boolean }) => void;
  toggleDismissAll: () => void;
  dismissRows: (body: {
    job_item_ids?: number[];
    dois?: string[];
    dismiss_all?: boolean;
  }) => Promise<unknown>;
  openMenu: OpenMenu;
  unresolvedMenu: (id: number | undefined, doi?: string | null) => MenuItem[];
  copyPrompt: () => Promise<unknown>;
  focusChrome: () => Promise<unknown>;
  resumePass2: (publishers?: string) => Promise<unknown>;
  clearAttention: () => Promise<unknown>;
  launchChrome: () => Promise<unknown>;
  exportManifest: () => Promise<unknown>;
  oneClick: () => Promise<unknown>;
  runImport: (override?: string) => Promise<unknown>;
  startStage3Cnki: (jobItemIds?: number[]) => Promise<unknown>;
  pauseStage3Cnki: () => Promise<unknown>;
  resumeStage3Cnki: () => Promise<unknown>;
  stopStage3Cnki: () => Promise<unknown>;
}

export default function Stage3Panel({
  t,
  stage3,
  exported,
  imported,
  attention,
  cnki,
  busy,
  stage3Bar,
  cnkiCandidates,
  cnkiState,
  cnkiTotal,
  cnkiDone,
  cnkiPercent,
  cnkiStepText,
  cnkiBusy,
  cnkiError,
  cnkiCanPause,
  cnkiCanResume,
  cnkiCanStop,
  cnkiItems,
  cnkiFailedItems,
  cnkiDiagOpen,
  setCnkiDiagOpen,
  stagingPdfCount,
  cnkiCount,
  cnkiRunning,
  allowSinglePage,
  setAllowSinglePage,
  confirmClear,
  setConfirmClear,
  dismissBusy,
  publisherFilter,
  setPublisherFilter,
  publisherGroups,
  inlinePublishers,
  overflowPublishers,
  overflowActive,
  stage3Items,
  visibleItems,
  selectableIds,
  dismissSelected,
  selectedVisible,
  allVisibleSelected,
  stage3Select,
  toggleDismissOne,
  toggleDismissAll,
  dismissRows,
  openMenu,
  unresolvedMenu,
  copyPrompt,
  focusChrome,
  resumePass2,
  clearAttention,
  launchChrome,
  exportManifest,
  oneClick,
  runImport,
  startStage3Cnki,
  pauseStage3Cnki,
  resumeStage3Cnki,
  stopStage3Cnki,
}: Stage3PanelProps) {
  return (
    <div className="card">
      <div className="card-head">
        <span className="card-title">{t("Stage-3 浏览器补齐（校园网 / 知网）")}</span>
        <span className="stat-inline is-dotted is-warn">
          <span className="dot warn" aria-hidden />
          <b>{stage3?.unresolved_count ?? 0}</b> {t("未完成")}
        </span>
        {stage3?.skipped_rows ? (
          <span
            className="stat-inline"
            title={t("这些条目已按你的要求放弃：只标记作业条目，未删除任何文献或硬盘文件")}
          >
            <b>{stage3.skipped_rows}</b> {t("已放弃")}
          </span>
        ) : null}
        <span className="stat-inline">
          <b>{stage3?.staging_pdf_count ?? 0}</b> {t("暂存")}
        </span>
        <span className="stat-inline is-dotted" title={stage3?.chrome_running ? t("Chrome 已就绪") : t("Chrome 还没启动")}>
          <span className={`dot ${stage3?.chrome_running ? "ok" : "warn"}`} aria-hidden />
          Chrome :{stage3?.chrome_port ?? 9333}
        </span>
        <span className="spacer" />
        {exported?.prompt ? (
          <button className="icon-btn" title={t("复制提示词")} onClick={() => void copyPrompt()}>
            <ClipboardCopy size={14} />
          </button>
        ) : null}
      </div>

      {attention?.active ? (
        <div className="attention-bar" role="status">
          <ShieldAlert size={14} className="attention-icon" />
          <span className="attention-text">
            <b>{attention.publisher}</b>
            <span className="attention-meta">
              {t("{n} 篇 · {reason}", { n: attention.count, reason: attention.reason })}
            </span>
            {attention.message ? (
              <span className="attention-msg ellip" title={attention.message}>
                {attention.message}
              </span>
            ) : null}
          </span>
          <span className="spacer" />
          <button className="btn" onClick={() => void focusChrome()}>
            <Pin size={12} /> {t("置顶 Chrome")}
          </button>
          <button
            className="btn primary"
            disabled={busy === "resume"}
            title={t("我已在该 Chrome 里人工完成验证码/登录，让模型接着补齐剩下的条目")}
            onClick={() => void resumePass2()}
          >
            <ShieldCheck size={12} /> {t("已验证，继续补齐")}
          </button>
          <button className="btn" onClick={() => void clearAttention()}>
            {t("已处理")}
          </button>
        </div>
      ) : null}

      {/* Stage-3 的主工作区：三个动作留在明面（补一轮 / 批量归档 / 移除已选），
          其余六个低频开关收进「更多工具 ▾」。原来这一行有 9 个按钮 + 一个
          复选框，窄屏下换三行——而真正每天点的只有中间那两个。

          V4.1-W29：**一个区块只能有一个主按钮**。原来「一键校园网补齐」和
          「批量校验归档」都是 `.btn.primary`，并排两个填充色块等于告诉用户
          "这两个一样重要"，于是两个都不重要。谁是主 CTA 由暂存区决定：已经
          有 PDF 落进 staging 时，下一步显然是归档；还没有时，下一步是去补齐。 */}
      {/* V4.4-W37B：知网确定性批量下 PDF（CDP）。只有存在知网候选或任务在跑时
          才出现；与「一键校园网补齐」互补——一条走确定性通道，一条走侧栏 Agent。
          这里**不**用 `.btn.primary`：Single-Primary-CTA 规定这一块同一时刻只能有
          一个实心主按钮，归属仍由 staging 里的 PDF 数决定。

          V4.3.1-W43B：按钮本身已经提升到下面的主操作栏（带角标、永远可见），
          这里只留**运行态控制面板**——进度、当前步骤、暂停/继续/停止与逐条诊断。 */}
      {cnkiCandidates.length > 0 || cnkiState !== "IDLE" ? (
        <Stage3CnkiPanel
          t={t}
          cnki={cnki}
          cnkiState={cnkiState}
          cnkiTotal={cnkiTotal}
          cnkiDone={cnkiDone}
          cnkiPercent={cnkiPercent}
          cnkiStepText={cnkiStepText}
          cnkiBusy={cnkiBusy}
          cnkiError={cnkiError}
          cnkiCanPause={cnkiCanPause}
          cnkiCanResume={cnkiCanResume}
          cnkiCanStop={cnkiCanStop}
          cnkiItems={cnkiItems}
          cnkiFailedItems={cnkiFailedItems}
          cnkiDiagOpen={cnkiDiagOpen}
          setCnkiDiagOpen={setCnkiDiagOpen}
          focusChrome={focusChrome}
          pauseStage3Cnki={pauseStage3Cnki}
          resumeStage3Cnki={resumeStage3Cnki}
          stopStage3Cnki={stopStage3Cnki}
        />
      ) : null}

      <div className="cmd-bar stage3-actions">
        <button
          className={`btn${stagingPdfCount === 0 ? " primary" : ""}`}
          disabled={busy === "oneclick"}
          title={t("启动 Chrome、导出未完成清单并送入侧栏 Agent，一次做完三步")}
          onClick={() => void oneClick()}
        >
          <Download size={13} /> {t("一键校园网补齐")}
        </button>
        <button
          className={`btn${stagingPdfCount > 0 ? " primary" : ""}`}
          disabled={busy === "import"}
          onClick={() => void runImport()}
        >
          <Hammer size={13} /> {t("批量校验归档")}
        </button>
        {/* V4.3.1-W43B（Q6）：知网入口**提升**到主操作栏，紧邻另外两个动作。
            有候选时带角标并高亮；没有候选也留在明面上（置灰 + 提示），用户不必
            再去猜"知网那条链藏在哪"。仍不用写死的 `.btn.primary`：这一块的实心
            主按钮归属由 staging 里的 PDF 数决定。 */}
        <button
          className={`btn${cnkiCount > 0 ? " is-cnki-ready" : ""}`}
          disabled={cnkiBusy || cnkiCount === 0 || cnkiRunning}
          title={
            cnkiCount > 0
              ? t("单标签页串行、随机间隔地逐条下载并归档；遇到登录/验证码会停下来等你")
              : t("待补齐清单里没有知网候选；等知网条目进了待补齐清单，这个按钮就会亮起来")
          }
          onClick={() => {
            const picked = cnkiCandidates
              .map((item) => item.job_item_id)
              .filter((id): id is number => typeof id === "number" && dismissSelected.has(id));
            void startStage3Cnki(picked.length ? picked : undefined);
          }}
        >
          <Download size={13} /> {t("知网批量下 PDF（CDP）")}
          {cnkiCount > 0 ? <span className="chip-n">{cnkiCount}</span> : null}
        </button>
        {selectedVisible.length > 0 ? (
          <button
            className="btn subtle"
            disabled={dismissBusy}
            title={t("把勾选的条目从待补齐清单移除（不删除文献、不删除文件）")}
            onClick={() => void dismissRows({ job_item_ids: selectedVisible })}
          >
            <ListX size={13} /> {t("移除已选 ({n})", { n: selectedVisible.length })}
          </button>
        ) : null}
        <span className="spacer" />
        {/* V3.6-W25：放弃是"收尾"，不是"删除"。整批放弃影响面大，所以它留在
            弹层里，并且仍然要两步确认（确认态就长在面板里，不弹 window.confirm）。 */}
        <PopoverMenu
          label={t("更多工具")}
          className="cmd-trigger"
          trigger={<><Wrench size={13} /> {t("更多工具")}</>}
          align="end"
          width={268}
        >
          <button
            className="popover-item"
            disabled={busy === "chrome"}
            onClick={() => {
              playSound("tap");
              void launchChrome();
            }}
          >
            <span className="popover-icon"><Chrome size={13} /></span>
            <span className="popover-label">{t("启动 Chrome")}</span>
          </button>
          <button
            className="popover-item"
            disabled={busy === "focus" || !stage3?.chrome_running}
            title={
              stage3?.chrome_running
                ? t("把 Campus Chrome 窗口拉到最前")
                : t("Chrome 还没启动")
            }
            onClick={() => {
              playSound("tap");
              void focusChrome();
            }}
          >
            <span className="popover-icon"><Pin size={13} /></span>
            <span className="popover-label">{t("置顶 Chrome")}</span>
          </button>
          <button
            className="popover-item"
            disabled={busy === "export"}
            onClick={() => {
              playSound("tap");
              void exportManifest();
            }}
          >
            <span className="popover-icon"><FileDown size={13} /></span>
            <span className="popover-label">{t("导出清单")}</span>
          </button>
          {(stage3?.unresolved_count ?? 0) > 0 && stage3?.chrome_running ? (
            <button
              className="popover-item"
              disabled={busy === "resume"}
              title={t("按清单再补一轮：已落盘的跳过，只重试仍需人工的出版商")}
              onClick={() => {
                playSound("tap");
                void resumePass2();
              }}
            >
              <span className="popover-icon"><RefreshCw size={13} /></span>
              <span className="popover-label">{t("继续补齐")}</span>
            </button>
          ) : null}
          <div className="popover-sep" />
          <label className="popover-row" title={t("允许单页 PDF 归档")}>
            <input
              type="checkbox"
              checked={allowSinglePage}
              onChange={(event) => {
                playSound("toggle");
                setAllowSinglePage(event.target.checked);
              }}
            />
            <span className="popover-row-label">{t("允许单页")}</span>
          </label>
          {stage3Items.length ? (
            <>
              <div className="popover-sep" />
              {confirmClear ? (
                <>
                  <p className="popover-note">
                    {t("确认放弃全部 {n} 条未完成？", { n: stage3Items.length })}
                  </p>
                  <button
                    className="popover-item is-danger"
                    disabled={dismissBusy}
                    onClick={() => {
                      playSound("warn");
                      void dismissRows({ dismiss_all: true });
                    }}
                  >
                    <span className="popover-icon"><ListX size={13} /></span>
                    <span className="popover-label">
                      {dismissBusy ? t("处理中…") : t("确认清空")}
                    </span>
                  </button>
                  <button
                    className="popover-item"
                    onClick={() => {
                      playSound("tap");
                      setConfirmClear(false);
                    }}
                  >
                    <span className="popover-label">{t("取消")}</span>
                  </button>
                </>
              ) : (
                <button
                  className="popover-item"
                  disabled={dismissBusy}
                  title={t("把本作业所有未完成条目一次性标记为放弃（不删除文献与文件）")}
                  onClick={() => {
                    playSound("tap");
                    setConfirmClear(true);
                  }}
                >
                  <span className="popover-icon"><ListX size={13} /></span>
                  <span className="popover-label">{t("清空未完成")}</span>
                </button>
              )}
            </>
          ) : null}
        </PopoverMenu>
      </div>
      {stage3Bar}

      {imported ? (
        <div className="chips">
          <span className="badge ok">{imported.imported} {t("归档")}</span>
          {Object.entries(imported.counts).map(([status, number]) => (
            <span key={status} className="chip static">
              {status}
              <span className="chip-n">{number}</span>
            </span>
          ))}
          <span className="badge">{imported.scanned} {t("扫描")}</span>
        </div>
      ) : null}

      {imported && failureRows(imported).length ? (
        <div className="import-failures">
          <div className="card-head">
            <span className="card-title">
              {t("{n} 篇未通过归档", { n: failureRows(imported).length })}
            </span>
            <span className="spacer" />
            <span className="hint-inline">
              {t("文件仍留在 staging，修好书目或确认可单页后可重试")}
            </span>
          </div>
          <div className="table-wrap">
            <table className="table">
              <thead>
                <tr>
                  <th>{t("文件")}</th>
                  <th>DOI</th>
                  <th className="c-status">{t("状态")}</th>
                  <th className="c-status">{t("错误码")}</th>
                  <th>{t("说明")}</th>
                </tr>
              </thead>
              <tbody>
                {failureRows(imported).map((item, index) => (
                  <tr key={`${item.file ?? "row"}-${index}`}>
                    <td className="mono ellip" title={item.file ?? ""}>
                      {item.file ?? "—"}
                    </td>
                    <td className="mono ellip" title={item.doi ?? ""}>
                      {item.doi || "—"}
                    </td>
                    <td className="c-status">
                      <span className="badge warn">{item.status}</span>
                    </td>
                    <td className="c-status mono ellip" title={item.error_code ?? ""}>
                      {item.error_code || "—"}
                    </td>
                    <td className="ellip" title={item.detail ?? ""}>
                      {item.detail || "—"}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      ) : null}

      {publisherGroups.length ? (
        <div className="publisher-bar">
          <button
            className={`pub-tab${publisherFilter ? "" : " is-active"}`}
            onClick={() => setPublisherFilter("")}
          >
            {t("全部")}
            <span className="pub-n">{stage3Items.length}</span>
          </button>
          {inlinePublishers.map((group) => (
            <button
              key={group.publisher_hint}
              className={`pub-tab${publisherFilter === group.publisher_hint ? " is-active" : ""}${
                group.tier === "low_friction" ? " is-low" : ""
              }`}
              title={group.tier === "low_friction" ? t("一般无需人工验证") : t("常需要登录或验证")}
              onClick={() => setPublisherFilter(group.publisher_hint)}
            >
              {group.publisher_hint}
              <span className="pub-n">{group.count}</span>
            </button>
          ))}
          {overflowPublishers.length ? (
            <PopoverMenu
              label={t("更多来源")}
              className="cmd-trigger pub-more"
              active={overflowActive}
              trigger={
                <>
                  {t("更多来源")}
                  <span className="pub-n">{overflowPublishers.length}</span>
                </>
              }
              align="start"
              width={232}
              items={overflowPublishers.map((group) => ({
                id: group.publisher_hint,
                label: group.publisher_hint,
                icon: (
                  <span
                    className={`dot ${group.tier === "low_friction" ? "ok" : "warn"}`}
                    aria-hidden
                  />
                ),
                hint: String(group.count),
                checked: publisherFilter === group.publisher_hint,
                onSelect: () => setPublisherFilter(group.publisher_hint),
              }))}
            />
          ) : null}
        </div>
      ) : null}

      {visibleItems.length ? (
        <div className="table-wrap">
          <table className="table">
            <thead>
              <tr>
                <th className="c-check">
                  <input
                    type="checkbox"
                    className="row-check"
                    checked={allVisibleSelected}
                    ref={(node) => {
                      // 半选不是装饰：它区分"我勾了当前筛选全部"与"我只勾了几行"。
                      if (node) node.indeterminate = selectedVisible.length > 0 && !allVisibleSelected;
                    }}
                    title={t("全选当前筛选的 {n} 条", { n: selectableIds.length })}
                    aria-label={t("全选当前筛选的 {n} 条", { n: selectableIds.length })}
                    onChange={toggleDismissAll}
                  />
                </th>
                <th>DOI</th>
                <th className="c-status">{t("来源")}</th>
                <th className="c-status">{t("错误")}</th>
                <th>{t("标题")}</th>
                <th>{t("建议文件名")}</th>
                <th className="c-act" aria-label={t("移除")} />
              </tr>
            </thead>
            <tbody>
              {visibleItems.slice(0, 60).map((item, index) => {
                const rowId = item.job_item_id;
                const checked = typeof rowId === "number" && dismissSelected.has(rowId);
                return (
                  <tr
                    key={`${item.job_item_id}-${index}`}
                    className={checked ? "is-selected" : undefined}
                    onPointerEnter={() => {
                      if (typeof rowId === "number") {
                        stage3Select.handleItemPointerEnter(String(rowId));
                      }
                    }}
                    onContextMenu={(event) =>
                      openMenu(
                        event,
                        unresolvedMenu(rowId, item.doi),
                        item.title ?? item.doi ?? undefined,
                      )
                    }
                  >
                    <td className="c-check">
                      <input
                        type="checkbox"
                        className="row-check"
                        checked={checked}
                        disabled={typeof rowId !== "number"}
                        title={t("选中这一条")}
                        aria-label={t("选中 {target}", {
                          target: item.doi ?? item.title ?? t("该条"),
                        })}
                        /* V4.3.1-W43B：鼠标交给 pointer 事件（刷选从这里起手），
                           `onChange` 只接键盘——否则点一下会翻转两次。 */
                        onPointerDown={(event) => {
                          if (typeof rowId === "number") {
                            setConfirmClear(false);
                            stage3Select.handleCheckPointerDown(String(rowId), event);
                          }
                        }}
                        onChange={(event) => {
                          if (typeof rowId !== "number") return;
                          if (event.nativeEvent instanceof MouseEvent
                            && event.nativeEvent.detail > 0) return;
                          toggleDismissOne(rowId, {
                            shiftKey: (event.nativeEvent as MouseEvent).shiftKey === true,
                          });
                        }}
                      />
                    </td>
                    <td className="mono ellip" title={item.doi ?? item.work_key ?? ""}>
                      <IdentifierCell value={item.doi} t={t} />
                    </td>
                    <td className="c-status">
                      <span className="badge">{item.publisher_hint ?? "unknown"}</span>
                    </td>
                    <td className="c-status mono ellip" title={item.error_code ?? ""}>
                      {item.error_code === "CAJ_ONLY" ? (
                        <span
                          className="badge warn caj-only"
                          title={t("知网只提供 CAJ 格式：需要人工下载后回到页面归档")}
                        >
                          {t("仅 CAJ（需人工）")}
                        </span>
                      ) : (item.error_code ?? "—")}
                    </td>
                    <td className="ellip c-title" title={item.title ?? ""}>{item.title || "—"}</td>
                    <td className="mono ellip" title={item.suggested_filename ?? ""}>
                      {item.suggested_filename ?? "—"}
                    </td>
                    <td className="c-act">
                      <button
                        className="btn tiny subtle"
                        disabled={typeof rowId !== "number" || dismissBusy}
                        title={t("从待补齐列表移除这一条（不删除文献与文件）")}
                        onClick={() => {
                          if (typeof rowId === "number") void dismissRows({ job_item_ids: [rowId] });
                        }}
                      >
                        {t("移除")}
                      </button>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      ) : (
        <EmptyState
          icon={<ShieldCheck size={18} />}
          title={publisherFilter ? t("该出版商下没有未完成条目") : t("暂无未完成条目")}
          hint={
            publisherFilter
              ? t("换一个出版商，或点「全部」看整个作业")
              : t("Stage-2 跑完后，需要人工处理的条目会出现在这里")
          }
          action={
            publisherFilter ? (
              <button className="btn" onClick={() => setPublisherFilter("")}>
                {t("全部")}
              </button>
            ) : undefined
          }
        />
      )}
    </div>
  );
}
