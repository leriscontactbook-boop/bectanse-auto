"""Durable native evidence transport over the existing authenticated worker API.

Evidence publication alone grants no permission. Explicit member ON may release
a matching bundle after all server controls pass; administrative suspension vetoes it.
"""
import json,time
from datetime import datetime,timezone
from . import real_control as rc
from .account_observation import canonical
from .qualification_version import authorization_digest
from .executor_maintenance import admitting

SCHEMA=("""CREATE TABLE IF NOT EXISTS copy_native_reviews(
 id TEXT PRIMARY KEY,member_code TEXT NOT NULL REFERENCES members(code),
 account_id BIGINT NOT NULL,version BIGINT NOT NULL,configuration_digest TEXT NOT NULL,
 worker_id TEXT NOT NULL,qualification_digest TEXT NOT NULL,bundle JSONB NOT NULL,
 expires_at TIMESTAMPTZ NOT NULL,received_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""",
 "CREATE INDEX IF NOT EXISTS copy_native_reviews_member ON copy_native_reviews(member_code,received_at DESC)")

from .native_preflight_review import materialize_bundle as materialize


def unpack(bundle,now=None):
    from .operational_release import evidence
    with materialize(bundle) as root:return evidence(bundle['evidence_id'],root,now)


def load(c,member,identifier,now=None):
    rows=c.run('SELECT bundle FROM copy_native_reviews WHERE member_code=:m AND id=:i',m=member,i=identifier)
    return unpack(rc.decoded(rows[0][0]),now) if rows else None


def _scope_rows(bundle, proof):
    matrix=json.loads(bundle['files'][proof['matrix']['artifact']])
    from .compatibility import number
    return {
        row['scope']['source_symbol']: (
            row['scope']['target_symbol'],
            {**row['restrictions'], 'max_volume': number(row['restrictions']['max_volume'])},
        )
        for row in matrix['records']
    }


def _preserves_scope(c, member, current_qualification, bundle, proof):
    previous=c.run('''SELECT bundle FROM copy_native_reviews
        WHERE member_code=:m AND qualification_digest=:q ORDER BY received_at DESC LIMIT 1''',
        m=member,q=current_qualification)
    if not previous:
        return False
    old=rc.decoded(previous[0][0])
    old_proof=json.loads(old['files'][old['evidence_id']+'.json'])
    before=_scope_rows(old,old_proof)
    after=_scope_rows(bundle,proof)
    if not before or not after:
        return False
    if all(after.get(symbol)==policy for symbol,policy in before.items()):
        return True
    # A closed market must not veto an independent, already approved pair.
    # Never shrink a live release or change any retained contract or limit.
    # This runs inside the member lock at upload, staging and installation.
    # unpack() independently validates the signed native pair. A disjoint
    # session (e.g. weekend BTC) may replace an expired, flat scope only.
    # Never remap an installed source or reuse a target for another source.
    installed_targets={target for target, _ in before.values()}
    targets=set()
    for symbol, (target, limits) in after.items():
        if target in targets:
            return False
        targets.add(target)
        if symbol in before:
            if before[symbol] != (target, limits):
                return False
        elif (target in installed_targets or
              not all(limits == prior for _, prior in before.values())):
            return False
    if (proof.get('member_code')!=member or any(proof.get(k) is None or
            old_proof.get(k)!=proof[k] for k in ('account_id','configuration_digest','master')) or
            old_proof['target_review']['identity']!=proof['target_review']['identity']):
        return False
    if rc.pending(c,member):
        return False
    rows=c.run("""SELECT o.payload FROM copy_real_releases r
        JOIN copy_real_controls t ON t.member_code=r.member_code
        JOIN copy_real_observations o ON o.member_code=t.member_code
            AND o.account_id=t.account_id AND o.version=t.version
        WHERE r.member_code=:m AND r.qualification_digest=:q
          AND r.configuration_digest=:d AND r.expires_at<=clock_timestamp()
          AND t.account_id=:a AND t.desired='ACTIVE'
          AND o.received_at>=clock_timestamp()-INTERVAL '30 seconds'""",
        m=member,q=current_qualification,d=proof['configuration_digest'],a=proof['account_id'])
    if len(rows)!=1:
        return False
    observation=rc.decoded(rows[0][0])
    now=time.time()
    return (observation.get('source')=='MT5_TERMINAL'
            and observation.get('positions')==[]
            and 0<=now-observation['observed_at']<=30 and now<observation['expires_at'])


def publish(c,worker,data):
    member=data['member_code'];bundle=data['bundle'];now=time.time()
    with rc.transaction(c,member):
        if rc.session(c,worker,data) in rc.OBSERVATION_QUALIFICATIONS:
            raise ValueError(rc.OBSERVATION_ONLY_REASON)
        proof=unpack(bundle,now)
        if proof.get('schema')!='BECTANSE_NATIVE_PREFLIGHT_REVIEW_V1':raise ValueError('SIGNED_PREFLIGHT_REQUIRED')
        if proof.get('worker_id')!=worker or proof.get('member_code')!=member:raise ValueError('PREFLIGHT_OWNER_CHANGED')
        a,v,p,d=rc.current(c,member)
        expected=rc.plan(c,dict(code=member,account=a,version=v),observation_modes=(0,2))
        if (proof['target_review']['identity']!=expected['identity'] or proof['configuration_digest']!=d
            or proof['master']!={k:expected['master'][k] for k in ('login','server')}
            or (data['account_id'],data['version'])!=(a,v)):raise ValueError('PREFLIGHT_CONFIGURATION_CHANGED')
        release=c.run('SELECT qualification_digest FROM copy_real_releases WHERE member_code=:m AND configuration_digest=:d',
                      m=member,d=d)
        if release and not _preserves_scope(c,member,release[0][0],bundle,proof):
            # Captures covering only part of the reviewed scope need a new
            # observation. A durable receipt would suppress that next attempt.
            raise ValueError('PREFLIGHT_UPLOAD_STALE')
        existing=c.run('SELECT bundle FROM copy_native_reviews WHERE id=:i',i=bundle['evidence_id'])
        if existing:
            if canonical(rc.decoded(existing[0][0]))!=canonical(bundle):raise ValueError('PREFLIGHT_ID_REUSED')
            if not release:
                authorize_member_request(c,worker,data)
            return {'stored':True,'evidence_id':bundle['evidence_id'],'execution_enabled':False}
        if not 0<=now-proof['observed_at']<=15:raise ValueError('PREFLIGHT_UPLOAD_STALE')
        q=authorization_digest(proof['qualification_digest'],proof['executor_digest'])
        c.run('''INSERT INTO copy_native_reviews(id,member_code,account_id,version,configuration_digest,
          worker_id,qualification_digest,bundle,expires_at) VALUES(:i,:m,:a,:v,:d,:w,:q,CAST(:b AS JSONB),:e)''',
          i=bundle['evidence_id'],m=member,a=a,v=v,d=d,w=worker,q=q,b=json.dumps(bundle),
          e=datetime.fromtimestamp(proof['expires_at'],timezone.utc))
        # First admission is unchanged. For a renewal, retain the installed
        # release until the same executor polls with the new qualification.
        if not release:
            authorize_member_request(c,worker,data)
        return {'stored':True,'evidence_id':bundle['evidence_id'],'execution_enabled':False}


def candidate(c,member):
    a,v,_,d=rc.current(c,member)
    rows=c.run('''SELECT id,bundle FROM copy_native_reviews WHERE member_code=:m AND account_id=:a
        AND version=:v AND configuration_digest=:d AND expires_at>NOW() ORDER BY received_at DESC LIMIT 1''',m=member,a=a,v=v,d=d)
    if not rows:return None
    proof=unpack(rc.decoded(rows[0][1]))
    bundle=rc.decoded(rows[0][1]);matrix=json.loads(bundle['files'][proof['matrix']['artifact']])
    return dict(evidence_id=rows[0][0],version=v,expires_at=proof['expires_at'],
        instruments=[{'source':r['scope']['source_symbol'],'target':r['scope']['target_symbol']} for r in matrix['records']],
        execution_validation=proof['execution_validation'])


def approved(c,worker,data):
    with rc.transaction(c,data['member_code']):
        if rc.session(c,worker,data) in rc.OBSERVATION_QUALIFICATIONS:
            raise ValueError(rc.OBSERVATION_ONLY_REASON)
        a,v,_,d=rc.current(c,data['member_code'])
        if (a,v)!=(data['account_id'],data['version']):raise ValueError('CONFIGURATION_CHANGED')
        staged=authorize_member_request(c,worker,data)
        if staged is not None:
            return {'bundle':staged,'execution_enabled':False}
        rows=c.run('''SELECT n.bundle FROM copy_native_reviews n JOIN copy_real_releases r
            ON r.member_code=n.member_code AND r.configuration_digest=n.configuration_digest
            AND r.qualification_digest=n.qualification_digest
            WHERE n.member_code=:m AND n.account_id=:a AND n.version=:v AND n.configuration_digest=:d
            AND n.worker_id=:w AND n.expires_at>NOW() AND r.expires_at>NOW() ORDER BY n.received_at DESC LIMIT 1''',
            m=data['member_code'],a=a,v=v,d=d,w=worker)
        return {'bundle':rc.decoded(rows[0][0]) if rows else None,'execution_enabled':False}


def authorize_member_request(c,worker,data,*,installed=None):
    """Inside the member transaction: technical release after ON, or renewal for existing copies.

    Stage a renewal for download while the existing release is still usable.
    Commit only when poll presents the installed proof under the same member
    lock as the executor session. Uncertain operations always veto renewal.
    """
    if not admitting(c, hold_until_commit=True):
        return
    member=data['member_code']
    a,v,p,d=rc.current(c,member)
    controls=c.run(f'SELECT desired,{rc.ACTIVATION_EXPIRED} FROM copy_real_controls WHERE member_code=:m AND account_id=:a AND version=:v',m=member,a=a,v=v)
    if not controls:return
    existing=c.run('SELECT qualification_digest FROM copy_real_releases WHERE member_code=:m AND configuration_digest=:d',m=member,d=d)
    desired, activation_expired = controls[0]
    retry_first_proof = desired == 'ACTIVE' and activation_expired
    maintaining = desired != 'ACTIVE' or (activation_expired and not retry_first_proof)
    if (maintaining or installed is not None) and not existing:return
    if rc.pending(c,member):return
    try:rc.eligibility(c,member,require_release=False,management=bool(existing))
    except (ValueError,RuntimeError):return
    prior=existing[0][0] if existing else None
    rows=c.run('''SELECT id,bundle,qualification_digest,expires_at FROM copy_native_reviews n
        WHERE member_code=:m AND account_id=:a AND version=:v AND configuration_digest=:d
        AND worker_id=:w AND expires_at>NOW()
        AND (CAST(:installed AS text) IS NULL OR qualification_digest=:installed)
        AND (CAST(:prior AS text) IS NULL OR received_at > COALESCE((
            SELECT MAX(received_at) FROM copy_native_reviews p WHERE p.member_code=n.member_code
            AND p.configuration_digest=n.configuration_digest AND p.qualification_digest=:prior
        ),'-infinity'::timestamptz))
        ORDER BY received_at DESC LIMIT 1''',m=member,a=a,v=v,d=d,w=worker,
        installed=installed,prior=prior)
    if not rows:return
    identifier,raw,q,expiry=rows[0]
    bundle=rc.decoded(raw)
    proof=unpack(bundle)
    if existing and not _preserves_scope(c,member,prior,bundle,proof):
        return
    expected=rc.plan(c,dict(code=member,account=a,version=v),observation_modes=(0,2))
    from .preflight_volume import matches
    if (proof.get('schema')!='BECTANSE_NATIVE_PREFLIGHT_REVIEW_V1'
        or proof.get('worker_id')!=worker or proof.get('member_code')!=member
        or proof['configuration_digest']!=d or proof['target_review']['identity']!=expected['identity']
        or proof['master']!={k:expected['master'][k] for k in ('login','server')}
        or not matches(proof,p['settings'])
        or q!=authorization_digest(proof['qualification_digest'],proof['executor_digest'])):
        raise ValueError('PREFLIGHT_CONFIGURATION_CHANGED')
    if existing and installed is None:
        return bundle
    if retry_first_proof:
        # A late first native review can complete a persisted ON request.
        # Validation above has already checked current consent, risk,
        # exact bindings and genuine fresh broker evidence. The release
        # written below makes this recovery a single attempt per version.
        restarted = c.run(f"""UPDATE copy_real_controls
            SET activation_started_at=clock_timestamp(),
                confirmed='REQUEST_RECEIVED',confirmed_at=NULL
            WHERE member_code=:m AND account_id=:a AND version=:v
              AND desired='ACTIVE' AND ({rc.ACTIVATION_EXPIRED})
            RETURNING member_code""",m=member,a=a,v=v)
        if not restarted:
            return
    actor='policy:MEMBER_ON_NATIVE_CHECKS_V1'
    c.run('''INSERT INTO copy_real_releases VALUES(:m,:d,:q,:actor,:expiry)
        ON CONFLICT(member_code) DO UPDATE SET configuration_digest=EXCLUDED.configuration_digest,
        qualification_digest=EXCLUDED.qualification_digest,approved_by=EXCLUDED.approved_by,expires_at=EXCLUDED.expires_at''',
        m=member,d=d,q=q,actor=actor,expiry=expiry)
    c.run('INSERT INTO copy_admin_events(action,target,actor) VALUES(:action,:m,:actor)',
          action='MEMBER_ON_TECHNICAL_RELEASE:'+identifier,m=member,actor=actor)
    return bundle


def same_executor(c,member,qualification,bundle):
    """Only already-verified reviews; never an independent admission decision."""
    rows=c.run('SELECT bundle FROM copy_native_reviews WHERE member_code=:m AND qualification_digest=:q ORDER BY received_at DESC LIMIT 1',m=member,q=qualification)
    if not rows:return False
    try:
        old=rc.decoded(rows[0][0])
        before=json.loads(old['files'][old['evidence_id']+'.json'])['executor_digest']
        after=json.loads(bundle['files'][bundle['evidence_id']+'.json'])['executor_digest']
        return isinstance(before,str) and len(before)==64 and before==after
    except (KeyError,TypeError,ValueError):
        return False
