/**
 * Wave 50B-2：Agent hand-off 清单（V3.2-W16）。
 *
 * `literature-discovery` writes `staging_discovery/candidates.json`; we detect it
 * once on mount, and the user can pull it into this table with one click. Nothing
 * is imported behind their back — the file is only *detected*.
 */
import { useCallback, useEffect, useState } from "react";
import { ApiError, api } from "../../api";
import type { BibRecordDict, DiscoveryCandidatesPayload } from "../../types";
import type { T } from "./constants";

export interface DiscoverCandidatesOptions {
  t: T;
  onQueue: (records: BibRecordDict[]) => void;
  setRecords: (value: BibRecordDict[]) => void;
  setPristine: (value: BibRecordDict[]) => void;
  setSelected: (value: Set<number>) => void;
  setTier: (value: string) => void;
  setStatus: (value: "all" | "confirmed" | "review" | "not_found") => void;
  setQuery: (value: string) => void;
  setNote: (value: string) => void;
}

export function useDiscoverCandidates({
  t,
  onQueue,
  setRecords,
  setPristine,
  setSelected,
  setTier,
  setStatus,
  setQuery,
  setNote,
}: DiscoverCandidatesOptions) {
  const [candidates, setCandidates] = useState<DiscoveryCandidatesPayload | null>(null);
  const [candidateBusy, setCandidateBusy] = useState(false);
  const [candidateNotice, setCandidateNotice] = useState("");

  const checkCandidates = useCallback(async () => {
    setCandidateBusy(true);
    try {
      const payload = await api.discoveryCandidates();
      setCandidates(payload);
      setCandidateNotice(
        payload.found && payload.summary
          ? t("Agent 清单：{n} 篇（中文 {zh} / 英文 {en}，含 DOI {doi}）", {
              n: payload.summary.total,
              zh: payload.summary.zh_count,
              en: payload.summary.en_count,
              doi: payload.summary.with_doi,
            })
          : "",
      );
    } catch (caught) {
      // A missing file is not an error (found:false); a *parse* failure is, and
      // the server's code is what the user can act on.
      setCandidates(null);
      setCandidateNotice(
        caught instanceof ApiError ? `${caught.code} ${caught.message}` : t("清单解析失败"),
      );
    } finally {
      setCandidateBusy(false);
    }
  }, [t]);

  useEffect(() => {
    void checkCandidates();
  }, [checkCandidates]);

  const loadCandidates = useCallback(() => {
    const incoming = candidates?.records ?? [];
    if (!incoming.length) return;
    setRecords(incoming);
    setPristine(incoming);
    setSelected(new Set(incoming.map((_record, index) => index)));
    setTier("all");
    setStatus("all");
    setQuery("");
    setNote(t("已从清单载入 {n} 条", { n: incoming.length }));
    onQueue(incoming);
  }, [candidates, onQueue, t]);

  return { candidates, candidateBusy, candidateNotice, checkCandidates, loadCandidates };
}
