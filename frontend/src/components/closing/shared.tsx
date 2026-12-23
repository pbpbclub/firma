// Общее для реестра «УПД и акты»: подписи, пилюли, разбор ошибок.
import { useQueryClient } from "@tanstack/react-query";
import { Pill } from "../ui/Pill";

export const KIND: Record<string, string> = { upd: "УПД", act: "Акт", ukd: "УКД" };
export const STATUS: Record<string, string> = { draft: "черновик", issued: "выпущен", registered: "в реестре", void: "аннулирован" };
export const EDO: Record<string, string> = {
  unknown: "не известно", none: "не в ЭДО", sent: "отправлен", delivered: "доставлен",
  signed: "подписан", rejected: "отклонён", annulled: "аннулирован",
};

export const lbl: React.CSSProperties = { fontSize: 10, color: "#A89070", letterSpacing: "0.06em" };
export const input: React.CSSProperties = {
  width: "100%", boxSizing: "border-box", border: "1px solid #EDEBE6", padding: "8px 10px", fontSize: 13,
  fontFamily: "inherit", color: "#1A1A1A", background: "#fff", borderRadius: 0, outline: "none",
};

export function StatusPill({ d }: { d: any }) {
  if (d.status !== "draft" && d.status !== "void" && !d.effective) return <Pill>заменён</Pill>;
  return <Pill tone={d.status === "draft" ? "soon" : "neutral"}>{STATUS[d.status]}</Pill>;
}

// ЭДО — путь бумаги, не оплата: зелёным только подписанный
export function EdoPill({ status }: { status: string }) {
  const tone = status === "signed" ? "ok" : status === "rejected" || status === "annulled" ? "overdue" : "neutral";
  return <Pill tone={tone}>ЭДО: {EDO[status] ?? status}</Pill>;
}

export function errText(e: any, fallback = "Не получилось"): string {
  const d = e?.response?.data?.detail;
  if (typeof d === "string") return d;
  if (Array.isArray(d)) return d.map((x: any) => `${(x.loc || []).slice(1).join(".")}: ${x.msg}`).join("; ");
  return d?.message || fallback;
}

export function Err({ text }: { text?: string | null }) {
  return text ? <div style={{ fontSize: 12, color: "#8B3A3A", padding: "8px 0", lineHeight: 1.5 }}>{text}</div> : null;
}

export function useClosingRefresh() {
  const qc = useQueryClient();
  return () => {
    for (const k of ["closing-docs", "closing-doc", "closing-coverage", "closing-issues", "order-timeline"])
      qc.invalidateQueries({ queryKey: [k] });
  };
}
