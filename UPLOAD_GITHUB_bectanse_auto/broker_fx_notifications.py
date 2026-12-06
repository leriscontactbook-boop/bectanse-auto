"""Durable FX Telegram alerts. Baseline is silent; uncertain sends are never retried."""
import json
import os
import requests
from urllib.parse import quote
from broker_trial import transaction, row_dict

DDL=(
"""CREATE TABLE IF NOT EXISTS broker_fx_notification_baseline (id INTEGER PRIMARY KEY CHECK(id=1),created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""",
"""CREATE TABLE IF NOT EXISTS broker_fx_seen (trader_id TEXT PRIMARY KEY,name TEXT NOT NULL,deposit_seen BOOLEAN NOT NULL,deposit_count INTEGER,updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""",
"""CREATE TABLE IF NOT EXISTS broker_fx_notifications (id BIGSERIAL PRIMARY KEY,event_key TEXT NOT NULL UNIQUE,kind TEXT NOT NULL,name TEXT NOT NULL,trader_id TEXT NOT NULL,details JSONB NOT NULL,status TEXT NOT NULL DEFAULT 'pending',created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),sent_at TIMESTAMPTZ,message_id TEXT,error TEXT NOT NULL DEFAULT '')""",
)

def ensure_schema(c):
    for sql in DDL:c.run(sql)
    from broker_fx_commissions import ensure_schema as ensure_commissions
    ensure_commissions(c)


def observe(c,rows):
    # Caller holds the FX sync advisory lock and a transaction on a complete API snapshot.
    baseline=bool(c.run('SELECT 1 FROM broker_fx_notification_baseline WHERE id=1'))
    for r in rows:
        old=row_dict(c,'SELECT * FROM broker_fx_seen WHERE trader_id=:id FOR UPDATE',id=r['trader_id'])
        count=r.get('deposit_count')
        try:positive=float(r.get('first_deposit') or 0)>0
        except (ValueError,TypeError):positive=False
        seen=positive or (count or 0)>0
        events=[]
        if baseline:
            if not old:events.append(('registration','registration'))
            if seen and (not old or not old['deposit_seen'] or (count is not None and old['deposit_count'] is not None and count>old['deposit_count'])):
                events.append(('deposit','deposit:'+str(count) if count is not None else 'deposit:first'))
        for kind,suffix in events:
            details={'first_deposit':r.get('first_deposit'),'currency':r.get('currency'),'deposit_count':count}
            c.run("""INSERT INTO broker_fx_notifications(event_key,kind,name,trader_id,details)
                VALUES(:key,:kind,:name,:trader,CAST(:details AS JSONB)) ON CONFLICT(event_key) DO NOTHING""",
                key=r['trader_id']+':'+suffix,kind=kind,name=r['name'],trader=r['trader_id'],details=json.dumps(details))
        high_count=max(count or 0,(old or {}).get('deposit_count') or 0) if count is not None or (old or {}).get('deposit_count') is not None else None
        c.run("""INSERT INTO broker_fx_seen(trader_id,name,deposit_seen,deposit_count) VALUES(:id,:name,:seen,:count)
            ON CONFLICT(trader_id) DO UPDATE SET name=EXCLUDED.name,deposit_seen=EXCLUDED.deposit_seen,deposit_count=EXCLUDED.deposit_count,updated_at=NOW()""",
            id=r['trader_id'],name=r['name'],seen=seen or bool(old and old['deposit_seen']),count=high_count)
    c.run('INSERT INTO broker_fx_notification_baseline(id) VALUES(1) ON CONFLICT DO NOTHING')


def message(job):
    if job['kind']=='commission':
        d=job['details']
        return ('Nouvelle commission enregistrée — FX affiliation\n\n'
            +'Client : '+job['name']+'\nCompte broker : '+job['trader_id']
            +'\nMontant de votre part : '+d['amount']+' (devise non fournie par l’API)'
            +'\nType : '+d['type']+'\nDate FX : '+d['date']
            +'\nRéférence : '+d['commission_id']
            +'\n\nCommission présente dans le relevé FX. Son versement est distinct.')
    d=job['details'];text=('Nouvelle inscription — FX affiliation' if job['kind']=='registration' else 'Nouveau dépôt détecté — FX affiliation')
    text+='\nNom et prénom : '+job['name']+'\nCompte broker : '+job['trader_id']
    if job['kind']=='deposit':
        text+='\nNombre de dépôts remonté : '+str(d.get('deposit_count') if d.get('deposit_count') is not None else 'non fourni')
        text+='\nPremier dépôt du compte : '+str(d.get('first_deposit') if d.get('first_deposit') is not None else 'non fourni')+' '+(d.get('currency') or '(devise non fournie)')
        text+='\nCe montant est celui du premier dépôt, pas nécessairement du nouveau dépôt. Vérifie la transaction et les 350 EUR avant toute activation. Validation manuelle conservée.'
    else:text+='\nInscription présente dans notre liste affiliée. Aucun accès activé automatiquement.'
    return text


def registration_contact(c,job):
    """Only a unique, current FX match may supply a recipient; never guess a phone."""
    if job['kind']!='registration':return None,''
    from broker_affiliation import name_key,trial_name
    from broker_contacts import phone_number
    from broker_trial import TrialError
    rows=c.run("""SELECT t.*,m.nom AS bct_name,m.telephone AS member_phone,
        f.trader_id,f.verdict,f.paused,f.details AS fx_details
        FROM broker_trials t JOIN members m ON m.code=t.member_code
        LEFT JOIN broker_affiliation_cases f ON f.trial_id=t.id""")
    columns=[x['name'] for x in c.columns]
    candidates=[dict(zip(columns,r)) for r in rows]
    candidates=[t for t in candidates if trial_name(t)==name_key(job['name'])]
    seen=c.run('SELECT name FROM broker_fx_seen')
    if len(candidates)!=1 or sum(name_key(r[0])==name_key(job['name']) for r in seen)!=1:
        return None,'WhatsApp indisponible : correspondance client absente ou ambiguë.'
    t=candidates[0]
    if t['trader_id']!=job['trader_id'] or t['paused'] or t['verdict'] not in ('deposit_waiting','deposit_review','deposit_observed') or t['status'] in ('revoked','rejected','expired'):
        return None,'WhatsApp indisponible : rattachement à contrôler dans le dossier.'
    try:phone=phone_number(t.get('phone') or t.get('member_phone'))
    except TrialError:return None,'WhatsApp indisponible : numéro international manquant ou invalide.'
    d=t.get('fx_details') or {}
    deposited=d.get('deposit_seen') or (d.get('amount_cents') or 0)>0 or (d.get('deposit_count') or 0)>0
    text='Bonjour '+job['name']+',\n\nTon inscription chez Bullwaves est bien retrouvée et ton compte est rattaché à notre affiliation. '
    if t['status']=='active':
        text+='Ton accès à l’essai est actif. As-tu besoin d’aide pour retrouver ton espace ?'
    elif deposited or t['status'] in ('deposit_pending','deposit_correction'):
        text+='Ton dépôt est en cours de vérification par notre équipe avant l’activation de l’essai. Ne fais pas de second dépôt. Es-tu disponible si nous avons besoin d’une précision ?'
    else:
        text+='Il reste l’étape du dépôt pour poursuivre ton essai : un dépôt unique d’au moins 350 € chez le broker, puis sa validation par notre équipe. Si tu as déjà déposé, ne refais pas de dépôt : indique-le-nous pour vérification. Es-tu disponible ? Nous pouvons t’accompagner dans cette étape.'
    text+='\n\nL’équipe Bectanse Académie'
    return 'https://wa.me/'+phone+'?text='+quote(text,safe=''),'WhatsApp : message prérempli, à relire avant envoi. Le clic ne confirme pas un contact effectué.'


def send_once(text,chat_id,whatsapp_url=None):
    token=os.environ.get('BOT_TOKEN')
    if not token or not chat_id:return {'status':'failed','error':'telegram_not_configured'}
    keyboard=[[{'text':'Ouvrir FX affiliation','url':'https://partner.fxaffiliation.com/inscriptions?preset=ytd'}]]
    if whatsapp_url:keyboard.append([{'text':'Contacter sur WhatsApp','url':whatsapp_url}])
    try:
        response=requests.post('https://api.telegram.org/bot'+token+'/sendMessage',json={'chat_id':str(chat_id),'text':text,'reply_markup':{'inline_keyboard':keyboard}},timeout=15)
        result=response.json()
        if result.get('ok') is True:return {'status':'sent','message_id':str(result['result']['message_id'])}
        return {'status':'failed','error':'telegram_rejected'}
    except Exception:
        return {'status':'uncertain','error':'delivery_uncertain'}


def dispatch(get_conn,chat_id,sender=send_once,limit=20):
    if not chat_id:return 0
    sent=0
    for _ in range(limit):
        with transaction(get_conn) as c:
            if c.run('SELECT mode FROM broker_affiliation_settings WHERE id=1')[0][0]!='observe':break
            job=row_dict(c,"""UPDATE broker_fx_notifications SET status='sending' WHERE id=(SELECT id FROM broker_fx_notifications WHERE status='pending' ORDER BY id FOR UPDATE SKIP LOCKED LIMIT 1) RETURNING *""")
            if job:
                whatsapp_url,contact_note=registration_contact(c,job)
        if not job:break
        # Claim is committed before the network call. No automatic replay after crash/timeout.
        text=message(job)+('\n'+contact_note if contact_note else '')
        try:
            result=sender(text,chat_id,whatsapp_url=whatsapp_url) if whatsapp_url else sender(text,chat_id)
        except Exception:result={'status':'uncertain','error':'delivery_uncertain'}
        with transaction(get_conn) as c:
            c.run("""UPDATE broker_fx_notifications SET status=:status,error=:error,message_id=:mid,sent_at=CASE WHEN :status='sent' THEN NOW() ELSE NULL END WHERE id=:id""",status=result['status'],error=result.get('error',''),mid=result.get('message_id'),id=job['id'])
        sent+=result['status']=='sent'
    return sent
