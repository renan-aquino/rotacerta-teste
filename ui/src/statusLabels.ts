// Single source of truth: raw portal status -> pt-BR label and colors.
// Unknown statuses fall back to the raw text in neutral grey (the vocabulary is open).

export interface StatusStyle { label: string; bg: string; fg: string }

const NEUTRAL = { bg: "#e5e7eb", fg: "#374151" };

const KNOWN: Record<string, StatusStyle> = {
  aguardando_coleta: { label: "Aguardando coleta", bg: "#fef3c7", fg: "#92400e" },
  coletada: { label: "Coletada", bg: "#e0f2fe", fg: "#075985" },
  em_transferencia: { label: "Em transferência", bg: "#dbeafe", fg: "#1e40af" },
  em_rota_entrega: { label: "Em rota de entrega", bg: "#ede9fe", fg: "#5b21b6" },
  entregue: { label: "Entregue", bg: "#dcfce7", fg: "#166534" },
  devolvida: { label: "Devolvida", bg: "#ffedd5", fg: "#9a3412" },
  cancelada: { label: "Cancelada", bg: "#fee2e2", fg: "#991b1b" },
  ocorrencia: { label: "Ocorrência", bg: "#fce7f3", fg: "#9d174d" },
};

export const KNOWN_STATUSES = Object.keys(KNOWN);

export function statusStyle(raw: string | null | undefined): StatusStyle {
  const key = raw ?? "";
  return KNOWN[key] ?? { label: key || "—", ...NEUTRAL };
}

export function statusLabel(raw: string | null | undefined): string {
  return statusStyle(raw).label;
}
