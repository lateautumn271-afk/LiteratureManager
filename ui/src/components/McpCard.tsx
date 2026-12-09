import { useCallback, useEffect, useState } from "react";
import { Check, CircleHelp, Copy, RefreshCw, Server, TriangleAlert } from "lucide-react";
import { api } from "../api";
import { useT } from "../i18n";
import type { McpConfigPayload } from "../types";

/**
 * 「MCP 服务集成」设置卡（V3.4 Wave 21）。
 *
 * 这张卡**故意放在 settings-grid 外面**：Wave 8 的契约是常规页固定 2×2 的
 * 五张卡（语言、CodeBuddy、GROBID、存储… + Agent 引擎整行），把它塞进网格
 * 会多出第六格、把 AgentsCard 挤到下一行。它紧贴 AgentsCard 下方，独占一行。
 *
 * 内容只回答三个问题：能不能接入（路径与同步状态）、接进去有什么（14 个工具）、
 * 怎么接（可一键复制的完整 JSON）。配置文件由后端在终端启动时非破坏性合并，
 * 这里永远只读。
 */

interface Props {
  onNotice: (text: string) => void;
  onOpenHelp: (anchor: string) => void;
}

export default function McpCard({ onNotice, onOpenHelp }: Props) {
  const t = useT();
  const [payload, setPayload] = useState<McpConfigPayload | null>(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  const [copied, setCopied] = useState(false);

  const load = useCallback(async () => {
    setLoading(true);
    setError("");
    try {
      setPayload(await api.mcpConfig());
    } catch (exc) {
      setError(exc instanceof Error ? exc.message : String(exc));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const copy = async () => {
    if (!payload) return;
    try {
      await navigator.clipboard.writeText(payload.config_json);
      setCopied(true);
      onNotice(t("MCP 配置已复制到剪贴板"));
      window.setTimeout(() => setCopied(false), 2000);
    } catch (exc) {
      onNotice(
        t("复制失败：{reason}", {
          reason: exc instanceof Error ? exc.message : String(exc),
        }),
      );
    }
  };

  const tools = payload?.tools ?? [];
  const configOk = payload?.config_ok ?? false;
  const configExists = payload?.config_exists ?? false;

  return (
    <div className="card mcp-card">
      <div className="card-head">
        <span className="card-title">{t("MCP 服务集成")}</span>
        <span className="mcp-badge">
          <Server size={11} /> stdio · {payload?.tool_count ?? 14} {t("个工具")}
        </span>
        <span className="spacer" />
        <button
          className="icon-btn mini"
          title={t("重新读取配置")}
          disabled={loading}
          onClick={() => void load()}
        >
          <RefreshCw size={12} />
        </button>
        <button
          className="icon-btn mini"
          title={t("查看 MCP 接入说明")}
          onClick={() => onOpenHelp("mcp-integration")}
        >
          <CircleHelp size={12} />
        </button>
      </div>

      <span className="field-hint">
        {t(
          "纯标准库 stdio MCP Server：Claude / CodeBuddy / Cursor / Antigravity 都可以直接连接，无需额外安装任何依赖。",
        )}
      </span>

      {error ? (
        <span className="field-hint mcp-warn">
          <TriangleAlert size={12} /> {error}
        </span>
      ) : null}

      {payload ? (
        <>
          <div className="mcp-status">
            <span className={`mcp-pill${configOk && configExists ? " is-ok" : ""}`}>
              {configExists ? (
                configOk ? (
                  <>
                    <Check size={11} /> {t(".mcp.json 已就绪，终端启动时自动合并")}
                  </>
                ) : (
                  <>
                    <TriangleAlert size={11} /> {t(".mcp.json 无法解析，已保留原文件不覆盖")}
                  </>
                )
              ) : (
                <>
                  <TriangleAlert size={11} /> {t(".mcp.json 尚未生成：打开任意 Agent 终端即自动创建")}
                </>
              )}
            </span>
            <code className="mcp-path" title={payload.config_path}>
              {payload.config_relative}
            </code>
          </div>

          {!configOk && payload.config_detail ? (
            <span className="field-hint mcp-warn">
              {payload.config_error}: {payload.config_detail}
            </span>
          ) : null}

          <div className="mcp-tools">
            {tools.map((tool) => (
              <span
                key={tool.name}
                className={`mcp-tool${tool.readonly ? "" : " is-write"}`}
                title={tool.description}
              >
                {tool.name}
              </span>
            ))}
          </div>

          <span className="field-hint">
            {t(
              "只读工具不会抢写锁；写工具只做元数据导入、受控 L1 合法渠道下载、走 archive_verified 的归档与 Zotero 导出。不存在 apply / delete；影子库兜底不暴露给 MCP。",
            )}
          </span>

          <details className="mcp-json">
            <summary>{t("查看标准配置 JSON")}</summary>
            <pre>{payload.config_json}</pre>
          </details>

          <div className="field-row">
            <button className="btn" onClick={() => void copy()}>
              {copied ? <Check size={11} /> : <Copy size={11} />}{" "}
              {copied
                ? t("已复制")
                : t("一键复制 MCP 配置（供 Claude / CodeBuddy / Cursor / Antigravity）")}
            </button>
          </div>
        </>
      ) : null}
    </div>
  );
}
