/**
 * Убрать расход из заказа. Оплату подрядчику можно не удалять, а вернуть в неоплаченные:
 * работа остаётся принятой и посчитанной, меняется только то, что денег не было.
 */
import { useMutation } from "@tanstack/react-query";
import { expensesApi } from "../../api";
import { errText } from "../closing/shared";
import { Modal } from "../ui/Modal";
import { fmtMoney, fmtDate } from "../ui/format";

const hasTx = (e: any) => !!(e.finance_tx_id || e.zenmoney_tx_id);
/** Части одной операции из выписки удаляются вместе. То же правило держит сервер (delete_expense). */
export const isTxGroup = (e: any): boolean => !!e.group_id && hasTx(e);
/** Деньги отмечены руками и записаны на подрядчика: отметку об оплате можно снять. */
const canReturn = (e: any) => !!e.master_id && !hasTx(e) && (e.settled_by ?? "cash") === "cash";

export function RemoveExpenseModal({ orderId, expense: e, deleting, error, onDelete, onReturned, onClose }: {
  orderId: string; expense: any; deleting: boolean; error: unknown;
  onDelete: () => void; onReturned: () => void; onClose: () => void;
}) {
  const back = useMutation({
    mutationFn: async () => {
      // Строку перечитываем: пока окно открыто, её могли поделить или привязать к операции.
      const cur = ((await expensesApi.list(orderId))?.items ?? []).find((x: any) => x.id === e.id);
      if (!cur || !canReturn(cur)) throw new Error("Этот расход уже изменили. Закрой окно: список обновится.");
      return expensesApi.update(orderId, cur.id, { title: cur.title, amount: cur.amount, category: cur.category,
        settled_by: "none", payment_source: null, accountable_person_id: null });
    },
    onSuccess: onReturned,
  });
  const returnable = canReturn(e), busy = deleting || back.isPending;
  const failed = (back.error ?? error) as any;
  return (
    <Modal size="md" eyebrow="УБРАТЬ РАСХОД" onClose={onClose} onCancel={onClose} saving={busy} canSave={!busy}
      onSave={() => (returnable ? back.mutate() : onDelete())} saveLabel={returnable ? "Вернуть в неоплаченные" : "Удалить"}
      onDelete={returnable && !busy ? onDelete : undefined} deleteLabel="Удалить совсем">
      <div style={{ padding: "18px 24px 20px", fontSize: 13, lineHeight: 1.5 }}>
        <div style={{ display: "flex", justifyContent: "space-between", gap: 12, paddingBottom: 12, borderBottom: "1px solid #F2EFE9" }}>
          <span style={{ minWidth: 0, overflowWrap: "anywhere" }}><b style={{ fontWeight: 600 }}>{e.title}</b>
            <span style={{ display: "block", fontSize: 11, color: "#6B6355", marginTop: 2 }}>{fmtDate(e.expense_date)}{e.supplier && `, ${e.supplier}`}</span></span>
          <b style={{ fontWeight: 600, whiteSpace: "nowrap" }}>{fmtMoney(e.amount)}</b>
        </div>
        <div style={{ paddingTop: 12 }}>
          {isTxGroup(e) ? <>Это часть одной операции из выписки. Удалятся все её части, в том числе в других заказах, и операция вернётся в «Разноску».</>
            : hasTx(e) ? <>Себестоимость станет меньше на {fmtMoney(e.amount)}. Операция из выписки снова появится в «Разноске», если больше нигде не разнесена.</>
            : returnable ? <>
                <div><b style={{ fontWeight: 600 }}>Работу сделали, а денег не платили.</b> Верни в неоплаченные: расход останется в заказе, прибыль не изменится.</div>
                {!e.creditor_id && <div style={{ marginTop: 8, paddingLeft: 10, borderLeft: "2px solid #E8592A" }}>
                  <b style={{ fontWeight: 600 }}>Если работы нет в смете,</b> долг в «Мы должны» не появится. Заведи начисление в карточке подрядчика.</div>}
                <div style={{ marginTop: 8 }}><b style={{ fontWeight: 600 }}>Расхода не было вообще.</b> Удали совсем: себестоимость станет меньше на {fmtMoney(e.amount)}.</div>
              </>
            : <>Удалится только эта строка. Себестоимость станет меньше на {fmtMoney(e.amount)}.</>}
        </div>
        {failed && <div style={{ marginTop: 10, fontSize: 11, color: "#8B3A3A" }}>{failed.response ? errText(failed) : failed.message}</div>}
      </div>
    </Modal>
  );
}
