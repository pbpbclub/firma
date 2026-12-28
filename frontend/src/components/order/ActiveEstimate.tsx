/**
 * Действующая смета заказа: её строки с планом, оплаченным и остатком, внутри строки —
 * платежи по ней. Прежние версии и их строки свёрнуты: в расчёт они не входят.
 *
 * Остаток строки считает сервер (`rest`, та же формула, что в «Осталось потратить»).
 */
import { useState, type ReactNode } from "react";
import { useNavigate } from "react-router-dom";
import { CaretDown, Plus, PencilSimple, ArrowsSplit, Trash, LinkSimple } from "@phosphor-icons/react";
import { useIsMobile } from "../ui/responsive";
import { Button } from "../ui/Button";
import { IconButton } from "../ui/IconButton";
import { Fold } from "../ui/Fold";
import { Pill } from "../ui/Pill";
import { MONO } from "../ui/Num";
import { T } from "../ui/type";
import { MasterLink } from "../ui/links";
import { fmtMoney, fmtDate } from "../ui/format";
import { clientPrice } from "../ui/priceMath";
import { EXPENSE_CATEGORIES } from "../ExpenseModal";

// A1/A2 (ТЗ 24.08.2026): «чем закрыт расход». cash и пустое — обычная оплата,
// бейджа не требует; остальное стоит отметить, иначе строка читается как выплата.
const SETTLED_BADGES: Record<string, { l: string; hint: string }> = {
  advance:     { l: "авансом",  hint: "Закрыто ранее выданным авансом: себестоимость выросла, сальдо подрядчика не двигалось" },
  offset:      { l: "зачётом",  hint: "Взаимозачёт: денег не было, наш долг подрядчику погашен" },
  third_party: { l: "за него",  hint: "Закрыто оплатой, которую мы сделали за него третьему лицу" },
  none:        { l: "не оплачено", hint: "Работа принята, деньги не уходили — долг остаётся" },
};

const num: React.CSSProperties = { fontFamily: MONO, fontVariantNumeric: "tabular-nums", whiteSpace: "nowrap", textAlign: "right" };
const COLS = "minmax(0, 1fr) 104px 104px 104px 16px";

export type ExpenseActions = { edit: (e: any) => void; split: (e: any) => void; remove: (e: any) => void; link?: (e: any) => void };

/** Расход внутри строки сметы: дата, что, кому, сумма и действия. */
function ExpenseLine({ e, act }: { e: any; act: ExpenseActions }) {
  const cat = EXPENSE_CATEGORIES.find(c => c.v === e.category)?.l ?? e.category;
  const settled = SETTLED_BADGES[e.settled_by as string];
  return (
    <div style={{ display: "flex", gap: 10, alignItems: "center", flexWrap: "wrap", padding: "8px 0", borderTop: "1px solid #EDEBE6" }}>
      <div style={{ flex: "1 1 220px", minWidth: 0 }}>
        <div style={{ fontSize: 13, overflowWrap: "anywhere" }}>
          {e.title}
          {(e.finance_tx_id || e.zenmoney_tx_id) && <LinkSimple size={11} style={{ color: "#4A7C59", marginLeft: 5 }} aria-label="Привязан к операции" />}
        </div>
        <div style={{ fontSize: 11, color: "#6B6355", marginTop: 2, display: "flex", gap: 6, flexWrap: "wrap", alignItems: "center" }}>
          <span>{fmtDate(e.expense_date)}, {String(cat).toLowerCase()}{e.supplier && <>, <MasterLink id={e.master_id}>{e.supplier}</MasterLink></>}</span>
          {settled && <span title={settled.hint}><Pill style={{ fontSize: 11 }}>{settled.l}</Pill></span>}
          {e.payment_source === "cash_fund" && <Pill style={{ fontSize: 11 }}>нал</Pill>}
          {e.payment_source === "accountable" && <Pill style={{ fontSize: 11 }}>под отчёт</Pill>}
        </div>
      </div>
      <div style={{ ...num, fontSize: 13, fontWeight: 600 }}>{fmtMoney(e.amount)}</div>
      <div style={{ display: "flex", gap: 2, alignItems: "center" }}>
        {act.link && e.settled_by !== "none" && !e.extra_id && <Button size="sm" onClick={() => act.link!(e)} style={{ fontSize: 13 }}>Привязать</Button>}
        <IconButton icon={PencilSimple} title="Изменить расход" iconSize={14} onClick={() => act.edit(e)} />
        <IconButton icon={ArrowsSplit} title="Разбить на категории" iconSize={14} onClick={() => act.split(e)} />
        <IconButton icon={Trash} title="Удалить расход" tone="danger" iconSize={14} onClick={() => act.remove(e)} />
      </div>
    </div>
  );
}

/** Строка таблицы, раскрывается в свои платежи. */
function Row({ title, sub, plan, paid, rest, children, total }: {
  title: ReactNode; sub?: ReactNode; plan: ReactNode; paid: ReactNode; rest: ReactNode; children?: ReactNode; total?: boolean;
}) {
  const isMobile = useIsMobile();
  const [open, setOpen] = useState(false);
  const x = isMobile ? 16 : 28;
  const cell: React.CSSProperties = { ...num, fontSize: 13, fontWeight: total ? 600 : 400, color: total ? "#1A1A1A" : "#6B6355" };
  return (
    <div style={{ borderBottom: "1px solid #F2EFE9", background: total ? "#FAF8F5" : undefined }}>
      <div onClick={children ? () => setOpen(v => !v) : undefined}
        style={{ display: "grid", gridTemplateColumns: isMobile ? "minmax(0, 1fr) auto 16px" : COLS, gap: isMobile ? "4px 12px" : 8, alignItems: "center",
                 padding: `11px ${x}px`, cursor: children ? "pointer" : "default" }}>
        <div style={{ minWidth: 0 }}>
          <div style={{ fontSize: isMobile ? 14 : 13, fontWeight: total ? 600 : 500, overflowWrap: "anywhere" }}>{title}</div>
          {sub && <div style={{ fontSize: 11, color: "#6B6355", marginTop: 2 }}>{sub}</div>}
          {isMobile && <div style={{ fontSize: 11, color: "#6B6355", marginTop: 2 }}>план {plan}, оплачено {paid}</div>}
        </div>
        {!isMobile && <><div style={cell}>{plan}</div><div style={{ ...cell, color: "#1A1A1A" }}>{paid}</div></>}
        <div style={{ ...num, fontSize: isMobile ? 14 : 13, fontWeight: 600 }}>{rest}</div>
        {children ? <button type="button" aria-label={open ? "Свернуть" : "Показать платежи"} aria-expanded={open}
            style={{ background: "none", border: "none", padding: 0, cursor: "pointer", color: "#6B6355", display: "flex", justifyContent: "center" }}>
            <CaretDown size={13} style={{ transform: open ? "rotate(180deg)" : "none", transition: "transform 0.15s" }} /></button> : <span />}
      </div>
      {open && <div style={{ padding: `0 ${x}px 10px`, background: "#FAF8F5" }}>{children}</div>}
    </div>
  );
}

/** Принято, но не оплачено (settled_by='none'): в себестоимости есть, в «Оплачено» не идёт. */
const owedOf = (o: any): number => o.settled?.none || 0;
const Owed = ({ sum }: { sum: number }) => <span style={{ color: "#8B3A3A", whiteSpace: "nowrap" }}>не оплачено {fmtMoney(sum)}</span>;
/** То же в узкой колонке «Осталось»: сумма, под ней подпись. */
const OwedCell = ({ sum }: { sum: number }) => <span style={{ color: "#8B3A3A" }}>{fmtMoney(sum)}<span style={{ display: "block", fontSize: 11, fontWeight: 400, fontFamily: "inherit" }}>не оплачено</span></span>;
/** Принято, а оплаты на эту часть в заказе не видно. Не «должны»: деньги могли уйти вне заказа. */
const NoPayCell = ({ sum }: { sum: number }) => <span title="Работа принята, но оплаты на эту сумму в заказе нет. Сколько всего должны человеку, видно в «Мы должны».">{fmtMoney(sum)}<span style={{ display: "block", fontSize: 11, fontWeight: 400, fontFamily: "inherit", color: "#6B6355" }}>нет оплаты</span></span>;
const DASH = <span style={{ color: "#C8C0B0" }}>—</span>;

export function ActiveEstimate({ order, estimates, obligations, expenses, act, onLink, onExpense, onNewSet, creating, setActions, error }: {
  order: any; estimates: any[]; obligations: any; expenses: any[];
  act: ExpenseActions; onLink: (e: any) => void; onExpense: () => void;
  onNewSet: () => void; creating: boolean; setActions: (s: any) => ReactNode; error?: string;
}) {
  const isMobile = useIsMobile();
  const navigate = useNavigate();
  const x = isMobile ? 16 : 28;
  const activeId = obligations?.active_set?.id;
  const active = estimates.find(s => s.id === activeId);
  const others = estimates.filter(s => s.id !== activeId);
  const all: any[] = obligations?.items ?? [];
  // Внесённые руками строки (без сметы) — тоже живые: показываем вместе с действующими.
  const lines = all.filter(o => o.set_id === activeId || !o.set_id);
  const past = all.filter(o => o.set_id && o.set_id !== activeId);
  const of = (cid: string) => expenses.filter(e => e.creditor_id === cid);
  const known = new Set(lines.map(o => o.creditor_id));
  const pastIds = new Set(past.map(o => o.creditor_id));
  const loose = expenses.filter(e => !known.has(e.creditor_id));
  // Остаток мог обнулиться этим же расходом (сервер учёл его по имени) — строка всё равно подходит.
  const canLink = lines.some(o => ["open", "partial"].includes(o.status));
  const approved = active?.status === "approved";
  const at = estimates.findIndex(s => s.id === activeId) + 1;

  // Колонка складывается в итог: открытый остаток + принятое без денег. Из чего он, если вперемешку, — под названием.
  const noPayOf = (o: any) => (o.accepted_rest > 1 ? o.accepted_rest : 0);
  const leftOf = (o: any) => (o.rest || 0) + owedOf(o) + noPayOf(o);
  const mixed = (o: any) => [o.rest > 0, owedOf(o) > 0, noPayOf(o) > 0].filter(Boolean).length > 1;
  const rest = (o: any) => mixed(o) ? fmtMoney(leftOf(o)) : owedOf(o) > 0 ? <OwedCell sum={owedOf(o)} /> : noPayOf(o) ? <NoPayCell sum={noPayOf(o)} /> : ["open", "partial"].includes(o.status)
    ? (o.rest > 0 ? fmtMoney(o.rest) : <span style={{ color: "#4A7C59" }}>оплачено</span>)
    : o.paid > 0 && o.paid + 1 >= o.planned_amount || o.closed_reason === "paid_in_full"
      ? <span style={{ color: "#4A7C59" }}>оплачено</span>
      : <span style={{ color: "#6B6355", fontWeight: 400 }}>{o.closed_reason === "recognized" ? "принято" : "закрыто"}</span>;
  const lineRow = (o: any) => {
    const mine = of(o.creditor_id);
    const actual = (o.actual_executors || []).join(", ");
    // Оплата, которую сервер учёл, а расходом по строке она не записана.
    const extra = o.rest > 0 || o.status !== "closed" ? Math.round((o.planned_amount - o.rest - o.paid) * 100) / 100 : 0;
    return (
      <Row key={o.creditor_id} title={o.title}
        sub={<>{o.divergence && actual ? <>по смете {o.planned_executor || "не назначен"}, делал <b style={{ fontWeight: 600, color: "#1A1A1A" }}>{actual}</b></> : o.planned_executor || actual || "исполнитель не назначен"}
          {o.set_id ? "" : ", внесено вручную"}{extra > 1 && <>. Ещё {fmtMoney(extra)} оплачено без расхода по этой строке</>}
          {mixed(o) && owedOf(o) > 0 && <>. Принято, <Owed sum={owedOf(o)} /></>}
          {mixed(o) && noPayOf(o) > 0 && <>. На {fmtMoney(noPayOf(o))} нет оплаты в заказе</>}</>}
        plan={fmtMoney(o.planned_amount)} paid={fmtMoney(o.paid - owedOf(o))} rest={rest(o)}>
        {mine.length ? mine.map(e => <ExpenseLine key={e.id} e={e} act={act} />)
          : <div style={{ fontSize: 11, color: "#6B6355", padding: "4px 0" }}>Расходов по этой строке нет.</div>}
      </Row>
    );
  };
  const sum = (k: string) => lines.reduce((a, o) => a + (o[k] || 0), 0);
  // Строки без получателя (внутренние работы) обязательств не рождают — без этой строки
  // итог не сошёлся бы с себестоимостью сметы.
  const inside = approved && lines.length ? Math.round(((order.plan_fact?.cost_plan_estimate ?? 0) - lines.filter(o => o.set_id).reduce((a, o) => a + o.planned_amount, 0)) * 100) / 100 : 0;
  const owed = lines.reduce((a, o) => a + owedOf(o), 0);
  const noPay = lines.reduce((a, o) => a + noPayOf(o), 0);
  const looseOwed = loose.reduce((a, e) => a + (e.settled_by === "none" ? e.amount : 0), 0);
  const looseSum = loose.reduce((a, e) => a + e.amount, 0) - looseOwed;

  const setRow = (s: any) => {
    const bank = s.payment_type === "bank";
    const sale = (s.items ?? []).reduce((a: number, it: any) => a + clientPrice(it.sale_price || 0, bank, s.bank_pct ?? 13), 0);
    const cost = (s.items ?? []).reduce((a: number, it: any) => a + (it.cost_total || 0), 0);
    return (
      <div key={s.id} onClick={() => navigate(`/orders/${order.id}/estimate?set=${s.id}`)}
        style={{ display: "flex", gap: 12, alignItems: "center", flexWrap: "wrap", padding: "10px 0", borderTop: "1px solid #F2EFE9", cursor: "pointer" }}>
        <span style={{ flex: "1 1 200px", minWidth: 0 }}>
          <span style={{ fontSize: 13, fontWeight: 500 }}>{s.title || `Смета ${estimates.indexOf(s) + 1}`}</span>
          <span style={{ display: "block", fontSize: 11, color: "#6B6355", marginTop: 2 }}>{s.status === "superseded" ? "заменена" : "черновик"}{s.created_at && `, ${fmtDate(s.created_at)}`}, себестоимость {fmtMoney(cost)}</span>
        </span>
        <span onClick={e => e.stopPropagation()} style={{ display: "flex", gap: 6 }}>{setActions(s)}</span>
        <span style={{ ...num, fontSize: 13 }}>{fmtMoney(sale)}</span>
      </div>
    );
  };

  return (
    <div>
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 12, flexWrap: "wrap", padding: `20px ${x}px 14px` }}>
        <div style={{ minWidth: 0 }}>
          <div style={{ display: "flex", gap: 10, alignItems: "center", flexWrap: "wrap" }}>
            <span style={T.title}>{active ? "Действующая смета" : "Расходы заказа"}</span>
            {active && <Pill tone={approved ? "ok" : "soon"} style={{ fontSize: 11 }}>{approved ? "Согласована" : "Не согласована"}</Pill>}
          </div>
          {active && <div style={{ fontSize: 11, color: "#6B6355", marginTop: 4 }}>
            {active.title || `Смета ${at}`}{estimates.length > 1 && `, ${at}-я из ${estimates.length}`}. Цена, план и прибыль считаются только по ней.</div>}
        </div>
        <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
          {active && setActions(active)}
          {active && <Button size="sm" style={{ fontSize: 13 }} onClick={() => navigate(`/orders/${order.id}/estimate?set=${active.id}`)}>Открыть</Button>}
          <Button size="sm" style={{ fontSize: 13 }} onClick={onExpense}><Plus size={12} /> Расход</Button>
        </div>
      </div>
      {error && <div style={{ fontSize: 13, color: "#8B3A3A", padding: `0 ${x}px 12px` }}>{error}</div>}

      {(active || loose.length > 0) && !isMobile && (
        <div style={{ display: "grid", gridTemplateColumns: COLS, gap: 8, padding: `8px ${x}px`, borderBottom: "1px solid #EDEBE6" }}>
          <div style={T.colLabel}>Строка сметы</div>
          {["План", "Оплачено", "Осталось"].map(h => <div key={h} style={{ ...T.colLabel, textAlign: "right" }}>{h}</div>)}
        </div>
      )}
      {lines.map(lineRow)}
      {/* Смета не согласована либо транзит: обязательств нет, показываем позиции сметы */}
      {!lines.length && active && (active.items ?? []).map((it: any) => (
        <Row key={it.id} title={it.title} sub={it.quantity > 1 ? `${it.quantity} шт.` : undefined} plan={fmtMoney(it.cost_total)} paid={DASH} rest={DASH} />
      ))}
      {inside > 1 && <Row title="Без получателя" sub="внутренние работы и позиции одной суммой" plan={fmtMoney(inside)} paid={DASH} rest={DASH} />}
      {lines.length > 0 && <Row total title="Итого по смете" sub={owed > 0 || noPay > 0 ? <>принято: {owed > 0 && <Owed sum={owed} />}{owed > 0 && noPay > 0 && ", "}{noPay > 0 && <span style={{ whiteSpace: "nowrap" }}>нет оплаты на {fmtMoney(noPay)}</span>}</> : undefined} plan={fmtMoney(sum("planned_amount") + Math.max(0, inside))} paid={fmtMoney(sum("paid") - owed)} rest={fmtMoney(sum("rest") + owed + noPay)} />}
      {loose.length > 0 && (
        <Row title="Без строки сметы" sub={loose.length === 1 ? loose[0].title : `расходов: ${loose.length}. Входят в «Потрачено» сверх строк сметы`} plan={DASH} paid={fmtMoney(looseSum)} rest={looseOwed > 0 ? <OwedCell sum={looseOwed} /> : ""}>
          {loose.map(e => <ExpenseLine key={e.id} e={e} act={canLink && !pastIds.has(e.creditor_id) ? { ...act, link: onLink } : act} />)}
        </Row>
      )}
      {!active && !loose.length && <div style={{ fontSize: 13, color: "#6B6355", padding: `4px ${x}px 16px` }}>Расходов пока нет. Списания с р/с разносятся в «Разноске», наличные — кнопкой «Расход».</div>}

      {(others.length > 0 || past.length > 0 || active) && (
        <Fold title={others.some(s => s.status === "draft") ? "Другие версии сметы" : "Прежние версии сметы"}
          note={others.length ? `${others.length}, в расчёт не входят` : "нет"}>
          {others.map(setRow)}
          {past.length > 0 && <div style={{ fontSize: 11, color: "#6B6355", padding: "12px 0 6px", borderTop: "1px solid #F2EFE9" }}>Строки прежних версий: {past.length}</div>}
          {past.map(o => (
            <div key={o.creditor_id} style={{ display: "flex", justifyContent: "space-between", gap: 12, fontSize: 11, color: "#6B6355", padding: "5px 0" }}>
              <span>{o.title}{o.planned_executor && `, ${o.planned_executor}`}</span>
              <span style={num}>план {fmtMoney(o.planned_amount)}{o.paid - owedOf(o) > 0 && `, оплачено ${fmtMoney(o.paid - owedOf(o))}`}{owedOf(o) > 0 && <>, <Owed sum={owedOf(o)} /></>}</span>
            </div>
          ))}
          <Button size="sm" style={{ fontSize: 13, marginTop: 10 }} onClick={onNewSet} disabled={creating}><Plus size={12} /> Новая смета</Button>
        </Fold>
      )}
    </div>
  );
}
