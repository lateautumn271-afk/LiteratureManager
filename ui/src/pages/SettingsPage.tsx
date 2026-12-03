import { useState } from "react";
import { ChevronRight, Save, TerminalSquare } from "lucide-react";
import type { Health, UiSettings } from "../types";

interface Props {
  settings: UiSettings | null;
  health: Health | null;
  busy: boolean;
  status: string;
  onSave: (patch: Partial<UiSettings>) => void;
}

const HELP = [
  {
    q: "终端快捷键",
    a: (
      <>
        <span className="kbd">Ctrl</span> + <span className="kbd">`</span> 显示或隐藏终端；
        右上角按钮可切换底部 / 右侧停靠，拖动边缘调整尺寸。标签内是真实 ConPTY，
        CodeBuddy CLI 与自己开的 PowerShell 互不影响。
      </>
    ),
  },
  {
    q: "主题插件",
    a: (
      <>
        在 <code>&lt;便携根&gt;\themes\&lt;id&gt;\</code> 放 <code>theme.json</code> 与可选的
        <code>theme.css</code>，回到「外观与主题」点「热重载」。不合规的包会显示错误码，
        不会被执行。
      </>
    ),
  },
  {
    q: "数据库锁",
    a: (
      <>
        界面只在单次请求内占用 <code>.litman.lock</code>，空闲时磁盘上没有锁文件，
        因此终端里随时可以调用 <code>LiteratureManager.exe export</code> 或
        <code>manual-import</code>。
      </>
    ),
  },
  {
    q: "启动方式",
    a: (
      <>
        <code>litman ui</code> 打开 WebView2 窗口；<code>litman ui --browser</code> 改用
        Edge/Chrome 应用窗口；<code>--portable-root</code> 指定便携根，
        <code>--web-dir</code> 指定前端构建目录。
      </>
    ),
  },
];

export default function SettingsPage({ settings, health, busy, status, onSave }: Props) {
  const [draft, setDraft] = useState<Partial<UiSettings>>({});
  const [open, setOpen] = useState<string | null>(HELP[0].q);

  const value = <K extends keyof UiSettings>(key: K): UiSettings[K] | "" =>
    (draft[key] ?? settings?.[key] ?? "") as UiSettings[K] | "";

  const set = <K extends keyof UiSettings>(key: K, next: UiSettings[K]) =>
    setDraft((current) => ({ ...current, [key]: next }));

  const dirty = Object.keys(draft).length > 0;

  return (
    <div className="page">
      <div className="page-head">
        <h2 className="page-title">设置与帮助</h2>
        {health ? <span className="badge">{health.version}</span> : null}
        {health ? (
          <span className="badge">
            <span className={`dot ${health.db_locked ? "warn" : "ok"}`} />
            {health.db_locked ? "DB 占用中" : "DB 空闲"}
          </span>
        ) : null}
      </div>

      <div className="grid-2">
        <div className="card">
          <div className="card-head">
            <TerminalSquare size={14} />
            <span className="card-title">CodeBuddy</span>
          </div>
          <label className="field">
            <span className="field-label">CLI 路径</span>
            <input
              className="input"
              value={String(value("codebuddy_cli_path"))}
              onChange={(event) => set("codebuddy_cli_path", event.target.value)}
              spellCheck={false}
            />
          </label>
          <label className="field">
            <span className="field-label">campus-lit 目录</span>
            <input
              className="input"
              value={String(value("campus_lit_dir"))}
              onChange={(event) => set("campus_lit_dir", event.target.value)}
              spellCheck={false}
            />
          </label>
          <label className="field">
            <span className="field-label">配置目录</span>
            <input
              className="input"
              value={String(value("codebuddy_config_dir"))}
              onChange={(event) => set("codebuddy_config_dir", event.target.value)}
              spellCheck={false}
            />
          </label>
        </div>

        <div className="card">
          <div className="card-head">
            <span className="card-title">界面</span>
          </div>
          <label className="field">
            <span className="field-label">Chrome 调试端口</span>
            <input
              className="input number"
              inputMode="numeric"
              value={String(value("campus_chrome_port"))}
              onChange={(event) =>
                set("campus_chrome_port", Number(event.target.value) || 0)
              }
            />
            <span className="field-hint">1024 – 65535</span>
          </label>
          <div className="field">
            <span className="field-label">终端停靠</span>
            <div className="seg">
              <button
                className={`seg-item${value("ui_terminal_dock") === "bottom" ? " is-active" : ""}`}
                onClick={() => set("ui_terminal_dock", "bottom")}
              >
                底部
              </button>
              <button
                className={`seg-item${value("ui_terminal_dock") === "right" ? " is-active" : ""}`}
                onClick={() => set("ui_terminal_dock", "right")}
              >
                右侧
              </button>
            </div>
          </div>
          <div className="status-line">
            <span className={`dot ${dirty ? "warn" : "ok"}`} />
            {status || (dirty ? "有未保存修改" : "已同步")}
          </div>
          <div className="toolbar">
            <button
              className="btn primary"
              disabled={busy || !dirty}
              onClick={() => {
                onSave(draft);
                setDraft({});
              }}
            >
              <Save size={13} /> 保存
            </button>
            <button className="btn" disabled={!dirty} onClick={() => setDraft({})}>
              撤销
            </button>
          </div>
        </div>
      </div>

      <div className="card">
        <div className="card-head">
          <span className="card-title">帮助</span>
          <span className="spacer" />
          <span className="badge">{HELP.length}</span>
        </div>
        <div className="help">
          {HELP.map((item) => {
            const isOpen = open === item.q;
            return (
              <div key={item.q} className={`help-item${isOpen ? " is-open" : ""}`}>
                <button className="help-q" onClick={() => setOpen(isOpen ? null : item.q)}>
                  <ChevronRight size={13} className="chev" />
                  {item.q}
                </button>
                {isOpen ? <div className="help-a">{item.a}</div> : null}
              </div>
            );
          })}
        </div>
      </div>

      {health ? (
        <div className="card tight">
          <div className="status-line">
            <span className="dot ok" />
            <span className="mono">{health.portable_root}</span>
            <span className="spacer" />
            <span className="mono">{health.python}</span>
          </div>
        </div>
      ) : null}
    </div>
  );
}
