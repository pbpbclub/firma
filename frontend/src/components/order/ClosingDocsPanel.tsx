/** «УПД и акты» в карточке заказа: сколько цены закрыто бумагами и сами документы. */
import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Plus } from "@phosphor-icons/react";
import { closingDocsApi as api } from "../../api";
import { ActionChip } from "../ui/ActionChip";
import { fmtAmount } from "../ui/format";
import { MONO } from "../ui/Num";
import { ClosingDocModal } from "../closing/ClosingDocModal";
import { DraftModal } from "../closing/DraftModal";
import { EdoPill, StatusPill, lbl } from "../closing/shared";

export function ClosingDocsPanel({ orderId }: { orderId: string }) {
  const { data, error } = useQuery({ queryKey: ["closing-docs", "order", orderId], queryFn: () => api.list({ order: orderId, limit: 200 }) });
  const { data: cov } = useQuery({ queryKey: ["closing-coverage", orderId], queryFn: () => api.coverage({ order: orderId }) });
  const [openId, setOpenId] = useState<string | null>(null);
  const [draft, setDraft] = useState(false);
  const c = cov?.items?.[0];
  const docs: any[] = data?.items ?? [];
  const num: React.CSSProperties = { fontFamily: MONO, fontVariantNumeric: "tabular-nums", whiteSpace: "nowrap" };
  return (
    <div style={{ paddingTop: 18, marginBottom: 8 }}>
      <div style={{ display: "flex", alignItems: "center", gap: 12, marginBottom: 8, flexWrap: "wrap" }}>
        <span style={lbl}>УПД И АКТЫ</span>
        {c && c.closed > 0 && <span style={{ ...num, fontSize: 11, color: c.state === "over" ? "#8B3A3A" : "#6B6355" }}>
          закрыто {fmtAmount(c.closed)} из {fmtAmount(c.revenue)} ₽{c.state === "over" ? " — больше цены" : ""}</span>}
        <span style={{ marginLeft: "auto" }}><ActionChip icon={<Plus size={12} />} label="Черновик" title="Черновик УПД или акта по смете" onClick={() => setDraft(true)} /></span>
      </div>
      {error && <div style={{ fontSize: 12, color: "#8B3A3A" }}>Документы не загрузились</div>}
      {data && docs.length === 0 && <div style={{ fontSize: 12, color: "#A89070" }}>
        {c?.needs_docs ? "Документов нет, хотя заказ оплачивается через расчётный счёт" : "Документов нет"}</div>}
      {docs.map(d => {
        const share = d.orders.find((o: any) => o.order_id === orderId)?.amount;
        return (
          <div key={d.id} onClick={() => setOpenId(d.id)} style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap", padding: "10px 0", borderBottom: "1px solid #F2EFE9", cursor: "pointer", fontSize: 13 }}>
            <span style={{ fontWeight: 500 }}>{d.name}</span><StatusPill d={d} /><EdoPill status={d.edo_status} />
            {d.direction === "in" && <span style={{ fontSize: 11, color: "#A89070" }}>от {d.seller_name}</span>}
            <span style={{ ...num, marginLeft: "auto", fontWeight: 600 }}>{fmtAmount(share)} ₽{Math.abs(share - d.total) > 0.01 && <span style={{ color: "#A89070", fontWeight: 400 }}> из {fmtAmount(d.total)}</span>}</span>
          </div>
        );
      })}
      {draft && <DraftModal order={orderId} onClose={() => setDraft(false)} onCreated={id => { setDraft(false); setOpenId(id); }} />}
      {openId && <ClosingDocModal key={openId} id={openId} onClose={() => setOpenId(null)} onOpen={setOpenId} />}
    </div>
  );
}
