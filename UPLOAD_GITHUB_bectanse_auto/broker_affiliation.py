"""FX observation and optional referral/email assistance. Never grants access or touches trading.

The provider's response contract must be mapped from an authenticated response.
No guessed field names, currency conversion, or commission-based deposit inference.
"""
import html
import json
import os
import time
import unicodedata
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode
from urllib.request import Request, build_opener, HTTPRedirectHandler
from urllib.error import HTTPError, URLError
from broker_trial import transaction, row_dict, TrialError, eligibility, utc
from datetime import datetime, timezone, timedelta

DDL = (
"""CREATE TABLE IF NOT EXISTS broker_affiliation_settings (
 id INTEGER PRIMARY KEY CHECK(id=1),mode TEXT NOT NULL DEFAULT 'off' CHECK(mode IN ('off','observe')),
 updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),updated_by TEXT NOT NULL DEFAULT 'system')""",
"""INSERT INTO broker_affiliation_settings(id) VALUES(1) ON CONFLICT DO NOTHING""",
"""CREATE TABLE IF NOT EXISTS broker_affiliation_runs (
 id BIGSERIAL PRIMARY KEY,status TEXT NOT NULL,actor TEXT NOT NULL,
 started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),finished_at TIMESTAMPTZ,error TEXT NOT NULL DEFAULT '',
 registrations INTEGER NOT NULL DEFAULT 0,observations INTEGER NOT NULL DEFAULT 0,retry_after TIMESTAMPTZ)""",
"""ALTER TABLE broker_affiliation_runs ADD COLUMN IF NOT EXISTS retry_after TIMESTAMPTZ""",
"""CREATE TABLE IF NOT EXISTS broker_affiliation_cases (
 trial_id TEXT PRIMARY KEY REFERENCES broker_trials(id),paused BOOLEAN NOT NULL DEFAULT FALSE,
 run_id BIGINT REFERENCES broker_affiliation_runs(id),verdict TEXT NOT NULL DEFAULT 'not_checked',
 trader_id TEXT NOT NULL DEFAULT '',details JSONB NOT NULL DEFAULT '{}',checked_at TIMESTAMPTZ,
 updated_by TEXT NOT NULL DEFAULT 'system')""",
"""CREATE TABLE IF NOT EXISTS broker_affiliation_audit (
 id BIGSERIAL PRIMARY KEY,actor TEXT NOT NULL,event TEXT NOT NULL,details JSONB NOT NULL DEFAULT '{}',
 created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""",
"""ALTER TABLE broker_affiliation_settings ADD COLUMN IF NOT EXISTS automation BOOLEAN NOT NULL DEFAULT FALSE""",
"""ALTER TABLE broker_affiliation_settings ADD COLUMN IF NOT EXISTS automation_started_at TIMESTAMPTZ""",
"""CREATE TABLE IF NOT EXISTS broker_affiliation_delivery (mail_id BIGINT PRIMARY KEY,status TEXT NOT NULL,updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""",
"""CREATE TABLE IF NOT EXISTS broker_affiliation_mail (
 id BIGSERIAL PRIMARY KEY,trial_id TEXT NOT NULL REFERENCES broker_trials(id),kind TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'pending',attempts INTEGER NOT NULL DEFAULT 0,
 created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),retry_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
 sent_at TIMESTAMPTZ,last_error TEXT NOT NULL DEFAULT '',UNIQUE(trial_id,kind))""",

)


def ensure_schema(c):
    for sql in DDL:
        c.run(sql)
    from broker_contacts import ensure_schema as ensure_contacts
    ensure_contacts(c)
    from broker_fx_notifications import ensure_schema as ensure_notifications
    ensure_notifications(c)


class ProviderError(Exception):
    """Only a safe code, never a body, key, URL parameter, or client identity."""
    def __init__(self, code, retry_after=0):
        super().__init__(code)
        self.retry_after=retry_after


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ProviderError('unexpected_redirect')


class FXClient:
    BASE = 'https://partner.fxaffiliation.com/api/v1'

    def __init__(self, key=None):
        self.key = key if key is not None else os.environ.get('FX_AFFILIATION_KEY', '')
        self.opener = build_opener(NoRedirect())

    def get(self, route, **params):
        if route not in ('me', 'registrations', 'commissions'):
            raise ProviderError('route_not_allowed')
        if not self.key or '\n' in self.key or '\r' in self.key:
            raise ProviderError('key_missing')
        url = self.BASE + '/' + route + ('?' + urlencode(params) if params else '')
        req = Request(url, headers={'Authorization': 'Bearer ' + self.key, 'Accept': 'application/json'})
        try:
            with self.opener.open(req, timeout=15) as response:
                body = response.read(2_000_001)
            if len(body) > 2_000_000:
                raise ProviderError('response_too_large')
            value = json.loads(body)
            if not isinstance(value, dict):
                raise ProviderError('invalid_response')
            return value
        except HTTPError as exc:
            if exc.code==429:
                try: delay=max(120,min(604800,int(exc.headers.get('Retry-After','120'))))
                except (ValueError,TypeError): delay=120
                raise ProviderError('rate_limited',delay) from None
            raise ProviderError({401:'key_rejected',403:'ip_rejected',429:'rate_limited'}.get(exc.code, 'provider_http_error')) from None
        except (URLError, TimeoutError, OSError):
            raise ProviderError('provider_unreachable') from None
        except (ValueError, UnicodeError):
            raise ProviderError('invalid_response') from None


def field(obj, path):
    if not isinstance(path, str) or not path:
        raise ProviderError('contract_missing')
    for key in path.split('.'):
        if not isinstance(obj, dict) or key not in obj:
            raise ProviderError('contract_changed')
        obj = obj[key]
    return obj


def name_key(value):
    # Only spelling normalization, never fuzzy matching or removal of accents.
    return ' '.join(unicodedata.normalize('NFC', value).casefold().split()) if isinstance(value, str) else ''


def cents(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        n = Decimal(str(value)) * 100
        return int(n) if n.is_finite() and n >= 0 and n == n.to_integral_value() else None
    except (InvalidOperation, ValueError, OverflowError):
        return None


def contract_from_env():
    try:
        contract = json.loads(os.environ.get('FX_AFFILIATION_CONTRACT', '{}'))
    except ValueError:
        raise ProviderError('contract_missing') from None
    required = ('rows', 'total', 'trader_id', 'name', 'broker')
    if not isinstance(contract, dict) or any(not isinstance(contract.get(k), str) or not contract[k] for k in required):
        raise ProviderError('contract_missing')
    return contract


def registrations(client, contract, broker):
    if not broker:
        raise ProviderError('broker_missing')
    result = []
    seen = set()
    expected = None
    deadline = time.monotonic() + 120
    # Bound latency and request volume. Never use an incomplete list for matching.
    for page in range(1, 21):
        if time.monotonic() >= deadline:
            raise ProviderError('read_deadline')
        payload = client.get('registrations', preset='all', broker=broker, page=page, pageSize=100)
        rows = field(payload, contract['rows'])
        total = field(payload, contract['total'])
        if not isinstance(rows, list) or type(total) is not int or total < 0 or len(rows) > 100:
            raise ProviderError('contract_changed')
        if expected is not None and total != expected:
            raise ProviderError('snapshot_changed')
        expected = total
        for row in rows:
            trader = field(row, contract['trader_id'])
            name = field(row, contract['name'])
            row_broker = field(row, contract['broker'])
            if not isinstance(trader, str) or not trader or len(trader) > 120 or not isinstance(name, str) or not name_key(name) or row_broker != contract.get('broker_value',broker):
                raise ProviderError('contract_changed')
            if trader in seen:
                raise ProviderError('snapshot_changed')
            seen.add(trader)
            normalized = dict(trader_id=trader, name=name, broker=broker)
            for k in ('first_deposit', 'currency', 'deposit_reference', 'deposit_count'):
                normalized[k] = field(row, contract[k]) if contract.get(k) else None
            if normalized['currency'] is not None and (not isinstance(normalized['currency'], str) or len(normalized['currency'])>8):
                raise ProviderError('contract_changed')
            if normalized['deposit_count'] is not None and (type(normalized['deposit_count']) is not int or normalized['deposit_count']<0):
                raise ProviderError('contract_changed')
            result.append(normalized)
        if len(result) == total:
            return result
        if not rows or len(result) > total:
            raise ProviderError('incomplete_snapshot')
    raise ProviderError('pagination_limit')


def trial_name(trial):
    first,last=trial.get('first_name') or '',trial.get('last_name') or ''
    return name_key(first+' '+last) if first.strip() and last.strip() else name_key(trial.get('bct_name') or '')


def assess(trial, rows, duplicate_names):
    name = trial_name(trial)
    if not name:
        return 'identity_missing', '', {}
    matches = [r for r in rows if name_key(r['name']) == name]
    if name in duplicate_names or len(matches) > 1:
        return 'ambiguous', '', {'matches': len(matches)}
    if not matches:
        return 'not_found', '', {}
    row = matches[0]
    # Keep FX Trader ID separate: the manual reference may be an MT5 account number.
    amount = cents(row.get('first_deposit'))
    currency = row.get('currency')
    evidence = {'amount_cents':amount, 'currency':currency, 'deposit_count':row.get('deposit_count')}
    if amount == 0:
        return 'deposit_waiting', row['trader_id'], evidence
    if amount is None or not isinstance(currency, str) or currency != 'EUR':
        return 'deposit_review', row['trader_id'], evidence
    if amount < 35000:
        return 'deposit_waiting', row['trader_id'], evidence
    # No synthetic transaction ID and no aggregate/net-deposit qualification.
    ref = row.get('deposit_reference')
    if not isinstance(ref, str) or not ref.strip() or len(ref) > 120:
        return 'deposit_review', row['trader_id'], evidence
    evidence['deposit_reference'] = ref
    return 'deposit_observed', row['trader_id'], evidence


class AffiliationService:
    def __init__(self, get_conn, client_factory=FXClient, trial_service=None, mail_sender=None):
        self.get_conn, self.client_factory = get_conn, client_factory
        self.trial_service = trial_service
        self.mail_sender = mail_sender

    def audit(self, c, actor, event, details):
        c.run('INSERT INTO broker_affiliation_audit(actor,event,details) VALUES(:a,:e,CAST(:d AS JSONB))',
              a=actor,e=event,d=json.dumps(details))

    def settings(self, mode, actor, automation=None):
        if mode not in ('off','observe'):
            raise TrialError('Mode invalide',400)
        if automation is not None and type(automation) is not bool:raise TrialError('Réglage invalide',400)
        with transaction(self.get_conn) as c:
            c.run('UPDATE broker_affiliation_settings SET mode=:m,updated_at=NOW(),updated_by=:a WHERE id=1',m=mode,a=actor)
            if automation is not None:
                c.run('''UPDATE broker_affiliation_settings SET automation=:on,
                    automation_started_at=CASE WHEN :on AND NOT automation THEN NOW() ELSE automation_started_at END WHERE id=1''',on=automation)
                self.audit(c,actor,'automation_enabled' if automation else 'automation_disabled',{})
            self.audit(c,actor,'mode_changed',{'mode':mode})

    def automation(self, enabled, actor):
        if type(enabled) is not bool:
            raise TrialError('Réglage invalide',400)
        with transaction(self.get_conn) as c:
            c.run("""UPDATE broker_affiliation_settings SET automation=:on,
                automation_started_at=CASE WHEN :on AND NOT automation THEN NOW() ELSE automation_started_at END,
                updated_at=NOW(),updated_by=:actor WHERE id=1""",on=enabled,actor=actor)
            self.audit(c,actor,'automation_enabled' if enabled else 'automation_disabled',{})

    def queue_mail(self,c,trial_id,kind):
        c.run("INSERT INTO broker_affiliation_mail(trial_id,kind) VALUES(:id,:k) ON CONFLICT DO NOTHING",id=trial_id,k=kind)

    def assist(self,c,trial_id,settings):
        # Same member -> trial lock order as manual reviews. Re-read after the API call.
        code=c.run('SELECT member_code FROM broker_trials WHERE id=:id',id=trial_id)[0][0]
        m=self.trial_service._member(c,code)
        t=self.trial_service._trial(c,code)
        f=row_dict(c,'SELECT * FROM broker_affiliation_cases WHERE trial_id=:id FOR UPDATE',id=trial_id)
        if not m or not t or not f or f['paused'] or not eligibility(m):return
        if f['verdict'] not in ('deposit_waiting','deposit_review','deposit_observed') or not f['trader_id']:return
        if t['status'] in ('invited','referral_pending'):
            previous=t['status']
            c.run("""UPDATE broker_trials SET status='deposit_ready',referral_reviewed_at=NOW(),
                referral_reviewed_by='system:fx-affiliation',version=version+1,updated_at=NOW()
                WHERE id=:id""",id=trial_id)
            c.run("UPDATE members SET broker_trial_status='deposit_ready' WHERE code=:code AND broker_trial_id=:id",code=code,id=trial_id)
            evidence={'from':previous,'to':'deposit_ready','trader_id':f['trader_id'],'run_id':f['run_id'],'method':'exact_unique_name'}
            self.trial_service._audit(c,t,'system:fx-affiliation','referral_confirmed_api',evidence)
            self.audit(c,'system:fx-affiliation','referral_confirmed',dict(evidence,trial_id=trial_id))
            self.queue_mail(c,trial_id,'confirmation')
            return
        # Any human correction, declaration or final state takes precedence.
        if t['status']!='deposit_ready' or t['deposit_requested_at'] or not t['referral_reviewed_at']:return
        if f['details'].get('deposit_seen') or f['details'].get('amount_cents')!=0 or f['details'].get('deposit_count')!=0:return
        start=max(utc(t['referral_reviewed_at']),utc(settings['automation_started_at']))
        age=datetime.now(timezone.utc)-start
        # No catch-up burst: after day 3, only the last reminder is useful.
        if age>=timedelta(days=3):self.queue_mail(c,trial_id,'deposit_3d')
        elif age>=timedelta(days=1):self.queue_mail(c,trial_id,'deposit_1d')

    def dispatch(self,limit=20):
        if not self.trial_service:return 0
        sent=0
        for _ in range(limit):
            # Hold the global/case and business locks through delivery so a pause or
            # manual decision committed before sending always wins. No trading lock.
            with transaction(self.get_conn) as c:
                settings=row_dict(c,'SELECT * FROM broker_affiliation_settings WHERE id=1 FOR UPDATE')
                if settings['mode']!='observe' or not settings['automation']:break
                job=row_dict(c,"""SELECT * FROM broker_affiliation_mail WHERE status='pending'
                    AND retry_at<=NOW() AND attempts<5 ORDER BY id FOR UPDATE SKIP LOCKED LIMIT 1""")
                if not job:break
                code=c.run('SELECT member_code FROM broker_trials WHERE id=:id',id=job['trial_id'])[0][0]
                m=self.trial_service._member(c,code);t=self.trial_service._trial(c,code)
                f=row_dict(c,'SELECT * FROM broker_affiliation_cases WHERE trial_id=:id FOR UPDATE',id=job['trial_id'])
                # Pause retains pending messages for safe re-evaluation on resume.
                if f and f['paused']:
                    c.run("UPDATE broker_affiliation_mail SET retry_at=NOW()+INTERVAL '2 minutes' WHERE id=:id",id=job['id']);continue
                invalid=(not m or not eligibility(m) or t['status']!='deposit_ready' or t['deposit_requested_at'] or not f or f['verdict'] not in ('deposit_waiting','deposit_review','deposit_observed'))
                if job['kind']!='confirmation':
                    # This finite campaign replaces generic deposit reminders for its audience.
                    if c.run("SELECT to_regclass('deposit_week_audience')")[0][0] and c.run('''SELECT 1
                        FROM deposit_week_audience a JOIN deposit_week_campaign w ON w.campaign=a.campaign
                        WHERE a.trial_id=:tid AND w.enabled AND w.expires_at>NOW()''',tid=t['id']):
                        c.run("UPDATE broker_affiliation_mail SET status='skipped',last_error='replaced_by_final_week_campaign' WHERE id=:id",id=job['id'])
                        continue
                    # Respect manual outreach in progress or confirmed in the last 24h.
                    hold=c.run("""SELECT max(CASE WHEN status='sent' THEN sent_at+INTERVAL '24 hours' ELSE expires_at END)
                        FROM broker_trial_contacts WHERE trial_id=:id AND
                        ((status='sent' AND sent_at>NOW()-INTERVAL '24 hours') OR (status='prepared' AND expires_at>NOW()))""",id=job['trial_id'])[0][0]
                    if hold:
                        c.run('UPDATE broker_affiliation_mail SET retry_at=:until WHERE id=:id',until=hold,id=job['id']);continue
                    invalid=invalid or not f or f['details'].get('deposit_seen') or f['verdict']!='deposit_waiting' or f['details'].get('amount_cents')!=0 or f['details'].get('deposit_count')!=0
                    # Suppress the earlier reminder if delayed beyond the final one.
                    if job['kind']=='deposit_1d' and c.run("SELECT 1 FROM broker_affiliation_mail WHERE trial_id=:id AND kind='deposit_3d'",id=job['trial_id']):invalid=True
                if invalid:
                    c.run("UPDATE broker_affiliation_mail SET status='skipped',last_error='state_changed' WHERE id=:id",id=job['id']);continue
                if not f or not f['checked_at'] or datetime.now(timezone.utc)-utc(f['checked_at'])>timedelta(minutes=5):break
                subject,body=self.mail_content(job['kind'])
                # Durable delivery intent on a separate connection survives a process crash.
                # Never resend when the provider outcome is unknown (no idempotency API).
                delivery=self.get_conn()
                try:
                    old=delivery.run('SELECT status FROM broker_affiliation_delivery WHERE mail_id=:id',id=job['id'])
                    if old and old[0][0] in ('started','sent'):
                        c.run("UPDATE broker_affiliation_mail SET status=:s,last_error=:e WHERE id=:id",
                              s='sent' if old[0][0]=='sent' else 'failed',e='' if old[0][0]=='sent' else 'delivery_uncertain',id=job['id'])
                        continue
                    delivery.run("""INSERT INTO broker_affiliation_delivery(mail_id,status) VALUES(:id,'started')
                        ON CONFLICT(mail_id) DO UPDATE SET status='started',updated_at=NOW()""",id=job['id'])
                finally:delivery.close()
                try:
                    result=(self.mail_sender or self.trial_service.send_email)(m['email'],m['nom'],subject,body,'broker-fx-'+job['kind'])
                    ok=result is True or isinstance(result,dict) and result.get('ok') is True
                    delay=int(result.get('retry_after',0)) if isinstance(result,dict) else 0
                    error='' if ok else 'provider_rate_limited' if delay else 'delivery_uncertain'
                except Exception:
                    ok=False;delay=0;error='delivery_uncertain'
                delivery=self.get_conn()
                try:
                    delivery.run('UPDATE broker_affiliation_delivery SET status=:s,updated_at=NOW() WHERE mail_id=:id',
                        s='sent' if ok else 'started' if error=='delivery_uncertain' else 'retry',id=job['id'])
                finally:delivery.close()
                status='sent' if ok else 'failed' if error=='delivery_uncertain' or job['attempts']>=4 else 'pending'
                c.run("""UPDATE broker_affiliation_mail SET status=:s,attempts=attempts+1,last_error=:e,
                    sent_at=CASE WHEN :ok THEN NOW() ELSE sent_at END,retry_at=NOW()+(:delay*INTERVAL '1 second') WHERE id=:id""",
                    s=status,e=error,ok=ok,delay=max(delay,120),id=job['id'])
                self.audit(c,'system:fx-affiliation','mail_'+status,{'trial_id':job['trial_id'],'kind':job['kind'],'error':error})
                sent+=int(ok)
            if ok:time.sleep(1.05)
        return sent

    def mail_content(self,kind):
        if kind=='confirmation':
            subject='Ton rattachement au broker est confirmé'
            message='Ton inscription a été retrouvée dans notre liste d’affiliation. Ton rattachement BCT est confirmé. Si tu n’as pas encore effectué ton dépôt, tu peux maintenant poursuivre avec un dépôt unique d’au moins 350 €. Si tu as déjà déposé, ne refais pas de dépôt : demande sa vérification dans ton espace. L’équipe contrôle le dépôt avant d’activer ton accès.'
        else:
            subject='Ton parcours BCT : le dépôt reste en attente'
            message='Ton rattachement est confirmé. Aucun dépôt n’a encore été détecté dans le dashboard du broker. Si tu souhaites poursuivre ton essai, le minimum requis est un dépôt unique de 350 €. Si tu viens de le faire, ne dépose pas une seconde fois : indique-le dans ton espace pour que l’équipe vérifie. Tu peux aussi contacter l’équipe ou choisir de ne pas poursuivre.'
        contact='https://wa.me/15056497950'
        body='<html lang="fr"><body style="font-family:Arial,sans-serif;line-height:1.7;max-width:620px;margin:24px auto;padding:20px"><p>Bectanse Académie</p><h1>'+html.escape(subject)+'</h1><p>'+html.escape(message)+'</p><p><a href="'+html.escape(self.trial_service.origin+'/offre-decouverte',quote=True)+'">Reprendre mon parcours BCT</a></p><p><a href="'+html.escape(contact,quote=True)+'">Contacter l’équipe sur WhatsApp</a></p><p>Le trading comporte un risque de perte du capital. Aucun accès payant ni prélèvement automatique n’est déclenché par cet email.</p></body></html>'
        return subject,body

    def pause(self, trial_id, paused, actor):
        if type(paused) is not bool:
            raise TrialError('Pause invalide',400)
        with transaction(self.get_conn) as c:
            if not c.run('SELECT 1 FROM broker_trials WHERE id=:id',id=trial_id):
                raise TrialError('Dossier introuvable',404)
            c.run('''INSERT INTO broker_affiliation_cases(trial_id,paused,updated_by) VALUES(:id,:p,:a)
                ON CONFLICT(trial_id) DO UPDATE SET paused=:p,updated_by=:a''',id=trial_id,p=paused,a=actor)
            self.audit(c,actor,'case_paused' if paused else 'case_resumed',{'trial_id':trial_id})

    def status(self):
        c=self.get_conn()
        try:
            settings=row_dict(c,'SELECT * FROM broker_affiliation_settings WHERE id=1')
            mode=settings['mode']
            runs=c.run('SELECT id,status,started_at,finished_at,error,registrations,observations FROM broker_affiliation_runs ORDER BY id DESC LIMIT 10')
            cases=c.run('''SELECT t.id,t.member_code,m.nom,t.status,COALESCE(f.paused,FALSE),
                COALESCE(f.verdict,'not_checked'),COALESCE(f.trader_id,''),f.checked_at,COALESCE(f.details,'{}'::jsonb)
                FROM broker_trials t JOIN members m ON m.code=t.member_code
                LEFT JOIN broker_affiliation_cases f ON f.trial_id=t.id
                WHERE t.status NOT IN ('active','expired','revoked','rejected') ORDER BY t.updated_at DESC LIMIT 200''')
            audit=c.run('SELECT actor,event,details,created_at FROM broker_affiliation_audit ORDER BY id DESC LIMIT 20')
            mails=c.run('SELECT kind,status,count(*) FROM broker_affiliation_mail GROUP BY kind,status ORDER BY kind,status')
            notifications=c.run('SELECT kind,status,count(*) FROM broker_fx_notifications GROUP BY kind,status ORDER BY kind,status')
            return dict(notifications=notifications,mode=mode,automation=settings['automation'],mails=mails,polling_enabled=os.environ.get('FX_AFFILIATION_POLLING')=='1',key_configured=bool(os.environ.get('FX_AFFILIATION_KEY')),contract_configured=bool(os.environ.get('FX_AFFILIATION_CONTRACT')),
                        broker=os.environ.get('FX_AFFILIATION_BROKER',''),runs=runs,cases=cases,audit=audit)
        finally:
            c.close()

    def sync(self, actor='system:fx-observe'):
        # Session advisory lock spans provider reads. No lock of member rows or trading.
        lock=self.get_conn();run_id=None
        try:
            if not lock.run('SELECT pg_try_advisory_lock(726301,1)')[0][0]:
                raise TrialError('Une synchronisation est déjà en cours',409)
            if lock.run('SELECT mode FROM broker_affiliation_settings WHERE id=1')[0][0]!='observe':
                raise TrialError('Active le mode observation avant de synchroniser',409)
            last=lock.run("SELECT 1 FROM broker_affiliation_runs WHERE started_at>NOW()-INTERVAL '2 minutes' OR retry_after>NOW() LIMIT 1")
            if last:
                raise TrialError('Attends deux minutes entre deux synchronisations',429)
            lock.run("UPDATE broker_affiliation_runs SET status='failed',finished_at=NOW(),error='sync_interrupted' WHERE status='running'")
            run_id=lock.run("INSERT INTO broker_affiliation_runs(status,actor) VALUES('running',:a) RETURNING id",a=actor)[0][0]
            contract=contract_from_env()
            rows=registrations(self.client_factory(),contract,os.environ.get('FX_AFFILIATION_BROKER',''))
            with transaction(self.get_conn) as c:
                # Pause wins even when clicked during the network call.
                settings=row_dict(c,'SELECT * FROM broker_affiliation_settings WHERE id=1 FOR UPDATE')
                if settings['mode']!='observe':
                    raise ProviderError('paused_during_sync')
                from broker_fx_notifications import observe
                observe(c,rows)
                trials=c.run('SELECT t.*,m.nom AS bct_name FROM broker_trials t JOIN members m ON m.code=t.member_code ORDER BY t.id')
                columns=[x['name'] for x in c.columns];trials=[dict(zip(columns,t)) for t in trials]
                names={}
                for t in trials:
                    key=trial_name(t)
                    names[key]=names.get(key,0)+1
                duplicates={k for k,v in names.items() if v>1}
                count=0
                for t in trials:
                    if t['status'] in ('active','expired','revoked','rejected'):
                        continue
                    if settings['automation'] and self.trial_service:
                        live_member=self.trial_service._member(c,t['member_code'])
                        live_trial=self.trial_service._trial(c,t['member_code'])
                        if not live_trial or not live_member or trial_name(dict(live_trial,bct_name=live_member['nom']))!=trial_name(t):continue
                    f=row_dict(c,'SELECT * FROM broker_affiliation_cases WHERE trial_id=:id FOR UPDATE',id=t['id'])
                    if f and f['paused']:
                        continue
                    verdict,trader,details=assess(t,rows,duplicates)
                    details['deposit_seen']=bool((f and f['details'].get('deposit_seen')) or
                        (details.get('amount_cents') or 0)>0 or (details.get('deposit_count') or 0)>0)
                    if f and f['trader_id'] and trader and f['trader_id']!=trader:
                        verdict='account_review'
                    c.run('''INSERT INTO broker_affiliation_cases(trial_id,run_id,verdict,trader_id,details,checked_at)
                        VALUES(:id,:run,:v,:trader,CAST(:d AS JSONB),NOW()) ON CONFLICT(trial_id) DO UPDATE
                        SET run_id=:run,verdict=:v,trader_id=:trader,details=CAST(:d AS JSONB),checked_at=NOW() WHERE NOT broker_affiliation_cases.paused''',
                        id=t['id'],run=run_id,v=verdict,trader=trader,d=json.dumps(details))
                    if settings['automation'] and self.trial_service:self.assist(c,t['id'],settings)
                    count+=1
                c.run("UPDATE broker_affiliation_runs SET status='success',finished_at=NOW(),registrations=:r,observations=:n WHERE id=:id",r=len(rows),n=count,id=run_id)
                self.audit(c,actor,'observation_completed',{'run_id':run_id,'observations':count})
            return {'run_id':run_id,'observations':count}
        except ProviderError as exc:
            if run_id:
                lock.run("UPDATE broker_affiliation_runs SET status='failed',finished_at=NOW(),error=:e,retry_after=NOW()+(:delay*INTERVAL '1 second') WHERE id=:id",e=str(exc),delay=exc.retry_after,id=run_id)
            raise TrialError('Synchronisation interrompue : '+str(exc),503) from None
        except Exception:
            if run_id:
                lock.run("UPDATE broker_affiliation_runs SET status='failed',finished_at=NOW(),error='sync_interrupted' WHERE id=:id AND status='running'",id=run_id)
            raise
        finally:
            lock.run('SELECT pg_advisory_unlock(726301,1)');lock.close()


def send_fx_email(email,name,subject,body,tag):
    """Strict transport: never fall back to another provider after an uncertain send."""
    from urllib.request import urlopen
    key=os.environ.get('BREVO_KEY','')
    if not key:return {'ok':False}
    payload={'sender':{'email':'lerisluketo@bectanse-academie.com','name':'Bectanse Académie'},
             'to':[{'email':email,'name':name}],'subject':subject,'htmlContent':body,'tags':['bectanse-membre',tag]}
    req=Request('https://api.brevo.com/v3/smtp/email',data=json.dumps(payload).encode(),
                headers={'api-key':key,'Content-Type':'application/json'})
    try:
        with urlopen(req,timeout=10) as response:
            data=json.loads(response.read(100000))
        return {'ok':bool(data.get('messageId')), 'message_id':str(data.get('messageId') or '')[:250]}
    except HTTPError as exc:
        if exc.code==429:
            try:delay=max(120,min(86400,int(exc.headers.get('Retry-After','120'))))
            except (TypeError,ValueError):delay=120
            return {'ok':False,'retry_after':delay}
        return {'ok':False}
    except Exception:
        return {'ok':False}


def register_affiliation(app, get_conn, admin_required, require_write, csrf_token, actor, trial_service=None):
    from flask import jsonify,render_template
    service=AffiliationService(get_conn,trial_service=trial_service,mail_sender=send_fx_email)
    @app.get('/admin/essais-broker/affiliation')
    @admin_required
    def affiliation_page():
        return render_template('admin_broker_affiliation.html',csrf=csrf_token())
    @app.get('/admin/api/essais-broker/affiliation')
    @admin_required
    def affiliation_status():
        response=jsonify(ok=True,**service.status());response.headers['Cache-Control']='no-store';return response
    @app.post('/admin/api/essais-broker/affiliation/<action>')
    @admin_required
    def affiliation_action(action):
        try:
            data=require_write(admin=True)
            if action=='mode' and set(data) in ({'mode'},{'mode','automation'}):service.settings(data['mode'],actor(),data.get('automation'))
            elif action=='automation' and set(data)=={'enabled'}:service.automation(data['enabled'],actor())
            elif action=='pause' and set(data)=={'trial_id','paused'}:service.pause(data['trial_id'],data['paused'],actor())
            elif action=='sync' and not data:service.sync(actor())
            else:raise TrialError('Action invalide',400)
            return jsonify(ok=True)
        except TrialError as exc:return jsonify(ok=False,error=str(exc)),exc.status
        except Exception:
            app.logger.exception('FX observation unavailable')
            return jsonify(ok=False,error='Observation indisponible. Le parcours manuel reste disponible.'),503
    return service


def start_observer(service, logger):
    """Web-only affiliation worker; no trading or legacy mail scheduler."""
    if os.environ.get('FX_AFFILIATION_POLLING') != '1':
        return None
    import threading
    stop = threading.Event()
    def run():
        # Do not delay HTTP startup or run before the first explicit verification.
        while not stop.wait(120):
            try:
                service.sync()
                service.dispatch()
            except TrialError as exc:
                if exc.status not in (409,429):
                    logger.warning('FX observation unavailable: %s',str(exc))
            except Exception:
                logger.error('FX observation interrupted; manual processing remains available')
            try:
                from broker_fx_commissions import sync as sync_commissions
                sync_commissions(service)
            except Exception:
                logger.error('FX commission observation interrupted; no incomplete snapshot notified')
            try:
                from broker_fx_notifications import dispatch as dispatch_notifications
                dispatch_notifications(service.get_conn,service.trial_service.telegram_chat_id if service.trial_service else None)
            except Exception:
                logger.error('FX Telegram dispatch interrupted; uncertain sends are not replayed')
    thread=threading.Thread(target=run,name='fx-affiliation-worker',daemon=True)
    thread.start()
    return stop
