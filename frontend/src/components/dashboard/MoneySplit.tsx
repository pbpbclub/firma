// «Уже потратили / Ещё предстоит потратить / Мы должны» (решение Юры 24.12.2026).
// Три части не пересекаются, считает их сервер (GET /finance/money-split); здесь только
// показ и раскрытие до заказа и строки. План — золотой: это не долг.
import { useState } from "react";
import { MONO } from "../ui/Num";
import { fmtMoney as fmt } from "../ui/format";
import { debtColor } from "../ui/type";
import { OrderLink, MasterLink } from "../ui/links";
import { QueryError } from "../ui/QueryError";

const NUM = { fontFamily: MONO, fontVariantNumeric: "tabular-nums" } as const;
const LABEL = { fontSize: 11, color: "#A89070", letterSpacing: "0.06em" } as const;
const GOLD = "#B8860B";
type Part = "spent" | "to_spend" | "we_owe";
const HOW: Record<string, string> = { cash: "деньгами", advance: "авансом", third_party: "оплатой за него" };

function Row({ title, sub, value, color, strong }: { title: React.ReactNode; sub?: string; value: number; color: string; strong?: boolean }) {
  return (
    <div style={{ display: "flex", justifyContent: "space-between", gap: 12, padding: strong ? "10px 0 6px" : "6px 0", borderBottom: "1px solid #F2EFE9" }}>
      <div style={{ minWidth: 0 }}>
        <div style={{ fontSize: strong ? 13 : 12, fontWeight: strong ? 600 : 400, color: "#1A1A1A", overflowWrap: "anywhere" }}>{title}</div>
        {sub && <div style={{ fontSize: 11, color: "#A89070", overflowWrap: "anywhere" }}>{sub}</div>}
      </div>
      <span style={{ fontSize: strong ? 13 : 12, fontWeight: strong ? 700 : 500, color, whiteSpace: "nowrap", ...NUM }}>{fmt(value)}</span>
    </div>
  );
}

export function MoneySplit({ data, error, isMobile }: { data: any; error: unknown; isMobile: boolean }) {
  const [open, setOpen] = useState<Part | null>(null);
  if (!data) return <QueryError error={error as any} what="потратили / предстоит / должны" />;

  const orders: any[] = data.orders ?? [];
  const ts = data.to_spend;
  const warnings: any[] = data.warnings ?? [];
  const parts: { key: Part; label: string; value: number; color: string; hint: string }[] = [
    { key: "spent", label: "УЖЕ ПОТРАТИЛИ", value: data.spent.total, color: "#1A1A1A",
      hint: data.spent.by_how.advance > 0 ? `по заказам в работе, из них авансом ${fmt(data.spent.by_how.advance)}` : "по заказам в работе" },
    { key: "to_spend", label: "ЕЩЁ ПРЕДСТОИТ ПОТРАТИТЬ · НЕ ДОЛГ", value: ts.total, color: GOLD,
      hint: ts.if_linked < ts.total ? `после связи расходов со сметой — не меньше ${fmt(ts.if_linked)}`
        : ts.advance_offset > 0 ? `за вычетом нашего аванса ${fmt(ts.advance_offset)}` : "остаток плана заказов в работе" },
    { key: "we_owe", label: "МЫ ДОЛЖНЫ", value: data.we_owe.total, color: debtColor(data.we_owe.total, "out"),
      hint: "принято и не оплачено, без плана смет" },
  ];

  return (
    <div style={{ borderBottom: "1px solid #EDEBE6" }}>
      <div style={{ display: "grid", gridTemplateColumns: isMobile ? "1fr" : "1fr 1fr 1fr" }}>
        {parts.map((p, i) => (
          <div key={p.key} role="button" tabIndex={0} aria-expanded={open === p.key}
               onClick={() => setOpen(open === p.key ? null : p.key)}
               onKeyDown={e => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); setOpen(open === p.key ? null : p.key); } }}
               style={{ padding: isMobile ? "14px 16px" : "20px 28px", cursor: "pointer", minWidth: 0,
                        background: open === p.key ? "#FAF8F5" : "transparent",
                        borderRight: !isMobile && i < 2 ? "1px solid #EDEBE6" : "none",
                        borderBottom: isMobile && i < 2 ? "1px solid #F2EFE9" : "none" }}>
            <div style={LABEL}>{p.label}</div>
            <div style={{ fontSize: 22, fontWeight: 700, color: p.color, marginTop: 8, letterSpacing: "-0.02em", ...NUM }}>{fmt(p.value)}</div>
            <div style={{ fontSize: 11, color: "#6B6355", marginTop: 6 }}>{p.hint}</div>
          </div>
        ))}
      </div>

      {warnings.map((w, i) => (
        <div key={i} style={{ padding: isMobile ? "8px 16px" : "8px 28px", borderTop: "1px solid #F2EFE9", fontSize: 12, color: "#6B6355" }}>
          <span style={{ color: "#E8592A", fontWeight: 700, marginRight: 8 }}>!</span>
          <OrderLink id={w.order_id}>{w.order_title}</OrderLink>
          {w.code === "expenses_not_linked" && <> — расходы на <b style={NUM}>{fmt(w.amount)}</b> не связаны со сметой, «ещё предстоит» может быть завышено</>}
          {w.code === "expenses_outside_estimate" && <> — расходы на <b style={NUM}>{fmt(w.amount)}</b> вне строк сметы</>}
          {w.code === "no_plan_rows" && <> — план <b style={NUM}>{fmt(w.amount)}</b> есть, плановых строк нет: остаток не посчитан</>}
          {w.code === "snoozed_plan_rows" && <> — отложены строки плана на <b style={NUM}>{fmt(w.amount)}</b>: в «ещё предстоит» не входят</>}
          {w.code === "unused_plan_in_closed_order" && <> — заказ не в работе, а план на <b style={NUM}>{fmt(w.amount)}</b> открыт: в суммы не входит</>}
        </div>
      ))}

      {open && (
        <div style={{ padding: isMobile ? "4px 16px 16px" : "4px 28px 20px", borderTop: "1px solid #EDEBE6", maxHeight: 460, overflowY: "auto" }}>
          {open === "spent" && orders.filter(o => o.spent > 0).map(o => (
            <div key={o.order_id}>
              <Row strong title={<OrderLink id={o.order_id}>{o.order_title}</OrderLink>} value={o.spent} color="#1A1A1A" />
              {o.spent_rows.map((r: any) => (
                <Row key={r.source + r.id} title={r.title} value={r.amount} color="#1A1A1A"
                     sub={[r.date, r.payee, HOW[r.how], r.source === "expense" && !r.creditor_id && !r.extra_id
                       && o.unlinked_rows.some((u: any) => u.expense_id === r.id) ? "не связан со сметой" : null].filter(Boolean).join(" · ")} />
              ))}
            </div>
          ))}
          {open === "to_spend" && orders.filter(o => o.to_spend_rows.length > 0).map(o => (
            <div key={o.order_id}>
              <Row strong title={<OrderLink id={o.order_id}>{o.order_title}</OrderLink>} value={o.to_spend} color={GOLD} />
              {o.to_spend_rows.map((r: any) => (
                <Row key={r.source + r.id} title={r.payee ?? r.title} value={r.to_spend} color={GOLD}
                     sub={[r.source === "extra" ? "допработа" : r.payee ? r.title : null, `план ${fmt(r.plan)}`,
                           r.covered > 0 ? `закрыто ${fmt(r.covered)}` : null,
                           r.advance_offset > 0 ? `наш аванс ${fmt(r.advance_offset)}` : null].filter(Boolean).join(" · ")} />
              ))}
            </div>
          ))}
          {open === "we_owe" && data.we_owe.items.length > 0 && (
            <div style={{ fontSize: 11, color: "#A89070", paddingTop: 10 }}>
              Долг — жирная строка. Под ней сальдо по заказам: выплаты без указания заказа стоят отдельно, в сумме выходит долг.
            </div>
          )}
          {open === "we_owe" && (data.we_owe.items as any[]).map((m, i) => (
            <div key={m.master_id ?? i}>
              <Row strong title={m.master_id ? <MasterLink id={m.master_id}>{m.name}</MasterLink> : m.name}
                   value={m.debt} color={debtColor(m.debt, "out")}
                   sub={m.plan_excluded > 0 ? `сальдо ${fmt(m.ledger_balance)}, из него план, а не долг: ${fmt(m.plan_excluded)}` : undefined} />
              {m.by_order.map((b: any) => (
                <Row key={b.order_id ?? "none"} value={b.amount} color="#6B6355"
                     title={b.order_id ? <OrderLink id={b.order_id}>{b.order_title}</OrderLink> : "Без заказа"}
                     sub={b.amount < 0 ? "выплаты и зачёты сверх начисленного здесь"
                       : m.accepted_unpaid.filter((a: any) => a.order_id === b.order_id).map((a: any) => `${a.title} — ${fmt(a.amount)}`).join("; ") || undefined} />
              ))}
            </div>
          ))}
          {open === "we_owe" && data.we_owe.items.length === 0 && (
            <div style={{ fontSize: 12, color: "#6B6355", padding: "12px 0" }}>Принятых неоплаченных работ нет.</div>
          )}
        </div>
      )}
    </div>
  );
}
