"""Раздельная сводка: «Уже потратили» · «Ещё предстоит потратить» · «Мы должны».

Согласовано Юрой 24.12.2026 (поручение Баффета). Только чтение: ни строк учёта, ни правил
лицевого счёта (ledger._build_entries) не меняет — раскладывает готовые числа на три части.

Зачем отдельный расчёт: лицевой счёт начисляет ОТКРЫТУЮ строку сметы полной суммой, поэтому
его сальдо = принятые неоплаченные работы + непокрытый план. Здесь эти части разведены:

    долг мастеру = сальдо − непокрытый план его открытых строк − уже оплаченное мимо его счёта

Любой рубль живёт ровно в одной части:
  * spent    — деньги ушли (живые заказы). Аванс считается в заказе, работу которого он закрыл
               (settled_by=advance); сам перевод аванса второй раз не прибавляется.
  * to_spend — остаток строк смет и допработ заказов в производстве за вычетом расходов,
               а у мастера с нашим авансом — ещё и за вычетом аванса (advance_offset).
  * we_owe   — принятое и неоплаченное. План сюда не попадает.
Поэтому прогноз «свободно + нам должны − to_spend − we_owe» ничего не вычитает дважды.
"""
from datetime import date
from typing import Optional

from obligations import (_EPS, coverage, creditor_masters, effective_debt,
                         ledger_accruals, recognized)

CORE = ("contractor", "supplier")        # как в ledger.balances: партнёры и накладные — отдельно

RULES = {
    "spent": "Деньги, фактически ушедшие по заказам в производстве. Аванс учтён один раз — в заказе, "
             "работу которого он закрыл. Зачёты и принятые неоплаченные работы сюда не входят.",
    "to_spend": "Остаток плана смет и допработ заказов в производстве: план − связанные расходы − "
                "наш аванс у исполнителя. Это план, а не долг.",
    "we_owe": "Принятые, но не оплаченные работы и поставки: сальдо лицевых счетов без непокрытого "
              "плана смет, с учётом зачётов и авансов.",
    "forecast": "Свободные деньги + нам должны − (to_spend.total − reserved) − we_owe.total. "
                "spent не вычитать: этих денег на счетах уже нет.",
}


def _r(x) -> float:
    return round(x or 0, 2)


def _active(o) -> bool:
    return bool(o) and o["status"] == "in_production" and not (o["archived"] or 0)


def build(conn, order_id: Optional[str] = None, detail: bool = False) -> dict:
    from routers.finance import _active_snoozes
    from routers.ledger import KIND_LABELS, _entries_bulk, _role_kind, _totals
    from routers.orders import _active_set, _transit_facts

    today = date.today().isoformat()
    orders = {r["id"]: dict(r) for r in conn.execute(
        "SELECT id, number, title, status, archived, cost_plan, reserved_amount, reserve_released_at FROM orders")}
    masters = [dict(r) for r in conn.execute("SELECT id, name, role FROM masters")]
    mname = {m["id"]: m["name"] for m in masters}
    creds = [dict(r) for r in conn.execute("SELECT * FROM creditors WHERE status != 'cancelled'")]
    exps = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM expenses")}
    ids = [c["id"] for c in creds]
    cov, accrued = coverage(conn), ledger_accruals(conn, ids)
    bound: dict = {}
    for i in range(0, len(ids), 500):
        bound.update(creditor_masters(conn, ids[i:i + 500]))
    snoozed = set(_active_snoozes(conn, "creditor"))
    entries = _entries_bulk(conn, masters)
    active = {oid: o for oid, o in orders.items() if _active(o)}
    transit = {oid for oid in active if (_active_set(conn, oid) or {"payment_type": None})["payment_type"] == "transit"}
    tfacts = _transit_facts(conn) if transit else {}

    def ref(oid) -> dict:
        o = orders.get(oid) or {}
        return {"order_id": oid, "order_number": o.get("number"), "order_title": o.get("title")}

    used: dict = {}                       # expense_id -> сколько разобрано плановыми строками
    for c in cov.values():
        for s in c["sources"]:
            if s.get("expense_id") and s["source"] == "expense":
                used[s["expense_id"]] = _r(used.get(s["expense_id"], 0) + s["amount"])

    # ── Уже потратили: заказы в производстве ─────────────────────────────────
    spent: list = []

    def spend(oid, amount, how, title, **kw):
        if (amount or 0) > _EPS:
            spent.append({**ref(oid), "amount": _r(amount), "how": how, "title": title, **kw})

    prepaid: dict = {}                    # (мастер, заказ) → закрыто авансом/третьим лицом
    for e in exps.values():
        oid = e["order_id"]
        if oid not in active or oid in transit:
            continue
        how = e["settled_by"] or "cash"
        if how in ("none", "offset"):     # деньги не уходили: долг и зачёт
            continue
        if how != "cash" and e["master_id"]:
            k = (e["master_id"], oid)
            prepaid[k] = _r(prepaid.get(k, 0) + e["amount"])
        spend(oid, e["amount"], how, e["title"], source="expense", id=e["id"], date=e["expense_date"],
              payee=mname.get(e["master_id"]) or e["supplier"], creditor_id=e["creditor_id"],
              extra_id=e["extra_id"])
    # Оплата, отмеченная на самом обязательстве: остаток плана уменьшается на max(paid, расходы), поэтому и
    # здесь к посчитанным выше расходам добавляется только превышение paid над ними. none/offset денег не
    # двигали и оплату не описывают. Расход — кошелёк: одну и ту же сумму двум обязательствам не засчитывает.
    paid_rows = [c for c in conn.execute(
        "SELECT * FROM creditors WHERE COALESCE(paid, 0) > 0 AND order_id IS NOT NULL ORDER BY id")
        if c["order_id"] in active and c["order_id"] not in transit]
    wallet: dict = {}                     # заказ → [расход, свободный остаток]
    for e in exps.values():
        if e["order_id"] in active and (e["settled_by"] or "cash") not in ("none", "offset"):
            wallet.setdefault(e["order_id"], []).append([e, e["amount"] or 0])
    over = {c["id"]: c["paid"] for c in paid_rows}
    for same in (lambda e, c: e["creditor_id"] == c["id"],      # явная связь сильнее общей операции
                 lambda e, c: any(e[k] and e[k] == c[k] for k in ("finance_tx_id", "zenmoney_tx_id"))):
        for c in paid_rows:
            for w in wallet.get(c["order_id"], []):
                if same(w[0], c):
                    part = min(w[1], over[c["id"]])
                    w[1], over[c["id"]] = _r(w[1] - part), _r(over[c["id"]] - part)
    for c in paid_rows:
        spend(c["order_id"], over[c["id"]], "cash", c["description"] or c["name"], source="creditor_paid",
              id=c["id"], date=(c["updated_at"] or "")[:10], payee=c["name"], creditor_id=c["id"], extra_id=None)
    # Выплаты проводкой лицевого счёта (лента уже дедуплицирована против расходов). Если работу
    # этого же заказа закрыли «авансом», деньги уже посчитаны строкой расхода — берём излишек.
    for mid, es in entries.items():
        for x in es:
            oid = x.get("order_id")
            if x["source"] != "ledger" or x["kind"] not in ("payment", "third_party") \
                    or oid not in active or oid in transit:
                continue
            dup = min(prepaid.get((mid, oid), 0), x["amount"])
            prepaid[(mid, oid)] = _r(prepaid.get((mid, oid), 0) - dup)
            spend(oid, x["amount"] - dup, "cash", x["title"], source="ledger", id=x["ref_id"], date=x["date"],
                  payee=mname[mid], creditor_id=x.get("creditor_id"), extra_id=None)
    for oid in transit:
        t = tfacts.get(oid) or {}
        spend(oid, (t.get("fact") or 0) + (t.get("fact_extra") or 0), "cash", "Выплаты по транзиту",
              source="transit", id=oid, date=None, payee=t.get("contractor"), creditor_id=None, extra_id=None)

    # ── Ещё предстоит: открытые строки + допработы заказов в производстве ─────
    rest: list = []
    unaccepted: dict = {}                 # мастер → заказ → сколько его сальдо НЕ долг
    snoozed_rest: dict = {}               # заказ → отложенные строки: вне to_spend, но не молча
    stale: list = []                      # открытые строки завершённых/отменённых/архивных
    outside: list = []                    # долги, которых нет ни в одном лицевом счёте
    in_ledger_paid = {(mid, x["ref_id"]): x["amount"] for mid, es in entries.items()
                      for x in es if x["source"] == "creditor_paid"}
    for c in creds:
        cid, oid, cv = c["id"], c["order_id"], cov.get(c["id"], {})
        ms, live = bound.get(cid, []), c["status"] in ("open", "partial")
        fixed = (c["kind"] or "") == "fixed"
        # Принятая неоплаченная работа по строке, не привязанной к мастеру: в сальдо её нет.
        if not ms and cid not in accrued:
            # Оплата на самой строке (paid) закрывает и принятую по ней работу — та же max(), что в recognized.
            moved = {"exact": 0.0, "name": 0.0}
            for s in cv.get("sources", []):
                if s["source"] == "expense" and s["settled_by"] != "none":
                    moved["name" if s["level"] == "contractor" else "exact"] += s["amount"]
            unpaid = _r(recognized(c, cv, with_ledger=False) - max(c["paid"] or 0, moved["exact"]) - moved["name"])
            for s in cv.get("sources", []):
                if s["source"] == "expense" and s["settled_by"] == "none" and unpaid > _EPS:
                    e, amount = exps[s["expense_id"]], _r(min(s["amount"], unpaid))
                    unpaid = _r(unpaid - amount)
                    outside.append({**ref(oid), "master_id": e["master_id"], "amount": amount, "title": e["title"],
                                    "name": mname.get(e["master_id"]) or e["supplier"] or c["name"],
                                    "source": "expense", "id": e["id"]})
        if not live:
            continue
        if fixed or not oid or oid not in orders:
            if not fixed and not ms and cid not in accrued and (c["total"] or 0) - (c["paid"] or 0) > _EPS:
                outside.append({**ref(oid), "master_id": None, "name": c["name"], "amount": _r(c["total"] - (c["paid"] or 0)),
                                "title": c["description"] or c["name"], "source": "creditor", "id": cid})
            continue
        if cid in accrued:                # сверено проводкой: это уже долг, а не план
            continue
        left = effective_debt(c, cv)
        own_none = sum(s["amount"] for s in cv.get("sources", []) if s["source"] == "expense" and s["settled_by"] == "none")
        gone = max(0.0, recognized(c, cv) - own_none)
        for mid in ms:
            # Оплачено, но в счёт этого мастера не попало (расход без мастера или на другого).
            seen = cv.get("covered_ledger", 0) + in_ledger_paid.get((mid, cid), 0) + sum(
                s["amount"] for s in cv.get("sources", []) if s["source"] == "expense"
                and s["settled_by"] != "none" and exps[s["expense_id"]]["master_id"] == mid)
            by = unaccepted.setdefault(mid, {})
            by[oid] = _r(by.get(oid, 0) + left + max(0.0, gone - seen))
        row = {**ref(oid), "source": "creditor", "id": cid, "title": c["description"] or c["name"], "payee": c["name"],
               "master_id": ms[0] if ms else None, "plan": _r(c["total"]), "covered": recognized(c, cv),
               "rest": left, "advance_offset": 0.0, "to_spend": left, "due_date": c["due_date"],
               "ambiguous": cv.get("ambiguous", False)}
        if left <= _EPS:
            continue
        if cid in snoozed:                # «убрано из актуального» — в сумму не берём, но называем
            if oid in active and oid not in transit:
                snoozed_rest.setdefault(oid, []).append(left)
            continue
        if oid in active and oid not in transit:
            rest.append(row)
        elif orders[oid]["status"] in ("completed", "cancelled") or orders[oid]["archived"]:
            stale.append(row)
    # Принятая неоплаченная работа без мастера, не разобранная строками плана (в т.ч. по допработе):
    # лицевого счёта у неё нет. Транзит в работе пропускаем — его факт уже включает все расходы.
    for e in exps.values():
        if e["settled_by"] != "none" or e["master_id"] or e["order_id"] not in orders or e["order_id"] in transit:
            continue
        left = _r((e["amount"] or 0) - used.get(e["id"], 0))
        if left > _EPS:
            outside.append({**ref(e["order_id"]), "master_id": None, "name": e["supplier"] or e["title"], "amount": left,
                            "title": e["title"], "source": "expense", "id": e["id"]})
    by_extra: dict = {}
    for e in exps.values():
        if e["extra_id"]:
            by_extra[e["extra_id"]] = _r(by_extra.get(e["extra_id"], 0) + e["amount"])
    for x in conn.execute("SELECT id, order_id, title, cost FROM order_extras"):
        left = _r((x["cost"] or 0) - by_extra.get(x["id"], 0))
        if x["order_id"] in active and left > _EPS:
            rest.append({**ref(x["order_id"]), "source": "extra", "id": x["id"], "title": x["title"], "payee": None,
                         "master_id": None, "plan": _r(x["cost"]), "covered": by_extra.get(x["id"], 0.0), "rest": left,
                         "advance_offset": 0.0, "to_spend": left, "due_date": None, "ambiguous": False})
    for oid in transit:                   # у транзита обязательств нет намеренно — план одной суммой
        plan, fact = _r(orders[oid]["cost_plan"]), _r((tfacts.get(oid) or {}).get("fact"))
        if plan - fact > _EPS:
            rest.append({**ref(oid), "source": "transit", "id": oid, "title": "Выплата по транзиту", "payee": None,
                         "master_id": None, "plan": plan, "covered": fact, "rest": _r(plan - fact), "advance_offset": 0.0,
                         "to_spend": _r(plan - fact), "due_date": None, "ambiguous": False})
    rest.sort(key=lambda r: (r["order_number"] or "", r["due_date"] or "9999", r["title"] or "", r["id"]))

    # ── Мы должны: сальдо лицевых счетов без непокрытого плана ────────────────
    future = {c["id"] for c in creds if (c["kind"] or "") == "fixed" and c["status"] in ("open", "partial")
              and (c["due_date"] or f"{c['period'] or '0000'}-01") > today}
    owe, advances, unallocated = [], [], []
    for m in masters:
        mid = m["id"]
        es = [x for x in entries.get(mid, []) if not (x["source"] == "creditor" and x["ref_id"] in future)]
        add = [o for o in outside if o["master_id"] == mid]
        balance, plan_part = _r(sum(x["effect"] for x in es)), unaccepted.get(mid, {})
        debt = _r(balance - sum(plan_part.values()) + sum(o["amount"] for o in add))
        if debt < -_EPS:
            if _totals(es)["state"] == "advance" or any(
                    x["kind"] == "advance" or (x["kind"] == "accepted" and x.get("settled_by") == "advance") for x in es):
                free = -debt              # аванс гасит план ЭТОГО мастера: эти деньги уже отданы
                for r in rest:
                    if r["master_id"] == mid and free > _EPS:
                        r["advance_offset"] = _r(min(free, r["rest"]))
                        r["to_spend"], free = _r(r["rest"] - r["advance_offset"]), _r(free - r["advance_offset"])
                if free > _EPS:
                    advances.append({"master_id": mid, "name": m["name"], "amount": _r(free)})
            else:
                unallocated.append({"master_id": mid, "name": m["name"], "amount": -debt})
        if debt <= _EPS:
            continue
        by: dict = {}
        for x in es:
            by[x.get("order_id")] = by.get(x.get("order_id"), 0) + x["effect"]
        for oid, v in plan_part.items():
            by[oid] = by.get(oid, 0) - v
        for o in add:
            by[o["order_id"]] = by.get(o["order_id"], 0) + o["amount"]
        row = {"master_id": mid, "name": m["name"], "kind": _role_kind(m["role"]), "debt": debt,
               "ledger_balance": balance, "plan_excluded": _r(sum(plan_part.values())),
               # Сальдо по заказам: минус — выплата, пришедшая без указания заказа или с переплатой.
               "by_order": sorted(({**ref(o), "amount": _r(v)} for o, v in by.items() if abs(v) > _EPS),
                                  key=lambda z: -z["amount"]),
               "accepted_unpaid": [{**ref(x["order_id"]), "expense_id": x["ref_id"], "title": x["title"],
                                    "amount": x["amount"], "date": x["date"]}
                                   for x in es if x["kind"] == "accepted" and x.get("settled_by") == "none"]}
        if detail or order_id:
            row["entries"] = [{**ref(x.get("order_id")), "id": x["ref_id"], "source": x["source"], "kind": x["kind"],
                               "label": KIND_LABELS[x["kind"]], "title": x["title"], "date": x["date"], "effect": x["effect"],
                               "open_plan": bool(x.get("plan"))} for x in es if x["effect"]]
        owe.append(row)
    for o in outside:
        if o["master_id"] is None:
            owe.append({"master_id": None, "name": o["name"], "kind": "contractor", "debt": o["amount"], "ledger_balance": 0.0,
                        "plan_excluded": 0.0, "by_order": [{**ref(o["order_id"]), "amount": o["amount"]}],
                        "accepted_unpaid": [{**ref(o["order_id"]), f"{o['source']}_id": o["id"], "title": o["title"],
                                             "amount": o["amount"], "date": None}]})
    owe.sort(key=lambda r: -r["debt"])

    # ── Предупреждения: расходы живых заказов без связи со сметой ─────────────
    loose: dict = {}
    for e in exps.values():
        oid = e["order_id"]
        if oid not in active or oid in transit or e["extra_id"]:
            continue
        left = _r((e["amount"] or 0) - used.get(e["id"], 0))
        if left > _EPS:
            loose.setdefault(oid, []).append({"expense_id": e["id"], "title": e["title"], "amount": left,
                                              "full_amount": _r(e["amount"]), "date": e["expense_date"],
                                              "payee": mname.get(e["master_id"]) or e["supplier"],
                                              "settled_by": e["settled_by"] or "cash"})
    has_cred = {c["order_id"] for c in creds}

    by_order: list = []
    for oid, o in active.items():
        s = [x for x in spent if x["order_id"] == oid]
        r = [x for x in rest if x["order_id"] == oid]
        u, est = loose.get(oid, []), _r(sum(x["rest"] for x in r if x["source"] == "creditor"))
        lines = _r(sum(x["to_spend"] for x in r if x["source"] == "creditor"))
        total, loose_sum = _r(sum(x["to_spend"] for x in r)), _r(sum(x["amount"] for x in u))
        reserve = _r(o["reserved_amount"]) if not o["reserve_released_at"] else 0.0
        by_order.append({**ref(oid), "spent": _r(sum(x["amount"] for x in s)), "to_spend": total,
                         "unlinked": loose_sum, "reserved": min(max(reserve, 0.0), total),
                         # Нижняя граница: столько останется, если все несвязанные расходы — по этой смете.
                         "to_spend_if_linked": _r(total - min(loose_sum, lines)) if est else total,
                         "spent_rows": sorted(s, key=lambda x: x["date"] or "", reverse=True), "to_spend_rows": r,
                         "unlinked_rows": sorted(u, key=lambda x: -x["amount"])})
    by_order.sort(key=lambda x: -(x["spent"] + x["to_spend"]))

    warnings: list = []
    for x in by_order:
        if x["unlinked"] and x["to_spend_if_linked"] < x["to_spend"] - _EPS:
            warnings.append({"code": "expenses_not_linked", **ref(x["order_id"]), "amount": x["unlinked"],
                             "message": f"{x['order_title']}: расходы на {x['unlinked']:.2f} ₽ не связаны со строками сметы — "
                                        f"«ещё предстоит» может быть завышено: сейчас {x['to_spend']:.2f}, после связи "
                                        f"не меньше {x['to_spend_if_linked']:.2f}"})
        elif x["unlinked"]:
            warnings.append({"code": "expenses_outside_estimate", **ref(x["order_id"]), "amount": x["unlinked"],
                             "message": f"{x['order_title']}: расходы на {x['unlinked']:.2f} ₽ вне строк сметы"})
        if x["order_id"] not in has_cred and x["order_id"] not in transit and (active[x["order_id"]]["cost_plan"] or 0) > _EPS:
            warnings.append({"code": "no_plan_rows", **ref(x["order_id"]), "amount": _r(active[x["order_id"]]["cost_plan"]),
                             "message": f"{x['order_title']}: план себестоимости есть, плановых строк нет — остаток не посчитан"})
    for oid, v in snoozed_rest.items():
        warnings.append({"code": "snoozed_plan_rows", **ref(oid), "amount": _r(sum(v)),
                         "message": f"{orders[oid]['title']}: отложено строк плана — {len(v)} на {sum(v):.2f} ₽; "
                                    "в «ещё предстоит» не входят, прогноз свободных денег выше на эту сумму"})
    done: dict = {}
    for x in stale:
        done.setdefault(x["order_id"], []).append(x["rest"])
    for oid, v in done.items():
        warnings.append({"code": "unused_plan_in_closed_order", **ref(oid), "amount": _r(sum(v)),
                         "message": f"{orders[oid]['title']}: заказ не в работе, открыто строк плана — {len(v)}; "
                                    "в «предстоит» и «должны» не входят. Принятую работу отметь признанной, остальное закрой"})

    core = [x for x in owe if x["kind"] in CORE]
    scope = [x for x in by_order if not order_id or x["order_id"] == order_id]
    total_rest = _r(sum(x["to_spend"] for x in scope))
    out = {
        "as_of": today, "rules": RULES, "order_id": order_id,
        "spent": {"total": _r(sum(x["spent"] for x in scope)),
                  "by_how": {h: _r(sum(r["amount"] for x in scope for r in x["spent_rows"] if r["how"] == h))
                             for h in ("cash", "advance", "third_party")}},
        "to_spend": {"total": total_rest,
                     "estimate_lines": _r(sum(r["rest"] for x in scope for r in x["to_spend_rows"] if r["source"] == "creditor")),
                     "extras": _r(sum(r["rest"] for x in scope for r in x["to_spend_rows"] if r["source"] == "extra")),
                     "transit": _r(sum(r["rest"] for x in scope for r in x["to_spend_rows"] if r["source"] == "transit")),
                     "advance_offset": _r(sum(r["advance_offset"] for x in scope for r in x["to_spend_rows"])),
                     "if_linked": _r(sum(x["to_spend_if_linked"] for x in scope)),
                     "reserved": _r(sum(x["reserved"] for x in scope)),
                     # Отложенные строки: в total НЕ входят (как в «Осталось потратить»).
                     "snoozed": _r(sum(sum(snoozed_rest.get(x["order_id"], [])) for x in scope)),
                     "count": sum(len(x["to_spend_rows"]) for x in scope)},
        "orders": scope,
        "warnings": [w for w in warnings if not order_id or w["order_id"] == order_id],
        "unlinked_total": _r(sum(x["unlinked"] for x in scope)),
    }
    if order_id:
        # Долг мастеру — одно число на человека; по заказу отдаём только его долю сальдо.
        part = [{**x, "in_order": _r(sum(b["amount"] for b in x["by_order"] if b["order_id"] == order_id)),
                 "accepted_unpaid": [a for a in x["accepted_unpaid"] if a["order_id"] == order_id],
                 "entries": [e for e in x.get("entries", []) if e["order_id"] == order_id]} for x in core]
        out["we_owe"] = {"items": [x for x in part if x["in_order"] or x["accepted_unpaid"]],
                         "note": "debt — общий долг человеку по всем заказам, in_order — сальдо по этому заказу"}
        return out
    out["we_owe"] = {"total": _r(sum(x["debt"] for x in core)), "count": len(core), "items": core,
                     "partners_total": _r(sum(x["debt"] for x in owe if x["kind"] == "partner")),
                     "overhead_total": _r(sum(x["debt"] for x in owe if x["kind"] == "overhead"))}
    # Справка, в три суммы НЕ входит: эти выплаты частью уже стоят в «потратили» по заказам.
    out["advances_at_contractors"] = {"total": _r(sum(x["amount"] for x in advances)), "items": advances}
    out["paid_without_work"] = {"total": _r(sum(x["amount"] for x in unallocated)), "items": unallocated}
    return out
