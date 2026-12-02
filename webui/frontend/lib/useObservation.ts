"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { api } from "@/lib/api";
import type { ObsSessionDetail, ObsSessionPage, ObsSort } from "@/lib/types";

export interface ObsFilters {
  range: string;
  origin: string;
  harness: string;
  model: string;
  query: string;
}

export interface ObsQuery {
  sort: ObsSort;
  order: "asc" | "desc";
  page: number;
  page_size: number;
}

export const DEFAULT_FILTERS: ObsFilters = {
  range: "7d",
  origin: "",
  harness: "",
  model: "",
  query: "",
};

/** Most recently active first: the session you just ran is the one you want. */
export const DEFAULT_QUERY: ObsQuery = {
  sort: "updated_at",
  order: "desc",
  page: 1,
  page_size: 50,
};

const DEBOUNCE_MS = 250;

function queryString(filters: ObsFilters, query: ObsQuery): string {
  const params = new URLSearchParams({
    range: filters.range,
    sort: query.sort,
    order: query.order,
    page: String(query.page),
    page_size: String(query.page_size),
  });
  if (filters.origin) params.set("origin", filters.origin);
  if (filters.harness) params.set("harness", filters.harness);
  if (filters.model) params.set("model", filters.model);
  if (filters.query.trim()) params.set("q", filters.query.trim());
  return params.toString();
}

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

/**
 * Options for one filter dropdown that survive a narrowing selection.
 *
 * ``observed`` are the values on the current page of results: once a model is
 * selected the page only shows that model, so previously seen names (plus the
 * configured ones) are kept for the list.
 */
export function useStickyOptions(
  observed: string[],
  configured: string[],
): string[] {
  const observedKey = observed.join("\u0000");
  const configuredKey = configured.join("\u0000");
  const [seen, setSeen] = useState<string[]>([]);

  useEffect(() => {
    const names = observedKey ? observedKey.split("\u0000") : [];
    if (!names.length) return;
    setSeen((current) => {
      const missing = names.filter((name) => !current.includes(name));
      return missing.length ? [...current, ...missing] : current;
    });
  }, [observedKey]);

  return useMemo(() => {
    const names = new Set<string>(
      configuredKey ? configuredKey.split("\u0000") : [],
    );
    for (const name of seen) names.add(name);
    return [...names].filter(Boolean).sort();
  }, [configuredKey, seen]);
}

export interface ObservationState {
  filters: ObsFilters;
  setFilters: (patch: Partial<ObsFilters>) => void;
  query: ObsQuery;
  setQuery: (patch: Partial<ObsQuery>) => void;
  /** Toggle a column's sort direction, or switch to it ascending. */
  toggleSort: (column: ObsSort) => void;
  page: ObsSessionPage | null;
  loading: boolean;
  error: string | null;
  refresh: () => void;
  detail: ObsSessionDetail | null;
  openId: string | null;
  detailLoading: boolean;
  openSession: (sessionId: string) => void;
  closeSession: () => void;
}

/** One hook owns both fetches of the observation page. */
export function useObservation(): ObservationState {
  const [filters, setFiltersState] = useState<ObsFilters>(DEFAULT_FILTERS);
  const [query, setQueryState] = useState<ObsQuery>(DEFAULT_QUERY);
  const [page, setPage] = useState<ObsSessionPage | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [seq, setSeq] = useState(0);
  const [detail, setDetail] = useState<ObsSessionDetail | null>(null);
  const [openId, setOpenId] = useState<string | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);

  const listToken = useRef(0);
  const detailToken = useRef(0);
  const openRef = useRef<string | null>(null);

  const setFilters = useCallback((patch: Partial<ObsFilters>) => {
    setFiltersState((current) => ({ ...current, ...patch }));
    // A new slice changes the population: start from the first page.
    setQueryState((current) => ({ ...current, page: 1 }));
  }, []);

  const setQuery = useCallback((patch: Partial<ObsQuery>) => {
    setQueryState((current) => {
      const next = { ...current, ...patch };
      if (patch.sort !== undefined || patch.order !== undefined) {
        next.page = patch.page ?? 1;
      }
      return next;
    });
  }, []);

  const toggleSort = useCallback((column: ObsSort) => {
    setQueryState((current) => {
      if (current.sort === column) {
        return { ...current,
                 order: current.order === "desc" ? "asc" : "desc", page: 1 };
      }
      return { ...current, sort: column, order: "desc", page: 1 };
    });
  }, []);

  const refresh = useCallback(() => setSeq((value) => value + 1), []);

  const requestKey = queryString(filters, query);

  useEffect(() => {
    const token = ++listToken.current;
    setLoading(true);
    const timer = setTimeout(() => {
      void (async () => {
        try {
          const next = await api<ObsSessionPage>(
            `/api/observation/sessions?${requestKey}`,
          );
          if (token !== listToken.current) return;
          setPage(next);
          setError(null);
        } catch (failure) {
          if (token !== listToken.current) return;
          setError(errorMessage(failure));
        } finally {
          if (token === listToken.current) setLoading(false);
        }
      })();
    }, DEBOUNCE_MS);
    return () => clearTimeout(timer);
  }, [requestKey, seq]);

  const loadDetail = useCallback(async (sessionId: string) => {
    const token = ++detailToken.current;
    openRef.current = sessionId;
    setOpenId(sessionId);
    setDetailLoading(true);
    setDetail(null);
    try {
      const next = await api<ObsSessionDetail>(
        `/api/observation/sessions/${encodeURIComponent(sessionId)}`,
      );
      if (token !== detailToken.current) return;
      setDetail(next);
    } catch {
      if (token === detailToken.current) setDetail(null);
    } finally {
      if (token === detailToken.current) setDetailLoading(false);
    }
  }, []);

  const openSession = useCallback(
    (sessionId: string) => {
      if (openRef.current === sessionId) return;
      void loadDetail(sessionId);
    },
    [loadDetail],
  );

  const closeSession = useCallback(() => {
    detailToken.current += 1;
    openRef.current = null;
    setOpenId(null);
    setDetail(null);
    setDetailLoading(false);
  }, []);

  // ``refresh`` re-reads the open panel too; closing it is a separate act.
  useEffect(() => {
    const open = openRef.current;
    if (open && seq > 0) void loadDetail(open);
    // ``seq`` is the only trigger: filters must not reload the panel.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [seq]);

  return {
    filters,
    setFilters,
    query,
    setQuery,
    toggleSort,
    page,
    loading,
    error,
    refresh,
    detail,
    openId,
    detailLoading,
    openSession,
    closeSession,
  };
}
