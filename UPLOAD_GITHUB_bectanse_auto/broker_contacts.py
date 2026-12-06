"""Human-operated WhatsApp drafts. No API sending and no inferred delivery."""
import re
import uuid
from datetime import datetime, timezone
from urllib.parse import quote
from broker_trial import transaction, row_dict, TrialError, utc, BROKER_URL

DDL=("""CREATE TABLE IF NOT EXISTS broker_trial_contacts (
 id TEXT PRIMARY KEY,trial_id TEXT NOT NULL REFERENCES broker_trials(id),actor TEXT NOT NULL,
 stage TEXT NOT NULL,phone TEXT NOT NULL,message TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'prepared' CHECK(status IN ('prepared','sent','cancelled')),
 prepared_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),expires_at TIMESTAMPTZ NOT NULL DEFAULT NOW()+INTERVAL '15 minutes',
 sent_at TIMESTAMPTZ,UNIQUE(id,trial_id))""",
"""CREATE INDEX IF NOT EXISTS broker_trial_contacts_history ON broker_trial_contacts(trial_id,prepared_at DESC)""")


def ensure_schema(c):
    for sql in DDL:c.run(sql)


def phone_number(value):
    value=str(value or '').strip()
    if not re.fullmatch(r'[+0-9().\s-]+',value):raise TrialError('Renseigne un numéro international avec son indicatif, par exemple +33612345678.',400)
    digits=re.sub(r'\D','',value)
    if value.startswith('00'):digits=digits[2:]
    elif not value.startswith('+'):raise TrialError('Ajoute l’indicatif international du client (+33, +32…).',400)
    if not re.fullmatch(r'[1-9][0-9]{7,14}',digits):raise TrialError('Numéro international invalide.',400)
    return digits


def stage_for(t,f):
    state=t['status']
    details=(f or {}).get('details') or {}
    if state in ('deposit_ready','deposit_pending','deposit_correction') and (details.get('deposit_seen') or (details.get('amount_cents') or 0)>0 or (details.get('deposit_count') or 0)>0):return 'deposit_detected'
    return state


# Keep each paragraph separated by a blank line through JSON and URL encoding.
REGISTRATION_MESSAGE = """Hello {first_name} 👋 Comment vas-tu ?

Ton inscription a bien été validée et ton compte est confirmé et rattaché.

Bienvenue à la BECTANSE ACADÉMIE ! 🎉

*Il ne te reste plus qu’à effectuer ton inscription pour créer ton compte de trading pour que nous puissions finaliser l’activation de ton accès.*

👉 https://go.bullwaves.com/visit/?bta=35465&brand=bullwaves&afp=leris

🎁 Il reste seulement *7 jours pour profiter d’un mois entier d’accès offert*, au lieu des *500 € d’abonnement habituels*.

L’offre se termine ce *dimanche 13 décembre à 23 h 59*.

Tu pourras profiter de nos signaux, de notre robot de trading automatique, de nos formations, de nos outils et de notre application privée, avec notre accompagnement. 🤝

*L’abonnement est offert pendant un mois.*

Ton dépôt concerne ton propre compte de trading : *il ne s’agit pas de frais d’abonnement*.

Clique sur le lien pour effectuer ton inscription, puis réponds-nous ici une fois que c’est fait afin que nous puissions vérifier et finaliser ton accès.

Si tu rencontres une difficulté pour le dépôt, écris-nous directement : on est là pour t’aider. Si tu le souhaites, on peut aussi organiser un appel 😊"""

DEPOSIT_MESSAGE = """Hello {first_name} 👋 Comment vas-tu ?

Ton inscription a bien été validée et ton compte est confirmé et rattaché à notre partenaire broker.

Bienvenue à la BECTANSE ACADÉMIE ! 🎉

*Il ne te reste plus qu’à effectuer ton premier dépôt sur ton compte de trading pour que nous puissions finaliser l’activation de ton accès.*

🎁 Il reste seulement *7 jours pour profiter d’un mois entier d’accès offert*, au lieu des *500 € d’abonnement habituels*.

L’offre se termine ce *dimanche 13 décembre inclus*.

Tu pourras profiter de nos signaux, de notre robot de trading automatique, de nos formations, de nos outils et de notre application privée, avec notre accompagnement. 🤝

*L’abonnement est offert pendant un mois.*

Ton dépôt concerne ton propre compte de trading : *il ne s’agit pas de frais d’abonnement*.

👉 Connecte-toi à ton espace chez le broker pour effectuer ton premier dépôt, puis réponds-nous ici une fois que c’est fait afin que nous puissions vérifier et finaliser ton accès.

https://portal.bullwaves.com/login

Si tu rencontres une difficulté pour le dépôt, écris-nous directement : on est là pour t’aider et répondre à tes questions. Si tu le souhaites, on peut aussi organiser un appel 😊"""


DEPOSIT_DETECTED_MESSAGE = """Hello {first_name} 👋 Comment vas-tu ?

Bonne nouvelle : *un dépôt a bien été détecté sur ton compte chez notre partenaire broker.* 😊

*Notre équipe doit encore vérifier le montant et la transaction avant de finaliser l’activation de ton accès à la BECTANSE ACADÉMIE.*

*Tu n’as pas besoin d’effectuer un nouveau dépôt pendant cette vérification.*

🎁 Pour rappel, notre offre spéciale te permet de profiter d’*un mois entier d’accès offert*, au lieu des *500 € d’abonnement habituels*. L’offre se termine le *dimanche 13 décembre à 23 h 59*.

Tu pourras profiter de nos signaux, de notre robot de trading automatique, de nos formations, de nos outils et de notre application privée, avec notre accompagnement. 🤝

*L’abonnement est offert pendant un mois.* Ton dépôt concerne ton propre compte de trading : *il ne s’agit pas de frais d’abonnement*.

Nous te confirmerons ici dès que la vérification sera terminée. Si nous avons besoin d’un justificatif ou d’une précision, nous te contacterons directement.

Si tu as des questions, réponds-nous ici : on est là pour t’aider. 😊"""


def whatsapp_url(phone, message):
    # Open Web directly: the wa.me redirect can replace supplementary Unicode emojis.
    # Encode the complete string once, including blank lines and URL ampersands.
    return 'https://web.whatsapp.com/send?phone=' + phone + '&text=' + quote(message, safe='', encoding='utf-8', errors='strict')


def draft(t,f,origin):
    stage=stage_for(t,f)
    if stage in ('invited', 'referral_pending', 'deposit_ready', 'deposit_pending', 'deposit_correction', 'deposit_detected'):
        first_name=(t.get('first_name') or t.get('member_first_name') or '').strip()
        if not first_name:
            first_name=((t.get('nom') or '').strip().split() or [''])[0]
        if stage=='deposit_detected':
            template,label=DEPOSIT_DETECTED_MESSAGE,'Dépôt détecté, contrôle manuel en attente'
        elif stage in ('deposit_ready','deposit_pending','deposit_correction'):
            template,label=DEPOSIT_MESSAGE,'Dépôt en attente'
        else:
            template,label=REGISTRATION_MESSAGE,'Rattachement à vérifier'
        return stage,label,template.format(first_name=first_name)
    texts={
      'referral_correction':('Informations du compte à préciser','Nous avons besoin d’une précision sur ton compte broker. Consulte le retour de l’équipe dans ton parcours BCT. N’effectue pas de dépôt avant confirmation du rattachement.'),
      'active':('Accès actif','Ton accès offert est actif. As-tu pu te connecter et retrouver les contenus de l’Académie ? Dis-nous si tu as besoin d’aide.'),
      'expired':('Essai terminé','Ton essai est terminé. Souhaites-tu faire le point sur ton expérience ou obtenir de l’aide sur les possibilités de poursuivre ? Aucun renouvellement automatique n’est déclenché.'),
      'revoked':('Accès interrompu','Ton accès offert a été interrompu. Consulte le retour de l’équipe dans ton parcours BCT et réponds-nous si tu souhaites une clarification.'),
      'rejected':('Dossier clôturé','Ta demande d’essai a été clôturée. Consulte le retour de l’équipe dans ton parcours BCT. Nous restons disponibles pour clarifier la situation.'),
    }
    label,message=texts[stage]
    name=(t.get('nom') or '').strip()
    link=('Créer mon compte Bullwaves via le lien partenaire :\n'+BROKER_URL) if stage=='invited' else ('Mon parcours BCT :\n'+origin+'/offre-decouverte')
    return stage,label,'Bonjour'+(' '+name if name else '')+',\n\n'+message+'\n\n'+link+'\n\nL’équipe Bectanse Académie'


class ContactService:
    def __init__(self,get_conn,origin):self.get_conn,self.origin=get_conn,origin
    def trial(self,c,tid,lock=False):
        t=row_dict(c,'SELECT t.*,m.nom,m.first_name AS member_first_name,m.telephone AS member_phone FROM broker_trials t JOIN members m ON m.code=t.member_code WHERE t.id=:id'+(' FOR UPDATE OF t' if lock else ''),id=tid)
        if not t:raise TrialError('Dossier introuvable',404)
        f=row_dict(c,'SELECT * FROM broker_affiliation_cases WHERE trial_id=:id',id=tid)
        return t,f
    def summary(self,c,ids):
        if not isinstance(ids,list) or len(ids)>200 or any(not isinstance(i,str) or len(i)>80 for i in ids):raise TrialError('Liste invalide',400)
        rows=c.run("""SELECT t.id,
          (SELECT max(sent_at) FROM broker_trial_contacts w WHERE w.trial_id=t.id AND w.status='sent'),
          (SELECT max(prepared_at) FROM broker_trial_contacts w WHERE w.trial_id=t.id AND w.status='prepared'),
          GREATEST((SELECT max(sent_at) FROM broker_trial_outbox o WHERE o.trial_id=t.id AND o.channel='email' AND o.status='sent'),
          (SELECT max(sent_at) FROM broker_affiliation_mail a WHERE a.trial_id=t.id AND a.status='sent'))
          FROM broker_trials t WHERE t.id=ANY(:ids)""",ids=ids)
        return {r[0]:dict(sent_at=r[1],prepared_at=r[2],email_at=r[3]) for r in rows}
    def context(self,tid):
        c=self.get_conn()
        try:
            t,f=self.trial(c,tid);stage,label,message=draft(t,f,self.origin)
            history=c.run('SELECT id,actor,status,prepared_at,sent_at,phone,message,expires_at FROM broker_trial_contacts WHERE trial_id=:id ORDER BY prepared_at DESC LIMIT 10',id=tid)
            return dict(name=t['nom'],version=t['version'],stage=stage,label=label,message=message,
                phone=t.get('phone') or t.get('member_phone') or '',broker_phone=t.get('phone') or '',member_phone=t.get('member_phone') or '',
                summary=self.summary(c,[tid]).get(tid,{}),history=history)
        finally:c.close()
    def prepare(self,tid,data,actor):
        if set(data)!={'id','phone','message','version','stage','override'} or type(data['override']) is not bool:raise TrialError('Préparation invalide',400)
        try:cid=str(uuid.UUID(data['id']))
        except (ValueError,TypeError,AttributeError):raise TrialError('Identifiant invalide',400)
        phone=phone_number(data['phone']);message=data['message']
        if not isinstance(message,str) or not message.strip() or len(message)>3000:raise TrialError('Le message doit contenir entre 1 et 3 000 caractères.',400)
        with transaction(self.get_conn) as c:
            t,f=self.trial(c,tid,True)
            existing=row_dict(c,'SELECT * FROM broker_trial_contacts WHERE id=:id',id=cid)
            if existing:
                if existing['trial_id']!=tid or existing['actor']!=actor or existing['status']!='prepared' or utc(existing['expires_at'])<=datetime.now(timezone.utc):raise TrialError('Préparation déjà utilisée. Recharge la fiche.')
                if existing['phone']!=phone or existing['message']!=message:raise TrialError('Cette préparation existe déjà avec un autre texte.')
                return dict(id=cid,url=whatsapp_url(phone,message))
            if t['version']!=data['version'] or stage_for(t,f)!=data['stage']:raise TrialError('L’étape du client a changé. Recharge le message avant de contacter le client.')
            if c.run("SELECT 1 FROM broker_trial_contacts WHERE trial_id=:id AND status='prepared' AND expires_at>NOW()",id=tid):raise TrialError('Un contact est déjà en préparation pour ce dossier. Consulte l’historique ; la réservation dure 15 minutes.')
            summary=self.summary(c,[tid])[tid]
            recent=any(d and (datetime.now(timezone.utc)-utc(d)).total_seconds()<86400 for d in (summary['sent_at'],summary['email_at'],summary['prepared_at']))
            if recent and not data['override']:raise TrialError('Un contact date de moins de 24 h. Confirme que ce nouveau message est nécessaire.')
            c.run('INSERT INTO broker_trial_contacts(id,trial_id,actor,stage,phone,message) VALUES(:id,:t,:a,:s,:p,:m)',id=cid,t=tid,a=actor,s=data['stage'],p=phone,m=message)
            c.run("INSERT INTO broker_trial_events(trial_id,actor,event,details) VALUES(:t,:a,'whatsapp_prepared',jsonb_build_object('contact_id',CAST(:id AS TEXT),'stage',CAST(:s AS TEXT)))",t=tid,a=actor,id=cid,s=data['stage'])
        return dict(id=cid,url=whatsapp_url(phone,message))
    def open(self,tid,cid,actor):
        c=self.get_conn()
        try:
            t,f=self.trial(c,tid)
            item=row_dict(c,'SELECT * FROM broker_trial_contacts WHERE id=:id AND trial_id=:t',id=cid,t=tid)
            if not item or item['actor']!=actor:raise TrialError('Cette préparation appartient à une autre personne.',403)
            if item['status']!='prepared' or utc(item['expires_at'])<=datetime.now(timezone.utc):raise TrialError('Préparation expirée ou clôturée. Prépare un nouveau message.')
            if stage_for(t,f)!=item['stage']:raise TrialError('L’étape a changé. Annule cette préparation et recharge le message.')
            return whatsapp_url(item['phone'],item['message'])
        finally:c.close()
    def finish(self,tid,cid,status,actor):
        if status not in ('sent','cancelled'):raise TrialError('Action invalide',400)
        with transaction(self.get_conn) as c:
            self.trial(c,tid,True)
            contact=row_dict(c,'SELECT * FROM broker_trial_contacts WHERE id=:id AND trial_id=:t FOR UPDATE',id=cid,t=tid)
            if not contact or contact['actor']!=actor:raise TrialError('Seule la personne ayant préparé ce contact peut le confirmer ou l’annuler.',403)
            if contact['status']==status:return
            if contact['status']!='prepared':raise TrialError('Ce contact est déjà clôturé.')
            c.run("UPDATE broker_trial_contacts SET status=:s,sent_at=CASE WHEN :s='sent' THEN NOW() ELSE NULL END WHERE id=:id",s=status,id=cid)
            c.run("INSERT INTO broker_trial_events(trial_id,actor,event,details) VALUES(:t,:a,:e,jsonb_build_object('contact_id',CAST(:id AS TEXT)))",t=tid,a=actor,e='whatsapp_'+status,id=cid)


def register_contacts(app,get_conn,admin_required,require_write,actor,origin):
    from flask import jsonify
    service=ContactService(get_conn,origin)
    @app.get('/admin/api/essais-broker/<tid>/contact')
    @admin_required
    def contact_context(tid):
        try:
            response=jsonify(ok=True,actor=actor(),**service.context(tid));response.headers['Cache-Control']='no-store';return response
        except TrialError as e:return jsonify(ok=False,error=str(e)),e.status
    @app.post('/admin/api/essais-broker/contacts/summary')
    @admin_required
    def contact_summary():
        try:
            data=require_write(admin=True)
            c=get_conn()
            try:return jsonify(ok=True,contacts=service.summary(c,data.get('ids')))
            finally:c.close()
        except TrialError as e:return jsonify(ok=False,error=str(e)),e.status
    @app.post('/admin/api/essais-broker/<tid>/contact/<action>')
    @admin_required
    def contact_action(tid,action):
        try:
            data=require_write(admin=True)
            if action=='prepare':return jsonify(ok=True,**service.prepare(tid,data,actor()))
            if action=='open' and set(data)=={'id'}:return jsonify(ok=True,url=service.open(tid,data['id'],actor()))
            if action in ('sent','cancelled') and set(data)=={'id'}:service.finish(tid,data['id'],action,actor());return jsonify(ok=True)
            raise TrialError('Action invalide',400)
        except TrialError as e:return jsonify(ok=False,error=str(e)),e.status
    return service
