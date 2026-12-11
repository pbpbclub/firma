"""Поиск без учёта регистра кириллицы и записи размеров (аудит MCP 11.12.2026).

Каждый кейс — реальный пустой поиск агента Уоррена 08–11.12, который должен находить.
"""
import pytest

import textsearch
from textsearch import matches, norm


class TestNorm:
    @pytest.mark.parametrize("raw,expected", [
        ("Кресло", "кресло"),
        ("Труба профильная 25×25×1.5", "труба профильная 25x25x1.5"),
        ("Труба проф. 40х40х2,0 ст3", "труба проф. 40x40x2.0 ст3"),
        ("25 Х 25", "25x25"),
        ("Лист х/к 2 мм", "лист х/к 2 мм"),           # буква «х» вне размеров не трогается
        ("Ёлка  мягкий", "елка мягкий"),
        (None, ""),
    ])
    def test_norm(self, raw, expected):
        assert norm(raw) == expected


class TestMatches:
    @pytest.mark.parametrize("query,title", [
        ("кресло", "Кресло 03 («фигурное», образец Candelaria)"),
        ("лавка у окна", "Лавка у окна 3960 × 400 × 450 — металл"),
        ("Флутис", "MIRRA — перегородка и стекло флутис"),
        ("Город Здоровья", 'ООО "КЛИНИКА "ГОРОД ЗДОРОВЬЯ"'),
        ("труба 25x25x1,5", "Труба профильная 25×25×1.5"),
        ("труба 25х25", "Труба профильная 25×25×1.5"),
        ("фанера 12", "Фанера ФК 12 мм шлиф. 1525х1525"),
    ])
    def test_находит(self, query, title):
        assert matches(query, title)

    def test_все_слова_обязательны(self):
        assert not matches("фанера 18", "Фанера ФК 12 мм")

    def test_пустой_запрос(self):
        assert matches("  ", "что угодно")


@pytest.fixture
def db(conn):
    conn.execute("INSERT INTO customers (id, name, full_name) VALUES ('c-1','Сева Чайник', NULL)")
    conn.execute("INSERT INTO customers (id, name, full_name) VALUES ('c-2','КЛИНИКА \"ГОРОД ЗДОРОВЬЯ\"', NULL)")
    for oid, num, title, cust, brand in [
        ("o-1", "ORD-901", "Бар Temple — облицовка нержавейкой", "c-1", None),
        ("o-2", "ORD-902", "Клиника — замена обивки скамьи", "c-2", None),
        ("o-3", "ORD-903", "Кресло 02 пуф", None, "pbpb"),
    ]:
        conn.execute("INSERT INTO orders (id, number, title, status, customer_id, brand, archived) "
                     "VALUES (?,?,?,'draft',?,?,0)", (oid, num, title, cust, brand))
    textsearch.install(conn)
    return conn


def _find(conn, q):
    cond, params = textsearch.sql_match(q, ["o.title", "o.number", "o.brand", "c.name", "c.full_name"])
    return [r[0] for r in conn.execute(
        "SELECT o.number FROM orders o LEFT JOIN customers c ON c.id = o.customer_id WHERE "
        + cond + " ORDER BY o.number", params)]


class TestSql:
    @pytest.mark.parametrize("q,expected", [
        ("сева", ["ORD-901"]),                 # клиент строчными
        ("temple бар", ["ORD-901"]),           # слова в другом порядке
        ("город здоровья", ["ORD-902"]),       # клиент капсом
        ("кресло", ["ORD-903"]),
        ("pbpb", ["ORD-903"]),                 # бренд
        ("ord-902", ["ORD-902"]),
        ("нет такого", []),
    ])
    def test_заказы(self, db, q, expected):
        assert _find(db, q) == expected

    def test_null_поля_не_ломают(self, db):
        # у ORD-903 нет клиента — fnorm(NULL) обязан вернуть пусто, а не упасть
        assert _find(db, "пуф") == ["ORD-903"]
