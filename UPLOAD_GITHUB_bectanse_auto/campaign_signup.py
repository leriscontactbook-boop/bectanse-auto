"""Transactional Explorer signup and durable, leased technical email delivery."""
import hashlib
import json
import re
import secrets
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from flask import request, session, render_template, redirect, jsonify
from explorer_phone import normalize_phone

class SignupError(ValueError):
    def __init__(self,message,status=400):super().__init__(message);self.status=status

def valid_email(value):
    value=str(value or '').strip().lower()
    if len(value)>254 or not re.fullmatch(r'[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+',value):
        raise SignupError('Indique une adresse e-mail valide.')
    return value

def name(value,label):
    value=' '.join(str(value or '').split())
    if not value or len(value)>100 or any(ord(c)<32 for c in value):
        raise SignupError('Indique '+label+'.')
    return value

@contextmanager
def transaction(get_conn):
    c=get_conn()
    try:
        c.run('BEGIN');yield c;c.run('COMMIT')
    except Exception:
        c.run('ROLLBACK');raise
    finally:c.close()

def ensure_schema(c):
    from member_consolidation import ensure_schema as ensure_consolidation
    ensure_consolidation(c)
    c.run("""CREATE TABLE IF NOT EXISTS campaign_verifications(
      token_hash TEXT PRIMARY KEY,email TEXT NOT NULL,first_name TEXT NOT NULL,last_name TEXT NOT NULL,
      payload TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'pending',account_code TEXT,
      created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),expires_at TIMESTAMPTZ NOT NULL DEFAULT NOW()+INTERVAL '24 hours',
      verified_at TIMESTAMPTZ)""")
    c.run("""CREATE TABLE IF NOT EXISTS campaign_legacy_links(
      token_hash TEXT PRIMARY KEY,email TEXT NOT NULL,prenom TEXT,payload TEXT,status TEXT,
      account_code TEXT,expires_at TIMESTAMPTZ,verified_at TIMESTAMPTZ)""")
    c.run("""INSERT INTO campaign_legacy_links SELECT token_hash,email,prenom,payload,status,account_code,expires_at,verified_at
      FROM prospect_email_verifications WHERE source='member_registration' ON CONFLICT(token_hash) DO NOTHING""")
    c.run("""CREATE OR REPLACE FUNCTION campaign_archive_member_link() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF NEW.source='member_registration' THEN
        INSERT INTO campaign_legacy_links VALUES(NEW.token_hash,NEW.email,NEW.prenom,NEW.payload,NEW.status,NEW.account_code,NEW.expires_at,NEW.verified_at)
        ON CONFLICT(token_hash) DO UPDATE SET status=EXCLUDED.status,account_code=EXCLUDED.account_code,verified_at=EXCLUDED.verified_at;
      END IF;
      RETURN NEW;
    END $$""")
    c.run('DROP TRIGGER IF EXISTS campaign_archive_member_link ON prospect_email_verifications')
    c.run('CREATE TRIGGER campaign_archive_member_link AFTER INSERT OR UPDATE ON prospect_email_verifications FOR EACH ROW EXECUTE FUNCTION campaign_archive_member_link()')
    c.run('CREATE INDEX IF NOT EXISTS campaign_verifications_email_idx ON campaign_verifications(email)')
    c.run("""CREATE TABLE IF NOT EXISTS campaign_mail_outbox(
      id BIGSERIAL PRIMARY KEY,dedupe_key TEXT UNIQUE NOT NULL,kind TEXT NOT NULL,payload TEXT NOT NULL,
      status TEXT NOT NULL DEFAULT 'pending',attempts INTEGER NOT NULL DEFAULT 0,
      created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),retry_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      lease_until TIMESTAMPTZ,lease_token TEXT,last_error TEXT,sent_at TIMESTAMPTZ)""")
    c.run('CREATE INDEX IF NOT EXISTS campaign_mail_due_idx ON campaign_mail_outbox(status,retry_at)')
    c.run("""CREATE TABLE IF NOT EXISTS campaign_signup_attempts(
      id BIGSERIAL PRIMARY KEY,email_hash TEXT NOT NULL,ip_hash TEXT NOT NULL,created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
    c.run('CREATE INDEX IF NOT EXISTS campaign_attempts_time_idx ON campaign_signup_attempts(created_at)')
    c.run("""CREATE TABLE IF NOT EXISTS campaign_mail_provider(
        provider TEXT PRIMARY KEY,next_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
    c.run("ALTER TABLE members ADD COLUMN IF NOT EXISTS first_name TEXT NOT NULL DEFAULT ''")
    c.run("ALTER TABLE members ADD COLUMN IF NOT EXISTS last_name TEXT NOT NULL DEFAULT ''")
    # Existing duplicate identities require review, never delete or merge client records automatically.
    # The trigger prevents *new* duplicates, including writers outside this signup route.
    c.run("""CREATE OR REPLACE FUNCTION campaign_unique_member_email() RETURNS trigger LANGUAGE plpgsql AS $$
      BEGIN
       IF NEW.email IS NULL OR btrim(NEW.email)='' THEN RETURN NEW; END IF;
       IF TG_OP='UPDATE' THEN
         IF lower(btrim(OLD.email))=lower(btrim(NEW.email)) THEN RETURN NEW; END IF;
       END IF;
       PERFORM pg_advisory_xact_lock(hashtextextended(lower(btrim(NEW.email)),81291));
       IF EXISTS(SELECT 1 FROM members WHERE lower(btrim(email))=lower(btrim(NEW.email)) AND code<>NEW.code) THEN
         RAISE EXCEPTION 'Adresse déjà associée à un compte' USING ERRCODE='23505';
       END IF;
       NEW.email=lower(btrim(NEW.email));RETURN NEW;
      END $$""")
    c.run('DROP TRIGGER IF EXISTS campaign_unique_email ON members')
    c.run('CREATE TRIGGER campaign_unique_email BEFORE INSERT OR UPDATE OF email ON members FOR EACH ROW EXECUTE FUNCTION campaign_unique_member_email()')

def register(ns):
    app=ns['app'];get_conn=ns['get_conn']
    def queue(c,kind,payload,key):
        c.run("""INSERT INTO campaign_mail_outbox(dedupe_key,kind,payload) VALUES(:key,:kind,:payload)
          ON CONFLICT(dedupe_key) DO NOTHING""",key=key,kind=kind,payload=ns['_encrypt_value'](json.dumps(payload)))
    def rate(c,email):
        ip=request.headers.get('X-Forwarded-For',request.remote_addr or '').split(',')[0].strip()
        eh=hashlib.sha256(email.encode()).hexdigest();ih=hashlib.sha256(ip.encode()).hexdigest()
        # A common lock order serializes concurrent requests on all entry points.
        for key in sorted(('email:'+eh,'ip:'+ih)):
            c.run('SELECT pg_advisory_xact_lock(hashtextextended(:key,81292))',key=key)
        counts=c.run("""SELECT COUNT(*) FILTER(WHERE email_hash=:eh),COUNT(*) FILTER(WHERE ip_hash=:ih)
          FROM campaign_signup_attempts WHERE created_at>NOW()-INTERVAL '1 hour'""",eh=eh,ih=ih)[0]
        if counts[0]>=5 or counts[1]>=20:raise SignupError('Trop de demandes rapprochées. Consulte tes e-mails ou réessaie dans une heure.',429)
        c.run('INSERT INTO campaign_signup_attempts(email_hash,ip_hash) VALUES(:eh,:ih)',eh=eh,ih=ih)
    def request_signup(data,discovery_id=''):
        first=name(data.get('prenom'),'ton prénom');last=name(data.get('nom'),'ton nom de famille')
        email=valid_email(data.get('email'))
        if data.get('consent')!='yes':raise SignupError('Confirme l’envoi des messages nécessaires à ton accès.')
        try:phone=normalize_phone(data.get('telephone'),data.get('phone_country'))
        except ValueError as exc:raise SignupError(str(exc))
        raw=secrets.token_urlsafe(32);th=hashlib.sha256(raw.encode()).hexdigest()
        payload={'telephone':phone,'phone_country':data.get('phone_country'),'broker_discovery_id':discovery_id}
        with transaction(get_conn) as c:
            rate(c,email)
            c.run('INSERT INTO campaign_verifications(token_hash,email,first_name,last_name,payload) VALUES(:th,:email,:first,:last,:payload)',
                  th=th,email=email,first=first,last=last,payload=json.dumps(payload))
            queue(c,'verification',[email,first,ns['BASE_URL']+'/explorer/confirmer/'+raw], 'verification:'+th)
        return {'ok':True,'queued':True}
    def tick(limit=10):
        sent=0
        for _ in range(limit):
            lease=secrets.token_hex(16)
            with transaction(get_conn) as c:
                rows=c.run("""SELECT id,kind,payload,attempts FROM campaign_mail_outbox
                  WHERE (status='pending' AND retry_at<=NOW()) OR (status='sending' AND lease_until<NOW())
                  ORDER BY id FOR UPDATE SKIP LOCKED LIMIT 1""")
                if not rows:break
                ident,kind,payload,attempts=rows[0]
                c.run("UPDATE campaign_mail_outbox SET status='sending',lease_token=:lease,lease_until=NOW()+INTERVAL '5 minutes',attempts=attempts+1 WHERE id=:id",lease=lease,id=ident)
            retry_after=0
            try:
                args=json.loads(ns['_decrypt_value'](payload))
                if kind in ('verification','member_verification'):
                    th=hashlib.sha256(args[2].rstrip('/').rsplit('/',1)[-1].encode()).hexdigest()
                    table='campaign_verifications' if kind=='verification' else 'campaign_legacy_links'
                    with transaction(get_conn) as c:
                        expired=c.run('SELECT expires_at<=NOW() OR status=\'verified\' FROM '+table+' WHERE token_hash=:th',th=th)
                        if expired and expired[0][0]:
                            c.run("UPDATE campaign_mail_outbox SET status='skipped',payload='',lease_until=NULL,lease_token=NULL WHERE id=:id AND lease_token=:lease",id=ident,lease=lease)
                    if expired and expired[0][0]:continue
                if kind=='verification':result=ns['send_brevo_prospect_verification'](*args)
                elif kind=='member_verification':result=ns['send_brevo_member_verification'](*args)
                elif kind=='ready':result=ns['send_brevo_explorer_ready'](*args)
                elif kind=='marketing':
                    c=get_conn()
                    try:ns['upsert_marketing_contact_for_member'](c,args[0])
                    finally:c.close()
                    result=ns['sync_brevo_prospect_contact'](*args[1:])
                else:raise ValueError('Unknown technical mail job')
                retry_after=int((result or {}).get('retry_after',0)) if isinstance(result,dict) else 0
                ok=isinstance(result,dict) and result.get('ok') is True
                error='' if ok else str((result or {}).get('error','Envoi indisponible'))[:250]
            except Exception as exc:ok=False;error=type(exc).__name__
            with transaction(get_conn) as c:
                c.run("""UPDATE campaign_mail_outbox SET status=:status,last_error=:error,
                  retry_at=NOW()+(:delay * INTERVAL '1 second'),lease_until=NULL,lease_token=NULL,
                  attempts=CASE WHEN :deferred THEN attempts-1 ELSE attempts END,
                  sent_at=CASE WHEN :ok THEN NOW() ELSE sent_at END WHERE id=:id AND lease_token=:lease""",
                  status='sent' if ok else ('failed' if attempts>=11 and not retry_after else 'pending'),error=error,
                  delay=retry_after or min(3600,30*2**min(attempts,7)),deferred=bool(retry_after),ok=ok,id=ident,lease=lease)
            if ok:
                sent+=1
                if kind!='marketing':time.sleep(1.05)
            elif kind!='marketing':break # Avoid hammering a rate-limited provider.
        return sent
    def confirm(token):
        th=hashlib.sha256(token.encode()).hexdigest()
        try:
            with transaction(get_conn) as c:
                rows=c.run('SELECT email,first_name,last_name,payload,status,account_code,expires_at FROM campaign_verifications WHERE token_hash=:th FOR UPDATE',th=th)
                legacy=False
                if not rows:
                    old=c.run("SELECT email,prenom,payload,status,account_code,expires_at FROM prospect_email_verifications WHERE token_hash=:th AND source='explorer' FOR UPDATE",th=th)
                    if not old:raise SignupError('Ce lien est invalide ou expiré. Demande un nouveau lien.',400)
                    email,first,payload,status,code,expires=old[0];last='';legacy=True
                else:email,first,last,payload,status,code,expires=rows[0]
                if expires.replace(tzinfo=timezone.utc) <= datetime.now(timezone.utc):raise SignupError('Ce lien a expiré. Demande un nouveau lien.',400)
                details=json.loads(payload or '{}');discovery_id=details.get('broker_discovery_id','')
                if status=='verified':
                    # A consumed link never authenticates another browser. Current owner can continue.
                    if session.get('member_code')!=code:
                        return render_template('login.html',error=None,notice='Ton e-mail est déjà confirmé. Connecte-toi avec ton code BCT ou demande un nouvel e-mail.',explorer_gate_enabled=True),200
                elif status=='pending':
                    try:phone=normalize_phone(details.get('telephone'),details.get('phone_country'))
                    except ValueError:phone=None
                    if not last or not phone:
                        csrf=session.setdefault('explorer_phone_csrf',secrets.token_urlsafe(32))
                        if request.method!='POST':return render_template('explorer_phone_complete.html',csrf=csrf,error=None),200
                        if not secrets.compare_digest(csrf,str(request.form.get('csrf',''))):raise SignupError('Recharge la page et réessaie.',403)
                        first=name(request.form.get('prenom') or first,'ton prénom');last=name(request.form.get('nom'),'ton nom de famille')
                        try:phone=normalize_phone(request.form.get('telephone'),request.form.get('phone_country'))
                        except ValueError as exc:raise SignupError(str(exc))
                    c.run('SELECT pg_advisory_xact_lock(hashtextextended(:email,81291))',email=email)
                    duplicate=c.run('SELECT code FROM members WHERE lower(trim(email))=:email ORDER BY created_at',email=email)
                    if len(duplicate)>1:raise SignupError('Plusieurs dossiers existent pour cette adresse. Contacte le support pour retrouver le bon compte BCT.',409)
                    code=ns['_create_or_reuse_explorer'](c,email,first+' '+last)
                    c.run('UPDATE members SET first_name=:first,last_name=:last,telephone=:phone WHERE code=:code',first=first,last=last,phone=phone,code=code)
                    table='prospect_email_verifications' if legacy else 'campaign_verifications'
                    c.run('UPDATE '+table+" SET status='verified',verified_at=NOW(),account_code=:code WHERE token_hash=:th",code=code,th=th)
                    queue(c,'ready',[email,first,code],'ready:'+th)
                    queue(c,'marketing',[code,email,first,'Explorer confirmé'],'marketing:'+th)
                else:raise SignupError('Ce lien est invalide.',400)
            session.pop('analysis_account_code',None);session['member_code']=code;session.permanent=True
            session['prospect_verified_email']=email
            if discovery_id:session['broker_discovery_id']=discovery_id
            if session.get('broker_discovery_id'):return redirect('/decouverte/commencer')
            pending_plan=session.pop('pending_academy_plan','');pending_promo=session.pop('pending_academy_promo','')
            if pending_plan in ns['ACADEMY_PLAN_BY_ID']:
                from flask import url_for
                return redirect(url_for('academy_subscription_checkout',plan_id=pending_plan,promo=pending_promo if pending_promo==ns['BECTANSE100_CODE'] else None))
            if session.pop('pending_academy_offers',False):return redirect('/offres')
            return redirect('/explorer')
        except SignupError as exc:return render_template('login.html',error=str(exc),notice=None,explorer_gate_enabled=True),exc.status
        except Exception:
            app.logger.exception('Confirmation BCT temporairement indisponible')
            return render_template('login.html',error='La confirmation est temporairement indisponible. Ton lien reste utilisable : réessaie dans quelques instants.',notice=None,explorer_gate_enabled=True),503
    def complete_profile():
        code=session.get('member_code')
        if not code:return redirect('/')
        csrf=session.setdefault('explorer_phone_csrf',secrets.token_urlsafe(32));error=None
        if request.method=='POST':
            try:
                if not secrets.compare_digest(csrf,str(request.form.get('csrf',''))):raise SignupError('Recharge la page et réessaie.',403)
                first=name(request.form.get('prenom'),'ton prénom');last=name(request.form.get('nom'),'ton nom de famille')
                phone=normalize_phone(request.form.get('telephone'),request.form.get('phone_country'))
                with transaction(get_conn) as c:c.run('UPDATE members SET first_name=:first,last_name=:last,nom=:full,telephone=:phone WHERE code=:code',first=first,last=last,full=first+' '+last,phone=phone,code=code)
                destination=session.pop('campaign_profile_next','/decouverte/commencer' if session.get('broker_discovery_id') else '/explorer')
                return redirect(destination)
            except ValueError as exc:error=str(exc)
        return render_template('explorer_phone_complete.html',csrf=csrf,error=error)
    @app.before_request
    def require_complete_explorer_profile():
        if request.method!='GET' or request.path not in ('/explorer','/accueil','/decouverte/commencer','/offre-decouverte'):
            return None
        code=session.get('member_code')
        if not code:return None
        member=ns['get_member'](code)
        if member and member.get('access_level') in ('explorer','demo') and (not member.get('first_name') or not member.get('last_name') or not member.get('telephone')):
            session['campaign_profile_next']=request.path
            return redirect('/explorer/completer-profil')
    app.add_url_rule('/explorer/completer-profil','campaign_complete_profile',complete_profile,methods=['GET','POST'])
    app.view_functions['confirm_explorer_email']=confirm
    return {'request':request_signup,'tick':tick,'queue':queue,'rate':rate}
