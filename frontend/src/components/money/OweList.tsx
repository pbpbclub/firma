/**
 * «Мы должны»: кому, за что, с какого дня ждёт и сколько. Долг — сальдо лицевого счёта
 * (GET /ledger/balances), одна строка на человека; из чего сложился — внутри строки.
 *
 * Первым стоит тот, кто ждёт дольше всех, а не тот, кому больше должны. Долг, который
 * целиком из плана сметы (работа ещё не принята), вперёд сверенного не ставим.
 */
import { useState } from "react";
import { useQuery, useQueryClient, useMutation } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";
import { CaretDown } from "@phosphor-icons/react";
import { ledgerApi, expensesApi } from "../../api";
import { ExpenseModal } from "../ExpenseModal";
import { PayAcceptedModal } from "./PayAcceptedModal";
import { errText } from "../closing/shared";
import { useIsMobile } from "../ui/responsive";
import { Loading } from "../ui/Loading";
import { QueryError } from "../ui/QueryError";
import { EmptyState } from "../ui/EmptyState";
import { Button } from "../ui/Button";
import { Fold } from "../ui/Fold";
import { Pill } from "../ui/Pill";
import { SegBar } from "../ui/SegBar";
import { OrderLink } from "../ui/links";
import { MONO } from "../ui/Num";
import { T, debtColor } from "../ui/type";
import { fmtMoney, fmtDate } from "../ui/format";

/** Порог «ждёт долго» — предложение менеджера проекта, 28.12.2026. */
const LONG_WAIT = 30;
const COLS = "minmax(0, 1.1fr) minmax(0, 1.2fr) 170px 100px 110px 142px 16px";
const num: React.CSSProperties = { fontFamily: MONO, fontVariantNumeric: "tabular-nums", whiteSpace: "nowrap", textAlign: "right" };
const people = (n: number) => `${n} ${n % 10 === 1 && n % 100 !== 11 ? "человек" : [2, 3, 4].includes(n % 10) && ![12, 13, 14].includes(n % 100) ? "человека" : "человек"}`;
const days = (n: number) => `${n} ${n % 10 === 1 && n % 100 !== 11 ? "день" : [2, 3, 4].includes(n % 10) && ![12, 13, 14].includes(n % 100) ? "дня" : "дней"}`;
const isCore = (m: any) => m.kind === "contractor" || m.kind === "supplier";
const since = (m: any): string => (m.open_accruals ?? []).reduce((a: string, o: any) => o.date && (!a || o.date < a) ? o.date : a, "");
const waited = (day: string) => Math.max(0, Math.floor((Date.now() - new Date(day).getTime()) / 86_400_000));
const planned = (m: any) => (m.open_accruals ?? []).reduce((a: number, o: any) => a + (o.plan || 0), 0);

/** Куда записать оплату: самое старое непокрытое начисление, у которого есть заказ. */
type Pay = { master: any; orderId: string; amount: number; title: string; unpaid: any[] };

export function OweList() {
  const isMobile = useIsMobile();
  const navigate = useNavigate();
  const qc = useQueryClient();
  const { data, isLoading, isError, error } = useQuery({ queryKey: ["ledger-balances"], queryFn: () => ledgerApi.balances() });
  const [openId, setOpenId] = useState<string | null>(null);
  const [pay, setPay] = useState<Pay | null>(null);
  const paid = () => {
    setPay(null);
    for (const k of ["ledger-balances", "ledger", "creditors", "order-expenses", "order-obligations", "order-detail", "orders-v2", "orders-plan-fact-summary"]) qc.invalidateQueries({ queryKey: [k] });
  };
  const save = useMutation({ mutationFn: (d: any) => expensesApi.create(pay!.orderId, d), onSuccess: paid });
  // Расходы заказа — чтобы форма предупредила о дубле.
  const { data: spent } = useQuery({ queryKey: ["order-expenses", pay?.orderId], queryFn: () => expensesApi.list(pay!.orderId), enabled: !!pay && !pay.unpaid.length });
  if (isError) return <QueryError error={error} what="сальдо подрядчиков" />;
  if (isLoading) return <Loading />;

  const items: any[] = data?.items ?? [];
  const rank = (m: any) => planned(m) + 0.01 >= m.balance ? 1 : 0;
  const owe = items.filter(m => m.state === "we_owe" && isCore(m))
    .sort((a, b) => rank(a) - rank(b) || (since(a) || "9").localeCompare(since(b) || "9"));
  const total = data?.we_owe || 0;
  const startPay = (m: any, o?: any) => {
    const target = o ?? (m.open_accruals ?? []).find((x: any) => x.order_id);
    // Долг вне заказов записывается в карточке подрядчика: там аванс, зачёт и оплата за него.
    if (!target?.order_id) return navigate(`/wiki/contractors/${m.master_id}`);
    save.reset();
    setPay({ master: m, orderId: target.order_id, amount: target.rest, title: target.title, unpaid: target.unpaid ?? [] });
  };

  const detail = (m: any) => (
    <div style={{ padding: isMobile ? "0 16px 14px" : "0 28px 16px", background: "#FAF8F5", fontSize: 13 }}>
      {(m.open_accruals ?? []).map((o: any, i: number) => (
        <div key={i} style={{ display: "flex", gap: 12, alignItems: "center", flexWrap: "wrap", padding: "9px 0", borderTop: "1px solid #EDEBE6" }}>
          <span style={{ flex: "1 1 200px", minWidth: 0 }}>
            {o.order_id ? <OrderLink id={o.order_id}>{o.title}</OrderLink> : o.title}
            <span style={{ display: "block", fontSize: 11, color: "#6B6355", marginTop: 2 }}>с {fmtDate(o.date, false)}{o.plan > 0 && `, из них ${fmtMoney(o.plan)} по плану сметы, с мастером не сверено`}</span>
          </span>
          <span style={{ ...num, fontWeight: 600 }}>{fmtMoney(o.rest)}</span>
          {o.order_id && (m.open_accruals.length > 1) && <Button size="sm" style={{ fontSize: 13 }} onClick={() => startPay(m, o)}>Записать оплату</Button>}
        </div>
      ))}
      <div style={{ display: "flex", flexWrap: "wrap", gap: "4px 20px", padding: "10px 0 0", borderTop: "1px solid #EDEBE6", fontSize: 11, color: "#6B6355" }}>
        {[["Начислено", m.accrued], ["выплачено", m.paid], ["авансом", m.advance], ["оплачено за него", m.third_party], ["зачтено", m.offset], ["поправка", m.adjust], ["принято без оплаты (справка)", m.accepted]]
          .filter(([, v], i) => i < 2 || v).map(([l, v]) => <span key={l as string}>{l} <b style={{ ...num, fontWeight: 600, color: "#1A1A1A" }}>{fmtMoney(v as number)}</b></span>)}
        <span role="link" tabIndex={0} onClick={() => navigate(`/wiki/contractors/${m.master_id}`)} onKeyDown={e => e.key === "Enter" && navigate(`/wiki/contractors/${m.master_id}`)}
          style={{ marginLeft: isMobile ? 0 : "auto", color: "#1A1A1A", textDecoration: "underline", cursor: "pointer" }}>Весь расчёт в карточке</span>
      </div>
    </div>
  );

  const row = (m: any, i: number) => {
    const first = i === 0, open = openId === m.master_id;
    const day = since(m), wait = day ? waited(day) : null;
    const onlyPlan = rank(m) === 1;
    const what = [...new Set((m.open_accruals ?? []).map((o: any) => o.title))].join(", ");
    const waitCell = wait != null && <span style={{ display: "inline-flex", gap: 6, alignItems: "center", whiteSpace: "nowrap" }}>с {fmtDate(day, false)} <Pill tone={wait > LONG_WAIT ? "out" : "neutral"} style={{ fontSize: 11 }}>{days(wait)}</Pill></span>;
    const sum = <span style={{ ...num, fontSize: first ? 20 : isMobile ? 14 : 13, fontWeight: first ? 700 : 600, color: debtColor(m.balance, "out") }}>{fmtMoney(m.balance)}</span>;
    const share = <div title={`Доля от всего долга: ${total ? Math.round(m.balance / total * 100) : 0} %`} style={{ width: isMobile ? 94 : "100%" }}><SegBar height={6} total={total} segments={[{ value: m.balance, color: "#8B3A3A" }]} /></div>;
    const button = <Button size="sm" variant={first ? "primary" : "ghost"} onClick={e => { e.stopPropagation(); startPay(m); }}
      style={{ fontSize: isMobile ? 14 : 13, justifyContent: "center", whiteSpace: "nowrap", ...(isMobile ? { width: "100%", marginTop: 10 } : null) }}>Записать оплату</Button>;
    const caret = <button type="button" aria-expanded={open} aria-label="Из чего сложился долг" style={{ background: "none", border: "none", padding: 0, cursor: "pointer", color: "#6B6355", display: "flex" }}>
      <CaretDown size={13} style={{ transform: open ? "rotate(180deg)" : "none", transition: "transform 0.15s" }} /></button>;
    const name = <>
      {first && <div style={{ ...T.colLabel, color: "#6B6355", marginBottom: 2 }}>{onlyPlan ? "Ждёт дольше всех" : "Заплатить первым"}</div>}
      <div style={{ fontSize: isMobile ? 14 : 13, fontWeight: 500 }}>{m.name}</div>
      <div style={{ fontSize: 11, color: "#6B6355", marginTop: 2 }}>{String(m.role || "подрядчик").toLowerCase()}{onlyPlan && ", по плану сметы"}</div>
    </>;
    return (
      <div key={m.master_id} style={{ borderBottom: "1px solid #F2EFE9" }}>
        <div onClick={() => setOpenId(open ? null : m.master_id)} style={{ cursor: "pointer", background: first ? "#FFF8F5" : undefined, padding: isMobile ? "12px 16px" : "11px 28px",
          ...(isMobile ? {} : { display: "grid", gridTemplateColumns: COLS, gap: 14, alignItems: "center" }) }}>
          {isMobile ? (<>
            <div style={{ display: "flex", gap: 12, alignItems: "center" }}>
              <div style={{ flex: 1, minWidth: 0 }}>{name}
                <div style={{ fontSize: 11, color: "#6B6355", margin: "2px 0 4px" }}>{what}</div>
                <div style={{ fontSize: 11, color: "#6B6355" }}>{wait != null && "ждёт "}{waitCell}</div></div>
              <div style={{ display: "flex", flexDirection: "column", alignItems: "flex-end", gap: 8 }}>{sum}{share}</div>
              {caret}
            </div>
            {(first || open) && button}
          </>) : (<>
            <div style={{ minWidth: 0 }}>{name}</div>
            <div style={{ fontSize: 13, color: "#6B6355", minWidth: 0 }}>{what}</div>
            <div style={{ fontSize: 13, color: "#6B6355" }}>{waitCell}</div>
            {share}<div style={{ textAlign: "right" }}>{sum}</div>{button}{caret}
          </>)}
        </div>
        {open && detail(m)}
      </div>
    );
  };

  /** Не долг, а повод проверить: строка со списком людей внутри. */
  const check = (title: string, hint: string, list: any[], sum: number) => list.length > 0 && (
    <Fold key={title} title={title} sub={hint} note={`${people(list.length)}, ${fmtMoney(sum)}`}>
      {list.map(m => (
        <div key={m.master_id} onClick={() => navigate(`/wiki/contractors/${m.master_id}`)}
          style={{ display: "flex", justifyContent: "space-between", gap: 12, padding: "9px 0", borderTop: "1px solid #F2EFE9", fontSize: 13, cursor: "pointer" }}>
          <span>{m.name} <span style={{ fontSize: 11, color: "#6B6355" }}>начислено {fmtMoney(m.accrued)}, выдано {fmtMoney(m.paid + (m.advance || 0))}</span></span>
          <span style={{ ...num, fontWeight: 600 }}>{fmtMoney(Math.abs(m.balance))}</span>
        </div>
      ))}
    </Fold>
  );
  const by = (f: (m: any) => boolean) => items.filter(f);
  const checks = [
    check("Работа не заведена", "выплачено больше, чем начислено: заведи начисление или пометь выплату авансом", by(m => m.state === "unallocated"), data?.unallocated_total ?? 0),
    check("Авансы у мастеров", "деньги отданы вперёд, работа впереди", by(m => m.state === "advance"), data?.they_owe ?? 0),
    check("Партнёры", "доля от прибыли проекта, в сумму долга не входит", by(m => m.state === "we_owe" && m.kind === "partner"), data?.partners_total ?? 0),
    check("Накладные", "аренда, связь, бухгалтерия: в сумму долга не входят", by(m => m.state === "we_owe" && m.kind === "overhead"), data?.overhead_total ?? 0),
  ].filter(Boolean);

  return (
    <div>
      {owe.length > 0 && !isMobile && (
        <div style={{ display: "grid", gridTemplateColumns: COLS, gap: 14, padding: "8px 28px", borderBottom: "1px solid #EDEBE6" }}>
          <span style={T.colLabel}>Кому</span><span style={T.colLabel}>За что</span><span style={T.colLabel}>Ждёт оплаты</span>
          <span style={{ ...T.colLabel, gridColumn: "span 2", textAlign: "right" }}>Доля долга и остаток</span>
        </div>
      )}
      {owe.length ? owe.map(row) : <EmptyState compact title="Никому не должны" />}
      {checks.length > 0 && <div style={{ padding: isMobile ? "24px 16px 8px" : "28px 28px 8px" }}>
        <div style={T.title}>Проверить</div>
        <div style={{ fontSize: 11, color: "#6B6355", marginTop: 3 }}>в сумму «Мы должны» не входит</div></div>}
      {checks}
      {/* Остаток уже лежит расходом «ещё должны»: оплачиваем его, второй расход задвоил бы себестоимость */}
      {pay && pay.unpaid.length > 0 && <PayAcceptedModal orderId={pay.orderId} orderTitle={pay.title} masterName={pay.master.name}
        unpaid={pay.unpaid} rest={pay.amount} onClose={() => setPay(null)} onDone={paid} />}
      {pay && !pay.unpaid.length && <ExpenseModal orderId={pay.orderId} existingExpenses={spent?.items ?? []} saving={save.isPending} onClose={() => setPay(null)} onSave={d => save.mutate(d)}
        defaults={{ title: `Оплата: ${pay.master.name}`, amount: pay.amount, master_id: pay.master.master_id, category: pay.master.kind === "supplier" ? "material" : "work" }}
        note={<>Заказ «{pay.title}». {save.isError ? <b style={{ color: "#8B3A3A" }}>{errText(save.error)}</b> : "Платёж с р/с лучше разнести в «Разноске»: там он свяжется с выпиской."}</>} />}
    </div>
  );
}
