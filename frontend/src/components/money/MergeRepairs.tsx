// Ошибочные склейки ZenMoney, исправленные на чтении (бэк — zm_repair, 11.12.2026).
// ZenMoney сам склеивает «перевод» из расхода и прихода одной суммы и иногда берёт
// не ту операцию (11.12: выплата Пруняу ушла в перевод себе на Райф). Фирма
// читает такие строки исправленными; здесь — приписка в ленте и список исправлений
// с выключателем на случай, если правило ошиблось.
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { zenmoneyApi } from "../../api";
import { MONO } from "../ui/Num";
import { fmtAmount } from "../ui/format";

const NOTE: Record<string, string> = {
  wrong_pair: "исправлено: ZenMoney склеил перевод не с той операцией",
  false_transfer: "исправлено: ZenMoney склеил две чужие операции в перевод",
};

export function RepairNote({ code }: { code?: string | null }) {
  if (!code || !NOTE[code]) return null;
  return <div style={{ fontSize: 10, color: "#A89070" }}>{NOTE[code]}</div>;
}

export function useMergeRepairs(enabled: boolean) {
  return useQuery({ queryKey: ["zm-merge-repairs"], queryFn: zenmoneyApi.mergeRepairs, enabled });
}

function who(x: any) {
  return x.payee || x.comment || "без получателя";
}

export function MergeRepairsBlock({ enabled }: { enabled: boolean }) {
  const qc = useQueryClient();
  const { data } = useMergeRepairs(enabled);
  const [open, setOpen] = useState(false);
  const refresh = () => {
    for (const k of ["zm-merge-repairs", "zm-transactions", "zm-report", "zm-cashflow", "zm-business", "alloc-map"])
      qc.invalidateQueries({ queryKey: [k] });
  };
  const keep = useMutation({ mutationFn: (id: string) => zenmoneyApi.mergeKeep(id), onSuccess: refresh });
  const unkeep = useMutation({ mutationFn: (id: string) => zenmoneyApi.mergeUnkeep(id), onSuccess: refresh });
  const items: any[] = data?.items ?? [];
  if (!items.length) return null;
  const review = items.filter(i => i.status === "skipped" && i.reason === "referenced").length;

  return (
    <div style={{ margin: "4px 0 18px" }}>
      <button type="button" onClick={() => setOpen(o => !o)} style={{
        background: "none", border: "none", padding: 0, cursor: "pointer",
        fontSize: 11, color: "#A89070", letterSpacing: "0.06em",
      }}>
        {open ? "▾" : "▸"} СКЛЕЙКИ ZENMONEY ИСПРАВЛЕНЫ АВТОМАТИЧЕСКИ: {data.applied}
        {review > 0 && <span style={{ color: "#8B3A3A" }}> · НУЖНО РЕШЕНИЕ: {review}</span>}
      </button>
      {open && items.map(i => {
        const restored = (i.restored ?? []).map((x: any) =>
          `${who(x)} ${fmtAmount(x.outcome || x.income, i.currency)}`).join(", ");
        const hidden = (i.hidden ?? []).map((x: any) => who(x)).join(", ");
        const off = i.status === "skipped" && i.reason === "keep";
        const blocked = i.status === "skipped" && i.reason === "referenced";
        return (
          <div key={i.transfer_id} style={{
            display: "flex", flexWrap: "wrap", gap: "2px 14px", alignItems: "baseline",
            padding: "7px 0", borderBottom: "1px solid #F2EFE9", fontSize: 12,
            color: off ? "#A89070" : "#1A1A1A",
          }}>
            <span style={{ fontFamily: MONO, color: "#6B6355" }}>{String(i.date).slice(0, 10)}</span>
            <span>{i.outcome_account} → {i.income_account}</span>
            <span style={{ fontFamily: MONO }}>{fmtAmount(i.outcome, i.currency)}</span>
            <span style={{ color: "#6B6355", flexBasis: "100%" }}>
              {i.label}. Вернули: <b style={{ fontWeight: 500, color: "#1A1A1A" }}>{restored || "—"}</b>
              {hidden && <> · в перевод ушло: {hidden}</>}
              {i.moved && i.moved.from !== i.moved.to && <> · перевод — со счёта {i.moved.to}</>}
            </span>
            {blocked && <span style={{ fontSize: 10, color: "#8B3A3A" }}>
              не применено: на строку уже есть запись в Фирме — проверь разноску
            </span>}
            {off ? (
              <button type="button" onClick={() => unkeep.mutate(i.transfer_id)} style={linkBtn}>вернуть исправление</button>
            ) : !blocked && (
              <button type="button" onClick={() => keep.mutate(i.transfer_id)} style={linkBtn}>не исправлять</button>
            )}
          </div>
        );
      })}
    </div>
  );
}

const linkBtn: React.CSSProperties = {
  background: "none", border: "none", padding: 0, cursor: "pointer",
  fontSize: 10, color: "#E8592A",
};
