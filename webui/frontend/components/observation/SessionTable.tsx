"use client";

import {
  formatCount,
  formatDayTime,
  formatMs,
  formatRatio,
  formatTokens,
  NO_VALUE,
} from "@/lib/observation";
import { useI18n } from "@/lib/i18n";
import type { ObsQuery } from "@/lib/useObservation";
import type { ObsSessionPage, ObsSessionRow, ObsSort } from "@/lib/types";

import TimeBar from "./TimeBar";

interface SessionTableProps {
  page: ObsSessionPage | null;
  loading: boolean;
  query: ObsQuery;
  openId: string | null;
  onSort: (column: ObsSort) => void;
  onOpen: (sessionId: string) => void;
  onPage: (page: number) => void;
}

interface Column {
  key: ObsSort | null;
  label: string;
  className?: string;
}

export default function SessionTable({
  page,
  loading,
  query,
  openId,
  onSort,
  onOpen,
  onPage,
}: SessionTableProps) {
  const { t } = useI18n();
  const columns: Column[] = [
    { key: "updated_at", label: t("obsColActive"), className: "obs-col-time" },
    { key: null, label: t("obsColSession"), className: "obs-col-title" },
    { key: "runs", label: t("obsColRuns"), className: "obs-num" },
    { key: "tool_calls", label: t("obsColTools"), className: "obs-num" },
    { key: "tool_error_rate", label: t("obsToolColRate"), className: "obs-num" },
    { key: "duration_ms", label: t("obsColTime"), className: "obs-col-usage" },
    { key: "tokens", label: t("obsColTokens"), className: "obs-num" },
    { key: null, label: t("obsColCache"), className: "obs-num" },
    { key: "summary_invalid", label: t("obsColSummary"), className: "obs-num" },
  ];

  const rows = page?.rows ?? [];
  const total = page?.total ?? 0;
  const pageSize = page?.page_size ?? query.page_size;
  const pages = Math.max(1, Math.ceil(total / Math.max(1, pageSize)));
  const current = page?.page ?? query.page;

  return (
    <div className="obs-table-wrap">
      <table className="obs-table">
        <thead>
          <tr>
            {columns.map((column) => {
              const active = column.key !== null && query.sort === column.key;
              return (
                <th
                  key={column.label}
                  className={column.className}
                  aria-sort={active
                    ? query.order === "desc" ? "descending" : "ascending"
                    : undefined}
                >
                  {column.key === null ? (
                    column.label
                  ) : (
                    <button
                      type="button"
                      className={`obs-sort${active ? " active" : ""}`}
                      onClick={() => onSort(column.key as ObsSort)}
                      aria-label={column.label}
                    >
                      {column.label}
                      {active ? (query.order === "desc" ? " ↓" : " ↑") : ""}
                    </button>
                  )}
                </th>
              );
            })}
          </tr>
        </thead>
        <tbody>
          {rows.length === 0 ? (
            <tr>
              <td className="obs-table-empty" colSpan={columns.length}>
                {loading ? t("obsLoading") : t("obsEmpty")}
              </td>
            </tr>
          ) : (
            rows.map((row) => (
              <SessionRow
                key={row.session_id}
                row={row}
                open={row.session_id === openId}
                onOpen={onOpen}
              />
            ))
          )}
        </tbody>
      </table>
      <div className="obs-pager">
        <span className="obs-pager-total">
          {t("obsSessionCount", { count: formatCount(total) })}
        </span>
        <div className="obs-pager-buttons">
          <button
            type="button"
            className="obs-link"
            onClick={() => onPage(current - 1)}
            disabled={current <= 1}
          >
            {t("obsPrevPage")}
          </button>
          <span className="obs-pager-page">
            {t("obsPageOf", { page: current, pages })}
          </span>
          <button
            type="button"
            className="obs-link"
            onClick={() => onPage(current + 1)}
            disabled={current >= pages}
          >
            {t("obsNextPage")}
          </button>
        </div>
      </div>
    </div>
  );
}

function SessionRow({
  row,
  open,
  onOpen,
}: {
  row: ObsSessionRow;
  open: boolean;
  onOpen: (sessionId: string) => void;
}) {
  const { t } = useI18n();
  const failures = row.tool_errors;
  return (
    <tr
      className={`obs-row${open ? " active" : ""}`}
      onClick={() => onOpen(row.session_id)}
      tabIndex={0}
      onKeyDown={(event) => {
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          onOpen(row.session_id);
        }
      }}
      aria-selected={open}
    >
      <td className="obs-col-time">
        {formatDayTime(row.updated_at)}
        {row.status.error > 0 ? (
          <span className="obs-row-status error">
            {row.status.error} {t("obsStatusError").toLowerCase()}
          </span>
        ) : null}
        {row.status.cancelled > 0 ? (
          <span className="obs-row-status muted">
            {row.status.cancelled} {t("obsStatusCancelled").toLowerCase()}
          </span>
        ) : null}
      </td>
      <td className="obs-col-title" title={row.session_id}>
        <span className="obs-row-title">{row.title ?? row.session_id}</span>
        <span className="obs-row-sub">
          {row.title ? row.session_id : ""} {row.model}
        </span>
      </td>
      <td className="obs-num">{formatCount(row.runs)}</td>
      <td className="obs-num">{formatCount(row.tool_calls)}</td>
      <td className={`obs-num${failures > 0 ? " bad" : ""}`}>
        {formatRatio(row.tool_error_rate)}
        {failures > 0 ? (
          <span className="obs-row-sub">
            {failures} {t("obsToolColErrors").toLowerCase()}
          </span>
        ) : null}
      </td>
      <td className="obs-col-usage">
        <TimeBar latency={row.latency_ms} duration={row.duration_ms} compact />
        <span className="obs-row-sub">{formatMs(row.duration_ms)}</span>
      </td>
      <td className="obs-num">{formatTokens(row.tokens.total)}</td>
      <td className="obs-num" title={row.cache_hit_rate === 0
        ? t("obsCacheMissing") : undefined}>
        {formatRatio(row.cache_hit_rate)}
      </td>
      <td className={`obs-num${row.summary_invalid > 0 ? " bad" : ""}`}>
        {row.summary_attempts === 0 && row.compactions === 0
          ? NO_VALUE
          : `${formatCount(row.summary_attempts)} / ${formatCount(row.summary_invalid)}`}
      </td>
    </tr>
  );
}
