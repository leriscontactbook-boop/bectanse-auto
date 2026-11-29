"""Exercise deployed signup code in a disposable schema, with all email transport captured."""
import os,sys,json,re,uuid,hashlib,io,urllib.request,smtplib
from pathlib import Path
from urllib.parse import urlparse
os.environ['BECTANSE_SKIP_STARTUP']='1'
os.environ['MARKET_AGENT_RUN_ON_STARTUP']='false'
sys.path.insert(0,'/app');test_root=os.environ.get('CAMPAIGN_TEST_ROOT','/app');sys.path.insert(0,test_root);os.chdir(test_root)
import pg8000.native
OriginalConnection=pg8000.native.Connection
u=urlparse(os.environ['DATABASE_URL'])
params=dict(user=u.username,password=u.password,host=u.hostname,port=u.port or 5432,database=u.path.lstrip('/'),ssl_context=True)
admin=OriginalConnection(**params)
schema='qa_signup_'+uuid.uuid4().hex[:12]
q=lambda x:'"'+x.replace('"','""')+'"'
results=[];outbound=[];mail_fail=False
class FakeResponse(io.BytesIO):
 status=201;status_code=201;ok=True
 def __init__(self):super().__init__(b'{"messageId":"qa-captured","ok":true,"id":1}')
 def json(self):return {'messageId':'qa-captured','ok':True,'id':1}
 def raise_for_status(self):pass
 def getcode(self):return 201

def capture(url,*args,**kwargs):
 target=getattr(url,'full_url',str(url)); data=getattr(url,'data',None) or kwargs.get('data') or kwargs.get('json')
 if isinstance(data,(bytes,str)):
  try:data=json.loads(data)
  except Exception:data={}
 outbound.append({'url':target,'data':data})
 if mail_fail:raise OSError('QA delivery failure')
 return FakeResponse()
urllib.request.urlopen=capture
import requests
requests.sessions.Session.request=lambda self,method,url,**kw:capture(url,**kw)
smtplib.SMTP=lambda *a,**k:(_ for _ in ()).throw(RuntimeError('QA SMTP disabled'))
smtplib.SMTP_SSL=smtplib.SMTP
try:
 admin.run('CREATE SCHEMA '+q(schema))
 tables=admin.run("SELECT tablename FROM pg_tables WHERE schemaname='public'")
 for (table,) in tables:
  admin.run('CREATE TABLE '+q(schema)+'.'+q(table)+' (LIKE public.'+q(table)+' INCLUDING ALL)')
 # Give cloned serial defaults their own sequences; never increment production sequences.
 serials=admin.run("SELECT table_name,column_name,column_default FROM information_schema.columns WHERE table_schema=:s AND column_default LIKE 'nextval(%'",s=schema)
 for table,col,default in serials:
  seq=table+'_'+col+'_qa_seq'
  admin.run('CREATE SEQUENCE '+q(schema)+'.'+q(seq))
  admin.run('ALTER TABLE '+q(schema)+'.'+q(table)+' ALTER COLUMN '+q(col)+" SET DEFAULT nextval('"+q(schema)+'.'+q(seq)+"'::regclass)")
 class IsolatedConnection(OriginalConnection):
  def __init__(self,*a,**kw):
   super().__init__(*a,**kw)
   super().run('SET search_path TO '+q(schema))
   super().run("SET statement_timeout='10s'")
  def run(self,sql,*a,**kw):
   if re.search(r'\bpublic\s*\.',sql,re.I):raise RuntimeError('QA blocks explicitly public SQL')
   return super().run(sql,*a,**kw)
 pg8000.native.Connection=IsolatedConnection
 import app as mod
 mod.app.config['TESTING']=True
 c=mod.get_conn()
 from campaign_signup import ensure_schema
 ensure_schema(c)
 c.run("INSERT INTO broker_discovery_links(id,label,created_by,is_campaign) VALUES('campaign-accesgratuit','QA campaign','qa',TRUE)")
 origin='https://acces.bectanse-academie.com';headers={'Origin':origin,'Sec-Fetch-Site':'same-origin'}
 client=mod.app.test_client()
 def check(label,ok,**detail):
  results.append({'test':label,'passed':bool(ok),**detail})
  if not ok:raise AssertionError(label+': '+str(detail))
 def get(path,cl=client,**kw):return cl.get(path,base_url=origin,**kw)
 def post(path,data,cl=client,**kw):
  if path=='/decouverte/commencer' and data.get('consent')=='yes':data={'telephone':'06 12 34 56 78','phone_country':'FR',**data}
  return cl.post(path,data=data,base_url=origin,headers=headers,**kw)
 def csrf(r):return re.search(r'name="csrf" value="([^"]+)"',r.text).group(1)
 def verification_url():
  emails=[x for x in outbound if isinstance(x['data'],dict) and '/explorer/confirmer/' in (x['data'].get('htmlContent') or x['data'].get('html',''))]
  check('confirmation_email_generated',bool(emails))
  return re.search(r'https://[^/]+/explorer/confirmer/[A-Za-z0-9_-]+',(emails[-1]['data'].get('htmlContent') or emails[-1]['data'].get('html',''))).group(0)


 from concurrent.futures import ThreadPoolExecutor
 import time,statistics
 def signup(i):
  cl=mod.app.test_client();start=time.monotonic()
  r=cl.post('/',data={'code':'BCT-DEMO2026','demo_prenom':'QA','demo_nom':'Load','demo_email':'qa-load-'+str(i)+'@example.invalid','demo_consent':'yes','telephone':'0612345678','phone_country':'FR'},base_url=origin,headers={**headers,'X-Forwarded-For':'192.0.2.'+str(i+1)})
  return r.status_code,time.monotonic()-start
 start=time.monotonic()
 with ThreadPoolExecutor(max_workers=4) as pool:values=list(pool.map(signup,range(40)))
 elapsed=time.monotonic()-start
 check('bounded_40_requests_four_concurrent',all(x[0]==200 for x in values))
 check('all_confirmations_durable',c.run("SELECT COUNT(*) FROM campaign_mail_outbox WHERE kind='verification'")[0][0]==40)
 check('no_provider_calls_in_request_path',not outbound)
 print('QA_LOAD '+json.dumps({'requests':40,'concurrency':4,'elapsed_seconds':round(elapsed,2),'median_seconds':round(statistics.median(x[1] for x in values),3),'p95_seconds':round(sorted(x[1] for x in values)[37],3)}))
 print('QA_RESULT '+json.dumps({'tests':results,'passed':len(results)}));c.close()
except Exception:
 print('QA_PARTIAL '+json.dumps(results));print('QA_OUTBOUND '+json.dumps([{'url':x['url'],'keys':list(x['data']) if isinstance(x['data'],dict) else str(type(x['data']))} for x in outbound]));raise
finally:
 pg8000.native.Connection=OriginalConnection
 admin.run('DROP SCHEMA '+q(schema)+' CASCADE');admin.close()
 print('QA_SCHEMA_REMOVED')
