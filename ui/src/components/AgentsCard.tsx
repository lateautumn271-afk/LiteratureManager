import { useCallback, useEffect, useMemo, useState } from "react";
import { createPortal } from "react-dom";
import { CircleHelp, Plus, RefreshCw, Star, Trash2, Wand2 } from "lucide-react";
import { api, ApiError } from "../api";
import { useT } from "../i18n";
import type { AgentEngine, AgentPreset, AgentsPayload } from "../types";

/**
 * 「Agent 引擎」设置卡（V3.1 Wave 7）。
 *
 * 为什么是一张表而不是四个固定输入框：内置预设只是**元数据**（名字 + 期望的
 * 可执行文件名 + 习惯的配置目录变量），真正的命令来自用户。所以界面必须同时
 * 表达"PATH 上探测到了什么"和"用户显式指定了什么"，否则 Codex 装了但没配路径
 * 时，用户会以为功能坏了。
 *
 * 硬约束：环境变量里**不许填密钥**。settings.json 是明文文件，用户会备份、会
 * 发给别人排查问题；密钥只能留在系统环境变量里。后端会拒绝（E_SECRET_FIELD），
 * 这里先给出提示，避免走到那一步才发现。
 */

interface Props {
  onNotice: (text: string) => void;
  onOpenHelp: (anchor: string) => void;
}

interface EnvRow {
  key: string;
  value: string;
}

interface AgentDraft {
  id: string;
  name: string;
  preset: string;
  command: string;
  args: string[];
  env: EnvRow[];
  cwd: string;
}

const EMPTY_DRAFT: AgentDraft = {
  id: "",
  name: "",
  preset: "custom",
  command: "",
  args: [],
  env: [],
  cwd: "",
};

function toDraft(agent: AgentEngine): AgentDraft {
  return {
    id: agent.id,
    name: agent.name,
    preset: agent.preset,
    command: agent.command,
    args: [...agent.args],
    env: Object.entries(agent.env ?? {}).map(([key, value]) => ({ key, value })),
    cwd: agent.cwd,
  };
}

function draftPayload(draft: AgentDraft): Record<string, unknown> {
  const env: Record<string, string> = {};
  for (const row of draft.env) {
    const key = row.key.trim();
    if (key) env[key] = row.value;
  }
  return {
    id: draft.id.trim().toLowerCase(),
    name: draft.name.trim(),
    preset: draft.preset || "custom",
    command: draft.command.trim(),
    args: draft.args,
    env,
    cwd: draft.cwd.trim(),
  };
}

/** 参数 / 环境变量的行编辑器：加一行、删一行、就地改。 */
function RowEditor({
  rows,
  onChange,
  keyPlaceholder,
  valuePlaceholder,
  addLabel,
  mono,
}: {
  rows: Array<{ key: string; value: string }>;
  onChange: (next: Array<{ key: string; value: string }>) => void;
  keyPlaceholder: string;
  valuePlaceholder: string;
  addLabel: string;
  mono?: boolean;
}) {
  const t = useT();
  const update = (index: number, patch: Partial<{ key: string; value: string }>) => {
    const next = rows.map((row, position) => (position === index ? { ...row, ...patch } : row));
    onChange(next);
  };
  return (
    <div className="row-editor">
      {rows.map((row, index) => (
        <div className="row-editor-line" key={`${index}-${row.key}`}>
          <input
            className={`input${mono ? " mono" : ""}`}
            value={row.key}
            placeholder={keyPlaceholder}
            spellCheck={false}
            onChange={(event) => update(index, { key: event.target.value })}
          />
          <input
            className={`input${mono ? " mono" : ""}`}
            value={row.value}
            placeholder={valuePlaceholder}
            spellCheck={false}
            onChange={(event) => update(index, { value: event.target.value })}
          />
          <button
            className="icon-btn mini"
            title={t("删除这一行")}
            onClick={() => onChange(rows.filter((_, position) => position !== index))}
          >
            <Trash2 size={12} />
          </button>
        </div>
      ))}
      <button
        className="btn tiny subtle"
        onClick={() => onChange([...rows, { key: "", value: "" }])}
      >
        <Plus size={11} /> {addLabel}
      </button>
    </div>
  );
}

export default function AgentsCard({ onNotice, onOpenHelp }: Props) {
  const t = useT();
  const [payload, setPayload] = useState<AgentsPayload | null>(null);
  const [error, setError] = useState("");
  const [busyId, setBusyId] = useState("");
  // 默认全部收起：四个内置引擎的命令/参数/环境变量一次铺开会把设置页撑到几屏。
  const [openIds, setOpenIds] = useState<Set<string>>(new Set());
  const [drafts, setDrafts] = useState<Record<string, AgentDraft>>({});
  const [addOpen, setAddOpen] = useState(false);
  const [addDraft, setAddDraft] = useState<AgentDraft>(EMPTY_DRAFT);
  const [addError, setAddError] = useState("");
  const [addBusy, setAddBusy] = useState(false);

  const load = useCallback(async () => {
    setError("");
    try {
      const next = await api.get<AgentsPayload>("/api/agents");
      setPayload(next);
      setDrafts({});
    } catch (exc) {
      setError(exc instanceof Error ? exc.message : String(exc));
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const agents = payload?.agents ?? [];
  const presets: AgentPreset[] = payload?.presets ?? [];

  const draftFor = (agent: AgentEngine): AgentDraft => drafts[agent.id] ?? toDraft(agent);

  const patchDraft = (agentId: string, patch: Partial<AgentDraft>) => {
    setDrafts((current) => {
      const base = current[agentId]
        ?? (agents.find((agent) => agent.id === agentId) ? toDraft(
          agents.find((agent) => agent.id === agentId)!) : { ...EMPTY_DRAFT, id: agentId });
      return { ...current, [agentId]: { ...base, ...patch } };
    });
  };

  const toggleOpen = (agentId: string) => {
    setOpenIds((current) => {
      const next = new Set(current);
      if (next.has(agentId)) next.delete(agentId);
      else next.add(agentId);
      return next;
    });
  };

  const dirtyIds = useMemo(
    () =>
      new Set(
        Object.entries(drafts)
          .filter(([, draft]) => {
            const base = agents.find((agent) => agent.id === draft.id);
            if (!base) return true;
            const payloadBase = JSON.stringify(draftPayload(toDraft(base)));
            return JSON.stringify(draftPayload(draft)) !== payloadBase;
          })
          .map(([agentId]) => agentId),
      ),
    [drafts, agents],
  );

  const save = async (agentId: string, makeDefault: boolean) => {
    const draft = drafts[agentId];
    if (!draft) return;
    setBusyId(agentId);
    setError("");
    try {
      const next = await api.post<AgentsPayload>("/api/agents", {
        ...draftPayload(draft),
        make_default: makeDefault,
      });
      setPayload(next);
      setDrafts((current) => {
        const copy = { ...current };
        delete copy[agentId];
        return copy;
      });
      onNotice(t("已保存 Agent 引擎：{name}", { name: draft.name }));
    } catch (exc) {
      const message = exc instanceof ApiError ? `${exc.code} · ${exc.message}` : String(exc);
      setError(message);
    } finally {
      setBusyId("");
    }
  };

  const makeDefault = async (agentId: string) => {
    setBusyId(agentId);
    setError("");
    try {
      const next = await api.post<AgentsPayload>("/api/agents/default", { id: agentId });
      setPayload(next);
    } catch (exc) {
      const message = exc instanceof ApiError ? `${exc.code} · ${exc.message}` : String(exc);
      setError(message);
    } finally {
      setBusyId("");
    }
  };

  const remove = async (agentId: string) => {
    setBusyId(agentId);
    setError("");
    try {
      await api.remove<{ ok: boolean; removed: boolean }>(
        `/api/agents/${encodeURIComponent(agentId)}`,
      );
      await load();
      onNotice(t("已移除 Agent 引擎：{name}", { name: agentId }));
    } catch (exc) {
      const message = exc instanceof ApiError ? `${exc.code} · ${exc.message}` : String(exc);
      setError(message);
    } finally {
      setBusyId("");
    }
  };

  const openAdd = () => {
    setAddDraft({ ...EMPTY_DRAFT });
    setAddError("");
    setAddOpen(true);
  };

  const applyPreset = (presetId: string) => {
    if (presetId === "custom") {
      setAddDraft((current) => ({ ...current, preset: "custom" }));
      return;
    }
    const preset = presets.find((item) => item.id === presetId);
    setAddDraft((current) => ({
      ...current,
      preset: presetId,
      name: preset?.name ?? current.name,
      id: presetId,
    }));
  };

  const submitAdd = async () => {
    setAddError("");
    if (!addDraft.name.trim()) {
      setAddError(t("请填写名称"));
      return;
    }
    if (!/^[a-z0-9][a-z0-9._-]{0,39}$/.test(addDraft.id.trim().toLowerCase())) {
      setAddError(t("ID 只能用小写字母、数字、点、下划线或短横线，且以字母或数字开头"));
      return;
    }
    setAddBusy(true);
    try {
      const next = await api.post<AgentsPayload>("/api/agents", draftPayload(addDraft));
      setPayload(next);
      setAddOpen(false);
      onNotice(t("已添加 Agent 引擎：{name}", { name: addDraft.name.trim() }));
    } catch (exc) {
      if (exc instanceof ApiError && exc.code === "E_SECRET_FIELD") {
        setAddError(t("环境变量名看起来像密钥，请改在系统环境变量里设置"));
      } else {
        setAddError(exc instanceof ApiError ? `${exc.code} · ${exc.message}` : String(exc));
      }
    } finally {
      setAddBusy(false);
    }
  };

  return (
    <div className="card agent-card">
      <div className="card-head">
        <span className="card-title">{t("Agent 引擎")}</span>
        <span className="spacer" />
        <span className="badge">{payload?.default_agent_id ?? "—"}</span>
        <button className="icon-btn mini" title={t("刷新")} onClick={() => void load()}>
          <RefreshCw size={12} />
        </button>
        <button
          className="icon-btn mini"
          title={t("查看教程")}
          onClick={() => onOpenHelp("agent-setup")}
        >
          <CircleHelp size={12} />
        </button>
      </div>

      <p className="field-hint">
        {t("终端里能开哪些引擎由这张表决定；默认引擎就是工具栏「Agent」按钮打开的那一个。")}
      </p>

      {error ? <p className="hint-inline err">{error}</p> : null}

      {payload === null && !error ? (
        <p className="hint-inline">{t("正在读取 Agent 引擎…")}</p>
      ) : null}

      <div className="agent-list">
        {agents.map((agent) => {
          const draft = draftFor(agent);
          const dirty = dirtyIds.has(agent.id);
          const busy = busyId === agent.id;
          // 正在编辑、有未保存改动、或正在请求时都保持展开：把用户刚改的东西
          // 折叠起来，是最容易丢数据的一种"贴心"。
          const open = openIds.has(agent.id) || dirty || busy;
          const command = agent.effective_command || agent.detected_command;
          return (
            <div
              className={`agent-row${agent.is_default ? " is-default" : ""}${
                open ? " is-open" : ""
              }`}
              key={agent.id}
            >
              <div className="agent-head">
                <span className="agent-name">
                  {agent.name}
                  {agent.builtin ? <span className="badge">{t("内置")}</span> : null}
                  {agent.is_default ? (
                    <span className="badge accent">{t("默认")}</span>
                  ) : null}
                </span>
                <span className="agent-id mono">{agent.id}</span>
                <span
                  className={`dot ${agent.installed ? "ok" : "warn"}`}
                  title={agent.installed ? t("已找到命令") : t("未找到命令，可手动指定")}
                />
                <span className="hint-inline">
                  {agent.installed ? t("就绪") : t("未找到命令")}
                </span>
                <span className="agent-cmd mono ellip" title={command || ""}>
                  {command || t("交给 PATH 探测")}
                </span>
                {dirty ? <span className="badge warn">{t("未保存")}</span> : null}
                {agent.is_default ? null : (
                  <button
                    className="btn tiny subtle"
                    disabled={busy || !agent.installed || !agent.enabled}
                    title={
                      agent.installed
                        ? t("之后工具栏「Agent」按钮会打开这一个引擎")
                        : t("先填上命令或让它出现在 PATH 上，才能设为默认")
                    }
                    onClick={() => void makeDefault(agent.id)}
                  >
                    <Star size={11} /> {t("设为默认")}
                  </button>
                )}
                <button
                  className="btn tiny subtle"
                  disabled={busy || (open && dirty)}
                  title={
                    open && dirty
                      ? t("先保存或撤销改动，再收起")
                      : open
                        ? t("收起这一项的配置")
                        : t("展开命令、参数与环境变量")
                  }
                  onClick={() => toggleOpen(agent.id)}
                >
                  {open ? t("收起") : t("编辑")}
                </button>
                {agent.builtin ? null : (
                  <button
                    className="btn tiny subtle"
                    disabled={busy}
                    onClick={() => void remove(agent.id)}
                  >
                    <Trash2 size={11} /> {t("移除")}
                  </button>
                )}
              </div>

              {open ? (
                <div className="agent-form">
                  <div className="agent-form-grid">
                    <label className="field">
                      <span className="field-label">{t("命令或完整路径")}</span>
                      <input
                        className="input mono"
                        value={draft.command}
                        placeholder={
                          agent.builtin
                            ? t("留空表示从 PATH 自动探测")
                            : t("例如 <PortableRoot>\\tools\\my-agent\\agent.exe")
                        }
                        spellCheck={false}
                        onChange={(event) =>
                          patchDraft(agent.id, { command: event.target.value })
                        }
                      />
                    </label>

                    <label className="field">
                      <span className="field-label">{t("工作目录")}</span>
                      <input
                        className="input mono"
                        value={draft.cwd}
                        placeholder={t("留空表示用 campus-lit 目录或便携根目录")}
                        spellCheck={false}
                        onChange={(event) => patchDraft(agent.id, { cwd: event.target.value })}
                      />
                    </label>
                  </div>

                  <div className="field">
                    <span className="field-label">{t("启动参数")}</span>
                    <RowEditor
                      rows={draft.args.map((value, index) => ({ key: String(index), value }))}
                      onChange={(rows) =>
                        patchDraft(agent.id, { args: rows.map((row) => row.value) })
                      }
                      keyPlaceholder="#"
                      valuePlaceholder={t("例如 --model")}
                      addLabel={t("添加参数")}
                      mono
                    />
                  </div>

                  <div className="field">
                    <span className="field-label">{t("环境变量")}</span>
                    <RowEditor
                      rows={draft.env}
                      onChange={(rows) => patchDraft(agent.id, { env: rows })}
                      keyPlaceholder={agent.env_hint || "KEY"}
                      valuePlaceholder={t("值")}
                      addLabel={t("添加变量")}
                      mono
                    />
                    <span className="field-hint">
                      {t("只放配置路径这类非敏感值：settings.json 是明文，密钥请用系统环境变量。")}
                    </span>
                  </div>

                  <div className="field-row">
                    <span className="spacer" />
                    <button
                      className="btn tiny"
                      disabled={!dirty}
                      onClick={() =>
                        setDrafts((current) => {
                          const copy = { ...current };
                          delete copy[agent.id];
                          return copy;
                        })
                      }
                    >
                      {t("撤销")}
                    </button>
                    <button
                      className="btn tiny primary"
                      disabled={!dirty || busy}
                      onClick={() => void save(agent.id, false)}
                    >
                      {t("保存这一项")}
                    </button>
                  </div>
                </div>
              ) : null}
            </div>
          );
        })}
      </div>

      <div className="field-row">
        <button className="btn" onClick={openAdd}>
          <Plus size={13} /> {t("添加自定义 Agent")}
        </button>
        <span className="field-hint">
          {t("任何接受「一条提示词」的 CLI 都能接进来；未找到命令时会退回 PowerShell 并给出提示。")}
        </span>
      </div>

      {/* 必须 portal：``.settings-content`` 也是 query container，会成为 fixed
          子元素的 containing block——不 portal 的话这层遮罩只盖住内容区，
          还会跟着滚动跑。 */}
      {addOpen
        ? createPortal(
            <div className="modal-back" onMouseDown={() => setAddOpen(false)}>
              <div
                className="modal modal-tall"
                role="dialog"
                aria-label={t("添加自定义 Agent")}
                onMouseDown={(event) => event.stopPropagation()}
              >
                <div className="card-head">
                  <span className="card-title">{t("添加自定义 Agent")}</span>
                  <span className="spacer" />
                  <Wand2 size={13} />
                </div>

                <label className="field">
                  <span className="field-label">{t("从预设开始")}</span>
                  <select
                    className="input select"
                    value={addDraft.preset}
                    onChange={(event) => applyPreset(event.target.value)}
                  >
                    {presets.map((preset) => (
                      <option key={preset.id} value={preset.id}>
                        {preset.name}
                      </option>
                    ))}
                    <option value="custom">{t("完全自定义")}</option>
                  </select>
                  <span className="field-hint">
                    {t("预设只填名称与 ID，命令仍由你指定（或交给 PATH 探测）。")}
                  </span>
                </label>

                <label className="field">
                  <span className="field-label">{t("名称")}</span>
                  <input
                    className="input"
                    value={addDraft.name}
                    placeholder="Codex CLI"
                    onChange={(event) =>
                      setAddDraft((current) => ({ ...current, name: event.target.value }))
                    }
                  />
                </label>

                <label className="field">
                  <span className="field-label">{t("ID")}</span>
                  <input
                    className="input mono"
                    value={addDraft.id}
                    placeholder="codex"
                    spellCheck={false}
                    onChange={(event) =>
                      setAddDraft((current) => ({ ...current, id: event.target.value }))
                    }
                  />
                  <span className="field-hint">
                    {t("小写字母、数字、点、下划线或短横线；会出现在 URL 与配置里。")}
                  </span>
                </label>

                <label className="field">
                  <span className="field-label">{t("命令或完整路径")}</span>
                  <input
                    className="input mono"
                    value={addDraft.command}
                    placeholder="codex"
                    spellCheck={false}
                    onChange={(event) =>
                      setAddDraft((current) => ({ ...current, command: event.target.value }))
                    }
                  />
                </label>

                <div className="field">
                  <span className="field-label">{t("启动参数")}</span>
                  <RowEditor
                    rows={addDraft.args.map((value, index) => ({ key: String(index), value }))}
                    onChange={(rows) =>
                      setAddDraft((current) => ({ ...current, args: rows.map((row) => row.value) }))
                    }
                    keyPlaceholder="#"
                    valuePlaceholder={t("例如 --model")}
                    addLabel={t("添加参数")}
                    mono
                  />
                </div>

                <div className="field">
                  <span className="field-label">{t("环境变量")}</span>
                  <RowEditor
                    rows={addDraft.env}
                    onChange={(rows) => setAddDraft((current) => ({ ...current, env: rows }))}
                    keyPlaceholder="CODEX_HOME"
                    valuePlaceholder={t("值")}
                    addLabel={t("添加变量")}
                    mono
                  />
                  <span className="field-hint">
                    {t("这里只写配置目录这类非敏感值；名称里含 token / key / secret 会被拒绝。")}
                  </span>
                </div>

                <label className="field">
                  <span className="field-label">{t("工作目录")}</span>
                  <input
                    className="input mono"
                    value={addDraft.cwd}
                    placeholder={t("留空表示用 campus-lit 目录或便携根目录")}
                    spellCheck={false}
                    onChange={(event) =>
                      setAddDraft((current) => ({ ...current, cwd: event.target.value }))
                    }
                  />
                </label>

                {addError ? <p className="hint-inline err">{addError}</p> : null}

                <div className="field-row">
                  <span className="spacer" />
                  <button className="btn" onClick={() => setAddOpen(false)}>
                    {t("取消")}
                  </button>
                  <button className="btn primary" disabled={addBusy} onClick={() => void submitAdd()}>
                    {t("添加")}
                  </button>
                </div>
              </div>
            </div>,
            document.body,
          )
        : null}
    </div>
  );
}
