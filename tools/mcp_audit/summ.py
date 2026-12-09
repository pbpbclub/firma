import re,sys
for b in ('\n'+open(sys.argv[1]).read()).split('\n## ')[1:]:
    lines=b.split('\n'); res=lines[1]
    flags=[l.strip()[:300] for l in lines[2:] if '!!' in l]
    if res.strip().startswith('OK') and not flags: continue
    m=re.search(r"text='(.*?)'|\"text\": \"(.*?)\"",res)
    t=(m.group(1) or m.group(2)) if m else res
    if re.search(r'\bHTTP 418\b|intercepted',t) and not flags: continue
    print('##',lines[0][:100]); print('   ',t[:240]); [print('   ',f) for f in flags]
