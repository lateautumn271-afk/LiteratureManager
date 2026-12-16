/**
 * V4.5 Wave 55：「AI 全景」协作区（`.search-ai-box`）。
 *
 * 侧栏 Agent 检索 / Chrome :9333 网页 AI（站点下拉 + 自定义站点管理 + 自动发送 +
 * 发送到网页 AI + 读取当前 AI 页）/ 兜底（复制提示词、粘贴回答导入、Chrome 打开
 * 知网）/ 实时状态条（busy accent、need_human/captcha 琥珀警示、imported 成功）。
 * 悬停与键盘输入永远静音；只有点击、切换、展开与完成调用 `playSound`。
 */
import { useState } from "react";
import {
  Bot,
  ClipboardPaste,
  Copy,
  Download,
  ExternalLink,
  Send,
  Settings2,
  Trash2,
} from "lucide-react";
import PopoverMenu from "../../components/PopoverMenu";
import { playSound } from "../../sound";
import type { T } from "./constants";
import type { SearchAiStatus } from "./searchModel";
import type { DiscoverSearchController } from "./useDiscoverSearch";

export interface SearchAiCollabBoxProps {
  t: T;
  controller: DiscoverSearchController;
}

const BUSY_LABEL: Record<string, string> = {
  sending: "发送中",
  waiting: "等待 AI 生成",
  generating: "正在自动抓回",
  verifying: "服务端验真中",
};

function aiStatusLabel(t: T, status: SearchAiStatus): string {
  return status === "idle" ? "" : t(BUSY_LABEL[status] ?? status);
}

/** Wave 56A/56B：站点下拉里标注临时对话 / 免登可用 / 复用同对话特性。 */
function siteFeatureSuffix(
  t: T,
  site: { temp_url?: string; temp_mode?: string; no_login_hint?: boolean },
): string {
  if (site.temp_mode === "url_temp" || site.temp_mode === "click_temp") {
    return t("（临时对话）");
  }
  if (site.no_login_hint) return t("（免登可用）");
  if (site.temp_mode === "reuse_tab") return t("（复用同对话）");
  return "";
}

function CustomSitesPanel({
  t, controller,
}: SearchAiCollabBoxProps) {
  const c = controller;
  const [name, setName] = useState("");
  const [url, setUrl] = useState("");
  return (
    <div className="search-site-manage">
      {c.customSites.length ? (
        <div className="search-site-list">
          {c.customSites.map((site) => (
            <div className="search-site-item" key={site.id}>
              <span className="ellip" title={site.url}>{site.name}</span>
              <button
                type="button"
                className="btn tiny subtle"
                disabled={c.defaultSiteId === site.id}
                onClick={() => void c.setDefaultSite(site.id)}
              >
                {c.defaultSiteId === site.id ? t("默认站点") : t("设为默认")}
              </button>
              <button
                type="button"
                className="btn tiny subtle"
                title={t("删除站点")}
                aria-label={t("删除站点")}
                onClick={() => void c.removeCustomSite(site.id)}
              >
                <Trash2 size={12} />
              </button>
            </div>
          ))}
        </div>
      ) : (
        <div className="hint-inline">{t("还没有自定义站点")}</div>
      )}
      <div className="search-site-add">
        <input
          className="input"
          placeholder={t("站点名称")}
          aria-label={t("站点名称")}
          value={name}
          onChange={(event) => setName(event.target.value)}
        />
        <input
          className="input"
          placeholder={t("站点 URL（https://…）")}
          aria-label={t("站点 URL")}
          value={url}
          onChange={(event) => setUrl(event.target.value)}
        />
        <button
          type="button"
          className="btn tiny primary"
          onClick={() => {
            void c.addCustomSite(name, url).then((ok) => {
              if (ok) {
                setName("");
                setUrl("");
              }
            });
          }}
        >
          {t("新增站点")}
        </button>
      </div>
      <div className="hint-inline">
        {t("仅支持 http/https 地址；自定义站点会随网页 AI 预设保存到本机")}
      </div>
    </div>
  );
}

export function AiCollabBox({ t, controller }: SearchAiCollabBoxProps) {
  const c = controller;
  const [pasteOpen, setPasteOpen] = useState(false);
  const [pasteText, setPasteText] = useState("");
  return (
    <div className="search-ai-box">
      <div className="search-ai-row">
        <button
          type="button"
          className="btn tiny primary"
          disabled={c.aiBusy}
          onClick={() => void c.sendToLocalAgent()}
        >
          <Bot size={12} /> {t("侧栏 Agent 检索")}
        </button>
        <span className="hint-inline ellip">
          {t("生成检索简报并唤起侧栏 Agent（MCP 检索），提交后自动加载结果")}
        </span>
      </div>
      <div className="search-ai-row">
        <span className="field-label">{t("网页 AI 站点")}</span>
        <select
          className="input search-site-select"
          value={c.siteId}
          aria-label={t("网页 AI 站点")}
          onChange={(event) => {
            playSound("tap");
            c.setSiteId(event.target.value);
          }}
        >
          {c.presets.map((site) => (
            <option key={site.id} value={site.id}>
              {site.name}{siteFeatureSuffix(t, site)}{site.id === c.defaultSiteId ? t("（默认）") : ""}
            </option>
          ))}
        </select>
        <PopoverMenu
          label={t("自定义站点")}
          className="cmd-trigger"
          trigger={<><Settings2 size={12} /> {t("自定义站点")}</>}
          width={320}
        >
          <CustomSitesPanel t={t} controller={c} />
        </PopoverMenu>
        <label className="search-check">
          <input
            type="checkbox"
            checked={c.autoSend}
            onChange={(event) => {
              playSound("tap");
              c.setAutoSend(event.target.checked);
            }}
          />
          {t("自动发送")}
        </label>
        <label
          className="search-check"
          title={t("勾选后 ChatGPT/Claude/Gemini 自动进入临时对话（Gemini 自动点击临时对话按钮），其余站点复用同一对话避免历史越攒越多")}
        >
          <input
            type="checkbox"
            checked={c.ephemeral}
            onChange={(event) => {
              playSound("tap");
              c.setEphemeral(event.target.checked);
            }}
          />
          {t("临时/复用对话")}
        </label>
        <button
          type="button"
          className="btn tiny"
          disabled={c.aiBusy}
          onClick={() => void c.sendToWebAi()}
        >
          <Send size={12} /> {t("发送到网页 AI")}
        </button>
        <button
          type="button"
          className="btn tiny"
          onClick={() => void c.captureWebAi()}
        >
          <Download size={12} /> {t("读取当前 AI 页")}
        </button>
      </div>
      <div className="search-ai-row">
        <button
          type="button"
          className="btn tiny subtle"
          onClick={() => void c.copyPrompt()}
        >
          <Copy size={12} /> {t("复制提示词")}
        </button>
        <button
          type="button"
          className="btn tiny subtle"
          aria-expanded={pasteOpen}
          onClick={() => {
            playSound("tap");
            setPasteOpen((open) => !open);
          }}
        >
          <ClipboardPaste size={12} /> {t("粘贴回答导入")}
        </button>
        <button
          type="button"
          className="btn tiny subtle"
          onClick={() => void c.openCnkiSearch()}
        >
          <ExternalLink size={12} /> {t("在 Chrome 打开知网")}
        </button>
      </div>
      {pasteOpen ? (
        <div className="search-paste">
          <textarea
            className="input search-ai-textarea"
            rows={4}
            placeholder={t("把网页 AI 的完整回答粘贴到这里，服务端会验真并导入…")}
            aria-label={t("粘贴 AI 回答")}
            value={pasteText}
            onChange={(event) => setPasteText(event.target.value)}
          />
          <div className="search-ai-row">
            <span className="spacer" />
            <button
              type="button"
              className="btn tiny subtle"
              onClick={() => {
                playSound("tap");
                setPasteOpen(false);
              }}
            >
              {t("取消")}
            </button>
            <button
              type="button"
              className="btn tiny primary"
              disabled={c.aiBusy || !pasteText.trim()}
              onClick={() => void c.importPastedAi(pasteText)}
            >
              {t("验真并导入")}
            </button>
          </div>
        </div>
      ) : null}
      <div className="search-ai-status-zone" aria-live="polite">
        {c.aiStatus !== "idle" ? (
          <div className={`search-ai-status is-${c.aiStatus}`} role="status">
            {c.aiBusy ? (
              <>
                <span className="badge accent">{aiStatusLabel(t, c.aiStatus)}</span>
                <span className="ellip">
                  {c.aiDetail || aiStatusLabel(t, c.aiStatus)}
                </span>
                <span className="spacer" />
                <button
                  type="button"
                  className="btn tiny subtle"
                  onClick={() => void c.cancelWebAi()}
                >
                  {t("停止等待")}
                </button>
              </>
            ) : null}
            {c.aiStatus === "need_human" || c.aiStatus === "captcha_required" ? (
              <>
                <span className="badge warn">
                  {c.aiStatus === "captcha_required" ? t("需要人机验证") : t("需要人工操作")}
                </span>
                <span className="ellip search-ai-warn-text">
                  {t("请在 Chrome 完成登录或人机验证后重试，程序不会绕过验证码")}
                  {c.aiDetail ? `（${c.aiDetail}）` : ""}
                </span>
                <span className="spacer" />
                <button
                  type="button"
                  className="btn tiny"
                  disabled={c.aiBusy}
                  onClick={() => void c.sendToWebAi()}
                >
                  {t("已完成登录/验证，重试发送")}
                </button>
                <button
                  type="button"
                  className="btn tiny"
                  onClick={() => void c.captureWebAi()}
                >
                  {t("重新读取当前页")}
                </button>
                <button
                  type="button"
                  className="btn tiny subtle"
                  onClick={() => {
                    playSound("tap");
                    c.dismissAiStatus();
                  }}
                >
                  {t("关闭提示")}
                </button>
              </>
            ) : null}
            {c.aiStatus === "imported" ? (
              <>
                <span className="badge ok">{t("已导入")}</span>
                <span className="ellip">
                  {t("已导入 {n} 条候选文献并加载结果", { n: c.aiImportedCount })}
                </span>
                <span className="spacer" />
                <button
                  type="button"
                  className="btn tiny subtle"
                  onClick={() => {
                    playSound("tap");
                    c.dismissAiStatus();
                  }}
                >
                  {t("关闭提示")}
                </button>
              </>
            ) : null}
            {c.aiStatus === "error" ? (
              <>
                <span className="badge warn">{t("AI 协作失败")}</span>
                <span className="ellip">{c.aiDetail || t("网页 AI 抓取失败")}</span>
                <span className="spacer" />
                <button
                  type="button"
                  className="btn tiny subtle"
                  onClick={() => {
                    playSound("tap");
                    c.dismissAiStatus();
                  }}
                >
                  {t("关闭提示")}
                </button>
              </>
            ) : null}
          </div>
        ) : null}
      </div>
    </div>
  );
}

export default AiCollabBox;
