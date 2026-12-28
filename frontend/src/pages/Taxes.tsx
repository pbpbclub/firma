import { useState } from "react";
import type { CSSProperties, ReactNode } from "react";
import { useQuery } from "@tanstack/react-query";
import { WarningCircle, CheckCircle } from "@phosphor-icons/react";
import { taxApi } from "../api";
import { fmtMoney as fmt, fmtDate } from "../components/ui/format";
import { debtColor } from "../components/ui/type";
import { QueryError } from "../components/ui/QueryError";
import { MONO } from "../components/ui/Num";
import { useIsMobile, HScroll } from "../components/ui/responsive";

// Налоговая книга: расчёт Фирмы рядом с расчётом бухгалтера. Экран только читает —
// расчёты, зачёты и сальдо ЕНС вносит Уоррен через MCP (решение Юры 27.12.2026).

const LABEL: CSSProperties = { fontSize: 11, color: "#A89070", letterSpacing: "0.06em" };
const NUM: CSSProperties = { fontFamily: MONO, fontVariantNumeric: "tabular-nums", whiteSpace: "nowrap" };
const HINT: CSSProperties = { fontSize: 11, color: "#A89070", marginTop: 6 };
const TARGET: Record<string, string> = { usn: "УСН", fixed: "фиксированные взносы", extra: "взнос 1%", penalty: "пени и штрафы", other: "прочее" };
const STATE: Record<string, string> = { current: "действует", history: "прежний", void: "аннулирован" };
const signed = (n: number) => (n > 0 ? "+" : n < 0 ? "−" : "") + fmt(Math.abs(n));

function Tab({ on, onClick, children }: { on: boolean; onClick: () => void; children: ReactNode }) {
  return (
    <button onClick={onClick} style={{ background: "none", border: "none", padding: "6px 0", cursor: "pointer", fontSize: 13,
      fontFamily: "inherit", whiteSpace: "nowrap", color: on ? "#1A1A1A" : "#A89070", fontWeight: on ? 600 : 400,
      borderBottom: `2px solid ${on ? "#E8592A" : "transparent"}` }}>{children}</button>
  );
}

function Row({ left, sub, right, color = "#1A1A1A" }: { left: ReactNode; sub?: ReactNode; right: ReactNode; color?: string }) {
  return (
    <div style={{ display: "flex", justifyContent: "space-between", gap: 16, padding: "8px 0", borderBottom: "1px solid #F2EFE9", alignItems: "baseline" }}>
      <div style={{ minWidth: 0 }}>
        <div style={{ fontSize: 12, color: "#1A1A1A", overflowWrap: "anywhere" }}>{left}</div>
        {sub && <div style={{ fontSize: 11, color: "#A89070", overflowWrap: "anywhere" }}>{sub}</div>}
      </div>
      <div style={{ ...NUM, fontSize: 13, fontWeight: 600, color, flexShrink: 0 }}>{right}</div>
    </div>
  );
}

function Quarters({ qs }: { qs: any[] }) {
  const rows: [string, (q: any) => ReactNode, boolean?][] = [
    ["Доход квартала", q => fmt(q.income_quarter)],
    ["Доход с начала года", q => fmt(q.income_ytd)],
    ["Налог с начала года", q => fmt(q.tax_ytd)],
    ["Вычет: фиксированные", q => fmt(q.fixed_deduction)],
    ["Вычет: 1%", q => fmt(q.extra_deduction)],
    ["Авансы прошлых кварталов", q => fmt(q.prior_advances)],
    ["К доплате", q => <b style={{ color: debtColor(Math.max(0, q.due), "out") }}>{q.due < 0 ? signed(q.due) : fmt(q.due)}</b>, true],
    ["Срок", q => fmtDate(q.deadline)],
    ["Зачтено с ЕНС", q => fmt(q.offset)],
    ["Бухгалтер", q => !q.accountant ? "—" : <>{fmt(q.accountant.due)}<div style={{ fontSize: 10, color: "#A89070" }}>
      {fmtDate(q.accountant.calc_date)}{q.accountant.preliminary ? ", предв." : ""}</div></>, true],
    ["Сверка", q => !q.check ? "—" : q.check.matches ? <span style={{ color: "#4A7C59" }}>сошлось</span>
      : <span style={{ color: "#8B3A3A" }}>{q.check.diff.due ? signed(q.check.diff.due) : "расходится"}</span>],
  ];
  const cell: CSSProperties = { padding: "8px 14px", textAlign: "right", fontSize: 13, ...NUM };
  return (
    <HScroll>
      <table style={{ borderCollapse: "collapse", width: "100%", maxWidth: 900 }}>
        <thead><tr style={{ borderBottom: "1px solid #EDEBE6" }}><th />
          {qs.map(q => <th key={q.quarter} style={{ ...cell, ...LABEL, fontWeight: 400 }}>Квартал {q.quarter}</th>)}</tr></thead>
        <tbody>
          {rows.map(([name, render, strong]) => (
            <tr key={name} style={{ borderBottom: "1px solid #F2EFE9" }}>
              <td style={{ padding: "8px 14px 8px 0", fontSize: 12, color: strong ? "#1A1A1A" : "#6B6355", fontWeight: strong ? 600 : 400, whiteSpace: "nowrap" }}>{name}</td>
              {qs.map(q => <td key={q.quarter} style={cell}>{render(q)}</td>)}
            </tr>
          ))}
        </tbody>
      </table>
    </HScroll>
  );
}

function Income({ year }: { year: number }) {
  const { data, isLoading, isError, error } = useQuery({ queryKey: ["taxes", "income", year], queryFn: () => taxApi.income(year) });
  if (isError) return <QueryError error={error} what="поступления" />;
  if (isLoading || !data) return <div style={HINT}>Загружаем...</div>;
  return (
    <div style={{ maxWidth: 900 }}>
      <div style={{ fontSize: 12, color: "#6B6355", marginBottom: 8 }}>
        В базе {fmt(data.taxable)}, не в базе {fmt(data.excluded)}, поступлений {data.count}
      </div>
      {[...data.items].reverse().map((r: any) => (
        <Row key={r.id} left={r.counterparty || "—"} color={r.taxable ? "#4A7C59" : "#A89070"} right={fmt(r.amount)}
          sub={<>{fmtDate(r.date)} · {r.purpose}{!r.taxable && <b style={{ color: "#1A1A1A" }}> · не в базе: {r.reason}</b>}</>} />
      ))}
    </div>
  );
}

function History({ year }: { year: number }) {
  const { data, isLoading, isError, error } = useQuery({ queryKey: ["taxes", "history", year], queryFn: () => taxApi.history(year) });
  if (isError) return <QueryError error={error} what="историю налогов" />;
  if (isLoading || !data) return <div style={HINT}>Загружаем...</div>;
  const gray = (v: unknown) => (v ? "#A89070" : "#1A1A1A");
  return (
    <div style={{ maxWidth: 900, display: "flex", flexDirection: "column", gap: 24 }}>
      <div>
        <div style={LABEL}>РАСЧЁТЫ БУХГАЛТЕРА</div>
        {!data.calculations.length && <div style={HINT}>За {year} год расчёты ещё не внесены</div>}
        {data.calculations.map((c: any) => (
          <Row key={c.id} color={gray(c.state !== "current")} right={fmt(c.due)}
            left={`Квартал ${c.quarter} · от ${fmtDate(c.calc_date)} · ${STATE[c.state]}${c.preliminary ? " · предварительный" : ""}`}
            sub={[`доход ${fmt(c.income_ytd)}`, c.source, c.note, c.void_reason].filter(Boolean).join(" · ")} />
        ))}
      </div>
      <div>
        <div style={LABEL}>САЛЬДО И ЗАЧЁТЫ ЕНС</div>
        {!data.ens_entries.length && <div style={HINT}>Записей ещё нет</div>}
        {data.ens_entries.map((e: any) => (
          <Row key={e.id} color={gray(e.voided_at)} right={e.kind === "saldo" ? signed(e.amount) : fmt(e.amount)}
            left={`${fmtDate(e.entry_date)} · ${e.kind === "saldo" ? "сальдо ЕНС" : e.kind === "enp" ? "ЕНП не с р/с"
              : `зачёт: ${TARGET[e.target]}${e.target_quarter ? `, квартал ${e.target_quarter},` : ""} ${e.target_year ?? ""}`}${e.voided_at ? " · аннулировано" : ""}`}
            sub={[e.doc, e.source, e.void_reason].filter(Boolean).join(" · ")} />
        ))}
      </div>
      <div>
        <div style={LABEL}>ЕНП С РАСЧЁТНОГО СЧЁТА</div>
        {data.enp_bank.map((p: any) => <Row key={p.id} left={p.counterparty} sub={`${fmtDate(p.date)} · ${p.purpose}`} right={fmt(p.amount)} />)}
      </div>
    </div>
  );
}

export default function Taxes() {
  const now = new Date().getFullYear();
  const [year, setYear] = useState(now);
  const [view, setView] = useState<"book" | "income" | "history">("book");
  const isMobile = useIsMobile();
  const { data, isLoading, isError, error } = useQuery({ queryKey: ["taxes", "book", year], queryFn: () => taxApi.book(year) });

  const section: CSSProperties = { padding: isMobile ? "16px" : "20px 28px", borderBottom: "1px solid #EDEBE6" };
  const q = data?.quarters?.[data.quarters.length - 1];
  const due = Math.max(0, q?.due ?? 0);
  const saldo = data?.ens?.saldo;

  return (
    <div style={{ display: "flex", flexDirection: "column" }}>
      <div style={{ padding: isMobile ? "16px 16px 0" : "24px 28px 0", borderBottom: "1px solid #EDEBE6" }}>
        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "baseline", gap: 16 }}>
          <div style={{ fontSize: 26, fontWeight: 700, color: "#1A1A1A", letterSpacing: "-0.03em" }}>Налоги</div>
          <div style={{ display: "flex", gap: 16 }}>
            {[now - 1, now].map(y => <Tab key={y} on={y === year} onClick={() => setYear(y)}>{y}</Tab>)}
          </div>
        </div>
        <div style={{ display: "flex", gap: 24, marginTop: 14 }}>
          <Tab on={view === "book"} onClick={() => setView("book")}>Расчёт</Tab>
          <Tab on={view === "income"} onClick={() => setView("income")}>Поступления</Tab>
          <Tab on={view === "history"} onClick={() => setView("history")}>История</Tab>
        </div>
      </div>

      {view === "income" && <div style={section}><Income year={year} /></div>}
      {view === "history" && <div style={section}><History year={year} /></div>}
      {view === "book" && isLoading && <div style={{ padding: 48, color: "#A89070", fontSize: 13 }}>Загружаем...</div>}
      {view === "book" && isError && <QueryError error={error} what="налоговую книгу" />}
      {view === "book" && data && q && (
        <>
          {/* Налог к уплате — наш долг государству, то есть кредиторка (правило 24.08.2026). */}
          <div style={{ ...section, display: "flex", gap: 12, borderLeft: `3px solid ${debtColor(due, "out")}` }}>
            {due > 0 ? <WarningCircle size={17} style={{ color: debtColor(due, "out"), flexShrink: 0, marginTop: 1 }} />
              : <CheckCircle size={17} style={{ color: "#4A7C59", flexShrink: 0, marginTop: 1 }} />}
            <div>
              <div style={{ fontSize: 14, fontWeight: 600, color: due > 0 ? debtColor(due, "out") : "#4A7C59" }}>
                {due > 0 ? `УСН за квартал ${q.quarter}: доплатить ${fmt(due)} до ${fmtDate(q.deadline)}` : `УСН за квартал ${q.quarter}: доплаты нет`}
              </div>
              <div style={{ fontSize: 12, color: "#A89070", marginTop: 4 }}>
                {q.check?.matches ? `Сошлось с бухгалтером от ${fmtDate(q.accountant.calc_date)}. ` : ""}
                Расчёт по поступлениям до {fmtDate(data.bank_last_date)}, без учёта остатка на ЕНС
              </div>
              {data.issues.map((t: string) => <div key={t} style={{ fontSize: 12, color: "#8B3A3A", marginTop: 4 }}>{t}</div>)}
            </div>
          </div>

          <div style={{ display: "grid", gridTemplateColumns: isMobile ? "repeat(2, 1fr)" : "repeat(4, 1fr)", borderBottom: "1px solid #EDEBE6" }}>
            {[
              { label: "ДОХОД ЗА ГОД", value: fmt(data.income_year), sub: data.income_excluded ? `не в базе ${fmt(data.income_excluded)}` : "все поступления р/с" },
              { label: "НАЛОГ ДО ВЫЧЕТА", value: fmt(q.tax_ytd), sub: `УСН ${data.tariff?.usn_rate ?? 6}%` },
              { label: "ВЫЧЕТ ВЗНОСОВ", value: `−${fmt(q.deduction)}`, sub: "по начислению, до оплаты", color: "#4A7C59" },
              { label: "САЛЬДО ЕНС", value: saldo ? signed(saldo.amount) : "—", color: saldo ? (saldo.amount < 0 ? "#8B3A3A" : "#4A7C59") : "#A89070",
                sub: saldo ? `на ${fmtDate(saldo.entry_date)}${data.ens.enp_after_saldo ? `, после уплачено ${fmt(data.ens.enp_after_saldo)}` : ""}` : "ещё не внесено" },
            ].map((m, i) => (
              <div key={m.label} style={{ padding: isMobile ? "14px 16px" : "20px 24px",
                borderRight: (isMobile ? i % 2 === 0 : i < 3) ? "1px solid #EDEBE6" : "none",
                borderBottom: isMobile && i < 2 ? "1px solid #EDEBE6" : "none" }}>
                <div style={{ ...LABEL, fontSize: 10, marginBottom: 8 }}>{m.label}</div>
                <div style={{ ...NUM, fontSize: 19, fontWeight: 700, color: m.color ?? "#1A1A1A" }}>{m.value}</div>
                <div style={HINT}>{m.sub}</div>
              </div>
            ))}
          </div>

          <div style={section}>
            <div style={{ ...LABEL, marginBottom: 8 }}>ПО КВАРТАЛАМ</div>
            {/* на телефоне видно одну-две колонки — первым текущий квартал */}
            <Quarters qs={isMobile ? [...data.quarters].reverse() : data.quarters} />
          </div>

          <div style={{ ...section, display: "grid", gridTemplateColumns: isMobile ? "1fr" : "1fr 1fr", gap: isMobile ? 24 : 48, maxWidth: 1000 }}>
            <div>
              <div style={LABEL}>СТРАХОВЫЕ ВЗНОСЫ ЗА {year}</div>
              {data.contributions.map((c: any) => (
                <Row key={c.kind} left={c.kind === "fixed" ? "Фиксированные" : "1% с дохода свыше 300 000 ₽"}
                  sub={`до ${fmtDate(c.deadline)} · зачтено ${fmt(c.offset)}`} right={fmt(c.accrued)} />
              ))}
              {data.extra_carry.to_next_year > 0 && <div style={HINT}>В вычет {year + 1} года перенесено {fmt(data.extra_carry.to_next_year)}</div>}
              {data.extra_carry.from_previous_year > 0 && <div style={HINT}>В вычет вошло {fmt(data.extra_carry.from_previous_year)} из 1% за {year - 1} год</div>}
            </div>
            <div>
              <div style={LABEL}>ЕДИНЫЙ НАЛОГОВЫЙ СЧЁТ, {year}</div>
              <Row left="ЕНП с расчётного счёта" sub={`платежей ${data.ens.enp_bank_count}, из выписки`} right={fmt(data.ens.enp_bank)} />
              <Row left="ЕНП другими путями" right={fmt(data.ens.enp_other)} />
              <Row left="Зачтено налоговой" sub="по внесённым записям" right={fmt(data.ens.offsets)} />
            </div>
          </div>
        </>
      )}
    </div>
  );
}
