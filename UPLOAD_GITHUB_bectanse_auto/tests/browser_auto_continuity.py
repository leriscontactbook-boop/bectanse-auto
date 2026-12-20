from playwright.sync_api import sync_playwright
from pathlib import Path
from jinja2 import Environment,FileSystemLoader
import time,urllib.parse
html=Environment(loader=FileSystemLoader('templates')).get_template('admin_copy.html').render(csrf='sandbox',preview=False)
with sync_playwright() as pw:
 b=pw.chromium.launch(headless=True)
 page=b.new_page(viewport=dict(width=390,height=844))
 page.set_default_timeout(2500)
 page.on('pageerror',lambda error:print(str(error)[:160]))
 mode=['ok']
 def route(r):
  p=urllib.parse.urlparse(r.request.url).path
  if p.startswith('/static/') and Path(p[1:]).is_file():return r.fulfill(path=p[1:])
  if p=='/':return r.fulfill(body=html,content_type='text/html')
  if p!='/admin/api/copy-trading':return r.abort()
  if mode[0]=='503':return r.fulfill(status=503,body='error')
  if mode[0]=='lost':return r.abort()
  item=dict(code='sample',account_id=1,name='Example',settings=dict(lots=1),statistics=dict(balance=321,currency='EUR',observed_at='2026-12-20T14:00:00Z',fresh=True),open_positions=2,positions=[{},{}],onboarding=dict(connected=True,activation_confirmed=True,execution_enabled=True,copy_requested=True))
  if mode[0]=='partial':item.update(statistics={},positions=[],open_positions=None)
  r.fulfill(json=dict(ok=True,total=1,followers=[item],events=[],master=dict(alias='Source',login='1234'),snapshot_at=time.time()))
 page.route('**/*',route)
 page.goto('https://local.test/')
 for m in ['ok','503','lost','partial','ok']:
  mode[0]=m
  if m!='ok' or page.locator('#updated').inner_text():page.locator('#refresh').evaluate('e=>e.click()')
  page.wait_for_function('!document.querySelector("#refresh").disabled')
  rows=page.locator('#accounts').inner_text()
  print(m,page.locator('#updated').inner_text(),page.evaluate('document.documentElement.scrollWidth'))
  assert '321' in rows and 'Source' in rows and 'Example' in rows
  assert ('interrompue' in page.locator('#updated').inner_text())==(m in ('503','lost'))
 b.close()
