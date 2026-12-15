import {
  createContext,
  useCallback,
  useContext,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { LayoutGrid, RotateCcw, SlidersHorizontal } from "lucide-react";
import type { GridPreset } from "./ModuleGrid";
import PopoverMenu, { type PopoverEntry } from "./PopoverMenu";
import { useT } from "../i18n";

/**
 * V4.0.1（Wave 28）：四页共用的「⊞ 布局」入口。
 *
 * 存在的唯一理由是**一致性**。Wave 27 之后布局预设的入口散成三种：发现页与报告页
 * 在命令条末尾放了一个光秃秃的 `⊞` 图标，文献库与下载页把它塞进「管理 ▾」/「更多
 * 工具 ▾」。用户的实际反馈是"另外两页的布局按钮被删了"——一个入口如果要在两个不同
 * 的弹层里找，它就等于不存在。
 *
 * 所以这里改成：页面把「预设清单 + 当前预设 + 切换函数」注册进来，顶栏在**同一个
 * 位置**画同一个按钮。切页时按钮自动换成那一页的预设，切换仍然走
 * `ModuleGrid.choosePreset()` 这唯一一条实现路径，持久化与拖拽编辑一字未改。
 */
export interface LayoutSlot {
  /** 与 `App.tsx` 的 `NavId` 同名：discover / download / library / review。 */
  page: string;
  presets: GridPreset[];
  presetId: string;
  /** 走网格自己的 `choosePreset`，页面不自己拼布局。 */
  choose: (id: string) => void;
  /**
   * V4.3.2-W47B：进入网格的拖拽/缩放编辑态。
   *
   * Wave 28 开了 `hideBar` 之后，`.grid-bar` 里的「自定义布局」项随工具条一起消失，
   * 页面又只把 `choose` 登记上来——用户再也进不了编辑态。声明成可选是为了不破坏
   * 任何还没接上的注册方（缺它就少画那一项，而不是报错）。
   */
  edit?: () => void;
}

interface RegisteredSlot extends LayoutSlot {
  signature: string;
}

interface RegistryValue {
  entries: Record<string, RegisteredSlot>;
  register: (slot: LayoutSlot) => void;
  unregister: (page: string) => void;
}

const LayoutRegistryContext = createContext<RegistryValue | null>(null);

function signatureOf(slot: LayoutSlot): string {
  // V4.3.2-W47B：`edit` 也要进签名——页面补上它之后登记内容变了，但签名不变
  // 就会走"已有条目直接返回"，顶栏永远拿不到新的那份。
  return `${slot.presetId}|${slot.edit ? "1" : "0"}|${slot.presets.map((preset) => `${preset.id}:${preset.label}`).join(",")}`;
}

export function LayoutRegistryProvider({ children }: { children: ReactNode }) {
  const [entries, setEntries] = useState<Record<string, RegisteredSlot>>({});

  /* 两个回调必须**稳定**：页面里的 effect 依赖它们，一旦身份变化就会反复
     注册 / 注销，把整棵树搅成一场风暴。 */
  const register = useCallback((slot: LayoutSlot) => {
    const signature = signatureOf(slot);
    setEntries((current) => {
      const existing = current[slot.page];
      if (existing && existing.signature === signature) return current;
      return { ...current, [slot.page]: { ...slot, signature } };
    });
  }, []);

  const unregister = useCallback((page: string) => {
    setEntries((current) => {
      if (!(page in current)) return current;
      const next = { ...current };
      delete next[page];
      return next;
    });
  }, []);

  const value = useMemo(
    () => ({ entries, register, unregister }),
    [entries, register, unregister],
  );

  return (
    <LayoutRegistryContext.Provider value={value}>
      {children}
    </LayoutRegistryContext.Provider>
  );
}

/**
 * 页面把自己的布局能力登记给顶栏。
 *
 * 依赖只有 `page` / `presetId`：`presets` 与 `choose` 每次渲染都是新引用，放进依赖
 * 数组会让 effect 每帧重跑；它们通过 ref 读最新的那一份，登记的内容却不会跟着抖。
 */
export function useLayoutSlot(slot: LayoutSlot): void {
  const registry = useContext(LayoutRegistryContext);
  const latest = useRef(slot);
  latest.current = slot;
  const { page, presetId } = slot;
  const register = registry?.register;
  const unregister = registry?.unregister;
  useLayoutEffect(() => {
    if (!register || !unregister) return undefined;
    register({ ...latest.current, presetId });
    return () => unregister(page);
  }, [register, unregister, page, presetId]);
}

/**
 * 顶栏右侧那个「⊞ 布局」。四页共用同一个组件、同一个位置、同一个外观。
 *
 * 顶栏是唯一在四页上都**一模一样**的位置：不挤窄分栏（发现页左卡只有 5 列宽）、
 * 不与任何页面自己的命令条抢宽度，也天然遵守 Single-Header Law（它不是标题）。
 */
export function LayoutMenu({ page }: { page: string }) {
  const t = useT();
  const registry = useContext(LayoutRegistryContext);
  const slot = registry?.entries[page];
  const items: PopoverEntry[] = useMemo(() => {
    if (!slot) return [];
    const presets: PopoverEntry[] = slot.presets.map((preset) => ({
      id: `layout-${preset.id}`,
      label: preset.label,
      icon: <LayoutGrid size={13} />,
      hint: preset.hint,
      checked: slot.presetId === preset.id,
      onSelect: () => slot.choose(preset.id),
    }));
    const custom: PopoverEntry[] = slot.edit
      ? [
          /* V4.3.2-W47B：恢复编辑态入口。`hideBar` 之后 `.grid-bar` 不渲染，
             这一项是用户唯一能进拖拽/缩放编辑态的地方。 */
          { id: "layout-sep-custom", divider: true },
          {
            id: "layout-custom",
            label: t("自定义布局"),
            icon: <SlidersHorizontal size={13} />,
            hint: t("调整大小与顺序"),
            checked: slot.presetId === "custom",
            onSelect: () => slot.edit?.(),
          },
        ]
      : [];
    const reset: PopoverEntry[] = [
      { id: "layout-sep", divider: true },
      {
        id: "layout-reset",
        label: t("重置布局"),
        icon: <RotateCcw size={13} />,
        // V4.3.2-W47B：`custom` 也算"偏离默认"，否则拖乱了没法一键回正。
        disabled: !slot.presets.length || slot.presetId === slot.presets[0].id,
        onSelect: () => {
          const first = slot.presets[0];
          if (first) slot.choose(first.id);
        },
      },
    ];
    return [...presets, ...custom, ...reset];
  }, [slot, t]);

  // 页面还没挂载完（首帧）就什么都不画：按钮不会指向一个不存在的网格。
  if (!slot || !items.length) return null;

  return (
    <PopoverMenu
      label={t("布局")}
      trigger={<><LayoutGrid size={14} /> {t("布局")}</>}
      items={items}
      width={250}
      align="end"
    />
  );
}
