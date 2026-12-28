import axios from "axios";
import { getToken, clearToken } from "./auth";

const api = axios.create({ baseURL: "/api" });

api.interceptors.request.use((config) => {
  const token = getToken();
  if (token) config.headers.Authorization = `Bearer ${token}`;
  return config;
});

api.interceptors.response.use(
  (r) => r,
  (err) => {
    if (err.response?.status === 401) {
      clearToken();
      window.location.href = "/login";
    }
    return Promise.reject(err);
  }
);

export const ordersApi = {
  // Папки конструктора → заказ (ТЗ Mac 11.09.2026)
  projectDirs: () => api.get("/orders/project-dirs").then((r) => r.data),
  setProjectDirs: (id: string, dirs: string[]) => api.put(`/orders/${id}/project-dirs`, { dirs }).then((r) => r.data),
  // Полнота выборки — страницами по 200 (потолок бэка), а не подобранным limit:
  // клиентский дефолт, равный потолку, лишь сдвигал тихое обрезание на 201-й
  // заказ (code_rules 25.08.2026). Признак «есть ещё» — полная страница.
  // Явный limit от вызывающего уважаем как есть: он просил ровно столько.
  list: async (params?: Record<string, string | boolean | number>) => {
    if (params && params.limit != null)
      return api.get("/orders", { params }).then((r) => r.data);
    const PAGE = 200;
    const out: any[] = [];
    const seen = new Set<string>();
    for (let offset = 0; offset <= 5000; offset += PAGE) {
      const page = await api
        .get("/orders", { params: { ...params, limit: PAGE, offset } })
        .then((r) => r.data);
      if (!Array.isArray(page)) return page;
      // Дедуп по id — и порядок, и страховка от бэкенда без offset (старая
      // сборка вернула бы ту же страницу, и цикл крутил бы дубли до потолка).
      const fresh = page.filter((o: any) => o?.id && !seen.has(o.id));
      fresh.forEach((o: any) => seen.add(o.id));
      out.push(...fresh);
      if (page.length < PAGE || fresh.length === 0) break;
    }
    return out;
  },
  get: (id: string) => api.get(`/orders/${id}`).then((r) => r.data),
  // scope: active (в работе) | completed (итог закрытых) | all
  planFactSummary: (scope: "active" | "completed" | "all" = "active", activity?: string) =>
    api.get("/orders/plan-fact-summary", { params: { scope, ...(activity ? { activity } : {}) } }).then((r) => r.data),
  // A8: накладные месяца и их раскладка по заказам в производстве
  overheadSummary: () => api.get("/orders/overhead-summary").then((r) => r.data),
  // Карточка «План / факт» PDF — тем же движком, что КП.
  card: (id: string) =>
    api.post(`/orders/${id}/card`, {}, { responseType: "blob" }).then((r) => r.data),
  // Лента «что происходило с заказом» — из журнала изменений (audit_log)
  timeline: (id: string) => api.get(`/orders/${id}/timeline`, { params: { limit: 200 } }).then((r) => r.data),
  // «Молчат»: просчёты без движения (правило фин-агента, 14/30/60 дней)
  silent: () => api.get("/orders/silent").then((r) => r.data),
  estimate: (id: string) => api.get(`/orders/${id}/estimate`).then((r) => r.data),
  // opts — подтверждение закрытия обязательств при завершении заказа (409 без него)
  updateStatus: (id: string, status: string, opts?: { close_obligations?: boolean; only_ids?: string[] }) =>
    api.patch(`/orders/${id}/status`, { status, ...(opts || {}) }).then((r) => r.data),
  // Архивация закрывает обязательства заказа (409 obligations_unpaid без подтверждения)
  archive: (id: string, opts?: { close_obligations?: boolean; only_ids?: string[] }) =>
    api.patch(`/orders/${id}/archive`, opts ?? {}).then((r) => r.data),
  unarchive: (id: string) => api.patch(`/orders/${id}/unarchive`).then((r) => r.data),
  // «Расчёты с клиентом закрыты»: долг не считается, цена/платежи/маржа не меняются
  settle: (id: string, note?: string) => api.post(`/orders/${id}/settle`, { note: note || null }).then((r) => r.data),
  unsettle: (id: string) => api.post(`/orders/${id}/unsettle`).then((r) => r.data),
  create: (data: { title: string; customer_id?: string | null; deadline?: string | null; priority?: string; brand?: string | null; activity?: string }) =>
    api.post("/orders", data).then((r) => r.data),
  update: (id: string, data: Record<string, any>) => api.patch(`/orders/${id}`, data).then((r) => r.data),
  updateBrand: (id: string, brand: string | null) => api.patch(`/orders/${id}/brand`, { brand }).then((r) => r.data),
  delete: (id: string) => api.delete(`/orders/${id}`).then((r) => r.data),
  // extra_id — платёж по допработе, а не по смете: без него «оплачено» у допа
  // всегда оставалось нулём, хотя деньги пришли (ТЗ финагента B2).
  addPayment: (id: string, data: { amount: number; paid_at: string; note?: string; bank_tx_id?: string; extra_id?: string | null }) =>
    api.post(`/orders/${id}/payments`, data).then((r) => r.data),
  deletePayment: (orderId: string, paymentId: string) =>
    api.delete(`/orders/${orderId}/payments/${paymentId}`).then((r) => r.data),
  reserve: (id: string, amount: number) => api.post(`/orders/${id}/reserve`, { amount }).then((r) => r.data),
  releaseReserve: (id: string) => api.post(`/orders/${id}/reserve/release`).then((r) => r.data),
  suggest: (counterparty: string, amount: number) =>
    api.get("/orders/suggest", { params: { counterparty, amount } }).then((r) => r.data),
  paymentsMap: () => api.get("/orders/payments-map").then((r) => r.data),
  obligations: (id: string) => api.get(`/orders/${id}/obligations`).then((r) => r.data),
  // Допработы — работы сверх утверждённой сметы (ТЗ extra_works 01.08.2026)
  extras: (id: string) => api.get(`/orders/${id}/extras`).then((r) => r.data),
  addExtra: (id: string, data: { title: string; price: number; cost: number; note?: string | null; created_at?: string }) =>
    api.post(`/orders/${id}/extras`, data).then((r) => r.data),
  updateExtra: (id: string, extraId: string, data: { title: string; price: number; cost: number; note?: string | null; created_at?: string }) =>
    api.put(`/orders/${id}/extras/${extraId}`, data).then((r) => r.data),
  deleteExtra: (id: string, extraId: string) =>
    api.delete(`/orders/${id}/extras/${extraId}`).then((r) => r.data),
};

export const customersApi = {
  // limit=500 (потолок сервера): иначе клиентов пришло бы максимум 100 и счётчик в Вики врал бы
  list: (search?: string) =>
    api.get("/customers", { params: { limit: 500, ...(search ? { search } : {}) } }).then((r) => r.data),
  get: (id: string) => api.get(`/customers/${id}`).then((r) => r.data),
  create: (data: Record<string, any>) => api.post("/customers", data).then((r) => r.data),
  update: (id: string, data: Record<string, any>) => api.put(`/customers/${id}`, data).then((r) => r.data),
  delete: (id: string) => api.delete(`/customers/${id}`).then((r) => r.data),
  lookupInn: (inn: string) => api.get("/customers/lookup-inn", { params: { inn } }).then((r) => r.data),
};

// Виды прибыли — справочник-ярлык (производство / транзит / проектные / …), 11.09.2026
export const activitiesApi = {
  list: () => api.get("/activities").then((r) => r.data),
  create: (data: Record<string, any>) => api.post("/activities", data).then((r) => r.data),
  update: (id: string, data: Record<string, any>) => api.patch(`/activities/${id}`, data).then((r) => r.data),
  delete: (id: string) => api.delete(`/activities/${id}`).then((r) => r.data),
};

export const brandsApi = {
  list: () => api.get("/brands").then((r) => r.data),
  create: (data: Record<string, any>) => api.post("/brands", data).then((r) => r.data),
  update: (id: string, data: Record<string, any>) => api.patch(`/brands/${id}`, data).then((r) => r.data),
  delete: (id: string) => api.delete(`/brands/${id}`).then((r) => r.data),
};

// suppliersApi убран (24.08.2026): во фронте поставщики — это masters с role="Поставщик"
// (wiki/registry.tsx), отдельная таблица suppliers из интерфейса не используется.
// Ручки /api/suppliers на бэке остаются — их зовут агенты.

export const businessUnitsApi = {
  list: () => api.get("/business-units").then((r) => r.data),
  create: (data: Record<string, any>) => api.post("/business-units", data).then((r) => r.data),
  update: (id: string, data: Record<string, any>) => api.patch(`/business-units/${id}`, data).then((r) => r.data),
  delete: (id: string) => api.delete(`/business-units/${id}`).then((r) => r.data),
  addAccount: (data: Record<string, any>) => api.post("/business-units/accounts", data).then((r) => r.data),
  updateAccount: (id: string, data: Record<string, any>) => api.patch(`/business-units/accounts/${id}`, data).then((r) => r.data),
  deleteAccount: (id: string) => api.delete(`/business-units/accounts/${id}`).then((r) => r.data),
};

export const financeApi = {
  // Единая карта «чем разнесена транзакция» (расходы, платежи, лицевой счёт, фин-агент,
  // обязательства, переводы себе, служебное) — ключи "bank:<id>" | "zen:<id>"
  allocMap: () => api.get("/finance/alloc-map").then((r) => r.data as { map: Record<string, any[]>; degraded: string[] }),
  balance: () => api.get("/finance/balance").then((r) => r.data),
  freeCash: () => api.get("/finance/free-cash").then((r) => r.data),
  balanceAtDate: (date: string) =>
    api.get("/finance/balance-at-date", { params: { date } }).then((r) => r.data),
  byBrand: (splitDesign = false) =>
    api.get("/finance/by-brand", { params: splitDesign ? { split_design: 1 } : {} }).then((r) => r.data),
  recurring: () => api.get("/finance/recurring").then((r) => r.data),
  personalSpending: () => api.get("/finance/personal-spending").then((r) => r.data),
  // Сколько ушло себе за границу — в рублях, по месяцам и строками.
  // Видно всем: деньги уходят с рублёвой карты, иначе у бухгалтера не сойдётся остаток.
  abroadSummary: (months = 12) =>
    api.get("/finance/abroad-summary", { params: { months } }).then((r) => r.data),
  transactions: (params?: Record<string, string>) =>
    api.get("/finance/transactions", { params }).then((r) => r.data),
  summary: () => api.get("/finance/summary").then((r) => r.data),
  debtors: () => api.get("/finance/debtors").then((r) => r.data),
  // «Уже потратили / Ещё предстоит / Мы должны» без пересечений (24.12.2026)
  moneySplit: () => api.get("/finance/money-split").then((r) => r.data),
  // include_unstarted — план незапущенных заказов (черновик/смета/проект/ждёт оплаты);
  // по умолчанию бэк его не отдаёт (ТЗ 03.09.2026, п.4).
  creditors: (status?: string, opts?: { include_unstarted?: boolean }) =>
    api.get("/finance/creditors", { params: { ...(status ? { status } : {}), ...(opts?.include_unstarted ? { include_unstarted: 1 } : {}) } }).then((r) => r.data),
  createCreditor: (data: { name: string; total: number; paid?: number; description?: string; order_id?: string; due_date?: string }) =>
    api.post("/finance/creditors", data).then((r) => r.data),
  updateCreditor: (id: string, data: { paid?: number; total?: number; description?: string; status?: string; due_date?: string }) =>
    api.patch(`/finance/creditors/${id}`, data).then((r) => r.data),
  // Оплату операцией считает сервер: экран называет операцию, а не сумму
  linkCreditorTx: (id: string, source: "bank" | "zen", tx_id: string, amount?: number, same_payment?: boolean) =>
    api.post(`/finance/creditors/${id}/link-tx`, { source, tx_id, amount, same_payment }).then((r) => r.data),
  unlinkCreditorTx: (id: string, source: "bank" | "zen", tx_id: string) =>
    api.post(`/finance/creditors/${id}/unlink-tx`, { source, tx_id }).then((r) => r.data),
  deleteCreditor: (id: string) =>
    api.delete(`/finance/creditors/${id}`).then((r) => r.data),
  // Закрыть обязательства заказов в терминале: завершённых / отменённых / архивных
  closeStale: (data: { kinds: string[]; order_ids?: string[]; only_ids?: string[] }) =>
    api.post("/finance/creditors/close-stale", data).then((r) => r.data),
  // «Закрыть выбранные» — вручную, всё или ничего. manual — списать прикидку,
  // recognized — работа принята, долг остаётся (лицевой счёт начислит целиком).
  closeCreditors: (ids: string[], reason: "manual" | "recognized" = "manual") =>
    api.post("/finance/creditors/close", { ids, reason }).then((r) => r.data),
  // Как закрытие изменит сальдо подрядчиков — ничего не пишет (ТЗ 03.09.2026)
  closePreview: (ids: string[], reason: string) =>
    api.post("/finance/creditors/close-preview", { ids, reason }).then((r) => r.data),
  suggestTx: (name: string, amount: number) =>
    api.get("/finance/transactions/suggest", { params: { name, amount } }).then((r) => r.data),
  suggestInTx: (name: string, amount: number) =>
    api.get("/finance/transactions/suggest", { params: { name, amount, direction: "in" } }).then((r) => r.data),
  suggestCreditors: (counterparty: string, amount: number) =>
    api.get("/finance/creditors/suggest", { params: { counterparty, amount } }).then((r) => r.data),
  fixedObligations: (month?: string) =>
    api.get("/finance/fixed-obligations", { params: month ? { month } : {} }).then((r) => r.data),
  createFixedObligation: (data: { name: string; amount: number; pay_day?: number; note?: string; master_id?: string | null }) =>
    api.post("/finance/fixed-obligations", data).then((r) => r.data),
  updateFixedObligation: (id: string, data: { name?: string; amount?: number; pay_day?: number; note?: string; active?: number; master_id?: string | null }) =>
    api.patch(`/finance/fixed-obligations/${id}`, data).then((r) => r.data),
  deleteFixedObligation: (id: string) =>
    api.delete(`/finance/fixed-obligations/${id}`).then((r) => r.data),
  receivables: () => api.get("/finance/receivables").then((r) => r.data),
  createReceivable: (data: { client: string; inn?: string; invoice_num?: string; invoice_date?: string; amount: number; paid?: number; note?: string }) =>
    api.post("/finance/receivables", data).then((r) => r.data),
  updateReceivable: (id: number, data: { paid?: number; note?: string; finance_tx_id?: string | null }) =>
    api.patch(`/finance/receivables/${id}`, data).then((r) => r.data),
};

export const accountableApi = {
  list: () => api.get("/accountable").then((r) => r.data),
  ops: (masterId: string) => api.get(`/accountable/${masterId}/ops`).then((r) => r.data),
  addOp: (masterId: string, data: { kind: "issue" | "return"; amount: number; date?: string; note?: string; via_cash_fund?: boolean }) =>
    api.post(`/accountable/${masterId}/ops`, data).then((r) => r.data),
  deleteOp: (opId: string) => api.delete(`/accountable/ops/${opId}`).then((r) => r.data),
  issueFromTx: (data: { tx_id: string; source: string; master_id: string; amount: number; date?: string }) =>
    api.post("/accountable/issue-from-tx", data).then((r) => r.data),
};

export const taxApi = {
  summary: () => api.get("/taxes/summary").then((r) => r.data),
  book: (year: number) => api.get("/taxes/book", { params: { year } }).then((r) => r.data),
  income: (year: number) => api.get("/taxes/income", { params: { year } }).then((r) => r.data),
  history: (year: number) => api.get("/taxes/history", { params: { year } }).then((r) => r.data),
};

export const catalogApi = {
  list: (search?: string) =>
    api.get("/catalog", { params: search ? { search } : {} }).then((r) => r.data),
  materials: (search?: string) =>
    api.get("/catalog/materials", { params: search ? { search } : {} }).then((r) => r.data),
  items: {
    list:   ()                      => api.get("/catalog/items").then((r) => r.data),
    get:    (id: string)            => api.get(`/catalog/items/${id}`).then((r) => r.data),
    create: (data: any)             => api.post("/catalog/items", data).then((r) => r.data),
    update: (id: string, data: any) => api.put(`/catalog/items/${id}`, data).then((r) => r.data),
    patch:  (id: string, data: any) => api.patch(`/catalog/items/${id}`, data).then((r) => r.data),
    delete: (id: string)            => api.delete(`/catalog/items/${id}`).then((r) => r.data),
    costHistory: (id: string)       => api.get(`/catalog/items/${id}/cost-history`).then((r) => r.data),
  },
  // Ведомость материалов из Blender → рецептура изделия. Контракт: docs/bom-contract.md.
  // mode=upsert ЗАМЕНЯЕТ строки рецептуры целиком, а не дополняет.
  importBom: (body: Record<string, any>) => api.post("/catalog/import-bom", body).then((r) => r.data),
  deleteByTitles: (titles: string[]) =>
    api.delete("/catalog/by-titles", { data: { titles } }).then((r) => r.data),
};

export const expensesApi = {
  list: (orderId: string) => api.get(`/orders/${orderId}/expenses`).then((r) => r.data),
  create: (orderId: string, data: {
    title: string; amount: number; category: string; supplier?: string | null;
    master_id?: string | null; expense_date?: string | null;
    finance_tx_id?: string | null; zenmoney_tx_id?: string | null; creditor_id?: string | null;
  }) => api.post(`/orders/${orderId}/expenses`, data).then((r) => r.data),
  update: (orderId: string, expenseId: string, data: Record<string, any>) =>
    api.put(`/orders/${orderId}/expenses/${expenseId}`, data).then((r) => r.data),
  delete: (orderId: string, expenseId: string, withGroup = false) =>
    api.delete(`/orders/${orderId}/expenses/${expenseId}`, { params: withGroup ? { with_group: true } : {} }).then((r) => r.data),
  // purpose у части — «мимо заказа»: stock (запас) | sample (образец) | overhead
  split: (orderId: string, expenseId: string, parts: { amount: number; category: string; title?: string | null; purpose?: string | null }[]) =>
    api.post(`/orders/${orderId}/expenses/${expenseId}/split`, { parts }).then((r) => r.data),
};

// Траты без заказа: запас / собственные образцы / общехозяйственное.
// В себестоимость клиентских заказов не входят; запас ложится в заказ только
// операцией writeOff — датой использования, а не покупки.
export const generalExpensesApi = {
  list: (params: Record<string, string> = {}) =>
    api.get("/general-expenses", { params }).then((r) => r.data),
  summary: (params: Record<string, string> = {}) =>
    api.get("/general-expenses/summary", { params }).then((r) => r.data),
  create: (data: Record<string, any>) => api.post("/general-expenses", data).then((r) => r.data),
  update: (id: string, data: Record<string, any>) =>
    api.patch(`/general-expenses/${id}`, data).then((r) => r.data),
  delete: (id: string) => api.delete(`/general-expenses/${id}`).then((r) => r.data),
  writeOff: (id: string, data: { order_id: string; amount?: number | null; expense_date?: string | null; category?: string | null; title?: string | null }) =>
    api.post(`/general-expenses/${id}/write-off`, data).then((r) => r.data),
  undoWriteOff: (expenseId: string) =>
    api.delete(`/general-expenses/write-offs/${expenseId}`).then((r) => r.data),
};

export const inboxApi = {
  // Привязать расходы заказа к строкам сметы: сервер сверяет, что факт и сальдо не сдвинулись.
  // Сначала dry_run — вернёт preview_key, без него запись не примет.
  linkObligations: (data: { order_id: string; links: { creditor_id: string; expense_ids: string[] }[]; dry_run?: boolean; preview_key?: string }) =>
    api.post("/expenses/link-obligations", data).then((r) => r.data),
  list: (params: Record<string, string | number>) =>
    api.get("/expenses/inbox", { params }).then((r) => r.data),
  fromTx: (data: {
    source: string; tx_id: string; title?: string | null; category: string;
    supplier?: string | null; master_id?: string | null; expense_date?: string | null;
    allocations: {
      order_id?: string | null; purpose?: string | null; amount: number;
      category?: string | null; master_id?: string | null; supplier?: string | null; creditor_id?: string | null;
    }[];
  }) => api.post("/expenses/from-tx", data).then((r) => r.data),
  deleteGroup: (groupId: string) => api.delete(`/expenses/groups/${groupId}`).then((r) => r.data),
  // Куда разнесены списания: {"bank:<id>"|"zen:<id>": [{order_id, order_title, amount, group_id}]}
  map: () => api.get("/expenses/map").then((r) => r.data),
  // Скрытие списания из инбокса (внутренний перевод между своими, возврат…)
  dismiss: (txId: string, source: string, reason?: string) =>
    api.post(`/expenses/inbox/${txId}/dismiss`, { source, reason }).then((r) => r.data),
  undismiss: (txId: string, source: string) =>
    api.delete(`/expenses/inbox/${txId}/dismiss`, { params: { source } }).then((r) => r.data),
};

export const materialsApi = {
  search: (q?: string) =>
    api.get("/materials/search", { params: q ? { q } : {} }).then((r) => r.data),
  prices: (code: string) =>
    api.get(`/materials/${encodeURIComponent(code)}/prices`).then((r) => r.data),
  supplierSync: (code: string) =>
    api.get("/materials/supplier-sync", { params: { code } }).then((r) => r.data),
};

export const fundsApi = {
  list:         ()                                   => api.get("/funds").then(r => r.data),
  create:       (data: { name: string; description?: string; color?: string }) =>
    api.post("/funds", data).then(r => r.data),
  transactions: (fundId: string)                     => api.get(`/funds/${fundId}/transactions`).then(r => r.data),
  deposit:      (fundId: string, data: { amount: number; note?: string; date?: string }) =>
    api.post(`/funds/${fundId}/deposit`, data).then(r => r.data),
  withdraw:     (fundId: string, data: { amount: number; note?: string; date?: string }) =>
    api.post(`/funds/${fundId}/withdraw`, data).then(r => r.data),
  deleteTx:     (txId: string)                       => api.delete(`/funds/transactions/${txId}`).then(r => r.data),
};


export const estimatesApi = {
  createSet:   (orderId: string, data?: any) => api.post("/estimates/sets", { order_id: orderId, ...data }).then(r => r.data),
  updateSet:   (setId: string, data: any)   => api.put(`/estimates/sets/${setId}`, data).then(r => r.data),
  deleteSet:   (setId: string)              => api.delete(`/estimates/sets/${setId}`).then(r => r.data),
  newVersion:  (setId: string)              => api.post(`/estimates/sets/${setId}/new-version`).then(r => r.data),
  priceCheck:  (setId: string)              => api.get(`/estimates/sets/${setId}/price-check`).then(r => r.data),
  addItem:     (setId: string, data?: any)  => api.post(`/estimates/sets/${setId}/items`, data ?? {}).then(r => r.data),
  updateItem:  (itemId: string, data: any)  => api.put(`/estimates/items/${itemId}`, data).then(r => r.data),
  deleteItem:  (itemId: string)             => api.delete(`/estimates/items/${itemId}`).then(r => r.data),
  addLine:     (itemId: string, data?: any) => api.post(`/estimates/items/${itemId}/lines`, data ?? {}).then(r => r.data),
  updateLine:  (lineId: string, data: any)  => api.put(`/estimates/lines/${lineId}`, data).then(r => r.data),
  deleteLine:  (lineId: string)             => api.delete(`/estimates/lines/${lineId}`).then(r => r.data),
  fromCatalog: (setId: string, catalogItemId: string) =>
    api.post("/estimates/items/from-catalog", { set_id: setId, catalog_item_id: catalogItemId }).then(r => r.data),
  invoice:     (setId: string)              =>
    api.post(`/estimates/sets/${setId}/invoice`, {}, { responseType: "blob" }).then(r => r.data),
  // КП — генератор фин-агента (kp.py), шаблон один на систему
  kp:          (setId: string)              =>
    api.post(`/estimates/sets/${setId}/kp`, {}, { responseType: "blob" }).then(r => r.data),
  syncToCatalog: (itemId: string)           => api.post(`/estimates/items/${itemId}/to-catalog`).then(r => r.data),
  createObligations: (setId: string)        => api.post(`/estimates/sets/${setId}/create-obligations`).then(r => r.data),
  deleteObligations: (setId: string)        => api.delete(`/estimates/sets/${setId}/obligations`).then(r => r.data),
  approveSet:  (setId: string, force = false) => api.post(`/estimates/sets/${setId}/approve`, { force }).then(r => r.data),
  // Честный откат утверждения: без confirm вернёт 409 со списком последствий.
  unapproveSet: (setId: string, confirm = false) => api.post(`/estimates/sets/${setId}/unapprove`, { confirm }).then(r => r.data),
  // Перенос сметы в другой заказ вместе с обязательствами. 409 target_has_approved —
  // у приёмника уже есть утверждённая смета, detail здесь ОБЪЕКТ, а не строка.
  moveSet: (setId: string, orderId: string, confirm = false) =>
    api.post(`/estimates/sets/${setId}/move`, { order_id: orderId, confirm }).then(r => r.data),
  reviewQueue: ()                           => api.get("/estimates/review-queue").then(r => r.data),
  costCheck:   (setId: string)              => api.get(`/estimates/sets/${setId}/cost-check`).then(r => r.data),
  // Готовность к заполнению: дубли смет, заглушки себестоимости, дыры в ставках
  readiness:   ()                           => api.get("/estimates/readiness").then(r => r.data),
  keepActual:  (setId: string)              => api.post(`/estimates/sets/${setId}/keep-actual`).then(r => r.data),
  // Основная смета — ручной выбор Юры; альтернативы остаются живыми черновиками
  setPrimary:  (setId: string)              => api.post(`/estimates/sets/${setId}/primary`).then(r => r.data),
  unsetPrimary:(setId: string)              => api.delete(`/estimates/sets/${setId}/primary`).then(r => r.data),
  costFill:    (setId: string, opts?: { expand_items?: boolean; refresh_materials?: boolean; only?: string[] }) =>
    api.post(`/estimates/sets/${setId}/cost-fill`, opts ?? {}).then(r => r.data),
};

// Справочники costing-движка: ставки работ, выученные цены, правила сопоставления.
export const workRatesApi = {
  list:   () => api.get("/work-rates").then(r => r.data),
  create: (data: { work_type_id?: string; work_type_name?: string; master_id?: string | null; scheme: string; rate: number; unit?: string | null; note?: string | null; variable?: boolean }) =>
    api.post("/work-rates", data).then(r => r.data),
  delete: (id: string) => api.delete(`/work-rates/${id}`).then(r => r.data),
  bootstrap: () => api.post("/work-rates/bootstrap").then(r => r.data),
  // Ступени по объёму партии: «от 10 шт — 325 ₽». Нет ступеней — работает базовая ставка.
  addTier: (rateId: string, data: { min_qty: number; rate: number; note?: string | null }) =>
    api.post(`/work-rates/${rateId}/tiers`, data).then(r => r.data),
  deleteTier: (tierId: string) => api.delete(`/work-rate-tiers/${tierId}`).then(r => r.data),
  // История цен на работы: цена разовая, справочник ставок её не описывает.
  // Переехало из ratesApi — тот был дублем этой же обёртки над /work-rates (24.08.2026).
  prices: () => api.get("/work-prices").then(r => r.data),
};

export const priceBookApi = {
  list:   (search?: string) => api.get("/price-book", { params: search ? { search } : {} }).then(r => r.data),
  create: (data: { title: string; price: number; unit?: string | null; match_type?: string; note?: string | null }) =>
    api.post("/price-book", data).then(r => r.data),
  delete: (id: number) => api.delete(`/price-book/${id}`).then(r => r.data),
};

export const costingRulesApi = {
  list:   (kind?: string) => api.get("/costing-rules", { params: kind ? { kind } : {} }).then(r => r.data),
  create: (data: { pattern: string; kind: string; target_id: string; match_type?: string }) =>
    api.post("/costing-rules", data).then(r => r.data),
  delete: (id: number) => api.delete(`/costing-rules/${id}`).then(r => r.data),
};

// Разноска входящих платежей банка на заказы (инбокс поступлений).
export const paymentsApi = {
  inbox: (params?: Record<string, string | number | boolean>) =>
    api.get("/payments/inbox", { params }).then((r) => r.data),
  fromTx: (data: { tx_id: string; allocations: { order_id: string; amount: number; note?: string | null; extra_id?: string | null }[] }) =>
    api.post("/payments/from-tx", data).then((r) => r.data),
  // Откат разноски поступления целиком — транзакция возвращается в инбокс.
  deleteGroup: (groupId: string) => api.delete(`/payments/group/${groupId}`).then((r) => r.data),
  dismiss: (txId: string, reason?: string) =>
    api.post(`/payments/inbox/${txId}/dismiss`, { reason: reason || null }).then((r) => r.data),
  undismiss: (txId: string) =>
    api.delete(`/payments/inbox/${txId}/dismiss`).then((r) => r.data),
};

// Лицевой счёт подрядчика: взаиморасчёты (начислено / выплачено / за него / зачёт)
// «Убрать из актуального» (ТЗ 03.09.2026, п.7): обязательство | счёт | заказ
export const snoozeApi = {
  list: () => api.get("/finance/snoozes").then((r) => r.data),
  set: (kind: "creditor" | "receivable" | "order", id: string, data: { until: string | null; reason: string }) =>
    api.put(`/finance/snoozes/${kind}/${id}`, data).then((r) => r.data),
  remove: (kind: string, id: string) => api.delete(`/finance/snoozes/${kind}/${id}`).then((r) => r.data),
};

// Машинное время агентов — направление «Проектные работы» (11.09.2026).
export const machineUsageApi = {
  list: (params?: { order_id?: string; month?: string; agent?: string; unassigned?: boolean; date_from?: string; date_to?: string; hidden?: boolean }) =>
    api.get("/machine-usage", { params }).then((r) => r.data),
  // Скрыть с экрана, не удаляя: ключ остаётся, повторный прогон мака дубль не пришлёт
  hide: (data: { ids?: string[]; unassigned?: boolean; hidden?: boolean }) =>
    api.post("/machine-usage/hide", data).then((r) => r.data),
  summary: (params?: { date_from?: string; date_to?: string; activity?: string; paid_only?: boolean }) =>
    api.get("/machine-usage/summary", { params }).then((r) => r.data),
  create: (data: Record<string, any>) => api.post("/machine-usage", data).then((r) => r.data),
  importEntries: (entries: Record<string, any>[], source = "manual") =>
    api.post("/machine-usage/import", { entries, source }).then((r) => r.data),
  patch: (id: string, data: Record<string, any>) => api.patch(`/machine-usage/${id}`, data).then((r) => r.data),
  remove: (id: string) => api.delete(`/machine-usage/${id}`).then((r) => r.data),
  models: () => api.get("/machine-usage/models").then((r) => r.data),
  putModel: (data: { model: string; price_in: number; price_out: number; price_cache_write: number; price_cache_read: number; note?: string }) =>
    api.put("/machine-usage/models", data).then((r) => r.data),
  deleteModel: (model: string) => api.delete(`/machine-usage/models/${encodeURIComponent(model)}`).then((r) => r.data),
};

export const ledgerApi = {
  master: (id: string, params?: { date_from?: string; date_to?: string }) =>
    api.get(`/ledger/masters/${id}`, { params }).then((r) => r.data),
  balances: (params?: { date_to?: string; nonzero?: boolean }) =>
    api.get("/ledger/balances", { params }).then((r) => r.data),
  createEntry: (data: Record<string, any>) => api.post("/ledger/entries", data).then((r) => r.data),
  deleteEntry: (entryId: string) => api.delete(`/ledger/entries/${entryId}`).then((r) => r.data),
  contractorPay: (data: Record<string, any>) => api.post("/ledger/contractor-pay", data).then((r) => r.data),
  // Зачёт. С order_id — расход по заказу (гасит обязательство и растит
  // себестоимость), без него — строка регистра, двигающая только сальдо.
  offset: (data: Record<string, any>) => api.post("/ledger/offset", data).then((r) => r.data),
  // Карточка «Расчёты с подрядчиком» PDF — тем же движком, что КП.
  card: (id: string, params?: { date_from?: string; date_to?: string }) =>
    api.post(`/ledger/masters/${id}/card`, {}, { params, responseType: "blob" }).then((r) => r.data),
};

// Срезы-карточки PDF: то, что финагент присылает в Telegram, кнопкой из веба.
export const reportsApi = {
  // Неделя для главной — блоки недельного отчёта фин-агента числами Фирмы.
  week: () => api.get("/reports/week").then((r) => r.data),
  // Поступило / потрачено / выведено себе по месяцам — деньги ДЕЛА правилами недельного
  // отчёта фин-агента (те же функции, что «Деньги за неделю»); bank_ok/cards_ok — признаки
  // недоступности выписки р/с и ZenMoney: при false показанные суммы занижены.
  moneyMonths: (months = 7) => api.get("/reports/money-months", { params: { months } }).then((r) => r.data),
  monthCard: (month?: string) =>
    api.post("/reports/month-card", {}, { params: month ? { month } : {}, responseType: "blob" })
       .then((r) => r.data),
};

export const mastersApi = {
  list: () => api.get("/masters").then((r) => r.data),
  wikiOnly: () => api.get("/masters/wiki-only").then((r) => r.data),
  get: (id: string) => api.get(`/masters/${id}`).then((r) => r.data),
  create: (data: { name: string; role?: string; specialization?: string; work_type_id?: string; contractor_id?: number }) =>
    api.post("/masters", data).then((r) => r.data),
  // Привязать запись вики к существующему подрядчику (вместо создания дубля)
  wikiLink: (data: { contractor_id: number; master_id: string }) =>
    api.post("/masters/wiki-link", data).then((r) => r.data),
  update: (id: string, data: Record<string, any>) => api.patch(`/masters/${id}`, data).then((r) => r.data),
  delete: (id: string) => api.delete(`/masters/${id}`).then((r) => r.data),
};

export const workTypesApi = {
  list: () => api.get("/work-types").then((r) => r.data),
  create: (name: string) => api.post("/work-types", { name }).then((r) => r.data),
  masters: (workTypeId: string) => api.get(`/work-types/${workTypeId}/masters`).then((r) => r.data),
  unlinkMaster: (workTypeId: string, masterId: string) =>
    api.delete(`/work-types/${workTypeId}/masters/${masterId}`).then((r) => r.data),
  linkMaster: (workTypeId: string, masterId: string) =>
    api.post(`/work-types/${workTypeId}/masters/${masterId}`).then((r) => r.data),
};

// Заграничный контур: операции по картам региона, категории трат, правила.
// Все ручки закрыты владельцем на сервере (privacy.require_owner).
// «Чужие деньги» — транзит третьим лицам через личные карты (23.09.2026)
export const thirdPartyApi = {
  list: () => api.get("/third-party").then((r) => r.data),
  mark: (body: { tx_id: string; person: string; direction?: string; amount?: number | null;
                 amount_rub?: number | null; note?: string | null }) =>
    api.post("/third-party", body).then((r) => r.data),
  unmark: (txId: string) => api.delete(`/third-party/${encodeURIComponent(txId)}`).then((r) => r.data),
};

export const regionsApi = {
  list: () => api.get("/regions").then((r) => r.data),
  transactions: (code: string, params?: Record<string, string | number>) =>
    api.get(`/regions/${code}/transactions`, { params }).then((r) => r.data),
  // currency — по какой валюте считать («unknown» = строки без разделённой валюты).
  // Не передан и валют несколько → сервер берёт самую крупную (currency_auto).
  // Окно — датами (приоритет) либо months; compare — предыдущее окно той же длины.
  spending: (code: string, params: { months?: number; date_from?: string; date_to?: string;
                                     compare?: boolean; currency?: string | null } = {}) =>
    api.get(`/regions/${code}/spending`, { params: {
      ...(params.months ? { months: params.months } : {}),
      ...(params.date_from ? { date_from: params.date_from } : {}),
      ...(params.date_to ? { date_to: params.date_to } : {}),
      ...(params.compare ? { compare: 1 } : {}),
      ...(params.currency ? { currency: params.currency } : {}),
    } }).then((r) => r.data),
  // Как деньги попадают в страну: выводы с рублёвых карт по маршрутам + приходы на карту.
  topups: (code: string, params: { date_from?: string; date_to?: string } = {}) =>
    api.get(`/regions/${code}/topups`, { params }).then((r) => r.data),
  // Сводка для панели со спидометрами — одним запросом.
  summary: (code: string) => api.get(`/regions/${code}/summary`).then((r) => r.data),
  categories: (code: string, months = 6) =>
    api.get(`/regions/${code}/categories`, { params: { months } }).then((r) => r.data),
  rules: (code: string) => api.get(`/regions/${code}/rules`).then((r) => r.data),
  addRule: (code: string, body: { payee?: string; pattern?: string; category: string; match_type?: string }) =>
    api.post(`/regions/${code}/rules`, body).then((r) => r.data),
  deleteRule: (code: string, id: number) =>
    api.delete(`/regions/${code}/rules/${id}`).then((r) => r.data),
  // Склейка ZenMoney: читать строку двумя операциями (трата + приход), а не обменом.
  unmerge: (code: string, tx_id: string, note?: string) =>
    api.post(`/regions/${code}/unmerge`, { tx_id, note }).then((r) => r.data),
  remerge: (code: string, tx_id: string) =>
    api.delete(`/regions/${code}/unmerge/${encodeURIComponent(tx_id)}`).then((r) => r.data),
};

// Курсы Нацбанка Грузии и сигнал обмена (личный заграничный контур).
export const fxApi = {
  series: (base = "USD", quote = "GEL", days = 90) =>
    api.get("/fx/series", { params: { base, quote, days } }).then((r) => r.data),
  signal: () => api.get("/fx/signal").then((r) => r.data),
  // Три пары в обе стороны + ряд за период — одним запросом.
  pairs: (days = 90) => api.get("/fx/pairs", { params: { days } }).then((r) => r.data),
  refresh: () => api.post("/fx/refresh").then((r) => r.data),
  setReserve: (usd_reserve: number) =>
    api.put("/fx/reserve", { usd_reserve }).then((r) => r.data),
};

export const zenmoneyApi = {
  // Без region — домашний контур: заграничные карты показываются только в своём
  // разделе (решение Юры 23.09.2026), иначе остаток виден в двух местах сразу.
  accounts: (region?: string) =>
    api.get("/zenmoney/accounts", { params: region ? { region } : {} }).then((r) => r.data),
  // Итоги ТОЛЬКО по валютам: одного числа у личных счетов больше нет —
  // сложить лари с рублями нельзя (валютный замок 22.09.2026).
  accountsSummary: (region?: string) =>
    api.get("/zenmoney/accounts-summary", { params: region ? { region } : {} }).then((r) => r.data),
  // Убрать счёт из списка и итогов / вернуть. Операции по нему остаются в ленте.
  setAccountHidden: (id: string, hidden: boolean) =>
    api.patch(`/zenmoney/account-meta/${encodeURIComponent(id)}`, { hidden }).then((r) => r.data),
  balanceAtDate: (date: string) =>
    api.get("/zenmoney/balance-at-date", { params: { date } }).then((r) => r.data),
  transactions: (params?: Record<string, string | number>) =>
    api.get("/zenmoney/transactions", { params }).then((r) => r.data),
  report: (month?: string, currency?: string) =>
    api.get("/zenmoney/report", { params: { ...(month ? { month } : {}), ...(currency ? { currency } : {}) } }).then((r) => r.data),
  cashflow: (months?: number, currency?: string) =>
    api.get("/zenmoney/cashflow", { params: { ...(months ? { months } : {}), ...(currency ? { currency } : {}) } }).then((r) => r.data),
  business: (months?: number) =>
    api.get("/zenmoney/business", { params: months ? { months } : {} }).then((r) => r.data),
  sync: () => api.post("/zenmoney/sync").then((r) => r.data),
  suggest: (name: string, amount: number) =>
    api.get("/zenmoney/suggest", { params: { name, amount } }).then((r) => r.data),
  // Ошибочные склейки ZenMoney, исправленные на чтении (zm_repair, 11.12.2026)
  mergeRepairs: () => api.get("/zenmoney/merge-repairs").then((r) => r.data),
  mergeKeep: (txId: string, note?: string) =>
    api.put(`/zenmoney/merge-repairs/${encodeURIComponent(txId)}/keep`, { note }).then((r) => r.data),
  mergeUnkeep: (txId: string) =>
    api.delete(`/zenmoney/merge-repairs/${encodeURIComponent(txId)}/keep`).then((r) => r.data),
};

export const payeeRulesApi = {
  list: (params?: { entity_type?: string; entity_id?: string }) =>
    api.get("/payee-rules", { params }).then((r) => r.data),
  create: (data: {
    pattern: string;
    match_type: string;
    display_name?: string;
    entity_type?: string;
    entity_id?: string;
    entity_name?: string;
    category?: string;
  }) => api.post("/payee-rules", data).then((r) => r.data),
  update: (id: number, data: Partial<{
    pattern: string;
    match_type: string;
    display_name: string;
    entity_type: string;
    entity_id: string;
    entity_name: string;
    category: string;
  }>) => api.patch(`/payee-rules/${id}`, data).then((r) => r.data),
  delete: (id: number) => api.delete(`/payee-rules/${id}`).then((r) => r.data),
};

export const adminApi = {
  system: () => api.get("/admin/system").then((r) => r.data),
  // A1: журнал правок через веб (кто, что и когда менял)
  audit: (params?: Record<string, string | number>) =>
    api.get("/admin/audit", { params }).then((r) => r.data),
  imports: () => api.get("/admin/imports").then((r) => r.data),
  deleteImport: (id: number) => api.delete(`/admin/imports/${id}`).then((r) => r.data),
  uploadSber: (file: File) => {
    const fd = new FormData();
    fd.append("file", file);
    return api.post("/admin/upload/sber", fd).then((r) => r.data);
  },
};

export const authApi = {
  me: () => api.get("/auth/me").then((r) => r.data),
  users: () => api.get("/auth/users").then((r) => r.data),
  addUser: (data: { email: string; name: string; password: string; role: string }) =>
    api.post("/auth/users", data).then((r) => r.data),
  deleteUser: (id: number) => api.delete(`/auth/users/${id}`).then((r) => r.data),
  // Пароли-bcrypt не читаются — «напомнить» нельзя, только выдать новый (админ)
  resetPassword: (id: number, new_password: string) =>
    api.post(`/auth/users/${id}/reset-password`, { new_password }).then((r) => r.data),
  changePassword: (data: { current_password: string; new_password: string }) =>
    api.post("/auth/change-password", data).then((r) => r.data),
};

// ─── Медиатека изделий (спека 07.08.2026) ────────────────────────────────────
// Файл отдаётся по токену в query: <img src> не умеет слать Authorization,
// а раздавать чертежи и рендеры заказов без токена нельзя.
export const MEDIA_KINDS = ["studio", "photo", "viz", "render", "draft", "ref"] as const;
export type MediaKind = (typeof MEDIA_KINDS)[number];

const MEDIA_KIND_LABELS: Record<string, string> = {
  studio: "Студия", photo: "Фото", viz: "Интерьер",
  render: "Рендер", draft: "Чертёж", ref: "Реф",
};
export function mediaKindLabel(kind: string) { return MEDIA_KIND_LABELS[kind] || kind; }

export interface MediaFile {
  id: string; kind: string; title: string | null; url: string; thumb_url: string;
  is_primary: number; ral: string | null; source: string | null; note: string | null;
  width: number | null; height: number | null; bytes: number | null;
  catalog_item_id: string | null; estimate_item_id: string | null; order_id: string | null;
  created_at: string;
}

export const mediaApi = {
  list: (params: Record<string, string | undefined>) =>
    api.get("/media", { params }).then((r) => r.data),
  upload: (data: {
    file: File; kind: string; catalog_item_id?: string; estimate_item_id?: string;
    title?: string | null; ral?: string | null; source?: string | null; note?: string | null;
    is_primary?: boolean;
  }) => {
    const fd = new FormData();
    fd.append("file", data.file);
    fd.append("kind", data.kind);
    for (const f of ["catalog_item_id", "estimate_item_id", "title", "ral", "source", "note"] as const) {
      const v = (data as any)[f];
      if (v) fd.append(f, v);
    }
    if (data.is_primary) fd.append("is_primary", "true");
    return api.post("/media", fd).then((r) => r.data);
  },
  patch: (id: string, data: Record<string, any>) => api.patch(`/media/${id}`, data).then((r) => r.data),
  remove: (id: string) => api.delete(`/media/${id}`).then((r) => r.data),
  // GET /api/media/pick обёртки нет намеренно: ручку зовёт генератор КП фин-агента
  // (/opt/fin-agent/tools/kp_doc.py), фронт картинку в документ не подставляет.
  fileUrl: (id: string) => `/api/media/${id}/file?token=${encodeURIComponent(getToken() || "")}`,
  thumbUrl: (id: string) => `/api/media/${id}/thumb?token=${encodeURIComponent(getToken() || "")}`,
};

// Комплекты конструктора (ТЗ YOS 06.10.2026): публикует только dossier.py YOS
// (POST /dossiers/publish), интерфейс читает и переопределяет указатель руками.
export const dossiersApi = {
  listForOrder: (orderId: string) => api.get(`/orders/${orderId}/dossiers`).then((r) => r.data),
  get: (id: string, all = false) => api.get(`/dossiers/${id}`, { params: { all: all ? 1 : 0 } }).then((r) => r.data),
  version: (vid: string) => api.get(`/dossiers/versions/${vid}`).then((r) => r.data),
  pin: (id: string, versionId: string) => api.post(`/dossiers/${id}/pin`, { version_id: versionId }).then((r) => r.data),
  unpin: (id: string) => api.post(`/dossiers/${id}/unpin`, {}).then((r) => r.data),
  withdraw: (vid: string, note: string) => api.post(`/dossiers/versions/${vid}/withdraw`, { note }).then((r) => r.data),
  requestCosting: (vid: string) => api.post(`/dossiers/versions/${vid}/request-costing`, {}).then((r) => r.data),
  toCatalog: (vid: string, mode: "upsert" | "create" = "upsert") =>
    api.post(`/dossiers/versions/${vid}/to-catalog`, { mode }).then((r) => r.data),
  // inline — превью pdf/png во вкладке; download=1 — сохранить под исходным именем
  fileUrl: (fid: string, download = false) =>
    `/api/dossiers/files/${fid}?token=${encodeURIComponent(getToken() || "")}${download ? "&download=1" : ""}`,
};

// УПД и акты (23.12.2026): реестр бумаг. Денег и заказов эти ручки не меняют.
export const closingDocsApi = {
  list: (params: Record<string, any>) => api.get("/closing-docs", { params }).then((r) => r.data),
  get: (id: string) => api.get(`/closing-docs/${id}`).then((r) => r.data),
  coverage: (params: Record<string, any> = {}) => api.get("/closing-docs/coverage", { params }).then((r) => r.data),
  issues: (params: Record<string, any> = {}) => api.get("/closing-docs/issues", { params }).then((r) => r.data),
  ack: (issue_key: string, signature: string, reason: string) =>
    api.post("/closing-docs/issues/ack", { issue_key, signature, reason }).then((r) => r.data),
  unack: (key: string) => api.delete(`/closing-docs/issues/ack/${encodeURIComponent(key)}`).then((r) => r.data),
  numberHint: (kind: string, year?: number) => api.get("/closing-docs/number-hint", { params: { kind, year } }).then((r) => r.data),
  parseXml: (file: File) => { const f = new FormData(); f.append("file", file); return api.post("/closing-docs/import/parse", f).then((r) => r.data); },
  importPreview: (source: string, docs: any[]) => api.post("/closing-docs/import/preview", { source, docs }).then((r) => r.data),
  importDocs: (source: string, docs: any[], preview_key: string) =>
    api.post("/closing-docs/import", { source, docs, preview_key }).then((r) => r.data),
  draft: (body: any) => api.post("/closing-docs/drafts", body).then((r) => r.data),
  patch: (id: string, body: any) => api.patch(`/closing-docs/${id}`, body).then((r) => r.data),
  // action: issue-preview | issue | void | restore | revision | links | links/<id>/remove | links/<id>/restore
  act: (id: string, action: string, body: any) => api.post(`/closing-docs/${id}/${action}`, body).then((r) => r.data),
  upload: (id: string, expected_version: number, role: string, file: File) => {
    const f = new FormData(); f.append("file", file); f.append("role", role); f.append("expected_version", String(expected_version));
    return api.post(`/closing-docs/${id}/files`, f).then((r) => r.data);
  },
  fileUrl: (fid: string) => `/api/closing-docs/files/${fid}?token=${encodeURIComponent(getToken() || "")}`,
  draftPdfUrl: (id: string) => `/api/closing-docs/${id}/draft.pdf?token=${encodeURIComponent(getToken() || "")}`,
};
