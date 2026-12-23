"""Разбор УПД в формате ФНС (файлы ON_NSCHFDOPPR*, версии 5.01 и 5.03) — для импорта старых
документов, выгруженных из СБИС/1С/Диадока файлами. Доступа к самим системам нет и не нужно.

Ничего не пишет: возвращает документ в форме `closing_docs.DocIn` + предупреждения.
Имена атрибутов в версиях разные (НомерСчФ → НомерДок и т.п.), поэтому берём первый найденный.
"""
import re
import xml.etree.ElementTree as ET

MAX_XML = 5 * 1024 * 1024


def _a(el, *names):
    if el is None:
        return None
    for n in names:
        v = el.get(n)
        if v not in (None, ""):
            return v.strip()
    return None


def _date(s):
    m = re.fullmatch(r"(\d{2})\.(\d{2})\.(\d{4})", s or "")
    return f"{m[3]}-{m[2]}-{m[1]}" if m else None


def _num(s):
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


def _party(el) -> dict:
    if el is None:
        return {}
    out = {}
    ul, ip, fl = el.find(".//СвЮЛУч"), el.find(".//СвИП"), el.find(".//СвФЛУч")
    if fl is None:
        fl = el.find(".//СвФЛУчастФХЖ")
    if ul is not None:
        out = {"name": _a(ul, "НаимОрг"), "inn": _a(ul, "ИННЮЛ"), "kpp": _a(ul, "КПП")}
    elif ip is not None or fl is not None:
        p = ip if ip is not None else fl
        fio = p.find(".//ФИО")
        name = " ".join(x for x in (_a(fio, "Фамилия"), _a(fio, "Имя"), _a(fio, "Отчество")) if x)
        out = {"name": ("ИП " if ip is not None and name else "") + name or None, "inn": _a(p, "ИННФЛ")}
    adr = el.find("Адрес")
    if adr is not None:
        rf, inf = adr.find(".//АдрРФ"), adr.find(".//АдрИнф")
        if rf is not None:
            out["address"] = ", ".join(v for v in (_a(rf, k) for k in (
                "Индекс", "НаимРегион", "Район", "Город", "НаселПункт", "Улица", "Дом", "Корпус", "Кварт")) if v)
        elif inf is not None:
            out["address"] = _a(inf, "АдрТекст")
    return {k: v for k, v in out.items() if v}


def parse_upd(data: bytes) -> dict:
    """→ {"doc": {...}, "warnings": [...]}; ValueError с понятным текстом, если это не УПД."""
    if len(data) > MAX_XML:
        raise ValueError("XML больше 5 МБ — это не один УПД")
    head = data[:4096].replace(b"\x00", b"").upper()
    if b"<!DOCTYPE" in head or b"<!ENTITY" in data.replace(b"\x00", b"").upper():
        raise ValueError("XML с DTD не принимается")
    try:
        root = ET.fromstring(data)
    except ET.ParseError as e:
        raise ValueError(f"файл не читается как XML: {e}") from None
    doc = root.find("Документ")
    sf = doc.find("СвСчФакт") if doc is not None else None
    if root.tag != "Файл" or sf is None:
        raise ValueError("это не УПД формата ФНС (нет Файл/Документ/СвСчФакт)")
    func = _a(doc, "Функция") or ""
    if func == "СЧФ":
        raise ValueError("это счёт-фактура без передаточного документа — в реестр не идёт")
    warnings = []
    fix = sf.find("ИспрСчФ")
    if fix is None:
        fix = sf.find("ИспрДок")
    rev = _a(fix, "НомИспрСчФ", "НомИспр")
    lines = []
    for t in doc.findall("ТаблСчФакт/СведТов"):
        vat = t.find("СумНал/СумНал")
        extra = t.find("ДопСведТов")
        amount = _num(_a(t, "СтТовУчНал"))
        if amount is None:
            amount = _num(_a(t, "СтТовБезНДС"))
        if amount is None:
            amount = 0.0
            warnings.append(f"строка {_a(t, 'НомСтр') or len(lines) + 1}: нет стоимости")
        lines.append({"title": _a(t, "НаимТов") or "Без названия", "qty": _num(_a(t, "КолТов")),
                      "unit": _a(t, "НаимЕдИзм") or _a(extra, "НаимЕдИзм"),
                      "price": _num(_a(t, "ЦенаТов")), "amount": amount, "vat_rate": _a(t, "НалСт"),
                      "vat_amount": _num(vat.text if vat is not None else None) or 0.0})
    tot = doc.find("ТаблСчФакт/ВсегоОпл")
    total = _num(_a(tot, "СтТовУчНалВсего"))
    if total is None:
        total = round(sum(x["amount"] for x in lines), 2)
        warnings.append("в файле нет итога — взята сумма строк")
    vat_el = tot.find("СумНалВсего/СумНал") if tot is not None else None
    bases = []
    for b in doc.findall(".//СвПродПер//ОснПер"):
        name = _a(b, "РеквНаимДок", "НаимОсн")
        num, dt = _a(b, "РеквНомерДок", "НомОсн"), _a(b, "РеквДатаДок", "ДатаОсн")
        bases.append(" ".join(x for x in (name, f"№ {num}" if num else None, f"от {dt}" if dt else None) if x))
    out = {
        "kind": "upd", "upd_function": "1" if func == "СЧФДОП" else "2",
        "external_id": _a(root, "ИдФайл"),
        "number": _a(sf, "НомерДок", "НомерСчФ"), "doc_date": _date(_a(sf, "ДатаДок", "ДатаСчФ")),
        "revision": int(rev) if rev and rev.isdigit() else 0,
        "revision_date": _date(_a(fix, "ДатаИспрСчФ", "ДатаИспр")),
        "seller": _party(sf.find("СвПрод")), "buyer": _party(sf.find("СвПокуп")),
        "basis": "; ".join(b for b in bases if b) or None,
        "lines": lines, "total": total,
        "vat_total": _num(vat_el.text if vat_el is not None else None)
        or round(sum(x["vat_amount"] for x in lines), 2),
    }
    return {"doc": out, "warnings": warnings}
