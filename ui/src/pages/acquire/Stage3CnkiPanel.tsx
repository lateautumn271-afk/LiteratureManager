/**
 * Wave 50B-1：Stage-3 知网 CDP 批量下载的**运行态控制面板**。
 *
 * 只有存在知网候选或任务在跑时才出现（判断留在 `Stage3Panel` 里）。按钮本身已经
 * 提升到主操作栏，这里只留进度、当前步骤、暂停/继续/停止与逐条诊断。
 */
import { type Dispatch, type SetStateAction } from "react";
import { Pause, Pin, Play, Square } from "lucide-react";
import { playSound } from "../../sound";
import type { CnkiRunState, CnkiStage3ItemResult, CnkiStage3Status } from "../../types";
import { CNKI_PAUSE_LABEL } from "../../lib/workKey";
import { CNKI_ITEM_LABEL, type T } from "./constants";

export interface Stage3CnkiPanelProps {
  t: T;
  cnki: CnkiStage3Status | null;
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
  focusChrome: () => Promise<unknown>;
  pauseStage3Cnki: () => Promise<unknown>;
  resumeStage3Cnki: () => Promise<unknown>;
  stopStage3Cnki: () => Promise<unknown>;
}

export default function Stage3CnkiPanel({
  t,
  cnki,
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
  focusChrome,
  pauseStage3Cnki,
  resumeStage3Cnki,
  stopStage3Cnki,
}: Stage3CnkiPanelProps) {
  return (
        <div className="cnki-panel">
          <div className="cmd-bar cnki-bar">
            <span className="badge accent">{t("知网批量下 PDF（CDP）")}</span>
            <span className="hint-inline">
              {t("已归档 {ok} · 仅 CAJ {caj} · 待核实 {review} · 失败 {bad} / 共 {total}", {
                ok: cnki?.archived ?? 0,
                caj: cnki?.caj_only ?? 0,
                review: cnki?.need_review ?? 0,
                bad: cnki?.failed ?? 0,
                total: cnkiTotal,
              })}
            </span>
            <span className="spacer" />
            <span className="muted mono">{cnkiDone}/{cnkiTotal} · {cnkiPercent}%</span>
          </div>
          {cnkiError ? (
            <div className="search-ai-status is-error" role="alert">
              <span className="badge warn">{t("知网批量下载失败")}</span>
              <span className="ellip">{cnkiError}</span>
            </div>
          ) : null}
          <div
            className="cnki-progress"
            role="progressbar"
            aria-valuenow={cnkiDone}
            aria-valuemin={0}
            aria-valuemax={cnkiTotal}
          >
            <span
              className="cnki-progress-fill"
              style={{ width: `${cnkiPercent}%` }}
            />
          </div>
          <div className="cmd-bar cnki-bar">
            {cnkiStepText ? (
              <span className="hint-inline">{cnkiStepText}</span>
            ) : null}
            {cnki?.current_item?.title ? (
              <span className="hint-inline ellip" title={cnki.current_item.title}>
                {cnki.current_item.title}
              </span>
            ) : null}
            <span className="spacer" />
            <button
              className="btn tiny"
              disabled={cnkiBusy || !cnkiCanPause}
              onClick={() => void pauseStage3Cnki()}
            >
              <Pause size={12} /> {t("暂停")}
            </button>
            <button
              className="btn tiny"
              disabled={cnkiBusy || !cnkiCanResume}
              onClick={() => void resumeStage3Cnki()}
            >
              <Play size={12} /> {t("继续")}
            </button>
            <button
              className="btn tiny subtle"
              disabled={cnkiBusy || !cnkiCanStop}
              onClick={() => void stopStage3Cnki()}
            >
              <Square size={12} /> {t("停止")}
            </button>
          </div>
          {cnkiState === "PAUSED_NEED_HUMAN" ? (
            <div className="cnki-pause">
              <strong>
                {t("需要人工处理：{reason}", {
                  reason: t(CNKI_PAUSE_LABEL[cnki?.pause_reason ?? ""] ?? "登录"),
                })}
              </strong>
              <span className="hint-inline">
                {cnki?.pause_detail || t("请在 Chrome 完成验证后点击继续")}
              </span>
              <button className="btn tiny" onClick={() => void focusChrome()}>
                <Pin size={12} /> {t("切回 Chrome")}
              </button>
              <button
                className="btn tiny"
                disabled={cnkiBusy || !cnkiCanResume}
                onClick={() => void resumeStage3Cnki()}
              >
                <Play size={12} /> {t("继续")}
              </button>
            </div>
          ) : null}
          {cnkiState === "PAUSED" ? (
            <div className="cnki-pause">
              <strong>{t("已暂停，可继续")}</strong>
              <span className="hint-inline">
                {t("是你自己按的暂停：点「继续」从当前这一条接着跑")}
              </span>
            </div>
          ) : null}
          {cnki?.error ? (
            <span className="hint-inline is-warn" title={cnki.error.detail}>
              {cnki.error.code}
            </span>
          ) : null}
          {/* 逐条结果/诊断：默认折叠，有失败时自动展开。 */}
          {cnkiItems.length ? (
            <div className="cnki-diag">
              <button
                className="btn tiny subtle"
                onClick={() => {
                  playSound("expand");
                  setCnkiDiagOpen((open) => !open);
                }}
              >
                {cnkiDiagOpen
                  ? t("收起逐条结果")
                  : t("展开逐条结果（{n} 条）", { n: cnkiItems.length })}
                {cnkiFailedItems.length
                  ? ` · ${t("其中 {n} 条需要看原因", { n: cnkiFailedItems.length })}`
                  : ""}
              </button>
              {cnkiDiagOpen ? (
                <ul className="cnki-diag-list">
                  {cnkiItems.map((item, index) => (
                    <li key={`${item.item_id ?? item.job_item_id ?? index}`}>
                      <span
                        className={`badge${item.status_key === "archived" ? " ok"
                          : item.status_key === "failed" ? " warn" : ""}`}
                      >
                        {t(CNKI_ITEM_LABEL[item.status_key ?? ""] ?? item.status)}
                      </span>
                      <span className="cnki-diag-title ellip" title={item.title}>
                        {item.title || "—"}
                      </span>
                      {item.error_code ? (
                        <span className="mono cnki-diag-code" title={item.error_code}>
                          {item.error_code}
                        </span>
                      ) : null}
                      {item.detail ? (
                        <span className="hint-inline">{item.detail}</span>
                      ) : null}
                      {item.pdf_path ? (
                        <span className="mono ellip" title={item.pdf_path}>
                          {item.pdf_path}
                        </span>
                      ) : null}
                    </li>
                  ))}
                </ul>
              ) : null}
            </div>
          ) : null}
        </div>
  );
}
