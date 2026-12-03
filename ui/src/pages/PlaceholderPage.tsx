import { ChevronRight, Construction } from "lucide-react";
import type { ReactNode } from "react";

interface Props {
  title: string;
  stage: string;
  badge?: ReactNode;
  rows?: number;
  note?: string;
  children?: ReactNode;
}

export default function PlaceholderPage({ title, stage, badge, rows = 4, note, children }: Props) {
  return (
    <div className="page">
      <div className="page-head">
        <h2 className="page-title">{title}</h2>
        <span className="badge">{stage}</span>
        {badge}
      </div>
      {children}
      <div className="card">
        <div className="card-head">
          <Construction size={14} />
          <span className="card-title">骨架占位</span>
          <span className="spacer" />
          <span className="badge">M2 / M3</span>
        </div>
        <div className="skeleton-block">
          {Array.from({ length: rows }).map((_, index) => (
            <div key={index} className={`skeleton-row${index % 3 === 2 ? " short" : ""}`} />
          ))}
        </div>
        {note ? <p className="empty-note" style={{ marginTop: 12 }}>{note}</p> : null}
      </div>
      <button className="btn subtle" style={{ alignSelf: "flex-start" }} disabled>
        下一步 <ChevronRight size={13} />
      </button>
    </div>
  );
}
