"""Carry an existing decision and ON/OFF intent across settings-only versions.

Caller holds the member row lock. Technical proofs and ACTIVE acknowledgements
are never carried: the executor must qualify and acknowledge the new version.
"""
from .service import decoded
from .settings import validate


def _configuration_history(conn, code):
    return conn.run('SELECT version,account_id,payload FROM copy_configurations WHERE member_code=:m ORDER BY version',m=code)


def _continuous(rows, start, latest, account, payload):
    chain = [(version, target, decoded(raw)) for version, target, raw in rows if start <= version <= latest]
    if [version for version, _, _ in chain] != list(range(start, latest + 1)):
        return False
    def identity(configuration):
        return {key: value for key, value in configuration.items() if key not in {'settings', 'requested_enabled'}}
    return bool(chain) and all(target == account and identity(configuration) == identity(payload)
                               for _, target, configuration in chain)


def carries_confirmation(conn, code, control, account, version, payload):
    if control.get('activation_confirmed_at') is None or control.get('account_id') != account:
        return False
    previous = control.get('version')
    if previous == version:
        return True
    return (isinstance(previous, int) and previous < version
            and _continuous(_configuration_history(conn, code), previous, version, account, payload))


def synchronize(conn, code):
    rows=_configuration_history(conn, code)
    if not rows:return False
    latest,account,raw=rows[-1];payload=decoded(raw)
    try:
        validate(payload['settings'])
    except ValueError:
        # Do not carry authorizations to invalid settings. Enqueue must still
        # permit a legacy member pause, which deliberately preserves those
        # settings while recording the explicit OFF request.
        return False
    def continuous(start):
        return _continuous(rows, start, latest, account, payload)
    changed=False
    approvals=conn.run('SELECT version,decision FROM copy_admin_controls WHERE member_code=:m',m=code)
    if approvals and approvals[0][0]<latest and continuous(approvals[0][0]):
        conn.run('UPDATE copy_admin_controls SET version=:v,updated_at=NOW() WHERE member_code=:m',v=latest,m=code)
        changed=True
    controls=conn.run('SELECT version,account_id FROM copy_real_controls WHERE member_code=:m',m=code)
    if controls and controls[0][0]<latest and controls[0][1]==account and continuous(controls[0][0]):
        conn.run("""UPDATE copy_real_controls SET version=:v,revision=revision+1,
            confirmed='REQUEST_RECEIVED',confirmed_at=NOW() WHERE member_code=:m""",v=latest,m=code)
        changed=True
    if changed:
        conn.run("INSERT INTO copy_admin_events(action,target,actor) VALUES(:a,:m,'policy:SETTINGS_VERSION_CONTINUITY')",a='SETTINGS_VERSION_SYNCHRONIZED:'+str(latest),m=code)
    return changed
