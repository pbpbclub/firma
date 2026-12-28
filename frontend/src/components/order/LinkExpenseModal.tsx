/**
 * «Привязать» расход к строке действующей сметы. Пишет только связь: сервер сам
 * проверяет, что факт заказа и сальдо мастеров не сдвинулись (POST /expenses/link-obligations),
 * и до записи отдаёт предпросмотр — его и показываем.
 */
import { useState } from "react";
import { useQuery, useMutation } from "@tanstack/react-query";
import { inboxApi } from "../../api";
import { Modal } from "../ui/Modal";
import { MONO } from "../ui/Num";
import { fmtMoney } from "../ui/format";
import { errText } from "../closing/shared";

/** Сколько ещё можно привязать к строке: план минус уже привязанные расходы, как проверяет
 *  сервер (over_plan). Не `rest`: в нём этот же расход может быть уже учтён по имени мастера. */
export const roomOf = (l: any): number => Math.round((l.planned_amount - l.paid) * 100) / 100;
export const fitsLine = (l: any, e: any): boolean => roomOf(l) + 0.01 >= e.amount;

export function LinkExpenseModal({ orderId, expense, lines, onClose, onDone }: {
  orderId: string; expense: any; lines: any[]; onClose: () => void; onDone: () => void;
}) {
  const fits = lines.filter(l => fitsLine(l, expense));
  // Одна подходящая строка — выбрана сразу; несколько — выбирает человек.
  const [pick, setPick] = useState<string>(fits.length === 1 ? fits[0].creditor_id : "");
  const body = { order_id: orderId, links: [{ creditor_id: pick, expense_ids: [expense.id] }] };
  const preview = useQuery({
    queryKey: ["link-preview", orderId, expense.id, pick], enabled: !!pick, retry: false, gcTime: 0, staleTime: 0,
    queryFn: () => inboxApi.linkObligations({ ...body, dry_run: true }),
  });
  const save = useMutation({
    mutationFn: () => inboxApi.linkObligations({ ...body, preview_key: preview.data.preview_key }),
    onSuccess: onDone,
  });
  const p = pick ? preview.data : null, row = p?.obligations?.[0];
  const error = save.error ?? (pick ? preview.error : null);
  return (
    <Modal size="md" eyebrow="ПРИВЯЗАТЬ К СТРОКЕ СМЕТЫ" onClose={onClose} onCancel={onClose} onSave={() => save.mutate()}
      saveLabel="Привязать" saving={save.isPending} canSave={!!p && !preview.isFetching}>
      <div style={{ padding: "18px 24px", fontSize: 13, lineHeight: 1.5 }}>
        <div style={{ marginBottom: 12 }}>
          {expense.title} <b style={{ fontFamily: MONO, whiteSpace: "nowrap" }}>{fmtMoney(expense.amount)}</b>
          {expense.supplier && <span style={{ color: "#6B6355" }}>, {expense.supplier}</span>}
        </div>
        {lines.map(l => {
          const small = !fitsLine(l, expense);
          return (
            <label key={l.creditor_id} style={{ display: "flex", gap: 10, alignItems: "center", padding: "10px 0", borderTop: "1px solid #F2EFE9", cursor: small ? "default" : "pointer", opacity: small ? 0.55 : 1 }}>
              <input type="radio" name="line" disabled={small} checked={pick === l.creditor_id} onChange={() => { save.reset(); setPick(l.creditor_id); }} style={{ accentColor: "#E8592A" }} />
              <span style={{ flex: 1, minWidth: 0 }}>{l.title}
                <span style={{ display: "block", fontSize: 11, color: "#6B6355" }}>{small ? "расход больше того, что осталось по плану" : l.planned_executor || "исполнитель не назначен"}</span></span>
              <span style={{ fontSize: 11, color: "#6B6355", whiteSpace: "nowrap" }}>без привязки {fmtMoney(Math.max(0, roomOf(l)))}</span>
            </label>
          );
        })}
        {row && (
          <div style={{ marginTop: 12, padding: "10px 12px", background: "#FAF8F5", borderLeft: "3px solid #EDEBE6", fontSize: 11, color: "#6B6355" }}>
            По строке останется {fmtMoney(row.rest_after)} вместо {fmtMoney(row.rest_before)}. Себестоимость заказа и расчёты с мастерами не изменятся.
            {row.expenses?.some((e: any) => e.other_master) && <div style={{ color: "#8B3A3A", marginTop: 4 }}>Расход записан на другого мастера, не того, что в смете.</div>}
            {p.other_obligations_changed?.map((o: any) => <div key={o.creditor_id} style={{ marginTop: 4 }}>«{o.title}»: останется {fmtMoney(o.rest_after)} вместо {fmtMoney(o.rest_before)}.</div>)}
          </div>
        )}
        {error && <div style={{ marginTop: 12, fontSize: 11, color: "#8B3A3A" }}>{errText(error)}</div>}
      </div>
    </Modal>
  );
}
