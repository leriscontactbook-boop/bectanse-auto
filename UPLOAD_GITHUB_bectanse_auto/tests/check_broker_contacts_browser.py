import os,sys,threading
from pathlib import Path
root=Path(__file__).resolve().parents[1];sys.path[:0]=[str(root),str(root/'tests')]
from test_broker_trial_deposits import Lab
from flask import session,redirect
from werkzeug.serving import make_server
from playwright.sync_api import sync_playwright
lab=Lab();code=lab.seed('deposit_pending',code='TEST-WHATSAPP')
c=lab.conn();c.run("UPDATE members SET telephone='+33612345678' WHERE code=:c",c=code);c.close()
@lab.app.get('/contact-test-login')
def login():
 session.update(admin_authenticated=True,broker_trial_csrf='browser-test');return redirect('/admin/essais-broker/affiliation')
server=make_server('127.0.0.1',0,lab.app,threaded=True);threading.Thread(target=server.serve_forever,daemon=True).start()
out=Path('/tmp/bct-whatsapp-browser');out.mkdir(exist_ok=True)
try:
 with sync_playwright() as p:
  browser=p.chromium.launch();page=browser.new_page(viewport={'width':1440,'height':1000});errors=[];page.on('pageerror',lambda e:errors.append(str(e)))
  base='http://127.0.0.1:'+str(server.server_port)
  page.goto(base+'/contact-test-login');page.get_by_role('button',name='Contacter sur WhatsApp',exact=True).click()
  page.get_by_text('Dépôt déclaré, contrôle en attente',exact=True).wait_for()
  assert 'Ne fais pas de second dépôt' in page.locator('#wa-message').input_value()
  page.locator('#wa-message').fill('Bonjour, ton dépôt est en cours de vérification. Message personnalisé & relu.')
  page.get_by_role('button',name='Préparer le contact',exact=True).click();page.locator('#wa-open').wait_for(state='visible')
  assert 'Message%20personnalis' in page.locator('#wa-open').get_attribute('href')
  assert page.locator('[data-contact-summary]').first.text_content().startswith('Dernier WhatsApp confirmé : Aucun')
  page.get_by_role('button',name='Confirmer : j’ai envoyé le message',exact=True).click()
  page.get_by_text('Envoi déclaré enregistré dans l’historique.',exact=True).wait_for()
  page.locator('#wa-close').click();page.reload()
  page.get_by_role('button',name='Contacter sur WhatsApp',exact=True).click();page.get_by_text('Dépôt déclaré, contrôle en attente',exact=True).wait_for()
  assert 'Dernier WhatsApp confirmé : Aucun' not in page.locator('#wa-last').inner_text()
  page.get_by_role('button',name='Préparer le contact',exact=True).click();page.get_by_text('Un contact date de moins de 24 h. Confirme que ce nouveau message est nécessaire.',exact=True).wait_for()
  for w in [1440,390,320]:
   page.set_viewport_size({'width':w,'height':950});assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
   assert page.locator('#wa-dialog').evaluate('(d)=>d.scrollWidth<=d.clientWidth')
   page.screenshot(path=str(out/('contact-'+str(w)+'.png')),full_page=True)
  page.locator('#wa-close').click();page.goto(base+'/admin/essais-broker')
  page.locator('[data-contact]').first.wait_for(state='attached')
  page.locator('details[data-case] > summary').click();page.get_by_role('button',name='Contacter sur WhatsApp',exact=True).click()
  page.get_by_text('Dépôt déclaré, contrôle en attente',exact=True).wait_for();assert not errors,errors
  print('CONTACT_BROWSER_PASSED: both pages; editable draft; explicit sent confirmation; persisted last contact; duplicate warning; mobile 390/320; no JS errors')
  browser.close()
finally:server.shutdown();lab.close()
