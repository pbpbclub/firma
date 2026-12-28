// Карточка заказа: ход заказа → главное действие и куда уходит цена → действующая
// смета со своими платежами → справа платежи клиента и свёрнутые подробности.
// Акцент на экране один (кит Фирмы, «Акценты и графики», 28.12.2026).
import { useState, useEffect } from "react";
import { MoneyInput, parseMoney } from "../components/ui/MoneyInput";
import { debtColor, T, SP } from "../components/ui/type";
import { Fold } from "../components/ui/Fold";
import { useParams, useNavigate } from "react-router-dom";
import { useQuery, useQueryClient, useMutation } from "@tanstack/react-query";
import { MONO } from "../components/ui/Num";
import { Modal, ConfirmModal } from "../components/ui/Modal";
import { Loading } from "../components/ui/Loading";
import { Button } from "../components/ui/Button";
import { IconButton } from "../components/ui/IconButton";
import { useIsMobile, M } from "../components/ui/responsive";
import { RowCard } from "../components/ui/RowCard";
import { fmtMoney, fmtDate } from "../components/ui/format";
import { ordersApi, customersApi, estimatesApi, expensesApi, paymentsApi, closingDocsApi } from "../api";
import { ObligationsConfirmModal } from "../components/order/ObligationsConfirmModal";
import { errText } from "../components/closing/shared";
import { Plus, Trash, LinkSimple, PencilSimple } from "@phosphor-icons/react";
import { ExpenseModal, EXPENSE_CATEGORIES } from "../components/ExpenseModal";
import { ProfitLadder, PlanFactDuel } from "../components/OrderFinance";
import { TransitPanel } from "../components/order/TransitPanel";
import { OrderStages } from "../components/order/OrderStages";
import { PriceBreakdown } from "../components/order/PriceBreakdown";
import { RemoveExpenseModal, isTxGroup } from "../components/order/RemoveExpenseModal";
import { ActiveEstimate } from "../components/order/ActiveEstimate";
import { LinkExpenseModal, fitsLine } from "../components/order/LinkExpenseModal";
import { DraftModal } from "../components/closing/DraftModal";
import { OrderParams, OrderMeta } from "../components/order/OrderParams";
import type { OrderFormState } from "../components/order/OrderParams";
import { useNavigationGuard, NavigationGuardModal } from "../components/NavigationGuard";
import { Breadcrumbs } from "../components/ui/Breadcrumbs";
import { CardButton } from "../components/CardButton";
import { CompleteOrderButton } from "../components/order/CompleteOrderButton";
import { OrderTimeline } from "../components/order/OrderTimeline";
import { DossiersPanel } from "../components/order/DossiersPanel";
import { ClosingDocsPanel } from "../components/order/ClosingDocsPanel";

// Детализация расхода: разбить одну привязанную сумму на несколько категорий
// (материалы/работы/доставка/прочее). Сумма частей должна сойтись с исходной.
// Часть может уйти и «мимо заказа»: закупка про запас, собственный образец,
// общехозяйственное (ТЗ stock_and_samples). Тогда она не попадёт в себестоимость
// заказа — живой случай: 11 800 ₽ = 9 500 ₽ работы + 2 300 ₽ логотипы про запас.
const SPLIT_TARGETS = [
  { v: "", l: "в заказ" },
  { v: "stock", l: "запас" },
  { v: "sample", l: "образец" },
  { v: "overhead", l: "общехоз" },
  { v: "owner_draw", l: "себе" },
];

// Допработа: что сделали сверх сметы, за сколько и во что обошлось.
/** Платёж клиента вручную. Ключевое поле — «относится к»: без extra_id платёж
 *  ложится в смету, и допработа остаётся с «оплачено 0» при пришедших деньгах. */
function PaymentModal({ extras, debt, saving, onSave, onClose }: {
  extras: any[]; debt: number; saving: boolean;
  onSave: (d: { amount: number; paid_at: string; note: string | null; extra_id: string | null }) => void;
  onClose: () => void;
}) {
  // Остаток долга подставляем сразу: типовое «клиент закрыл остаток» не должно
  // требовать ручного набора цифры, которая выведена на том же экране.
  const [amount, setAmount] = useState(debt > 0 ? String(debt) : "");
  const [date, setDate] = useState(new Date().toISOString().slice(0, 10));
  const [note, setNote] = useState("");
  const [extraId, setExtraId] = useState("");
  const amountNum = parseMoney(amount);
  const valid = !isNaN(amountNum) && amountNum > 0 && !!date;
  const lbl: React.CSSProperties = { fontSize: 10, color: "#A89070", letterSpacing: "0.06em", marginBottom: 5 };
  const inp: React.CSSProperties = { width: "100%", padding: "7px 9px", fontSize: 13, border: "1px solid #EDEBE6",
                                     background: "#fff", color: "#1A1A1A", fontFamily: "inherit", boxSizing: "border-box" };
  return (
    <Modal size="md" eyebrow="ПЛАТЁЖ КЛИЕНТА" onClose={onClose} onCancel={onClose}
      onSave={() => valid && onSave({ amount: amountNum, paid_at: date,
                                      note: note.trim() || null, extra_id: extraId || null })}
      saveLabel="Добавить" saving={saving} canSave={valid}>
      <div style={{ padding: "16px 24px 20px" }}>
        <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 12 }}>
          <div>
            <div style={lbl}>СУММА ₽</div>
            <MoneyInput style={inp} autoFocus value={amount} onChange={setAmount} />
            {debt > 0 && (
              <div style={{ fontSize: 10, color: "#A89070", marginTop: 4 }}>остаток долга {fmtMoney(debt)}</div>
            )}
          </div>
          <div>
            <div style={lbl}>ДАТА</div>
            <input style={inp} type="date" value={date} onChange={e => setDate(e.target.value)} />
          </div>
        </div>
        {extras.length > 0 && (
          <div style={{ marginTop: 14 }}>
            <div style={lbl}>ОТНОСИТСЯ К</div>
            <select style={{ ...inp, cursor: "pointer" }} value={extraId} onChange={e => setExtraId(e.target.value)}>
              <option value="">Смета заказа</option>
              {extras.map((x: any) => <option key={x.id} value={x.id}>Доп: {x.title}</option>)}
            </select>
            <div style={{ fontSize: 10, color: "#A89070", marginTop: 5, lineHeight: 1.5 }}>
              Счёт часто общий на смету и доп — тогда деньги заводятся двумя строками, каждая на своё.
            </div>
          </div>
        )}
        <div style={{ marginTop: 14 }}>
          <div style={lbl}>ПРИМЕЧАНИЕ</div>
          <input style={inp} value={note} onChange={e => setNote(e.target.value)} placeholder="например: аванс 50%" />
        </div>
        <div style={{ fontSize: 10, color: "#A89070", marginTop: 12, lineHeight: 1.6 }}>
          Платёж из банка лучше заводить в «Разноске» — там он свяжется с выпиской.
          Эта форма для наличных и для случаев, когда транзакции в банке нет.
        </div>
      </div>
    </Modal>
  );
}

function ExtraModal({ extra, saving, onSave, onClose }: {
  extra?: any; saving: boolean;
  onSave: (d: { title: string; price: number; cost: number; note: string | null; created_at?: string }) => void;
  onClose: () => void;
}) {
  const [title, setTitle] = useState(extra?.title ?? "");
  // Даты у допа не было вовсе — в ленте заказа ему не на что было опереться.
  const [date, setDate] = useState((extra?.created_at ?? new Date().toISOString()).slice(0, 10));
  const [price, setPrice] = useState(extra?.price != null ? String(extra.price) : "");
  const [cost, setCost]   = useState(extra?.cost != null ? String(extra.cost) : "");
  const [note, setNote]   = useState(extra?.note ?? "");
  const priceNum = parseMoney(price) || 0;
  const costNum  = parseMoney(cost) || 0;
  const valid = title.trim().length > 0 && priceNum >= 0 && costNum >= 0;
  const lbl: React.CSSProperties = { fontSize: 10, color: "#A89070", letterSpacing: "0.06em", marginBottom: 5 };
  const inp: React.CSSProperties = { width: "100%", padding: "7px 9px", fontSize: 13, border: "1px solid #EDEBE6",
                                     background: "#fff", color: "#1A1A1A", fontFamily: "inherit", boxSizing: "border-box" };
  return (
    <Modal size="md" eyebrow={extra ? "ДОПРАБОТА · ПРАВКА" : "НОВАЯ ДОПРАБОТА"} onClose={onClose}
      onCancel={onClose}
      onSave={() => valid && onSave({ title: title.trim(), price: priceNum, cost: costNum,
                                     note: note.trim() || null, created_at: date || undefined })}
      saveLabel={extra ? "Сохранить" : "Добавить"} saving={saving} canSave={valid}>
      <div style={{ padding: "16px 24px 20px" }}>
        <div style={lbl}>ЧТО СДЕЛАЛИ</div>
        <input style={inp} autoFocus value={title} onChange={e => setTitle(e.target.value)}
          placeholder="Например: сверление отверстий в скамейках" />
        <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 12, marginTop: 14 }}>
          <div>
            <div style={lbl}>ЦЕНА ДЛЯ ЗАКАЗЧИКА ₽</div>
            <MoneyInput style={inp} value={price} onChange={setPrice} />
          </div>
          <div>
            <div style={lbl}>СЕБЕСТОИМОСТЬ ₽</div>
            <MoneyInput style={inp} value={cost} onChange={setCost} />
          </div>
        </div>
        <div style={{ marginTop: 14, maxWidth: 200 }}>
          <div style={lbl}>КОГДА</div>
          <input style={inp} type="date" value={date} onChange={e => setDate(e.target.value)} />
        </div>
        <div style={{ marginTop: 14 }}>
          <div style={lbl}>ЗАМЕТКА</div>
          <input style={inp} value={note} onChange={e => setNote(e.target.value)}
            placeholder="Например: забрал с объекта, вернул на следующий день" />
        </div>
        <div style={{ marginTop: 14, fontSize: 11, color: "#6B6355", lineHeight: 1.5 }}>
          Смета не меняется: доп добавляется к цене заказа отдельной строкой, поэтому оплата
          за него не выглядит переплатой. Статус заказа тоже не меняется — доп можно завести
          и по уже завершённому заказу. Расходы по допу отмечаются в форме расхода
          («относится к»), чтобы не портить маржу основного заказа.
        </div>
      </div>
    </Modal>
  );
}

function SplitExpenseModal({ expense, saving, onSave, onClose }: {
  expense: any; saving: boolean;
  onSave: (parts: { amount: number; category: string; title?: string | null; purpose?: string | null }[]) => void;
  onClose: () => void;
}) {
  type Part = { amount: string; category: string; title: string; purpose: string };
  const [parts, setParts] = useState<Part[]>([
    { amount: String(expense.amount ?? ""), category: expense.category || "material", title: "", purpose: "" },
    { amount: "", category: "work", title: "", purpose: "" },
  ]);
  const patch = (i: number, p: Partial<Part>) => setParts(parts.map((x, j) => (j === i ? { ...x, ...p } : x)));
  const sum = parts.reduce((s, p) => s + (parseMoney(p.amount) || 0), 0);
  const diff = Math.round(((expense.amount || 0) - sum) * 100) / 100;
  const valid = parts.length >= 2 && parts.every(p => (parseMoney(p.amount) || 0) > 0) && Math.abs(diff) < 0.01;
  const addPart = () => setParts([...parts, { amount: diff > 0 ? String(diff) : "", category: "other", title: "", purpose: "" }]);
  const outOfOrder = parts.filter(p => p.purpose).reduce((s, p) => s + (parseMoney(p.amount) || 0), 0);
  return (
    <Modal size="lg" eyebrow="ДЕТАЛИЗАЦИЯ РАСХОДА" onClose={onClose}
      onCancel={onClose} onSave={() => valid && onSave(parts.map(p => ({
        amount: parseMoney(p.amount), category: p.category, title: p.title.trim() || null,
        purpose: p.purpose || null,
      })))}
      saveLabel={saving ? "Разбиваем..." : "Разбить"} saving={saving} canSave={valid}>
      <div style={{ padding: "18px 24px" }}>
        <div style={{ fontSize: 12, color: "#6B6355", marginBottom: 14 }}>
          «{expense.title}» — <span style={{ fontFamily: MONO, fontWeight: 600, color: "#1A1A1A" }}>{fmtMoney(expense.amount)}</span>
          <span style={{ color: "#A89070" }}> → на что ушло:</span>
        </div>
        {parts.map((p, i) => (
          <div key={i} style={{ display: "flex", gap: 8, alignItems: "center", marginBottom: 8 }}>
            <MoneyInput value={p.amount} onChange={v => patch(i, { amount: v })} placeholder="сумма"
              style={{ width: 110, border: "1px solid #EDEBE6", padding: "6px 8px", fontSize: 12, outline: "none" }} />
            <div style={{ display: "flex" }}>
              {EXPENSE_CATEGORIES.map(c => (
                <button type="button" key={c.v} onClick={() => patch(i, { category: c.v })}
                  style={{ fontSize: 10.5, padding: "6px 10px", cursor: "pointer", fontFamily: "inherit",
                           border: "1px solid #EDEBE6", marginLeft: -1,
                           background: p.category === c.v ? "#1A1A1A" : "#fff",
                           color: p.category === c.v ? "#fff" : "#6B6355" }}>
                  {c.l}
                </button>
              ))}
            </div>
            <select value={p.purpose} onChange={e => patch(i, { purpose: e.target.value })}
              title="Куда отнести часть: в этот заказ или мимо заказов"
              style={{ border: "1px solid #EDEBE6", padding: "6px 6px", fontSize: 11, outline: "none",
                       fontFamily: "inherit", background: p.purpose ? "#FAF8F5" : "#fff",
                       color: p.purpose ? "#E8592A" : "#6B6355", cursor: "pointer" }}>
              {SPLIT_TARGETS.map(t => <option key={t.v} value={t.v}>{t.l}</option>)}
            </select>
            <input value={p.title} onChange={e => patch(i, { title: e.target.value })} placeholder="название (опц.)"
              style={{ flex: 1, minWidth: 90, border: "1px solid #EDEBE6", padding: "6px 8px", fontSize: 12, outline: "none" }} />
            {parts.length > 2 && (
              <button type="button" onClick={() => setParts(parts.filter((_, j) => j !== i))}
                style={{ background: "none", border: "none", cursor: "pointer", color: "#C8C0B0", padding: 3, display: "flex" }}>
                <Trash size={12} />
              </button>
            )}
          </div>
        ))}
        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginTop: 12 }}>
          <button type="button" onClick={addPart}
            style={{ display: "flex", alignItems: "center", gap: 5, fontSize: 11, padding: "5px 10px",
                     border: "1px solid #EDEBE6", background: "#fff", color: "#6B6355", cursor: "pointer", fontFamily: "inherit" }}>
            <Plus size={11} /> часть
          </button>
          <div style={{ fontSize: 11, fontFamily: MONO, color: Math.abs(diff) < 0.01 ? "#4A7C59" : "#8B3A3A" }}>
            {outOfOrder > 0 && Math.abs(diff) < 0.01 && (
              <span style={{ color: "#A89070", marginRight: 10 }}>
                мимо заказа {fmtMoney(outOfOrder)} →
              </span>
            )}
            {Math.abs(diff) < 0.01 ? `✓ ${fmtMoney(sum)} — сходится` :
              diff > 0 ? `осталось распределить ${fmtMoney(diff)}` :
                         `перебор на ${fmtMoney(Math.abs(diff))}`}
          </div>
        </div>
      </div>
    </Modal>
  );
}

export default function OrderDetail() {
  const { id } = useParams<{ id: string }>();
  const navigate = useNavigate();
  const qc = useQueryClient();
  // «Расчёты с клиентом закрыты» — завершённый/отменённый заказ с непривязанным
  // остатком перестаёт висеть в «Нам должны». Не скидка: цена и маржа не меняются.
  const [settleOpen, setSettleOpen] = useState(false);
  const [settleNote, setSettleNote] = useState("");
  const invalidateDebt = () => {
    qc.invalidateQueries({ queryKey: ["order-detail", id] });
    qc.invalidateQueries({ queryKey: ["debtors"] });
    qc.invalidateQueries({ queryKey: ["orders-v2"] });
  };
  const settleMutation = useMutation({
    mutationFn: () => ordersApi.settle(id!, settleNote),
    onSuccess: () => { setSettleOpen(false); setSettleNote(""); invalidateDebt(); },
  });
  const unsettleMutation = useMutation({ mutationFn: () => ordersApi.unsettle(id!), onSuccess: invalidateDebt });
  const [form, setForm] = useState<OrderFormState | null>(null);
  const [isDirty, setIsDirty] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const blocker = useNavigationGuard(isDirty);

  const { data: order, isLoading } = useQuery({
    queryKey: ["order-detail", id],
    queryFn: () => ordersApi.get(id!),
    enabled: !!id,
  });

  const { data: customers = [] } = useQuery({
    queryKey: ["customers", ""],
    queryFn: () => customersApi.list(""),
  });

  const { data: estimates = [] } = useQuery({
    queryKey: ["order-estimates", id],
    queryFn: () => ordersApi.estimate(id!),
    enabled: !!id,
  });

  useEffect(() => {
    if (order && !form) {
      setForm({
        title: order.title || "",
        status: order.status || "draft",
        brand: order.brand || "",
        activity: order.activity || "production",
        priority: order.priority || "normal",
        deadline: order.deadline ? order.deadline.split("T")[0] : "",
        discount: order.discount ? String(order.discount) : "",
        discount_note: order.discount_note || "",
        customer_id: order.customer_id ? String(order.customer_id) : "",
        price_plan: order.price_plan != null ? String(order.price_plan) : "",
        cost_plan: order.cost_plan != null ? String(order.cost_plan) : "",
      });
    }
  }, [order]);

  const saveMutation = useMutation({
    mutationFn: (data: Record<string, any>) => ordersApi.update(id!, data),
    onSuccess: () => {
      setIsDirty(false);
      qc.invalidateQueries({ queryKey: ["order-detail", id] });
      qc.invalidateQueries({ queryKey: ["orders-v2"] });
    },
  });

  // ── Фактические траты ──────────────────────────────────────────────────
  const [expenseModal, setExpenseModal] = useState<{ open: boolean; item?: any } | null>(null);
  const [delExpense, setDelExpense] = useState<any>(null);

  const { data: expensesData } = useQuery({
    queryKey: ["order-expenses", id],
    queryFn: () => expensesApi.list(id!),
    enabled: !!id,
  });

  // План/факт по строкам сметы (обязательства): кто планировался vs кто исполнил.
  const { data: obligationsData } = useQuery({
    queryKey: ["order-obligations", id],
    queryFn: () => ordersApi.obligations(id!),
    enabled: !!id,
  });

  // Факт меняет план-факт и маржу → инвалидируем и карточку, и списки.
  const invalidateFact = () => {
    qc.invalidateQueries({ queryKey: ["order-expenses", id] });
    qc.invalidateQueries({ queryKey: ["order-timeline"] });
    qc.invalidateQueries({ queryKey: ["order-obligations", id] });
    qc.invalidateQueries({ queryKey: ["order-detail", id] });
    qc.invalidateQueries({ queryKey: ["orders-v2"] });
    qc.invalidateQueries({ queryKey: ["orders-plan-fact-summary"] });
    qc.invalidateQueries({ queryKey: ["ledger-balances"] });
    qc.invalidateQueries({ queryKey: ["creditors"] });       // откат и правка расхода возвращают долг
  };

  const saveExpense = useMutation({
    mutationFn: (data: any) => expenseModal?.item
      ? expensesApi.update(id!, expenseModal.item.id, data)
      : expensesApi.create(id!, data),
    onSuccess: () => { invalidateFact(); setExpenseModal(null); },
  });

  const removeExpense = useMutation({
    mutationFn: (e: any) => expensesApi.delete(id!, e.id, isTxGroup(e)),
    onSuccess: () => { invalidateFact(); setDelExpense(null); },
  });

  const [splitExpense, setSplitExpense] = useState<any>(null);
  const doSplit = useMutation({
    mutationFn: (parts: { amount: number; category: string; title?: string | null }[]) =>
      expensesApi.split(id!, splitExpense.id, parts),
    onSuccess: () => { invalidateFact(); setSplitExpense(null); },
  });

  // ── Допработы (ТЗ extra_works 01.08.2026) ──────────────────────────────
  // Работы сверх утверждённой сметы: заводятся в любой момент, в том числе по
  // завершённому заказу. Смета при этом не переписывается — цена заказа
  // считается как «смета + допы» (бэкенд, _margin).
  const [extraModal, setExtraModal] = useState<{ open: boolean; item?: any } | null>(null);
  const [delExtra, setDelExtra] = useState<any>(null);
  const extras: any[] = order?.extras ?? [];

  const saveExtra = useMutation({
    mutationFn: (d: any) => extraModal?.item
      ? ordersApi.updateExtra(id!, extraModal.item.id, d)
      : ordersApi.addExtra(id!, d),
    onSuccess: () => { invalidateFact(); setExtraModal(null); },
  });
  const removeExtra = useMutation({
    mutationFn: (x: any) => ordersApi.deleteExtra(id!, x.id),
    onSuccess: () => { invalidateFact(); setDelExtra(null); },
  });

  // ── Платежи клиента ────────────────────────────────────────────────────
  // До 24.08.2026 блок был read-only, и extra_id платежа заполнить было нечем:
  // «оплачено» у допработы всегда показывало 0, хотя деньги приходили (счёт
  // 081-Н/26, 8 000 ₽ за двойную печать). Бэк принимал поле с самого начала.
  const [payModal, setPayModal] = useState<boolean>(false);
  const [delPayment, setDelPayment] = useState<any>(null);

  const savePayment = useMutation({
    mutationFn: (d: any) => ordersApi.addPayment(id!, d),
    onSuccess: () => { invalidateFact(); setPayModal(false); },
  });
  const removePayment = useMutation({
    // Разнесённое поступление откатываем группой — транзакция вернётся в инбокс
    // «Разноски», как это делает откат расхода (expensesApi.delete с group).
    mutationFn: (p: any) => p.group_id && p.siblings?.length
      ? paymentsApi.deleteGroup(p.group_id)
      : ordersApi.deletePayment(id!, p.id),
    onSuccess: () => { invalidateFact(); setDelPayment(null); },
  });

  // ── Утверждение сметы (актуализация) ───────────────────────────────────
  const [approveError, setApproveError] = useState("");
  const approveSet = useMutation({
    mutationFn: (setId: string) => estimatesApi.approveSet(setId),
    onSuccess: () => {
      setApproveError("");
      invalidateFact();
      qc.invalidateQueries({ queryKey: ["order-estimates", id] });
      qc.invalidateQueries({ queryKey: ["estimates-review-queue"] });
    },
    onError: (e: any) => setApproveError(e?.response?.data?.detail || "Не удалось утвердить смету"),
  });

  // ── Резерв под материалы ───────────────────────────────────────────────
  const [reserveEdit, setReserveEdit] = useState<string | null>(null);
  const invalidateReserve = () => {
    qc.invalidateQueries({ queryKey: ["order-detail", id] });
    qc.invalidateQueries({ queryKey: ["orders-v2"] });
    qc.invalidateQueries({ queryKey: ["free-cash"] });
  };
  // Смена статуса из баннеров «ждёт оплаты» / «оплата пришла». Оба перехода —
  // только по клику Юры: система подсказывает, но не переводит сама.
  const setStatusMutation = useMutation({
    mutationFn: (st: string) => ordersApi.updateStatus(id!, st),
    onSuccess: () => refreshOrder(),
  });

  // Основная смета — ручной выбор Юры: остальные варианты остаются живыми черновиками
  const setPrimary = useMutation({
    mutationFn: (setId: string) => estimatesApi.setPrimary(setId),
    onSuccess: () => { qc.invalidateQueries({ queryKey: ["order-detail", id] }); qc.invalidateQueries({ queryKey: ["order-estimates", id] }); },
  });
  const unsetPrimary = useMutation({
    mutationFn: (setId: string) => estimatesApi.unsetPrimary(setId),
    onSuccess: () => { qc.invalidateQueries({ queryKey: ["order-detail", id] }); qc.invalidateQueries({ queryKey: ["order-estimates", id] }); },
  });

  const setReserve = useMutation({
    mutationFn: (amount: number) => ordersApi.reserve(id!, amount),
    onSuccess: () => { invalidateReserve(); setReserveEdit(null); },
  });
  const releaseReserve = useMutation({
    mutationFn: () => ordersApi.releaseReserve(id!),
    onSuccess: () => invalidateReserve(),
  });

  // Заказ с деньгами не удаляется (409 order_has_money) — то же окно предлагает архив.
  const [archiveConfirm, setArchiveConfirm] = useState<any>(null);
  const deleteMutation = useMutation({
    mutationFn: () => ordersApi.delete(id!),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["orders-v2"] });
      navigate("/orders");
    },
  });
  const hasMoney = (deleteMutation.error as any)?.response?.data?.detail?.code === "order_has_money";
  const archiveMutation = useMutation({
    mutationFn: (opts?: { close_obligations: boolean; only_ids: string[] }) => ordersApi.archive(id!, opts),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ["orders-v2"] });
      qc.invalidateQueries({ queryKey: ["creditors"] });
      navigate("/orders");
    },
    onError: (e: any) => {
      const d = e?.response?.data?.detail;
      if (d?.code === "obligations_unpaid") { setConfirmDelete(false); setArchiveConfirm(d); }
    },
  });
  const closeDelete = () => { setConfirmDelete(false); deleteMutation.reset(); archiveMutation.reset(); };

  const addEstimateMutation = useMutation({
    mutationFn: () => estimatesApi.createSet(id!),
    onSuccess: (newSet: any) => {
      navigate(`/orders/${id}/estimate?set=${newSet.id}`);
    },
  });

  const handleSave = () => {
    if (!form) return;
    saveMutation.mutate({
      title: form.title.trim() || undefined,
      brand: form.brand || null,
      activity: form.activity || "production",
      priority: form.priority,
      deadline: form.deadline || null,
      discount: parseFloat(form.discount) || 0,
      discount_note: form.discount_note || null,
      customer_id: form.customer_id && form.customer_id !== "__new__" ? form.customer_id : null,
    });
  };

  const field = (f: Partial<OrderFormState>) => { setForm(prev => prev ? { ...prev, ...f } : prev); setIsDirty(true); };

  const paidTotal = order?.payments?.reduce((s: number, p: any) => s + p.amount, 0) ?? 0;
  // Активный черновик (план считается по нему): помеченный основным, иначе последний
  // не-superseded draft. Тот же порядок, что у _active_set на бэке.
  const drafts = (estimates as any[]).filter((s: any) => s.status === "draft");
  const activeDraft = order?.plan_source === "draft"
    ? (drafts.find((s: any) => s.is_primary) ?? [...drafts].reverse()[0] ?? null)
    : null;
  // Смета, по которой собирать КП: утверждённая, иначе основная, иначе активный черновик.
  const kpSetId: string | undefined =
    (estimates as any[]).find((s: any) => s.status === "approved")?.id
    ?? (estimates as any[]).find((s: any) => s.is_primary && s.status !== "superseded")?.id
    ?? activeDraft?.id;

  // Телефон: одна колонка, строки таблиц — карточками.
  const isMobile = useIsMobile();
  const x = isMobile ? M.pageX : SP.pageX;
  const [editing, setEditing] = useState(false);
  const [draftDoc, setDraftDoc] = useState(false);
  // Расход без строки сметы: привязать можно, пока у действующей сметы есть открытые строки.
  const [linkExpense, setLinkExpense] = useState<any>(null);
  const activeSetId = obligationsData?.active_set?.id;
  const openLines = (obligationsData?.items ?? []).filter((o: any) => ["open", "partial"].includes(o.status) && (o.set_id === activeSetId || !o.set_id));
  // Дело — только то, что можно закрыть: расход, который ни в одну строку не помещается, сюда не идёт.
  const linkable = (expensesData?.items ?? []).filter((e: any) => !e.creditor_id && !e.extra_id && e.settled_by !== "none" && openLines.some((l: any) => fitsLine(l, e)));
  const { data: coverage } = useQuery({ queryKey: ["closing-coverage", order?.id], queryFn: () => closingDocsApi.coverage({ order: order!.id }), enabled: !!order?.id });
  const cover = coverage?.items?.[0];
  // Документы просим, когда деньги клиента уже есть, а бумаг на них нет.
  const needsDocs = !!cover?.needs_docs && !(cover.closed > 0) && paidTotal > 0 && ["in_production", "completed"].includes(order?.status);
  const owes = (order?.debt ?? 0) > 0 && !order?.settled_at && !order?.debt_hold;
  const owesNow = (order?.debt ?? 0) > 0 && !order?.settled_at && ["in_production", "completed", "awaiting_payment"].includes(order?.status);
  const refreshOrder = () => {
    qc.invalidateQueries({ queryKey: ["order-detail", id] });
    qc.invalidateQueries({ queryKey: ["order-timeline"] });
    qc.invalidateQueries({ queryKey: ["orders-v2"] });
  };

  if (isLoading || !form || !order) {
    return <Loading />;
  }

  return (
    <>
    <div style={{ display: "flex", flexDirection: "column", height: "100%", minHeight: 0 }}>

      {/* Top bar */}
      <div style={{ padding: isMobile ? "10px 16px" : "16px 28px", borderBottom: "1px solid #EDEBE6", flexShrink: 0, display: "flex", alignItems: "center", justifyContent: "space-between",
                    flexWrap: isMobile ? "wrap" : undefined, gap: isMobile ? 8 : 0 }}>
        {/* Крошки: Заказы › {название} · номер — выход всегда одной кнопкой.
            На телефоне — своя строка на всю ширину, название ужимается многоточием. */}
        <div style={isMobile ? { flex: "1 1 100%", minWidth: 0, overflow: "hidden" } : { minWidth: 0 }}>
          <Breadcrumbs
            items={[{ label: "Заказы", to: "/orders" }, { label: order?.title || "…" }]}
            tail={<span style={{ fontSize: 10, color: "#C8C0B0", fontFamily: MONO }}>{order?.number}</span>}
          />
        </div>
        <div style={{ display: "flex", gap: isMobile ? 8 : 10, alignItems: "center", flexWrap: isMobile ? "wrap" : undefined, width: isMobile ? "100%" : undefined }}>
          {/* Выгрузки PDF. «КП» жила только в редакторе сметы, хотя ищут её здесь;
              в редакторе она осталась — там она рядом со строками, которые уходят
              заказчику. Активная смета = утверждённая, иначе основная. */}
          <CardButton label="План и факт"
            filename={`План-факт — ${order?.title ?? order?.number ?? "заказ"}.pdf`}
            fetcher={() => ordersApi.card(id!)} />
          {kpSetId && (
            <CardButton label="КП" filename={`КП — ${order?.title ?? "заказ"}.pdf`}
              fetcher={() => estimatesApi.kp(kpSetId)} />
          )}
          {saveMutation.isError && <span style={{ fontSize: 11, color: "#8B3A3A" }}>Ошибка сохранения</span>}
          {saveMutation.isSuccess && <span style={{ fontSize: 11, color: "#4A7C59" }}>Сохранено ✓</span>}
          <button type="button"
            onClick={() => setConfirmDelete(true)}
            title="Удалить заказ"
            style={{ display: "flex", alignItems: "center", justifyContent: "center", width: isMobile ? 40 : 32, height: isMobile ? 40 : 32, background: "none", border: "none", cursor: "pointer", color: "#6B6355" }}
            onMouseEnter={e => { e.currentTarget.style.background = "#8B3A3A"; e.currentTarget.style.color = "#fff"; }}
            onMouseLeave={e => { e.currentTarget.style.background = "none"; e.currentTarget.style.color = "#6B6355"; }}
          >
            <Trash size={14} />
          </button>
          {/* Сохранять есть что — кнопка есть; главная кнопка экрана остаётся одна */}
          {(isDirty || saveMutation.isPending) && <Button variant="primary" size={isMobile ? "sm" : "md"} onClick={handleSave} disabled={saveMutation.isPending}
            style={{ ...(isMobile ? { marginLeft: "auto" } : {}) }}>
            {saveMutation.isPending ? "Сохраняем..." : "Сохранить"}
          </Button>}
        </div>

        {/* Delete confirmation modal */}
        {confirmDelete && (
          <ConfirmModal
            message={archiveMutation.isError ? errText(archiveMutation.error)
              : deleteMutation.isError ? errText(deleteMutation.error)
              : `Удалить заказ «${order?.title ?? ""}»? Это действие необратимо — сметы будут удалены навсегда.`}
            confirmLabel={archiveMutation.isPending ? "Убираем..." : deleteMutation.isPending ? "Удаляем..."
              : hasMoney ? (order?.archived ? "Понятно" : "В архив") : "Удалить"}
            onConfirm={() => !hasMoney ? deleteMutation.mutate() : order?.archived ? closeDelete() : archiveMutation.mutate(undefined)}
            onCancel={closeDelete}
          />
        )}
        {archiveConfirm && (
          <ObligationsConfirmModal
            eyebrow="В АРХИВ" saveLabel="В архив"
            intro={<>Заказ уходит в архив, а по его смете остались обязательства на <b>{fmtMoney(archiveConfirm.unpaid_total || 0)}</b>.
              Архив закрывает их. Сними галочку у строки, если реально должны: она останется долгом.</>}
            items={archiveConfirm.items || []} total={archiveConfirm.unpaid_total || 0} saving={archiveMutation.isPending}
            previewReason="order_archived" initialDelta={archiveConfirm.ledger_delta}
            onConfirm={ids => archiveMutation.mutate({ close_obligations: true, only_ids: ids })}
            onCancel={() => { setArchiveConfirm(null); archiveMutation.reset(); }}
          />
        )}

        {/* Расход: создание / правка */}
        {expenseModal?.open && (
          <ExpenseModal
            orderId={id!}
            expense={expenseModal.item}
            existingExpenses={expensesData?.items ?? []}
            extras={extras}
            saving={saveExpense.isPending}
            onSave={(d) => saveExpense.mutate(d)}
            onClose={() => setExpenseModal(null)}
          />
        )}

        {/* Допработа: создание / правка */}
        {extraModal?.open && (
          <ExtraModal
            extra={extraModal.item}
            saving={saveExtra.isPending}
            onSave={(d) => saveExtra.mutate(d)}
            onClose={() => setExtraModal(null)}
          />
        )}

        {delExtra && (
          <ConfirmModal
            message={`Удалить допработу «${delExtra.title}»? Платежи и расходы останутся — с них снимется привязка к допу.`}
            confirmLabel={removeExtra.isPending ? "Удаляем..." : "Удалить"}
            onConfirm={() => removeExtra.mutate(delExtra)}
            onCancel={() => setDelExtra(null)}
          />
        )}

        {payModal && (
          <PaymentModal
            extras={extras}
            debt={order?.debt ?? 0}
            saving={savePayment.isPending}
            onSave={(d) => savePayment.mutate(d)}
            onClose={() => setPayModal(false)}
          />
        )}

        {delPayment && (
          <ConfirmModal
            message={delPayment.siblings?.length
              ? `Этой же транзакцией оплачены другие заказы (${delPayment.siblings.map((x: any) => x.title).join(", ")}). Разноска откатится целиком, транзакция вернётся в «Разноску».`
              : `Удалить платёж ${fmtMoney(delPayment.amount)}?`}
            confirmLabel={removePayment.isPending ? "Удаляем..."
              : delPayment.siblings?.length ? "Откатить разноску" : "Удалить"}
            onConfirm={() => removePayment.mutate(delPayment)}
            onCancel={() => setDelPayment(null)}
          />
        )}

        {/* Детализация расхода: разбить сумму на категории */}
        {splitExpense && (
          <SplitExpenseModal
            expense={splitExpense}
            saving={doSplit.isPending}
            onSave={(parts) => doSplit.mutate(parts)}
            onClose={() => setSplitExpense(null)}
          />
        )}

        {delExpense && (
          <RemoveExpenseModal orderId={id!} expense={delExpense} deleting={removeExpense.isPending} error={removeExpense.error}
            onDelete={() => removeExpense.mutate(delExpense)}
            onReturned={() => { invalidateFact(); setDelExpense(null); }}
            onClose={() => { removeExpense.reset(); setDelExpense(null); }} />
        )}
      </div>

      {/* Сначала ответ и действие: ход заказа, что сделать, куда уходит цена. Ниже —
          действующая смета со своими платежами; остальное свёрнуто (28.12.2026). */}
      <div style={{ flex: 1, overflow: "auto" }}>
        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 16, flexWrap: "wrap", padding: isMobile ? "16px 16px 14px" : "20px 28px 18px", borderBottom: "1px solid #EDEBE6" }}>
          <input aria-label="Название заказа" value={form.title}
            onChange={e => field({ title: e.target.value })}
            onKeyDown={e => e.key === "Enter" && handleSave()}
            className="order-title"
            style={{ ...T.pageTitle, flex: isMobile ? "1 1 100%" : "1 1 380px", minWidth: 0, border: "none", borderBottom: "2px solid transparent", outline: "none", background: "transparent", padding: 0, fontFamily: "inherit", textOverflow: "ellipsis" }}
            onFocus={e => (e.currentTarget.style.borderBottomColor = "#EDEBE6")}
            onBlur={e => (e.currentTarget.style.borderBottomColor = "transparent")}
          />
          <div style={{ display: "flex", alignItems: "center", gap: 12, flexWrap: "wrap" }}>
            <OrderMeta order={order} form={form} customers={customers as any[]}
              onStatusChanged={(st) => {
                // Статус уже записан пилюлей (PATCH) — форму синхронизируем БЕЗ isDirty,
                // иначе NavigationGuard посчитает страницу несохранённой.
                setForm(prev => prev ? { ...prev, status: st } : prev);
                refreshOrder();
              }} />
            <Button size="sm" style={{ fontSize: 13 }} aria-expanded={editing} onClick={() => setEditing(v => !v)}><PencilSimple size={13} /> {editing ? "Свернуть" : "Изменить"}</Button>
          </div>
        </div>
        {editing && <div style={{ padding: `18px ${x}px 0`, borderBottom: "1px solid #EDEBE6" }}>
          <OrderParams order={order} form={form} field={field} customers={customers as any[]} /></div>}

        {order.status !== "cancelled" && !order.transit && <OrderStages order={order} estimates={estimates as any[]} />}

        <div style={{ display: "grid", gridTemplateColumns: isMobile ? "1fr" : "minmax(300px, 400px) minmax(0, 1fr)", borderBottom: "1px solid #EDEBE6" }}>
          <div style={{ borderRight: isMobile ? "none" : "1px solid #EDEBE6", borderBottom: isMobile ? "1px solid #EDEBE6" : "none" }}>
            {(() => {
              const main = (label: string, value: React.ReactNode, hint: React.ReactNode, action?: React.ReactNode) => (
                <div style={{ background: "#FFF8F5", padding: isMobile ? "18px 16px" : "20px 28px", borderBottom: "1px solid #F2EFE9" }}>
                  <div style={{ ...T.colLabel, color: "#6B6355" }}>{label}</div>
                  <div style={{ ...T.hero, margin: "8px 0 6px" }}>{value}</div>
                  <div style={{ fontSize: 11, color: "#6B6355", lineHeight: 1.5 }}>{hint}</div>
                  {action && <div style={{ marginTop: 16 }}>{action}</div>}
                </div>
              );
              const words = (t: string) => <span style={{ fontFamily: "inherit", fontSize: 20 }}>{t}</span>;
              const debt = order.debt ?? 0;
              const last = [...(order.payments ?? [])].sort((a: any, b: any) => String(b.paid_at).localeCompare(String(a.paid_at)))[0];
              if (order.status === "cancelled") return main("Заказ отменён", words("Делать нечего"), "Если заказ вернулся, поменяй статус.");
              // Заказ уже в работе или сдан, а клиент должен: деньги важнее сметы, она уходит в дела ниже.
              if (!order.plan_fact?.has_estimate && !owesNow) return main("С чего начать", words("Сметы ещё нет"), "Без неё не посчитать ни цену, ни прибыль.",
                <Button variant="primary" onClick={() => addEstimateMutation.mutate()} disabled={addEstimateMutation.isPending}>Создать смету</Button>);
              if (order.awaiting_paid_signal) return main("Оплата пришла", fmtMoney(paidTotal), "Можно запускать заказ в работу.",
                <Button variant="primary" disabled={setStatusMutation.isPending} onClick={() => setStatusMutation.mutate("in_production")}>В производство</Button>);
              if (activeDraft && !(paidTotal > 0)) return main("Согласовать смету", fmtMoney(order.plan_fact.revenue), "Цена для клиента по черновику. После согласования появятся строки для закупок и работ.",
                <Button variant="primary" disabled={approveSet.isPending} onClick={() => approveSet.mutate(activeDraft.id)}>{approveSet.isPending ? "Согласуем..." : "Согласовать"}</Button>);
              // Долг отложен заглушкой (счёта ещё нет): просить деньги рано, в «Нам должны» его тоже нет.
              if (debt > 0 && !order.settled_at && order.debt_hold) return main("Долг отложен", fmtMoney(debt),
                <>{order.debt_hold.until ? `до ${fmtDate(order.debt_hold.until)}` : "без срока"}{order.debt_hold.reason && `. ${order.debt_hold.reason}`}</>);
              if (debt > 0 && !order.settled_at) return main("Получить с клиента", fmtMoney(debt), last ? `Последний платёж был ${fmtDate(last.paid_at, false)}` : "Платежей ещё не было",
                <Button variant="primary" onClick={() => setPayModal(true)}>Записать платёж</Button>);
              if (order.done_hint) return main("Оплачено целиком", words("Похоже, заказ завершён"),
                order.done_open_rest > 0 ? <>По смете открыто {fmtMoney(order.done_open_rest)} без расходов. При завершении решишь, списать или оставить долгом.</> : "Клиент рассчитался, открытых строк сметы нет.",
                <CompleteOrderButton orderId={id!} size="md" />);
              return main("Клиент рассчитался", words(order.status === "completed" ? "Всё закрыто" : "Долга нет"), last ? `Последний платёж был ${fmtDate(last.paid_at, false)}` : "Платежей нет");
            })()}
            {!order.plan_fact?.has_estimate && order.status !== "cancelled" && (owesNow
              ? <Todo text="Сметы ещё нет" action={<Button size="sm" style={{ fontSize: 13 }} onClick={() => addEstimateMutation.mutate()} disabled={addEstimateMutation.isPending}>Создать смету</Button>} />
              : owes && <Todo text={<>Клиент ещё не заплатил <b style={{ fontWeight: 600, whiteSpace: "nowrap" }}>{fmtMoney(order.debt)}</b></>} action={<Button size="sm" style={{ fontSize: 13 }} onClick={() => setPayModal(true)}>Записать платёж</Button>} />)}
            {activeDraft && paidTotal > 0 && <Todo text="Смета не согласована" action={<Button size="sm" style={{ fontSize: 13 }} disabled={approveSet.isPending} onClick={() => approveSet.mutate(activeDraft.id)}>Согласовать</Button>} />}
            {order.awaiting_hint && <Todo text="Счёт есть, оплат нет" action={<Button size="sm" style={{ fontSize: 13 }} disabled={setStatusMutation.isPending} onClick={() => setStatusMutation.mutate("awaiting_payment")}>Пометить «Ждёт оплаты»</Button>} />}
            {order.done_open_rest_unknown && <Todo text="Остаток по строкам сметы посчитать не удалось. Проверь его до завершения заказа" />}
            {linkable.length > 0 && <Todo text={linkable.length === 1 ? <>Расход <b style={{ fontWeight: 600, whiteSpace: "nowrap" }}>{fmtMoney(linkable[0].amount)}</b> без строки сметы</> : <>Расходов без строки сметы: <b style={{ fontWeight: 600 }}>{linkable.length}</b></>}
              action={<Button size="sm" style={{ fontSize: 13 }} onClick={() => setLinkExpense(linkable[0])}>Привязать</Button>} />}
            {needsDocs && <Todo text="Закрыть документами" action={<Button size="sm" style={{ fontSize: 13 }} onClick={() => setDraftDoc(true)}>Создать УПД</Button>} />}
          </div>
          <div style={{ minWidth: 0 }}>
            {/* У транзита разбивки нет: себестоимость это выплата контрагенту */}
            {order.transit
              ? <div style={{ padding: `20px ${x}px` }}><TransitPanel transit={order.transit} tax={order.tax} taxPct={order.tax_pct} netProfit={order.net_profit} /></div>
              : <PriceBreakdown order={order} paidTotal={paidTotal} />}
          </div>
        </div>

        <div style={{ display: "grid", gridTemplateColumns: isMobile ? "1fr" : "minmax(0, 1fr) minmax(320px, 372px)" }}>
          <div style={{ minWidth: 0, borderRight: isMobile ? "none" : "1px solid #EDEBE6" }}>
            <ActiveEstimate order={order} estimates={estimates as any[]} obligations={obligationsData} expenses={expensesData?.items ?? []}
              act={{ edit: e => setExpenseModal({ open: true, item: e }), split: setSplitExpense, remove: setDelExpense }}
              onLink={setLinkExpense} onExpense={() => setExpenseModal({ open: true })}
              onNewSet={() => addEstimateMutation.mutate()} creating={addEstimateMutation.isPending} error={approveError}
              setActions={(s: any) => s.status !== "draft" ? null : <>
                {!s.is_primary && (estimates as any[]).length > 1 && <Button size="sm" style={{ fontSize: 13 }} disabled={setPrimary.isPending} onClick={() => setPrimary.mutate(s.id)}>Сделать основной</Button>}
                {!!s.is_primary && <Button size="sm" style={{ fontSize: 13 }} title="Сейчас план заказа считается по этой смете" disabled={unsetPrimary.isPending} onClick={() => unsetPrimary.mutate(s.id)}>Снять основную</Button>}
                {s.id !== activeDraft?.id && <Button size="sm" style={{ fontSize: 13 }} disabled={approveSet.isPending} onClick={() => approveSet.mutate(s.id)}>Согласовать</Button>}
              </>} />
          </div>

          <div style={{ minWidth: 0 }}>
            <div style={{ padding: `20px ${x}px 8px` }}>
              <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", marginBottom: 8 }}>
                <span style={T.title}>Платежи клиента</span>
                <Button size="sm" onClick={() => setPayModal(true)} style={{ fontSize: 13 }}><Plus size={12} /> Платёж</Button>
              </div>
            {!order?.payments?.length ? (
              <div style={{ fontSize: 13, color: "#6B6355" }}>
                Платежей нет. Входящие платежи банка разносятся во вкладке «Поступления» Разноски.
              </div>
            ) : (
              order.payments.map((p: any, i: number) => (
                <div key={i} style={{ display: "flex", justifyContent: "space-between", alignItems: "flex-start", padding: "10px 0", borderBottom: "1px solid #F2EFE9" }}>
                  <div>
                    <div style={{ fontSize: 13, fontWeight: 600, color: "#4A7C59", fontFamily: MONO, fontVariantNumeric: "tabular-nums" }}>
                      +{fmtMoney(p.amount)}
                      {p.bank_tx_id && <LinkSimple size={10} style={{ color: "#4A7C59", marginLeft: 5 }} />}
                      {p.extra_id && (
                        <span title="Оплата допработы, а не сметы"
                          style={{ fontSize: 11, color: "#A89070", background: "#F2EFE9", padding: "1px 5px", marginLeft: 5 }}>доп</span>
                      )}
                    </div>
                    {p.note && <div style={{ fontSize: 11, color: "#A89070", marginTop: 2 }}>{p.note}</div>}
                    {/* A3-лайт: этой же транзакцией банка оплачены другие заказы */}
                    {p.siblings?.length > 0 && (
                      <div style={{ fontSize: 11, color: "#B8860B", marginTop: 3 }}>
                        этой же транзакцией: {p.siblings.map((s: any) => `${s.title} (${fmtMoney(s.amount)})`).join(", ")}
                      </div>
                    )}
                  </div>
                  <div style={{ display: "flex", alignItems: "center", gap: 10 }}>
                    <span style={{ fontSize: 11, color: "#A89070", fontFamily: MONO }}>{fmtDate(p.paid_at)}</span>
                    <IconButton icon={Trash} iconSize={13} title={p.siblings?.length
                      ? "Откатить разноску этой транзакции целиком"
                      : "Удалить платёж"} tone="danger" onClick={() => setDelPayment(p)} />
                  </div>
                </div>
              ))
            )}
            </div>
          {/* Расчёты с клиентом: завершённый/отменённый заказ с непривязанным остатком.
              «Закрыть расчёты» — не скидка: цена, платежи и маржа не меняются, долг просто
              перестаёт считаться дебиторкой (решение Юры 26.08.2026). */}
          {order && ["completed", "cancelled"].includes(order.status) && (order.settled_at || (order.debt ?? 0) > 0) && (
            <div style={{ padding: `18px ${x}px`, borderBottom: "1px solid #F2EFE9" }}>
              <div style={{ marginBottom: 10 }}><span style={T.title}>Расчёты с клиентом</span></div>
              {order.settled_at ? (
                <div style={{ display: "flex", alignItems: "center", gap: 12, flexWrap: "wrap", fontSize: 13 }}>
                  <span style={{ color: "#4A7C59", fontWeight: 600 }}>Расчёты закрыты {fmtDate(order.settled_at)}</span>
                  {(order.debt ?? 0) > 0 && <span style={{ color: "#A89070" }}>не привязано <span style={{ fontFamily: MONO }}>{fmtMoney(order.debt)}</span></span>}
                  {order.settled_note && <span style={{ color: "#6B6355" }}>· {order.settled_note}</span>}
                  <Button size="sm" onClick={() => unsettleMutation.mutate()} disabled={unsettleMutation.isPending} style={{ fontSize: 11, color: "#6B6355" }}>
                    Открыть заново
                  </Button>
                </div>
              ) : (
                <div style={{ display: "flex", alignItems: "center", gap: 12, flexWrap: "wrap", fontSize: 13, color: "#6B6355" }}>
                  {/* Архивный заказ в дебиторке не показывается, и закрытые по нему
                      расчёты не попали бы ни в один список — бэк такой settle отклоняет. */}
                  {order.archived ? (
                    <span>Не привязано <span style={{ fontFamily: MONO, color: debtColor(order.debt, "in") }}>{fmtMoney(order.debt)}</span> — заказ в архиве и в «Нам должны» не висит.</span>
                  ) : (<>
                    <span>Не привязано <span style={{ fontFamily: MONO, color: debtColor(order.debt, "in") }}>{fmtMoney(order.debt)}</span> — заказ висит в «Нам должны».</span>
                    <Button size="sm" onClick={() => setSettleOpen(true)} style={{ fontSize: 11 }}>Закрыть расчёты</Button>
                  </>)}
                </div>
              )}
              {settleOpen && (
                <Modal eyebrow="РАСЧЁТЫ С КЛИЕНТОМ" size="sm" onClose={() => setSettleOpen(false)} onCancel={() => setSettleOpen(false)}
                  onSave={() => settleMutation.mutate()} saveLabel="Закрыть расчёты" saving={settleMutation.isPending}>
                  <div style={{ padding: "18px 24px" }}>
                    <div style={{ fontSize: 13, color: "#6B6355", lineHeight: 1.6, marginBottom: 14 }}>
                      Не привязано <b style={{ fontFamily: MONO }}>{fmtMoney(order.debt)}</b>. Долг перестанет считаться
                      дебиторкой; цена заказа, платежи и маржа не меняются. Это не скидка — скидка оформляется в параметрах.
                      Открыть заново можно в любой момент.
                    </div>
                    <div style={{ fontSize: 11, color: "#A89070", letterSpacing: "0.06em", marginBottom: 4 }}>ПОЧЕМУ (НЕОБЯЗАТЕЛЬНО)</div>
                    <input value={settleNote} onChange={e => setSettleNote(e.target.value)} autoFocus
                      placeholder="например: платежи не привязывали, заказ тренировочный"
                      style={{ width: "100%", boxSizing: "border-box", border: "1px solid #EDEBE6", padding: "7px 10px", fontSize: 13, outline: "none", fontFamily: "inherit" }} />
                    {settleMutation.isError && <div style={{ fontSize: 11, color: "#8B3A3A", marginTop: 8 }}>{(settleMutation.error as any)?.response?.data?.detail?.message || "Не удалось закрыть расчёты"}</div>}
                  </div>
                </Modal>
              )}
            </div>
          )}


            <Fold title="Расчёт прибыли" note="как посчитано">
              {!order.transit && order.plan_fact?.has_estimate && <PlanFactDuel planFact={order.plan_fact} />}
              <div style={{ marginTop: 16 }}><ProfitLadder order={order} paidTotal={paidTotal} /></div>
            </Fold>
            <Fold title="Документы" note={cover ? (cover.closed > 0 ? `закрыто ${fmtMoney(cover.closed)}` : "нет") : undefined}>
              <ClosingDocsPanel orderId={order.id} />
            </Fold>
            <Fold title="Допработы" note={extras.length ? fmtMoney(order?.extras_total?.price ?? 0) : "нет"}>
              <Button size="sm" onClick={() => setExtraModal({ open: true })} style={{ fontSize: 13, marginBottom: 10 }}><Plus size={12} /> Допработа</Button>
            {!extras.length ? (
              <div style={{ fontSize: 13, color: "#6B6355" }}>
                Допов нет. Доработка сверх сметы (доделали после сдачи) заводится сюда — смета не переписывается.
              </div>
            ) : (
              <>
                <div style={{ display: isMobile ? "none" : "grid", gridTemplateColumns: "1fr 96px 96px 96px 30px", gap: 10,
                              fontSize: 11, color: "#A89070", letterSpacing: "0.05em", paddingBottom: 6, borderBottom: "1px solid #EDEBE6" }}>
                  <div>ЧТО · КОГДА</div>
                  <div style={{ textAlign: "right" }}>ЦЕНА</div>
                  <div style={{ textAlign: "right" }}>СЕБЕСТ.</div>
                  <div style={{ textAlign: "right" }}>МАРЖА</div>
                  <div />
                </div>
                {extras.map((x: any) => isMobile ? (
                  <RowCard key={x.id}
                    title={x.title}
                    sub={<>{fmtDate(x.created_at)}{x.note && <> · {x.note}</>} · оплачено <span style={{ fontFamily: MONO }}>{fmtMoney(x.paid)}</span>
                      {x.rest > 0 && <> · остаток <span style={{ fontFamily: MONO, color: debtColor(x.rest, "in") }}>{fmtMoney(x.rest)}</span></>}</>}
                    right={fmtMoney(x.price)}
                    rightSub={<span style={{ color: x.gross >= 0 ? "#4A7C59" : "#8B3A3A", fontFamily: MONO, fontWeight: 600 }}>маржа {fmtMoney(x.gross)}</span>}
                    meta={<>себест. <span style={{ fontFamily: MONO }}>{fmtMoney(Math.max(x.cost || 0, x.cost_fact || 0))}</span>{x.cost_fact > 0 && <> · факт затрат <span style={{ fontFamily: MONO }}>{fmtMoney(x.cost_fact)}</span></>}</>}
                    actions={<>
                      <IconButton icon={PencilSimple} title="Изменить доп" size={36} iconSize={15} onClick={() => setExtraModal({ open: true, item: x })} />
                      <IconButton icon={Trash} title="Удалить доп" tone="danger" size={36} iconSize={15} onClick={() => setDelExtra(x)} />
                    </>}
                  />
                ) : (
                  <div key={x.id} style={{ display: "grid", gridTemplateColumns: "1fr 96px 96px 96px 30px", gap: 10,
                                           alignItems: "center", padding: "9px 0", borderBottom: "1px solid #F2EFE9" }}>
                    <div style={{ minWidth: 0 }}>
                      <div style={{ fontSize: 13, color: "#1A1A1A", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                        {x.title}
                      </div>
                      <div style={{ fontSize: 11, color: "#A89070", marginTop: 2 }}>
                        {fmtDate(x.created_at)}
                        {x.note && <> · {x.note}</>}
                        {" · "}
                        {/* Красили сумму оплаты цветом ОСТАТКА — разводим: оплата
                            нейтральна, а неоплаченный остаток это дебиторка (зелёная). */}
                        оплачено <span style={{ fontFamily: MONO }}>{fmtMoney(x.paid)}</span>
                        {x.rest > 0 && <> · остаток <span style={{ fontFamily: MONO, color: debtColor(x.rest, "in") }}>{fmtMoney(x.rest)}</span></>}
                        {x.cost_fact > 0 && <> · факт затрат <span style={{ fontFamily: MONO }}>{fmtMoney(x.cost_fact)}</span></>}
                      </div>
                    </div>
                    <div style={{ fontSize: 13, textAlign: "right", fontFamily: MONO, fontVariantNumeric: "tabular-nums" }}>{fmtMoney(x.price)}</div>
                    <div style={{ fontSize: 13, textAlign: "right", color: "#6B6355", fontFamily: MONO, fontVariantNumeric: "tabular-nums" }}>
                      {fmtMoney(Math.max(x.cost || 0, x.cost_fact || 0))}
                    </div>
                    <div style={{ fontSize: 13, fontWeight: 600, textAlign: "right", fontFamily: MONO, fontVariantNumeric: "tabular-nums",
                                  color: x.gross >= 0 ? "#4A7C59" : "#8B3A3A" }}>{fmtMoney(x.gross)}</div>
                    <div style={{ display: "flex", gap: 2, justifyContent: "flex-end" }}>
                      <button type="button" onClick={() => setExtraModal({ open: true, item: x })}
                        style={{ background: "none", border: "none", cursor: "pointer", color: "#C8C0B0", padding: 3, display: "flex" }}
                        onMouseEnter={ev => (ev.currentTarget.style.color = "#1A1A1A")}
                        onMouseLeave={ev => (ev.currentTarget.style.color = "#C8C0B0")}>
                        <PencilSimple size={13} />
                      </button>
                      <button type="button" onClick={() => setDelExtra(x)}
                        style={{ background: "none", border: "none", cursor: "pointer", color: "#C8C0B0", padding: 3, display: "flex" }}
                        onMouseEnter={ev => (ev.currentTarget.style.color = "#8B3A3A")}
                        onMouseLeave={ev => (ev.currentTarget.style.color = "#C8C0B0")}>
                        <Trash size={13} />
                      </button>
                    </div>
                  </div>
                ))}
                <div style={{ fontSize: 11, color: "#A89070", marginTop: 8 }}>
                  Цена заказа = смета + допы, поэтому оплата допа не выглядит переплатой.
                </div>
              </>
            )}
            </Fold>
            {!order.transit && (
              <Fold title="Резерв под материалы" note={order.reserve_active ? fmtMoney(order.reserved_amount) : "не отложен"}>
              {(() => {
                const active = order.reserve_active;
                const released = order.reserved_amount > 0 && order.reserve_released_at;
                const suggested = order.reserve_suggested || 0;

                if (reserveEdit !== null) {
                  return (
                    <div style={{ display: "flex", gap: 8, alignItems: "center" }}>
                      <input type="number" min="0" value={reserveEdit} autoFocus
                        onChange={e => setReserveEdit(e.target.value)}
                        style={{ width: 140, border: "1px solid #EDEBE6", padding: "7px 10px", fontSize: 13, outline: "none", fontFamily: MONO, textAlign: "right" }} />
                      <Button variant="primary" size="sm" onClick={() => setReserve.mutate(parseFloat(reserveEdit) || 0)} disabled={setReserve.isPending} style={{ fontSize: 13, padding: "7px 16px" }}>
                        {setReserve.isPending ? "..." : "Отложить"}
                      </Button>
                      <Button size="sm" onClick={() => setReserveEdit(null)} style={{ fontSize: 13, color: "#A89070" }}>Отмена</Button>
                    </div>
                  );
                }

                if (active) {
                  return (
                    <div>
                      <div style={{ display: "flex", alignItems: "baseline", gap: 8 }}>
                        <span style={{ fontSize: 15, fontWeight: 700, color: "#E8592A", fontFamily: MONO, fontVariantNumeric: "tabular-nums" }}>{fmtMoney(order.reserved_amount)}</span>
                        <span style={{ fontSize: 11, color: "#A89070" }}>отложено под закупку — тратить нельзя</span>
                      </div>
                      <div style={{ display: "flex", gap: 8, marginTop: 12 }}>
                        <button type="button" onClick={() => releaseReserve.mutate()} disabled={releaseReserve.isPending}
                          style={{ padding: "6px 14px", border: "1px solid #4A7C59", background: "none", color: "#4A7C59", fontSize: 13, cursor: "pointer", fontFamily: "inherit" }}>
                          {releaseReserve.isPending ? "..." : "Материалы закуплены — снять резерв"}
                        </button>
                        <Button size="sm" onClick={() => setReserveEdit(String(order.reserved_amount))} style={{ fontSize: 13, color: "#6B6355" }}>Изменить</Button>
                      </div>
                    </div>
                  );
                }

                if (released) {
                  return (
                    <div>
                      <div style={{ fontSize: 13, color: "#A89070" }}>
                        Резерв снят (закупка проведена) · было {fmtMoney(order.reserved_amount)}
                      </div>
                      <Button size="sm" onClick={() => setReserveEdit(String(suggested))} style={{ marginTop: 10, fontSize: 13, color: "#6B6355" }}>Зарезервировать снова</Button>
                    </div>
                  );
                }

                // Резерва нет
                return (
                  <div>
                    <div style={{ fontSize: 13, color: "#6B6355" }}>
                      {suggested > 0
                        ? <>Себестоимость материалов по смете <b style={{ fontFamily: MONO, color: "#1A1A1A" }}>{fmtMoney(suggested)}</b> — отложить под закупку?</>
                        : <>Резерв под материалы не задан.</>}
                    </div>
                    <Button size="sm" onClick={() => setReserveEdit(String(suggested || ""))} style={{ marginTop: 12, fontSize: 13, padding: "7px 16px" }}>
                      Зарезервировать
                    </Button>
                  </div>
                );
              })()}
              </Fold>
            )}
            {order.dossiers_summary
              ? <Fold title="Чертежи и ведомости"><DossiersPanel orderId={id!} summary={order.dossiers_summary} /></Fold> : null}
              {/* Машинное время агентов (11.09.2026): у.е. — токены и часы по моделям;
                  рублями не считается, в себестоимость не входит. $ по тарифу — справочно */}
              {(order.machine_usage?.rows_n > 0 || (order.activity && order.activity !== "production")) && (
                <Fold title="Машинное время" note={order.machine_usage?.rows_n > 0 ? `${order.machine_usage.hours.toLocaleString("ru-RU", { maximumFractionDigits: 1 })} ч` : "нет"}>
                  <div style={{ fontSize: 13, color: "#6B6355", lineHeight: 1.6 }}>
                  {order.machine_usage?.rows_n > 0 ? (
                    <div style={{ marginTop: 6 }}>
                      <span style={{ fontFamily: MONO, color: "#1A1A1A", fontWeight: 600 }}>
                        {(order.machine_usage.tokens_total / 1e6).toLocaleString("ru-RU", { maximumFractionDigits: 1 })} млн токенов
                      </span>
                      {" · "}<span style={{ fontFamily: MONO }}>{order.machine_usage.hours.toLocaleString("ru-RU", { maximumFractionDigits: 1 })} ч</span>
                      {" · "}{order.machine_usage.sessions} сес.
                      {" · "}<span style={{ color: "#A89070" }}>${(order.machine_usage.usd_est || 0).toLocaleString("ru-RU", { maximumFractionDigits: 0 })} по тарифу API, справочно</span>
                      <div style={{ marginTop: 4, display: "flex", gap: 4, flexWrap: "wrap", alignItems: "center" }}>
                        {(order.machine_usage.models || []).map((m: any) => (
                          <span key={m.model} style={{ fontFamily: MONO, fontSize: 10.5, background: "#F2EFE9", padding: "2px 6px", color: "#1A1A1A" }}>
                            {String(m.model).replace(/^claude-/, "")} · {(m.tokens_total / 1e6).toLocaleString("ru-RU", { maximumFractionDigits: 1 })} млн
                          </span>
                        ))}
                        <span onClick={() => navigate("/machine-time")} style={{ color: "#E8592A", cursor: "pointer", textDecoration: "underline", fontSize: 11 }}>все сессии</span>
                      </div>
                    </div>
                  ) : <div style={{ marginTop: 6, color: "#A89070" }}>Сессий агентов по заказу ещё нет — придут по API с мака или от фин-агента.</div>}
                  {order.project_dirs?.length > 0 && (
                    <div style={{ marginTop: 4, fontSize: 11, color: "#A89070" }}>
                      папки конструктора: {order.project_dirs.map((d: string) => <span key={d} style={{ fontFamily: MONO, background: "#F2EFE9", padding: "1px 6px", marginRight: 4 }}>{d}</span>)}
                    </div>
                  )}
                </div></Fold>
              )}

            <Fold title="История"><OrderTimeline orderId={id!} /></Fold>
          </div>
        </div>
      </div>
    </div>

    {linkExpense && <LinkExpenseModal orderId={order.id} expense={linkExpense} lines={openLines}
      onClose={() => setLinkExpense(null)} onDone={() => { setLinkExpense(null); invalidateFact(); }} />}
    {draftDoc && <DraftModal order={order.id} onClose={() => setDraftDoc(false)} onCreated={docId => { setDraftDoc(false); navigate(`/closing-docs?doc=${docId}`); }} />}
    <NavigationGuardModal blocker={blocker} />
    </>
  );
}

/** Строка «что ещё сделать» под главным действием. */
function Todo({ text, action }: { text: React.ReactNode; action?: React.ReactNode }) {
  const isMobile = useIsMobile();
  return (
    <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 12, fontSize: 13, padding: isMobile ? "10px 16px" : "9px 28px", borderBottom: "1px solid #F2EFE9" }}>
      <span>{text}</span>{action}
    </div>
  );
}
