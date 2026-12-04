import { useCallback, useMemo, useRef, useState } from "react";
import {
  CheckCheck,
  Download,
  FileText,
  Filter,
  Search,
  Upload,
  X,
} from "lucide-react";
import { api } from "../api";
import type { BibRecordDict, DiscoverPayload } from "../types";

interface Props {
  onQueue: (records: BibRecordDict[]) => void;
}

type Status = "confirmed" | "review" | "not_found";

const STATUS_LABEL: Record<Status, string> = {
  confirmed: "已确认",
  review: "待核实",
  not_found: "未找到",
};

const STATUS_CLASS: Record<Status, string> = {
  confirmed: "badge ok",
  review: "badge warn",
  not_found: "badge",
};

export default function DiscoverPage({ onQueue }: Props) {
  const [text, setText] = useState("");
  const [file, setFile] = useState<File | null>(null);
  const [useGrobid, setUseGrobid] = useState(true);
  const [useLlm, setUseLlm] = useState(false);
  const [offline, setOffline] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [result, setResult] = useState<DiscoverPayload | null>(null);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [tier, setTier] = useState("all");
  const [query, setQuery] = useState("");
  const [dropping, setDropping] = useState(false);
  const inputRef = useRef<HTMLInputElement | null>(null);

  const pickFile = (next: File | null) => {
    setFile(next);
    setError("");
  };

  const parse = useCallback(async () => {
    if (!file && !text.trim()) {
      setError("请选择文件或粘贴内容");
      return;
    }
    setBusy(true);
    setError("");
    try {
      let payload: DiscoverPayload;
      if (file) {
        const form = new FormData();
        form.append("file", file);
        form.append("use_grobid", useGrobid ? "1" : "0");
        form.append("use_llm", useLlm ? "1" : "0");
        form.append("offline", offline ? "1" : "0");
        payload = await api.upload<DiscoverPayload>("/api/discover", form);
      } else {
        payload = await api.post<DiscoverPayload>("/api/discover", {
          text,
          use_grobid: useGrobid,
          use_llm: useLlm,
          offline,
        });
      }
      setResult(payload);
      setTier("all");
      setQuery("");
      setSelected(
        new Set(
          payload.records
            .filter((record) => record.confirmation_status === "confirmed" && record.doi)
            .map((record) => String(record.doi)),
        ),
      );
    } catch (caught) {
      setResult(null);
      setSelected(new Set());
      setError(caught instanceof Error ? caught.message : "解析失败");
    } finally {
      setBusy(false);
    }
  }, [file, text, useGrobid, useLlm, offline]);

  const clearAll = () => {
    setText("");
    pickFile(null);
    setResult(null);
    setSelected(new Set());
    setError("");
    setQuery("");
    setTier("all");
  };

  const rows = useMemo(() => {
    const records = result?.records ?? [];
    const needle = query.trim().toLowerCase();
    return records.filter((record) => {
      if (tier !== "all" && (record.tier ?? "C") !== tier) return false;
      if (!needle) return true;
      return `${record.doi ?? ""} ${record.title ?? ""}`.toLowerCase().includes(needle);
    });
  }, [result, tier, query]);

  const selectable = (record: BibRecordDict) =>
    record.confirmation_status === "confirmed" && Boolean(record.doi);

  const toggle = (record: BibRecordDict) => {
    const key = String(record.doi);
    setSelected((current) => {
      const next = new Set(current);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  };

  const selectAllConfirmed = () => {
    setSelected(
      new Set(
        (result?.records ?? [])
          .filter(selectable)
          .map((record) => String(record.doi)),
      ),
    );
  };

  const queue = useCallback(() => {
    const records = (result?.records ?? []).filter(
      (record) => selectable(record) && selected.has(String(record.doi)),
    );
    if (!records.length) return;
    onQueue(records);
  }, [result, selected, onQueue]);

  const tiers = Object.keys(result?.tier_counts ?? {});

  return (
    <div className="page">
      <div className="page-head">
        <h2 className="page-title">发现与导入</h2>
        {result ? <span className="badge accent">{result.source_name}</span> : null}
        {result ? <span className="badge">{result.input_kind}</span> : null}
      </div>

      <div className="card">
        <div
          className={`dropzone${dropping ? " is-hot" : ""}`}
          onDragOver={(event) => {
            event.preventDefault();
            setDropping(true);
          }}
          onDragLeave={() => setDropping(false)}
          onDrop={(event) => {
            event.preventDefault();
            setDropping(false);
            const dropped = event.dataTransfer.files?.[0] ?? null;
            if (dropped) pickFile(dropped);
          }}
          onClick={() => inputRef.current?.click()}
          role="button"
          tabIndex={0}
          onKeyDown={(event) => {
            if (event.key === "Enter" || event.key === " ") inputRef.current?.click();
          }}
        >
          <Upload size={16} />
          <span className="mono">{file ? file.name : "PDF / TXT / JSON"}</span>
          {file ? (
            <button
              className="icon-btn dz-clear"
              title="移除文件"
              onClick={(event) => {
                event.stopPropagation();
                pickFile(null);
              }}
            >
              <X size={14} />
            </button>
          ) : null}
          <input
            ref={inputRef}
            className="sr-only"
            type="file"
            accept=".pdf,.txt,.json"
            onChange={(event) => pickFile(event.target.files?.[0] ?? null)}
          />
        </div>

        <textarea
          className="input area"
          rows={4}
          placeholder="DOI、引文或 JSON 批次"
          value={text}
          spellCheck={false}
          onChange={(event) => setText(event.target.value)}
        />

        <div className="toolbar">
          <div className="seg">
            <button
              className={`seg-item${useGrobid ? " is-on" : ""}`}
              onClick={() => setUseGrobid((value) => !value)}
              title={`PDF走GROBID解析：${useGrobid ? "开启" : "关闭"}`}
            >
              GROBID
            </button>
            <button
              className={`seg-item${useLlm ? " is-on" : ""}`}
              onClick={() => setUseLlm((value) => !value)}
              title={`LLM兜底裁决：${useLlm ? "开启" : "关闭"}`}
            >
              LLM
            </button>
            <button
              className={`seg-item${offline ? " is-on" : ""}`}
              onClick={() => setOffline((value) => !value)}
              title={`离线仅本地解析：${offline ? "开启" : "关闭"}`}
            >
              离线
            </button>
          </div>
          <span className="spacer" />
          {error ? <span className="hint-inline err">{error}</span> : null}
          <button className="btn" onClick={clearAll} disabled={busy}>
            清空
          </button>
          <button className="btn primary" onClick={() => void parse()} disabled={busy}>
            <FileText size={13} /> 开始解析
          </button>
        </div>
      </div>

      {result ? (
        <div className="card">
          <div className="card-head">
            <span className="card-title">解析结果</span>
            <span className="badge">{result.counts.total}</span>
            <span className="badge ok">{result.counts.confirmed}</span>
            <span className="badge warn">{result.counts.review}</span>
            <span className="badge">{result.counts.not_found}</span>
            <span className="spacer" />
            <button className="btn subtle" onClick={selectAllConfirmed}>
              <CheckCheck size={13} /> 全选已确认
            </button>
          </div>

          <div className="toolbar">
            <Filter size={13} className="muted" />
            <div className="chips">
              <button
                className={`chip${tier === "all" ? " is-active" : ""}`}
                onClick={() => setTier("all")}
              >
                全部
              </button>
              {tiers.map((name) => (
                <button
                  key={name}
                  className={`chip${tier === name ? " is-active" : ""}`}
                  onClick={() => setTier(name)}
                >
                  {name}
                  <span className="chip-n">{result.tier_counts[name]}</span>
                </button>
              ))}
            </div>
            <span className="spacer" />
            <label className="search">
              <Search size={13} />
              <input
                className="input bare"
                placeholder="过滤 DOI / 标题"
                value={query}
                onChange={(event) => setQuery(event.target.value)}
              />
            </label>
          </div>

          <div className="table-wrap">
            <table className="table">
              <thead>
                <tr>
                  <th className="c-check" />
                  <th className="c-num">#</th>
                  <th className="c-tier">档</th>
                  <th className="c-status">状态</th>
                  <th>DOI</th>
                  <th>标题</th>
                  <th className="c-year">年</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((record, index) => {
                  const key = String(record.doi);
                  const canPick = selectable(record);
                  const status = record.confirmation_status as Status;
                  return (
                    <tr key={`${key}-${index}`} className={canPick ? "" : "is-muted"}>
                      <td className="c-check">
                        <input
                          type="checkbox"
                          checked={canPick && selected.has(key)}
                          disabled={!canPick}
                          title={canPick ? "" : "未确认或无 DOI，不可入队"}
                          onChange={() => toggle(record)}
                        />
                      </td>
                      <td className="c-num">{index + 1}</td>
                      <td className="c-tier">
                        <span className="badge tier">{record.tier ?? "C"}</span>
                      </td>
                      <td className="c-status">
                        <span className={STATUS_CLASS[status] ?? "badge"}>
                          {STATUS_LABEL[status] ?? status}
                        </span>
                      </td>
                      <td className="mono ellip" title={record.doi ?? ""}>
                        {record.doi ?? "—"}
                      </td>
                      <td className="ellip" title={record.title ?? ""}>
                        {record.title || record.raw_citation || "—"}
                      </td>
                      <td className="c-year">{record.year ?? ""}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
            {rows.length === 0 ? <p className="empty-note">无匹配条目</p> : null}
          </div>

          {result.warnings.length ? (
            <p className="empty-note" title={result.warnings.join("\n")}>
              {result.warnings[0]}
            </p>
          ) : null}

          <div className="toolbar">
            <span className="badge">{selected.size} 已选</span>
            <span className="spacer" />
            <button className="btn primary" disabled={!selected.size} onClick={queue}>
              <Download size={13} /> 送入下载队列 ({selected.size})
            </button>
          </div>
        </div>
      ) : null}
    </div>
  );
}
