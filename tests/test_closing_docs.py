"""«УПД и акты» (23.12.2026): дубли, доли по заказам, выпуск, обратимость, неприкосновенность денег."""
import hashlib

import json

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

MONEY = ("orders", "payments", "expenses", "creditors", "estimate_sets", "estimate_items", "master_ledger", "order_extras")
ME, BUYER = "366409706709", "7707083893"


@pytest.fixture
def api(migrated, tmp_path, monkeypatch):
    from auth import get_current_user
    from routers import closing_docs, orders
    monkeypatch.setattr(closing_docs, "CLOSING_ROOT", tmp_path / "closing")
    monkeypatch.setattr(closing_docs, "SERVER_ROOTS", (tmp_path / "uploads",))
    monkeypatch.setattr(closing_docs, "EXPORT_DIRS", {"warren": (str(tmp_path), "ws/upd-private")})
    monkeypatch.setattr(orders, "_transit_facts", lambda conn: {})
    c = migrated
    c.execute("INSERT INTO customers (id, name, full_name, inn) VALUES ('c1','Ромашка','ООО «Ромашка»',?)", (BUYER,))
    for oid, num, price, st in (("o1", "ORD-901", 100000, "completed"), ("o2", "ORD-902", 50000, "in_production"),
                                ("o3", "ORD-903", 70000, "cancelled")):
        c.execute("INSERT INTO orders (id, number, title, status, price_plan, customer_id) VALUES (?,?,?,?,?,'c1')",
                  (oid, num, f"Заказ {num}", st, price))
    c.execute("INSERT INTO estimate_sets (id, order_id, title, status, payment_type, bank_pct) VALUES ('s1','o1','Смета','approved','cash',0)")
    for i, (t, q, p) in enumerate((("Стол", 2, 60000), ("Стул", 4, 40000))):
        c.execute("INSERT INTO estimate_items (id, set_id, title, quantity, sale_price, sort_order) VALUES (?,?,?,?,?,?)",
                  (f"i{i}", "s1", t, q, p, i))
    c.execute("INSERT INTO payments (id, order_id, amount, paid_at, bank_tx_id, channel) VALUES ('p1','o1',100000,'2026-10-01','77','bank')")
    c.commit()
    app = FastAPI()

    async def user(request: Request):
        from audit import current_actor
        request.state.service_token = request.headers.get("x-test-human") is None
        current_actor.set("t@t")
        return {"email": "t@t"}
    app.dependency_overrides[get_current_user] = user
    app.dependency_overrides[closing_docs.file_auth] = lambda: None
    app.include_router(closing_docs.files_router, prefix="/d")
    app.include_router(closing_docs.router, prefix="/d")
    t = TestClient(app, headers={"X-Firma-Client": "warren"})
    t.db = c
    t.money = lambda: hashlib.sha256(json.dumps([[list(r) for r in c.execute(f"SELECT * FROM {x} ORDER BY id")] for x in MONEY],
                                                default=str).encode()).hexdigest()
    before = t.money()
    yield t
    assert t.money() == before, "реестр не имеет права менять заказы и деньги"


def doc(**k):
    return {"kind": "upd", "number": "38/26", "doc_date": "2026-10-05", "buyer": {"name": "ООО «Ромашка»", "inn": BUYER, "kpp": "770701001"},
            "basis": "Счёт 7001", "lines": [{"title": "Стол", "qty": 2, "unit": "шт", "price": 30000}], **k}


def imp(t, *docs, source="sbis", expect=201):
    body = {"source": source, "docs": list(docs)}
    p = t.post("/d/import/preview", json=body).json()
    r = t.post("/d/import", json={**body, "preview_key": p["preview_key"]})
    assert r.status_code == expect, r.text
    return p, r.json()


def one(t, *a, **k):
    _, r = imp(t, doc(*a, **k))
    return t.get(f"/d/{r['created'][0]['id']}").json()


def test_import_and_duplicates(api):
    body = {"source": "sbis", "docs": [doc(external_id="X1")]}
    p = api.post("/d/import/preview", json=body).json()
    assert p["counts"]["new"] == 1 and p["items"][0]["total"] == 60000
    assert {o["number"] for o in p["items"][0]["suggested_orders"]} == {"ORD-901", "ORD-902"}
    assert api.get("/d").json()["total_count"] == 0                      # предпросмотр не пишет
    assert api.post("/d/import", json=body).status_code == 409           # без ключа — нет
    d = one(api, external_id="X1")
    assert d["status"] == "registered" and d["seller_inn"] == ME and d["edo_status"] == "unknown"
    assert d["created_by"] == "t@t · warren" and d["history"][0]["actor"] == "t@t · warren"
    # повтор набора — пропуск, а не вторая запись; тот же номер с «№», нулями и латиницей — тоже
    _, r = imp(api, doc(external_id="X1"))
    assert not r["created"] and r["skipped"][0]["existing_id"] == d["id"]
    p, _ = imp(api, doc(number="№ 038/26"), source="1c")
    assert p["counts"]["duplicate"] == 1
    # тот же номер, другая сумма — конфликт, набор целиком не вносится
    p, r = imp(api, doc(total=1, lines=[]), doc(number="39/26"), expect=409)
    assert p["counts"] == {"new": 1, "duplicate": 0, "conflict": 1, "error": 0} and r["detail"]["code"] == "import_has_conflicts"
    p, _ = imp(api, doc(external_id="X1", number="40/26"), expect=409)
    assert p["items"][0]["code"] == "external_id"
    # повтор внутри набора
    p, r = imp(api, doc(number="41/26"), doc(number="41/26"))
    assert len(r["created"]) == 1 and p["items"][1]["code"] == "batch"
    # другой год — другой документ; чужой продавец при direction=out — ошибка
    imp(api, doc(doc_date="2025-10-05"))
    p, _ = imp(api, doc(number="50", seller={"name": "Чужой", "inn": BUYER}), expect=409)
    assert "не наш" in p["items"][0]["errors"][0]
    assert api.post("/d/import/preview", json={"source": "firma", "docs": [doc()]}).status_code == 400


def test_batch_twin_with_other_content_is_conflict(api):
    p, _ = imp(api, doc(), doc(total=1, lines=[]), expect=409)
    assert p["items"][1]["verdict"] == "conflict" and p["items"][1]["code"] == "batch" and not p["can_import"]
    # с первым совпал полностью, но внешний ID — от второго, другого документа
    p, _ = imp(api, doc(), doc(number="39/26", external_id="E"), doc(external_id="E"), expect=409)
    assert [x["verdict"] for x in p["items"]] == ["new", "new", "conflict"]


def test_import_over_voided_issued_is_not_duplicate(api, migrated):
    d = one(api)
    migrated.execute("UPDATE closing_docs SET status = 'void', issued_at = '2026-10-05' WHERE id = ?", (d["id"],))
    migrated.commit()
    p, _ = imp(api, doc(), expect=409)
    x = p["items"][0]
    assert (x["verdict"], x["code"], x["existing_id"]) == ("conflict", "number_void", d["id"]) and "аннулирован" in x["message"]


def test_ukd_base_is_checked(api):
    d = one(api)
    ukd = lambda **k: doc(kind="ukd", number="К1", total=-100, lines=[], corrects_id=d["id"], **k)   # noqa: E731
    check = lambda x: api.post("/d/import/preview", json={"source": "sbis", "docs": [x]}).json()["items"][0]   # noqa: E731
    assert check(ukd())["verdict"] == "new"
    x = check(ukd(buyer={"name": "Другой", "inn": "500100732259"}))
    assert x["verdict"] == "error" and "покупатель не тот" in x["errors"][0]
    x = check(ukd(buyer={"name": "Другой"}))
    assert x["verdict"] == "new" and any("не сверен" in w for w in x["warnings"])
    api.post(f"/d/{d['id']}/void", json={"expected_version": d["row_version"], "reason": "проба"})
    x = check(ukd())
    assert x["verdict"] == "error" and "аннулирован" in x["errors"][0]


def test_pdf_line_without_price_has_dash():
    from closing_pdf import _env
    t = _env.from_string("{{ a|price }} {{ b|price }}")
    assert t.render(a=None, b=0) == "— 0,00"


def test_links_many_to_many_and_reversible(api):
    d = one(api, links=[{"order": "ORD-901", "amount": 40000}])
    u = f"/d/{d['id']}"
    r = api.post(u + "/links", json={"order": "ORD-902", "amount": 30000, "expected_version": d["row_version"]})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "over_linked"
    d = api.post(u + "/links", json={"order": "ORD-902", "expected_version": d["row_version"]}).json()   # остаток
    assert [x["amount"] for x in d["links"]] == [40000, 20000] and d["unlinked"] == 0
    stale = api.post(u + "/links", json={"order": "ORD-902", "amount": 1, "expected_version": 1})
    assert stale.status_code == 409 and stale.json()["detail"]["code"] == "doc_changed"
    c = {x["number"]: x for x in api.get("/d/coverage?all=1").json()["items"]}
    assert (c["ORD-901"]["closed"], c["ORD-901"]["rest"], c["ORD-901"]["state"]) == (40000, 60000, "partial")
    link = d["links"][0]["id"]
    d = api.post(f"{u}/links/{link}/remove", json={"reason": "ошибка", "expected_version": d["row_version"]}).json()
    assert len(d["links"]) == 1 and d["removed_links"][0]["removed_reason"] == "ошибка"
    assert d["history"][0]["before"]["links"][0]["amount"] == 40000
    d = api.post(f"{u}/links/{link}/restore", json={"expected_version": d["row_version"]}).json()
    assert len(d["links"]) == 2 and not d["removed_links"]
    # смена доли: прежняя остаётся снятой
    d = api.post(u + "/links", json={"order": "ORD-901", "amount": 10000, "expected_version": d["row_version"]}).json()
    assert d["unlinked"] == 30000 and len(d["removed_links"]) == 1
    r = api.post(f"{u}/links/{link}/restore", json={"expected_version": d["row_version"]})
    assert r.json()["detail"]["code"] == "already_linked"
    # второй документ на тот же заказ — покрытие складывается
    one(api, number="77", links=[{"order": "ORD-901", "amount": 5000}])
    assert api.get("/d/coverage?order=ORD-901").json()["items"][0]["closed"] == 15000


def test_draft_and_issue(api):
    r = api.post("/d/drafts", json={"kind": "upd", "links": [{"order": "ORD-901"}], "basis": "Договор 1"})
    assert r.status_code == 201, r.text
    d = r.json()
    assert d["total"] == 100000 and [x["price"] for x in d["lines"]] == [30000, 10000] and d["buyer_inn"] == BUYER
    c = api.get("/d/coverage?order=ORD-901").json()["items"][0]
    assert c["closed"] == 0 and c["draft"] == 100000                      # черновик не закрывает
    one(api, number="12", doc_date="2026-11-01")
    u = f"/d/{d['id']}"
    body = {"number": "№12", "doc_date": "2026-11-02", "expected_version": d["row_version"]}
    p = api.post(u + "/issue-preview", json=body).json()
    assert not p["can_issue"] and "номер занят" in p["errors"][0]
    assert api.post(u + "/issue", json=body).status_code == 409
    body["number"] = "13"
    p = api.post(u + "/issue-preview", json=body).json()
    assert p["can_issue"] and p["coverage"][0]["closed_after"] == 100000
    assert api.post(u + "/issue", json=body).json()["detail"]["code"] == "preview_changed"
    pdf = api.get(u + "/draft.pdf")
    assert pdf.content[:4] == b"%PDF"
    r = api.post(u + "/issue", json={**body, "preview_key": p["preview_key"]})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["status"] == "issued" and d["edo_status"] == "none" and d["files"][0]["role"] == "issued"
    f = api.get(f"/d/files/{d['files'][0]['id']}")
    assert f.content[:4] == b"%PDF" and hashlib.sha256(f.content).hexdigest() == d["files"][0]["sha256"]
    assert api.get("/d/coverage?order=ORD-901").json()["items"][0]["state"] == "covered"
    # выпущенный заморожен, статус ЭДО — отдельно
    v = d["row_version"]
    assert api.patch(u, json={"expected_version": v, "total": 5}).json()["detail"]["code"] == "doc_issued"
    d = api.patch(u, json={"expected_version": v, "edo_status": "signed"}).json()
    assert d["edo_status"] == "signed" and "none → signed" in d["history"][0]["summary"]
    # исправление заменяет версию, а не добавляет сумму
    n = api.post(u + "/revision", json={"expected_version": d["row_version"]}).json()
    assert n["revision"] == 1 and n["number"] == "13" and n["links"][0]["amount"] == 100000
    n = api.patch(f"/d/{n['id']}", json={"expected_version": 1, "basis": "Договор 1 (уточнён)"}).json()
    b2 = {**body, "expected_version": n["row_version"]}
    p = api.post(f"/d/{n['id']}/issue-preview", json=b2).json()
    assert p["can_issue"] and p["coverage"][0]["closed_after"] == 100000, p
    assert api.post(f"/d/{n['id']}/issue", json={**b2, "preview_key": p["preview_key"]}).status_code == 200
    assert api.get("/d/coverage?order=ORD-901").json()["items"][0]["closed"] == 100000
    assert api.get(u).json()["effective"] is False
    # номер аннулированного выпущенного остаётся занятым; аннулирование обратимо
    n = api.get(f"/d/{n['id']}").json()
    n = api.post(f"/d/{n['id']}/void", json={"expected_version": n["row_version"], "reason": "проба"}).json()
    assert api.get(u).json()["effective"] is True
    p, _ = imp(api, doc(number="13", doc_date="2026-11-02", revision=1), expect=409)
    assert p["items"][0]["verdict"] == "conflict"
    assert api.post(f"/d/{n['id']}/restore", json={"expected_version": n["row_version"]}).json()["status"] == "issued"


def test_issue_gates(api):
    mk = lambda **k: api.post("/d/drafts", json={"kind": "act", "links": [{"order": "ORD-902"}], **k})   # noqa: E731
    d = mk(lines=[{"title": "Работы", "qty": 1, "price": 60000}]).json()
    b = {"number": "1", "doc_date": "2026-11-02", "expected_version": 1}
    p = api.post(f"/d/{d['id']}/issue-preview", json=b).json()
    assert not p["can_issue"] and "будет закрыто" in p["errors"][0]
    p = api.post(f"/d/{d['id']}/issue-preview", json={**b, "allow_over_coverage": True}).json()
    assert p["can_issue"] and any("будет закрыто" in w for w in p["warnings"])
    d = mk(lines=[{"title": "Работы", "qty": 1, "price": 100, "vat_rate": "20%", "vat_amount": 16.67}]).json()
    assert "НДС" in api.post(f"/d/{d['id']}/issue-preview", json=b).json()["errors"][0]
    assert mk(links=[{"order": "ORD-902", "amount": 5}]).json()["detail"]["code"] == "lines_required"
    assert mk().json()["lines"][0]["amount"] == 50000                     # сметы нет — цена заказа одной строкой


def test_issues_queue(api):
    d = one(api, total=61000, links=[{"order": "ORD-903", "amount": 100}])
    one(api, number="99", total=61000, buyer={"name": "Другой", "inn": "500100732259"}, links=[{"order": "ORD-902"}])
    q = api.get("/d/issues").json()
    assert {"sum_mismatch", "partly_linked", "link_cancelled_order", "inn_mismatch", "order_over", "no_file",
            "order_not_closed"} <= set(q["counts"])
    x = next(i for i in q["items"] if i["type"] == "partly_linked")
    ack = {"issue_key": x["issue_key"], "signature": x["signature"], "reason": "остальное — старый заказ"}
    assert api.post("/d/issues/ack", json=ack).status_code == 200
    assert "partly_linked" not in api.get("/d/issues").json()["counts"]
    # цифры поменялись — расхождение вернулось
    d = api.get(f"/d/{d['id']}").json()
    api.post(f"/d/{d['id']}/links", json={"order": "ORD-903", "amount": 200, "expected_version": d["row_version"]})
    assert api.get("/d/issues").json()["counts"]["partly_linked"] == 1


def test_files_search_patch(api, tmp_path):
    d = one(api)
    u = f"/d/{d['id']}"
    r = api.post(u + "/files", data={"expected_version": 1}, files={"file": ("скан.pdf", b"%PDF-1")})
    assert r.status_code == 201 and r.json()["files"][0]["filename"] == "скан.pdf"
    e = one(api, number="2")
    r = api.post(f"/d/{e['id']}/files", data={"expected_version": 1}, files={"file": ("x.pdf", b"%PDF-1")})
    assert r.json()["detail"]["code"] == "file_exists"
    assert api.post(f"/d/{e['id']}/files", data={"expected_version": 1}, files={"file": ("x.html", b"1")}).status_code == 400
    (tmp_path / "uploads").mkdir()
    (tmp_path / "uploads" / "akt.pdf").write_bytes(b"%PDF-2")
    (tmp_path / "secret.pdf").write_bytes(b"s")
    (tmp_path / "uploads" / "ln.pdf").symlink_to(tmp_path / "secret.pdf")
    sf = lambda p: api.post(f"/d/{e['id']}/server-file", json={"path": str(tmp_path / p), "expected_version": 1}).status_code   # noqa: E731
    assert (sf("secret.pdf"), sf("uploads/../secret.pdf"), sf("uploads/ln.pdf"), sf("uploads/akt.pdf")) == (400, 400, 400, 201)
    assert api.get("/d", params={"q": "ромашка стол"}).json()["total_count"] == 2
    assert api.get("/d", params={"q": "ромашка шкаф"}).json()["total_count"] == 0
    assert api.get("/d", params={"linked": "no", "kind": "act"}).json()["total_count"] == 0
    d = api.get(u).json()
    r = api.patch(u, json={"expected_version": d["row_version"], "number": "2"})
    assert r.json()["detail"]["code"] == "number_taken"
    d = api.patch(u, json={"expected_version": d["row_version"], "buyer": {"kpp": "770701999"}}).json()
    assert d["buyer_kpp"] == "770701999" and d["buyer_inn"] == BUYER
    assert d["history"][0]["before"]["buyer_kpp"] == "770701001"
    d = api.post(u + "/void", json={"expected_version": d["row_version"], "reason": "не тот"}).json()
    one(api)                                                              # номер снятого импорта свободен
    r = api.post(u + "/restore", json={"expected_version": d["row_version"]})
    assert r.json()["detail"]["code"] == "number_taken"


def test_export_issued_pdf(api, tmp_path):
    import os
    from pathlib import Path
    d = one(api)
    d = api.post(f"/d/{d['id']}/files", data={"expected_version": 1}, files={"file": ("УПД 38.pdf", b"%PDF-1")}).json()
    fid = d["files"][0]["id"]
    u = f"/d/{d['id']}/files/{fid}/export"
    code = lambda r: (r.status_code, r.json()["detail"]["code"])   # noqa: E731
    assert code(api.post(u)) == (409, "not_issued_pdf")                   # импортированный, не выпущенный
    api.db.execute("UPDATE closing_docs SET status='issued' WHERE id=?", (d["id"],))
    api.db.execute("UPDATE closing_doc_files SET role='issued' WHERE id=?", (fid,))
    api.db.commit()
    snap = lambda: [[tuple(r) for r in api.db.execute(f"SELECT * FROM {t}")]   # noqa: E731
                    for t in ("closing_docs", "closing_doc_files", "audit_log")]
    before = snap()
    assert code(api.post(u, headers={"X-Firma-Client": "yos"})) == (403, "export_forbidden")
    assert code(api.post(u, headers={"X-Test-Human": "1"})) == (403, "export_forbidden")
    assert code(api.post(u)) == (409, "export_dir_missing")
    real = tmp_path / "elsewhere"
    real.mkdir()
    (tmp_path / "ws").mkdir()
    box = tmp_path / "ws" / "upd-private"
    box.symlink_to(real)
    assert code(api.post(u)) == (409, "export_dir_missing") and not list(real.iterdir())
    box.unlink()
    box.mkdir(0o700)
    r = api.post(u).json()
    p = Path(r["path"])
    assert p.parent == box and p.read_bytes() == b"%PDF-1" and not r["already_exported"]
    assert oct(os.stat(p).st_mode & 0o777) == "0o600" and r["sha256"] == hashlib.sha256(b"%PDF-1").hexdigest()
    assert api.post(u).json()["already_exported"] and list(box.iterdir()) == [p]
    p.write_bytes(b"mine")
    assert code(api.post(u)) == (409, "export_exists") and p.read_bytes() == b"mine"
    p.unlink()
    p.symlink_to(real / "x")
    assert code(api.post(u)) == (409, "export_exists") and not list(real.iterdir())
    p.unlink()
    assert snap() == before, "выгрузка не меняет реестр"
    assert api.post(f"/d/{one(api, number='2')['id']}/files/{fid}/export").status_code == 404
    arch = Path(api.db.execute("SELECT path FROM closing_doc_files WHERE id=?", (fid,)).fetchone()[0])
    arch.chmod(0o600)
    arch.write_bytes(b"%PDF-9")
    assert code(api.post(u)) == (409, "archive_mismatch") and not list(box.iterdir())


XML = """<?xml version="1.0" encoding="windows-1251"?><Файл ИдФайл="ON_NSCHFDOPPR_{v}" ВерсФорм="{v}">
<Документ КНД="1115131" Функция="ДОП"><СвСчФакт {head}>{fix}
<СвПрод><ИдСв><СвИП ИННФЛ="366409706709"><ФИО Фамилия="Некрасов" Имя="Юрий" Отчество="Владимирович"/></СвИП></ИдСв></СвПрод>
<СвПокуп><ИдСв><СвЮЛУч НаимОрг="ООО Ромашка" ИННЮЛ="7707083893" КПП="770701001"/></ИдСв><Адрес><АдрРФ Индекс="101000" Город="Москва"/></Адрес></СвПокуп>
</СвСчФакт><ТаблСчФакт><СведТов НомСтр="1" НаимТов="Стол" КолТов="2" ЦенаТов="100.00" СтТовБезНДС="200.00" НалСт="без НДС" СтТовУчНал="200.00">
<СумНал><БезНДС>без НДС</БезНДС></СумНал><ДопСведТов НаимЕдИзм="шт"/></СведТов><ВсегоОпл СтТовБезНДСВсего="200.00" СтТовУчНалВсего="200.00"/></ТаблСчФакт>
<СвПродПер><СвПер СодОпер="Передано"><ОснПер {base}/></СвПер></СвПродПер></Документ></Файл>"""


@pytest.mark.parametrize("v,head,fix,base", [
    ("5.01", 'НомерСчФ="15" ДатаСчФ="05.03.2025"', '<ИспрСчФ НомИспрСчФ="1" ДатаИспрСчФ="06.03.2025"/>', 'НаимОсн="Счёт" НомОсн="7" ДатаОсн="01.03.2025"'),
    ("5.03", 'НомерДок="15" ДатаДок="05.03.2025"', '<ИспрДок НомИспр="1" ДатаИспр="06.03.2025"/>', 'РеквНаимДок="Счёт" РеквНомерДок="7" РеквДатаДок="01.03.2025"')])
def test_xml(api, v, head, fix, base):
    data = XML.format(v=v, head=head, fix=fix, base=base).encode("cp1251")
    r = api.post("/d/import/parse", files={"file": ("a.xml", data)})
    assert r.status_code == 200, r.text
    d = r.json()["doc"]
    assert (d["number"], d["doc_date"], d["revision"], d["revision_date"], d["total"], d["direction"]) == ("15", "2025-03-05", 1, "2025-03-06", 200, "out")
    assert d["basis"] == "Счёт № 7 от 01.03.2025" and d["buyer"]["address"] == "101000, Москва" and d["lines"][0]["unit"] == "шт"
    p, r = imp(api, d)
    assert len(r["created"]) == 1 and p["items"][0]["warnings"] == []
    assert api.post("/d/import/parse", files={"file": ("a.xml", b'<!DOCTYPE x><a/>')}).status_code == 400
    assert api.post("/d/import/parse", files={"file": ("a.xml", b'<a/>')}).status_code == 400


def test_order_delete_keeps_document(api, migrated):
    from routers import orders
    d = one(api, links=[{"order": "ORD-901"}])
    snap = [tuple(r) for r in migrated.execute("SELECT * FROM closing_docs")]
    migrated.execute("INSERT INTO orders (id, number, title, status) VALUES ('o9','ORD-909','Временный','draft')")
    migrated.commit()
    d = api.post(f"/d/{d['id']}/links", json={"order": "ORD-901", "amount": 1, "expected_version": 1}).json()
    d = api.post(f"/d/{d['id']}/links", json={"order": "ORD-909", "amount": 2, "expected_version": d["row_version"]}).json()
    orders.delete_order("o9")
    d = api.get(f"/d/{d['id']}").json()
    assert len(snap) == 1 and [x["order_number"] for x in d["links"]] == ["ORD-901"]
    gone = next(x for x in d["removed_links"] if x["removed_reason"] == "заказ удалён")
    assert api.post(f"/d/{d['id']}/links/{gone['id']}/restore", json={"expected_version": d["row_version"]}).json()["detail"]["code"] == "order_deleted"
    tl = orders.order_timeline("o1", limit=50)
    assert any("38/26" in (x.get("summary") or "") for x in (tl if isinstance(tl, list) else next(v for v in tl.values() if isinstance(v, list))))


def test_payment_docs_line_5(api):
    import db
    from closing_pdf import build_html
    fin = db.get_finance()
    fin.execute("CREATE TABLE transactions (id INTEGER PRIMARY KEY, date TEXT, direction TEXT, doc_num TEXT)")
    fin.executemany("INSERT INTO transactions VALUES (?,?,?,?)", [
        (77, "2026-09-21", "in", "2718"), (78, "2026-10-12", "in", "3001"), (79, "2026-09-21", "out", "555")])
    fin.commit(); fin.close()

    def line5(doc_id):
        d = dict(api.db.execute("SELECT * FROM closing_docs WHERE id = ?", (doc_id,)).fetchone())
        html = build_html(d, [], "1", True)
        return html.split("К платежно-расчетному документу №:")[1].split('class="u">')[1].split("<")[0]
    mk = lambda **k: api.post("/d/drafts", json={"kind": "upd", "links": [{"order": "ORD-901"}], **k})   # noqa: E731
    # не передали — прочерк, даже если п/п назван в основании; подсказка из выписки
    d = mk(basis="Счёт 1. Платёжное поручение № 2718 от 21.09.2026").json()
    assert d["payment_docs"] == [] and line5(d["id"]) == "—"
    assert any("2718 от 21.09.2026" in w for w in d["warnings"])
    # нет в выписке, дата не та, списание — отказ
    for num, day in (("9999", "2026-09-21"), ("2718", "2026-09-22"), ("555", "2026-09-21")):
        r = mk(payment_docs=[{"number": num, "date": day}])
        assert r.status_code == 400 and r.json()["detail"]["code"] == "payment_doc_not_found"
    u = f"/d/{d['id']}"
    d = api.patch(u, json={"expected_version": d["row_version"], "payment_docs": [{"number": "2718", "date": "2026-09-21"}]}).json()
    assert line5(d["id"]) == "2718 от 21.09.2026" and "— → 2718 от 21.09.2026" in d["history"][0]["summary"]
    b = {"number": "13", "doc_date": "2026-11-02", "expected_version": d["row_version"]}
    p = api.post(u + "/issue-preview", json=b).json()
    assert p["can_issue"] and not any("строка (5)" in w for w in p["warnings"])
    d = api.post(u + "/issue", json={**b, "preview_key": p["preview_key"]}).json()
    r = api.patch(u, json={"expected_version": d["row_version"], "payment_docs": []})
    assert r.json()["detail"]["code"] == "doc_issued"
    n = api.post(u + "/revision", json={"expected_version": d["row_version"]}).json()
    assert n["payment_docs"] == [{"number": "2718", "date": "2026-09-21"}]
    # есть в выписке, но оплата не этого заказа — предупреждение; несколько — через запятую
    d = mk(payment_docs=[{"number": "2718", "date": "2026-09-21"}, {"number": "3001", "date": "2026-10-12"}]).json()
    assert line5(d["id"]) == "2718 от 21.09.2026, 3001 от 12.10.2026"
    assert any("3001 от 12.10.2026 есть в выписке, но не разнесено" in w for w in d["warnings"])
    d = api.patch(f"/d/{d['id']}", json={"expected_version": d["row_version"], "payment_docs": []}).json()
    assert line5(d["id"]) == "—"
    assert mk(kind="act", payment_docs=[{"number": "2718", "date": "2026-09-21"}]).json()["detail"]["code"] == "payment_docs_upd_only"
