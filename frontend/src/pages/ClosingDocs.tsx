/**
 * «УПД и акты» — реестр закрывающих документов (поручение 23.12.2026).
 * Четыре режима одним состоянием: реестр, покрытие заказов, расхождения, импорт.
 * Документ — факт бумаги: ни оплату, ни долг, ни цену заказа этот экран не меняет.
 */
import { useState } from "react";
import { useSearchParams } from "react-router-dom";
import { useQuery, useMutation, keepPreviousData } from "@tanstack/react-query";
import { Check, Plus, UploadSimple } from "@phosphor-icons/react";
import { closingDocsApi as api } from "../api";
import { ActionChip } from "../components/ui/ActionChip";
import { Button } from "../components/ui/Button";
import { EmptyState } from "../components/ui/EmptyState";
import { Loading } from "../components/ui/Loading";
import { QueryError } from "../components/ui/QueryError";
import { Modal } from "../components/ui/Modal";
import { OrderLink } from "../components/ui/links";
import { Pager, usePager } from "../components/ui/Pager";
import { Pill } from "../components/ui/Pill";
import { RowCard } from "../components/ui/RowCard";
import { fmtAmount, fmtDate } from "../components/ui/format";
import { MONO } from "../components/ui/Num";
import { M, useIsMobile } from "../components/ui/responsive";
import { ClosingDocModal } from "../components/closing/ClosingDocModal";
import { DraftModal } from "../components/closing/DraftModal";
import { EDO, EdoPill, Err, KIND, STATUS, StatusPill, errText, input, lbl, useClosingRefresh } from "../components/closing/shared";

type Mode = "registry" | "coverage" | "issues" | "import";
const TABS: [Mode, string][] = [["registry", "Реестр"], ["coverage", "Покрытие заказов"], ["issues", "Расхождения"], ["import", "Импорт"]];
const num: React.CSSProperties = { fontFamily: MONO, fontVariantNumeric: "tabular-nums", whiteSpace: "nowrap" };
const COVER: Record<string, string> = { none: "не закрыт", partial: "частично", covered: "закрыт", over: "больше цены" };

export default function ClosingDocs() {
  const isMobile = useIsMobile();
  const [params, setParams] = useSearchParams();
  const mode = (TABS.find(t => t[0] === params.get("mode"))?.[0] ?? "registry") as Mode;
  const [draft, setDraft] = useState(false);
  const openId = params.get("doc");
  const go = (m: Mode) => setParams(m === "registry" ? {} : { mode: m });
  const open = (id: string | null) => setParams(p => { const n = new URLSearchParams(p); if (id) n.set("doc", id); else n.delete("doc"); return n; });
  const { data: iss } = useQuery({ queryKey: ["closing-issues", "", false], queryFn: () => api.issues({ limit: 500 }) });
  const px = isMobile ? 16 : 28;
  return (
    <div style={{ height: "100%", display: "flex", flexDirection: "column", minHeight: 0 }}>
      <div style={{ padding: `${isMobile ? 16 : 24}px ${px}px 0`, borderBottom: "1px solid #EDEBE6", flexShrink: 0 }}>
        <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", marginBottom: 16, gap: 12 }}>
          <h1 style={{ fontSize: 26, fontWeight: 700, letterSpacing: "-0.03em", margin: 0 }}>УПД и акты</h1>
          <Button variant="primary" size="sm" onClick={() => setDraft(true)}><Plus size={13} weight="bold" /> Черновик</Button>
        </div>
        <div style={{ display: "flex", gap: isMobile ? 18 : 24, ...(isMobile ? M.tabStrip : null) }}>
          {TABS.map(([k, t]) => <button type="button" key={k} onClick={() => go(k)} style={{
            fontSize: 13, padding: "0 0 12px", border: "none", background: "none", cursor: "pointer", fontFamily: "inherit", flexShrink: 0,
            color: mode === k ? "#E8592A" : "#A89070", fontWeight: mode === k ? 700 : 400,
            borderBottom: `2px solid ${mode === k ? "#E8592A" : "transparent"}`, marginBottom: -1 }}>
            {t}{k === "issues" && iss?.total_count ? ` ${iss.total_count}` : ""}</button>)}
        </div>
      </div>
      <div style={{ flex: 1, minHeight: 0, overflowY: "auto" }}>
        {mode === "registry" && <Registry onOpen={open} px={px} />}
        {mode === "coverage" && <Coverage px={px} />}
        {mode === "issues" && <Issues onOpen={open} px={px} />}
        {mode === "import" && <Import px={px} onDone={() => go("registry")} />}
      </div>
      {draft && <DraftModal onClose={() => setDraft(false)} onCreated={id => { setDraft(false); open(id); }} />}
      {openId && <ClosingDocModal key={openId} id={openId} onClose={() => open(null)} onOpen={open} />}
    </div>
  );
}

function Registry({ onOpen, px }: { onOpen: (id: string) => void; px: number }) {
  const isMobile = useIsMobile();
  const [f, setF] = useState<Record<string, string>>({});
  const [total, setTotal] = useState(0);
  const pager = usePager(total, "closing-page-size");
  const query = Object.fromEntries(Object.entries(f).filter(([, v]) => v));
  const args = { ...query, offset: pager.page * pager.size, limit: Math.min(pager.size, 200) };
  const { data, error, isLoading } = useQuery({
    queryKey: ["closing-docs", args], placeholderData: keepPreviousData,
    queryFn: async () => { const r = await api.list(args); setTotal(r.total_count); return r; },
  });
  const upd = (k: string, v: string) => { setF(s => ({ ...s, [k]: v })); pager.setPage(0); };
  const sel = (k: string, label: string, opts: Record<string, string>) => (
    <select value={f[k] ?? ""} onChange={e => upd(k, e.target.value)} style={{ ...input, width: "auto", padding: "7px 8px", fontSize: 12, flexShrink: 0, color: f[k] ? "#E8592A" : "#6B6355" }}>
      <option value="">{label}</option>{Object.entries(opts).map(([v, t]) => <option key={v} value={v}>{t}</option>)}
    </select>);
  const cols = "110px minmax(150px,1.3fr) minmax(150px,1.2fr) 120px 190px";
  return <>
    <div style={{ display: "flex", gap: 8, padding: `12px ${px}px`, borderBottom: "1px solid #F2EFE9", ...(isMobile ? M.tabStrip : { flexWrap: "wrap" }) }}>
      <input value={f.q ?? ""} onChange={e => upd("q", e.target.value)} placeholder="Номер, контрагент, заказ, строка…" style={{ ...input, width: 260, fontSize: 12, flexShrink: 0 }} />
      {sel("direction", "Все стороны", { out: "Выставили мы", in: "Выставили нам" })}
      {sel("kind", "Все виды", KIND)}{sel("status", "Все, кроме аннулир.", { live: "действующие", ...STATUS })}
      {sel("edo_status", "Любой ЭДО", EDO)}{sel("linked", "Любая привязка", { yes: "привязан", partial: "частично", no: "не привязан" })}
    </div>
    {isLoading && <Loading />}{error && <QueryError error={error} what="реестр" />}
    {data && !data.items.length && <EmptyState title={Object.keys(query).length ? "По фильтрам ничего нет" : "Реестр пуст"}
      hint="Старые документы вносятся на вкладке «Импорт», новые — кнопкой «Черновик»" />}
    {data?.items.map((d: any) => {
      const who = d.direction === "out" ? d.buyer_name : d.seller_name;
      const orders = d.orders.length ? d.orders.map((o: any) => o.order_title ?? "заказ удалён").join(", ") : "не привязан";
      const pills = <span style={{ display: "flex", gap: 5, flexWrap: "wrap" }}><StatusPill d={d} /><EdoPill status={d.edo_status} /></span>;
      if (isMobile) return <RowCard key={d.id} title={d.name} sub={who} right={`${fmtAmount(d.total)} ₽`} badge={pills} meta={orders} onClick={() => onOpen(d.id)} muted={d.status === "void"} />;
      return <div key={d.id} onClick={() => onOpen(d.id)} style={{ display: "grid", gridTemplateColumns: cols, gap: 14, alignItems: "center", padding: `11px ${px}px`, borderBottom: "1px solid #F2EFE9", cursor: "pointer", fontSize: 13, opacity: d.status === "void" ? 0.55 : 1 }}
        onMouseEnter={e => (e.currentTarget.style.background = "#FAF8F5")} onMouseLeave={e => (e.currentTarget.style.background = "transparent")}>
        <div><div style={{ fontWeight: 600 }}>{KIND[d.kind]} {d.number ?? "б/н"}{d.revision ? ` · испр. ${d.revision}` : ""}</div><div style={{ fontSize: 11, color: "#A89070" }}>{d.doc_date ? fmtDate(d.doc_date) : "без даты"}</div></div>
        <div style={{ minWidth: 0 }}><div style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>{who ?? "—"}</div><div style={{ fontSize: 11, color: "#A89070" }}>{d.direction === "out" ? "выставили мы" : "выставили нам"}</div></div>
        <div style={{ minWidth: 0, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap", color: d.orders.length ? "#6B6355" : "#8B3A3A", fontSize: 12 }}>{orders}</div>
        <div style={{ ...num, textAlign: "right", fontWeight: 600 }}>{fmtAmount(d.total)} ₽</div>{pills}
      </div>;
    })}
    {!!data?.total_count && <div style={{ padding: `12px ${px}px`, display: "flex", gap: 18, alignItems: "center", flexWrap: "wrap", fontSize: 12, color: "#6B6355" }}>
      <span>Выставили: <b style={num}>{fmtAmount(data.sums.out)} ₽</b></span><span>Нам: <b style={num}>{fmtAmount(data.sums.in)} ₽</b></span>
      <span style={{ marginLeft: "auto" }}><Pager pager={pager} totalCount={data.total_count} /></span></div>}
  </>;
}

function Coverage({ px }: { px: number }) {
  const isMobile = useIsMobile();
  const [state, setState] = useState("");
  const { data, error, isLoading } = useQuery({ queryKey: ["closing-coverage", "all"], queryFn: () => api.coverage() });
  const rows = (data?.items ?? []).filter((c: any) => !state || c.state === state);
  return <>
    <div style={{ display: "flex", gap: 16, padding: `12px ${px}px`, borderBottom: "1px solid #F2EFE9", ...(isMobile ? M.tabStrip : null) }}>
      {["", "none", "partial", "covered", "over"].map(s => <button type="button" key={s} onClick={() => setState(s)} style={{ border: "none", background: "none", cursor: "pointer", fontSize: 12, padding: 0, fontFamily: "inherit", flexShrink: 0, color: state === s ? "#E8592A" : "#6B6355", fontWeight: state === s ? 700 : 400 }}>
        {s ? `${COVER[s]} ${data?.counts?.[s] ?? 0}` : "Все"}</button>)}
    </div>
    {isLoading && <Loading />}{error && <QueryError error={error} what="покрытие" />}
    {data && !rows.length && <EmptyState title="Заказов нет" />}
    {rows.map((c: any) => {
      const pct = c.revenue > 0 ? Math.min(100, c.closed / c.revenue * 100) : 0;
      const bar = <div style={{ height: 2, background: "#EDEBE6", marginTop: 6 }}><div style={{ height: 2, width: `${pct}%`, background: c.state === "over" ? "#8B3A3A" : "#1A1A1A" }} /></div>;
      const sums = <>{fmtAmount(c.closed)} из {fmtAmount(c.revenue)} ₽</>;
      const pill = <Pill tone={c.state === "over" ? "overdue" : c.state === "covered" ? "ok" : "neutral"}>{COVER[c.state]}</Pill>;
      if (isMobile) return <RowCard key={c.order_id} title={<OrderLink id={c.order_id}>{c.title}</OrderLink>} sub={c.customer} right={sums} badge={pill} meta={bar} />;
      return <div key={c.order_id} style={{ display: "grid", gridTemplateColumns: "minmax(180px,1.4fr) 240px 170px 110px", gap: 16, alignItems: "center", padding: `11px ${px}px`, borderBottom: "1px solid #F2EFE9", fontSize: 13 }}>
        <div style={{ minWidth: 0 }}><OrderLink id={c.order_id}>{c.title}</OrderLink><div style={{ fontSize: 11, color: "#A89070" }}>{c.number} · {c.customer ?? "без клиента"}</div></div>
        <div><div style={num}>{sums}</div>{bar}</div>
        <div style={{ ...num, fontSize: 12, color: "#6B6355" }}>оплачено {fmtAmount(c.paid)} ₽{c.draft > 0 && <div style={{ color: "#A89070", fontSize: 11 }}>в черновиках {fmtAmount(c.draft)}</div>}</div>
        <div>{pill}</div>
      </div>;
    })}
  </>;
}

function Issues({ onOpen, px }: { onOpen: (id: string) => void; px: number }) {
  const refresh = useClosingRefresh();
  const [acked, setAcked] = useState(false);
  const [type, setType] = useState("");
  const [cur, setCur] = useState<any>(null);
  const [reason, setReason] = useState("");
  const { data, error, isLoading } = useQuery({ queryKey: ["closing-issues", type, acked], placeholderData: keepPreviousData, queryFn: () => api.issues({ limit: 500, type: type || undefined, include_acknowledged: acked ? 1 : 0 }) });
  const run = useMutation({ mutationFn: (fn: () => Promise<any>) => fn(), onSuccess: () => { refresh(); setCur(null); setReason(""); } });
  return <>
    <div style={{ display: "flex", gap: 14, padding: `12px ${px}px`, borderBottom: "1px solid #F2EFE9", alignItems: "center", flexWrap: "wrap", fontSize: 12, color: "#6B6355" }}>
      <select value={type} onChange={e => setType(e.target.value)} style={{ ...input, width: "auto", maxWidth: "100%", padding: "7px 8px", fontSize: 12 }}>
        <option value="">Все виды</option>{Object.entries(data?.titles ?? {}).map(([k, t]: any) => <option key={k} value={k}>{t}{data.counts[k] ? ` (${data.counts[k]})` : ""}</option>)}
      </select>
      <label style={{ display: "flex", gap: 6, alignItems: "center" }}><input type="checkbox" checked={acked} onChange={e => setAcked(e.target.checked)} /> показать принятые</label>
    </div>
    {isLoading && <Loading />}{error && <QueryError error={error} what="расхождения" />}{!cur && <div style={{ padding: `0 ${px}px` }}><Err text={run.error ? errText(run.error) : null} /></div>}
    {data && !data.items.length && <EmptyState title="Расхождений нет" />}
    {data?.items.map((x: any) => <div key={x.issue_key} style={{ display: "flex", gap: 12, alignItems: "center", padding: `11px ${px}px`, borderBottom: "1px solid #F2EFE9", fontSize: 13, flexWrap: "wrap", opacity: x.acknowledged ? 0.6 : 1 }}>
      <div style={{ flex: "1 1 260px", minWidth: 0 }}>
        <div onClick={() => x.doc_id && onOpen(x.doc_id)} style={{ cursor: x.doc_id ? "pointer" : "default" }}>{x.doc_id ? x.text : <OrderLink id={x.order_id}>{x.text}</OrderLink>}</div>
        <div style={{ fontSize: 11, color: "#A89070" }}>{x.type_title}{x.acknowledged && ` · принято: ${x.acknowledged.reason}`}</div>
      </div>
      {x.acknowledged ? <ActionChip icon={null} label="Вернуть в очередь" onClick={() => run.mutate(() => api.unack(x.issue_key))} />
        : <ActionChip icon={<Check size={12} />} label="Так и надо" title="Убрать из очереди, пока цифры не изменятся" onClick={() => { run.reset(); setCur(x); }} />}
    </div>)}
    {cur && <Modal size="sm" eyebrow="ПРИНЯТЬ РАСХОЖДЕНИЕ" onClose={() => setCur(null)} onCancel={() => setCur(null)} canSave={reason.trim().length >= 3} saving={run.isPending} onSave={() => run.mutate(() => api.ack(cur.issue_key, cur.signature, reason))}>
      <div style={{ padding: "18px 24px" }}><div style={{ fontSize: 13, marginBottom: 14 }}>{cur.text}</div><div style={{ ...lbl, marginBottom: 4 }}>ПОЧЕМУ ТАК И НАДО</div>
        <input autoFocus style={input} value={reason} onChange={e => setReason(e.target.value)} /><Err text={run.error ? errText(run.error) : null} /></div></Modal>}
  </>;
}

const VERDICT: Record<string, [string, any]> = { new: ["новый", "ok"], duplicate: ["уже есть", "neutral"], conflict: ["конфликт", "overdue"], error: ["ошибка", "overdue"] };

/** XML формата ФНС (выгрузка СБИС/1С) → предпросмотр → импорт; исходный файл подшивается к документу. */
function Import({ px, onDone }: { px: number; onDone: () => void }) {
  const refresh = useClosingRefresh();
  const [source, setSource] = useState("sbis");
  const [items, setItems] = useState<{ file: File; doc: any; warnings: string[] }[]>([]);
  const [bad, setBad] = useState<string[]>([]);
  const [pv, setPv] = useState<any>(null);
  const [result, setResult] = useState<string[] | null>(null);
  const preview = async (list: typeof items, src: string) => setPv(list.length ? await api.importPreview(src, list.map(i => i.doc)) : null);
  const add = useMutation({ mutationFn: async (files: File[]) => {
    const ok = [...items], fails: string[] = [];
    for (const file of files) {
      try { const r = await api.parseXml(file); ok.push({ file, doc: r.doc, warnings: r.warnings }); } catch (e) { fails.push(errText(e, file.name)); }
    }
    setItems(ok); setBad(fails); setResult(null); await preview(ok, source);
  } });
  const drop = useMutation({ mutationFn: async (i: number) => { const l = items.filter((_, n) => n !== i); setItems(l); await preview(l, source); } });
  const change = useMutation({ mutationFn: async (s: string) => { setSource(s); await preview(items, s); } });
  const save = useMutation({ mutationFn: async () => {
    const r = await api.importDocs(source, items.map(i => i.doc), pv.preview_key);
    const out = [`Внесено: ${r.created.length}, пропущено как уже внесённые: ${r.skipped.length}`];
    for (const c of r.created) {
      try { await api.upload(c.id, 1, "original", items[c.index].file); } catch (e) { out.push(`${c.name}: документ внесён, файл не подшит — ${errText(e)}`); }
    }
    return out;
  }, onSuccess: out => { setResult(out); setItems([]); setPv(null); refresh(); }, onError: () => { preview(items, source).catch(() => {}); } });
  const busy = add.isPending || drop.isPending || change.isPending || save.isPending;
  const err = add.error || drop.error || change.error || save.error;
  return <div style={{ padding: `18px ${px}px`, maxWidth: 900 }}>
    <div style={{ fontSize: 13, color: "#6B6355", lineHeight: 1.6, marginBottom: 14 }}>Выбери XML-файлы УПД, выгруженные из СБИС или 1С. Сначала покажу, что в них и нет ли дублей, — без твоего подтверждения ничего не внесётся.</div>
    <div style={{ display: "flex", gap: 10, alignItems: "center", flexWrap: "wrap" }}>
      <select value={source} disabled={busy} onChange={e => change.mutate(e.target.value)} style={{ ...input, width: "auto" }}><option value="sbis">из СБИС</option><option value="1c">из 1С</option><option value="diadoc">из Диадока</option></select>
      <label style={{ display: "inline-flex", gap: 6, alignItems: "center", border: "1px solid #EDEBE6", padding: "8px 14px", fontSize: 13, fontWeight: 600, cursor: "pointer" }}><UploadSimple size={14} /> Выбрать XML
        <input type="file" accept=".xml" multiple hidden disabled={busy} onChange={e => { const l = Array.from(e.target.files ?? []); e.target.value = ""; if (l.length) add.mutate(l); }} /></label>
      {pv && <Button variant="primary" disabled={!pv.can_import || busy} onClick={() => save.mutate()}>{save.isPending ? "Вношу…" : `Внести новые: ${pv.counts.new}`}</Button>}
    </div>
    {bad.map(b => <Err key={b} text={b} />)}<Err text={err ? errText(err) : null} />
    {pv && !pv.can_import && pv.counts.new > 0 && <Err text="Убери строки с конфликтом или ошибкой — набор вносится целиком" />}
    {result && <div style={{ marginTop: 14, fontSize: 13, lineHeight: 1.6 }}>{result.map(r => <div key={r}>{r}</div>)}<div style={{ marginTop: 8 }}><Button size="sm" onClick={onDone}>Открыть реестр</Button></div></div>}
    {pv?.items.map((x: any) => <div key={x.index} style={{ borderBottom: "1px solid #F2EFE9", padding: "12px 0", fontSize: 13 }}>
      <div style={{ display: "flex", gap: 10, alignItems: "center", flexWrap: "wrap" }}><Pill tone={VERDICT[x.verdict][1]}>{VERDICT[x.verdict][0]}</Pill><b>{x.name ?? items[x.index]?.file.name}</b><span style={{ color: "#6B6355" }}>{x.direction === "in" ? x.seller : x.buyer}</span>
        <span style={{ ...num, marginLeft: "auto", fontWeight: 600 }}>{fmtAmount(x.total)} ₽</span><ActionChip icon={null} label="Убрать" disabled={busy} onClick={() => drop.mutate(x.index)} /></div>
      <div style={{ fontSize: 11, color: "#A89070", marginTop: 4, lineHeight: 1.5 }}>
        {x.message && <div>{x.message}</div>}{x.errors.map((e: string) => <div key={e} style={{ color: "#8B3A3A" }}>{e}</div>)}
        {[...x.warnings, ...(items[x.index]?.warnings ?? [])].map((w: string) => <div key={w}>{w}</div>)}
        {!!x.suggested_orders?.length && <div>Возможные заказы: {x.suggested_orders.map((o: any) => o.title).join(", ")} — привязать можно в карточке после импорта</div>}
      </div></div>)}
  </div>;
}
