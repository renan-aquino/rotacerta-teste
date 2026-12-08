import { statusStyle } from "./statusLabels";

export default function StatusBadge({ status }: { status: string }) {
  const s = statusStyle(status);
  return <span className="badge" style={{ background: s.bg, color: s.fg }} title={status}>{s.label}</span>;
}
