"""Observe booked FX commissions, not deposits, qualification flags or payouts.

Contract verified against /acces-api and authenticated /api/v1/commissions.
No separate validation status exists. A positive ledger entry is the signal.
"""
import json
import os
import time
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from broker_affiliation import ProviderError, contract_from_env
from broker_trial import transaction, row_dict


def ensure_schema(c):
    c.run('''CREATE TABLE IF NOT EXISTS broker_fx_commission_state (
        scope TEXT PRIMARY KEY, initialized_at TIMESTAMPTZ,
        retry_at TIMESTAMPTZ, checked_at TIMESTAMPTZ, error TEXT NOT NULL DEFAULT '')''')
    c.run('''CREATE TABLE IF NOT EXISTS broker_fx_commission_seen (
        scope TEXT NOT NULL, commission_id TEXT NOT NULL, handled BOOLEAN NOT NULL,
        PRIMARY KEY(scope,commission_id))''')


def read_commissions(client, broker, broker_value):
    if not broker:raise ProviderError('broker_missing')
    rows=[];seen=set();expected=None;deadline=time.monotonic()+120
    for page in range(1,21):
        if time.monotonic()>deadline:raise ProviderError('commission_read_deadline')
        payload=client.get('commissions',preset='all',broker=broker,page=page,pageSize=100)
        batch=payload.get('rows');total=payload.get('total')
        if not isinstance(batch,list) or len(batch)>100 or type(total) is not int or total<0:
            raise ProviderError('commission_contract_changed')
        if expected is not None and expected!=total:raise ProviderError('commission_snapshot_changed')
        expected=total
        for item in batch:
            if not isinstance(item,dict) or any(not isinstance(item.get(k),str) or not item[k].strip() or len(item[k])>200
                    for k in ('id','trader','type','date')) or item.get('broker')!=broker_value:
                raise ProviderError('commission_contract_changed')
            if item['id'] in seen:raise ProviderError('commission_snapshot_changed')
            seen.add(item['id'])
            try:
                if isinstance(item.get('amount'),bool):raise ValueError()
                amount=Decimal(str(item['amount']))
                date=datetime.fromisoformat(item['date'].replace('Z','+00:00'))
                if not amount.is_finite() or abs(amount)>Decimal('1e15') or date.tzinfo is None:raise ValueError()
            except (KeyError,ValueError,TypeError,InvalidOperation,OverflowError):
                raise ProviderError('commission_contract_changed') from None
            rows.append(dict(commission_id=item['id'],trader_id=item['trader'],type=item['type'],
                             date=date.isoformat(),amount=format(amount,'f')))
        if len(rows)==total:return rows
        if not batch or len(rows)>total:raise ProviderError('commission_incomplete_snapshot')
    raise ProviderError('commission_pagination_limit')


def observe(c,scope,rows):
    # Caller holds the commission sync advisory lock. First complete snapshot is silent.
    state=row_dict(c,'SELECT * FROM broker_fx_commission_state WHERE scope=:s FOR UPDATE',s=scope)
    baseline=state and state['initialized_at']
    for r in rows:
        old=row_dict(c,'SELECT handled FROM broker_fx_commission_seen WHERE scope=:s AND commission_id=:i',s=scope,i=r['commission_id'])
        positive=Decimal(r['amount'])>0
        historical=not old and baseline and datetime.fromisoformat(r['date'])<=baseline
        handled=bool(old and old['handled'])
        if positive and not handled:
            if baseline and not historical:
                name=c.run('SELECT name FROM broker_fx_seen WHERE trader_id=:id',id=r['trader_id'])
                c.run('''INSERT INTO broker_fx_notifications(event_key,kind,name,trader_id,details)
                    VALUES(:key,'commission',:name,:trader,CAST(:details AS JSONB)) ON CONFLICT(event_key) DO NOTHING''',
                    key='commission:'+scope+':'+r['commission_id'],name=name[0][0] if name else 'Nom non fourni',
                    trader=r['trader_id'],details=json.dumps(r))
            handled=True
        c.run('''INSERT INTO broker_fx_commission_seen(scope,commission_id,handled) VALUES(:s,:i,:h)
            ON CONFLICT(scope,commission_id) DO UPDATE SET handled=broker_fx_commission_seen.handled OR EXCLUDED.handled''',
            s=scope,i=r['commission_id'],h=handled)
    c.run('''INSERT INTO broker_fx_commission_state(scope,initialized_at,checked_at) VALUES(:s,NOW(),NOW())
        ON CONFLICT(scope) DO UPDATE SET initialized_at=COALESCE(broker_fx_commission_state.initialized_at,NOW()),
        checked_at=NOW(),error='',retry_at=NULL''',s=scope)


def sync(service):
    scope=os.environ.get('FX_AFFILIATION_BROKER','')
    lock=service.get_conn()
    try:
        if not lock.run('SELECT pg_try_advisory_lock(726301,2)')[0][0]:return
        if lock.run('SELECT mode FROM broker_affiliation_settings WHERE id=1')[0][0]!='observe':return
        if lock.run("SELECT 1 FROM broker_fx_commission_state WHERE scope=:s AND (checked_at>NOW()-INTERVAL '2 minutes' OR retry_at>NOW())",s=scope):return
        contract=contract_from_env()
        rows=read_commissions(service.client_factory(),scope,contract.get('broker_value',scope))
        with transaction(service.get_conn) as c:
            if c.run('SELECT mode FROM broker_affiliation_settings WHERE id=1 FOR UPDATE')[0][0]!='observe':return
            observe(c,scope,rows)
    except ProviderError as exc:
        lock.run('''INSERT INTO broker_fx_commission_state(scope,error,retry_at) VALUES(:s,:e,NOW()+(:delay*INTERVAL '1 second'))
            ON CONFLICT(scope) DO UPDATE SET error=:e,retry_at=NOW()+(:delay*INTERVAL '1 second')''',
            s=scope,e=str(exc),delay=max(120,exc.retry_after))
        raise
    finally:
        lock.run('SELECT pg_advisory_unlock(726301,2)');lock.close()
