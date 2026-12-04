"""Read-only FX observation. Never grants access, sends mail, or touches trading.

The provider's response contract must be mapped from an authenticated response.
No guessed field names, currency conversion, or commission-based deposit inference.
"""
import json
import os
import time
import unicodedata
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode
from urllib.request import Request, build_opener, HTTPRedirectHandler
from urllib.error import HTTPError, URLError
from broker_trial import transaction, row_dict, TrialError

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
)


def ensure_schema(c):
    for sql in DDL:
        c.run(sql)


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
        if route not in ('me', 'registrations'):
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
    def __init__(self, get_conn, client_factory=FXClient):
        self.get_conn, self.client_factory = get_conn, client_factory

    def audit(self, c, actor, event, details):
        c.run('INSERT INTO broker_affiliation_audit(actor,event,details) VALUES(:a,:e,CAST(:d AS JSONB))',
              a=actor,e=event,d=json.dumps(details))

    def settings(self, mode, actor):
        if mode not in ('off','observe'):
            raise TrialError('Seuls les modes manuel et observation sont disponibles avant validation de l’API.',400)
        with transaction(self.get_conn) as c:
            c.run('UPDATE broker_affiliation_settings SET mode=:m,updated_at=NOW(),updated_by=:a WHERE id=1',m=mode,a=actor)
            self.audit(c,actor,'mode_changed',{'mode':mode})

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
            mode=c.run('SELECT mode FROM broker_affiliation_settings WHERE id=1')[0][0]
            runs=c.run('SELECT id,status,started_at,finished_at,error,registrations,observations FROM broker_affiliation_runs ORDER BY id DESC LIMIT 10')
            cases=c.run('''SELECT t.id,t.member_code,m.nom,t.status,COALESCE(f.paused,FALSE),
                COALESCE(f.verdict,'not_checked'),COALESCE(f.trader_id,''),f.checked_at,COALESCE(f.details,'{}'::jsonb)
                FROM broker_trials t JOIN members m ON m.code=t.member_code
                LEFT JOIN broker_affiliation_cases f ON f.trial_id=t.id
                WHERE t.status NOT IN ('active','expired','revoked','rejected') ORDER BY t.updated_at DESC LIMIT 200''')
            audit=c.run('SELECT actor,event,details,created_at FROM broker_affiliation_audit ORDER BY id DESC LIMIT 20')
            return dict(mode=mode,polling_enabled=os.environ.get('FX_AFFILIATION_POLLING')=='1',key_configured=bool(os.environ.get('FX_AFFILIATION_KEY')),contract_configured=bool(os.environ.get('FX_AFFILIATION_CONTRACT')),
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
                if c.run('SELECT mode FROM broker_affiliation_settings WHERE id=1 FOR UPDATE')[0][0]!='observe':
                    raise ProviderError('paused_during_sync')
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
                    f=row_dict(c,'SELECT * FROM broker_affiliation_cases WHERE trial_id=:id FOR UPDATE',id=t['id'])
                    if f and f['paused']:
                        continue
                    verdict,trader,details=assess(t,rows,duplicates)
                    c.run('''INSERT INTO broker_affiliation_cases(trial_id,run_id,verdict,trader_id,details,checked_at)
                        VALUES(:id,:run,:v,:trader,CAST(:d AS JSONB),NOW()) ON CONFLICT(trial_id) DO UPDATE
                        SET run_id=:run,verdict=:v,trader_id=:trader,details=CAST(:d AS JSONB),checked_at=NOW() WHERE NOT broker_affiliation_cases.paused''',
                        id=t['id'],run=run_id,v=verdict,trader=trader,d=json.dumps(details))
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


def register_affiliation(app, get_conn, admin_required, require_write, csrf_token, actor):
    from flask import jsonify,render_template
    service=AffiliationService(get_conn)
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
            if action=='mode' and set(data)=={'mode'}:service.settings(data['mode'],actor())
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
    """Web-only read worker. Global/per-case pause and DB lease remain authoritative."""
    if os.environ.get('FX_AFFILIATION_POLLING') != '1':
        return None
    import threading
    stop = threading.Event()
    def run():
        # Do not delay HTTP startup or run before the first explicit verification.
        while not stop.wait(120):
            try:
                service.sync()
            except TrialError as exc:
                if exc.status not in (409,429):
                    logger.warning('FX observation unavailable: %s',str(exc))
            except Exception:
                logger.error('FX observation interrupted; manual processing remains available')
    thread=threading.Thread(target=run,name='fx-read-only-observer',daemon=True)
    thread.start()
    return stop
