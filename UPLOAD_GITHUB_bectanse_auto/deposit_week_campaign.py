"""Finite December 7–13 campaign. Explicit enrollment; no uncertain-send replay."""
import html
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from broker_trial import row_dict, eligibility, utc

KEY = 'deposit_final_week_20261213'
PARIS = ZoneInfo('Europe/Paris')
END = datetime(2026, 12, 14, tzinfo=PARIS)
SCHEDULE = [(7, 9), (9, 10), (11, 10), (13, 10)]
COPY = [
 ('Ton mois offert est prolongé jusqu’au 13 décembre', 'Une dernière semaine pour nous rejoindre', [
  'Bonne nouvelle : nous avons prolongé l’offre de Noël jusqu’au dimanche 13 décembre inclus. Tu peux encore profiter d’un mois entier à la BECTANSE ACADÉMIE pour 0 € d’abonnement, au lieu des 500 € habituels.',
  'Ton compte chez notre partenaire broker est déjà rattaché. Ton premier dépôt n’apparaît pas encore : c’est la prochaine étape pour que nous puissions vérifier ton dossier et finaliser l’activation de ton accès.',
  'Pendant ce mois, tu pourras découvrir nos signaux de trading, notre robot de trading automatique, nos formations, notre journal de trading, nos outils et notre application privée, avec notre accompagnement.']),
 ('Une question avant de finaliser ton accès offert ?', 'On est là pour t’aider à avancer', [
  'Tu as déjà créé ton compte de trading et ton rattachement est confirmé. Si tu n’as pas encore effectué ton premier dépôt, peut-être qu’une étape te bloque ou que tu as simplement une question.',
  'Réponds directement à cet email : nous pourrons faire le point avec toi et, si nécessaire, organiser un appel pour t’accompagner.',
  'L’offre reste disponible jusqu’au dimanche 13 décembre inclus : un mois entier d’accès à la BECTANSE ACADÉMIE pour 0 € d’abonnement au lieu de 500 €.']),
 ('Ton mois offert : l’offre se termine ce dimanche', 'Profite de ce week-end pour finaliser ton parcours', [
  'Petit rappel avant le week-end : la prolongation de notre offre de Noël se termine ce dimanche 13 décembre à 23 h 59, heure de Paris.',
  'Ton inscription chez notre partenaire broker est déjà faite. Si tu souhaites profiter du mois offert, connecte-toi à ton espace broker pour effectuer ton premier dépôt, puis préviens-nous afin que nous puissions vérifier et finaliser ton accès.',
  'Tu pourras découvrir notre académie pendant un mois : signaux, robot de trading automatique, formations, outils et application privée, avec notre accompagnement.']),
 ('Dernier jour : ton mois offert se termine ce soir', 'Dernière chance avant la clôture de l’offre', [
  'Nous sommes dimanche 13 décembre : c’est le dernier jour pour profiter de notre offre de Noël, prolongée cette semaine. Elle se termine ce soir à 23 h 59, heure de Paris.',
  'Tu peux encore bénéficier d’un mois d’accès à la BECTANSE ACADÉMIE pour 0 € d’abonnement, au lieu de 500 €. Ton compte broker est déjà rattaché ; il reste à effectuer ton premier dépôt pour que nous puissions vérifier ton dossier et finaliser l’activation.',
  'Si tu souhaites nous rejoindre, connecte-toi à ton espace broker, puis réponds à cet email lorsque c’est fait. Si tu as une question, écris-nous : nous sommes là pour t’aider.']),
]


def stage_now(now):
    local = now.astimezone(PARIS)
    if local >= END or local < datetime(2026,12,7,9,tzinfo=PARIS) or not 9 <= local.hour < 20:
        return None
    stages = [i for i,(day,hour) in enumerate(SCHEDULE) if local >= datetime(2026,12,day,hour,tzinfo=PARIS)]
    return stages[-1] if stages else None


def ensure_schema(c):
    c.run('''CREATE TABLE IF NOT EXISTS deposit_week_campaign (
        campaign TEXT PRIMARY KEY, enabled BOOLEAN NOT NULL DEFAULT FALSE,
        activated_at TIMESTAMPTZ, expires_at TIMESTAMPTZ NOT NULL)''')
    c.run('''INSERT INTO deposit_week_campaign(campaign,expires_at) VALUES(:key,:end)
        ON CONFLICT DO NOTHING''', key=KEY,end=END)
    c.run('''CREATE TABLE IF NOT EXISTS deposit_week_audience (
        campaign TEXT NOT NULL, email TEXT NOT NULL, member_code TEXT NOT NULL,
        trial_id TEXT NOT NULL, enrolled_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        PRIMARY KEY(campaign,email), UNIQUE(campaign,member_code))''')
    c.run('''CREATE TABLE IF NOT EXISTS deposit_week_delivery (
        campaign TEXT NOT NULL,email TEXT NOT NULL,stage INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'intent',created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        finished_at TIMESTAMPTZ,log_id BIGINT, PRIMARY KEY(campaign,email,stage))''')


def eligible(c, code, email, now):
    m=row_dict(c,'SELECT * FROM members WHERE code=:code',code=code)
    if not eligibility(m) or str(m['email']).strip().lower()!=email:return None
    t=row_dict(c,'SELECT * FROM broker_trials WHERE member_code=:code',code=code)
    if not t or t['status'] not in ('deposit_ready','deposit_pending','deposit_correction'):return None
    f=row_dict(c,'SELECT * FROM broker_affiliation_cases WHERE trial_id=:id',id=t['id'])
    if not f or f['paused'] or not f['trader_id'] or f['verdict'] not in ('deposit_waiting','deposit_review'):return None
    if not f['checked_at'] or not 0 <= (now-utc(f['checked_at'])).total_seconds() <= 300:return None
    d=f['details']
    if d.get('deposit_seen') or d.get('amount_cents')!=0 or d.get('deposit_count')!=0:return None
    # Duplicate member records cannot bypass an opt-out or an activated account.
    if c.run('''SELECT 1 FROM members WHERE lower(trim(email))=:email AND
        (COALESCE(admin_suspended,FALSE) OR access_level NOT IN ('explorer','demo')
         OR COALESCE(stripe_subscription_id,'')<>'') LIMIT 1''',email=email):return None
    if c.run('''SELECT 1 FROM broker_trials other_t JOIN members other_m ON other_m.code=other_t.member_code
        JOIN broker_affiliation_cases other_f ON other_f.trial_id=other_t.id
        WHERE lower(trim(other_m.email))=:email AND (other_f.details->>'deposit_seen'='true'
        OR COALESCE((other_f.details->>'amount_cents')::numeric,0)>0
        OR COALESCE((other_f.details->>'deposit_count')::numeric,0)>0) LIMIT 1''',email=email):return None
    if c.run('''SELECT 1 FROM marketing_contacts WHERE lower(trim(email))=:email
        AND unsubscribed_at IS NOT NULL LIMIT 1''',email=email):return None
    if c.run('''SELECT 1 FROM marketing_legacy_leads WHERE lower(trim(email))=:email
        AND (unsubscribed_at IS NOT NULL OR status='suppressed') LIMIT 1''',email=email):return None
    return m,t


def render(first_name, stage, unsubscribe):
    subject,title,paragraphs=COPY[stage]
    texts=[f"Bonjour {first_name}," if first_name else 'Bonjour,', *paragraphs,
      'L’abonnement est offert pendant un mois. Le dépôt concerne ton propre compte de trading : il ne s’agit pas de frais d’abonnement.',
      'Si tu as déjà effectué ton dépôt récemment, ne le refais pas : réponds simplement à cet email pour que nous puissions le vérifier.']
    body=''.join("<p style='margin:0 0 22px;font-size:16px;line-height:1.7'>"+html.escape(p)+"</p>" for p in texts)
    return subject, f'''<!doctype html><html lang="fr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;background:#101210;color:#f5f2eb;font-family:Arial,sans-serif"><table role="presentation" width="100%"><tr><td align="center" style="padding:24px 12px"><table role="presentation" width="100%" style="max-width:600px"><tr><td style="padding:28px 20px;background:#191c19">
<p style="color:#ff773e;font-weight:bold;letter-spacing:2px">BECTANSE ACADÉMIE</p><h1 style="font-size:28px;line-height:1.2;margin:26px 0">{html.escape(title)}</h1>{body}
<p style="margin:30px 0"><a href="https://portal.bullwaves.com/login" style="display:block;background:#ff641f;color:white;text-align:center;padding:18px 12px;text-decoration:none;font-weight:bold">Accéder à mon espace broker</a></p>
<p style="font-size:15px;line-height:1.7">À bientôt,<br>Leris Luketo<br>BECTANSE ACADÉMIE</p>
<p style="color:#aaa;font-size:11px;line-height:1.6">Le trading comporte un risque de perte en capital. Aucun résultat n’est garanti.</p>
<p style="font-size:11px"><a href="{html.escape(unsubscribe,quote=True)}" style="color:#aaa">Me désinscrire de ces emails</a></p>
</td></tr></table></td></tr></table></body></html>'''


def enroll(get_conn, now=None):
    """Called explicitly once after preview; frozen audience, no later backlog."""
    now=now or datetime.now(timezone.utc)
    c=get_conn()
    try:
        ensure_schema(c)
        from marketing_automation import sync_marketing_segments
        sync_marketing_segments(c)
        if c.run('SELECT activated_at FROM deposit_week_campaign WHERE campaign=:key',key=KEY)[0][0]:
            return c.run('SELECT count(*) FROM deposit_week_audience WHERE campaign=:key',key=KEY)[0][0]
        rows=c.run("SELECT member_code FROM broker_trials WHERE status IN ('deposit_ready','deposit_pending','deposit_correction')")
        for (code,) in rows:
            email=c.run('SELECT lower(trim(email)) FROM members WHERE code=:code',code=code)[0][0]
            result=eligible(c,code,email,now)
            if result:
                c.run('''INSERT INTO deposit_week_audience(campaign,email,member_code,trial_id)
                    VALUES(:key,:email,:code,:tid) ON CONFLICT DO NOTHING''',key=KEY,email=email,code=code,tid=result[1]['id'])
        c.run('UPDATE deposit_week_campaign SET enabled=TRUE,activated_at=:now WHERE campaign=:key',key=KEY,now=now)
        return c.run('SELECT count(*) FROM deposit_week_audience WHERE campaign=:key',key=KEY)[0][0]
    finally:c.close()


def cycle(get_conn, action_token, send_email, now=None):
    fixed_now=now
    now=now or datetime.now(timezone.utc)
    stage=stage_now(now)
    if stage is None:return {'sent':0,'outside_window':True}
    c=get_conn(); sent=0;uncertain=0
    try:
        ensure_schema(c)
        if not c.run('SELECT pg_try_advisory_lock(81423073)')[0][0]:return {'sent':0,'busy':True}
        if not c.run('SELECT enabled FROM deposit_week_campaign WHERE campaign=:key',key=KEY)[0][0]:return {'sent':0,'paused':True}
        if c.run('SELECT mode FROM broker_affiliation_settings WHERE id=1')[0][0]!='observe':return {'sent':0,'paused':True}
        rows=c.run('SELECT email,member_code FROM deposit_week_audience WHERE campaign=:key ORDER BY email',key=KEY)
        for email,code in rows:
            if not c.run('SELECT enabled FROM deposit_week_campaign WHERE campaign=:key',key=KEY)[0][0]:break
            if c.run('SELECT mode FROM broker_affiliation_settings WHERE id=1')[0][0]!='observe':break
            if sent+uncertain>=50:break
            if c.run('SELECT 1 FROM deposit_week_delivery WHERE campaign=:key AND email=:email AND (stage=:stage OR status IN (\'intent\',\'uncertain\'))',key=KEY,email=email,stage=stage):continue
            check_time=fixed_now or datetime.now(timezone.utc)
            if stage_now(check_time)!=stage:break
            match=eligible(c,code,email,check_time)
            if not match:continue
            if c.run("""SELECT 1 FROM marketing_email_log WHERE lower(trim(recipient_email))=:email
                AND status IN ('pending','sent') AND COALESCE(sent_at,created_at)>:cutoff LIMIT 1""",email=email,cutoff=now.replace(tzinfo=None)-timedelta(hours=20)):continue
            m,t=match
            if c.run("""SELECT 1 FROM broker_affiliation_mail WHERE trial_id=:tid AND status='sent'
                AND sent_at>:cutoff LIMIT 1""",tid=t['id'],cutoff=now-timedelta(hours=20)):continue
            if c.run("""SELECT 1 FROM broker_trial_outbox WHERE trial_id=:tid AND channel='email'
                AND status='sent' AND sent_at>:cutoff LIMIT 1""",tid=t['id'],cutoff=now-timedelta(hours=20)):continue
            token=action_token('marketing_preferences',dict(member_code=code,lead_id=None,pending_email='',email=email),lifetime_seconds=63072000)
            name=t.get('first_name') or m.get('first_name') or str(m.get('nom') or '').split(' ')[0]
            subject,body=render(name,stage,'https://acces.bectanse-academie.com/email/preferences/'+token)
            # Committed before the network call; any crash or timeout blocks replay.
            claim=c.run('''INSERT INTO deposit_week_delivery(campaign,email,stage) VALUES(:key,:email,:stage)
                ON CONFLICT DO NOTHING RETURNING email''',key=KEY,email=email,stage=stage)
            if not claim:continue
            log=c.run('''INSERT INTO marketing_email_log(member_code,recipient_email,journey,stage,reference_key,subject,status,due_at)
                VALUES(:code,:email,:key,:stage,'2026-12-13',:subject,'pending',:now) RETURNING id''',
                code=code,email=email,key=KEY,stage=str(stage+1),subject=subject,now=now.replace(tzinfo=None))[0][0]
            c.run('UPDATE deposit_week_delivery SET log_id=:log WHERE campaign=:key AND email=:email AND stage=:stage',log=log,key=KEY,email=email,stage=stage)
            try:result=send_email(email,name or 'Membre Bectanse',subject,body,'marketing-'+KEY+'-'+str(stage+1))
            except Exception:result={'ok':False}
            ok=bool(result.get('ok'));status='sent' if ok else 'uncertain'
            c.run('UPDATE deposit_week_delivery SET status=:status,finished_at=NOW() WHERE campaign=:key AND email=:email AND stage=:stage',status=status,key=KEY,email=email,stage=stage)
            c.run("UPDATE marketing_email_log SET status=:status,sent_at=CASE WHEN :ok THEN NOW() ELSE NULL END,provider_message_id=:message,error=:error WHERE id=:id",status='sent' if ok else 'failed',ok=ok,message=result.get('message_id',''),error='' if ok else 'delivery_uncertain_no_retry',id=log)
            sent+=int(ok);uncertain+=int(not ok)
        return {'sent':sent,'uncertain':uncertain,'stage':stage+1}
    finally:
        try:c.run('SELECT pg_advisory_unlock(81423073)')
        finally:c.close()


def start(get_conn, action_token, send_email, logger):
    import threading
    stop=threading.Event()
    def run():
        while not stop.wait(120):
            try:
                result=cycle(get_conn,action_token,send_email)
                if result.get('sent') or result.get('uncertain'):logger.info('Deposit week campaign: %s',result)
            except Exception as exc:logger.error('Deposit week campaign: %s',type(exc).__name__)
    threading.Thread(target=run,name='deposit-week-campaign',daemon=True).start()
    return stop
