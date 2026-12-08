import { describe, expect, it } from "vitest";
import { buildQuery } from "./api";
import { dateOnly, dateTime, money, weight } from "./format";
import { KNOWN_STATUSES, statusLabel, statusStyle } from "./statusLabels";
import { backfillProgress } from "./SyncBadge";

describe("statusLabels", () => {
  it("maps the 7 observed statuses plus ocorrencia", () => {
    expect(KNOWN_STATUSES).toHaveLength(8);
    expect(statusLabel("em_rota_entrega")).toBe("Em rota de entrega");
  });
  it("falls back to raw text, neutral color, for unknown statuses", () => {
    const s = statusStyle("novo_status_x");
    expect(s.label).toBe("novo_status_x");
    expect(s.bg).toBe("#e5e7eb");
  });
});

describe("format", () => {
  it("formats BRL from decimal strings", () => {
    expect(money("1499.6").replace(/\s/g, " ")).toBe("R$ 1.499,60");
    expect(money(null)).toBe("—");
  });
  it("formats weight", () => {
    expect(weight("125.97")).toBe("125,97 kg");
  });
  it("renders timestamps in America/Sao_Paulo", () => {
    expect(dateTime("2026-12-07T20:06:07+00:00")).toBe("07/12/2026 17:06:07");
    expect(dateTime(null)).toBe("—");
  });
  it("formats bare dates without timezone shift", () => {
    expect(dateOnly("2026-12-11")).toBe("11/12/2026");
  });
});

describe("api", () => {
  it("builds query strings skipping empty values", () => {
    expect(buildQuery({ status: "entregue", q: "", page: 2, page_size: 20 })).toBe("?status=entregue&page=2&page_size=20");
    expect(buildQuery({})).toBe("");
  });
});

describe("sync badge", () => {
  it("shows backfill progress only while histories are pending", () => {
    expect(backfillProgress({ backfill: { pending: 2000, done: 966 } })).toBe(
      "históricos: 2.000 pendentes (32% carregados)",
    );
    expect(backfillProgress({ backfill: { pending: 0, done: 2966 } })).toBeNull();
    expect(backfillProgress({})).toBeNull();
  });
});
