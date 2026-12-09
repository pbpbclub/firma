import sys,os,re,json,asyncio,traceback
os.environ['FIRMA_TOKEN']=open('/tmp/mcpaudit/token').read().strip(); import tempfile; os.environ['STATE_DIRECTORY']=tempfile.mkdtemp(dir='/tmp/mcpaudit')
import importlib.util as iu, httpx
sp=iu.spec_from_file_location('firma_mcp','/opt/ai-os/services/firma_mcp.py'); m=iu.module_from_spec(sp); sys.modules['firma_mcp']=m; sp.loader.exec_module(m)
OA=json.load(open('/tmp/mcpaudit/openapi.json')); P=OA['paths']; S=OA['components']['schemas']
def tmpl(path,method='get'):
    c=[t for t in P if re.match('^'+re.sub(r'\{[^}]+\}','[^/]+',t)+'$',path)]
    c.sort(key=lambda t:(method.lower() not in P[t], t.count('{')))
    return c[0] if c else None
def props(schema):
    if '$ref' in schema: schema=S[schema['$ref'].split('/')[-1]]
    if 'anyOf' in schema:
        for s in schema['anyOf']:
            if s.get('$ref') or s.get('properties'): return props(s)
    return set(schema.get('properties',{})), set(schema.get('required',[])), schema.get('properties',{})
LOG=[]; PASS={'/api/finance/creditors/close-preview'}
orig=httpx.AsyncClient.request
async def req(self,method,url,*a,**k):
    path=str(url); full=path if path.startswith('/api') else path
    t=tmpl(path.split('?')[0],method); issues=[]
    if t is None or method.lower() not in P[t]: issues.append(f'NO ROUTE {method} {path}')
    else:
        op=P[t][method.lower()]
        qn={p['name'] for p in op.get('parameters',[]) if p['in']=='query'}
        for q in (k.get('params') or {}):
            if q not in qn: issues.append(f'unknown query {q} (api: {sorted(qn)})')
        if 'json' in k and k['json'] is not None:
            sch=op.get('requestBody',{}).get('content',{}).get('application/json',{}).get('schema')
            if sch is None: issues.append('body sent, api takes none')
            else:
                pr,req_,full=props(sch)
                if pr:
                    body=k['json'] if isinstance(k['json'],dict) else {}
                    extra=set(body)-pr; miss=req_-set(body)
                    if extra: issues.append(f'extra body {sorted(extra)}')
                    if miss: issues.append(f'missing required {sorted(miss)}')
                    for key in ('allocations','items','lines'):
                        if key in body and isinstance(body[key],list) and body[key] and key in pr:
                            it=full[key].get('items',{})
                            if it: 
                                ipr,ireq,_=props(it); ex=set(body[key][0])-ipr; mi=ireq-set(body[key][0])
                                if ex: issues.append(f'extra {key}[] {sorted(ex)}')
                                if mi: issues.append(f'missing {key}[] {sorted(mi)}')
    LOG.append((method,path,issues,k.get('json')))
    if method!='GET' and path not in PASS:
        return httpx.Response(418,json={'detail':'intercepted'},request=httpx.Request(method,'http://x'+path))
    return await orig(self,method,url,*a,**k)
httpx.AsyncClient.request=req
async def bridge(*a,**k):
    LOG.append(('BRIDGE',str(a)[:200],[],None)); raise ValueError('bridge intercepted')
m.call_private_bridge=bridge
_wo=m.write_once
async def wo(path,body,expected,**k):
    meth=k.get('method','POST'); t=tmpl('/api/'+path,meth)
    codes=sorted((P.get(t,{}).get(meth.lower(),{}).get('responses') or {}).keys()) if t else []
    ok=[c for c in codes if c.startswith('2')]
    # в LOG, а не print: вызов идёт внутри call_tool, до заголовка «## name» кейса
    LOG.append(('EXPECT',f'{meth} {path[:60]} tool={expected} api={ok}',[] if str(expected) in ok else ['MISMATCH'],None))
    return await _wo(path,body,expected,**k)
m.write_once=wo
CASES=json.load(open(sys.argv[1]))
async def main():
    for name,args in CASES:
        LOG.clear()
        try:
            r=await m.server.call_tool(name,args)
            txt=json.dumps(r,ensure_ascii=False,default=str)
            res=('ERR ' if '"isError": true' in txt or 'isError=True' in txt else 'OK ')+txt[:200]
        except Exception as e: res='EXC '+type(e).__name__+': '+str(e)[:200]+' || '+repr(e.__cause__)[:260]
        print(f'## {name} {json.dumps(args,ensure_ascii=False)[:120]}\n   {res}')
        for meth,p,iss,body in LOG:
            print(f'   {meth} {p[:90]}' + (f'  !! {iss}' if iss else ''))
asyncio.run(main())
