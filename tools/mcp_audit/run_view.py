"""Стенд аудита MCP «глазами модели» (аудит 11.12.2026).

    python3 tools/mcp_audit/run_view.py cases.json [more.json ...] > out.jsonl

Отличие от run.py: пишет ровно тот текст, который получит модель (`str(exc)` ToolError —
так делает `MCPServer._handle_call_tool`), класс исхода, время и «пустоту» ответа.
Не-GET запросы (кроме close-preview, у него откат в бэкенде) перехватываются на httpx
и сверяются с /openapi.json — до backend не доходят. Мост документов — заглушка.

Класс исхода:
  ok          — данные получены;
  empty       — успех, но список/результат пуст;
  write_ok    — запись дошла до верного маршрута с валидным телом и перехвачена;
  write_bad   — запись ушла не туда или с телом не по схеме;
  validation  — аргументы отбиты схемой (модель видит текст pydantic);
  tool_error  — ToolError: модель видит текст;
  crash       — UnexpectedToolError: модель видит только «Error executing tool X».
"""
import asyncio
import importlib.util as iu
import json
import os
import re
import sys
import tempfile
import time

os.environ["FIRMA_TOKEN"] = open("/tmp/mcpaudit/token").read().strip()
os.environ["STATE_DIRECTORY"] = tempfile.mkdtemp(dir="/tmp/mcpaudit")
import httpx  # noqa: E402
import logging  # noqa: E402
logging.disable(logging.INFO)
from pydantic import ValidationError  # noqa: E402

sp = iu.spec_from_file_location("firma_mcp", os.environ.get("FIRMA_MCP_PATH", "/opt/ai-os/services/firma_mcp.py"))
m = iu.module_from_spec(sp)
sys.modules["firma_mcp"] = m
sp.loader.exec_module(m)
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError  # noqa: E402

OA = json.load(open("/tmp/mcpaudit/openapi.json"))
P, S = OA["paths"], OA["components"]["schemas"]
PASS = {"/api/finance/creditors/close-preview"}
LOG = []


def tmpl(path, method="get"):
    c = [t for t in P if re.match("^" + re.sub(r"\{[^}]+\}", "[^/]+", t) + "$", path)]
    c.sort(key=lambda t: (method.lower() not in P[t], t.count("{")))
    return c[0] if c else None


def props(schema):
    if "$ref" in schema:
        schema = S[schema["$ref"].split("/")[-1]]
    if "anyOf" in schema:
        for s in schema["anyOf"]:
            if s.get("$ref") or s.get("properties"):
                return props(s)
    return set(schema.get("properties", {})), set(schema.get("required", []))


orig = httpx.AsyncClient.request


async def req(self, method, url, *a, **k):
    path = str(url).split("?")[0]
    t = tmpl(path, method)
    issues = []
    if t is None or method.lower() not in P[t]:
        issues.append(f"NO ROUTE {method} {path}")
    else:
        op = P[t][method.lower()]
        qn = {p["name"] for p in op.get("parameters", []) if p["in"] == "query"}
        issues += [f"unknown query {q}" for q in (k.get("params") or {}) if q not in qn]
        body = k.get("json")
        if body is not None:
            sch = op.get("requestBody", {}).get("content", {}).get("application/json", {}).get("schema")
            if sch is None:
                issues.append("body sent, api takes none")
            elif isinstance(body, dict):
                pr, rq = props(sch)
                if pr:
                    if set(body) - pr:
                        issues.append(f"extra body {sorted(set(body) - pr)}")
                    if rq - set(body):
                        issues.append(f"missing {sorted(rq - set(body))}")
    LOG.append({"method": method, "path": path, "issues": issues})
    if method != "GET" and path not in PASS:
        return httpx.Response(418, json={"detail": "intercepted"},
                              request=httpx.Request(method, "http://x" + path))
    return await orig(self, method, url, *a, **k)


httpx.AsyncClient.request = req


async def bridge(request, *, timeout):
    LOG.append({"method": "BRIDGE", "path": json.dumps(request, ensure_ascii=False)[:160], "issues": []})
    raise ValueError("bridge intercepted")


m.call_private_bridge = bridge


def emptiness(data):
    """Число найденного, если ответ — список/поиск; None, если не понять."""
    if isinstance(data, list):
        return len(data)
    if isinstance(data, dict):
        for key in ("matches", "items", "rows", "transactions", "entries", "results"):
            if isinstance(data.get(key), list):
                return len(data[key])
    return None


async def run_case(name, args):
    LOG.clear()
    t0 = time.monotonic()
    rec = {"tool": name, "args": args}
    try:
        r = await m.server.call_tool(name, args)
        rec["seconds"] = round(time.monotonic() - t0, 2)
        text = "".join(getattr(c, "text", "") for c in getattr(r, "content", []) or [])
        rec["chars"] = len(text)
        try:
            payload = json.loads(text)
        except ValueError:
            payload = text
        data = payload.get("data", payload) if isinstance(payload, dict) else payload
        n = emptiness(data)
        rec["count"] = n
        rec["outcome"] = "empty" if n == 0 else "ok"
        rec["model_sees"] = text[:int(os.environ.get("VIEW_CHARS", 300))]
    except ToolError as exc:
        rec["seconds"] = round(time.monotonic() - t0, 2)
        rec["model_sees"] = str(exc)[:400]
        cause = exc.__cause__
        rec["cause"] = (type(cause).__name__ + ": " + str(cause))[:400] if cause else None
        if isinstance(exc, UnexpectedToolError):
            rec["outcome"] = "crash"
        elif isinstance(cause, ValidationError):
            rec["outcome"] = "validation"
        else:
            rec["outcome"] = "tool_error"
    writes = [x for x in LOG if x["method"] not in ("GET",)]
    if writes:
        rec["writes"] = writes
        if rec["outcome"] in ("crash", "tool_error") and all(not x["issues"] for x in writes) \
                and ("HTTP 418" in (rec.get("model_sees") or "") + (rec.get("cause") or "")
                     or "bridge intercepted" in (rec.get("model_sees") or "") + (rec.get("cause") or "")):
            rec["outcome"] = "write_ok"
        elif any(x["issues"] for x in writes):
            rec["outcome"] = "write_bad"
    rec["gets"] = [x["path"].replace("/api/", "") for x in LOG if x["method"] == "GET"]
    return rec


async def main():
    for f in sys.argv[1:]:
        for case in json.load(open(f)):
            name, args = case[0], case[1]
            rec = await run_case(name, args)
            rec["file"] = os.path.basename(f)
            if len(case) > 2:
                rec["note"] = case[2]
            print(json.dumps(rec, ensure_ascii=False, default=str), flush=True)


asyncio.run(main())
