"use client";

import { formatCount, formatMs, formatTokens, shortRunId } from "@/lib/observation";
import { useI18n, type MessageKey } from "@/lib/i18n";
import type { ObsSummary, ObsSummaryKind } from "@/lib/types";

interface SummaryTableProps {
  summary: ObsSummary;
}

const MAX_ROWS = 100;

const KIND_LABEL: Record<ObsSummaryKind, MessageKey> = {
  compaction: "obsKindCompaction",
  yield: "obsKindYield",
  invalid: "obsKindInvalid",
  error: "obsKindError",
};

/** Character counts of a compaction: what went in, what came out. */
function chars(value: number | null): string {
  if (value === null) return "—";
  return value >= 10_000
    ? `${(value / 1_000).toFixed(0)}k`
    : value.toLocaleString();
}

/** Compaction and summarizer behaviour, straight from the trace events. */
export default function SummaryTable({ summary }: SummaryTableProps) {
  const { t } = useI18n();
  const events = summary.events.slice(0, MAX_ROWS);
  const strategies = summary.strategies
    .map((row) => `${row.strategy} ×${row.count}`)
    .join(", ");
  return (
    <div className="obs-summary">
      <dl className="obs-facts">
        <dt>{t("obsSummaryCompactions")}</dt>
        <dd>{formatCount(summary.compactions)}</dd>
        <dt>{t("obsSummaryAttempts")}</dt>
        <dd>{formatCount(summary.attempts)}</dd>
        <dt>{t("obsSummaryInvalid")}</dt>
        <dd className={summary.invalid > 0 ? "bad" : undefined}>
          {formatCount(summary.invalid)}
        </dd>
        <dt>{t("obsSummaryTime")}</dt>
        <dd>{formatMs(summary.strategy_ms)}</dd>
        <dt>{t("obsSummaryTokens")}</dt>
        <dd>{formatTokens(summary.summarizer_tokens)}</dd>
        {strategies ? (
          <>
            <dt>{t("obsSummaryStrategies")}</dt>
            <dd className="obs-mono">{strategies}</dd>
          </>
        ) : null}
        {summary.runs_without_trace > 0 ? (
          <>
            <dt>{t("obsTrace")}</dt>
            <dd className="warn">
              {t("obsSummaryNoTrace", { count: summary.runs_without_trace })}
            </dd>
          </>
        ) : null}
      </dl>
      {events.length === 0 ? (
        <div className="obs-chart-empty">{t("obsNoEvents")}</div>
      ) : (
        <>
          <table className="obs-table obs-table-compact">
            <thead>
              <tr>
                <th className="obs-num">{t("obsEventAt")}</th>
                <th>{t("obsEventRun")}</th>
                <th className="obs-num">{t("obsEventIter")}</th>
                <th>{t("obsEventKind")}</th>
                <th className="obs-num">{t("obsEventDuration")}</th>
                <th className="obs-num">{t("obsEventChars")}</th>
                <th>{t("obsEventReason")}</th>
              </tr>
            </thead>
            <tbody>
              {events.map((event, index) => (
                <tr key={`${event.run_id}-${event.at_ms}-${index}`}>
                  <td className="obs-num">+{formatMs(event.at_ms)}</td>
                  <td className="obs-mono" title={event.run_id}>
                    {shortRunId(event.run_id)}
                  </td>
                  <td className="obs-num">{event.iteration}</td>
                  <td>
                    <span className={`obs-badge obs-kind-${event.kind}`}>
                      {t(KIND_LABEL[event.kind])}
                    </span>
                  </td>
                  <td className="obs-num">
                    {event.duration_ms === null
                      ? "—"
                      : formatMs(event.duration_ms)}
                  </td>
                  <td className="obs-num">
                    {event.original_chars === null && event.request_chars === null
                      ? "—"
                      : `${chars(event.original_chars)} → ${chars(event.request_chars)}`}
                  </td>
                  <td className="obs-reason" title={event.reason ?? ""}>
                    {event.reason ?? event.finish_reason ?? "—"}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          {summary.events_total > events.length ? (
            <p className="obs-note">
              {t("obsSummaryEventsNote", {
                shown: events.length,
                total: summary.events_total,
              })}
            </p>
          ) : null}
        </>
      )}
    </div>
  );
}
