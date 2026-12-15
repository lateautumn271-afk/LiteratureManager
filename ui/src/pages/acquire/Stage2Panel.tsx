/**
 * Wave 50B-1：Stage-2 模块节点。
 *
 * 含：下载队列监控、进度条、`E_TEMP_BUDGET` 临时缓存清理条、跨重启断点恢复卡、
 * 整批败因分布、「迁错库了」入口与逐源失败诊断展开表。
 *
 * 纯展示：state 与回调一律由入口壳传入。`tempBannerShown` / `tempBudgetBlock`
 * 是只读 props 的纯派生量，跟着 JSX 一起搬过来——放在哪儿算结果都一样。
 */
import { Fragment, type ReactNode } from "react";
import {
  ChevronRight,
  Eraser,
} from "lucide-react";
import type {
  PipelineCheckpoint,
  PipelineItem,
  PipelineSnapshot,
  PipelineTempStatusPayload,
} from "../../types";
import {
  CHANNEL_LABEL,
  COUNT_LABELS,
  COUNT_TONE,
  ERROR_LABEL,
  EXTERNAL_CHANNEL_PREFIX,
  STATUS_TEXT,
  attemptChannel,
  attemptTone,
  shortDoi,
  toMib,
  type T,
} from "./constants";
import { IdentifierCell } from "./IdentifierCell";

export interface Stage2PanelProps {
  t: T;
  snapshot: PipelineSnapshot | null;
  running: boolean;
  percent: number;
  counts: Record<string, number>;
  items: PipelineItem[];
  pipelineBar: ReactNode;
  queuePreview: ReactNode;
  openDiag: Set<string>;
  toggleDiag: (key: string) => void;
  checkpoint: PipelineCheckpoint | null;
  checkpointBusy: string;
  resumeCheckpoint: () => Promise<unknown>;
  dropCheckpoint: () => Promise<unknown>;
  tempStatus: PipelineTempStatusPayload | null;
  cleaningTemp: boolean;
  cleanTemp: () => Promise<unknown>;
  failureBreakdown: Array<[string, number]>;
  setMigrateJobId: (id: number | null) => void;
}

export default function Stage2Panel({
  t,
  snapshot,
  running,
  percent,
  counts,
  items,
  pipelineBar,
  queuePreview,
  openDiag,
  toggleDiag,
  checkpoint,
  checkpointBusy,
  resumeCheckpoint,
  dropCheckpoint,
  tempStatus,
  cleaningTemp,
  cleanTemp,
  failureBreakdown,
  setMigrateJobId,
}: Stage2PanelProps) {
  /* V4.4-W48B：配额用尽时的"指的是哪里 + 能干什么"区块。
     横幅与断点卡片共用同一块，免得两处文案各说各话。 */
  const tempBannerShown =
    snapshot?.state === "PAUSED" && snapshot.pause_reason === "E_TEMP_BUDGET";
  const tempBudgetBlock = (
    <div className="field-row">
      <span className="hint-inline">
        {tempStatus
          ? t("temp/ 临时缓存已用 {used} / 配额 {quota} MiB", {
              used: toMib(tempStatus.usage_bytes),
              quota: toMib(tempStatus.quota_bytes),
            })
          : t("正在读取 temp/ 临时缓存用量…")}
      </span>
      <button
        className="btn tiny"
        disabled={cleaningTemp || running}
        title={t("只清理 temp/ 临时下载缓存，绝不动待核实文件与文献库")}
        onClick={() => void cleanTemp()}
      >
        <Eraser size={13} /> {t("清理临时缓存")}
      </button>
      <span className="hint-inline">
        {t("可点击清理临时缓存，或在「设置 → 下载加速」调大配额；待核实文件与文献库均不受影响")}
      </span>
    </div>
  );

  return (
    <div className="card">
      <div className="card-head">
        <span className="card-title">Stage-2</span>
        {snapshot ? (
          <span className="stat-inline">
            {snapshot.state}
            {snapshot.job_id ? ` · #${snapshot.job_id}` : ""}
          </span>
        ) : null}
        {snapshot?.progress.doi ? (
          <span className="badge mono ellip" title={snapshot.progress.doi}>
            {shortDoi(snapshot.progress.doi)}
          </span>
        ) : null}
        <span className="badge">
          {snapshot?.progress.index ?? 0}/{snapshot?.progress.total ?? 0}
        </span>
        <span className="spacer" />
        <span className="muted mono">{percent}%</span>
      </div>

      {queuePreview}

      <div className="progress">
        <div className="progress-fill" style={{ width: `${Math.min(100, percent)}%` }} />
      </div>
      {pipelineBar}

      {/* V4.3-W40B：暂停/出错**不是**"什么都没有"。横幅只负责解释为什么停，
          下面的统计与明细一个字都不少——已跑出的条目是用户唯一能复盘的证据。 */}
      {snapshot?.state === "PAUSED" ? (
        <div className="stage2-banner is-warn">
          <span className="badge warn">{t("已暂停")}</span>
          <span>
            {snapshot.pause_reason === "E_TEMP_BUDGET"
              ? t("临时目录配额用尽：释放空间后可从断点继续")
              : t("Stage-2 已暂停：{reason}", { reason: snapshot.pause_reason || "—" })}
          </span>
        </div>
      ) : null}
      {/* V4.4-W48B：配额用尽时把"是哪个目录、已用多少、怎么腾"摆出来。
          放在横幅正下方而不是塞进横幅里：横幅是一条不换行的 flex 行。 */}
      {tempBannerShown ? tempBudgetBlock : null}
      {snapshot?.state === "ERROR" ? (
        <div className="stage2-banner is-err">
          <span className="badge warn">{t("出错")}</span>
          <span>{t("Stage-2 出错：{code}", { code: snapshot.error?.code || "—" })}</span>
          {snapshot.error?.detail ? (
            <span className="mono ellip" title={snapshot.error.detail}>
              {snapshot.error.detail}
            </span>
          ) : null}
        </div>
      ) : null}

      {/* 跨重启断点：只在"没在跑"时出现。续跑只跑剩余条目，放弃只删断点文件。 */}
      {checkpoint && !running ? (
        <div className="checkpoint-card">
          <div className="card-head">
            <span className="card-title">{t("上次还有未跑完的条目")}</span>
            <span className="spacer" />
            <span className="badge mono" title={t("断点所属的目标库")}>
              {checkpoint.library || "—"}
            </span>
          </div>
          <p className="field-hint">
            {t("已完成 {done} / 共 {total} 条 · 剩余 {left} 条", {
              done: checkpoint.completed,
              total: checkpoint.total,
              left: checkpoint.remaining,
            })}
            {checkpoint.reason ? ` · ${checkpoint.reason}` : ""}
          </p>
          <div className="field-row">
            <button
              className="btn primary"
              disabled={checkpointBusy !== ""}
              onClick={() => void resumeCheckpoint()}
            >
              {t("继续剩余 {n} 条", { n: checkpoint.remaining })}
            </button>
            <button
              className="btn"
              disabled={checkpointBusy !== ""}
              onClick={() => void dropCheckpoint()}
            >
              {t("放弃断点")}
            </button>
            <span className="hint-inline">
              {t("续跑只跑剩余条目；放弃只删断点，不删任何记录")}
            </span>
          </div>
          {/* V4.4-W48B：断点原因同样是配额用尽时，续跑之前先让人把空间腾出来。
              横幅已经说过一遍就不重复。 */}
          {checkpoint.reason === "E_TEMP_BUDGET" && !tempBannerShown ? tempBudgetBlock : null}
        </div>
      ) : null}

      {/* 一句话统计：七个彩色大方块换成一行安静的数字 + 语义点。
          原来那七块各占 64px 宽、各有底色，读者的第一眼落在"颜色"而不是
          "还剩几篇"。数字加粗、标签弱化，失败与待审批才配一个点。 */}
      <div className="cmd-bar counts-inline">
        {COUNT_LABELS.map(([key, label]) => (
          <span key={key} className="stat-inline is-dotted">
            <span className={`dot ${COUNT_TONE[key] ?? ""}`} aria-hidden />
            <b>{counts[key] ?? 0}</b> {t(label)}
          </span>
        ))}
      </div>

      {Object.keys(snapshot?.source_hits ?? {}).length ? (
        <div className="chips">
          {Object.entries(snapshot?.source_hits ?? {}).map(([name, hit]) => (
            <span key={name} className="chip static">
              {name}
              <span className="chip-n">{hit}</span>
            </span>
          ))}
        </div>
      ) : null}

      {/* V4.2-W31B：整批败因分布。source_hits 说的是"哪个源成了"，这一行说的是
          "整批主要栽在哪种失败上"——两者互补，缺一个用户就得逐行点开看。 */}
      {failureBreakdown.length ? (
        <div className="chips failure-chips">
          {failureBreakdown.map(([code, count]) => (
            <span
              key={code}
              className="chip static is-failure"
              title={code}
            >
              {t(ERROR_LABEL[code] ?? code)}
              <span className="chip-n">{count}</span>
            </span>
          ))}
        </div>
      ) : null}

      {/* V4.3.1-W43B：这一批有归档产出时，给"迁错库了"一个正式出口。
          仍然走 ADR-0003：先看只读计划，再由用户审批执行。 */}
      {!running && (snapshot?.job_id ?? null) !== null && (counts.archived_new ?? 0) > 0 ? (
        <div className="field-row">
          <button
            className="btn tiny"
            onClick={() => setMigrateJobId(snapshot?.job_id ?? null)}
          >
            {t("迁错库了？迁移本批文献")}
          </button>
          <span className="hint-inline">
            {t("本批已归档 {n} 篇：先看迁移预览，确认后再执行", { n: counts.archived_new ?? 0 })}
          </span>
        </div>
      ) : null}

      {items.length ? (
        <div className="table-wrap stage2-results">
          <table className="table">
            <thead>
              <tr>
                <th>DOI</th>
                <th className="c-status">{t("状态")}</th>
                <th className="c-status">{t("阶段")}</th>
                <th className="c-reason">{t("原因")}</th>
                <th>{t("标题")}</th>
              </tr>
            </thead>
            <tbody>
              {items.map((item, index) => {
                const key = `${item.doi ?? "row"}#${index}`;
                const attempts = item.attempts ?? [];
                const expandable = attempts.length > 0 || Boolean(item.detail);
                const open = openDiag.has(key);
                const reason = item.error_code
                  ? t(ERROR_LABEL[item.error_code] ?? item.error_code)
                  : "";
                return (
                  <Fragment key={key}>
                    <tr
                      className={expandable ? `is-expandable${open ? " is-open" : ""}` : undefined}
                      onClick={expandable ? () => toggleDiag(key) : undefined}
                    >
                      <td className="mono ellip c-doi" title={item.doi ?? item.work_key ?? ""}>
                        {expandable ? (
                          <ChevronRight size={12} className="diag-caret" aria-hidden />
                        ) : null}
                        <IdentifierCell value={item.doi} t={t} />
                      </td>
                      <td className="c-status">
                        <span className={item.status === "failed" ? "badge warn" : "badge"}>
                          {t(STATUS_TEXT[item.status ?? ""] ?? "") || item.status || "—"}
                        </span>
                      </td>
                      <td className="c-status mono">{item.stage ?? "—"}</td>
                      <td className="c-reason ellip" title={item.error_code ?? ""}>
                        {reason ? <span className="badge warn">{reason}</span> : "—"}
                      </td>
                      <td
                        className="ellip c-title"
                        title={[item.detail, item.error_code].filter(Boolean).join(" · ")}
                      >
                        {item.title || item.detail || "—"}
                      </td>
                    </tr>
                    {open ? (
                      /* V4.2-W32B：这个类名**不能**叫 `diag-row`。`pages.css`（在
                         app.css 里排在 pipeline.css 之后）早已为设置页的环境自检
                         定义了 `.diag-row { display: flex }`——`<tr>` 一旦变成 flex
                         容器，里面的 `<td colSpan={5}>` 就被 block 化并塞进第 1 列：
                         ① `controls.css` 的 `.table tbody td { height: 36px }` 从
                         "最小高度"变成硬高度，11 条逐源尝试直接溢出并重绘盖在下面
                         几行上；② DOI 列被整条路径撑宽，标题列被挤到只剩一个字。 */
                      <tr className="stage2-diag-row">
                        <td colSpan={5}>
                          {item.detail ? <p className="diag-detail">{item.detail}</p> : null}
                          {attempts.length ? (
                            <ul className="diag-attempts">
                              {attempts.map((attempt, position) => {
                                const channel = attemptChannel(attempt, item.detail);
                                const cooldown = attempt.error_type === "COOLDOWN_SKIPPED"
                                  ? String(attempt.detail ?? "").trim()
                                  : "";
                                return (
                                  <li key={`${attempt.source}-${position}`}>
                                    <span className="diag-source mono">{attempt.source}</span>
                                    <span className={`badge ${attemptTone(attempt.error_type)}`}>
                                      {attempt.error_type
                                        ? t(ERROR_LABEL[attempt.error_type] ?? attempt.error_type)
                                        : t("成功")}
                                      {attempt.http_status ? ` · ${attempt.http_status}` : ""}
                                    </span>
                                    {/* V4.3-W40B：这份 PDF 是谁搬进来的。 */}
                                    {channel ? (
                                      <span className="badge" title={channel}>
                                        {channel.startsWith(EXTERNAL_CHANNEL_PREFIX)
                                          ? `${t("外部下载器")} · ${
                                            channel.slice(EXTERNAL_CHANNEL_PREFIX.length)
                                          }`
                                          : t(CHANNEL_LABEL[channel] ?? channel)}
                                      </span>
                                    ) : null}
                                    {/* 冷却跳过不是失败：把"还剩多少秒"原样摆出来。 */}
                                    {cooldown ? (
                                      <span className="diag-cooldown">{cooldown}</span>
                                    ) : null}
                                    {attempt.url ? (
                                      <span className="diag-url mono ellip" title={attempt.url}>
                                        {attempt.url}
                                      </span>
                                    ) : null}
                                  </li>
                                );
                              })}
                            </ul>
                          ) : null}
                        </td>
                      </tr>
                    ) : null}
                  </Fragment>
                );
              })}
            </tbody>
          </table>
        </div>
      ) : (
        <p className="empty-note">
          {running ? t("正在处理首条…") : snapshot?.state === "IDLE" ? t("尚未开始") : t("无条目")}
        </p>
      )}
    </div>
  );
}
