"""Текстовый поиск Фирмы: одна нормализация на все ручки (аудит MCP 11.12.2026).

Зачем: SQLite `LIKE` складывает регистр только у латиницы — «кресло» не находило
«Кресло», «Город Здоровья» не находило «ГОРОД ЗДОРОВЬЯ». В данных размеры записаны
вперемешку «×», кириллической «х» и латинской «x», дроби — «1,5» и «1.5». Поиск шёл
фразой целиком: «труба 25x25» не находило «Труба профильная 25×25×1.5». Из реальных
поисков агента Уоррена за 08–11.12 пустыми были 111 из 194.

Правило: строку и запрос приводим `norm()`, совпадение — ВСЕ слова запроса в любом
порядке. В SQL — через функцию `fnorm`, которую `install(conn)` регистрирует на
соединении. Пагинация (LIMIT/OFFSET) остаётся в SQL, фильтр не переезжает в Python.
"""
import re

# «25×25», «25 х 25», «25X25», «25*25» → «25x25». Только между цифрами: «х/к», «мягкий» не трогаем.
_DIM = re.compile(r"(?<=\d)\s*[×xх*]\s*(?=[\dø])")
_DEC = re.compile(r"(?<=\d),(?=\d)")          # 1,5 → 1.5
_WS = re.compile(r"\s+")


def norm(value) -> str:
    """Регистр, ё→е, размеры и дроби к одному виду, схлопнутые пробелы."""
    if value is None:
        return ""
    s = str(value).casefold().replace("ё", "е")
    s = _DIM.sub("x", s)
    s = _DEC.sub(".", s)
    return _WS.sub(" ", s).strip()


def tokens(query) -> list[str]:
    return [t for t in norm(query).split(" ") if t]


def matches(query, *fields) -> bool:
    """Все слова запроса встречаются в полях (в любом порядке). Пустой запрос — да."""
    hay = " ".join(norm(f) for f in fields)
    return all(t in hay for t in tokens(query))


def install(conn) -> None:
    """Регистрирует `fnorm(text)` на соединении. Идемпотентно."""
    conn.create_function("fnorm", 1, norm, deterministic=True)


def sql_match(query, columns) -> tuple[str, list[str]]:
    """Условие «все слова запроса есть хотя бы в одной из колонок вместе».

    Возвращает (sql, params). Требует `install(conn)` на том же соединении.
    Пустой запрос — условие-истина."""
    toks = tokens(query)
    if not toks:
        return "1=1", []
    hay = " || ' ' || ".join(f"fnorm({c})" for c in columns)
    return "(" + " AND ".join(f"instr({hay}, ?) > 0" for _ in toks) + ")", toks
