import { api, SyncStatus } from "./api";
import { dateTime } from "./format";
import { usePolling } from "./usePolling";

const STATE: Record<string, { label: string; cls: string }> = {
  ok: { label: "Saudável", cls: "ok" },
  initial_load: { label: "Carga inicial", cls: "warn" },
  starting: { label: "Iniciando", cls: "warn" },
  stale: { label: "Desatualizado", cls: "warn" },
  degraded: { label: "Degradado", cls: "warn" },
  waiting_environment: { label: "Aguardando ambiente", cls: "warn" },
  auth_failed: { label: "Falha de login", cls: "bad" },
  portal_closed: { label: "Portal encerrado", cls: "bad" },
};

export function describeSync(s: SyncStatus) {
  const st = STATE[s.state] ?? { label: s.state, cls: "warn" };
  return st;
}

/** Backfill progress text for the badge, or null when every occurrence history is loaded. */
export function backfillProgress(s: Pick<SyncStatus, "backfill">): string | null {
  const b = s.backfill;
  if (!b || b.pending <= 0) return null;
  const total = b.pending + b.done;
  const pct = total > 0 ? Math.floor((b.done / total) * 100) : 0;
  return `históricos: ${b.pending.toLocaleString("pt-BR")} pendentes (${pct}% carregados)`;
}

export default function SyncBadge() {
  const { data, error } = usePolling(api.syncStatus, "sync", 15000);
  if (error && !data) return <span className="sync bad">Status de sincronização indisponível</span>;
  if (!data) return <span className="sync">Carregando…</span>;
  const st = describeSync(data);
  const done = data.initial_load?.completed_at;
  const backfill = backfillProgress(data);
  return (
    <span className={`sync ${st.cls}`} title={data.last_error ? `Último erro: ${data.last_error.message}` : undefined}>
      <strong>{st.label}</strong>
      {" · "}última sync: {dateTime(data.last_success_at ?? data.heartbeat_at)}
      {data.deliveries_in_db != null && <> · {data.deliveries_in_db.toLocaleString("pt-BR")} no banco</>}
      {data.state === "initial_load" && !done && <> · carga inicial em andamento</>}
      {backfill && <> · {backfill}</>}
    </span>
  );
}
