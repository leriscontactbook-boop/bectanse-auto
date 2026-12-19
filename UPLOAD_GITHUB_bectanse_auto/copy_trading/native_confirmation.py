"""Administrative evidence only. Never grant consent, a lease or a release."""
from .access import copy_access
from .service import decoded


def confirmed(conn, member, account, version, config, historical):
    # The server only persists observations after envelope verification.
    # A stale observation proves past authentication, never current readiness.
    rows = conn.run("""SELECT to_jsonb(m),d.version,d.decision,o.payload->'identity'
        FROM members m JOIN trading_accounts a ON a.user_id=m.code
        JOIN trading_credentials t ON t.trading_account_id=a.id
        LEFT JOIN copy_admin_controls d ON d.member_code=m.code
        LEFT JOIN copy_real_observations o ON o.member_code=m.code
          AND o.account_id=a.id AND o.version=:v
          AND to_timestamp((o.payload->>'observed_at')::double precision)>=t.updated_at
        WHERE m.code=:m AND a.id=:a AND a.platform='MT5' AND a.provider='MT5'
          AND a.login::text=:login AND a.server=:server AND a.status<>'DISCONNECTED'""",
        m=member, a=account, v=version, login=str(config.get('login')), server=config.get('server'))
    if len(rows) != 1:
        return False
    profile, approved_version, decision, raw = rows[0]
    if decision is not None and (decision != 'APPROVED' or approved_version != version):
        return False
    if not copy_access(decoded(profile))[0]:
        return False
    if historical:
        return True
    identity = decoded(raw) if raw else {}
    return (identity.get('member_code') == member and identity.get('account_id') == account
            and identity.get('version') == version and identity.get('login') == str(config['login'])
            and identity.get('server') == config['server'])
