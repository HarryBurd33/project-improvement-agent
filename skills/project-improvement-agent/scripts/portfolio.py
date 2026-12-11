#!/usr/bin/env python3
"""Private portfolio records. No source crawler, model calls or project mutations."""
import argparse
import contextlib
import copy
import fcntl
import hashlib
import json
import os
import re
from pathlib import Path
import tempfile
import time
import uuid

VERSION = 1
LIMITS = dict(seconds=1800, actions=120, projects=300, materials=30,
              bytes=2097152, calls=40, deep_reviews=3)
FACETS = {
    'software': ['purpose', 'implementation', 'validation', 'limitations'],
    'skill': ['purpose', 'implementation', 'validation', 'limitations'],
    'agent': ['purpose', 'implementation', 'validation', 'limitations'],
    'writing': ['purpose', 'draft', 'sources', 'audience'],
    'research': ['question', 'method', 'evidence', 'limitations'],
    'coursework': ['objectives', 'work', 'feedback', 'gaps'],
    'design': ['purpose', 'output', 'validation', 'limitations'],
    'other': ['purpose', 'output', 'validation', 'limitations'],
}
PROMPT_FIELDS = ['context', 'targets', 'outcome', 'scope', 'constraints', 'preserve', 'verification']
LAYER_STATES = ('not started', 'partially implemented', 'implemented but unverified', 'verified complete', 'unknown')
KINDS = ('user_request', 'accepted_change', 'assistant_proposal', 'opportunity')
HOLDS = ('deferred', 'rejected', 'superseded')


def need(condition, message):
    if not condition:
        raise ValueError(message)


def nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def versioned(value):
    return nonempty(value) or type(value) is int


def stable(kind, identity):
    need(nonempty(identity), 'stable native identity required')
    return kind + '-' + hashlib.sha256(identity.encode()).hexdigest()[:20]


def now():
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())


def safe(path):
    p = Path(path).expanduser().absolute()
    need('..' not in p.parts, 'parent traversal refused')
    for part in [*reversed(p.parents), p]:
        need(not part.is_symlink(), 'symlink path refused')
    return p


def atomic(path, value):
    data = (json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False) + '\n').encode()
    fd, name = tempfile.mkstemp(prefix='.write-', dir=str(path.parent))
    try:
        with os.fdopen(fd, 'wb') as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(name, path)
        directory = os.open(str(path.parent), os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def envelope(data):
    raw = json.dumps(data, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()
    return {'sha256': hashlib.sha256(raw).hexdigest(), 'data': data}


def load(path):
    x = json.loads(path.read_text())
    need(x == envelope(x['data']), 'state checksum mismatch; inspect previous.json before recovery')
    need(x['data']['schema_version'] == VERSION, 'unsupported state schema')
    return x['data']


class Store:
    def __init__(self, path):
        self.path = safe(path)
        package = Path(__file__).resolve().parents[1]
        need(self.path != package and package not in self.path.parents,
             'private state must be outside reusable package')

    def init(self):
        self.path.mkdir(mode=0o700, parents=True, exist_ok=False)
        d = dict(schema_version=VERSION, created_at=now(), projects={}, sources={},
                 materials={}, evidence={}, findings={}, associations=[], runs=[], active=None)
        atomic(self.path / 'state.json', envelope(d))
        return self.path.as_posix()

    @contextlib.contextmanager
    def transaction(self):
        need(self.path.is_dir(), 'initialize private state first')
        safe(self.path / 'lock')
        fd = os.open(str(self.path / 'lock'), os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(fd, 'w') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            d = load(safe(self.path / 'state.json'))
            yield d
            atomic(safe(self.path / 'previous.json'), load_envelope(self.path / 'state.json'))
            atomic(self.path / 'state.json', envelope(d))

    def read(self):
        return load(safe(self.path / 'state.json'))

    def start(self, mode=None, owner='', checks=None, limits=None, scope=None):
        need(mode in (None, 'broad', 'comprehensive', 'focused'), 'invalid mode')
        need(nonempty(owner), 'current owner required')
        need(isinstance(checks, list) and checks and all(isinstance(c, dict) and
                           nonempty(c.get('id')) and nonempty(c.get('expected')) and
                           nonempty(c.get('method')) for c in checks), 'freeze checks before run')
        need(len({c['id'] for c in checks}) == len(checks), 'frozen check IDs must be unique')
        with self.transaction() as d:
            need(d['active'] is None, 'active run exists; reconcile exact owner/token, never steal')
            if mode is None:
                mode = d['runs'][-1]['mode'] if d['runs'] else 'broad'
                if scope is None and d['runs']:
                    scope = d['runs'][-1].get('scope')
            if mode == 'focused':
                need(isinstance(scope, dict) and nonempty(scope.get('chat')) and
                     nonempty(scope.get('basis')), 'focused scope needs current chat and identity basis')
                need(scope.get('project') is None or nonempty(scope['project']), 'invalid project identity')
            run_id = str(uuid.uuid4())
            selection = dict(mode=mode, scope=scope)
            for pid, project in d['projects'].items():
                if not in_scope(d, selection, pid):
                    continue
                invalidate_review(d, project, run_id)
            for finding in d['findings'].values():
                if not in_scope(d, selection, finding['project']):
                    continue
                if not all(fresh(d, eid, run_id) for eid in finding['evidence']):
                    finding['stale'] = True
            bounds = dict(LIMITS)
            if limits:
                need(set(limits) <= set(bounds), 'unknown limit')
                need(all(type(x) is int and x > 0 for x in limits.values()), 'finite positive limits required')
                need(all(x <= LIMITS[k] for k, x in limits.items()), 'helper limits may only be lowered')
                bounds.update(limits)
            r = dict(id=run_id, token=str(uuid.uuid4()), owner=owner, mode=mode,
                     started=now(), epoch=time.time(), limits=bounds, used=dict.fromkeys(bounds, 0),
                     checks=[dict(c, status='not_run', evidence=[], observed=None) for c in checks],
                     status='active', scope=copy.deepcopy(scope), baseline={k:dict(revision=v['revision'],decision=v['decision']) for k,v in d['findings'].items() if in_scope(d, selection, v['project'])}, events=[])
            d['active'] = r
        return copy.deepcopy(r)

    def event(self, token, event):
        need(len(json.dumps(event).encode()) <= 2097152, 'event too large')
        with self.transaction() as d:
            r = d['active']
            need(r and token == r['token'], 'exact active token required')
            need(time.time() - r['epoch'] <= r['limits']['seconds'], 'time limit reached; finish partial')
            need(r['used']['actions'] < r['limits']['actions'], 'action limit reached; finish partial')
            result = apply(d, r, event)
            r['used']['actions'] += 1
            r['events'].append(dict(at=now(), op=event['op'], result=result))
            for key in r['limits']:
                if key != 'seconds':
                    need(r['used'][key] <= r['limits'][key], key + ' limit reached; event rolled back')
        return result

    def finish(self, token, next_action, verification, results, reason='manual boundary'):
        need(nonempty(next_action) and nonempty(verification), 'verified continuation point required')
        with self.transaction() as d:
            r = d['active']
            need(r and token == r['token'], 'exact active token required')
            need(set(results) == {c['id'] for c in r['checks']}, 'result required for every frozen check')
            for c in r['checks']:
                x = results[c['id']]
                need(x.get('status') in ('passed', 'failed', 'partial', 'blocked', 'not_run'), 'invalid result')
                need(nonempty(x.get('observed')), 'actual observation required')
                need(isinstance(x.get('evidence'), list), 'evidence list required')
                need(x['status'] != 'passed' or (x['evidence'] and all(
                    nonempty(item) or (isinstance(item, dict) and item) for item in x['evidence'])),
                    'pass requires evidence')
                c.update({k:x[k] for k in ('status', 'evidence', 'observed')})
            r.update(status='finished', finished=now(), reason=reason,
                     next_action=next_action, verification=verification)
            r['used']['seconds'] = round(time.time() - r['epoch'], 3)
            d['runs'].append(r)
            d['active'] = None
        return summary(d)


def load_envelope(path):
    load(path)
    return json.loads(path.read_text())


def apply(d, r, e):
    e = copy.deepcopy(e)
    if 'project' in e:
        e['project'] = canonical(d, e['project'])
    op = e['op']
    if r['mode'] == 'focused':
        identity = scope_identity(r)
        if op == 'project':
            need(e['identity'] == identity, 'project outside focused scope')
        if 'project' in e:
            need(in_scope(d, r, e['project']), 'project outside focused scope')
        if op == 'association':
            need(all(in_scope(d, r, x) for x in (e['left'], e['right'])),
                 'association outside focused scope')
        if op == 'decision':
            need(in_scope(d, r, d['findings'][e['finding']]['project']), 'decision outside focused scope')
        if op == 'source':
            sid = stable('source', e['identity'])
            need(source_in_scope(d, r, sid),
                 'source shared with or outside focused scope; record a separate scoped observation')
        if op in ('material', 'evidence'):
            mid = stable('material', e['identity']) if op == 'material' else e['material']
            need(material_in_scope(d, r, mid),
                 'material shared with or outside focused scope; record a separate scoped observation')
            if op == 'material':
                old = d['materials'].get(mid)
                if old is None or e['source'] != old['source']:
                    need(source_in_scope(d, r, e['source']),
                         'new material source outside focused scope; record a separate scoped observation')
    if op == 'requirement':
        return requirement(d, r, e)
    if op == 'usage':
        for k,v in e['counts'].items():
            need(k in ('bytes', 'calls') and type(v) is int and v >= 0, 'invalid usage charge')
            r['used'][k] += v
        return 'charged'
    if op == 'source':
        need(e['discovery'] in ('complete', 'partial', 'blocked', 'unknown'), 'invalid discovery')
        need(nonempty(e['scope']) and nonempty(e['limits']), 'source boundary and limitations required')
        sid = stable('source', e['identity'])
        prior = d['sources'].get(sid, {})
        cursor = e.get('cursor')
        if ('cursor' not in e and prior.get('scope') == e['scope']
                and e['discovery'] in ('blocked', 'unknown')):
            cursor = prior.get('cursor')
        d['sources'][sid] = dict(identity=e['identity'], scope=e['scope'], discovery=e['discovery'],
            limits=e['limits'], cursor=cursor, observed_at=now(), run=r['id'])
        return sid
    if op == 'project':
        pid = canonical(d, stable('project', e['identity']))
        need(e['type'] in FACETS and nonempty(e['title']), 'project title/type required')
        need(e['source'] in d['sources'], 'known source required')
        if pid not in d['projects']:
            r['used']['projects'] += 1
            d['projects'][pid] = dict(identity=e['identity'], title=e['title'], type=e['type'],
                sources=[e['source']], aliases=[], status='inventoried', assessment=None,
                reviews=[], questions=[], next_action='Read purpose and representative output')
        elif e['source'] not in d['projects'][pid]['sources']:
            d['projects'][pid]['sources'].append(e['source'])
        return canonical(d, pid)
    if op == 'material':
        need(e['source'] in d['sources'], 'known source required')
        mid = stable('material', e['identity'])
        old = d['materials'].get(mid)
        m = dict(identity=e['identity'], source=e['source'], locator=e['locator'],
                 version=e.get('version'), observed_at=now(), run=r['id'], observation_id=str(uuid.uuid4()))
        need(nonempty(m['locator']), 'material locator required')
        need(m['version'] is None or versioned(m['version']), 'use a content hash, provider revision or null')
        d['materials'][mid] = m
        if old and (old['version'] != m['version'] or m['version'] is None):
            for pid, p in d['projects'].items():
                if not in_scope(d, r, pid):
                    continue
                invalidate_review(d, p, r['id'])
            for f in d['findings'].values():
                if not in_scope(d, r, f['project']):
                    continue
                if any(d['evidence'][eid]['material'] == mid for eid in f['evidence']):
                    f['stale'] = True
        return mid
    if op == 'evidence':
        need(e['project'] in d['projects'] and e['material'] in d['materials'], 'known project/material required')
        need(nonempty(e['location']) and nonempty(e['observation']), 'actual examined boundary and observation required')
        m = d['materials'][e['material']]
        identity = [e['project'], e['material'], m['version'], e['location'], e['observation'],
                    e.get('role', 'artifact'), r['id']]
        if not versioned(m['version']):
            identity.append(m['observation_id'])  # Never rewrite an earlier unversioned read.
        eid = stable('evidence', json.dumps(identity))
        r['used']['materials'] += int(not any(v['material'] == e['material'] and v['run'] == r['id'] for v in d['evidence'].values()))
        role = e.get('role', 'artifact')
        need(role in ('user', 'assistant', 'artifact', 'acceptance', 'installation', 'release'), 'invalid evidence role')
        d['evidence'][eid] = dict(project=e['project'], material=e['material'], version=m['version'], role=role,
            material_observation=m['observation_id'],location=e['location'], observation=e['observation'], examined_at=now(), run=r['id'])
        return eid
    if op in ('assess', 'review'):
        p = d['projects'][e['project']]
        ids = e['evidence']
        need(isinstance(ids, list) and ids and all(x in d['evidence'] and d['evidence'][x]['project'] == e['project'] for x in ids), 'examined project evidence required')
        need(nonempty(e['conclusion']), 'reasoned conclusion required')
        need(all(fresh(d, x, r['id']) for x in ids), 'stale evidence cannot establish assessment or depth')
        if op == 'assess':
            p['assessment'] = dict(conclusion=e['conclusion'], evidence=ids, at=now())
            if p['status'] == 'inventoried' or (p['status'] == 'needs_recheck' and not p['reviews']):
                p['status'] = 'assessed'
        else:
            facets = e['facets']
            need(all(k in facets and facets[k] and set(facets[k]) <= set(ids) for k in FACETS[p['type']]), 'all type depth facets require examined evidence')
            need(nonempty(e['next_action']) and isinstance(e['questions'], list), 'next action and outstanding questions required')
            r['used']['deep_reviews'] += 1
            p['reviews'].append(dict(evidence=ids, facets=facets, conclusion=e['conclusion'], at=now(), run=r['id']))
            p.update(status='deep', questions=e['questions'], next_action=e['next_action'])
        return e['project']
    if op == 'finding':
        need(e['project'] in d['projects'], 'known project required')
        need(e['kind'] in ('observed', 'inferred', 'speculative'), 'separate fact/inference/speculation')
        need(e['confidence'] in ('low', 'medium', 'high'), 'confidence required')
        need(e['evidence'] and all(x in d['evidence'] and d['evidence'][x]['project'] == e['project'] for x in e['evidence']), 'finding requires examined project evidence')
        for field in ('problem', 'improvement', 'benefit', 'effort', 'tradeoffs', 'dependencies', 'questions', 'ranking_reason'):
            need(nonempty(e.get(field)), 'finding requires ' + field)
        need(all(nonempty(e['prompt'].get(k)) for k in PROMPT_FIELDS), 'standalone prompt fields required')
        scores = e['scores']
        need(set(scores) == {'benefit','relevance','evidence','urgency','effort','risk'}, 'ranking dimensions required')
        need(all(type(x) is int and 0 <= x <= 3 for x in scores.values()), 'ranking estimates must be 0..3')
        fid = next((key for key,value in d['findings'].items() if value['project']==e['project'] and value['key']==e['key']),stable('finding', e['project'] + ':' + e['key']))
        previous = d['findings'].get(fid)
        evidence_signature = sorted({json.dumps({k:d['evidence'][eid][k] for k in ('material','version','location','observation')},sort_keys=True) for eid in e['evidence']})
        content = {k:v for k,v in e.items() if k not in ('op','evidence','reopen_reason')}
        content['evidence_signature'] = evidence_signature
        revision = hashlib.sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()
        f = copy.deepcopy(e)
        f.update(revision=revision, evidence_signature=evidence_signature,
                 stale=not all(fresh(d,x,r['id']) for x in e['evidence']),
                 at=now(), run=r['id'], decision='proposed', history=[])
        if previous:
            f['decision'], f['history'] = previous['decision'], previous['history']
            # Compare with the evidence at the decision, not the last ingestion.
            # Removing, repeating and then restoring records is not new support.
            if f['decision'] in ('rejected', 'resolved'):
                f['decision_signature'] = previous.get('decision_signature', previous.get('evidence_signature', []))
            if (f['decision'] in ('rejected','resolved') and not f['stale']
                    and set(evidence_signature).difference(f['decision_signature']) and nonempty(e.get('reopen_reason'))):
                f['history'].append(dict(decision='reopened',at=now(),reason=e['reopen_reason'],previous=f['decision']))
                f['decision']='proposed'
                del f['decision_signature']
        f['score'] = sum(scores[k]*w for k,w in dict(benefit=3,relevance=2,evidence=2,urgency=1,effort=-1,risk=-1).items())
        d['findings'][fid] = f
        return fid
    if op == 'decision':
        f=d['findings'][e['finding']]
        need(e['decision'] in ('rejected','resolved','accepted','deferred','proposed'), 'invalid decision')
        need(nonempty(e['reason']) and nonempty(e['source']), 'decision needs current source and reason')
        if e['decision']=='resolved':
            need(e.get('evidence') and all(x in d['evidence'] and d['evidence'][x]['project']==f['project'] and fresh(d,x,r['id']) for x in e['evidence']), 'resolution requires fresh project verification evidence')
        f['history'].append(dict(decision=e['decision'],reason=e['reason'],source=e['source'],evidence=e.get('evidence',[]),at=now()))
        f['decision']=e['decision']
        if f['decision'] in ('rejected', 'resolved'):
            f['decision_signature'] = f.get('evidence_signature', [])
        else:
            f.pop('decision_signature', None)
        return e['finding']
    if op == 'association':
        a,b=canonical(d,e['left']),canonical(d,e['right'])
        need(a!=b and a in d['projects'] and b in d['projects'], 'distinct known projects required')
        need(e['certainty'] in ('uncertain','confirmed'), 'association certainty required')
        need(e['relationship'] in ('related','duplicate'), 'association relationship required')
        need(nonempty(e['reason']) and nonempty(e['evidence']), 'association evidence and reason required')
        relation=dict(left=a,right=b,certainty=e['certainty'],relationship=e['relationship'],reason=e['reason'],evidence=e['evidence'],at=now())
        d['associations'].append(relation)
        if e['certainty']=='confirmed' and e['relationship']=='duplicate':
            left,right=d['projects'][a],d['projects'][b]
            need(left['type']==right['type'], 'reconcile differing project purpose/types before merge')
            left['aliases']+= [right['identity']]+right['aliases']
            left['sources']=sorted(set(left['sources']+right['sources']))
            left['reviews']+=right['reviews']
            left['questions']+=right['questions']
            left['assessment']=left['assessment'] or right['assessment']
            # Keep a conservative union: merging must never manufacture depth coverage.
            left['status']='needs_recheck'
            left['next_action']='Reconcile union of duplicate project evidence and outstanding questions'
            right['merged_into']=a
            for ev in d['evidence'].values():
                if ev['project']==b:ev['project']=a
            for f in d['findings'].values():
                if f['project']==b:f['project']=a
            for req in d.get('requirements', {}).values():
                if req['project']==b:req['project']=a
        return relation
    if op == 'blocked':
        project=d['projects'][e['project']]
        need(nonempty(e['reason']) and nonempty(e['next_action']), 'blocker and recovery required')
        project.update(status='blocked',questions=[e['reason']],next_action=e['next_action'])
        return e['project']
    raise ValueError('unknown event operation: ' + str(op))


def canonical(d, pid):
    seen=set()
    while pid in d['projects'] and d['projects'][pid].get('merged_into'):
        need(pid not in seen,'alias cycle');seen.add(pid)
        pid=d['projects'][pid]['merged_into']
    return pid


def scope_identity(run):
    scope = run.get('scope') or {}
    return scope.get('project') or ('chat:' + scope['chat'] if scope.get('chat') else None)


def in_scope(d, run, pid):
    """Use the same canonical identity boundary for mutation and presentation."""
    if run.get('mode') != 'focused':
        return True
    project = d['projects'].get(canonical(d, pid), {})
    identity = scope_identity(run)
    return identity is not None and identity in [project.get('identity')] + project.get('aliases', [])


def source_in_scope(d, run, sid):
    if run.get('mode') != 'focused':
        return True
    linked = [pid for pid, project in d['projects'].items() if sid in project['sources']]
    linked += [ev['project'] for ev in d['evidence'].values()
               if d['materials'][ev['material']]['source'] == sid]
    return all(in_scope(d, run, pid) for pid in linked)


def material_in_scope(d, run, mid):
    if run.get('mode') != 'focused':
        return True
    linked = [ev['project'] for ev in d['evidence'].values() if ev['material'] == mid]
    if linked:
        # Examined project ownership is more precise than a shared provider scope.
        return all(in_scope(d, run, pid) for pid in linked)
    old = d['materials'].get(mid)
    # Before examination, retain the ownership established by its source.
    return old is None or source_in_scope(d, run, old['source'])


def fresh(d, eid, run):
    ev = d['evidence'][eid]
    m = d['materials'][ev['material']]
    return ev['version'] == m['version'] and (versioned(m['version']) or (
        ev['run'] == run and ev.get('material_observation') == m.get('observation_id')))


def invalidate_review(d, project, run):
    """Keep historical readings and explicit blockers, recheck only the current assessment/review."""
    if project['status'] == 'deep':
        record = project['reviews'][-1] if project['reviews'] else None
    elif project['status'] == 'assessed':
        record = project['assessment']
    else:
        return
    if not record or not all(fresh(d, eid, run) for eid in record['evidence']):
        project['status'] = 'needs_recheck'


def requirement(d, r, e):
    """Validate a runner's evidence reconciliation, never infer facts from prose."""
    pid = e['project']
    need(pid in d['projects'] and nonempty(e.get('key')), 'requirement needs project and stable original-request key')
    ledger = d.setdefault('requirements', {})  # Additive schema-1 extension; no second store.
    rid = next((k for k, v in ledger.items() if v['project'] == pid and v['key'] == e['key']),
               stable('requirement', pid + ':' + e['key']))
    old = ledger.get(rid)
    kind = e.get('kind')
    need(kind in KINDS, 'separate requests, accepted changes, proposals and opportunities')

    def refs(ids, current=False, roles=None):
        need(isinstance(ids, list) and ids and all(x in d['evidence'] and
             d['evidence'][x]['project'] == pid for x in ids), 'examined project evidence required')
        if current:
            need(all(fresh(d, x, r['id']) for x in ids), 'reinspect stale requirement evidence')
        if roles:
            need(any(d['evidence'][x].get('role') in roles for x in ids), 'original evidence role required: ' + str(roles))

    refs(e.get('origins'), roles=('user',) if kind in ('user_request', 'accepted_change') else None)
    alias = next((k for k, v in ledger.items() if v['project'] == pid and e['key'] in v.get('aliases', [])), None)
    need(alias is None, 'use canonical requirement key for known duplicate')
    if e.get('duplicate_of'):
        target = e['duplicate_of']
        need(target in ledger and target != rid and ledger[target]['project'] == pid and
             ledger[target]['kind'] == kind, 'duplicate needs existing same-project, same-kind requirement')
        need(nonempty(e.get('duplicate_reason')), 'evidence-backed duplicate reason required')
        need(old is None, 'existing rows require explicit reconciliation; cannot erase history')
        row = ledger[target]
        row['origins'] = list(dict.fromkeys(row['origins'] + e['origins']))
        row.setdefault('aliases', []).append(e['key'])
        row['history'].append(dict(at=now(), duplicate_key=e['key'], reason=e['duplicate_reason'], origins=e['origins']))
        return target
    for field in ('title', 'coverage', 'next_check'):
        need(nonempty(e.get(field)), 'requirement needs ' + field)
    refs(e.get('evidence'), current=True)
    disposition = e.get('disposition', 'active')
    need(disposition in ('active',) + HOLDS, 'invalid requirement disposition')
    decision = e.get('decision_evidence', [])
    need(isinstance(decision, list), 'decision evidence must be a list')
    if decision:
        refs(decision, current=True, roles=('user',))

    def require_new_decision(previous, message):
        # Evidence IDs change across runs, but the originating user turn does not.
        def turns(ids):
            return {(ev['material'], ev['location']) for ev in (d['evidence'][eid] for eid in ids)
                    if ev.get('role') == 'user'}
        known = turns(previous['origins'] + previous.get('decision_evidence', []))
        for item in previous['history']:
            known.update(turns(item.get('decision_evidence', [])))
        need(nonempty(e.get('decision_reason')) and turns(decision) - known, message)

    if disposition in HOLDS:
        need(bool(decision) or (old and old['disposition'] == disposition), 'hold needs user evidence')
    if old and old['disposition'] in HOLDS and disposition != old['disposition']:
        require_new_decision(old, 'hold change needs a new explicit user decision')
    if old:
        need(kind == old['kind'] or (kind == 'accepted_change' and bool(decision)), 'kind change needs user acceptance')
    supersedes = e.get('supersedes', [])
    need(isinstance(supersedes, list) and all(x in ledger and x != rid and ledger[x]['project'] == pid for x in supersedes), 'invalid supersession links')
    prior_links = (old or {}).get('supersedes', [])
    supersedes = list(dict.fromkeys(prior_links + supersedes))
    new_links = [x for x in supersedes if x not in prior_links]
    if new_links:
        need(bool(decision), 'supersession needs correction evidence')
        for target in new_links:
            if ledger[target]['disposition'] in HOLDS:
                require_new_decision(ledger[target], 'superseding a hold needs a new explicit user decision')
        pending = list(supersedes); seen = set()
        while pending:
            ancestor = pending.pop()
            need(ancestor != rid, 'supersession cycle refused')
            if ancestor not in seen:
                seen.add(ancestor); pending.extend(ledger[ancestor].get('supersedes', []))
    layers = e.get('layers', {})
    need(set(layers) == {'source', 'installation', 'release'}, 'source/install/release must be separate')
    prior_layers = (old or {}).get('required_layers', ['source'])
    required = e.get('required_layers', prior_layers)
    need(isinstance(required, list) and 'source' in required and set(required) <= set(layers), 'source and requested delivery layers needed')
    if set(prior_layers) - set(required):
        require_new_decision(old, 'reducing required delivery layers needs a new explicit user decision')
    for name, layer in layers.items():
        need(layer.get('status') in LAYER_STATES and nonempty(layer.get('observed')), 'layer status and observation required')
        if layer['status'] != 'unknown' or layer.get('evidence', []) != []:
            refs(layer.get('evidence'), current=True)
        if layer['status'] == 'not started':
            need(layer.get('absence_established') is True, 'absence needs a discriminating inspection; otherwise use unknown')
        if layer['status'] == 'verified complete':
            refs(layer.get('verification'), current=True,
                 roles=('acceptance',) if name == 'source' else (name,))
        elif layer.get('verification', []) != []:
            refs(layer['verification'], current=True)
    states = [layers[k]['status'] for k in required]
    if disposition in HOLDS:
        status = disposition
    elif all(x == 'verified complete' for x in states):
        status = 'verified complete'
    elif 'partially implemented' in states or ('verified complete' in states and 'not started' in states):
        status = 'partially implemented'
    elif any(x in ('verified complete', 'implemented but unverified') for x in states):
        status = 'implemented but unverified'
    elif all(x == 'not started' for x in states):
        status = 'not started'
    else:
        status = 'unknown'
    action = e.get('action')
    actionable = disposition == 'active' and status != 'verified complete'
    if actionable:
        need(isinstance(action, dict), 'unfinished item or opportunity requires next action')
        for field in ('basis', 'impact', 'dependencies', 'next_action', 'acceptance', 'destination', 'model', 'effort', 'ranking_reason'):
            need(nonempty(action.get(field)), 'action requires ' + field)
        need(type(action.get('rank')) is int and action['rank'] > 0, 'positive provisional rank required')
        need(isinstance(action.get('prompt'), dict) and all(nonempty(action['prompt'].get(k)) for k in PROMPT_FIELDS), 'standalone implementation prompt required')
    history = copy.deepcopy(old['history']) if old else []
    if old:
        history.append({k:copy.deepcopy(old[k]) for k in ('status', 'disposition', 'layers', 'origins',
                        'evidence', 'run', 'required_layers', 'decision_evidence', 'decision_reason',
                        'superseded_by', 'supersedes') if k in old})
    row = {k:copy.deepcopy(e[k]) for k in ('project', 'key', 'kind', 'title', 'origins', 'evidence', 'coverage', 'next_check')}
    row.update(status=status, disposition=disposition, layers=layers, required_layers=required, action=action,
               history=history, supersedes=supersedes, decision_evidence=decision or (old or {}).get('decision_evidence', []),
               aliases=(old or {}).get('aliases', []), run=r['id'], at=now())
    if old:
        row['origins'] = list(dict.fromkeys(old['origins'] + row['origins']))
        if disposition == 'superseded' and old.get('superseded_by'):
            row['superseded_by'] = old['superseded_by']
    if nonempty(e.get('decision_reason')):
        row['decision_reason'] = e['decision_reason']
    ledger[rid] = row
    for previous in new_links:
        other = ledger[previous]
        other['history'].append(dict(at=now(), status=other['status'], superseded_by=rid, evidence=decision,
                                     decision_evidence=other.get('decision_evidence', [])))
        other.update(status='superseded', disposition='superseded', decision_evidence=decision, superseded_by=rid)
    return rid


def prompt_value(fields, name):
    if name not in fields:
        return 'Unknown (not supplied)'
    value = fields[name]
    return value if isinstance(value, str) and value.strip() else 'Unknown (invalid supplied value)'


def copied_prompt(record, requirement=None):
    effort = 'effort' if requirement is not None else 'reasoning_effort'
    content = ['Starting model/effort: ' + prompt_value(record, 'model') + ' / ' + prompt_value(record, effort),
               'Destination: ' + prompt_value(record, 'destination'),
               'Dependencies: ' + prompt_value(record, 'dependencies')]
    if requirement is not None:
        content += ['Requirement: ' + requirement,
                    'Original request/opportunity basis: ' + prompt_value(record, 'basis')]
    prompt = record.get('prompt')
    prompt = prompt if isinstance(prompt, dict) else {}
    content += [name.title() + ': ' + prompt_value(prompt, name) for name in PROMPT_FIELDS]
    body = '\n'.join(content)
    fence = '`' * max(3, 1 + max((len(run) for run in re.findall(r"`+", body)), default=0))
    return [fence + 'text', body, fence]


def requirement_report(d):
    run = d['active'] or (d['runs'][-1] if d['runs'] else {})
    scope = run.get('scope') or {}
    lines = ['# Requested-capability audit', '', 'Scope: ' + json.dumps(scope),
             'Coverage: source scopes and cursors below describe inspected material only.',
             'Absence without a discriminating check means not evidenced in the inspected scope.',
             '', '## Requirement ledger']
    selected = []
    for rid, row in d.get('requirements', {}).items():
        if not in_scope(d, run, row['project']):
            continue
        current_ids = row['evidence'] + [x for layer in row['layers'].values() for x in layer.get('evidence', []) + layer.get('verification', [])]
        stale = row['run'] != run.get('id') or not all(fresh(d, x, run.get('id')) for x in current_ids)
        display = row['status'] if not stale or row['disposition'] in HOLDS else 'unknown (reinspection needed; saved ' + row['status'] + ')'
        lines += ['', '### ' + rid + ': ' + row['title'], 'Kind: ' + row['kind'] + '; status: ' + display,
                  'Coverage: ' + row['coverage'], 'Next discriminating check: ' + row['next_check'],
                  'Required layers: ' + json.dumps(row.get('required_layers', ['source'])),
                  'Layers: ' + json.dumps(row['layers']), 'Supersession: ' + json.dumps(row.get('supersedes', []))]
        if row.get('superseded_by'):
            lines.append('Superseded by: ' + row['superseded_by'])
        if row.get('decision_reason'):
            lines.append('Decision reason: ' + row['decision_reason'])
        for eid in dict.fromkeys(row['origins'] + row.get('decision_evidence', []) + current_ids):
            ev = d['evidence'][eid]; m = d['materials'][ev['material']]
            lines += ['Evidence ' + eid + ': ' + m['locator'] + ' ' + ev['location'] +
                      '; version ' + str(ev['version']) + '; role ' + ev.get('role', 'artifact') + '; ' + ev['observation']]
        selected.append((rid, row, stale))
    for title, kinds in [('Ranked unfinished work', ('user_request', 'accepted_change')),
                         ('Optional opportunities (not commitments)', ('assistant_proposal', 'opportunity'))]:
        lines += ['', '## ' + title]
        actions = [(rid, row) for rid, row, stale in selected if row['kind'] in kinds and
                   row['disposition'] == 'active' and row['status'] != 'verified complete' and not stale]
        if not actions:
            lines += ['None supported by the current inspected evidence.']
        for rid, row in sorted(actions, key=lambda x: x[1]['action']['rank']):
            a = row['action']
            lines += ['', '### ' + str(a['rank']) + '. ' + row['title'] + ' (' + rid + ')']
            for k in ('basis', 'impact', 'dependencies', 'next_action', 'acceptance', 'destination', 'model', 'effort', 'ranking_reason'):
                lines += [k.replace('_', ' ').title() + ': ' + prompt_value(a, k)]
            lines += copied_prompt(a, rid)
    lines += ['', '## Reinspection queue'] + [rid + ': ' + row['next_check'] for rid, row, stale in selected if stale]
    # Only this run's observed sources; never imply that an old portfolio scan is this audit's coverage.
    lines += ['', '## Source coverage', json.dumps({k:v for k,v in d['sources'].items()
              if v['run'] == run.get('id') and source_in_scope(d, run, k)}, indent=2),
              '', '## Run checks', json.dumps(run.get('checks', []), indent=2)]
    return '\n'.join(lines) + '\n'


def summary(d):
    latest=d['active'] or (d['runs'][-1] if d['runs'] else {})
    focused = latest.get('mode') == 'focused'
    ps = {k:v for k,v in d['projects'].items() if not v.get('merged_into') and in_scope(d, latest, k)}
    findings = {k:v for k,v in d['findings'].items() if in_scope(d, latest, v['project'])}
    sources = {k:v for k,v in d['sources'].items() if not focused or
               (v['run'] == latest.get('id') and source_in_scope(d, latest, k))}
    remaining=[k for k,p in ps.items() if p['status']!='deep']
    baseline=latest.get('baseline',{})
    changes=dict(new=[],changed=[],unchanged=[],resolved=[])
    for fid,f in findings.items():
        old=baseline.get(fid)
        category='resolved' if f['decision']=='resolved' and (not old or old['decision']!='resolved') else 'new' if not old else 'changed' if old['revision']!=f['revision'] or old['decision']!=f['decision'] else 'unchanged'
        changes[category].append(fid)
    discovery_gaps=[k for k,v in sources.items() if v['discovery']!='complete']
    carried_sources = [k for k, v in sources.items() if v['run'] != latest.get('id')]
    outstanding_checks = [c['id'] for c in latest.get('checks', []) if c['status'] != 'passed']
    completion = ['Depth criteria met for discovered inventory at recorded evidence dates'
                  if ps and not remaining else 'Partial discovered-inventory review']
    if not sources:
        completion.append('no source coverage recorded')
    elif discovery_gaps:
        completion.append('discovery gaps remain')
    else:
        completion.append('complete only for recorded source scopes')
    if carried_sources:
        completion.append('source observations carried over from prior runs')
    if outstanding_checks:
        completion.append('checks outstanding')
    completion.append('total portfolio population unknown')
    active = {k:v for k,v in d['active'].items() if k != 'token'} if d['active'] else None
    if focused and active:
        # A schema-1 run saved by an older helper may have a portfolio-wide baseline/log.
        active['baseline'] = {k:v for k,v in baseline.items() if k in findings}
        active.pop('events', None)
    next_action = (latest.get('next_action', 'Continue the current focused run') if focused else
                   d['runs'][-1]['next_action'] if d['runs'] else 'Start a bounded manual run')
    return dict(observed_at=now(), projects=len(ps), inventoried_only=sum(p['status']=='inventoried' for p in ps.values()),
        assessed=sum(p['assessment'] is not None and all(fresh(d, eid, latest.get('id'))
                     for eid in p['assessment']['evidence']) for p in ps.values()),
        deep=sum(p['status']=='deep' for p in ps.values()),
        blocked=[k for k,p in ps.items() if p['status']=='blocked'],
        remaining=remaining, sources=sources, discovery_gaps=discovery_gaps,
        uncertain_associations=[x for x in d['associations'] if x['certainty']=='uncertain' and
                                all(in_scope(d, latest, pid) for pid in (x['left'], x['right']))],changes=changes,
        depth_complete_for_discovered=bool(ps) and not remaining,
        active=active, next_action=next_action, outstanding_checks=outstanding_checks,
        sources_not_reobserved=carried_sources, completion='; '.join(completion))


def report(d):
    latest = d['active'] or (d['runs'][-1] if d['runs'] else {})
    if latest.get('mode') == 'focused':
        return requirement_report(d)
    s = summary(d)
    lines = ['# Project improvement review', '', json.dumps(s, indent=2), '', '## Recommendations',
             '', 'Ranking is provisional: usefulness and reliability before novelty. Scores are estimates.']
    for fid,f in sorted(d['findings'].items(), key=lambda x:-x[1]['score']):
        if f['decision'] != 'proposed' or f['stale']:
            continue
        lines += ['', '### ' + fid + ': ' + f['problem'],
                  'Project: ' + d['projects'][f['project']]['title'] + ' ('+f['project']+')',
                  f['kind'] + '; confidence ' + f['confidence'] + '; score ' + str(f['score']),
                  'Ranking: ' + f['ranking_reason']]
        if f['history'] and f['history'][-1]['decision'] in ('reopened', 'proposed'):
            lines.append('Reconsideration: ' + f['history'][-1]['reason'])
        for field in ('improvement','benefit','effort','tradeoffs','dependencies','questions'):
            lines += [('Work estimate' if field == 'effort' else field.title()) + ': ' + prompt_value(f, field)]
        for eid in f['evidence']:
            ev=d['evidence'][eid]; m=d['materials'][ev['material']]
            lines += ['Evidence '+eid+': '+m['locator']+' '+ev['location']+'; version '+str(ev['version'])+'; examined '+ev['examined_at']+'; '+ev['observation']]
        lines += [''] + copied_prompt(f)
    lines += ['', '## Project progress']
    for pid,p in d['projects'].items():
        if p.get('merged_into'):
            continue
        lines += [pid+' '+p['title']+': '+p['status']+'; next: '+p['next_action']]
        if p['questions']:
            lines.append('Outstanding questions or blockers: ' + json.dumps(p['questions'], ensure_ascii=False))
    lines += ['', '## Decisions and stale findings']
    for fid,f in d['findings'].items():
        if f['decision']!='proposed' or f['stale']:
            lines += [fid+': '+f['decision']+'; stale='+str(f['stale'])+'; history='+json.dumps(f['history'])]
    lines += ['', '## Run checks', json.dumps(latest.get('checks', []), indent=2)]
    if d.get('requirements'):
        lines += ['', requirement_report(d)]
    return '\n'.join(lines)+'\n'


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state', required=True)
    sub=parser.add_subparsers(dest='command', required=True)
    sub.add_parser('init'); sub.add_parser('status'); sub.add_parser('report')
    p=sub.add_parser('start');p.add_argument('--owner',required=True);p.add_argument('--mode',choices=['broad','comprehensive','focused'],default=None);p.add_argument('--checks',required=True);p.add_argument('--scope',help='JSON file with current chat, project identity or null, and identity basis')
    p=sub.add_parser('event');p.add_argument('--token',required=True);p.add_argument('--json',required=True)
    p=sub.add_parser('finish');p.add_argument('--token',required=True);p.add_argument('--json',required=True)
    args=parser.parse_args(); store=Store(args.state)
    try:
        if args.command=='init': value=store.init()
        elif args.command=='start': value=store.start(args.mode,args.owner,json.loads(Path(args.checks).read_text()),scope=json.loads(Path(args.scope).read_text()) if args.scope else None)
        elif args.command=='event': value=store.event(args.token,json.loads(Path(args.json).read_text()))
        elif args.command=='finish': value=store.finish(args.token,**json.loads(Path(args.json).read_text()))
        elif args.command=='status': value=summary(store.read())
        else:
            print(report(store.read()));return
        print(json.dumps(value,indent=2))
    except (ValueError,OSError,KeyError,TypeError) as exc:
        parser.exit(2,json.dumps({'error':str(exc),'next':'Inspect state and active owner; preserve partial work. No retry or takeover implied.'})+'\n')


if __name__=='__main__':
    main()
