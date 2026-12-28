/**
 * «Куда уходит цена»: сколько от цены заказа останется нам. Ниже в том же масштабе —
 * сколько заплатил клиент и хватает ли этого на потраченное.
 *
 * Своей арифметики нет: все суммы из plan_fact (сервер). Живой заказ — прогноз по
 * большему из плана и факта, завершённый — по факту (net_fact).
 */
import { useIsMobile } from "../ui/responsive";
import { SegBar } from "../ui/SegBar";
import { MONO } from "../ui/Num";
import { T } from "../ui/type";
import { fmtMoney } from "../ui/format";

const num: React.CSSProperties = { fontFamily: MONO, fontVariantNumeric: "tabular-nums", whiteSpace: "nowrap" };

export function PriceBreakdown({ order, paidTotal }: { order: any; paidTotal: number }) {
  const isMobile = useIsMobile();
  const pf = order.plan_fact || {};
  const revenue = pf.revenue ?? order.price_plan ?? 0;
  const done = order.status === "completed";
  const spent = pf.cost_fact ?? 0;
  const rest = done ? 0 : Math.max(0, (pf.cost_expected ?? 0) - spent);
  const net = (done ? pf.net_fact : pf.net_forecast) ?? 0;
  if (!(revenue > 0)) return (
    <div style={{ padding: isMobile ? 16 : "20px 28px", fontSize: 13, color: "#6B6355" }}>Цена заказа ещё не задана: появится вместе со сметой.</div>
  );
  const parts = [
    { label: "Потрачено", value: spent, color: "#6B6355" },
    ...(done ? [] : [{ label: "Ещё потратить", value: rest, color: "#B8860B" }]),
    ...(pf.tax > 0 ? [{ label: "Налог", value: pf.tax, color: "#D0C8C0" }] : []),
  ];
  // Сдан, а расходов внесено меньше плана: возможно, внесли не всё, и прибыль показана больше настоящей.
  const entered = done && pf.cost_coverage != null && pf.cost_coverage < 0.995 ? Math.floor(pf.cost_coverage * 100) : null;
  const cash = pf.cash_collected_vs_cost ?? 0;
  const debt = order.debt ?? 0;
  return (
    <div style={{ padding: isMobile ? "18px 16px" : "20px 28px" }}>
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "baseline", marginBottom: 12, gap: 12 }}>
        <span style={T.title}>Куда уходит цена</span>
        <span style={{ ...num, fontSize: 20, fontWeight: 700 }}>{fmtMoney(revenue)}</span>
      </div>
      <SegBar height={16} segments={[...parts, { label: "Прибыль", value: Math.max(0, net), color: "#4A7C59" }]} />
      <div style={{ display: isMobile ? "grid" : "flex", gridTemplateColumns: "1fr 1fr", justifyContent: "space-between", gap: "12px 20px", marginTop: 12 }}>
        {parts.map(p => (
          <div key={p.label}>
            <Legend color={p.color}>{p.label}</Legend>
            <div style={{ ...num, fontSize: 13, fontWeight: 600, marginTop: 4 }}>{fmtMoney(p.value)}</div>
          </div>
        ))}
        <div style={{ textAlign: isMobile ? "left" : "right" }}>
          <Legend color={net >= 0 ? "#4A7C59" : "#8B3A3A"}>{net >= 0 ? "Прибыль" : "Убыток"}{done ? "" : ", прогноз"}</Legend>
          <div style={{ ...num, fontSize: 20, fontWeight: 700, color: net >= 0 ? "#4A7C59" : "#8B3A3A", marginTop: 2 }}>{fmtMoney(net)}</div>
        </div>
      </div>
      {entered != null && <div style={{ fontSize: 13, color: "#1A1A1A", background: "#FFF8F5", padding: "8px 10px", marginTop: 12 }}>
        Внесено <b style={{ ...num, fontWeight: 600 }}>{entered} %</b> расходов от плана. Если внесли не всё, прибыль на деле меньше.</div>}
      {!pf.has_estimate && <div style={{ fontSize: 13, color: "#1A1A1A", background: "#FFF8F5", padding: "8px 10px", marginTop: 12 }}>
        Сметы нет, поэтому в прибыли учтены только внесённые расходы.</div>}
      {order.plan_source === "draft" && <div style={{ fontSize: 11, color: "#6B6355", marginTop: 8 }}>По черновику сметы: с клиентом ещё не согласовано.</div>}

      <div style={{ display: "flex", justifyContent: "space-between", gap: 12, fontSize: 13, marginTop: 20, marginBottom: 8, flexWrap: "wrap" }}>
        <span>Клиент заплатил <b style={{ ...num, fontWeight: 600 }}>{fmtMoney(paidTotal)}</b></span>
        {debt > 0 && <span style={{ color: "#6B6355" }}>{order.settled_at ? "не привязано" : "осталось"} <b style={{ ...num, fontWeight: 600 }}>{fmtMoney(debt)}</b></span>}
      </div>
      <SegBar height={6} total={Math.max(revenue, paidTotal)} segments={[{ label: "Клиент заплатил", value: paidTotal, color: "#98B8A1" }]} />
      {pf.has_facts && <div style={{ fontSize: 11, color: cash < 0 ? "#8B3A3A" : "#6B6355", marginTop: 8 }}>
        {cash < 0 ? `Потратили на ${fmtMoney(-cash)} больше, чем получили от клиента.` : `Денег клиента хватает на всё потраченное, остаётся ${fmtMoney(cash)}.`}
      </div>}
    </div>
  );
}

function Legend({ color, children }: { color: string; children: React.ReactNode }) {
  return (
    <div style={{ display: "flex", alignItems: "center", gap: 6, fontSize: 11, color: "#6B6355" }}>
      <span style={{ width: 8, height: 8, background: color, flexShrink: 0 }} />{children}
    </div>
  );
}
