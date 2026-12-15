/**
 * Wave 50B-2：GROBID 的探测、轮询与自动启动。
 *
 * 这一段原本夹在输入卡的状态堆里，但它的输入只有 `useGrobid` / `offline` 两个开关
 * 和一个 `setError`，输出只有三个派生量——把它搬出来不会改变任何时序。
 */
import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "../../api";
import type { GrobidStatus } from "../../types";

export interface DiscoverGrobidOptions {
  useGrobid: boolean;
  offline: boolean;
  setError: (value: string) => void;
}

export interface DiscoverGrobid {
  grobidStatus: GrobidStatus | null;
  grobidStarting: boolean;
  probeGrobid: () => Promise<GrobidStatus | null>;
  startGrobidManually: () => Promise<void>;
  grobidDot: string;
  grobidOffline: boolean;
  grobidWarming: boolean;
}

export function useDiscoverGrobid({
  useGrobid,
  offline,
  setError,
}: DiscoverGrobidOptions): DiscoverGrobid {
  /* V3.1 Wave 8：GROBID 的实时状态。开着开关却连不上服务，是这一页最常见的
     "为什么解析不出 PDF 字段"——所以状态要直接摆在开关旁边。 */
  const [grobidStatus, setGrobidStatus] = useState<GrobidStatus | null>(null);
  const [grobidStarting, setGrobidStarting] = useState(false);
  const autoStartRef = useRef(false);

  const probeGrobid = useCallback(async (): Promise<GrobidStatus | null> => {
    try {
      const next = await api.get<GrobidStatus>("/api/grobid/status");
      setGrobidStatus(next);
      return next;
    } catch {
      return null;
    }
  }, []);

  /* 开关一打开就探一次；关掉时不打扰（用户明确说了这一轮不用 GROBID）。 */
  useEffect(() => {
    if (useGrobid) void probeGrobid();
  }, [useGrobid, probeGrobid]);

  /* 服务真的起来了就把两个"进行中"标记复位，下次掉线还能再拉一次。 */
  useEffect(() => {
    if (grobidStatus?.available) {
      autoStartRef.current = false;
      setGrobidStarting(false);
    }
  }, [grobidStatus?.available]);

  /* 启动最多等 60 秒：轮询不能无限跑下去，否则一个永远起不来的脚本会让页面
     每秒发一次请求。 */
  useEffect(() => {
    if (!grobidStarting) return;
    const timer = window.setTimeout(() => setGrobidStarting(false), 60_000);
    return () => window.clearTimeout(timer);
  }, [grobidStarting]);

  useEffect(() => {
    if (!grobidStarting && !grobidStatus?.starting) return;
    if (grobidStatus?.available) return;
    const timer = window.setInterval(() => void probeGrobid(), 2000);
    return () => window.clearInterval(timer);
  }, [grobidStarting, grobidStatus?.starting, grobidStatus?.available, probeGrobid]);

  /* 自动启动：只在"本来可用 → 现在不可用"的这一次里触发一次（ref 闸门），
     否则每次状态刷新都会再 POST 一遍。
     必须配了启动脚本才动手：没有脚本时静默什么也不做，界面上给按钮。 */
  useEffect(() => {
    if (!useGrobid || offline) return;
    const status = grobidStatus;
    if (!status || status.available) return;
    if (!status.auto_start || !status.launch_configured) return;
    if (autoStartRef.current) return;
    autoStartRef.current = true;
    setGrobidStarting(true);
    void api
      .post<GrobidStatus>("/api/grobid/start", {})
      .then((next) => setGrobidStatus(next))
      .catch(() => {
        autoStartRef.current = false;
        setGrobidStarting(false);
      });
  }, [useGrobid, offline, grobidStatus]);

  const startGrobidManually = async () => {
    setGrobidStarting(true);
    try {
      const next = await api.post<GrobidStatus>("/api/grobid/start", {});
      setGrobidStatus(next);
    } catch (exc) {
      setGrobidStarting(false);
      setError(exc instanceof Error ? exc.message : String(exc));
    }
  };

  const grobidDot = !grobidStatus
    ? "dot"
    : grobidStatus.available
      ? "dot ok"
      : grobidStarting || grobidStatus.starting
        ? "dot warn"
        : "dot err";
  /* 只在"这一轮要用 GROBID"时提示不可用：用户勾了「离线」还说 GROBID 没开
     就是纯噪音。 */
  const grobidOffline = Boolean(
    useGrobid && !offline && grobidStatus && !grobidStatus.available,
  );
  const grobidWarming = Boolean(grobidStarting || grobidStatus?.starting);

  return {
    grobidStatus,
    grobidStarting,
    probeGrobid,
    startGrobidManually,
    grobidDot,
    grobidOffline,
    grobidWarming,
  };
}
