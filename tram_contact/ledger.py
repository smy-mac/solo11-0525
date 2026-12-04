import sqlite3
from contextlib import closing
from pathlib import Path

from .values import Denied, Invalid, dumps, ident, loads, obj, require, seconds

TABLES = '''anchor_sections wire_points counterweight_receipts geometry_assessments geometry_versions
supply_sections supply_versions rectifier_states current_slots charge_batches slot_redemptions
pantographs strips wire_wear_cells materials opening_conditions contact_passes strip_entries
wire_entries journeys contact_plans incidents coefficient_receipts
bridge_permits bridge_actuals bridge_findings'''.split()


def connect(path, readonly=False):
    target = Path(path).resolve().as_uri() + '?mode=ro' if readonly else path
    return sqlite3.connect(target, uri=readonly, isolation_level=None, timeout=10)


def initialize(db):
    version = db.execute('PRAGMA user_version').fetchone()[0]
    if version == 1:
        return
    if version:
        raise sqlite3.DatabaseError('unsupported_schema')
    schema = '''CREATE TABLE IF NOT EXISTS requests (
        seq INTEGER PRIMARY KEY, request_id TEXT UNIQUE NOT NULL, area TEXT NOT NULL,
        phase TEXT NOT NULL, payload TEXT NOT NULL, receipt TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS facts (
        source TEXT NOT NULL, actual_id TEXT NOT NULL, seq INTEGER NOT NULL UNIQUE,
        payload TEXT NOT NULL, PRIMARY KEY(source, actual_id));'''
    for table in TABLES:
        schema += f'''CREATE TABLE IF NOT EXISTS {table} (
            id TEXT NOT NULL, seq INTEGER NOT NULL, data TEXT NOT NULL, PRIMARY KEY(id, seq));
            CREATE INDEX IF NOT EXISTS {table}_seq ON {table}(seq);'''
    db.executescript('BEGIN IMMEDIATE;' + schema + 'PRAGMA user_version=1; COMMIT;')


class Book:
    def __init__(self, db, seq):
        self.db, self.seq = db, seq

    def rows(self, table, key=None):
        assert table in TABLES
        query = f'''SELECT t.data FROM {table} t WHERE t.seq =
            (SELECT max(r.seq) FROM {table} r WHERE r.id=t.id AND r.seq<=?)'''
        args = [self.seq]
        if key is not None:
            query += ' AND t.id=?'
            args.append(key)
        return [loads(row[0]) for row in self.db.execute(query + ' ORDER BY t.id', args)]

    def get(self, table, key, optional=False):
        rows = self.rows(table, key)
        require(rows or optional, 'object_unknown', object_id=key, entity=table)
        return rows[0] if rows else None

    def put(self, table, key, data):
        assert table in TABLES
        row = dict(data, id=key, seq=self.seq)
        self.db.execute(f'INSERT INTO {table} VALUES (?,?,?) ON CONFLICT(id,seq) DO UPDATE SET data=excluded.data',
                        (key, self.seq, dumps(row)))
        return row

    def add(self, table, key, data):
        require(not self.get(table, key, True), 'already_registered', object_id=key)
        return self.put(table, key, data)


def submit(db, area, phase, payload):
    from . import contact, coordination, geometry, supply
    module = {'geometry': geometry, 'supply': supply, 'contact': contact, 'coordination': coordination}[area]
    if type(payload) is not dict:
        raise Invalid('invalid_request')
    request = ident(payload.get('request_id'))
    kind = ident(payload.get('kind'))
    action = module.ACTIONS.get((phase, kind))
    if action is None:
        raise Invalid('unknown_kind')
    handler, parser, physical = action
    raw = {k: v for k, v in payload.items() if k != 'request_id'}
    action_input = {k: v for k, v in raw.items() if k != 'kind'}
    evidence = None
    if physical:
        evidence = obj(action_input.pop('evidence', None), 'source actual_id time')
        evidence = dict(source=ident(evidence['source']), actual_id=ident(evidence['actual_id']), time=seconds(evidence['time']))
    data = parser(action_input)
    text = dumps(raw)
    identity = dumps([area, phase, raw])
    db.execute('BEGIN IMMEDIATE')
    try:
        prior = db.execute('SELECT area,phase,payload,receipt FROM requests WHERE request_id=?', (request,)).fetchone()
        if prior:
            current_seq = db.execute('SELECT coalesce(max(seq),0) FROM requests').fetchone()[0]
            db.rollback()
            if prior[:3] != (area, phase, text):
                return dict(status='denied', reason='request_conflict')
            receipt = loads(prior[3])
            refresh = getattr(module, 'refresh_receipt', None)
            # 刷新是当前快照的纯函数：审计重放到同一序号时结果一致，存储回执不变。
            return refresh(Book(db, current_seq), receipt) if refresh else receipt
        seq = db.execute('SELECT coalesce(max(seq),0)+1 FROM requests').fetchone()[0]
        db.execute('SAVEPOINT action')
        try:
            previous = None
            if evidence:
                previous = db.execute('SELECT seq,payload FROM facts WHERE source=? AND actual_id=?',
                                      (evidence['source'], evidence['actual_id'])).fetchone()
            if previous:
                require(previous[1] == identity, 'actual_conflict')
                receipt = loads(db.execute('SELECT receipt FROM requests WHERE seq=?', (previous[0],)).fetchone()[0])
            else:
                if evidence:
                    evidence = dict(evidence, fact_id=seq)
                result = handler(Book(db, seq), data, evidence)
                receipt = dict(status='accepted', reason='ok', commit_seq=seq, kind=kind, result=result)
                outcome = result.get('actual_assessment', result.get('piece', result))
                if outcome.get('reasons'):
                    receipt['outcome'] = 'exception'
                    receipt['reasons'] = outcome['reasons']
                if evidence:
                    receipt['evidence'] = evidence
                    db.execute('INSERT INTO facts VALUES (?,?,?,?)', (evidence['source'], evidence['actual_id'], seq, identity))
        except Denied as exc:
            db.execute('ROLLBACK TO action')
            receipt = dict(status='denied', reason=exc.reason, details=exc.details, commit_seq=seq, kind=kind)
        db.execute('RELEASE action')
        db.execute('INSERT INTO requests VALUES (?,?,?,?,?,?)', (seq, request, area, phase, text, dumps(receipt)))
        db.commit()
        return receipt
    except BaseException:
        db.rollback()
        raise


def audit(db):
    db.execute('BEGIN')
    try:
        with closing(connect(':memory:')) as rebuilt:
            initialize(rebuilt)
            for seq, key, area, phase, payload, receipt in db.execute('SELECT * FROM requests ORDER BY seq'):
                try:
                    result = submit(rebuilt, area, phase, dict(loads(payload, True), request_id=key))
                except (Invalid, ValueError, KeyError, sqlite3.Error) as exc:
                    return dict(status='difference', reason='replay_error', evidence_id=seq, detail=str(exc))
                if dumps(result) != receipt or rebuilt.execute('SELECT max(seq) FROM requests').fetchone()[0] != seq:
                    return dict(status='difference', reason='receipt_mismatch', evidence_id=seq)
            for table in ['facts', *TABLES]:
                from itertools import zip_longest
                order = 'seq,1' if table != 'facts' else 'seq'
                query = f'SELECT * FROM {table} ORDER BY {order}'
                for expected, actual in zip_longest(rebuilt.execute(query), db.execute(query)):
                    if expected != actual:
                        row = expected or actual
                        return dict(status='difference', reason='entity_mismatch', entity=table,
                                    evidence_id=row[2 if table == 'facts' else 1], object_id=row[0])
            return dict(status='accepted', reason='audit_ok', commits=db.execute('SELECT count(*) FROM requests').fetchone()[0])
    finally:
        db.rollback()
