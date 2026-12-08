import re,time,json,hmac,hashlib,base64
s=re.search(r'^FIRMA_SECRET_KEY=(.+)$',open('/opt/firma/backend/.env').read(),re.M).group(1).strip()
b=lambda x: base64.urlsafe_b64encode(x).rstrip(b'=').decode()
h=b(json.dumps({"alg":"HS256","typ":"JWT"}).encode()); p=b(json.dumps({"sub":"yuranek@pbpb.club","exp":int(time.time())+86400}).encode())
print(h+'.'+p+'.'+b(hmac.new(s.encode(),(h+'.'+p).encode(),hashlib.sha256).digest()))
