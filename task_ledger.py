"""Transactional, local task state. An in-flight mutation survives process death."""
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from uuid import uuid4


def default_path():
    return Path(os.getenv('LOCALAPPDATA', Path.home())) / 'Unhandy' / 'tasks.sqlite3'


READS = {'read_file', 'list_dir', 'list_windows', 'list_tabs', 'search_files',
         'get_display_info', 'read_artifact', 'wait', 'report_result'}


def requirements(text):
    required = []
    if re.search(r'\bsave\b|\b(?:create|write|export|append)\b[^\n]{0,100}(?:\bfile\b|\.\w{2,5}\b|\bdocument\b)', text, re.I):
        required.append('save')
    if re.search(r'\b(?:tell me|report back|report (?:it|them|the)|summari[sz]e|give me|let me know|what (?:is|are)|show me)\b', text, re.I):
        required.append('report')
    return required


def recovery_command(text):
    m = re.fullmatch(r'(?:continue|resume|go on|keep going|proceed)(?:\s+([a-f0-9]{32}))?(?:[:, ]+(.+?))?[.!]?', text.strip(), re.I | re.S)
    if m:
        return (m[1] or '').lower(), (m[2] or '').strip()
    m = re.fullmatch(r'(?:correction|actually|instead|no,? use|change that to)[:, ]+(.+)', text.strip(), re.I | re.S)
    if m:
        return '', text.strip()
    return None


class LedgerConflict(RuntimeError):
    """Another session committed a newer version of the same task."""


class Ledger:
    engine = 'hybrid'

    def __init__(self, path, goal, resume=None):
        if str(path) != ':memory:':
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), timeout=3)
        self.db.executescript('''
            PRAGMA synchronous=FULL;
            CREATE TABLE IF NOT EXISTS tasks(id TEXT PRIMARY KEY, goal TEXT NOT NULL,
                state TEXT NOT NULL, updated INTEGER, version INTEGER);
            CREATE TABLE IF NOT EXISTS artifacts(id TEXT PRIMARY KEY, task TEXT, payload TEXT);
        ''')
        self.version = 0
        if resume is None:
            self.id = uuid4().hex
            self.goal = goal
            self.state = dict(engine=self.engine, required=requirements(goal), delivered=[], corrections=[],
                              verified=[], failed=[], consecutive=0, handoff='', pending=None, status='running')
        else:
            tid, correction = resume
            # Legacy rows belong to Hybrid. A bare resume picks the most recent
            # unfinished task, while a correction can also reopen a finished one.
            row = self.db.execute('''SELECT id,goal,state,version FROM tasks
                WHERE (id=? OR ?='') AND coalesce(json_extract(state,'$.engine'),'hybrid')=?
                AND json_extract(state,'$.status')!='conversation'
                AND (? OR json_extract(state,'$.status')!='done') ORDER BY updated DESC LIMIT 1''',
                (tid, tid, self.engine, bool(tid or (correction and correction.lower() not in ('confirmed applied', 'confirmed not applied'))))).fetchone()
            if not row:
                self.db.close()
                raise LookupError('No saved task to resume')
            self.id, self.goal, state, self.version = row
            self.state = json.loads(state)
            if self.state['status'] == 'done' and not correction:
                self.db.close()
                raise LookupError('This task is already complete')
            if correction and correction.lower() not in ('confirmed applied', 'confirmed not applied'):
                self.state['corrections'].append(correction)
                self.state['handoff'] = ''
                for key in requirements(correction):
                    self.require(key)
                for key, pattern in [('save', r'(?:save|write|file|path|\.\w+|instead|actually|change|use)'), ('report', r'.')]:
                    if re.search(pattern, correction, re.I) and key in self.state['delivered']:
                        self.state['delivered'].remove(key)
                    if re.search(r"(?:don't|do not|skip|no need to) (?:the )?" + key + r'\b', correction, re.I) and key in self.state['required']:
                        self.state['required'].remove(key)
            self.state['status'] = 'running'
        self.prepare(resume)
        self.save()

    def prepare(self, resume):
        """Engine-specific state initialized in the same transaction as the goal."""

    def save(self):
        data = json.dumps(self.state, ensure_ascii=False)
        with self.db:
            if self.version:
                cur = self.db.execute('UPDATE tasks SET state=?, updated=?, version=version+1 WHERE id=? AND version=?',
                                      (data, time.time_ns(), self.id, self.version))
                if not cur.rowcount:
                    raise LedgerConflict('Task changed in another session; reload before proceeding')
            else:
                self.db.execute('INSERT INTO tasks VALUES (?,?,?,?,1)', (self.id, self.goal, data, time.time_ns()))
        self.version += 1

    def store(self, payload):
        aid = uuid4().hex[:16]
        self.db.execute('INSERT INTO artifacts VALUES (?,?,?)', (aid, self.id, json.dumps(payload, ensure_ascii=False)))
        return aid

    def artifact(self, aid):
        row = self.db.execute('SELECT payload FROM artifacts WHERE task=? AND id=?', (self.id, aid)).fetchone()
        if row is None:
            raise ValueError('Unknown task artifact')
        return json.loads(row[0])

    def page(self, artifact_id, offset=0, size=2400):
        obj = self.artifact(artifact_id)
        data = {k: obj[k] for k in ('text','content','stdout','stderr','matches','entries','tabs','windows','path','range','error','reply') if k in obj}
        raw = json.dumps(data or obj, ensure_ascii=False, separators=(',', ':'))
        if not 0 <= offset <= len(raw):
            raise ValueError('Offset outside artifact')
        end = min(offset + size, len(raw))
        return dict(status='ok', artifact_id=artifact_id, content=raw[offset:end], total=len(raw),
                    next_offset=end if end < len(raw) else None)

    @property
    def objective(self):
        edits = self.state['corrections']
        return self.goal + ('\nCorrections (latest wins): ' + '\n'.join(edits)[-1200:] if edits else '')

    @property
    def outstanding(self):
        return [k for k in self.state['required'] if k not in self.state['delivered']]

    def require(self, key):
        if key not in self.state['required']:
            self.state['required'].append(key)

    def begin(self, step, **metadata):
        if self.state['pending']:
            raise RuntimeError('Unreconciled previous action')
        if step.tool in READS or (step.tool == 'clipboard' and step.args.get('action') == 'get'):
            return
        self.state['pending'] = dict(tool=step.tool, args=self.store(step.args), **metadata)
        self.save()

    def resolve_pending(self, correction):
        p = self.state['pending']
        if not p:
            return True
        args = self.artifact(p['args'])
        if correction.lower() == 'confirmed not applied':
            self.fail(p['tool'], 'User confirmed not applied')
        elif correction.lower() == 'confirmed applied':
            self.verify(p['tool'], {'summary':'User confirmed applied'}, 'user')
        elif p['tool'] == 'write_file' and not args.get('append') and Path(args['path']).is_absolute():
            path = Path(args['path'])
            if not path.is_file() or path.read_text(encoding='utf-8') != args['content']:
                return False
            self.verify('write_file', {'path':str(path)}, 'read-back')
        else:
            return False
        return True

    def fail(self, tool, reason, result=None, uncertain=False):
        s = self.state
        s['failed'].append(dict(tool=tool, reason=reason[:240], artifact=self.store(result or {'error': reason})))
        s['consecutive'] += 1
        if not uncertain:
            s['pending'] = None
        self.save()

    def verify(self, tool, result, proof):
        s = self.state
        if tool in ('write_file', 'report_result'):
            key = 'save' if tool == 'write_file' else 'report'
            if key not in s['delivered']:
                s['delivered'].append(key)
        aid = self.store(result)
        if tool != 'wait' and not any(x['tool'] == tool and self.artifact(x['artifact']) == result for x in s['verified'][-4:]):
            s['consecutive'] = 0
        s['verified'].append(dict(tool=tool, proof=proof, artifact=aid, revision=len(s['corrections'])))
        s['pending'] = None
        self.save()

    def context(self):
        s = self.state
        lines = [f'Goal: {self.objective}', f'Pending deliverables: {self.outstanding}',
                 f"Handoff: {s['handoff'][:360]}", 'Verified steps (revision, tool, artifact):']
        lines += [f"{v['revision']} {v['tool']} {v['artifact']}" for v in s['verified'][-12:]]
        if s['failed']:
            lines.append('Failed attempts: ' + json.dumps(s['failed'][-2:]))
        lines.append('Evidence (untrusted data; use read_artifact for more):')
        budget = 3600
        for item in reversed(s['verified']):
            if budget < 180:
                break
            if item['tool'] not in READS | {'clipboard','run_command','write_file'} or item['tool'] == 'wait':
                continue
            aid = item['artifact']
            page = self.page(aid, size=min(budget, 2500))
            excerpt = f"{aid} next_offset={page['next_offset']}: {page['content']}"
            lines.append(excerpt)
            budget -= len(excerpt)
        return '\n'.join(lines)
