"""Кейсы стенда из реальных поисков агентов: журнал firma-mcp → JSON для run_view.py.

    sudo /usr/bin/journalctl -u firma-mcp --since 2026-12-08 --no-pager -o json \\
        | python3 tools/mcp_audit/replay_from_journal.py > /tmp/mcpaudit/cases_replay.json

httpx пишет в журнал каждый GET к API с полной строкой запроса; rich переносит длинные строки,
поэтому запись склеивается из продолжений. Берутся поиски заказов, клиентов, прайсов и price_book —
те, где «пусто» значит «поиск промахнулся», а не «данных нет».
"""
import json
import re
import sys
import urllib.parse as up


def records(lines):
    cur = None
    for line in lines:
        msg = json.loads(line).get("MESSAGE")
        if not isinstance(msg, str):
            continue
        body = re.sub(r"^\[[^\]]*\]", "", msg)
        if re.match(r"^\s{0,25}(INFO|ERROR|WARNING|DEBUG)\s", body) or msg.startswith("INFO:"):
            if cur:
                yield cur
            cur = body
        elif cur:
            cur += "\n" + body
    if cur:
        yield cur


def main():
    seen, cases = set(), []
    for rec in records(sys.stdin):
        if "HTTP Request" not in rec:
            continue
        parts = [re.sub(r"\s+[a-z_]+\.py:\d+\s*$", "", x).strip() for x in rec.split("\n")]
        joined = "".join(p.replace("INFO", "", 1).replace("HTTP Request:", "").strip() if i == 0 else p
                         for i, p in enumerate(parts))
        m = re.search(r"GET\s*(http\S+?)\"HTTP", joined.replace(" ", ""))
        if not m:
            continue
        # Делим ещё закодированный URL: parse_qsl декодирует сам, повторный unquote до него
        # превратил бы «&», «+» и «%» внутри запроса в разметку строки.
        path, _, qs = m.group(1).split("/api/", 1)[-1].partition("?")
        path = up.unquote(path)
        q = dict(up.parse_qsl(qs))
        case = None
        if path == "orders" and "search" in q and q.get("archived") == "false":
            case = ["search_orders", {"query": q["search"]}]
        elif path == "customers" and "search" in q:
            case = ["search_reference", {"reference": "customers", "query": q["search"]}]
        elif path == "materials/search" and "q" in q:
            case = ["search_reference", {"reference": "materials", "query": q["q"]}]
        elif path == "price-book" and "search" in q:
            case = ["search_reference", {"reference": "price_book", "query": q["search"]}]
        if case and len(case[1]["query"].strip()) >= 2:
            key = json.dumps(case, ensure_ascii=False, sort_keys=True)
            if key not in seen:
                seen.add(key)
                cases.append(case)
    json.dump(cases, sys.stdout, ensure_ascii=False)


if __name__ == "__main__":
    main()
