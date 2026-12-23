// Черновик нашего УПД или акта по заказу: строки и сумма — из активной сметы.
import { useState } from "react";
import { useMutation } from "@tanstack/react-query";
import { closingDocsApi as api } from "../../api";
import { Modal } from "../ui/Modal";
import { Err, KIND, errText, input, lbl, useClosingRefresh } from "./shared";

export function DraftModal({ order, onClose, onCreated }: { order?: string; onClose: () => void; onCreated: (id: string) => void }) {
  const refresh = useClosingRefresh();
  const [kind, setKind] = useState("upd");
  const [num, setNum] = useState(order ?? "");
  const [basis, setBasis] = useState("");
  const save = useMutation({
    mutationFn: () => api.draft({ kind, basis: basis || null, links: num.split(",").map(s => s.trim()).filter(Boolean)
      .map(s => ({ order: /^\d+$/.test(s) ? `ORD-${s.padStart(3, "0")}` : s })) }),
    onSuccess: (r: any) => { refresh(); onCreated(r.id); },
  });
  return (
    <Modal size="sm" eyebrow="НОВЫЙ ЧЕРНОВИК" onClose={onClose} onCancel={onClose} onSave={() => save.mutate()} saveLabel="Создать" saving={save.isPending} canSave={!!num.trim()}>
      <div style={{ padding: "18px 24px", display: "grid", gap: 14 }}>
        <div style={{ display: "flex" }}>
          {["upd", "act"].map(k => <button type="button" key={k} onClick={() => setKind(k)} style={{
            flex: 1, padding: "8px 0", fontSize: 13, cursor: "pointer", fontFamily: "inherit", border: "1px solid", marginRight: -1,
            borderColor: kind === k ? "#1A1A1A" : "#EDEBE6", background: kind === k ? "#1A1A1A" : "#fff", color: kind === k ? "#fff" : "#6B6355" }}>{KIND[k]}</button>)}
        </div>
        {!order && <label><div style={{ ...lbl, marginBottom: 4 }}>ЗАКАЗ (НЕСКОЛЬКО — ЧЕРЕЗ ЗАПЯТУЮ)</div>
          <input style={input} value={num} onChange={e => setNum(e.target.value)} placeholder="ORD-096" /></label>}
        <label><div style={{ ...lbl, marginBottom: 4 }}>ОСНОВАНИЕ</div>
          <input style={input} value={basis} onChange={e => setBasis(e.target.value)} placeholder="Договор № … от …" /></label>
        <div style={{ fontSize: 11, color: "#A89070", lineHeight: 1.5 }}>Строки возьмутся из активной сметы, покупатель — из карточки клиента. Номер назначается при выпуске.</div>
        <Err text={save.error ? errText(save.error) : null} />
      </div>
    </Modal>
  );
}
