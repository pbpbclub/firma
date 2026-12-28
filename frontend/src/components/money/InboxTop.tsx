/**
 * Верх «Разноски»: сколько осталось, что можно закрыть одним нажатием и в каких
 * месяцах застряло. Столбики строятся только по полной очереди банка: часть очереди
 * показала бы ложную картину, поэтому вместо графика тогда стоит фраза.
 */
import { useIsMobile } from "../ui/responsive";
import { Button } from "../ui/Button";
import { SegBar } from "../ui/SegBar";
import { MONO } from "../ui/Num";
import { T } from "../ui/type";
import { fmtMoney } from "../ui/format";

const SHORT = ["янв", "фев", "мар", "апр", "май", "июн", "июл", "авг", "сен", "окт", "ноя", "дек"];
const FULL = ["Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь"];
const MAX_BARS = 8;

/** Первое число месяца, раньше которого всё точно старше трёх месяцев. */
export function oldBorder(now = new Date()): string {
  const d = new Date(now.getFullYear(), now.getMonth() - 3, 1);
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-01`;
}
export const sumOf = (rows: any[]) => rows.reduce((a, t) => a + (t.amount || 0), 0);

type Bar = { label: string; sum: number; count: number; old: boolean };
function bars(queue: any[]): Bar[] {
  const border = oldBorder().slice(0, 7), now = new Date();
  const by = new Map<string, any[]>();
  for (const t of queue) { const k = (t.date || "").slice(0, 7); by.set(k, [...(by.get(k) ?? []), t]); }
  const keys = Array.from({ length: MAX_BARS - 1 }, (_, i) => {
    const d = new Date(now.getFullYear(), now.getMonth() - (MAX_BARS - 2 - i), 1);
    return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`;
  });
  const earlier = queue.filter(t => (t.date || "").slice(0, 7) < keys[0]);
  const out = keys.map(k => ({ label: SHORT[+k.slice(5) - 1], sum: sumOf(by.get(k) ?? []), count: by.get(k)?.length ?? 0, old: k < border }));
  return earlier.length ? [{ label: "раньше", sum: sumOf(earlier), count: earlier.length, old: true }, ...out] : out;
}

export function InboxTop({ rows, hinted, rest, picked, queue, partial, month, busy, disabled, hintsFailed, onBulk, onShowOld }: {
  rows: any[];                 // очередь на экране, без скрытых
  hinted: any[]; picked: number;
  rest: number;                // с подсказкой, но вместе не помещаются в строку сметы
  queue: any[] | null;         // вся очередь банка без отборов
  partial: boolean;            // показаны не все платежи
  month: { month: string; total: number; done: number; hidden?: number } | null;
  busy: string; disabled: boolean; hintsFailed?: boolean;
  onBulk: () => void; onShowOld: () => void;
}) {
  const isMobile = useIsMobile();
  const list = queue && !partial ? bars(queue) : [];
  const peak = Math.max(1, ...list.map(b => b.sum));
  const old = list.filter(b => b.old && b.count > 0);
  const share = month && month.total > 0 ? Math.floor(month.done / month.total * 100) : null;
  return (
    <div style={{ display: "grid", gridTemplateColumns: isMobile ? "minmax(0, 1fr)" : "minmax(0, 1fr) minmax(0, 1fr)", borderBottom: "1px solid #EDEBE6" }}>
      <div style={{ background: "#FFF8F5", padding: isMobile ? "14px 16px 16px" : "18px 28px 20px" }}>
        <div style={{ ...T.colLabel, color: "#6B6355" }}>Осталось разнести</div>
        <div style={{ ...T.hero, fontSize: isMobile ? 22 : 30, margin: "6px 0 4px" }}>{fmtMoney(sumOf(rows))}{partial && "+"}</div>
        <div style={{ fontSize: 13, color: "#6B6355", marginBottom: 14 }}>
          Платежей: {rows.length}{partial && "+"}. {hinted.length ? `С готовой подсказкой: ${hinted.length}, на ${fmtMoney(sumOf(hinted))}` : hintsFailed ? "Подсказки не посчитались: разнеси вручную или обнови страницу" : "Готовых подсказок нет"}{rest > 0 && `. Ещё ${rest} проверь по одному: больше остатка строки сметы`}
        </div>
        <Button variant="primary" disabled={disabled || !hinted.length || !!busy} onClick={onBulk}
          style={{ fontSize: isMobile ? 14 : 13, justifyContent: "center", ...(isMobile ? { width: "100%" } : null) }}>
          {busy || (picked ? `Разнести отмеченные: ${picked}` : hinted.length ? `Разнести с подсказкой: ${hinted.length}` : hintsFailed ? "Подсказки недоступны" : "Подсказок нет")}
        </Button>
        {share != null && (
          <div style={{ marginTop: 16, maxWidth: 360 }}>
            <div style={{ fontSize: 13, marginBottom: 6 }}>{FULL[+month!.month.slice(5) - 1]} разнесён на <b style={{ fontFamily: MONO }}>{share} %</b></div>
            <SegBar height={6} total={month!.total} segments={[{ value: month!.done, color: "#6B6355" }]} />
            {(month!.hidden ?? 0) > 0 && <div style={{ fontSize: 11, color: "#6B6355", marginTop: 5 }}>скрыто из очереди, в доле не участвует: {fmtMoney(month!.hidden!)}</div>}
          </div>
        )}
      </div>
      <div style={{ padding: isMobile ? "14px 16px 16px" : "18px 28px 20px", borderLeft: isMobile ? "none" : "1px solid #EDEBE6" }}>
        <div style={{ ...T.title, marginBottom: 12 }}>Где застряло</div>
        {partial ? <div style={{ fontSize: 13, color: "#6B6355" }}>Показаны не все платежи</div> : !queue ? null : (<>
          <div style={{ display: "flex", alignItems: "flex-end", gap: isMobile ? 8 : 16 }}>
            {list.map((b, i) => (
              <div key={i} title={b.count ? `${b.label}: платежей ${b.count}, ${fmtMoney(b.sum)}` : `${b.label}: всё разнесено`}
                style={{ flex: "1 1 0", minWidth: 0, maxWidth: 56, textAlign: "center" }}>
                <div style={{ fontFamily: MONO, fontSize: 11, color: "#6B6355", marginBottom: 4 }}>{b.count || ""}</div>
                <div style={{ width: 24, maxWidth: "100%", margin: "0 auto", height: b.count ? Math.max(3, Math.round(b.sum / peak * 60)) : 1, background: !b.count ? "#EDEBE6" : b.old ? "#8B3A3A" : "#6B6355" }} />
                <div style={{ fontSize: 11, color: "#6B6355", marginTop: 6 }}>{b.label}</div>
              </div>
            ))}
          </div>
          <div style={{ display: "flex", alignItems: "center", flexWrap: "wrap", gap: "8px 14px", marginTop: 12, fontSize: 11, color: "#6B6355" }}>
            <span>высота: сумма, число сверху: платежи</span>
            {old.length > 0 && <>
              <span style={{ display: "inline-flex", alignItems: "center", gap: 5 }}><i style={{ width: 8, height: 8, background: "#8B3A3A" }} />старше трёх месяцев: {fmtMoney(old.reduce((a, b) => a + b.sum, 0))}</span>
              <Button size="sm" style={{ fontSize: 13 }} onClick={onShowOld}>Показать старые</Button>
            </>}
          </div>
        </>)}
      </div>
    </div>
  );
}
