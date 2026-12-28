"""Печатные формы закрывающих документов: УПД (статус 2, без НДС) и акт.

Подписей и печати на форме нет намеренно: подписание — не дело Фирмы (поручение
23.12.2026). УПД — рекомендованная форма (письмо ФНС ММВ-20-3/96@ + ПП 1137), графы
прослеживаемости не печатаются: таких товаров нет.
"""
import json
import subprocess
import tempfile
from pathlib import Path

from jinja2 import Environment

_env = Environment(autoescape=True)
OKEI = {"шт": "796", "компл": "839", "м": "006", "м2": "055", "м²": "055", "кг": "166", "ч": "356",
        "усл. ед": "876", "мес": "362"}


def _money(v) -> str:
    return f"{float(v or 0):,.2f}".replace(",", "\u00a0").replace(".", ",")


def _price(v) -> str:
    """Цены в строке может не быть (задана только сумма) — это прочерк, а не «0,00»."""
    return "—" if v is None else _money(v)


def _qty(v) -> str:
    return "—" if v is None else f"{float(v):.6f}".rstrip("0").rstrip(".").replace(".", ",")


def _rudate(s) -> str:
    return f"{s[8:10]}.{s[5:7]}.{s[:4]}" if s else "—"


def payment_docs_text(v) -> str:
    """Строка (5): «2718 от 21.09.2026, …». Не заданы — пусто (в форме прочерк), из основания не угадываем."""
    docs = json.loads(v) if isinstance(v, str) else v
    return ", ".join(f"{x['number']} от {_rudate(x['date'])}" for x in docs or [])


_env.filters.update(paydocs=payment_docs_text, money=_money, price=_price, qty=_qty, rudate=_rudate, okei=lambda u: OKEI.get((u or "").strip(". ").lower(), "—"))

_CSS = """<!DOCTYPE html><meta charset="utf-8"><style>
*{box-sizing:border-box} body{font-family:'Liberation Sans',Arial,sans-serif;font-size:8.5pt;color:#000;margin:0}
table{border-collapse:collapse;width:100%;font-size:inherit} .g td,.g th{border:1px solid #000;padding:3px 4px;vertical-align:top}
.g th{font-weight:normal;font-size:7pt;text-align:center} .r{text-align:right;white-space:nowrap} .c{text-align:center}
.g tr{page-break-inside:avoid} thead{display:table-header-group}
.u{border-bottom:1px solid #000} .s{font-size:6.5pt;color:#333} .n{width:26px;text-align:right;font-size:7pt}
h1{font-size:14pt;margin:0 0 14px} .wm{position:fixed;top:38%;left:12%;font-size:80pt;color:#ddd;z-index:-1}
</style>"""

_SIGN = """<table style="margin-top:4px"><tr>
<td class="u" style="width:34%">{{ a|default('') }}&nbsp;</td><td style="width:3%"></td><td class="u" style="width:26%">&nbsp;</td><td style="width:3%"></td><td class="u">{{ b|default('') }}&nbsp;</td></tr>
<tr class="s c"><td>должность</td><td></td><td>подпись</td><td></td><td>ф.и.о.</td></tr></table>"""

_UPD = _CSS + """{% if draft %}<div class="wm">ЧЕРНОВИК</div>{% endif %}
<table><tr><td style="width:105px;border-right:2px solid #000;vertical-align:top;padding-right:6px">
<b>Универсальный передаточный документ</b><br><br>Статус: <span style="border:1px solid #000;padding:2px 8px"><b>2</b></span>
<div class="s" style="margin-top:8px">1 — счет-фактура и передаточный документ (акт)<br>2 — передаточный документ (акт)</div></td>
<td style="padding-left:8px"><table>
{% macro row(t, v, n) %}<tr><td style="width:290px">{{ t }}</td><td class="u">{{ v or '—' }}</td><td class="n">({{ n }})</td></tr>{% endmacro %}
<tr><td colspan="3" style="font-size:10pt"><b>Счет-фактура № {{ d.number or '______' }} от {{ d.doc_date|rudate }}</b> (1)
&nbsp;&nbsp; Исправление № {{ d.revision or '—' }} от {{ d.revision_date|rudate }} (1а)</td></tr>
{{ row('Продавец:', d.seller_name, '2') }}{{ row('Адрес:', d.seller_address, '2а') }}{{ row('ИНН/КПП продавца:', d.seller_inn, '2б') }}
{{ row('Грузоотправитель и его адрес:', '—', '3') }}{{ row('Грузополучатель и его адрес:', '—', '4') }}
{{ row('К платежно-расчетному документу №:', d.payment_docs|paydocs, '5') }}
{{ row('Документ об отгрузке:', '№ п/п 1' ~ ('-' ~ lines|length if lines|length > 1 else '') ~ ' № ' ~ (d.number or '______') ~ ' от ' ~ (d.doc_date|rudate), '5а') }}
{{ row('Покупатель:', d.buyer_name, '6') }}{{ row('Адрес:', d.buyer_address, '6а') }}
{{ row('ИНН/КПП покупателя:', (d.buyer_inn or '—') ~ (' / ' ~ d.buyer_kpp if d.buyer_kpp else ''), '6б') }}
{{ row('Валюта: наименование, код', 'российский рубль, 643', '7') }}
{{ row('Идентификатор государственного контракта (при наличии):', '—', '8') }}</table></td></tr></table>
<table class="g" style="margin-top:8px"><thead><tr><th>№ п/п</th><th style="width:30%">Наименование товара (описание выполненных работ, оказанных услуг), имущественного права</th>
<th>Код вида товара</th><th>Ед. изм., код</th><th>Ед. изм.</th><th>Коли-<br>чество</th><th>Цена (тариф) за единицу</th>
<th>Стоимость без налога — всего</th><th>В том числе сумма акциза</th><th>Налоговая ставка</th><th>Сумма налога</th>
<th>Стоимость с налогом — всего</th><th>Страна, код</th><th>Страна</th><th>Рег. номер ДТ</th></tr>
<tr>{% for n in ['1','1а','1б','2','2а','3','4','5','6','7','8','9','10','10а','11'] %}<th>{{ n }}</th>{% endfor %}</tr></thead>
{% for l in lines %}<tr><td class="c">{{ l.n }}</td><td>{{ l.title }}</td><td class="c">—</td><td class="c">{{ l.unit|okei }}</td>
<td class="c">{{ l.unit or '—' }}</td><td class="r">{{ l.qty|qty }}</td><td class="r">{{ l.price|price }}</td><td class="r">{{ l.amount|money }}</td>
<td class="c">без акциза</td><td class="c">без НДС</td><td class="c">без НДС</td><td class="r">{{ l.amount|money }}</td>
<td class="c">—</td><td class="c">—</td><td class="c">—</td></tr>{% endfor %}
<tr><td colspan="7"><b>Всего к оплате (9)</b></td><td class="r"><b>{{ d.total|money }}</b></td><td class="c" colspan="2">Х</td>
<td class="c">без НДС</td><td class="r"><b>{{ d.total|money }}</b></td><td colspan="3"></td></tr></table>
<table style="margin-top:8px;page-break-inside:avoid"><tr><td style="width:49%;vertical-align:bottom">Индивидуальный предприниматель или иное уполномоченное лицо
<table><tr><td class="u" style="width:45%">&nbsp;</td><td style="width:4%"></td><td class="u">{{ signer }}</td></tr><tr class="s c"><td>подпись</td><td></td><td>ф.и.о.</td></tr></table></td>
<td style="width:2%"></td><td style="vertical-align:bottom" class="u">ОГРНИП {{ ogrnip }}</td></tr></table>
<table style="margin-top:8px;page-break-inside:avoid"><tr><td style="width:240px">Основание передачи (сдачи) / получения (приемки)</td><td class="u">{{ d.basis or '—' }}</td><td class="n">[8]</td></tr>
<tr><td>Данные о транспортировке и грузе</td><td class="u">—</td><td class="n">[9]</td></tr></table>
<table style="margin-top:8px;page-break-inside:avoid"><tr>
<td style="width:49%;border-right:2px solid #000;padding-right:8px;vertical-align:top">Товар (груз) передал / услуги, результаты работ, права сдал [10]""" \
    + _SIGN.replace("{{ b|default('') }}", "{{ signer }}").replace("{{ a|default('') }}", "ИП") + """
<div style="margin-top:6px">Дата отгрузки, передачи (сдачи) [11]: «___» ____________ 20___ г.</div><div style="margin-top:4px">Иные сведения об отгрузке, передаче [12]: —</div>
<div style="margin-top:4px">Ответственный за правильность оформления факта хозяйственной жизни [13]</div>""" \
    + _SIGN.replace("{{ b|default('') }}", "{{ signer }}").replace("{{ a|default('') }}", "ИП") + """
<div style="margin-top:4px">Составитель документа [14]: <span class="u">{{ d.seller_name }}, ИНН {{ d.seller_inn }}</span></div><div>М.П.</div></td>
<td style="padding-left:8px;vertical-align:top">Товар (груз) получил / услуги, результаты работ, права принял [15]""" + _SIGN + """
<div style="margin-top:6px">Дата получения (приемки) [16]: «___» ____________ 20___ г.</div><div style="margin-top:4px">Иные сведения о получении, приемке [17]: —</div>
<div style="margin-top:4px">Ответственный за правильность оформления факта хозяйственной жизни [18]</div>""" + _SIGN + """
<div style="margin-top:4px">Составитель документа [19]: <span class="u">{{ d.buyer_name }}{% if d.buyer_inn %}, ИНН {{ d.buyer_inn }}{% endif %}{% if d.buyer_kpp %}, КПП {{ d.buyer_kpp }}{% endif %}</span></div><div>М.П.</div></td></tr></table>"""

_ACT = _CSS + """<style>body{font-size:10pt}</style>{% if draft %}<div class="wm">ЧЕРНОВИК</div>{% endif %}
<h1>Акт № {{ d.number or '______' }} от {{ d.doc_date|rudate }}{% if d.revision %}<br><span style="font-size:10pt">Исправление № {{ d.revision }} от {{ d.revision_date|rudate }}</span>{% endif %}</h1>
<p><b>Исполнитель:</b> {{ d.seller_name }}, ИНН {{ d.seller_inn }}, ОГРНИП {{ ogrnip }}, {{ d.seller_address }}</p>
<p><b>Заказчик:</b> {{ d.buyer_name }}{% if d.buyer_inn %}, ИНН {{ d.buyer_inn }}{% endif %}{% if d.buyer_kpp %}, КПП {{ d.buyer_kpp }}{% endif %}{% if d.buyer_address %}, {{ d.buyer_address }}{% endif %}</p>
<p><b>Основание:</b> {{ d.basis or '—' }}</p>
<table class="g"><thead><tr><th>№</th><th style="width:50%">Наименование работ, услуг</th><th>Кол-во</th><th>Ед.</th><th>Цена, ₽</th><th>Сумма, ₽</th></tr></thead>
{% for l in lines %}<tr><td class="c">{{ l.n }}</td><td>{{ l.title }}</td><td class="r">{{ l.qty|qty }}</td><td class="c">{{ l.unit or '—' }}</td><td class="r">{{ l.price|price }}</td><td class="r">{{ l.amount|money }}</td></tr>{% endfor %}
<tr><td colspan="5" class="r"><b>Итого, без НДС</b></td><td class="r"><b>{{ d.total|money }}</b></td></tr></table>
<p>Работы (услуги) выполнены полностью и в срок. Заказчик претензий по объёму, качеству и срокам не имеет.</p>
<table style="margin-top:40px;page-break-inside:avoid"><tr><td style="width:46%"><b>Исполнитель</b><br><br><br><div class="u"></div>{{ signer }}<br>М.П.</td><td></td>
<td style="width:46%"><b>Заказчик</b><br><br><br><div class="u"></div>подпись, ф.и.о.<br>М.П.</td></tr></table>"""


def build_html(doc: dict, lines: list, ogrnip: str, draft: bool) -> str:
    tpl = _env.from_string(_UPD if doc["kind"] == "upd" else _ACT)
    signer = "Некрасов Ю. В."
    return tpl.render(d=doc, lines=lines, ogrnip=ogrnip, draft=draft, signer=signer)


def render_pdf(doc: dict, lines: list, ogrnip: str, *, draft: bool = False) -> bytes:
    """PDF байтами. RuntimeError — если wkhtmltopdf не справился."""
    with tempfile.TemporaryDirectory(prefix="firma-closing-") as td:
        src, out = Path(td) / "doc.html", Path(td) / "doc.pdf"
        src.write_text(build_html(doc, lines, ogrnip, draft), encoding="utf-8")
        orient = "Landscape" if doc["kind"] == "upd" else "Portrait"
        r = subprocess.run(["wkhtmltopdf", "--quiet", "--page-size", "A4", "--orientation", orient,
                            "--margin-top", "9mm", "--margin-bottom", "9mm", "--margin-left", "9mm",
                            "--margin-right", "9mm", "--encoding", "utf-8", str(src), str(out)],
                           capture_output=True, text=True, timeout=60)
        if not out.exists() or out.stat().st_size == 0:
            raise RuntimeError((r.stderr or "wkhtmltopdf не создал файл")[:300])
        return out.read_bytes()
