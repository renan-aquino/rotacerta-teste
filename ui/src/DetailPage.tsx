import { Link, useLocation, useParams } from "react-router-dom";
import { api, ApiError } from "./api";
import { dateOnly, dateTime, money, place, weight } from "./format";
import StatusBadge from "./StatusBadge";
import { usePolling } from "./usePolling";

function Field({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="field">
      <dt>{label}</dt>
      <dd>{children ?? "—"}</dd>
    </div>
  );
}

export default function DetailPage() {
  const { code = "" } = useParams();
  const loc = useLocation();
  const search = (loc.state as { search?: string } | null)?.search;
  const { data: d, error, loading } = usePolling(() => api.delivery(code), code);

  const back = <Link to={search ? `/?${search}` : "/"}>← Voltar à lista</Link>;

  if (loading && !d) return <><p>{back}</p><p className="msg">Carregando…</p></>;
  if (!d) {
    const notFound = error instanceof ApiError && error.status === 404;
    return (
      <>
        <p>{back}</p>
        <p className="msg error" role="alert">
          {notFound ? `Entrega ${code} não encontrada.` : `Erro ao carregar entrega: ${error?.message}`}
        </p>
      </>
    );
  }

  return (
    <>
      <p>{back}</p>
      <h1>{d.tracking_code} <StatusBadge status={d.status} /></h1>
      {error && <p className="msg error">Falha ao atualizar: {error.message}</p>}
      {d.missing_since && <p className="msg error">Entrega não encontrada no portal desde {dateTime(d.missing_since)}.</p>}
      <div className="grid">
        <section>
          <h2>Remessa</h2>
          <dl>
            <Field label="Código de rastreio">{d.tracking_code}</Field>
            <Field label="Nota fiscal">{d.invoice_number}</Field>
            <Field label="Pedido">{d.order_number}</Field>
          </dl>
        </section>
        <section>
          <h2>Status e datas</h2>
          <dl>
            <Field label="Status">{d.status ? `${d.status}` : null}</Field>
            <Field label="Rótulo"><StatusBadge status={d.status} /></Field>
            <Field label="Previsão de entrega">{dateOnly(d.delivery_forecast)}</Field>
            <Field label="Entregue em">{dateTime(d.delivered_at)}</Field>
            <Field label="Criada no portal">{dateTime(d.portal_created_at)}</Field>
            <Field label="Atualizada no portal">{dateTime(d.portal_updated_at)}</Field>
            <Field label="Última sincronização">{dateTime(d.last_synced_at)}</Field>
          </dl>
        </section>
        <section>
          <h2>Destinatário</h2>
          <dl>
            <Field label="Nome">{d.recipient_name}</Field>
            <Field label="Cidade/UF">{place(d.recipient_city, d.recipient_uf)}</Field>
          </dl>
        </section>
        <section>
          <h2>Origem</h2>
          <dl>
            <Field label="Cidade/UF">{place(d.origin_city, d.origin_uf)}</Field>
          </dl>
        </section>
        <section>
          <h2>Carga</h2>
          <dl>
            <Field label="Peso">{weight(d.weight_kg)}</Field>
            <Field label="Volumes">{d.volumes}</Field>
            <Field label="Valor da mercadoria">{money(d.goods_value)}</Field>
            <Field label="Frete">{money(d.freight_value)}</Field>
          </dl>
        </section>
      </div>

      <h2>Histórico de ocorrências</h2>
      {d.history_complete === false && (
        <p className="msg" role="status">
          Histórico completo sendo carregado… (os dados acima já estão atualizados; as ocorrências chegam em
          segundo plano)
        </p>
      )}
      {d.occurrences.length === 0 ? (
        d.history_complete !== false && <p className="msg">Sem ocorrências registradas.</p>
      ) : (
        <ol className="timeline">
          {d.occurrences.map((o) => (
            <li key={o.seq}>
              <div className="when">{dateTime(o.occurred_at)}</div>
              <div>
                <strong>{o.description ?? o.type ?? "—"}</strong>
                <div className="muted">
                  {o.type ?? "—"} · {o.location ?? "—"}
                </div>
              </div>
            </li>
          ))}
        </ol>
      )}
    </>
  );
}
