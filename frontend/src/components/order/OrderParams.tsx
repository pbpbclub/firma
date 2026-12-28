// Параметры заказа (статус/бренд/приоритет/клиент/дедлайн) — поля правки по кнопке «Изменить».
// Карточка открывается ответом и деньгами, форма правки спрятана.
// Состояние формы живёт в OrderDetail (кнопка «Сохранить» в топ-баре).
import { useState } from "react";
import { useQueryClient, useQuery } from "@tanstack/react-query";
import { Phone, EnvelopeSimple } from "@phosphor-icons/react";
import { customersApi, activitiesApi } from "../../api";
import { CustomerLink } from "../ui/links";
import { contactHref } from "../ui/ContactLinks";
import { MONO } from "../ui/Num";
import { StatusPicker } from "./StatusPicker";
import { BRANDS } from "../domain";

export type OrderFormState = {
  title: string; status: string; brand: string; priority: string;
  activity: string;   // production | design — вид деятельности (11.09.2026)
  deadline: string; customer_id: string; price_plan: string; cost_plan: string;
  discount: string; discount_note: string;
};

const PRIORITY_LABELS: Record<string, string> = { low: "Низкий", normal: "Обычный", high: "Высокий", urgent: "Срочный" };

/** Строка под названием: статус пилюлей (меняется в один клик, без «Сохранить»),
 *  клиент, бренд, вид, приоритет. Сами поля правки — в OrderParams по кнопке «Изменить». */
export function OrderMeta({ order, form, customers, onStatusChanged }: {
  order: any; form: OrderFormState; customers: any[];
  // Мгновенная смена статуса (мимо формы): обновить form.status БЕЗ isDirty,
  // иначе NavigationGuard начнёт ругаться на «несохранённые» правки.
  onStatusChanged: (status: string) => void;
}) {
  const brandColor = BRANDS.find(b => b.value === form.brand)?.color || "#6B6355";
  const { data: activities = [] } = useQuery({ queryKey: ["activities"], queryFn: activitiesApi.list });
  const activity = (activities as any[]).find((a: any) => a.code === form.activity);
  const customerName = customers.find((c: any) => String(c.id) === form.customer_id)?.name || order?.customer_name;
  return (
    <span style={{ fontSize: 13, color: "#1A1A1A", display: "flex", alignItems: "center", gap: "6px 12px", flexWrap: "wrap" }}>
      <StatusPicker orderId={order.id} current={form.status} onChange={onStatusChanged} />
      {customerName && <CustomerLink id={form.customer_id || order?.customer_id}>{customerName}</CustomerLink>}
      {form.brand && <span style={{ color: brandColor, fontWeight: 600 }}>{form.brand}</span>}
      {activity && !activity.is_default && <span style={{ color: activity.color || "#6B6355" }}>{activity.name}</span>}
      {form.priority !== "normal" && <span style={{ color: "#6B6355" }}>{PRIORITY_LABELS[form.priority] ?? form.priority} приоритет</span>}
    </span>
  );
}

export function OrderParams({ order, form, field, customers }: {
  order: any;
  form: OrderFormState;
  field: (f: Partial<OrderFormState>) => void;
  customers: any[];
}) {
  const qc = useQueryClient();
  const [newCustomerName, setNewCustomerName] = useState("");
  const [creatingCustomer, setCreatingCustomer] = useState(false);

  const brandColor = BRANDS.find(b => b.value === form.brand)?.color || "#A89070";
  // Виды прибыли — справочник (activities), не список в коде: заводит Юра в вики
  const { data: activities = [] } = useQuery({ queryKey: ["activities"], queryFn: activitiesApi.list });
  const activityMeta = (activities as any[]).find((a: any) => a.code === form.activity);
  const activityColor = activityMeta?.color || "#1A1A1A";

  const createCustomer = async () => {
    if (!newCustomerName.trim()) return;
    setCreatingCustomer(true);
    try {
      const c = await customersApi.create({ name: newCustomerName.trim() });
      qc.invalidateQueries({ queryKey: ["customers"] });
      field({ customer_id: String(c.id) });
      setNewCustomerName("");
    } finally {
      setCreatingCustomer(false);
    }
  };

  return (
        <div style={{ paddingBottom: 20 }}>
          <div style={{ display: "flex", gap: 10, flexWrap: "wrap", marginBottom: 18 }}>
            {/* Статус меняется только пилюлей в строке выше: <select> в форме шёл через
                PATCH /orders/{id} без окна подтверждения закрытия обязательств. */}
            <div>
              <div style={{ fontSize: 11, color: "#A89070", letterSpacing: "0.06em", marginBottom: 4 }}>БРЕНД</div>
              <select value={form.brand} onChange={e => field({ brand: e.target.value })}
                style={{ border: `1px solid ${form.brand ? brandColor : "#EDEBE6"}`, padding: "6px 10px", fontSize: 13, fontWeight: 600, outline: "none", background: "#fff", color: form.brand ? brandColor : "#A89070", cursor: "pointer", fontFamily: "inherit" }}>
                <option value="">— без бренда —</option>
                {BRANDS.map(b => <option key={b.value} value={b.value}>{b.value}</option>)}
              </select>
            </div>
            <div>
              {/* Вид деятельности: проектные заказы (чертежи, модели) не смешиваются с
                  мебелью в сводках маржи — у них себестоимость = машинное время */}
              <div style={{ fontSize: 11, color: "#A89070", letterSpacing: "0.06em", marginBottom: 4 }}>ВИД ДЕЯТЕЛЬНОСТИ</div>
              <select value={form.activity} onChange={e => field({ activity: e.target.value })}
                style={{ border: `1px solid ${activityColor === "#1A1A1A" ? "#EDEBE6" : activityColor}`, padding: "6px 10px", fontSize: 13, outline: "none", background: "#fff", cursor: "pointer", fontFamily: "inherit", color: activityColor }}>
                {(activities as any[]).map((a: any) => <option key={a.code} value={a.code}>{a.name}</option>)}
              </select>
            </div>
            <div>
              <div style={{ fontSize: 11, color: "#A89070", letterSpacing: "0.06em", marginBottom: 4 }}>ПРИОРИТЕТ</div>
              <select value={form.priority} onChange={e => field({ priority: e.target.value })}
                style={{ border: "1px solid #EDEBE6", padding: "6px 10px", fontSize: 13, outline: "none", background: "#fff", cursor: "pointer", fontFamily: "inherit" }}>
                {Object.entries(PRIORITY_LABELS).map(([v, l]) => <option key={v} value={v}>{l}</option>)}
              </select>
            </div>
            <div>
              <div style={{ fontSize: 11, color: "#A89070", letterSpacing: "0.06em", marginBottom: 4 }}>ДЕДЛАЙН</div>
              <input type="date" value={form.deadline} onChange={e => field({ deadline: e.target.value })}
                style={{ border: "1px solid #EDEBE6", padding: "5px 10px", fontSize: 13, outline: "none", fontFamily: "inherit" }} />
            </div>
            <div>
              <div style={{ fontSize: 11, color: "#A89070", letterSpacing: "0.06em", marginBottom: 4 }}
                title="Договорённость в конце сделки: к оплате = цена сметы − скидка. Смету не перекраивает.">СКИДКА, ₽</div>
              <input type="number" min="0" value={form.discount} placeholder="0"
                onChange={e => field({ discount: e.target.value })}
                style={{ width: 110, border: "1px solid #EDEBE6", padding: "5px 10px", fontSize: 13, outline: "none", fontFamily: MONO, textAlign: "right" }} />
            </div>
            {(parseFloat(form.discount) > 0 || form.discount_note) && (
              <div style={{ flex: 1, minWidth: 220 }}>
                <div style={{ fontSize: 11, color: "#A89070", letterSpacing: "0.06em", marginBottom: 4 }}>ПРИЧИНА СКИДКИ</div>
                <input value={form.discount_note} placeholder="почему и с кем договорились"
                  onChange={e => field({ discount_note: e.target.value })}
                  style={{ width: "100%", border: "1px solid #EDEBE6", padding: "5px 10px", fontSize: 13, outline: "none", fontFamily: "inherit" }} />
              </div>
            )}
          </div>

          <div style={{ maxWidth: 420 }}>
            <div style={{ fontSize: 11, color: "#A89070", letterSpacing: "0.06em", marginBottom: 4 }}>КЛИЕНТ</div>
            <select
              value={form.customer_id === "__new__" ? "__new__" : form.customer_id}
              onChange={e => { field({ customer_id: e.target.value }); setNewCustomerName(""); }}
              style={{ width: "100%", border: "1px solid #EDEBE6", padding: "7px 10px", fontSize: 13, outline: "none", background: "#fff", fontFamily: "inherit" }}>
              <option value="">— не выбран —</option>
              {(customers as any[]).map((c: any) => <option key={c.id} value={c.id}>{c.name}</option>)}
              <option value="__new__">+ Создать нового клиента</option>
            </select>
            {form.customer_id === "__new__" && (
              <div style={{ display: "flex", gap: 6, marginTop: 6 }}>
                <input autoFocus placeholder="Имя клиента" value={newCustomerName}
                  onChange={e => setNewCustomerName(e.target.value)}
                  onKeyDown={e => {
                    if (e.key === "Escape") { field({ customer_id: "" }); setNewCustomerName(""); }
                    if (e.key === "Enter") createCustomer();
                  }}
                  style={{ flex: 1, border: "1px solid #E8592A", padding: "6px 10px", fontSize: 13, outline: "none", fontFamily: "inherit" }} />
                <button type="button" disabled={creatingCustomer || !newCustomerName.trim()} onClick={createCustomer}
                  style={{ padding: "6px 14px", border: "none", background: "#E8592A", color: "#fff", fontSize: 13, cursor: "pointer", fontWeight: 600, opacity: creatingCustomer || !newCustomerName.trim() ? 0.5 : 1, fontFamily: "inherit" }}>
                  {creatingCustomer ? "..." : "Создать"}
                </button>
              </div>
            )}
            {/* Контакты клиента приходят с карточкой заказа — раньше не показывались вовсе */}
            {(order?.customer_phone || order?.customer_email) && form.customer_id === String(order?.customer_id ?? "") && (
              <div style={{ display: "flex", gap: 16, marginTop: 8, fontSize: 11, color: "#6B6355", flexWrap: "wrap" }}>
                {order.customer_phone && (
                  <a href={contactHref("phone", order.customer_phone)}
                    style={{ display: "inline-flex", alignItems: "center", gap: 5, color: "inherit", textDecoration: "none" }}>
                    <Phone size={11} style={{ color: "#A89070" }} />
                    <span style={{ fontFamily: MONO }}>{order.customer_phone}</span>
                  </a>
                )}
                {order.customer_email && (
                  <a href={contactHref("email", order.customer_email)}
                    style={{ display: "inline-flex", alignItems: "center", gap: 5, color: "inherit", textDecoration: "none" }}>
                    <EnvelopeSimple size={11} style={{ color: "#A89070" }} />
                    <span style={{ fontFamily: MONO }}>{order.customer_email}</span>
                  </a>
                )}
              </div>
            )}
          </div>
        </div>
  );
}
