const TZ = "America/Sao_Paulo";

const brl = new Intl.NumberFormat("pt-BR", { style: "currency", currency: "BRL" });
const num = new Intl.NumberFormat("pt-BR", { maximumFractionDigits: 3 });
const dt = new Intl.DateTimeFormat("pt-BR", { dateStyle: "short", timeStyle: "medium", timeZone: TZ });

/** Decimals arrive as strings; Number() is only used for display formatting. */
export function money(v: string | null | undefined): string {
  if (v === null || v === undefined || v === "" || Number.isNaN(Number(v))) return "—";
  return brl.format(Number(v));
}

export function weight(v: string | null | undefined): string {
  if (v === null || v === undefined || v === "" || Number.isNaN(Number(v))) return "—";
  return `${num.format(Number(v))} kg`;
}

export function dateTime(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : dt.format(d).replace(",", "");
}

/** Bare date "YYYY-MM-DD" -> "DD/MM/YYYY" without timezone shifts. */
export function dateOnly(s: string | null | undefined): string {
  if (!s) return "—";
  const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(s);
  return m ? `${m[3]}/${m[2]}/${m[1]}` : s;
}

export function place(city: string | null, uf: string | null): string {
  if (city && uf) return `${city}/${uf}`;
  return city ?? uf ?? "—";
}
