"""Explicit, reversible account consolidation. Never delete customer records."""
import hashlib
import json
from pathlib import Path


def ensure_schema(c):
    c.run('ALTER TABLE members ADD COLUMN IF NOT EXISTS merged_into TEXT')
    c.run('''CREATE TABLE IF NOT EXISTS member_merge_backups(
        id TEXT PRIMARY KEY, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        encrypted_snapshot TEXT NOT NULL, sha256 TEXT NOT NULL,
        manifest TEXT NOT NULL, completed_at TIMESTAMPTZ)''')


def canonical_code(c, code):
    if not code:
        return code
    rows = c.run('SELECT code,merged_into FROM members WHERE UPPER(code)=UPPER(:code)', code=code)
    if not rows:
        return code
    original, target = rows[0]
    if not target:
        return original
    rows = c.run('SELECT code,merged_into FROM members WHERE code=:code', code=target)
    if len(rows) != 1 or rows[0][1]:
        raise RuntimeError('Invalid member consolidation target')
    return rows[0][0]


def quote(value):
    return '"' + value.replace('"', '""') + '"'


def references(c):
    rows = c.run("""SELECT table_name,column_name FROM information_schema.columns
      WHERE table_schema=current_schema() AND (column_name IN
      ('member_code','user_id','member_id','code_acces','owner_code','referrer_code',
       'referred_by','claimed_member','parrain_code','account_code')
       OR column_name LIKE '%member%code%') ORDER BY table_name,column_name""")
    fks = c.run("""SELECT t.relname,a.attname FROM pg_constraint k
      JOIN pg_class t ON t.oid=k.conrelid JOIN pg_namespace n ON n.oid=t.relnamespace
      JOIN pg_attribute a ON a.attrelid=k.conrelid AND a.attnum=ANY(k.conkey)
      WHERE k.contype='f' AND k.confrelid='members'::regclass AND n.nspname=current_schema()""")
    return sorted(set(tuple(x) for x in rows + fks))


def snapshot(c, pairs):
    """Capture account ownership, correspondence and transitive FK dependents.

    Query indexed identity columns; never scan unrelated trading payloads.
    Exact database JSON is retained, including encrypted stored credentials.
    """
    codes=sorted({code for pair in pairs for code in pair})
    emails=[];trials=[]
    for code in codes:
        emails += [r[0] for r in c.run('SELECT email FROM members WHERE code=:code',code=code) if r[0]]
        trials += [str(r[0]) for r in c.run('SELECT id FROM broker_trials WHERE member_code=:code',code=code)]
    refs=references(c)
    columns=c.run("SELECT table_name,column_name FROM information_schema.columns WHERE table_schema=current_schema()")
    selections={}
    for table,col in refs:
        selections.setdefault(table,[]).append((col,codes))
    selections.setdefault('members',[]).append(('code',codes))
    for table,col in columns:
        values = emails if col in {'email','recipient_email','broker_email'} else trials if col in {'trial_id','broker_trial_id'} else []
        if values and table!='member_merge_backups':
            selections.setdefault(table,[]).append((col,sorted(set(values))))
    result={}
    def fetch(table, conditions, params):
        rows=c.run('SELECT row_to_json(t)::text FROM '+quote(table)+' t WHERE '+' OR '.join(conditions),**params)
        if rows:
            result[table]=sorted(set(result.get(table,[]))|{r[0] for r in rows})
    for table,filters in sorted(selections.items()):
        if table=='member_merge_backups':continue
        conditions=[];params={}
        for col,values in filters:
            keys=[]
            for value in values:
                key='v'+str(len(params));params[key]=value;keys.append(':'+key)
            if keys:conditions.append(quote(col)+'::text IN ('+','.join(keys)+')')
        if conditions:fetch(table,conditions,params)
    # Follow every declared foreign key from captured records, including children
    # that carry only an event/job identifier rather than a member code.
    edges=c.run("""SELECT child.relname,parent.relname,
        array_agg(ca.attname ORDER BY keys.ord),array_agg(pa.attname ORDER BY keys.ord)
      FROM pg_constraint k JOIN pg_class child ON child.oid=k.conrelid
      JOIN pg_namespace n ON n.oid=child.relnamespace
      JOIN pg_class parent ON parent.oid=k.confrelid
      JOIN LATERAL unnest(k.conkey,k.confkey) WITH ORDINALITY keys(cc,pc,ord) ON TRUE
      JOIN pg_attribute ca ON ca.attrelid=child.oid AND ca.attnum=keys.cc
      JOIN pg_attribute pa ON pa.attrelid=parent.oid AND pa.attnum=keys.pc
      WHERE k.contype='f' AND n.nspname=current_schema()
      GROUP BY k.oid,child.relname,parent.relname""")
    processed=set()
    while True:
        changed=False
        for child,parent,child_cols,parent_cols in edges:
            for raw in list(result.get(parent,[])):
                key=(child,parent,tuple(child_cols),raw)
                if key in processed:continue
                processed.add(key);record=json.loads(raw)
                if any(record.get(col) is None for col in parent_cols):continue
                params={'p'+str(i):str(record[col]) for i,col in enumerate(parent_cols)}
                conditions=[' AND '.join(quote(col)+'::text=:p'+str(i) for i,col in enumerate(child_cols))]
                before=len(result.get(child,[]));fetch(child,conditions,params)
                changed = changed or len(result.get(child,[]))>before
        if not changed:break
    return {'pairs':[list(pair) for pair in pairs],'tables':result}


def consolidate(c, pairs, *, backup_id, backup_directory, encrypt, decrypt):
    """Caller owns transaction; encrypted verified backup precedes every mutation.

    Conflicting historical email records remain on archived codes: their original
    IDs, provider references and timestamps are never rewritten or deleted.
    """
    if c.run('SELECT 1 FROM member_merge_backups WHERE id=:id',id=backup_id):
        raise ValueError('Backup identifier already used')
    for old,new in pairs:
        rows = c.run('SELECT code,email,merged_into FROM members WHERE code IN (:a,:b) ORDER BY code FOR UPDATE',a=old,b=new)
        if len(rows)!=2 or any(r[2] for r in rows) or not rows[0][1] or rows[0][1].strip().lower()!=rows[1][1].strip().lower():
            raise ValueError('Accounts are not an unmerged matching identity')
    data = snapshot(c,pairs)
    raw = json.dumps(data,ensure_ascii=False,sort_keys=True,separators=(',',':'))
    digest = hashlib.sha256(raw.encode()).hexdigest()
    encrypted = encrypt(raw)
    if decrypt(encrypted)!=raw or encrypted==raw:
        raise RuntimeError('Encrypted backup verification failed')
    directory = Path(backup_directory);directory.mkdir(parents=True,exist_ok=True,mode=0o700)
    path = directory/(backup_id+'.enc')
    with path.open('x') as f:
        path.chmod(0o600);f.write(encrypted);f.flush()
        import os
        os.fsync(f.fileno())
    if hashlib.sha256(decrypt(path.read_text()).encode()).hexdigest()!=digest:
        raise RuntimeError('Backup file verification failed')
    manifest={t:len(rows) for t,rows in data['tables'].items()}
    c.run('INSERT INTO member_merge_backups(id,encrypted_snapshot,sha256,manifest) VALUES(:id,:body,:sha,:manifest)',id=backup_id,body=encrypted,sha=digest,manifest=json.dumps(manifest))
    refs=references(c);moves=[];preserved=[]
    for old,new in pairs:
        for table,col in refs:
            if table=='marketing_contacts':
                continue
            count=c.run('SELECT COUNT(*) FROM '+quote(table)+' WHERE '+quote(col)+'::text=:old',old=old)[0][0]
            if not count:
                continue
            historical_keys = {
                'marketing_email_log': ('journey','stage','reference_key'),
                'renewal_email_log': ('expiry_date','stage'),
            }.get(table)
            guard = ''
            if historical_keys:
                equal = ' AND '.join('d.'+quote(k)+' IS NOT DISTINCT FROM s.'+quote(k) for k in historical_keys)
                guard = ' AND NOT EXISTS (SELECT 1 FROM '+quote(table)+' d WHERE d.'+quote(col)+'=:new AND '+equal+')'
            c.run('UPDATE '+quote(table)+' s SET '+quote(col)+'=:new WHERE s.'+quote(col)+'::text=:old'+guard,new=new,old=old)
            remaining=c.run('SELECT COUNT(*) FROM '+quote(table)+' WHERE '+quote(col)+'::text=:old',old=old)[0][0]
            if remaining:
                preserved.append({'table':table,'column':col,'rows':remaining})
            if count>remaining:
                moves.append({'table':table,'column':col,'rows':count-remaining})
        c.run('''UPDATE marketing_contacts k SET
          unsubscribed_at=COALESCE(k.unsubscribed_at,s.unsubscribed_at),
          consent_at=COALESCE(k.consent_at,s.consent_at),updated_at=NOW()
          FROM marketing_contacts s WHERE k.member_code=:new AND s.member_code=:old''',new=new,old=old)
        # Archived contacts cannot enter automation, while signed preference links
        # resolve to the canonical contact before reading or changing preferences.
        c.run("UPDATE marketing_contacts SET email='',segment='merged',unsubscribed_at=COALESCE(unsubscribed_at,NOW()) WHERE member_code=:old",old=old)
        records={r[0]:json.loads(r[1]) for r in c.run('SELECT code,row_to_json(m)::text FROM members m WHERE code IN (:a,:b)',a=old,b=new)}
        def history(row):
            value=row.get('historique') or []
            return json.loads(value) if isinstance(value,str) else value
        combined=history(records[new])+history(records[old])
        c.run('UPDATE members SET historique=:hist WHERE code=:new',hist=json.dumps(combined,ensure_ascii=False),new=new)
        # Copy only the trial mirror; entitlements and all canonical settings stay unchanged.
        c.run('''UPDATE members SET broker_trial_id=t.id,broker_trial_status=t.status,
          broker_trial_approved_at=t.approved_at,broker_trial_until=t.ends_at
          FROM broker_trials t WHERE members.code=:new AND t.member_code=:new''',new=new)
        c.run('''UPDATE members SET merged_into=:new,email=NULL,email_verified_at=NULL,
          actif=FALSE,copy_actif=FALSE,admin_suspended=TRUE WHERE code=:old''',new=new,old=old)
        if canonical_code(c,old)!=new:
            raise RuntimeError('Alias verification failed')
    c.run('UPDATE member_merge_backups SET completed_at=NOW() WHERE id=:id',id=backup_id)
    return {'backup_id':backup_id,'sha256':digest,'backup_file':str(path),'manifest':manifest,'moved':moves,'historical_rows_preserved_on_alias':preserved}
