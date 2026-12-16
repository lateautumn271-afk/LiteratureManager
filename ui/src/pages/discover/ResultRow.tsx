/**
 * Wave 50B-2：结果表的一行（含展开的核对面板）。
 *
 * `memo` 的前提是 props 逐字节稳定：`actions` 由入口壳用 ref 转发（只创建一次），
 * `review` 只有展开的那一行才拿得到，其余行是 `null`。这两条一旦破了，3,000 行
 * 的表就退回"勾一个复选框整表重渲染"。
 */
import { Fragment, memo } from "react";
import {
  Copy,
  ExternalLink,
  RefreshCw,
  Search,
  SearchCheck,
  ShieldCheck,
  Undo2,
} from "lucide-react";
import {
  hasBibliographicCore,
  recordDegreeLabel,
  recordIdentifierBadge,
} from "../../lib/workKey";
import {
  STATUS_CLASS,
  STATUS_LABEL,
  baseName,
  isAdjudicatedRejected,
  isDoiLike,
  stripDoiPrefix,
  type ResultRowProps,
  type Status,
} from "./constants";
import { STANCE_SHORT } from "./searchModel";

const ResultRow = memo(function ResultRow({
  record,
  index,
  isOpen,
  canPick,
  checked,
  showSourceColumn,
  review,
  actions,
  t,
}: ResultRowProps) {
  const statusKey = record.confirmation_status as Status;
  const hasDoi = Boolean(record.doi) && isDoiLike(record.doi ?? "");
  /** V4.4-W35B：无 DOI 的中文文献不必硬凑一个不存在的 DOI——题名 + 作者 + 年份
   *  齐全就可以人工确认；有 DOI 的仍然走原来的 DOI 形状校验。 */
  const canConfirm = hasDoi || (!record.doi && hasBibliographicCore(record));
  const identifier = recordIdentifierBadge(record, t);
  const degreeLabel = recordDegreeLabel(record, t);
  const draftDoi = review?.draftDoi ?? "";
  const lookup = review?.lookup ?? null;
  /* V4.5 Wave 55：检索会话的逐行评估微标与展开详情（老会话没有 search_info）。 */
  const info = record.search_info;
  const stanceKey = String(info?.stance || "");
  const stanceLabel = STANCE_SHORT[stanceKey] ?? "";
  const venueIf = typeof info?.venue_if === "number" && Number.isFinite(info.venue_if)
    ? info.venue_if : null;
  const citedBy = Number(info?.cited_by_count ?? 0) || 0;
  const verifiedLabel = info?.verified_by && info.verified_by !== "unverified"
    ? t("已验真") : t("待验真");
  const infoCaps: string[] = [];
  if (info) {
    if (record.journal) infoCaps.push(record.journal);
    if (venueIf !== null && venueIf > 0) infoCaps.push(t("类IF {v}", { v: venueIf.toFixed(1) }));
    if (info.fwci) infoCaps.push(`FWCI ${Number(info.fwci).toFixed(2)}`);
    if (citedBy > 0) infoCaps.push(t("被引 {n}", { n: citedBy }));
    if (info.influential_citations) {
      infoCaps.push(t("高影响引用 {n}", { n: info.influential_citations }));
    }
    if (info.search_sources?.length) infoCaps.push(info.search_sources.join(" + "));
    infoCaps.push(verifiedLabel);
  }
  return (
    <Fragment>
      <tr
        className={`${canPick ? "" : "is-muted"}${isOpen ? " is-open" : ""}`}
        onPointerEnter={() => {
          if (canPick) actions.itemPointerEnter(index);
        }}
        onClick={(event) => {
          /* V4.3.1-W43B（Q5）：行内**非按钮**区域按住 Shift 点击＝按锚点区间连选。
             点在按钮 / 输入框 / 链接上不算——那些是"确认""撤销""复制 DOI"，
             顺手把一串行勾上不是用户想要的。 */
          if (!canPick || !event.shiftKey) return;
          const target = event.target as HTMLElement | null;
          if (target?.closest("button, a, input, select, textarea, label")) return;
          actions.rowShiftClick(index, { shiftKey: true });
        }}
      >
        <td className="c-check">
          <input
            type="checkbox"
            checked={canPick && checked}
            disabled={!canPick}
            title={canPick ? "" : t("未确认或缺少可识别书目信息，不可入队")}
            /* V4.3.1-W43B：鼠标交给 pointer 事件（刷选从这里起手），`onChange`
               只接键盘——否则点一下会翻转两次。 */
            onPointerDown={(event) => {
              if (canPick) actions.checkPointerDown(index, event);
            }}
            onChange={(event) => {
              if (!canPick) return;
              if (event.nativeEvent instanceof MouseEvent && event.nativeEvent.detail > 0) return;
              actions.rowShiftClick(index, {
                shiftKey: (event.nativeEvent as MouseEvent).shiftKey === true,
              });
            }}
          />
        </td>
        <td className="c-num">{index + 1}</td>
        <td className="c-tier">
          <span className="badge tier">{record.tier ?? "C"}</span>
        </td>
        <td className="c-status">
          <span className={STATUS_CLASS[statusKey] ?? "badge"}>
            {t(STATUS_LABEL[statusKey] ?? statusKey)}
          </span>
        </td>
        <td className="mono ellip" title={identifier?.title ?? record.doi ?? ""}>
          {record.doi ? record.doi : identifier ? (
            <span className="badge id-badge" title={identifier.title}>{identifier.label}</span>
          ) : "—"}
          {degreeLabel ? (
            <span className="badge degree-badge" title={record.institution ?? ""}>
              {degreeLabel}
            </span>
          ) : null}
        </td>
        <td className="ellip c-title">
          <div className="title-cell">
            <span className="title-main" title={record.title ?? ""}>
              {record.title || record.raw_citation || "—"}
            </span>
            {info || isAdjudicatedRejected(record) ? (
              <span className="search-micro">
                {stanceLabel ? (
                  <span
                    className={`badge stance-badge stance-${stanceKey}`}
                    title={t("立场：{s}", { s: t(stanceLabel) })}
                  >
                    {t(stanceLabel)}
                  </span>
                ) : null}
                {venueIf !== null && venueIf > 0 ? (
                  <span className="quality-tag">{t("类IF {v}", { v: venueIf.toFixed(1) })}</span>
                ) : null}
                {citedBy > 0 ? (
                  <span className="quality-tag">{t("被引 {n}", { n: citedBy })}</span>
                ) : null}
                {info?.is_retracted ? (
                  <span className="badge retracted-tag" title={t("该文献已被撤稿")}>
                    {t("已撤稿")}
                  </span>
                ) : null}
                {info?.quality_filtered ? (
                  <span
                    className="badge filtered-tag"
                    title={info.quality_filter_reason || t("已被质量软过滤")}
                  >
                    {t("已筛除")}
                  </span>
                ) : null}
                {isAdjudicatedRejected(record) ? (
                  <span className="badge reject-tag" title={record.adjudication_reason}>
                    {record.adjudication_verdict === "blocked" ? t("已拦截") : t("已拒")}
                  </span>
                ) : null}
              </span>
            ) : null}
          </div>
        </td>
        {showSourceColumn ? (
          <td className="c-source">
            {(record.sources?.length ?? 0) > 0 ? (
              <span
                className="badge source-badge"
                title={(record.sources ?? []).join("\n")}
              >
                {(record.sources?.length ?? 0) >= 2
                  ? `×${record.sources?.length}`
                  : baseName(record.sources?.[0] ?? "")}
              </span>
            ) : null}
          </td>
        ) : null}
        <td className="c-year">{record.year ?? ""}</td>
        <td className="c-ops">
          <div className="row-ops">
            {record.decided_by === "human" ? (
              <>
                <span className="badge ok" title={t("由人工核实确认")}>
                  {t("已确认")} · {t("人工")}
                </span>
                <button
                  className="icon-btn mini"
                  title={t("撤销人工确认，回到解析结果")}
                  onClick={() => actions.undoRow(index)}
                >
                  <Undo2 size={12} />
                </button>
              </>
            ) : record.decided_by === "llm" ? (
              <>
                <span
                  className="badge ok"
                  title={record.adjudication_reason
                    || t("由侧栏 Agent 裁决确认（已过服务端硬门）")}
                >
                  {t("已确认")} · Agent
                </span>
                <button
                  className="icon-btn mini"
                  title={t("撤销 Agent 确认，回到解析结果")}
                  onClick={() => actions.undoRow(index)}
                >
                  <Undo2 size={12} />
                </button>
              </>
            ) : record.confirmation_status === "review" ? (
              <button
                className="btn tiny"
                disabled={!canConfirm}
                title={canConfirm
                  ? (hasDoi
                    ? t("人工确认这条 DOI（档位记为 B）")
                    : t("人工确认这条无 DOI 的中文文献（凭题名 + 作者 + 年份）"))
                  : t("先补一个合法 DOI，或补齐题名 + 作者 + 年份才能确认")}
                onClick={() => actions.confirmRow(index)}
              >
                <ShieldCheck size={12} /> {t("确认")}
              </button>
            ) : null}
            <button
              className={`btn tiny subtle${isOpen ? " is-on" : ""}`}
              title={t("展开原始引文、改 DOI、联网核对")}
              onClick={() => actions.toggleReview(index)}
            >
              <SearchCheck size={12} /> {t("核对")}
            </button>
          </div>
        </td>
      </tr>
      {isOpen ? (
        <tr className="review-row">
          <td colSpan={showSourceColumn ? 9 : 8}>
            <div className="review-panel">
              {info ? (
                <div className="search-info-block">
                  <span className="review-label">{t("检索评估与摘要")}</span>
                  <div className="search-info-caps">
                    {infoCaps.map((cap, position) => (
                      <span className="search-cap" key={position}>{cap}</span>
                    ))}
                  </div>
                  {info.ai_reason ? (
                    <p className="review-meta">
                      <strong>{t("AI 评估理由：")}</strong>{info.ai_reason}
                    </p>
                  ) : null}
                  {info.quality_filtered ? (
                    <p className="search-info-warn">
                      {t("软过滤原因：{reason}（可勾选复选框捞回入队）", {
                        reason: info.quality_filter_reason || t("未通过质量门槛"),
                      })}
                    </p>
                  ) : null}
                  {info.abstract_snippet ? (
                    <p className="review-meta">{info.abstract_snippet}</p>
                  ) : null}
                </div>
              ) : null}
              <div className="review-block">
                <span className="review-label">{t("原始引文")}</span>
                <p className="review-raw">
                  {record.raw_citation || t("（该条目没有留下原始引文）")}
                </p>
              </div>
              {record.adjudication_reason ? (
                <div className="review-block">
                  <span className="review-label">{t("Agent 裁决理由")}</span>
                  <p className="review-meta">{record.adjudication_reason}</p>
                </div>
              ) : null}
              {/* V4.4-W35B：中文题录的扩展字段——来源链接、学位单位、期号、平台键。
                  只在这一行展开时出现，平时一行都不占。 */}
              {record.source_url || record.institution || record.issue || record.work_key ? (
                <div className="review-block">
                  <span className="review-label">{t("中文题录扩展")}</span>
                  <p className="review-meta">
                    {[
                      record.institution,
                      record.issue ? `${t("期号")} ${record.issue}` : "",
                      record.work_key,
                    ].filter(Boolean).join(" · ")}
                    {record.source_url ? (
                      <>
                        <br />
                        <a href={record.source_url} target="_blank" rel="noreferrer noopener">
                          {record.source_url}
                        </a>
                      </>
                    ) : null}
                  </p>
                </div>
              ) : null}
              <div className="review-block">
                <span className="review-label">DOI</span>
                <div className="toolbar">
                  <label className="search is-grow">
                    <Search size={13} />
                    <input
                      className="input bare mono"
                      placeholder="10.xxxx/xxxxx"
                      value={draftDoi}
                      spellCheck={false}
                      onChange={(event) => actions.setDraftDoi(event.target.value)}
                      onKeyDown={(event) => {
                        if (event.key === "Enter") {
                          event.preventDefault();
                          void actions.lookupRow(index);
                        }
                      }}
                    />
                  </label>
                  <button
                    className="btn tiny"
                    disabled={review?.lookupBusy ?? false}
                    onClick={() => void actions.lookupRow(index)}
                  >
                    <RefreshCw size={12} /> {t("联网拉取书目")}
                  </button>
                  <button
                    className="btn tiny subtle"
                    disabled={!stripDoiPrefix(draftDoi)}
                    onClick={() => void actions.copyDoi(stripDoiPrefix(draftDoi))}
                  >
                    <Copy size={12} /> {t("复制 DOI")}
                  </button>
                  <button
                    className="btn tiny subtle"
                    disabled={!isDoiLike(draftDoi)}
                    onClick={() => window.open(
                      `https://doi.org/${stripDoiPrefix(draftDoi)}`,
                      "_blank",
                      "noopener",
                    )}
                  >
                    <ExternalLink size={12} /> doi.org
                  </button>
                </div>
              </div>
              {lookup?.found ? (
                <div className="review-block">
                  <span className="review-label">{t("注册接口")}</span>
                  <p className="review-meta">
                    <strong>{lookup.metadata.title || t("（无标题）")}</strong>
                    <br />
                    {[
                      lookup.metadata.authors.join(", "),
                      lookup.metadata.journal,
                      lookup.metadata.year,
                      lookup.metadata.volume
                        ? `vol. ${lookup.metadata.volume}`
                        : "",
                      lookup.metadata.pages,
                      lookup.metadata.kind,
                    ].filter(Boolean).join(" · ") || t("（无作者/期刊信息）")}
                  </p>
                </div>
              ) : null}
              {lookup && !lookup.found ? (
                <div className="review-block">
                  <span className="review-label">{t("注册接口")}</span>
                  <p className="review-meta">
                    {lookup.doi} {t("查不到，请核对 DOI 或原始引文后再确认")}
                  </p>
                </div>
              ) : null}
              <div className="toolbar">
                {review?.note ? <span className="hint-inline">{review.note}</span> : null}
                <span className="spacer" />
                <button
                  className="btn tiny subtle"
                  onClick={() => actions.closeReview()}
                >
                  {t("收起")}
                </button>
                <button
                  className="btn tiny primary"
                  onClick={() => actions.markVerified(index)}
                >
                  <ShieldCheck size={12} /> {t("标记为已核实并勾选")}
                </button>
              </div>
            </div>
          </td>
        </tr>
      ) : null}
    </Fragment>
  );
});

export default ResultRow;
