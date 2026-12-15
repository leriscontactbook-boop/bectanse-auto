import threading
import time
from unittest.mock import Mock

import pytest
from copy_trading.service import CopyConfigurationService
from copy_trading.nonce_maintenance import NonceMaintenance
from copy_trading.demo_policy import SafetyError
from copy_trading import target_followup


def test_nonce_insert_remains_required_and_duplicates_rejected():
    seen = set()
    conn = Mock()
    def run(sql, nonce):
        assert sql.startswith('INSERT INTO copy_worker_nonces')
        if nonce in seen:
            return []
        seen.add(nonce)
        return [(nonce,)]
    conn.run.side_effect = run
    service = CopyConfigurationService(lambda: conn, None, None)
    service.nonce_maintenance = Mock()
    assert service.accept_nonce('nonce-123') is True
    assert service.accept_nonce('nonce-123') is False
    assert service.accept_nonce('nonce-456') is True
    assert service.nonce_maintenance.schedule.call_count == 2
    assert conn.close.call_count == 3


def test_uncertain_insert_fails_closed_without_retry_or_maintenance():
    conn = Mock()
    conn.run.side_effect = TimeoutError('uncertain insert')
    service = CopyConfigurationService(lambda: conn, None, None)
    service.nonce_maintenance = Mock()
    with pytest.raises(TimeoutError):
        service.accept_nonce('nonce-123')
    assert conn.run.call_count == 1
    service.nonce_maintenance.schedule.assert_not_called()
    conn.close.assert_called_once()


def test_blocked_retention_does_not_block_authenticated_requests():
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    maintenance_conn = Mock()
    def maintain(sql):
        if sql.startswith('WITH expired'):
            started.set()
            assert release.wait(2)
            raise TimeoutError('retention unavailable')
    maintenance_conn.run.side_effect = maintain
    maintenance_conn.close.side_effect = finished.set
    request_conn = Mock()
    request_conn.run.return_value = [('accepted',)]
    factory_calls = []
    def factory():
        is_maintenance = threading.current_thread().name == 'copy-nonce-retention'
        factory_calls.append(is_maintenance)
        return maintenance_conn if is_maintenance else request_conn
    service = CopyConfigurationService(factory, None, None)
    try:
        assert service.accept_nonce('first')
        assert started.wait(1)
        before = time.monotonic()
        for i in range(10):
            assert service.accept_nonce(str(i))
        assert time.monotonic() - before < .5
        assert factory_calls.count(True) == 1
    finally:
        release.set()
        assert finished.wait(2)
    assert any(c.args[0] == 'ROLLBACK' for c in maintenance_conn.run.call_args_list)
    assert all(c.args[0].startswith('INSERT') for c in request_conn.run.call_args_list)


def test_retention_failure_throttled_and_limits_preserved():
    now = [100]
    conn = Mock()
    conn.run.side_effect = lambda sql: (_ for _ in ()).throw(TimeoutError()) if sql.startswith('WITH expired') else None
    job = NonceMaintenance(lambda: conn, clock=lambda: now[0])
    # Run synchronously to inspect bounded transaction and retry interval.
    job.lock.acquire()
    job.next_at = 160
    job._run()
    assert not job.lock.locked()
    sql = [c.args[0] for c in conn.run.call_args_list]
    assert "SET LOCAL statement_timeout='500ms'" in sql
    assert "SET LOCAL lock_timeout='100ms'" in sql
    assert "INTERVAL '10 minutes'" in sql[3]
    assert 'LIMIT 1000 FOR UPDATE SKIP LOCKED' in sql[3]
    conn.reset_mock()
    job.schedule()
    conn.run.assert_not_called()


def test_snapshot_reports_financial_denial_without_losing_management(monkeypatch):
    monkeypatch.setattr(target_followup, 'TARGETS', ((18, 'member'),))
    monkeypatch.setattr(target_followup, 'state', lambda *a, **k: {'account_id':18,'version':1})
    def eligibility(*args, management=False, **kwargs):
        assert kwargs['reset_objective_latch'] is False
        if not management:
            raise SafetyError('OBJECTIVE_FINANCIAL_EVIDENCE_REQUIRED')
    monkeypatch.setattr(target_followup, 'eligibility', eligibility)
    conn = Mock()
    conn.run.return_value = []
    result = target_followup.snapshot(conn, time.time()-3600)
    assert result['accounts'][0]['gates'] == {
        'entry': {'allowed':False,'reason':'OBJECTIVE_FINANCIAL_EVIDENCE_REQUIRED'},
        'management': {'allowed':True}}
    assert conn.run.call_args.args == ('ROLLBACK',)


def test_wake_does_not_bypass_financial_protection(monkeypatch):
    monkeypatch.setattr(target_followup, 'TARGETS', ((18, 'member'),))
    monkeypatch.setattr(target_followup, 'state', lambda *a, **k: {'account_id':18,'version':1,'desired':'ACTIVE'})
    def denied(*a, **k):
        raise SafetyError('OBJECTIVE_TARGET_REACHED')
    monkeypatch.setattr(target_followup, 'eligibility', denied)
    conn = Mock()
    conn.run.return_value = []
    assert target_followup.wake_stale(conn, 'worker') == []
    assert not any(c.args[0].startswith('UPDATE') for c in conn.run.call_args_list)
    assert conn.run.call_args.args == ('ROLLBACK',)


def test_signed_followup_returns_200_with_denied_entry_and_still_rejects_replay(monkeypatch):
    import json
    from flask import Flask
    from copy_trading import routes
    from trading_journal.security import canonical_worker_signature
    monkeypatch.setattr(routes, 'enabled', lambda: True)
    monkeypatch.setattr(target_followup, 'TARGETS', ((18, 'member'),))
    monkeypatch.setattr(target_followup, 'state', lambda *a, **k: {'account_id':18,'version':1})
    def eligibility(*a, management=False, **k):
        if not management:
            raise SafetyError('DRAWDOWN_FINANCIAL_EVIDENCE_REQUIRED')
    monkeypatch.setattr(target_followup, 'eligibility', eligibility)
    secret = 'x' * 40
    monkeypatch.setenv('COPY_REAL_PREPARATION_SECRET', secret)
    monkeypatch.setenv('COPY_REAL_PREPARATION_NODE', 'test-worker')
    seen = set()
    conn = Mock()
    def run(sql, **kwargs):
        if sql.startswith('INSERT INTO copy_worker_nonces'):
            n = kwargs['nonce']
            if n in seen:
                return []
            seen.add(n)
            return [(n,)]
        return []
    conn.run.side_effect = run
    service = CopyConfigurationService(lambda: conn, None, None)
    service.nonce_maintenance = Mock()
    app = Flask(__name__)
    routes.register_copy_routes(app, service, lambda f: f)
    path = '/internal/copy/real/target-followup'
    body = json.dumps({'worker_id':'test-worker','action':'status','since':time.time()-3600}).encode()
    stamp, nonce = str(int(time.time())), 'a-unique-nonce-value'
    headers = {'Content-Type':'application/json','X-MT5-Worker-ID':'test-worker',
        'X-MT5-Nonce':nonce,'X-MT5-Timestamp':stamp,
        'X-MT5-Signature':canonical_worker_signature(secret,'POST',path,stamp,body,nonce)}
    response = app.test_client().post(path, data=body, headers=headers)
    assert response.status_code == 200
    gates = response.json['result']['accounts'][0]['gates']
    assert gates['entry'] == {'allowed':False,'reason':'DRAWDOWN_FINANCIAL_EVIDENCE_REQUIRED'}
    assert gates['management'] == {'allowed':True}
    assert app.test_client().post(path, data=body, headers=headers).status_code == 401
