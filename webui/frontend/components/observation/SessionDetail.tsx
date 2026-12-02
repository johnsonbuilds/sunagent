"use client";

import { useEffect } from "react";

import {
  formatBytes,
  formatCount,
  formatDayTime,
  formatMs,
  formatRatio,
  formatTokens,
  timeShares,
} from "@/lib/observation";
import { useI18n, type MessageKey } from "@/lib/i18n";
import type { ObsSessionDetail } from "@/lib/types";

import RunTimeline from "./RunTimeline";
import Section from "./Section";
import SummaryTable from "./SummaryTable";
import TimeBar from "./TimeBar";
import ToolTable from "./ToolTable";

interface SessionDetailProps {
  open: boolean;
  detail: ObsSessionDetail | null;
  loading: boolean;
  onClose: () => void;
  onOpenConversation: (sessionId: string) => void;
}

const TIME_LABELS: Record<string, MessageKey> = {
  llm: "obsTimeLlm",
  tool: "obsTimeTool",
  summarizer: "obsTimeSummary",
  overhead: "obsTimeOverhead",
};

/** Right-hand panel: one session, from its totals down to its spans. */
export default function SessionDetail({
  open,
  detail,
  loading,
  onClose,
  onOpenConversation,
}: SessionDetailProps) {
  const { t } = useI18n();

  // On a phone the panel is a fixed side sheet over a backdrop, so Escape
  // has to close it the way the backdrop click does.
  useEffect(() => {
    if (!open) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open, onClose]);

  if (!open) return null;
  const session = detail?.session ?? null;
  const shares = session
    ? timeShares(session.latency_ms, session.duration_ms)
    : [];
  const traceBytes = detail
    ? detail.runs.reduce((sum, run) => sum + run.trace.bytes, 0)
    : 0;

  return (
    <>
      <div className="obs-backdrop" onClick={onClose} aria-hidden="true" />
      <aside className="obs-detail" aria-label={t("obsDetailTitle")}>
      <header className="obs-detail-head">
        <div className="obs-detail-title-wrap">
          <h2 className="obs-detail-title">
            {session?.title ?? session?.session_id ?? t("obsLoading")}
          </h2>
          {session ? (
            <p className="obs-detail-sub">
              {session.session_id} · {session.model} · {session.harness} ·{" "}
              {session.origin} · {formatDayTime(session.updated_at)}
            </p>
          ) : null}
        </div>
        <div className="obs-detail-actions">
          <button
            type="button"
            className="obs-btn"
            onClick={() => session && onOpenConversation(session.session_id)}
            disabled={!session}
          >
            {t("obsOpenConversation")}
          </button>
          <button type="button" className="obs-link" onClick={onClose}>
            {t("obsClose")}
          </button>
        </div>
      </header>

      <div className="obs-detail-body">
        {loading || detail === null || session === null ? (
          <div className="obs-chart-empty">{t("obsLoading")}</div>
        ) : (
          <>
            <dl className="obs-facts">
              <dt>{t("obsRuns")}</dt>
              <dd>{formatCount(session.runs)}</dd>
              <dt>{t("obsIterations")}</dt>
              <dd>{formatCount(session.iterations)}</dd>
              <dt>{t("obsColTime")}</dt>
              <dd>{formatMs(session.duration_ms)}</dd>
              <dt>{t("obsTtft")}</dt>
              <dd>{formatMs(session.ttft_ms)}</dd>
              <dt>{t("obsTokensTotal")}</dt>
              <dd>{formatTokens(session.tokens.total)}</dd>
              <dt>{t("obsTokensPrompt")}</dt>
              <dd>{formatTokens(session.tokens.prompt)}</dd>
              <dt>{t("obsTokensCompletion")}</dt>
              <dd>{formatTokens(session.tokens.completion)}</dd>
              <dt>{t("obsTokensCached")}</dt>
              <dd>{formatTokens(session.tokens.cached)}</dd>
              <dt>{t("obsTokensSummarizer")}</dt>
              <dd>{formatTokens(session.tokens.summarizer)}</dd>
              <dt>{t("obsColCache")}</dt>
              <dd title={session.cache_hit_rate === 0
                ? t("obsCacheMissing") : undefined}>
                {formatRatio(session.cache_hit_rate)}
              </dd>
              <dt>{t("obsTrace")}</dt>
              <dd>{formatBytes(traceBytes)}</dd>
            </dl>

            <Section title={t("obsTimeSplit")}>
              <TimeBar latency={session.latency_ms}
                       duration={session.duration_ms} />
              <ul className="obs-time-legend">
                {shares.map((share) => (
                  <li key={share.key} className="obs-legend-item">
                    <span className={`obs-time-seg ${share.tone}`} />
                    <span>{t(TIME_LABELS[share.key])}</span>
                    <span className="obs-legend-value">
                      {formatMs(share.value)} ·{" "}
                      {Math.round(share.share * 100)}%
                    </span>
                  </li>
                ))}
              </ul>
            </Section>

            <Section title={t("obsTimeline")}>
              <RunTimeline runs={detail.timeline.runs}
                           truncated={detail.timeline.truncated} />
            </Section>

            <Section title={t("obsToolsTitle")}>
              <ToolTable rows={detail.tools} />
            </Section>

            <Section title={t("obsSummaryTitle")}>
              <SummaryTable summary={detail.summary} />
            </Section>
          </>
        )}
      </div>
    </aside>
    </>
  );
}
