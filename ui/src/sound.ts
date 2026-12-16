/**
 * V4.0 Wave 26：微交互音效引擎（零音频资源，纯 Web Audio 合成）。
 *
 * 为什么不用 wav/mp3：便携版是一个单文件 EXE，任何几十 kB 的音频资源都要被
 * 塞进安装包、被 Content-Security-Policy 放行、被用户问"这是什么文件"。而
 * Fluent 2 需要的只是几个 20–120 ms 的包络，用 `OscillatorNode` + `GainNode`
 * 现场合成即可——体积 0 字节，换主题也不用换资源。
 *
 * 三条硬约束：
 *
 * 1. **绝不自动出声**：`AudioContext` 只在第一次用户交互后才创建（浏览器要求
 *    用户手势），`playSound()` 在没有 context 时是静默 no-op。
 * 2. **绝不抛异常**：headless / jsdom / 老 WebView 里 `AudioContext` 可能不存在，
 *    也可能 `resume()` 被拒绝。音效是装饰，装饰不能打断业务流程。
 * 3. **绝不给悬停和键盘打字配音**：那是最快让用户关掉音效的方式。
 *
 * 音量与开关由 `App.tsx` 在设置加载/保存时通过 `configureSound()` 推入，
 * 与 `document.documentElement.dataset.motion` 是同一个装饰层。
 */

export type SoundKind = "tap" | "toggle" | "expand" | "success" | "warn" | "done";

export interface SoundConfig {
  enabled: boolean;
  /** 0.0–1.0，与 `ui_sound_volume` 同一个口径。 */
  volume: number;
}

const DEFAULT_CONFIG: SoundConfig = { enabled: true, volume: 0.35 };

let config: SoundConfig = { ...DEFAULT_CONFIG };
let context: AudioContext | null = null;
let master: GainNode | null = null;
/** 上一次播放的时间戳：连点时做最小间隔，避免"机关枪"式叠音。 */
let lastAt = 0;

type AudioContextCtor = new () => AudioContext;

function audioContextCtor(): AudioContextCtor | null {
  if (typeof window === "undefined") return null;
  const scope = window as unknown as {
    AudioContext?: AudioContextCtor;
    webkitAudioContext?: AudioContextCtor;
  };
  return scope.AudioContext ?? scope.webkitAudioContext ?? null;
}

/** 只有真的能出声时才建图；任何一步失败都退化成"永久静音"。 */
function ensureContext(): AudioContext | null {
  if (context) return context;
  const Ctor = audioContextCtor();
  if (!Ctor) return null;
  try {
    context = new Ctor();
    master = context.createGain();
    master.gain.value = config.volume;
    master.connect(context.destination);
  } catch {
    context = null;
    master = null;
  }
  return context;
}

/** 设置加载/保存时同步；`volume` 越界一律钳制，与后端 normalizer 同一口径。 */
export function configureSound(next: Partial<SoundConfig>): void {
  const enabled = next.enabled ?? config.enabled;
  const raw = next.volume ?? config.volume;
  const volume = Number.isFinite(raw) ? Math.min(1, Math.max(0, raw)) : config.volume;
  config = { enabled: Boolean(enabled), volume: Math.round(volume * 100) / 100 };
  if (master && context) {
    try {
      // 短斜坡而不是直接赋值：直接赋值会在正在响的音上产生"咔"声。
      master.gain.setTargetAtTime(config.volume, context.currentTime, 0.01);
    } catch {
      /* 音频图已关闭：下次播放会重新建 */
    }
  }
}

/** 供设置页「试听」与测试使用：当前生效的配置（只读副本）。 */
export function soundConfig(): SoundConfig {
  return { ...config };
}

interface Note {
  /** 起始频率（Hz）。 */
  from: number;
  /** 结束频率；省略即恒定音高。 */
  to?: number;
  /** 相对起点的延迟（秒）。 */
  at: number;
  /** 时长（秒）。 */
  dur: number;
  /** 峰值增益（再乘 master 音量）。 */
  gain: number;
  type: OscillatorType;
}

/**
 * 五种音色的配方。全部短、闷、低音量——目标是"手感"，不是"提示音"。
 */
const RECIPES: Record<SoundKind, Note[]> = {
  // 极短的一记轻叩：滤波三角波，18ms 衰减完。主按钮、分段切换、菜单选择。
  tap: [{ from: 1180, to: 880, at: 0, dur: 0.018, gain: 0.5, type: "triangle" }],
  // 两段式开关声：先高后低，共 28ms。复选、开关、多选模式。
  toggle: [
    { from: 720, at: 0, dur: 0.012, gain: 0.34, type: "triangle" },
    { from: 1080, at: 0.012, dur: 0.016, gain: 0.3, type: "triangle" },
  ],
  // 向上的气声：45ms 的滑音，很轻。弹层 / 折叠条展开。
  expand: [{ from: 420, to: 780, at: 0, dur: 0.045, gain: 0.26, type: "sine" }],
  // 温暖的两音五度：120ms，解析完成、裁决应用、归档成功。
  success: [
    { from: 587.33, at: 0, dur: 0.075, gain: 0.3, type: "sine" },
    { from: 880, at: 0.06, dur: 0.08, gain: 0.26, type: "sine" },
  ],
  // Wave 55：检索 / 导入完成音——与 `success` 同一配方，供检索链路按语义调用。
  done: [
    { from: 587.33, at: 0, dur: 0.075, gain: 0.3, type: "sine" },
    { from: 880, at: 0.06, dur: 0.08, gain: 0.26, type: "sine" },
  ],
  // 低沉的双脉冲：90ms，出错 / 限流 / 被拦。
  warn: [
    { from: 196, at: 0, dur: 0.045, gain: 0.32, type: "sine" },
    { from: 165, at: 0.045, dur: 0.05, gain: 0.28, type: "sine" },
  ],
};

/**
 * 播放一个微交互音。
 *
 * 关掉、音量为 0、没有 `AudioContext`、或者距离上一声不到 24 ms 时直接返回。
 * 永不抛异常，永不返回 Promise——调用点不需要 `await`，也不需要 `try`。
 */
export function playSound(kind: SoundKind): void {
  if (!config.enabled || config.volume <= 0) return;
  const notes = RECIPES[kind];
  if (!notes) return;
  const ctx = ensureContext();
  if (!ctx || !master) return;
  const now = Date.now();
  if (now - lastAt < 24) return;
  lastAt = now;
  try {
    // 自动播放策略：第一次用户手势前 context 是 suspended，resume 一下即可。
    if (ctx.state === "suspended") void ctx.resume();
    const start = ctx.currentTime + 0.001;
    for (const note of notes) {
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      const begin = start + note.at;
      const end = begin + note.dur;
      osc.type = note.type;
      osc.frequency.setValueAtTime(note.from, begin);
      if (note.to && note.to !== note.from) {
        // 指数滑音听起来比线性自然；目标频率必须为正。
        osc.frequency.exponentialRampToValueAtTime(Math.max(1, note.to), end);
      }
      // 6ms 起音 + 指数收尾：没有硬边的"咔"，也没有长尾巴。
      gain.gain.setValueAtTime(0.0001, begin);
      gain.gain.exponentialRampToValueAtTime(Math.max(0.0002, note.gain), begin + 0.006);
      gain.gain.exponentialRampToValueAtTime(0.0001, end);
      osc.connect(gain);
      gain.connect(master);
      osc.start(begin);
      osc.stop(end + 0.01);
    }
  } catch {
    /* 音频图异常绝不能冒泡到 React 事件处理器里 */
  }
}

/** 关掉页面时释放音频图（不影响已经排队的短音，它们会自然结束）。 */
export function disposeSound(): void {
  try {
    void context?.close();
  } catch {
    /* ignore */
  }
  context = null;
  master = null;
}
