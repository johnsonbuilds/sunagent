"use client";

import { useRouter } from "next/navigation";

import SessionDetail from "@/components/observation/SessionDetail";
import SessionTable from "@/components/observation/SessionTable";
import { OBS_ORIGINS, OBS_RANGES } from "@/lib/observation";
import { useI18n, type MessageKey } from "@/lib/i18n";
import { useRuntimeConfig } from "@/lib/stores/runtime-config";
import { useObservation, useStickyOptions } from "@/lib/useObservation";

const RANGE_LABELS: Record<string, MessageKey> = {
  "24h": "obsRange24h",
  "7d": "obsRange7d",
  "30d": "obsRange30d",
  "90d": "obsRange90d",
  all: "obsRangeAll",
};

export default function ObservationPage() {
  const { t } = useI18n();
  const router = useRouter();
  const ev = useObservation();
  const { harnesses, models } = useRuntimeConfig();

  const rows = ev.page?.rows ?? [];
  const harnessOptions = useStickyOptions(
    rows.map((row) => row.harness),
    harnesses.map((item) => item.id),
  );
  const modelOptions = useStickyOptions(
    rows.flatMap((row) => row.models),
    models.map((item) => item.id),
  );

  return (
    <div className="observation">
      <header className="obs-head">
        <div className="obs-head-left">
          <h1 className="obs-heading">{t("navObservation")}</h1>
          <span className="obs-subtitle">{t("obsSubtitle")}</span>
        </div>
        <div className="obs-filters">
          <select
            className="obs-select"
            value={ev.filters.range}
            onChange={(event) => ev.setFilters({ range: event.target.value })}
            aria-label={t("obsRange")}
          >
            {OBS_RANGES.map((range) => (
              <option key={range} value={range}>
                {t(RANGE_LABELS[range])}
              </option>
            ))}
          </select>
          <select
            className="obs-select"
            value={ev.filters.origin}
            onChange={(event) => ev.setFilters({ origin: event.target.value })}
            aria-label={t("obsOrigin")}
          >
            <option value="">{t("obsAllOrigins")}</option>
            {OBS_ORIGINS.map((origin) => (
              <option key={origin} value={origin}>
                {origin}
              </option>
            ))}
          </select>
          <select
            className="obs-select"
            value={ev.filters.harness}
            onChange={(event) => ev.setFilters({ harness: event.target.value })}
            aria-label={t("obsHarness")}
          >
            <option value="">{t("obsAllHarness")}</option>
            {harnessOptions.map((harness) => (
              <option key={harness} value={harness}>
                {harness}
              </option>
            ))}
          </select>
          <select
            className="obs-select"
            value={ev.filters.model}
            onChange={(event) => ev.setFilters({ model: event.target.value })}
            aria-label={t("obsModel")}
          >
            <option value="">{t("obsAllModels")}</option>
            {modelOptions.map((model) => (
              <option key={model} value={model}>
                {model}
              </option>
            ))}
          </select>
          <input
            className="obs-input"
            type="search"
            value={ev.filters.query}
            placeholder={t("obsSearch")}
            aria-label={t("obsSearch")}
            onChange={(event) => ev.setFilters({ query: event.target.value })}
          />
          <button
            type="button"
            className="obs-btn"
            onClick={ev.refresh}
            disabled={ev.loading}
          >
            {t("obsRefresh")}
          </button>
        </div>
      </header>

      <div className="obs-body">
        <div className="obs-scroll">
          {ev.error ? (
            <div className="obs-error">
              <span>{t("obsLoadFailed")}</span>
              <span className="obs-error-detail">{ev.error}</span>
              <button type="button" className="obs-link" onClick={ev.refresh}>
                {t("obsRetry")}
              </button>
            </div>
          ) : null}
          <SessionTable
            page={ev.page}
            loading={ev.loading}
            query={ev.query}
            openId={ev.openId}
            onSort={ev.toggleSort}
            onOpen={ev.openSession}
            onPage={(page) => ev.setQuery({ page })}
          />
        </div>
        <SessionDetail
          open={ev.openId !== null}
          detail={ev.detail}
          loading={ev.detailLoading}
          onClose={ev.closeSession}
          onOpenConversation={(sessionId) =>
            router.push(`/?session=${encodeURIComponent(sessionId)}`)}
        />
      </div>
    </div>
  );
}
