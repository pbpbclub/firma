# Аудит firma-mcp — 08.12.2026

Поручение YOS b1f73afaab3f (решение Юры 08.12.2026: хозяин MCP — ФИРМА).
Код: `/opt/ai-os/services/firma_mcp.py`; служба `firma-mcp` (127.0.0.1:8031 → API :8001).

## Как проверял

Стенд — `tools/mcp_audit/` (копия; рабочий каталог стенда `/tmp/mcpaudit`):
- `tok.py` — сервисный токен на сутки через `backend/scripts/service_token.py issue`
  (учтён в `service_tokens`, отзывается по jti); токен — в `/tmp/mcpaudit/token` (0600),
  в stdout не печатается. После прогона — `service_token.py revoke <jti>`;
- `run.py <cases.json>` — грузит модуль через `spec_from_file_location`, зовёт инструменты
  через `server.call_tool` (с валидацией pydantic, как у клиента). Все GET идут в живой API;
  все POST/PUT/PATCH/DELETE (кроме `close-preview`, он с откатом) перехватываются на
  `httpx` и не доходят до backend. Каждый запрос сверяется с `/openapi.json`: маршрут и
  метод существуют, query-параметры известны, ключи тела ⊆ схеме, обязательные — на месте,
  ожидаемый `write_once` HTTP-код совпадает с кодом маршрута;
- `summ.py out.txt` — сводка того, что не OK.

Итоговый прогон: 109 вызовов по 60 инструментам, расхождений с API — **0**.
Боевые данные не тронуты: ни одна запись до backend не дошла.

## Вердикты

«Работает» у чтения — живой вызов вернул данные. У записи — дошла до правильного
маршрута с валидным телом и верным кодом, перехвачена; бизнес-проверки MCP сработали там,
где должны.

### Чтение (34)

- search_orders, get_order, get_estimates, get_plan_fact, get_order_obligations,
  get_order_expenses, get_receivables — работает.
- get_account_balances, get_finance_source_freshness — работает.
- search_incoming_payments, search_outgoing_payments — работает (фильтры дата/сумма/поиск).
- get_finance_report — работает по всем 8 прежним отчётам и с `as_of` (balance_at_date,
  fixed_obligations → `month`, contractor_balances → `date_to`). **Расширен** (см. ниже).
- search_reference — работает по 6 справочникам. **Добавлен** `price_book`: «фанера» в
  `materials` пуста законно — её цена в price_book, а не в прайсах.
- get_order_context (timeline/extras/dossiers), get_dossier_version — работает.
- get_allocation_map (incoming/outgoing) — работает.
- check_estimate_costs (cost-check/price-check) — работает.
- preview_close_obligations — работает (POST close-preview с откатом в backend).
- preview_allocation_rollback — outgoing работает. Incoming: логика верна (ищет платежи
  заказа по `group_id` + `bank_tx_id`), но живьём не проверен: у платежей, разнесённых
  до `payments/from-tx`, `group_id` нет, и такие MCP откатить не может (см. «Крупное»).
- search_zenmoney_payouts — работает; поиск по имени идёт только по НЕразнесённым
  (инбокс), поэтому «Малафеев» пуст — это не поломка.
- finance_history, general_expenses — работает. Фильтр `purpose` без `owner_draw`
  сознательно: список общих расходов выводы не отдаёт, сводка — новый отчёт `owner_draws`.
- fund_balances, fund_transactions, accountable_balances (все / по мастеру) — работает.
- personal_accounts, personal_balance_at_date, personal_currency_cashflow — работает.
- finance_period_report (dds/pl), finance_period_transactions (фильтры + offset/limit),
  order_cost_detail, contractor_history — работает.
- **contractor_ledger — новый**: лицевой счёт подрядчика (`GET /ledger/masters/{id}`,
  период по желанию). Работает.

### Запись (26) — путь/тело/код сверены, запись перехвачена

- create_draft_estimate → POST estimates/sets/full 200 — сходится.
- record_order_expense → POST orders/{id}/expenses 201 — сходится.
- allocate_incoming_payment → POST payments/from-tx 201 — сходится; повтор по той же
  транзакции журнал отсекает («уже есть другая попытка разноски»).
- allocate_bank_transaction in/out → payments/from-tx | expenses/from-tx 201 — сходится.
- create_estimate_version → POST sets/{id}/new-version 200 — сходится.
- update_draft_estimate_item → PUT estimates/items/{id} 200 — сходится.
- fill_estimate_costs → POST sets/{id}/cost-fill 200 (`only` = выбранные строки) — сходится.
- add_catalog_item → POST estimates/items/from-catalog 200 — сходится.
- set_estimate_line → POST items/{id}/lines | PUT lines/{id} 200 — сходится.
- create_order_record → POST orders 200; update_order_details → PATCH orders/{id} 200;
  set_order_status → PATCH orders/{id}/status 200; add_order_extra → POST …/extras 200;
  set_order_reserve → POST …/reserve 200 — сходится.
- approve_estimate → POST sets/{id}/approve 200; create_estimate_obligations →
  POST sets/{id}/create-obligations 200 (на черновике отказ «нужна утверждённая») — сходится.
- issue_order_document (invoice/kp) — идёт через приватный мост `firma-document`
  (сокет), а не HTTP; аргументы до моста доходят, сам выпуск PDF не вызывался (выпуск
  документа — боевое действие). Отказ на черновике срабатывает.
- update_order_expense → PUT orders/{id}/expenses/{eid}; ручные расходы ищет в заказе,
  банковскую разноску править не даёт — проверка срабатывает.
- record_contractor_settlement: advance/third_party → POST ledger/contractor-pay 201,
  offset → POST ledger/offset 201 — сходится.
- close_obligations → POST finance/creditors/close; ключ предпросмотра сверяется
  (подделка → «Последствия изменились») — работает.
- rollback_bank_allocation → DELETE payments/group/{gid} | expenses/groups/{gid};
  ключ предпросмотра сверяется — работает.
- update_reference_contact → PATCH masters/{id} | customers/{id} | suppliers/{id} 200 —
  сходится; несуществующий id → 404 до записи.
- reconcile_zenmoney_payout → POST expenses/from-tx 201 | expenses/link-zen-expense;
  сумма сверяется с транзакцией — работает.
- record_general_expense → POST general-expenses 201; update_general_expense → PATCH
  general-expenses/{id} 200 с `expected_*` (конфликт правки 18d31fe → 409) — сходится.
- record_fund_movement → POST funds/{id}/deposit|withdraw 200;
  record_accountable_operation → POST accountable/{id}/ops 200 — сходится.

**Сломанных инструментов не найдено.** Все падения первого прогона — артефакты стенда
(прямой вызов функции мимо pydantic, ошибка в моём сравнении схемы, общий журнал между
прогонами), устранены в стенде.

## Что сделано в firma_mcp.py

1. `get_finance_report` — +7 отчётов, которые были в API и не были в MCP:
   `debtors` (finance/debtors), `plan_fact_summary` (orders/plan-fact-summary),
   `overhead` (orders/overhead-summary), `general_summary` (general-expenses/summary),
   `owner_draws` (general-expenses/owner-draws — изъятие, не расход), `by_brand`
   (finance/by-brand?split_design=1), `machine_time` (machine-usage/summary — у.е.).
2. `search_reference` — +`price_book` (цены вне прайсов, поиск на стороне API).
3. Новый `contractor_ledger(master_id, date_from?, date_to?)` — лицевой счёт подрядчика;
   в описании — что это реальный долг и с обязательствами смет его не складывают.
4. `order_cost_detail` — в описании оговорено: `design` — архив сессий старого фина,
   рубли там справочные, не себестоимость (правило «рублей за токены нет»).

Служба перезапущена, 60 инструментов, журнал без ошибок.

## Поручение ec236958c8bd («Релиз MCP: ДДС/P&L, транзакции, подрядчик, доставка»)

Упало 06.12 не по сути, а на истёкшей авторизации CLI. Работа по факту сделана
коммитами a8e8dc9 и 18d31fe (06.12): `GET /reports/period`, `/reports/period-transactions`
(пагинация + статус разноски), `/reports/contractor-history`, `/reports/order-cost-detail`
(доставка + проектные работы); в MCP — `finance_period_report`,
`finance_period_transactions`, `contractor_history`, `order_cost_detail`. Все четыре
проверены живьём. Доделано только описание `order_cost_detail` (п. 4 выше).
Дальше по этому поручению делать нечего.

## Не попало в MCP — крупное, по решению

Из 229 маршрутов API MCP использует 64. Остальное — по группам:

- **Откат старой разноски поступления без `group_id`** (DELETE orders/{id}/payments/{pid}) —
  ~0,5 ч. Это удаление платежа: нужно «да» Юры, что Баффету это можно.
- **Отклонить транзакцию из инбокса** (payments|expenses/inbox/{tx}/dismiss) — ~0,5 ч,
  та же оговорка.
- **Жизненный цикл заказа**: archive/unarchive, settle/unsettle, reserve/release,
  правка и удаление допработы, split расхода — ~1,5 ч. Архив и settle уже несут 409-окно
  `obligations_unpaid` — MCP его умеет (`needs_confirmation`).
- **Сметы**: unapprove, move, primary, keep-actual — ~1,5 ч; unapprove и move удаляют/переносят
  обязательства — только с предпросмотром, как у close_obligations.
- **Лицевой счёт руками**: ledger/entries POST/DELETE, snoozes — ~1 ч; правки, меняющие
  сальдо, по правилу — только по прямому решению Юры.
- **Личный заграничный контур** (regions/*, fx/*, third-party, zenmoney/accounts-summary,
  transactions, report) — ~1,5 ч на чтение. Под `require_owner` и про приватность:
  нужно решение Юры, видит ли это Баффет.
- **Не для MCP** (не добавлять): auth/admin/users/service-tokens, media, brands,
  activities, business-units, payee-rules, work-types, costing-rules, work-rates CRUD,
  machine-usage запись (пишет мак), dossiers запись (публикует YOS своим tool),
  карточки PDF, zenmoney/sync, fx/refresh.

## Замечания к коду (не чинил — не поломки)

- `write_once` пишет `actor='warren'` для всех клиентов, включая YOS: в журнале записей
  авторство неверно. Нужен признак клиента (заголовок или отдельный токен доступа) —
  ~0,5 ч, требует правки у обоих клиентов.
- Отказ записи с телом 4xx приходит текстом до 400 символов; 409 с объектом (кроме
  `obligations_unpaid`) режется в строку — для `target_has_approved`/`creditor_has_money`
  клиент не увидит структуру. Не критично.
