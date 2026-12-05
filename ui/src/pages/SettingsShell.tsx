import { useEffect, useMemo, useState } from "react";
import type { ReactNode } from "react";
import {
  ArrowLeft,
  Bell,
  ChevronRight,
  CircleHelp,
  KeyRound,
  Palette,
  Save,
  SlidersHorizontal,
} from "lucide-react";
import { api } from "../api";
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
    q: "三步快速上手",
    a: (
      <>
        <b>① 导入清单</b>：在「发现与导入」把路径粘进上方路径框、点剪贴板图标，或把 PDF 拖进卡片；
        也可以粘贴 DOI、引文后点「解析」。<b>② 开始下载</b>：到「下载与补齐」选好目标文献库，
        勾选已确认的条目，点开始。<b>③ 查看结果</b>：到「文献库」搜索，或直接打开 PDF。
      </>
    ),
  },
  {
    q: "为什么有些文献会自动跳过下载？",
    a: (
      <>
        目标库里已经有同一篇文献的完好文件时，会直接复用，不再联网；别的学科库里有同一篇时，
        会从那边复制一份过来（原来的库只读，不会被改动）。这样既省流量，也不重复占用下载配额，
        计数里分别显示「本库复用」和「跨库复用」。
      </>
    ),
  },
  {
    q: "免费渠道下不到怎么办？",
    a: (
      <>
        没下到的条目会按<b>出版商分组</b>整理好：Springer、Nature、IEEE 这类一般不会拦人的排在前面，
        Wiley、Elsevier 这类常要登录的排在后面。点「启动 Chrome」打开专属浏览器，用校园网登录后
        点「一键补齐」，剩下的交给终端自动跑。
        <br />
        <br />
        跑到需要登录、同意条款或人机验证的条目时，它会<b>自动跳过</b>这一家、继续处理其它出版商，
        并在 Windows 右下角弹一条提醒（也可以从「待核实与报告」的琥珀色提示条看到）。
        想接着手工处理就点<b>「置顶 Chrome」</b>，把专属浏览器窗口拉到最前面自己点两下，
        处理完回来点「已处理」即可。全部跑完点「批量校验归档」。只有 1 页的残缺预览会被自动拦下，
        不算完成。
      </>
    ),
  },
  {
    q: "文献库浏览与安全整理",
    a: (
      <>
        「已入库」可以按 DOI、标题、作者、年份或文件名秒搜；「目录浏览」像资源管理器一样逐层进入
        文件夹，点文件名直接打开 PDF，点文件夹右侧的小图标在资源管理器中打开该文件夹。
        去重和整理永远是<b>先生成计划 → 看清每一条动作 → 勾选确认 → 才执行</b>，
        绝不会悄悄删掉你的文件。
      </>
    ),
  },
  {
    q: "看懂核对结果与导出报告",
    a: (
      <>
        每篇下载完的文献都会自动核对两件事：PDF 本身是否完整（页数、有没有文字层、是不是扫描件），
        以及标题、作者、年份是否对得上。结果在「待核实与报告」右侧面板，可随时导出
        CSV / JSON / TXT 或未完成清单，方便留档或交给别人复查。
      </>
    ),
  },
  {
    q: "数据源与 API 密钥怎么配置？",
    a: (
      <>
        一部分免费来源开箱即用，不需要任何配置；需要 Key 的来源（如 Unpaywall、Wiley、Elsevier）
        请把 Key 设为系统环境变量，回到这一页点右上角刷新即可识别。密钥<b>只显示名称和是否已配置</b>，
        不显示原值，也不会写进配置文件。Elsevier 只有个人 Key 时只能拿到单页预览，还需要机构 Token。
        Sci-Hub 按策略永久不可用。
      </>
    ),
  },
  {
    q: "内置终端与快捷键",
    a: (
      <>
        <span className="kbd">Ctrl</span> + <span className="kbd">`</span> 开关终端；
        右上角可切换停靠在底部或右侧，拖动边缘调整宽高。多标签里可以同时运行 CodeBuddy 与
        PowerShell，互不影响。
      </>
    ),
  },
  {
    q: "外观与自定义主题插件",
    a: (
      <>
        外观可选跟随系统 / 浅色 / 深色。想自己配色，把主题文件夹放进便携目录的
        <code>themes</code> 下（一个 <code>theme.json</code> 加可选的 <code>theme.css</code>），
        回到「外观」点「热重载」即可生效，不用重启。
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
  const [notifyBusy, setNotifyBusy] = useState(false);
  const [notifyStatus, setNotifyStatus] = useState("");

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

  const testNotify = async () => {
    setNotifyBusy(true);
    setNotifyStatus("");
    try {
      await api.post("/api/stage3/notify", {
        title: "需要人工处理 · Wiley（测试）",
        message: "Wiley 弹出了人机验证，是否回到页面完成验证？",
        kind: "human_action",
      });
      setNotifyStatus("已发送，请看右下角");
    } catch {
      setNotifyStatus("发送失败");
    } finally {
      setNotifyBusy(false);
      window.setTimeout(() => setNotifyStatus(""), 5000);
    }
  };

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
              <div className="settings-grid">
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

                  <div className="field">
                    <span className="field-label">Stage-3 桌面提醒</span>
                    <div className="field-row">
                      <button
                        className={`switch${
                          value("ui_stage3_notifications") !== false ? " is-on" : ""
                        }`}
                        role="switch"
                        aria-checked={value("ui_stage3_notifications") !== false}
                        title="需要人工处理时在 Windows 右下角弹提醒"
                        onClick={() =>
                          set(
                            "ui_stage3_notifications",
                            value("ui_stage3_notifications") === false,
                          )
                        }
                      >
                        <span className="knob" />
                      </button>
                      <span className="hint-inline">
                        {value("ui_stage3_notifications") !== false ? "已开启" : "已关闭"}
                      </span>
                      <span className="spacer" />
                      <button
                        className="btn"
                        disabled={notifyBusy}
                        onClick={() => void testNotify()}
                      >
                        <Bell size={13} /> 测试提醒
                      </button>
                      {notifyStatus ? (
                        <span className="hint-inline">{notifyStatus}</span>
                      ) : null}
                    </div>
                    <span className="field-hint">
                      需要登录或人机验证时会自动跳过该出版商，并在右下角提醒（不会抢焦点）
                    </span>
                  </div>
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
