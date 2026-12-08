import { useEffect, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { api, ListQuery } from "./api";
import { dateOnly, dateTime, place } from "./format";
import StatusBadge from "./StatusBadge";
import { statusLabel } from "./statusLabels";
import { usePolling } from "./usePolling";

const PAGE_SIZE = 20;

export default function ListPage() {
  const [sp, setSp] = useSearchParams();
  const status = sp.get("status") ?? "";
  const q = sp.get("q") ?? "";
  const page = Math.max(1, Number(sp.get("page")) || 1);

  const [text, setText] = useState(q);
  useEffect(() => setText(q), [q]);

  function update(changes: Record<string, string>, resetPage = true) {
    const next = new URLSearchParams(sp);
    for (const [k, v] of Object.entries(changes)) v ? next.set(k, v) : next.delete(k);
    if (resetPage) next.delete("page");
    setSp(next, { replace: true });
  }

  // Debounce the search box into the URL.
  useEffect(() => {
    if (text.trim() === q) return;
    const t = setTimeout(() => update({ q: text.trim() }), 400);
    return () => clearTimeout(t);
  }, [text]); // eslint-disable-line react-hooks/exhaustive-deps

  const query: ListQuery = { status, q, page, page_size: PAGE_SIZE };
  const list = usePolling(() => api.deliveries(query), JSON.stringify(query));
  const statuses = usePolling(api.statuses, "statuses");

  const data = list.data;
  const filterKnown = !status || statuses.data?.items.some((s) => s.status === status);

  return (
    <>
      <section className="filters">
        <label>
          Status{" "}
          <select value={status} onChange={(e) => update({ status: e.target.value })}>
            <option value="">Todos{statuses.data ? ` (${statuses.data.total.toLocaleString("pt-BR")})` : ""}</option>
            {!filterKnown && <option value={status}>{statusLabel(status)}</option>}
            {statuses.data?.items.map((s) => (
              <option key={s.status} value={s.status}>
                {statusLabel(s.status)} ({s.count.toLocaleString("pt-BR")})
              </option>
            ))}
          </select>
        </label>
        <label>
          Busca{" "}
          <input
            type="search"
            value={text}
            placeholder="código, NF ou destinatário"
            onChange={(e) => setText(e.target.value)}
          />
        </label>
        {(status || q) && (
          <button onClick={() => { setText(""); setSp({}, { replace: true }); }}>Limpar filtros</button>
        )}
        <span className="grow" />
        {list.refreshedAt && <span className="muted">atualizado {dateTime(new Date(list.refreshedAt).toISOString())}</span>}
      </section>

      {list.error && <p className="msg error" role="alert">Erro ao carregar entregas: {list.error.message}</p>}
      {list.loading && !data && <p className="msg">Carregando…</p>}

      {data && (
        <>
          <table>
            <thead>
              <tr>
                <th>Código</th><th>NF</th><th>Destinatário</th><th>Status</th><th>Previsão</th><th>Última atualização</th>
              </tr>
            </thead>
            <tbody>
              {data.items.map((d) => (
                <tr key={d.tracking_code}>
                  <td>
                    <Link to={`/entregas/${d.tracking_code}`} state={{ search: sp.toString() }}>{d.tracking_code}</Link>
                  </td>
                  <td>{d.invoice_number ?? "—"}</td>
                  <td>
                    {d.recipient_name ?? "—"}
                    <div className="muted">{place(d.recipient_city, d.recipient_uf)}</div>
                  </td>
                  <td><StatusBadge status={d.status} /></td>
                  <td>{dateOnly(d.delivery_forecast)}</td>
                  <td>{dateTime(d.portal_updated_at)}</td>
                </tr>
              ))}
            </tbody>
          </table>
          {data.items.length === 0 && <p className="msg">Nenhuma entrega encontrada para os filtros atuais.</p>}
          <nav className="pager">
            <button disabled={page <= 1} onClick={() => update({ page: String(page - 1) }, false)}>← Anterior</button>
            <span>
              Página {data.page} de {data.total_pages} · {data.total.toLocaleString("pt-BR")} entregas
            </span>
            <button disabled={page >= data.total_pages} onClick={() => update({ page: String(page + 1) }, false)}>Próxima →</button>
          </nav>
        </>
      )}
    </>
  );
}
