import { useEffect, useMemo, useState } from "react";
import type { ReactNode } from "react";
import {
  ArrowLeft,
  ChevronRight,
  CircleHelp,
  KeyRound,
  Palette,
  Save,
  SlidersHorizontal,
} from "lucide-react";
import SettingsSources from "./SettingsSources";
import ThemePage from "./ThemePage";
import type {
  Health,
  SettingsSection,
  ThemesPayload,
  UiSettings,
} from "../types";

interface Props {
  section: SettingsSection;
  onSection: (section: SettingsSection) => void;
  onClose: () => void;
  themes: ThemesPayload | null;
  systemDark: boolean;
  settings: UiSettings | null;
  health: Health | null;
  busy: boolean;
  status: string;
  onSelectTheme: (id: string) => void;
  onReloadThemes: () => void;
  onTemplate: () => void;
  onOpenDir: () => void;
  onSave: (patch: Partial<UiSettings>) => void;
  onNotice: (text: string) => void;
  onBusy: (busy: boolean) => void;
}

const SECTIONS: Array<{ id: SettingsSection; label: string; icon: typeof Palette }> = [
  { id: "appearance", label: "外观", icon: Palette },
  { id: "general", label: "常规与终端", icon: SlidersHorizontal },
  { id: "sources", label: "数据源与密钥", icon: KeyRound },
  { id: "help", label: "帮助与关于", icon: CircleHelp },
];

const HELP: Array<{ q: string; a: ReactNode }> = [
  {
    q: "从解析到归档",
    a: (
      <>
        「发现与导入」选择文件或粘贴 DOI / 引文 → 解析 → 勾选<b>已确认且有 DOI</b> 的行
        → 送入下载队列；「下载与补齐」选目标库后开始。Stage-2 是真实下载 + 双重校验，
        只有通过校验的 PDF 才会由 <code>archive_verified</code> 写入 SUCCESS。
      </>
    ),
  },
  {
    q: "批量下载为什么跳过了",
    a: (
      <>
        目标库已有完好文件时零网络短路；其它学科库已有同一 DOI 时会跨库复制（源库只读）。
        这两种都不会再花一次下载配额，计数里分别是「本库复用」「跨库复用」。
      </>
    ),
  },
  {
    q: "Stage-3 校园网补齐",
    a: (
      <>
        Stage-2 拿不到的条目会进未完成清单。<b>启动 Chrome</b> → <b>导出清单</b> →
        <b>一键校园网补齐</b> 会把提示词送进底部终端；在 Chrome 里存到
        <code>staging_browser</code>，文件名用清单里的 suggested_filename，最后点
        <b>批量校验归档</b>。单页预览默认拒收（<code>E_SINGLE_PAGE_PREVIEW</code>）。
      </>
    ),
  },
  {
    q: "终端与快捷键",
    a: (
      <>
        <span className="kbd">Ctrl</span> + <span className="kbd">`</span> 显示或隐藏终端；
        右上角可切换底部 / 右侧停靠，拖动边缘改宽高（两种停靠各自记忆尺寸）。
        标签内是真实 ConPTY，CodeBuddy 与 PowerShell 互不影响。
      </>
    ),
  },
  {
    q: "数据库锁",
    a: (
      <>
        界面只在单次请求内占用 <code>.litman.lock</code>；Stage-2 跑批期间独占，
        跑完 / 暂停 / 异常后立即释放，因此终端里随时可以执行
        <code>export</code> 或 <code>manual-import</code>。跑批期间的只读请求会快速
        返回 <code>E_DB_LOCKED</code>，界面改用实时进度流。
      </>
    ),
  },
  {
    q: "文献库两阶段审批（ADR-0003）",
    a: (
      <>
        「文献库」里的「去重计划 / 整理计划」只生成只读计划，不动任何文件；核对动作
        列表并勾选确认后，才记录一次性审批并执行。计划文件单次有效，执行后立即删除，
        没有 <code>--yes</code> 式的一键直删。
      </>
    ),
  },
  {
    q: "双重校验报告",
    a: (
      <>
        「待核实与报告」右侧面板是<b>技术校验</b>（页数、文本层、扫描版、异常、哈希）
        与<b>身份校验</b>（匹配层、标题相似度、作者/年份命中）的双重证据；还没跑过
        校验的条目显示占位，不编造结论。
      </>
    ),
  },
  {
    q: "数据源与密钥",
    a: (
      <>
        来源页只显示环境变量<b>名称</b>与「已配置 / 缺失」，<b>不显示任何密钥原值</b>，
        也不写进 <code>settings.json</code>。启用条件 = 开关打开且必需变量齐全；
        <code>scihub</code> 是策略占位，永久锁定；代理地址不允许内嵌账号密码。
      </>
    ),
  },
  {
    q: "主题插件",
    a: (
      <>
        在 <code>&lt;便携根&gt;\themes\&lt;id&gt;\</code> 放 <code>theme.json</code> 与可选的
        <code>theme.css</code>，回到「外观」点「热重载」。含 <code>@import</code> 或外链
        <code>url()</code> 的包会被拒绝并显示错误码，不会被执行。
      </>
    ),
  },
  {
    q: "启动方式",
    a: (
      <>
        <code>litman ui</code> 打开 WebView2 窗口；<code>litman ui --browser</code> 用
        Edge/Chrome 应用窗口；<code>--portable-root</code> 指定便携根，
        <code>--web-dir</code> 指定前端构建目录。
      </>
    ),
  },
];

export default function SettingsShell(props: Props) {
  const {
    section, onSection, onClose, themes, systemDark, settings, health,
    busy, status, onSelectTheme, onReloadThemes, onTemplate, onOpenDir, onSave,
    onNotice, onBusy,
  } = props;

  const [draft, setDraft] = useState<Partial<UiSettings>>({});
  const [openHelp, setOpenHelp] = useState<string | null>(HELP[0].q);

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.preventDefault();
        onClose();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  const value = <K extends keyof UiSettings>(key: K): UiSettings[K] | "" =>
    (draft[key] ?? settings?.[key] ?? "") as UiSettings[K] | "";

  const set = <K extends keyof UiSettings>(key: K, next: UiSettings[K]) =>
    setDraft((current) => ({ ...current, [key]: next }));

  const dirty = Object.keys(draft).length > 0;
  const title = useMemo(
    () => SECTIONS.find((item) => item.id === section)?.label ?? "设置",
    [section],
  );

  return (
    <div className="settings-shell" role="dialog" aria-label="设置">
      <aside className="nav settings-nav">
        <div className="nav-head">
          <button className="nav-back" title="返回 (Esc)" onClick={onClose}>
            <ArrowLeft size={15} />
          </button>
          <span className="nav-wordmark">设置</span>
        </div>
        <div className="nav-items">
          {SECTIONS.map((item) => {
            const Icon = item.icon;
            return (
              <button
                key={item.id}
                className={`nav-item${section === item.id ? " is-active" : ""}`}
                onClick={() => onSection(item.id)}
                title={item.label}
              >
                <Icon size={16} />
                <span className="nav-label">{item.label}</span>
              </button>
            );
          })}
        </div>
        <div className="nav-foot">
          <span className={`dot ${health?.db_locked ? "warn" : "ok"}`} />
          <span className="nav-foot-text">{health?.version ?? "—"}</span>
        </div>
      </aside>

      <div className="settings-body">
        <header className="topbar settings-topbar">
          <span className="topbar-title">{title}</span>
          <span className="spacer" />
          {section === "general" ? (
            <>
              <span className={`dot ${dirty ? "warn" : "ok"}`} />
              <span className="hint-inline">
                {status || (dirty ? "未保存" : "已同步")}
              </span>
              <button className="btn" disabled={!dirty} onClick={() => setDraft({})}>
                撤销
              </button>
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
            </>
          ) : null}
        </header>

        <div className="settings-content">
          {section === "appearance" ? (
            <ThemePage
              payload={themes}
              systemDark={systemDark}
              busy={busy}
              status={status}
              onSelect={onSelectTheme}
              onReload={onReloadThemes}
              onTemplate={onTemplate}
              onOpenDir={onOpenDir}
            />
          ) : null}

          {section === "general" ? (
            <div className="page">
              <div className="grid-2">
                <div className="card">
                  <div className="card-head">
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
                    <span className="card-title">终端</span>
                  </div>
                  <div className="field">
                    <span className="field-label">停靠位置</span>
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
                    <span className="field-hint">1024 – 65535 · 仅本机</span>
                  </label>
                </div>
              </div>
            </div>
          ) : null}

          {section === "sources" ? (
            <SettingsSources onNotice={onNotice} onBusy={onBusy} />
          ) : null}

          {section === "help" ? (
            <div className="page">
              <div className="card">
                <div className="card-head">
                  <span className="card-title">帮助</span>
                  <span className="spacer" />
                  <span className="badge">{HELP.length}</span>
                </div>
                <div className="help">
                  {HELP.map((item) => {
                    const isOpen = openHelp === item.q;
                    return (
                      <div key={item.q} className={`help-item${isOpen ? " is-open" : ""}`}>
                        <button
                          className="help-q"
                          onClick={() => setOpenHelp(isOpen ? null : item.q)}
                        >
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
                    <span className={`dot ${health.db_locked ? "warn" : "ok"}`} />
                    <span className="mono ellip" title={health.portable_root}>
                      {health.portable_root}
                    </span>
                    <span className="spacer" />
                    <span className="badge">{health.version}</span>
                    <span className="badge mono">Py {health.python}</span>
                    <span className="badge">{health.db_locked ? "DB 占用" : "DB 空闲"}</span>
                  </div>
                </div>
              ) : null}
            </div>
          ) : null}
        </div>
      </div>
    </div>
  );
}
