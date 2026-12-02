"use client";

import { formatMs, shortRunId } from "@/lib/observation";
import { useI18n } from "@/lib/i18n";
import type { ObsSpanKind, ObsTimelineRun } from "@/lib/types";

interface RunTimelineProps {
  runs: ObsTimelineRun[];
  truncated: boolean;
}

/**
 * One row per run, one bar per LLM request / tool call / compaction.
 *
 * Offsets arrive relative to the run's own start, so every row is scaled to
 * its own ``end_ms`` and a slow run is visibly wider than a fast one.
 */
export default function RunTimeline({ runs, truncated }: RunTimelineProps) {
  const { t } = useI18n();
  if (runs.length === 0) {
    return <div className="obs-chart-empty">{t("obsTimelineEmpty")}</div>;
  }
  return (
    <div className="obs-gantt">
      <div className="obs-gantt-legend">
        {(["llm", "tool", "summary"] as ObsSpanKind[]).map((kind) => (
          <span key={kind} className="obs-legend-item">
            <span className={`obs-time-seg ${kind}`} />
            {t(kind === "llm" ? "obsTimeLlm"
              : kind === "tool" ? "obsTimeTool" : "obsTimeSummary")}
          </span>
        ))}
        {truncated ? (
          <span className="obs-gantt-truncated">{t("obsTimelineTruncated")}</span>
        ) : null}
      </div>
      {runs.map((run) => (
        <GanttRow key={run.run_id} run={run} />
      ))}
    </div>
  );
}

function GanttRow({ run }: { run: ObsTimelineRun }) {
  // A span can end after the recorded wall clock (the run was closed while a
  // request was still flushing), so the scale takes the largest end.
  const spanEnd = run.spans.reduce((peak, span) => Math.max(peak, span.end_ms), 0);
  const total = Math.max(run.end_ms, spanEnd, 1);
  return (
    <div className="obs-gantt-row">
      <span className="obs-gantt-label" title={run.run_id}>
        {shortRunId(run.run_id)}
      </span>
      <span className="obs-gantt-track">
        {run.spans.map((span, index) => {
          const left = Math.min(99.7, Math.max(0, (span.start_ms / total) * 100));
          const width = Math.min(100 - left,
            Math.max(0.3, ((span.end_ms - span.start_ms) / total) * 100));
          const duration = formatMs(span.end_ms - span.start_ms);
          const label = span.label;
          return (
            <span
              key={`${run.run_id}-${index}`}
              className={`obs-gantt-span ${span.kind}${span.status === "error"
                ? " failed" : ""}`}
              style={{ left: `${left}%`, width: `${width}%` }}
              title={`${label} · #${span.iteration} · ${duration}`}
            />
          );
        })}
      </span>
      <span className="obs-gantt-total">
        {formatMs(run.end_ms)}
        <span className="obs-gantt-count">{run.spans.length}</span>
      </span>
    </div>
  );
}
