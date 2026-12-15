/**
 * Wave 50B-2：输入暂存区（文件 / 路径 / 文件夹三选一）与文献库交接。
 *
 * 三种输入共用一个暂存区：选文件 / 选文件夹 / 贴多行路径都只是"换一种来源"。
 * 切换来源时清掉另外两种，因为一个发现任务只认一种输入；留着会让人以为会一起跑。
 */
import { useCallback, useEffect, useRef, useState } from "react";
import { ApiError, api } from "../../api";
import {
  MAX_STAGE_FILES,
  cleanPath,
  fileKey,
  hasDiscoverSuffix,
  looksLikePath,
  type T,
} from "./constants";

export interface DiscoverInputOptions {
  t: T;
  setError: (value: string) => void;
  setRunTone: (tone: "ok" | "warn") => void;
  setRunNotice: (value: string) => void;
  /** V3.6-W25：文献库交过来的一批本地 PDF 路径。 */
  handoff: { id: number; paths: string[] } | null;
  onHandoffConsumed?: () => void;
}

export function useDiscoverInput({
  t,
  setError,
  setRunTone,
  setRunNotice,
  handoff,
  onHandoffConsumed,
}: DiscoverInputOptions) {
  const [text, setText] = useState("");
  /* V3.5-W23：一次可以选多份文件、多个路径，或者一个文件夹（三选一）。
     混着选没有语义——后端每个任务只认一种输入，界面也就不假装能混。 */
  const [files, setFiles] = useState<File[]>([]);
  const [paths, setPaths] = useState<string[]>([]);
  const [folder, setFolder] = useState("");
  const [recursive, setRecursive] = useState(false);
  const [pathDraft, setPathDraft] = useState("");
  const [capNotice, setCapNotice] = useState("");
  const inputRef = useRef<HTMLInputElement | null>(null);

  const stageFiles = useCallback((incoming: File[]) => {
    setError("");
    setPaths([]);
    setFolder("");
    setCapNotice("");
    if (!incoming.length) return;
    setFiles((current) => {
      const known = new Set(current.map(fileKey));
      const accepted: File[] = [];
      let dropped = 0;
      for (const item of incoming) {
        const key = fileKey(item);
        if (known.has(key)) continue;
        /* V4.4-W35B：后缀不在 `DISCOVER_SUFFIXES` 里的直接不进暂存区——拖进来
           一堆图片/压缩包时，让用户看到"什么都没发生"比看到后端报错更糟。 */
        if (!hasDiscoverSuffix(item.name)) continue;
        if (current.length + accepted.length >= MAX_STAGE_FILES) {
          dropped += 1;
          continue;
        }
        known.add(key);
        accepted.push(item);
      }
      if (dropped) {
        setCapNotice(t("最多 {n} 个文件，已忽略多出的 {m} 个", {
          n: MAX_STAGE_FILES,
          m: dropped,
        }));
      }
      return accepted.length ? [...current, ...accepted] : current;
    });
  }, [t]);

  const stagePaths = useCallback((incoming: string[]) => {
    const cleaned = incoming.map(cleanPath).filter(Boolean);
    if (!cleaned.length) return;
    setError("");
    setFiles([]);
    setFolder("");
    setCapNotice("");
    setPaths((current) => {
      const merged = [...current];
      let dropped = 0;
      for (const item of cleaned) {
        if (merged.includes(item)) continue;
        if (merged.length >= MAX_STAGE_FILES) {
          dropped += 1;
          continue;
        }
        merged.push(item);
      }
      if (dropped) {
        setCapNotice(t("最多 {n} 个文件，已忽略多出的 {m} 个", {
          n: MAX_STAGE_FILES,
          m: dropped,
        }));
      }
      return merged;
    });
  }, [t]);

  const stageFolder = useCallback((path: string) => {
    const value = cleanPath(path);
    if (!value) return;
    setError("");
    setFiles([]);
    setPaths([]);
    setFolder(value);
    setRecursive(false);
    setCapNotice("");
  }, []);

  /* V3.6-W25：文献库交过来的一批 PDF。
   *
   * 只做两件事：把它们放进暂存区（复用 `stagePaths`，所以去重、50 条上限、超限
   * 提示全都与手工粘贴一致），然后**立刻清掉交接令牌**。清令牌是重点——不清的话
   * 用户下次切回发现页会看到暂存区被"重放"成旧选择，而他本人什么都没做。
   */
  useEffect(() => {
    if (!handoff || !handoff.paths.length) return;
    stagePaths(handoff.paths);
    setRunTone("ok");
    setRunNotice(t("已接收文献库的 {n} 个 PDF，点「解析」开始", { n: handoff.paths.length }));
    onHandoffConsumed?.();
  }, [handoff, stagePaths, onHandoffConsumed, t]);

  const removeFile = (index: number) => {
    setFiles((current) => current.filter((_item, position) => position !== index));
    setCapNotice("");
  };

  const removePath = (index: number) => {
    setPaths((current) => current.filter((_item, position) => position !== index));
    setCapNotice("");
  };

  const pickFolder = useCallback(async () => {
    try {
      const payload = await api.pickFolder(folder || undefined);
      if (payload?.cancelled) return;
      if (payload?.path) stageFolder(payload.path);
    } catch (caught) {
      setError(caught instanceof ApiError ? `${caught.code} ${caught.message}` : t("无法打开文件夹选择框"));
    }
  }, [folder, stageFolder, t]);

  const commitPathDraft = useCallback(() => {
    const lines = pathDraft.split(/[\r\n]+/).map(cleanPath).filter(Boolean);
    if (!lines.length) return;
    stagePaths(lines);
    setPathDraft("");
  }, [pathDraft, stagePaths]);

  /** One icon, three inputs: local paths are staged, everything else (DOI list,
      citation, JSON batch) is appended to the text area. */
  const pasteClipboard = useCallback(async () => {
    let raw = "";
    try {
      raw = (await navigator.clipboard.readText()) ?? "";
    } catch {
      setError(t("无法读取剪贴板，请直接粘贴到下方输入框"));
      return;
    }
    const value = raw.trim();
    if (!value) {
      setError(t("剪贴板是空的"));
      return;
    }
    const lines = value.split(/[\r\n]+/).map(cleanPath).filter(Boolean);
    if (lines.length && lines.every(looksLikePath)) {
      stagePaths(lines);
      return;
    }
    setFiles([]);
    setPaths([]);
    setFolder("");
    setText((current) => (current.trim() ? `${current.trim()}\n${value}` : value));
    setError("");
  }, [stagePaths]);

  const stagedCount = files.length + paths.length + (folder ? 1 : 0);
  const hasLocalInput = stagedCount > 0;

  return {
    text,
    setText,
    files,
    setFiles,
    paths,
    setPaths,
    folder,
    setFolder,
    recursive,
    setRecursive,
    pathDraft,
    setPathDraft,
    capNotice,
    setCapNotice,
    inputRef,
    stageFiles,
    stagePaths,
    stageFolder,
    removeFile,
    removePath,
    pickFolder,
    commitPathDraft,
    pasteClipboard,
    stagedCount,
    hasLocalInput,
  };
}
