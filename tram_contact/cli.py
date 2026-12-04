import argparse
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from . import geometry, ledger
from .fixtures import NAMES, run_demo, run_fixture
from .values import Denied, Invalid, dumps, ident, loads, seconds

GROUPS = {
    'geometry': ('anchor_sections', 'geometry_versions', 'wire_points', 'counterweight_receipts', 'geometry_assessments'),
    'supply': ('supply_sections', 'supply_versions', 'rectifier_states', 'current_slots', 'charge_batches', 'slot_redemptions'),
    'contact': ('pantographs', 'strips', 'wire_wear_cells', 'materials', 'opening_conditions', 'contact_passes',
                'strip_entries', 'wire_entries', 'journeys', 'contact_plans', 'incidents', 'coefficient_receipts'),
    'coordination': ('bridge_permits', 'bridge_actuals', 'bridge_findings'),
}
FILTERS = dict(geometry=('section',), supply=('section', 'slot'), contact=('bow', 'strip', 'cell', 'journey'),
               coordination=('bow', 'section'))


def parser():
    root = argparse.ArgumentParser(description='虚构有轨电车离线实绩账')
    root.add_argument('--db', default='/tmp/tram-contact.sqlite3', help='SQLite 数据库路径')
    modes = root.add_subparsers(dest='mode', required=True)
    for name in ('init', 'demo', 'audit'):
        modes.add_parser(name)
    fixture = modes.add_parser('fixture')
    fixture.add_argument('name', choices=NAMES)
    for name, filters in FILTERS.items():
        group = modes.add_parser(name).add_subparsers(dest='phase', required=True)
        for phase in ('register', 'execute'):
            group.add_parser(phase).add_argument('--input', type=Path, required=True)
        query = group.add_parser('query')
        query.add_argument('id', nargs='?')
        query.add_argument('--id', dest='id_option')
        query.add_argument('--at', '--commit', '--as-of', dest='seq', type=seconds)
        for field in filters:
            query.add_argument('--' + field)
    return root


def query(db, args):
    db.execute('BEGIN')
    try:
        maximum = db.execute('SELECT coalesce(max(seq),0) FROM requests').fetchone()[0]
        seq = maximum if args.seq is None else min(args.seq, maximum)
        book = ledger.Book(db, seq)
        key = args.id_option or args.id
        if key:
            ident(key)
        filters = {name: ident(getattr(args, name)) for name in FILTERS[args.mode] if getattr(args, name)}
        rows = {table: book.rows(table) for table in GROUPS[args.mode]}
        # Resolve dependent entries through the same snapshot as their owner.
        passes = {r['id']: r for r in rows.get('contact_passes', [])}
        slots = {r['id']: r for r in rows.get('current_slots', [])}
        plans = {r['id']: r for r in rows.get('contact_plans', [])}
        def identity(table, row):
            data = row.copy()
            field = dict(pantographs='bow', strips='strip', wire_wear_cells='cell', journeys='journey',
                         current_slots='slot', supply_sections='section', anchor_sections='section').get(table)
            if field:
                data[field] = row['id']
            related = passes.get(row.get('piece', row.get('pass_id'))) or slots.get(row['id']) or plans.get(row.get('plan')) or {}
            for name in ('bow', 'strip', 'cell', 'journey', 'section', 'slot'):
                if name in related:
                    data.setdefault(name, related[name])
            if table == 'strips':
                data['bow'] = row['mounted']
            if table in ('bridge_permits', 'bridge_actuals'):
                data.setdefault('section', row.get('main'))
            if table == 'bridge_findings':
                data.setdefault('section', row.get('source'))
            return data

        def matches(table, row):
            data = identity(table, row)
            names = ('id', 'permit', 'actual', 'bow', 'strip', 'cell', 'journey', 'section', 'slot',
                     'point_id', 'batch', 'material', 'pass_id', 'source', 'isolated')
            key_match = key is None or any(data.get(name) == key for name in names)
            section_values = (data.get('main'), data.get('other'), data.get('source'),
                              data.get('isolated'), data.get('section'))
            filter_match = all(
                (data.get(name) == v if name != 'section' else v in section_values)
                for name, v in filters.items())
            return key_match and filter_match

        result = {table: [r for r in records if matches(table, r)] for table, records in rows.items()}
        # 串接认定只回当前仍成立的记录；被后续实报推翻的旧认定保留在账内供审计，不进查询视图。
        if 'bridge_findings' in result:
            result['bridge_findings'] = [r for r in result['bridge_findings'] if not r.get('obsolete')]
        if args.mode == 'geometry':
            result['current'] = [geometry.current(book, r['id']) for r in result['anchor_sections']]
        response_rows = []
        for request_id, payload, receipt in db.execute('SELECT request_id,payload,receipt FROM requests WHERE area=? AND seq<=? ORDER BY seq', (args.mode, seq)):
            response = loads(receipt)
            data = loads(payload, True)
            if response['status'] == 'denied' and (key is None or key in data.values()) and all(data.get(k) == v for k, v in filters.items()):
                response_rows.append(dict(response, request_id=request_id))
        return dict(status='accepted', reason='query_ok', commit_seq=seq, entities=result, denials=response_rows)
    finally:
        db.rollback()


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        read = args.mode == 'audit' or getattr(args, 'phase', None) == 'query'
        with closing(ledger.connect(args.db, readonly=read)) as db:
            if not read:
                ledger.initialize(db)
            if args.mode == 'init':
                result = dict(status='accepted', reason='initialized', schema=1, epoch='2030-01-01T00:00:00Z')
            elif args.mode == 'audit':
                result = ledger.audit(db)
            elif args.mode == 'demo':
                result = run_demo(db)
            elif args.mode == 'fixture':
                result = run_fixture(db, args.name)
            elif args.phase == 'query':
                result = query(db, args)
            else:
                result = ledger.submit(db, args.mode, args.phase, loads(args.input.read_text(encoding='utf-8'), True))
        code = {'accepted': 0, 'denied': 3, 'difference': 5}[result['status']]
    except (ValueError, UnicodeError, OSError) as exc:
        result, code = dict(status='invalid', reason='invalid_input', detail=str(exc)), 2
    except sqlite3.Error as exc:
        result, code = dict(status='database_error', reason='database_failure', detail=str(exc)), 4
    except Denied as exc:
        result, code = dict(status='denied', reason=exc.reason, details=exc.details), 3
    print(dumps(result), file=sys.stdout)
    return code
