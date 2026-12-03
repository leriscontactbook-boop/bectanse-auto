import os,sys,threading,json
from pathlib import Path
if not os.environ.get('BROKER_TRIAL_TEST_DB','').startswith('bct_deposit_audit'):
 raise SystemExit('Set BROKER_TRIAL_TEST_DB to a dedicated local test database')
root=Path(__file__).resolve().parents[1]
output=Path(os.environ.get('BROKER_TRIAL_TEST_OUTPUT','/tmp/broker-trial-browser'));output.mkdir(parents=True,exist_ok=True)
sys.path[:0]=[str(root),str(root/'tests')]
from test_broker_trial_deposits import Lab
from flask import session,redirect
from werkzeug.serving import make_server
from playwright.sync_api import sync_playwright
lab=Lab()
for state in ['deposit_ready','deposit_pending','deposit_correction','referral_pending','invited','referral_correction','expired','revoked','rejected']:
 lab.seed(state,code='TEST-'+state)
@lab.app.get('/test-login')
def login():
 session.update(admin_authenticated=True,broker_trial_csrf='browser-test');return redirect('/admin/essais-broker')
server=make_server('127.0.0.1',0,lab.app,threaded=True);threading.Thread(target=server.serve_forever,daemon=True).start()
results=[]
try:
 with sync_playwright() as p:
  browser=p.chromium.launch()
  page=browser.new_page(viewport={'width':1440,'height':1000});page.set_default_timeout(10000);errors=[];page.on('pageerror',lambda e:errors.append(str(e)))
  page.goto('http://127.0.0.1:'+str(server.server_port)+'/test-login');page.locator('[data-metric=deposit]').wait_for()
  for state in ['deposit_ready','deposit_pending','deposit_correction']:
   page.locator('[data-filter=all]').click();page.locator('#search').fill('TEST-'+state)
   card=page.locator('.dossier').filter(has_text='TEST-'+state);card.locator('[data-open-deposit]').click()
   form=card.locator('[data-review=activate]');assert form.is_visible()
   for checkbox in form.locator('input[type=checkbox]').all():checkbox.check()
   form.locator('[name=deposit_reference]').fill('BROWSER-'+state);form.locator('[name=amount]').fill('350')
   form.locator('button[type=submit]').click();page.locator('#confirm-dialog[open]').wait_for()
   assert '350.00 EUR' in page.locator('#confirm-copy').inner_text()
   page.locator('#confirm-submit').click();page.wait_for_function("document.querySelector('.dossier .tag')?.textContent==='15 jours actifs'")
   assert card.locator('[data-open-deposit]').count()==0
   results.append({'state':state,'activation':'passed'})
  for state in ['invited','referral_pending','referral_correction','expired','revoked','rejected']:
   page.locator('[data-filter=all]').click();page.locator('#search').fill('TEST-'+state)
   card=page.locator('.dossier').filter(has_text='TEST-'+state);card.wait_for()
   card.locator('summary').first.click();assert card.locator('[data-review=activate]').count()==0
   results.append({'state':state,'activation_blocked':'passed'})
  lab.seed('deposit_ready',code='TEST-MOBILE')
  page.locator('[data-filter=deposit]').click();page.locator('#search').fill('TEST-MOBILE')
  card=page.locator('.dossier').filter(has_text='TEST-MOBILE');card.locator('[data-open-deposit]').click()
  page.screenshot(path=str(output/'desktop.png'),full_page=True)
  for width in [390,320]:
   page.set_viewport_size({'width':width,'height':844});page.wait_for_timeout(200)
   assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'),page.evaluate('[document.documentElement.scrollWidth,innerWidth]')
   assert card.locator('[data-review=activate]').is_visible()
   page.screenshot(path=str(output/('mobile-'+str(width)+'.png')),full_page=True)
  assert not errors,errors
  browser.close()
 print('BROWSER_RESULTS',json.dumps(results));print('Mobile 390/320: no overflow; JS errors: 0')
finally:server.shutdown();lab.close()
