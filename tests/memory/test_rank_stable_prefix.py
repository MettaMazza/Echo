"""Exercise the production prefix query with changing recall rankings."""
from pathlib import Path
import json
import re
import sqlite3

root = Path(__file__).resolve().parents[2]
scope_src = (root / 'app/archive/session_scope.ep').read_text(encoding='utf-8')
snap_src = (root / 'app/memory/context_snapshot.ep').read_text(encoding='utf-8')

# Extract live Fluid Prose session_scope_sql() and group prior_query from current .ep sources.
m_scope = re.search(r'To session_scope_sql returning Text\.\s*Give back ("(?:[^"\\]|\\.)*")', scope_src)
assert m_scope, 'Could not extract session_scope_sql() from app/archive/session_scope.ep'
scope = json.loads(m_scope.group(1))

m_prior = re.search(
    r'Change prior_query to ("(?:[^"\\]|\\.)*") joined with \(group_memory_session_sql\([^)]+\) joined with ("(?:[^"\\]|\\.)*")\)\.',
    snap_src,
)
assert m_prior, 'Could not extract group prior_query from app/memory/context_snapshot.ep'
prior_query = json.loads(m_prior.group(1)) + '1=1' + json.loads(m_prior.group(2))

db = sqlite3.connect(':memory:')
db.execute('CREATE TABLE echo_events(sequence INTEGER PRIMARY KEY,session TEXT,event TEXT,kind TEXT,payload TEXT,digest TEXT)')
db.execute('CREATE TABLE echo_group_sessions(session TEXT,group_id TEXT,revision TEXT)')
db.execute('CREATE TABLE echo_active_context(session TEXT,checkpoint TEXT)')
db.execute('CREATE TABLE echo_checkpoints(identity TEXT,source_end TEXT)')
db.execute("INSERT INTO echo_group_sessions VALUES('session-1','grp-1','rev-1')")
db.execute("INSERT INTO echo_group_sessions VALUES('branch','grp-1','rev-1')")

record = dict(identity='claim-1', quotation='retained exact passage', source_event='source-1', source_digest='digest-1', runtime_status='current')
eligible = dict(record, quotation='Before. retained exact passage After.')
payload = dict(run_id='first', revision='revision-1', base='selected recall, retained verbatim', content='selected recall, retained verbatim', records=[record])
db.execute('INSERT INTO echo_events VALUES(1,?,?,?,?,?)', ('session-1', 'snapshot-1', 'memory_context_snapshot', json.dumps(payload), 'snapshot-digest'))


def read_prior(records, session='session-1', revision='revision-1'):
    return db.execute(prior_query, (session, revision, 'second', json.dumps(records))).fetchone()


row = read_prior([eligible])
assert row is not None and row[0] == payload['base'], 'Changed semantic ranking must retain authorized previously selected passage'
assert read_prior([]) is None, 'Revoked/removed sources must invalidate retained prefix'
for field in ('source_event', 'source_digest', 'runtime_status'):
    assert read_prior([dict(eligible, **{field: 'changed'})]) is None, field
assert read_prior([dict(eligible, quotation='different words')]) is None
assert read_prior([eligible], session='sibling') is None

# Also verify session_scope_sql branch ancestry boundary directly.
db.execute(
    'INSERT INTO echo_events VALUES(2,?,?,?,?,?)',
    ('branch', 'branch-event', 'session_branch', json.dumps(dict(source='session-1', endpoint='snapshot-1', digest='snapshot-digest', sequence='1', mode='fork')), 'branch-digest'),
)
anc = db.execute(scope + 'SELECT session, boundary FROM scopes ORDER BY session', ('branch',)).fetchall()
assert ('session-1', 1) in anc and ('branch', 2) in anc, f'Unexpected branch ancestry: {anc}'
print('PASS: Fluid Prose rank-stable prefix and branch ancestry checks passed')
