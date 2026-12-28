/**
 * «Ход заказа»: на каком этапе заказ и успеваем ли к сроку. Чёрное — пройдено,
 * оранжевое — идёт, пустой квадрат — впереди. Оранжевая линия — сколько ВРЕМЕНИ прошло
 * от запуска до срока, а не готовность изделия (такого поля в Фирме нет).
 *
 * Даты согласования и запуска — из журнала заказа (/timeline). Записи нет — этап без
 * даты и без линии: примерную дату не подставляем.
 */
import { useQuery } from "@tanstack/react-query";
import { ordersApi } from "../../api";
import { useIsMobile } from "../ui/responsive";
import { Pill } from "../ui/Pill";
import { fmtDate } from "../ui/format";

const DAY = 86_400_000;
const thisYear = (s?: string | null) => (s ? fmtDate(s, String(s).slice(0, 4) !== String(new Date().getFullYear())) : "");

/** Плашка срока словами. Далёкий срок не сигнал — плашки нет. */
export function dueText(deadline?: string | null): { tone: "overdue" | "soon"; text: string } | null {
  if (!deadline) return null;
  const today = new Date(); today.setHours(0, 0, 0, 0);
  const days = Math.round((new Date(deadline.slice(0, 10) + "T00:00:00").getTime() - today.getTime()) / DAY);
  if (days < 0) return { tone: "overdue", text: `просрочено, ${-days} дн.` };
  if (days === 0) return { tone: "soon", text: "сегодня" };
  return days <= 7 ? { tone: "soon", text: days === 1 ? "завтра" : `через ${days} дн.` } : null;
}

export function OrderStages({ order, estimates }: { order: any; estimates: any[] }) {
  const isMobile = useIsMobile();
  const { data } = useQuery({ queryKey: ["order-timeline", order.id], queryFn: () => ordersApi.timeline(order.id) });
  const events: any[] = data?.items ?? [];
  // Лента идёт от свежих к старым: первая подходящая запись — последняя по времени.
  const when = (test: (e: any) => boolean): string | null => events.find(test)?.created_at?.slice(0, 10) ?? null;
  const toStatus = (label: string) => when(e => e.entity_type === "order" && e.action === "status" && String(e.summary).includes(`→ ${label}`));

  const status = order.status;
  const approved = estimates.some(s => s.status === "approved");
  const pays = [...(order.payments ?? [])].sort((a, b) => String(a.paid_at).localeCompare(String(b.paid_at)));
  const working = status === "in_production", finished = status === "completed";
  const started = toStatus("В производстве");
  // Цены нет — долг ноль, но это не «оплачено целиком»: рассчитываться ещё не за что.
  const priced = (order.plan_fact?.revenue ?? order.price_plan ?? 0) > 0;
  const paidOff = !!order.settled_at || (priced && !(order.debt > 0));
  const due = finished ? null : dueText(order.deadline);

  const stages = [
    { label: approved ? "Смета согласована" : "Согласовать смету", done: approved, sub: approved ? thisYear(when(e => e.entity_type === "estimate" && e.action === "approve")) : "" },
    { label: pays.length ? "Первая оплата" : "Оплата", done: pays.length > 0, sub: pays.length ? thisYear(pays[0].paid_at) : "не поступала" },
    { label: "В производстве", done: finished, sub: (working || finished) && started ? `с ${thisYear(started)}` : "" },
    { label: finished ? "Завершён" : "Сдать", done: finished, sub: finished ? thisYear(toStatus("Завершён")) : order.deadline ? thisYear(order.deadline) : "срок не указан" },
    { label: "Расчёты с клиентом", done: finished && paidOff, sub: paidOff ? (order.settled_at ? "закрыты" : "оплачено целиком") : !priced ? "цены ещё нет" : pays.length ? "ждём доплату" : "ждём оплату" },
  ];
  const now = finished ? (stages[4].done ? -1 : 4) : working ? 2 : stages.findIndex(s => !s.done);

  // Доля времени: только когда известны обе даты.
  const from = started ? new Date(started).getTime() : NaN, to = order.deadline ? new Date(order.deadline.slice(0, 10)).getTime() : NaN;
  const share = working && to > from ? Math.max(0, Math.min(1, (Date.now() - from) / (to - from))) : 0;

  return (
    <div style={{ display: "grid", gridTemplateColumns: `repeat(${stages.length}, 1fr)`, padding: isMobile ? "16px 16px 14px" : "18px 28px 16px", borderBottom: "1px solid #EDEBE6" }}>
      {stages.map((s, i) => {
        const current = i === now, last = i === stages.length - 1;
        const passed = s.done && (stages[i + 1]?.done || i + 1 === now);
        const box = current ? "#E8592A" : s.done ? "#1A1A1A" : "#FFFFFF";
        const shown = !isMobile;
        return (
          <div key={i} style={{ minWidth: 0 }}>
            <div style={{ position: "relative", height: 10 }}>
              {!last && <div style={{ position: "absolute", top: 4, left: 10, right: 0, height: 2, background: passed ? "#1A1A1A" : "#EDEBE6" }} />}
              {current && i === 2 && share > 0 && <div title="Сколько времени прошло от запуска до срока"
                style={{ position: "absolute", top: 4, left: 10, width: `calc(${share * 100}% - ${share * 10}px)`, height: 2, background: "#E8592A" }} />}
              <div style={{ position: "absolute", left: 0, top: 0, width: 10, height: 10, boxSizing: "border-box", background: box,
                            border: `2px solid ${current ? "#E8592A" : s.done ? "#1A1A1A" : "#D0C8C0"}` }} />
            </div>
            {shown && (
              <div style={{ marginTop: 8, paddingRight: 8 }}>
                <div style={{ fontSize: 13, fontWeight: current ? 600 : 500, color: s.done || current ? "#1A1A1A" : "#6B6355" }}>{s.label}</div>
                <div style={{ fontSize: 11, color: "#6B6355", marginTop: 3, display: "flex", gap: 6, alignItems: "center", flexWrap: "wrap", minHeight: 19 }}>
                  {s.sub}
                  {i === 3 && due && <Pill tone={due.tone} style={{ fontSize: 11 }}>{due.text}</Pill>}
                </div>
              </div>
            )}
          </div>
        );
      })}
      {/* На телефоне пять подписей не помещаются: нынешний этап слева, следующий справа */}
      {isMobile && (
        <div style={{ gridColumn: "1 / -1", display: "flex", justifyContent: "space-between", gap: 12, marginTop: 10 }}>
          {(now < 0 ? [stages.length - 1] : [now, now + 1]).filter(i => stages[i]).map(i => (
            <div key={i} style={{ textAlign: i === now || now < 0 ? "left" : "right" }}>
              <div style={{ fontSize: 14, fontWeight: i === now ? 600 : 500, color: i === now ? "#1A1A1A" : "#6B6355" }}>{i === now || now < 0 ? "" : "Дальше: "}{i === now || now < 0 ? stages[i].label : stages[i].label.toLowerCase()}</div>
              <div style={{ fontSize: 11, color: "#6B6355", marginTop: 3, display: "flex", gap: 6, alignItems: "center", justifyContent: i === now ? "flex-start" : "flex-end" }}>
                {stages[i].sub}{i === 3 && due && <Pill tone={due.tone} style={{ fontSize: 11 }}>{due.text}</Pill>}
              </div>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
