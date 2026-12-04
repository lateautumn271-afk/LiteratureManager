import { useEffect, useRef, useState } from "react";

/**
 * One indeterminate progress line for every slow request.
 *
 * A spinner alone says "something is happening"; this also says *what* and *for
 * how long*, which is what stops a user from clicking the button twice or
 * killing the window at second 4.
 */

interface Props {
  label: string;
  className?: string;
  /** Start a fresh clock when this changes (one bar per step of a wizard). */
  stepKey?: string;
}

function clock(seconds: number): string {
  const total = Math.max(0, Math.floor(seconds));
  const mm = String(Math.floor(total / 60)).padStart(2, "0");
  const ss = String(total % 60).padStart(2, "0");
  return `${mm}:${ss}`;
}

export default function ActivityBar({ label, className, stepKey }: Props) {
  const [elapsed, setElapsed] = useState(0);
  const startedAt = useRef(Date.now());

  useEffect(() => {
    startedAt.current = Date.now();
    setElapsed(0);
    const timer = window.setInterval(() => {
      setElapsed((Date.now() - startedAt.current) / 1000);
    }, 200);
    return () => window.clearInterval(timer);
  }, [stepKey]);

  return (
    <div
      className={`activity${className ? ` ${className}` : ""}`}
      role="status"
      aria-live="polite"
      data-step={stepKey ?? ""}
    >
      <div className="activity-track" aria-hidden>
        <div className="activity-thumb" />
      </div>
      <div className="activity-row">
        <span className="activity-label ellip" title={label}>
          {label}
        </span>
        <span className="activity-clock mono">{clock(elapsed)}</span>
      </div>
    </div>
  );
}
