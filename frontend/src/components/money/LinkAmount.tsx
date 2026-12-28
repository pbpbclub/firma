import { useState } from "react";
import { errText } from "../closing/shared";
import { Button } from "../ui/Button";
import { MoneyInput, parseMoney } from "../ui/MoneyInput";

/** Ошибка привязки операции к обязательству. Операция больше остатка долга — сервер просит
    назвать сумму (409 amount_needed). «Оплачено» уже отмечено руками — спрашивает, та же ли
    это оплата (409 paid_by_hand). */
export function LinkAmount({ error, pending, onRetry }: { error: any; pending: boolean; onRetry: (more: { amount?: number; same?: boolean }) => void }) {
  const d = error?.response?.data?.detail;
  const [amount, setAmount] = useState(d?.rest > 0 ? String(d.rest) : "");
  if (!error) return null;
  const n = parseMoney(amount);
  return (
    <div style={{ padding: "8px 20px", borderBottom: "1px solid #F2EFE9", fontSize: 11, color: "#8B3A3A", lineHeight: 1.5 }}>
      {errText(error)}
      {d?.code === "amount_needed" && (
        <div style={{ display: "flex", gap: 8, marginTop: 6, alignItems: "center" }}>
          <MoneyInput value={amount} onChange={setAmount}
            style={{ width: 120, boxSizing: "border-box", border: "1px solid #EDEBE6", padding: "5px 10px", fontSize: 12, outline: "none" }} />
          <Button size="sm" disabled={pending || !(n > 0) || n > d.free} onClick={() => onRetry({ amount: n })}>Привязать</Button>
          <span style={{ color: "#6B6355" }}>Остаток операции в «Разноске» не появится — привяжи его отсюда же к другому обязательству</span>
        </div>
      )}
      {d?.code === "paid_by_hand" && (
        <div style={{ display: "flex", gap: 8, marginTop: 6 }}>
          <Button size="sm" disabled={pending} onClick={() => onRetry({ same: true })}>Та же оплата</Button>
          <Button size="sm" disabled={pending} onClick={() => onRetry({ same: false })}>Новая оплата</Button>
        </div>
      )}
    </div>
  );
}
