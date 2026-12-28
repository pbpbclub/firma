/**
 * Оплата работы, которая уже принята и лежит в заказе расходом «ещё должны»
 * (settled_by='none'). Себестоимость с ней уже посчитана, поэтому новый расход не
 * заводится: эта же строка становится оплаченной. Заплатили часть — строка сначала
 * делится, остаток так и остаётся «ещё должны».
 */
import { useState } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { accountableApi, expensesApi } from "../../api";
import { errText } from "../closing/shared";
import { Modal } from "../ui/Modal";
import { MoneyInput, parseMoney } from "../ui/MoneyInput";
import { fmtMoney } from "../ui/format";

const lbl: React.CSSProperties = { fontSize: 11, color: "#6B6355", marginBottom: 4 };
const inp: React.CSSProperties = { width: "100%", boxSizing: "border-box", border: "1px solid #EDEBE6", padding: "8px 10px", fontSize: 13, background: "#FFFFFF", color: "#1A1A1A", fontFamily: "inherit" };
const kop = (n: number) => Math.round(n * 100) / 100;

export function PayAcceptedModal({ orderId, orderTitle, masterName, unpaid, rest, onClose, onDone }: {
  orderId: string; orderTitle: string; masterName: string;
  unpaid: { expense_id: string; title: string; amount: number }[];
  rest: number;                // долг по этому заказу: больше него не предлагаем
  onClose: () => void; onDone: () => void;
}) {
  const [id, setId] = useState(unpaid[0].expense_id);
  const row = unpaid.find(u => u.expense_id === id) ?? unpaid[0];
  const [amount, setAmount] = useState(String(Math.min(row.amount, rest)));
  const [date, setDate] = useState(() => new Date().toLocaleDateString("sv-SE"));
  const [source, setSource] = useState("");
  const [person, setPerson] = useState("");
  const { data: people = [] } = useQuery({ queryKey: ["accountable"], queryFn: accountableApi.list, enabled: source === "accountable" });
  const sum = parseMoney(amount), over = sum > row.amount + 0.01;

  const save = useMutation({
    mutationFn: async () => {
      // Строку перечитываем: её могли оплатить или поделить, пока окно было открыто.
      // Поэтому и повтор после обрыва между двумя запросами ничего не делит второй раз.
      const list = await expensesApi.list(orderId);
      const cur = (list?.items ?? []).find((e: any) => e.id === row.expense_id);
      if (!cur || cur.settled_by !== "none") throw new Error("Эту оплату уже записали. Закрой окно: список обновится.");
      if (sum > cur.amount + 0.01) throw new Error(`По этой строке осталось ${fmtMoney(cur.amount)}. Закрой окно и открой снова.`);
      const left = kop(cur.amount - sum);
      if (left > 0) await expensesApi.split(orderId, cur.id, [{ amount: sum, category: cur.category }, { amount: left, category: cur.category }]);
      return expensesApi.update(orderId, cur.id, {
        title: cur.title, amount: left > 0 ? sum : cur.amount, category: cur.category, settled_by: "cash", expense_date: date,
        payment_source: source || null, accountable_person_id: source === "accountable" ? person : null,
      });
    },
    onSuccess: onDone,
  });

  return (
    <Modal size="md" eyebrow="ЗАПИСАТЬ ОПЛАТУ" onClose={onClose} onCancel={onClose} onSave={() => save.mutate()} saveLabel="Записать"
      saving={save.isPending} canSave={sum > 0 && !over && !!date && (source !== "accountable" || !!person)}>
      <div style={{ padding: "18px 24px 20px", fontSize: 13, lineHeight: 1.45 }}>
        <div style={{ marginBottom: 14 }}>
          <b style={{ fontWeight: 600 }}>{masterName}</b>, заказ «{orderTitle}»
          <div style={{ color: "#6B6355", marginTop: 4 }}>Работа уже принята и посчитана в заказе. Отметим её оплаченной: себестоимость не изменится.</div>
        </div>
        {unpaid.length > 1 ? unpaid.map(u => (
          <label key={u.expense_id} style={{ display: "flex", gap: 10, alignItems: "center", padding: "10px 0", borderTop: "1px solid #F2EFE9", cursor: "pointer" }}>
            <input type="radio" name="unpaid" checked={u.expense_id === row.expense_id} style={{ accentColor: "#E8592A" }}
              onChange={() => { save.reset(); setId(u.expense_id); setAmount(String(Math.min(u.amount, rest))); }} />
            <span style={{ flex: 1, minWidth: 0 }}>{u.title}</span><span style={{ whiteSpace: "nowrap" }}>{fmtMoney(u.amount)}</span>
          </label>
        )) : <div style={{ padding: "10px 0", borderTop: "1px solid #F2EFE9", display: "flex", justifyContent: "space-between", gap: 12 }}><span>{row.title}</span><span style={{ whiteSpace: "nowrap" }}>{fmtMoney(row.amount)}</span></div>}
        <div style={{ display: "grid", gridTemplateColumns: "1fr 1fr", gap: 12, marginTop: 10 }}>
          <label><div style={lbl}>Сколько заплатили, ₽</div><MoneyInput style={inp} value={amount} onChange={setAmount} /></label>
          <label><div style={lbl}>Когда</div><input type="date" style={inp} value={date} onChange={e => setDate(e.target.value)} /></label>
          <label><div style={lbl}>Откуда деньги</div>
            <select style={inp} value={source} onChange={e => setSource(e.target.value)}>
              <option value="">Безнал</option><option value="cash_fund">Наличные из кассы</option><option value="accountable">Через подотчётника</option>
            </select></label>
          {source === "accountable" && <label><div style={lbl}>Кто платил</div>
            <select style={inp} value={person} onChange={e => setPerson(e.target.value)}>
              <option value="">Выбери</option>{(people as any[]).map((p: any) => <option key={p.id} value={p.id}>{p.name}</option>)}
            </select></label>}
        </div>
        {over && <div style={{ marginTop: 10, fontSize: 11, color: "#8B3A3A" }}>По этой строке {fmtMoney(row.amount)}. Остальное запиши отдельной оплатой.</div>}
        {!over && sum > 0 && sum < row.amount - 0.005 && <div style={{ marginTop: 10, fontSize: 11, color: "#6B6355" }}>Останется не оплачено {fmtMoney(kop(row.amount - sum))}.</div>}
        {!source && <div style={{ marginTop: 10, fontSize: 11, color: "#6B6355" }}>Если платили с р/с, это списание в «Разноске» не разноси: там появится второй расход. Его нужно скрыть.</div>}
        {save.error && <div style={{ marginTop: 10, fontSize: 11, color: "#8B3A3A" }}>{(save.error as any).response ? errText(save.error) : (save.error as Error).message}</div>}
      </div>
    </Modal>
  );
}
