/**
 * Карточка документа: реквизиты, строки, доли по заказам, файлы, версии, история.
 * Каждое действие несёт expected_version — чужая правка не затирается.
 * Подписания и отправки здесь нет намеренно (поручение 23.12.2026).
 */
import { useState } from "react";
import { useQuery, useMutation } from "@tanstack/react-query";
import { FilePdf, LinkBreak, ArrowCounterClockwise, Plus, Paperclip, PencilSimple, Prohibit, CopySimple, CheckCircle } from "@phosphor-icons/react";
import { closingDocsApi as api } from "../../api";
import { Modal } from "../ui/Modal";
import { Button } from "../ui/Button";
import { ActionChip } from "../ui/ActionChip";
import { Loading } from "../ui/Loading";
import { QueryError } from "../ui/QueryError";
import { OrderLink } from "../ui/links";
import { fmtAmount, fmtDate } from "../ui/format";
import { MONO } from "../ui/Num";
import { useIsMobile } from "../ui/responsive";
import { EDO, EdoPill, Err, StatusPill, errText, input, lbl, useClosingRefresh } from "./shared";

const num: React.CSSProperties = { fontFamily: MONO, fontVariantNumeric: "tabular-nums", whiteSpace: "nowrap" };
const row: React.CSSProperties = { display: "flex", alignItems: "center", gap: 10, padding: "8px 0", borderBottom: "1px solid #F2EFE9", fontSize: 13, flexWrap: "wrap" };
type Mode = null | "issue" | "void" | "link" | "unlink" | "edit";

function Section({ title, right, children }: { title: string; right?: React.ReactNode; children: React.ReactNode }) {
  return (
    <div style={{ marginTop: 20 }}>
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: 6, gap: 8 }}>
        <span style={lbl}>{title}</span>{right}
      </div>
      {children}
    </div>
  );
}

export function ClosingDocModal({ id, onClose, onOpen }: { id: string; onClose: () => void; onOpen: (id: string) => void }) {
  const isMobile = useIsMobile();
  const refresh = useClosingRefresh();
  const { data: d, error, isLoading } = useQuery({ queryKey: ["closing-doc", id], queryFn: () => api.get(id) });
  const [mode, setMode] = useState<Mode>(null);
  const [f, setF] = useState<Record<string, string>>({});
  const [linkId, setLinkId] = useState("");
  const [preview, setPreview] = useState<any>(null);
  const [over, setOver] = useState(false);
  const [history, setHistory] = useState(false);
  const v = d?.row_version;
  const open = (m: Mode, init: Record<string, string> = {}) => { setMode(m); setF(init); setPreview(null); setOver(false); run.reset(); };
  const run = useMutation({
    mutationFn: (fn: () => Promise<any>) => fn(),
    onSuccess: (r: any) => { refresh(); setMode(null); if (r?.id && r.id !== id && r.status) onOpen(r.id); },
  });
  const check = useMutation({ mutationFn: (body: any) => api.act(id, "issue-preview", body), onSuccess: setPreview });
  const act = (action: string, body: any = {}) => run.mutate(() => api.act(id, action, { expected_version: v, ...body }));
  const issueBody = () => ({ number: f.number, doc_date: f.doc_date, allow_over_coverage: over, expected_version: v });
  const set = (k: string) => (e: any) => { setF(s => ({ ...s, [k]: e.target.value })); setPreview(null); };
  const field = (k: string, label: string, type = "text") => (
    <label style={{ display: "block" }}><div style={{ ...lbl, marginBottom: 4 }}>{label}</div>
      <input type={type} style={input} value={f[k] ?? ""} onChange={set(k)} /></label>
  );
  const grid: React.CSSProperties = { display: "grid", gridTemplateColumns: "1fr 1fr", gap: 10 };
  const box: React.CSSProperties = { background: "#FAF8F5", border: "1px solid #EDEBE6", padding: 14, marginTop: 14 };
  const editable = d && (d.status === "draft" || d.status === "registered");

  return (
    <Modal size="lg" eyebrow={d ? d.name : "ДОКУМЕНТ"} onClose={onClose}>
      <div style={{ padding: isMobile ? 16 : "18px 24px", overflowY: "auto" }}>
        {isLoading && <Loading />}
        {error && <QueryError error={error} what="документ" />}
        {d && <>
          <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" }}>
            <StatusPill d={d} /><EdoPill status={d.edo_status} />
            <span style={{ fontSize: 11, color: "#A89070" }}>{d.direction === "out" ? "выставили мы" : "выставили нам"} · источник: {d.source}</span>
            <span style={{ ...num, marginLeft: "auto", fontSize: 20, fontWeight: 700 }}>{fmtAmount(d.total)} ₽</span>
          </div>
          {d.void_reason && <Err text={`Аннулирован: ${d.void_reason}`} />}

          <div style={{ display: "flex", gap: 6, flexWrap: "wrap", marginTop: 14 }}>
            {d.status === "draft" && <>
              <Button size="sm" variant="primary" onClick={() => open("issue", { number: d.number ?? "", doc_date: d.doc_date ?? new Date().toLocaleDateString("sv-SE") })}>
                <CheckCircle size={13} /> Выпустить</Button>
              <ActionChip icon={<FilePdf size={12} />} label="Посмотреть PDF" onClick={() => window.open(api.draftPdfUrl(id), "_blank")} />
            </>}
            {editable && <ActionChip icon={<PencilSimple size={12} />} label="Реквизиты" onClick={() => open("edit", {
              buyer_name: (d.direction === "out" ? d.buyer_name : d.seller_name) ?? "", inn: (d.direction === "out" ? d.buyer_inn : d.seller_inn) ?? "",
              kpp: (d.direction === "out" ? d.buyer_kpp : d.seller_kpp) ?? "", address: (d.direction === "out" ? d.buyer_address : d.seller_address) ?? "",
              basis: d.basis ?? "", notes: d.notes ?? "" })} />}
            {d.direction === "out" && d.kind !== "ukd" && d.effective &&
              <ActionChip icon={<CopySimple size={12} />} label="Исправление" title="Черновик исправления: тот же номер, следующий № исправления" onClick={() => act("revision")} />}
            {d.status !== "void"
              ? <ActionChip icon={<Prohibit size={12} />} label="Аннулировать" onClick={() => open("void")} />
              : <ActionChip icon={<ArrowCounterClockwise size={12} />} label="Вернуть" onClick={() => act("restore")} />}
          </div>
          {!mode && <Err text={run.error ? errText(run.error) : null} />}

          {mode === "issue" && <div style={box}>
            <div style={grid}>{field("number", "НОМЕР")}{field("doc_date", "ДАТА", "date")}</div>
            <NumberHint kind={d.kind} />
            {preview && <div style={{ marginTop: 10, fontSize: 12, lineHeight: 1.6 }}>
              {preview.errors.map((x: string) => <div key={x} style={{ color: "#8B3A3A" }}>✕ {x}</div>)}
              {preview.warnings.map((x: string) => <div key={x} style={{ color: "#6B6355" }}>! {x}</div>)}
              {preview.coverage.map((c: any) => <div key={c.order_number} style={{ color: "#6B6355" }}>
                {c.order_number}: закрыто {fmtAmount(c.closed_before)} → {fmtAmount(c.closed_after)} из {fmtAmount(c.price)} ₽</div>)}
              {preview.can_issue && <div style={{ color: "#4A7C59" }}>Номер свободен, можно выпускать</div>}
            </div>}
            <label style={{ display: "flex", gap: 6, alignItems: "center", fontSize: 12, color: "#6B6355", marginTop: 10 }}>
              <input type="checkbox" checked={over} onChange={e => { setOver(e.target.checked); setPreview(null); }} /> разрешить закрыть больше цены заказа
            </label>
            <Err text={check.error ? errText(check.error) : run.error ? errText(run.error) : null} />
            <div style={{ display: "flex", gap: 8, marginTop: 10 }}>
              {preview?.can_issue
                ? <Button size="sm" variant="primary" disabled={run.isPending} onClick={() => act("issue", { ...issueBody(), preview_key: preview.preview_key })}>{run.isPending ? "Выпускаю…" : "Выпустить и сохранить в архив"}</Button>
                : <Button size="sm" variant="primary" disabled={!f.number || !f.doc_date || check.isPending} onClick={() => check.mutate(issueBody())}>Проверить</Button>}
              <Button size="sm" onClick={() => setMode(null)}>Отмена</Button>
            </div>
          </div>}

          {(mode === "void" || mode === "unlink") && <div style={box}>
            {field("reason", mode === "void" ? "ПРИЧИНА АННУЛИРОВАНИЯ" : "ПОЧЕМУ СНИМАЕМ СВЯЗЬ")}
            <Err text={run.error ? errText(run.error) : null} />
            <div style={{ display: "flex", gap: 8, marginTop: 10 }}>
              <Button size="sm" variant="danger" disabled={(f.reason ?? "").trim().length < 3 || run.isPending}
                onClick={() => act(mode === "void" ? "void" : `links/${linkId}/remove`, { reason: f.reason })}>{mode === "void" ? "Аннулировать" : "Снять связь"}</Button>
              <Button size="sm" onClick={() => setMode(null)}>Отмена</Button>
            </div>
          </div>}

          {mode === "edit" && <div style={box}>
            <div style={{ display: "grid", gap: 10 }}>
              {field("buyer_name", "КОНТРАГЕНТ")}
              <div style={grid}>{field("inn", "ИНН")}{field("kpp", "КПП")}</div>
              {field("address", "АДРЕС")}{field("basis", "ОСНОВАНИЕ")}{field("notes", "ЗАМЕТКА")}
            </div>
            <Err text={run.error ? errText(run.error) : null} />
            <div style={{ display: "flex", gap: 8, marginTop: 10 }}>
              <Button size="sm" variant="primary" disabled={run.isPending} onClick={() => run.mutate(() => api.patch(id, {
                expected_version: v, basis: f.basis || null, notes: f.notes || null,
                [d.direction === "out" ? "buyer" : "seller"]: { name: f.buyer_name || null, inn: f.inn || null, kpp: f.kpp || null, address: f.address || null } }))}>Сохранить</Button>
              <Button size="sm" onClick={() => setMode(null)}>Отмена</Button>
            </div>
          </div>}

          <Section title="РЕКВИЗИТЫ">
            <div style={{ fontSize: 13, lineHeight: 1.7, color: "#1A1A1A", overflowWrap: "anywhere" }}>
              {([["Продавец", "seller"], ["Покупатель", "buyer"]] as const).map(([t, s]) => <div key={s}><span style={{ color: "#A89070" }}>{t}: </span>
                {d[`${s}_name`] || "—"}{d[`${s}_inn`] && ` · ИНН ${d[`${s}_inn`]}`}{d[`${s}_kpp`] && ` · КПП ${d[`${s}_kpp`]}`}</div>)}
              <div><span style={{ color: "#A89070" }}>Основание: </span>{d.basis || "—"}</div>
              {d.payment_docs?.length > 0 && <div><span style={{ color: "#A89070" }}>Платёжный документ (5): </span>
                {d.payment_docs.map((x: any) => `№ ${x.number} от ${x.date.split("-").reverse().join(".")}`).join(", ")}</div>}
              {d.vat_total > 0 && <div><span style={{ color: "#A89070" }}>В т.ч. НДС: </span>{fmtAmount(d.vat_total)} ₽</div>}
              {d.external_id && <div><span style={{ color: "#A89070" }}>Внешний ID: </span>{d.external_id}</div>}
              {d.notes && <div><span style={{ color: "#A89070" }}>Заметка: </span>{d.notes}</div>}
              {d.status !== "void" && <label style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}><span style={{ color: "#A89070" }}>Статус в ЭДО (не оплата):</span>
                <select value={d.edo_status} disabled={run.isPending} style={{ ...input, width: "auto", padding: "4px 8px", fontSize: 12 }}
                  onChange={e => { const s = e.target.value; run.mutate(() => api.patch(id, { expected_version: v, edo_status: s })); }}>
                  {Object.entries(EDO).map(([k, t]) => <option key={k} value={k}>{t}</option>)}
                </select></label>}
            </div>
          </Section>

          <Section title="ЗАКАЗЫ И ДОЛИ" right={d.status !== "void" && Math.abs(d.unlinked) > 0.01 && mode !== "link"
            ? <ActionChip icon={<Plus size={12} />} label="Привязать" onClick={() => open("link", { amount: String(d.unlinked) })} /> : null}>
            {d.links.map((l: any) => <div key={l.id} style={row}>
              <OrderLink id={l.order_number ? l.order_id : null}>{l.order_title ?? "заказ удалён"}</OrderLink>
              <span style={{ fontSize: 11, color: "#A89070" }}>{l.order_number}{l.note ? ` · ${l.note}` : ""}</span>
              <span style={{ ...num, marginLeft: "auto", fontWeight: 600 }}>{fmtAmount(l.amount)} ₽</span>
              {d.status !== "void" && <ActionChip icon={<LinkBreak size={12} />} label="Снять" onClick={() => { setLinkId(l.id); open("unlink"); }} />}
            </div>)}
            {Math.abs(d.unlinked) > 0.01 && <div style={{ fontSize: 12, color: "#8B3A3A", padding: "8px 0" }}>Не распределено: <span style={num}>{fmtAmount(d.unlinked)} ₽</span></div>}
            {mode === "link" && <div style={box}>
              <div style={grid}>{field("order", "ЗАКАЗ (НОМЕР ИЛИ ТОЧНОЕ НАЗВАНИЕ)")}{field("amount", "ДОЛЯ, ₽")}</div>
              <Err text={run.error ? errText(run.error) : null} />
              <div style={{ display: "flex", gap: 8, marginTop: 10 }}>
                <Button size="sm" variant="primary" disabled={!f.order || run.isPending} onClick={() => act("links", {
                  order: /^\d+$/.test(f.order.trim()) ? `ORD-${f.order.trim().padStart(3, "0")}` : f.order.trim(),
                  amount: f.amount ? Number(f.amount.replace(/\s/g, "").replace(",", ".")) : null })}>Привязать</Button>
                <Button size="sm" onClick={() => setMode(null)}>Отмена</Button>
              </div>
            </div>}
            {d.removed_links.map((l: any) => <div key={l.id} style={{ ...row, color: "#A89070", fontSize: 12 }}>
              <span>снята: {l.order_number ?? "заказ удалён"} · {fmtAmount(l.amount)} ₽ · {l.removed_reason}</span>
              {l.order_number && d.status !== "void" && <span style={{ marginLeft: "auto" }}><ActionChip icon={<ArrowCounterClockwise size={12} />} label="Вернуть" onClick={() => act(`links/${l.id}/restore`)} /></span>}
            </div>)}
          </Section>

          <Section title={`СТРОКИ (${d.lines.length})`}>
            {d.lines.map((l: any) => <div key={l.n} style={{ ...row, flexWrap: "nowrap", alignItems: "baseline" }}>
              <span style={{ flex: 1, minWidth: 0, overflowWrap: "anywhere" }}>{l.title}</span>
              {l.qty != null && <span style={{ ...num, fontSize: 11, color: "#A89070" }}>{l.qty} {l.unit} × {fmtAmount(l.price)}</span>}
              <span style={{ ...num, fontWeight: 600 }}>{fmtAmount(l.amount)} ₽</span>
            </div>)}
          </Section>

          <Section title="АРХИВ" right={d.status !== "void" && <label style={{ cursor: "pointer", fontSize: 11, color: "#6B6355", border: "1px solid #EDEBE6", padding: "4px 9px", display: "inline-flex", gap: 5, alignItems: "center" }}>
            <Paperclip size={12} /> Подшить файл
            <input type="file" hidden onChange={e => { const file = e.target.files?.[0]; e.target.value = ""; if (file) run.mutate(() => api.upload(id, v, d.status === "issued" ? "signed" : "original", file)); }} /></label>}>
            {d.files.length === 0 && <div style={{ fontSize: 12, color: "#A89070" }}>Файлов нет</div>}
            {d.files.map((x: any) => <div key={x.id} style={row}>
              <a href={api.fileUrl(x.id)} target="_blank" rel="noreferrer" style={{ color: "#1A1A1A", overflowWrap: "anywhere" }}>{x.filename}</a>
              <span style={{ marginLeft: "auto", fontSize: 11, color: "#A89070" }}>{x.role === "issued" ? "выпущенный" : x.role === "signed" ? "подписанный" : "оригинал"}</span>
            </div>)}
          </Section>

          {d.versions.length > 0 && <Section title="СВЯЗАННЫЕ ВЕРСИИ">
            {d.versions.map((x: any) => <div key={x.id} style={{ ...row, cursor: "pointer" }} onClick={() => onOpen(x.id)}>
              <span>{x.name}</span><span style={{ ...num, marginLeft: "auto" }}>{fmtAmount(x.total)} ₽</span></div>)}
          </Section>}

          <Section title="ИСТОРИЯ" right={<ActionChip icon={null} label={history ? "Скрыть" : `Показать (${d.history.length})`} onClick={() => setHistory(!history)} />}>
            {history && d.history.map((h: any, i: number) => <div key={i} style={{ ...row, display: "block", fontSize: 12 }}>
              <div>{h.summary}</div><div style={{ color: "#A89070", fontSize: 11 }}>{fmtDate(h.at)} · {h.actor}{h.on_behalf ? ` · по просьбе: ${h.on_behalf}` : ""}</div></div>)}
          </Section>
        </>}
      </div>
    </Modal>
  );
}

function NumberHint({ kind }: { kind: string }) {
  const { data } = useQuery({ queryKey: ["closing-docs", "hint", kind], queryFn: () => api.numberHint(kind) });
  if (!data) return null;
  return <div style={{ fontSize: 11, color: "#A89070", marginTop: 8, lineHeight: 1.5 }}>
    {data.last.length ? `Последние номера ${data.year}: ${data.last.map((x: any) => x.number).join(", ")}. ` : `За ${data.year} год в реестре номеров нет. `}{data.note}
  </div>;
}
