"use client";

import { formatMs, NO_VALUE, timeShares } from "@/lib/observation";
import type { ObsLatency } from "@/lib/types";

interface TimeBarProps {
  latency: ObsLatency;
  duration: number;
  compact?: boolean;
}

/**
 * LLM / tool / compaction / overhead as one proportional bar.
 *
 * Segments are drawn from the run-level latency breakdown, so the bar always
 * adds up to the wall-clock time the table also shows.
 */
export default function TimeBar({ latency, duration, compact }: TimeBarProps) {
  const shares = timeShares(latency, duration);
  if (!(duration > 0)) {
    return <span className="obs-timebar-empty">{NO_VALUE}</span>;
  }
  return (
    <div
      className={`obs-timebar${compact ? " compact" : ""}`}
      role="img"
      aria-label={shares
        .filter((share) => share.value > 0)
        .map((share) => `${share.key} ${Math.round(share.share * 100)}%`)
        .join(", ")}
    >
      {shares.map((share) =>
        share.share > 0 ? (
          <span
            key={share.key}
            className={`obs-time-seg ${share.tone}`}
            style={{ width: `${share.share * 100}%` }}
            title={`${share.key} · ${formatMs(share.value)}`}
          />
        ) : null,
      )}
    </div>
  );
}
