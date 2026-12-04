import argparse
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from . import geometry, ledger, supply
from .fixtures import NAMES, run_demo, run_fixture
from .values import Denied, Invalid, dumps, ident, loads, seconds

GROUPS = {
    'geometry': ('anchor_sections', 'geometry_versions', 'wire_points', 'counterweight_receipts', 'geometry_assessments'),
    'supply': ('supply_sections', 'supply_versions', 'rectifier_states', 'current_slots', 'charge_batches', 'slot_redemptions',
               'location_tables'),
    'contact': ('pantographs', 'strips', 'wire_wear_cells', 'materials', 'opening_conditions', 'contact_passes',
                'strip_entries', 'wire_entries', 'journeys', 'contact_plans', 'incidents', 'coefficient_receipts'),
}
FILTERS = dict(geometry=('section',), supply=('section', 'slot'), contact=('bow', 'strip', 'cell', 'journey'))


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
            return data

        def matches(table, row):
            data = identity(table, row)
            names = ('id', 'bow', 'strip', 'cell', 'journey', 'section', 'slot', 'point_id', 'batch', 'material', 'pass_id')
            return (key is None or any(data.get(name) == key for name in names)) and all(data.get(name) == v for name, v in filters.items())

        result = {table: [r for r in records if matches(table, r)] for table, records in rows.items()}
        if args.mode == 'geometry':
            result['current'] = [geometry.current(book, r['id']) for r in result['anchor_sections']]
        if args.mode == 'supply':
            result['location_views'] = [supply.location_view(book, row) for row in result['location_tables']]
            located_slots = {row['slot'] for row in result['location_tables']}
            slot_filter = filters.get('slot')
            result['location_pass_windows'] = [
                dict(pass_id=passed['id'], bow=passed.get('bow'), slot=passed.get('slot'),
                     window=passed['interval'], judgment=passed['context'].get('location'))
                for passed in book.rows('contact_passes')
                if passed.get('slot') in located_slots and passed.get('context', {}).get('location')
                and (slot_filter is None or passed.get('slot') == slot_filter)
                and (key is None or key in (passed['id'], passed.get('bow'), passed.get('slot')))]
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
