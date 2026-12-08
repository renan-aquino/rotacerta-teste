// Typed client for the read API. Decimals are strings; never do float math on them.

export interface Delivery {
  tracking_code: string;
  invoice_number: string | null;
  order_number: string | null;
  recipient_name: string | null;
  recipient_city: string | null;
  recipient_uf: string | null;
  origin_city: string | null;
  origin_uf: string | null;
  weight_kg: string | null;
  volumes: number | null;
  goods_value: string | null;
  freight_value: string | null;
  status: string;
  delivery_forecast: string | null;
  delivered_at: string | null;
  portal_created_at: string | null;
  portal_updated_at: string | null;
  last_synced_at: string | null;
  missing_since: string | null;
  /** false: row filled from the portal list; its occurrence history is still being fetched. */
  history_complete: boolean;
}

export interface Occurrence {
  seq: number;
  occurred_at: string | null;
  type: string | null;
  description: string | null;
  location: string | null;
}

export interface DeliveryDetail extends Delivery {
  first_seen_at: string | null;
  occurrences: Occurrence[];
  raw: Record<string, unknown>;
}

export interface DeliveryPage {
  items: Delivery[];
  page: number;
  page_size: number;
  total: number;
  total_pages: number;
}

export interface StatusCount { status: string; count: number }
export interface StatusList { items: StatusCount[]; total: number }

export interface SyncStatus {
  state: string;
  heartbeat_at?: string | null;
  last_success_at?: string | null;
  last_error?: { at: string; message: string } | null;
  watermark?: string | null;
  initial_load?: { started_at: string | null; completed_at: string | null } | null;
  last_sweep?: { ok: boolean; portal_total: number; db_total: number; finished_at: string | null } | null;
  deliveries_in_db?: number | null;
  backfill?: { pending: number; done: number } | null;
  portal?: { liberado: boolean; encerrado: boolean; fim_em: string | null } | null;
  poll_interval_s?: number | null;
}

export interface ListQuery {
  status?: string;
  q?: string;
  page?: number;
  page_size?: number;
  sort?: string;
}

export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message);
  }
}

/** Builds the query string, skipping empty values. */
export function buildQuery(params: ListQuery): string {
  const sp = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) {
    if (v === undefined || v === null || v === "") continue;
    sp.set(k, String(v));
  }
  const s = sp.toString();
  return s ? `?${s}` : "";
}

async function get<T>(path: string): Promise<T> {
  const res = await fetch(path, { headers: { Accept: "application/json" } });
  if (!res.ok) {
    let msg = `HTTP ${res.status}`;
    try {
      const body = await res.json();
      if (typeof body?.detail === "string") msg = body.detail;
    } catch { /* non-JSON body */ }
    throw new ApiError(res.status, msg);
  }
  return (await res.json()) as T;
}

export const api = {
  deliveries: (q: ListQuery) => get<DeliveryPage>(`/api/deliveries${buildQuery(q)}`),
  delivery: (code: string) => get<DeliveryDetail>(`/api/deliveries/${encodeURIComponent(code)}`),
  statuses: () => get<StatusList>("/api/statuses"),
  syncStatus: () => get<SyncStatus>("/api/sync/status"),
};
