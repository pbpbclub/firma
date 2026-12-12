"""Каноническая классификация заказа: бренд, вид деятельности, сегмент (ТЗ Баффета 11.12.2026).

Модель (решение Юры): activity ∈ production | design | transit; brand ∈ MèRA | pbpb | NULL.
Сегмент выводится на чтении, не хранится:
  transit          — activity = transit (бренд не важен);
  mera_production  — production + MèRA;
  pbpb_catalog     — production + pbpb;
  mera_design      — design + MèRA;
  unclassified     — всё остальное (production без бренда, design + pbpb, …) — видно отдельно,
                     чтобы дыры в разметке не растворялись в чужом сегменте.
Единственная точка: brand_canon / segment_of. Своих сравнений `brand == 'MeRA'` не заводить.
"""
import unicodedata

MERA = "MèRA"
PBPB = "pbpb"

SEGMENTS = {
    "mera_production": "MèRA производство",
    "pbpb_catalog": "pbpb каталог",
    "mera_design": "MèRA проектирование",
    "transit": "Транзит",
    "unclassified": "Не классифицировано",
}
OPERATING = ("mera_production", "pbpb_catalog", "mera_design", "unclassified")
# Обратная проекция сегмента на оси (activity, brand) — для общих расходов, у которых
# сегмент задан явно (expenses.segment), а заказа с activity/brand нет.
SEGMENT_AXES = {
    "mera_production": ("production", MERA),
    "pbpb_catalog": ("production", PBPB),
    "mera_design": ("design", MERA),
    "transit": ("transit", None),
    "unclassified": ("unclassified", None),
}


def _fold(s: str) -> str:
    """Регистр и диакритика прочь: «MèRA», «MeRA», «mera», «MÈRA» → «mera»."""
    nfkd = unicodedata.normalize("NFKD", s)
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch)).casefold().strip()


def brand_canon(value):
    """Канонический бренд: варианты Mera → «MèRA», варианты pbpb → «pbpb», пусто → None.
    Прочие значения возвращаются как есть (проверку по справочнику делает вызывающий)."""
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    f = _fold(s)
    if f == "mera":
        return MERA
    if f == "pbpb":
        return PBPB
    return s


def segment_of(activity, brand) -> str:
    activity = (activity or "production").strip()
    brand = brand_canon(brand)
    if activity == "transit":
        return "transit"
    if activity == "production" and brand == MERA:
        return "mera_production"
    if activity == "production" and brand == PBPB:
        return "pbpb_catalog"
    if activity == "design" and brand == MERA:
        return "mera_design"
    return "unclassified"


METHOD = (
    "Сегмент = activity + brand: transit — activity=transit; mera_production — production+MèRA; "
    "pbpb_catalog — production+pbpb; mera_design — design+MèRA; остальное — unclassified. "
    "Бренд нормализуется (MeRA/Mera/mera → MèRA). Транзит в операционные итоги (operating) не входит."
)
