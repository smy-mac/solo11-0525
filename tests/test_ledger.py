import io
import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing, redirect_stdout
from fractions import Fraction
from pathlib import Path

from tram_contact import cli, contact, coordination, fixtures, geometry, ledger, supply
from tram_contact.fixtures import (Scenario, charge, contact_open, passing, piece,
                                  settle, slot, supply_open)
from tram_contact.values import Invalid, loads, num

ROOT = Path(__file__).resolve().parents[1]


class LedgerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        for module in (cli, ledger, geometry, supply, contact, coordination):
            path = Path(module.__file__).resolve()
            print(path, flush=True)
            if not path.is_relative_to(ROOT / 'tram_contact'):
                raise AssertionError(path)

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'real.sqlite3'
        self.db = ledger.connect(self.path)
        self.addCleanup(self.db.close)
        ledger.initialize(self.db)
        self.s = Scenario(self.db, 'test')

    def test_offline_fixtures(self):
        for name in fixtures.NAMES:
            with self.subTest(name=name), closing(ledger.connect(self.path.with_name(name + '.sqlite3'))) as db:
                ledger.initialize(db)
                case = fixtures.run_fixture(db, name)
                self.assertGreater(len(case['steps']), 3)
                self.assertEqual(ledger.audit(db)['reason'], 'audit_ok')
                book = ledger.Book(db, 1000)
                group, mode = name.split('-')
                if group == 'geometry':
                    self.assertEqual(geometry.current(book, 'anchor')['qualified'], mode != 'denied')
                    if mode != 'normal':
                        self.assertEqual(geometry.current(book, 'other-anchor')['counterweight']['reasons'], ['tension_limit'])
                if group == 'supply':
                    self.assertEqual(book.get('current_slots', 'first')['actual_assessment']['voltage'], Fraction('715.6'))
                if group == 'contact' and mode == 'recovered':
                    self.assertEqual(book.get('strips', 'old')['loss'], 840)
                    self.assertEqual(book.get('strips', 'new')['loss'], 1260)
                    self.assertEqual(book.get('wire_wear_cells', 'wire')['loss'], 1050)

    def test_demo_cli_reopen_and_audit(self):
        def call(*args):
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(cli.main(['--db', str(self.path), *args]), 0)
            return json.loads(output.getvalue())
        demo = call('demo')
        first, second, third = demo['paths']
        self.assertEqual(first[-1]['receipt']['result']['piece']['reasons'], [])
        returned = second[-1]['receipt']['result']
        self.assertEqual(returned['piece']['context']['slot']['actual_assessment']['dissipation'], {'n': 45, 'd': 1})
        self.assertEqual(returned['strip_entry']['loss'], {'n': 2100, 'd': 1})
        self.assertEqual(returned['wire_entry']['loss'], {'n': 1050, 'd': 1})
        self.assertEqual(third[-1]['receipt']['result']['wire']['loss'], {'n': 1050, 'd': 1})
        trip = call('contact', 'query', '--journey', 'main-trip')['entities']['journeys'][0]
        self.assertEqual(trip['position'], {'n': 1000, 'd': 1})
        self.assertEqual(trip['status'], 'completed')
        self.assertEqual(call('audit')['reason'], 'audit_ok')
        self.db.execute("UPDATE strip_entries SET data='{}' WHERE seq=(SELECT min(seq) FROM strip_entries)")
        self.assertEqual(ledger.audit(self.db)['entity'], 'strip_entries')

    def test_strict_values_and_request_identity(self):
        for text in ['{"x":1,"x":2}', '{"x":1.5}', '{"x":NaN}']:
            with self.assertRaises(Invalid):
                loads(text, True)
        for value in (True, '1/2', '1.0000001', 10**12 + 1):
            with self.assertRaises(Invalid):
                num(value)
        self.assertEqual(num('0.000001'), Fraction(1, 1000000))
        fixtures.geo_open(self.s)
        obs = dict(kind='counterweight', request_id='new', section='anchor', version='v1', temperature=35000,
                   position=480, mass=800000000, evidence=dict(source='crew', actual_id='physical', time=3))
        write = lambda row: ledger.submit(self.db, 'geometry', 'execute', row)
        original = write(obs)
        self.assertEqual(write(dict(reversed(tuple(obs.items())))), original)
        self.assertEqual(write(dict(obs, position='480'))['reason'], 'request_conflict')
        self.assertEqual(write(dict(obs, request_id='duplicate')), original)
        self.assertEqual(write(dict(obs, request_id='misuse', position='480'))['reason'], 'actual_conflict')
        self.assertEqual(ledger.audit(self.db)['reason'], 'audit_ok')

    def test_rollback_between_wear_entries(self):
        contact_open(self.s, offline=True)
        passing(self.s, 'first', piece(0, 400, [10, 50]), 1, 2)
        self.db.execute('''CREATE TEMP TRIGGER fail_wire BEFORE INSERT ON wire_entries
                          BEGIN SELECT raise(ABORT,'failure'); END''')
        detail = piece(400, 1000, [50, 110])
        with self.assertRaises(sqlite3.DatabaseError):
            passing(self.s, 'second', detail, 2, 3)
        self.db.close()
        with closing(ledger.connect(self.path)) as db:
            book = ledger.Book(db, 1000)
            self.assertEqual(len(book.rows('strip_entries')), 1)
            self.assertEqual(len(book.rows('wire_entries')), 1)
            self.assertEqual(book.get('pantographs', 'bow')['cursor'], 1)
            self.assertEqual(book.get('wire_wear_cells', 'wire')['cursor'], 1)
            self.assertIsNone(db.execute('SELECT receipt FROM requests WHERE request_id=?', (f'test-{len(self.s.steps)+1}',)).fetchone())
            self.s.db = db
            result = passing(self.s, 'second', detail, 2, 3)
            self.assertEqual(result['wire']['loss'], 1050)
            self.assertEqual(len(book.rows('strip_entries')), 2)
            self.assertEqual(len(book.rows('wire_entries')), 2)
            self.assertEqual(ledger.audit(db)['reason'], 'audit_ok')

    def test_competing_charge_reloads_after_lock(self):
        supply_open(self.s)
        charge(self.s, 'shared', ['east', 'west'], 150)
        slot(self.s, 'a', [10, 20], h=15, d=20, b=80, batch='shared')
        slot(self.s, 'b', [10, 20], section='west', h=15, d=20, b=80, batch='shared')
        locked, release, trying = threading.Event(), threading.Event(), threading.Event()
        results, errors = {}, []

        def hold():
            locked.set()
            if not release.wait(5):
                raise RuntimeError('lock barrier timeout')
            return 0

        def worker(key):
            try:
                with closing(ledger.connect(self.path)) as db:
                    if key == 'a':
                        db.create_function('hold_write', 0, hold)
                        db.execute('CREATE TEMP TRIGGER wait_in_write BEFORE INSERT ON slot_redemptions BEGIN SELECT hold_write(); END')
                    else:
                        db.set_trace_callback(lambda sql: trying.set() if sql == 'BEGIN IMMEDIATE' else None)
                    payload = dict(kind='settle', request_id=key, slot=key, version='v1', d=20, b=80, outage=False,
                                   evidence=dict(source='yard', actual_id=key, time=20))
                    results[key] = ledger.submit(db, 'supply', 'execute', payload)
            except Exception as exc:
                errors.append(exc)

        a, b = (threading.Thread(target=worker, args=(key,)) for key in ('a', 'b'))
        a.start()
        try:
            self.assertTrue(locked.wait(5))
            b.start()
            self.assertTrue(trying.wait(5))
            self.assertNotIn('b', results)
        finally:
            release.set()
            for thread in (a, b):
                if thread.ident is not None:
                    thread.join(10)
        self.assertFalse(errors)
        self.assertEqual(results['a']['status'], 'accepted')
        self.assertEqual(results['b']['reason'], 'charge_insufficient')
        charge(self.s, 'new', ['west'], 150, at=10)
        slot(self.s, 'b', [10, 20], section='west', kind='recheck', h=15, d=20, b=80, batch='new')
        settle(self.s, 'b', 20, d=20, b=80)
        self.assertEqual(ledger.audit(self.db)['reason'], 'audit_ok')

    def test_half_open_cut_outage_and_old_configuration(self):
        supply_open(self.s)
        slot(self.s, 'a', [10, 30])
        self.s.s('state', section='east', version='v1', available=[], isolated=True, at=20)
        settle(self.s, 'a', 30, expect='slot_requires_split')
        prefix = settle(self.s, 'a', 20, cut=20)
        self.assertEqual(prefix['closed_remainder'], [20, 30])
        slot(self.s, 'outage', [20, 30])
        outage = settle(self.s, 'outage', 30, outage=True)
        self.assertIsNone(outage['actual_assessment']['voltage'])
        config = ledger.Book(self.db, 1000).get('supply_versions', 'east/v1')
        self.s.s('revise', section='east', previous='v1', version='v2', available=['east1'], isolated=False, at=30,
                 limits=[0, 1000], cells=config['cells'], boundaries=[dict(other='west', point=1000, bridge=True)],
                 rectifiers=config['rectifiers'], combinations=[dict(rectifiers=['east1'], u0=720, resistance=0, rated=200, voltage=[700, 730])])
        slot(self.s, 'stale', [30, 40], expect='stale_supply_version')
        self.assertEqual(ledger.audit(self.db)['reason'], 'audit_ok')

    def test_same_second_and_deferred_material(self):
        contact_open(self.s, offline=True)
        first = passing(self.s, 'unknown', piece(0, 10, [10, 11], speed=20001), 1, 2, kind='abnormal')
        self.assertIsNone(first['wire_entry'])
        second = passing(self.s, 'same-second', piece(10, 20, [10, 11]), 2, 0, kind='abnormal')
        self.assertGreater(second['piece']['seq'], first['piece']['seq'])
        coefficients = dict(strip=dict(per_m=2, per_arc=20), wire=dict(per_m=1, per_arc=10))
        self.s.c('supplement', pass_id='unknown', version='extension', at=12, **coefficients)
        self.s.c('supplement', pass_id='unknown', version='extension', at=13, expect='wear_not_pending', **coefficients)
        book = ledger.Book(self.db, 1000)
        self.assertEqual(book.get('strips', 'old')['loss'], 80)
        self.assertEqual(book.get('wire_wear_cells', 'wire')['loss'], 40)
        self.assertEqual(ledger.audit(self.db)['reason'], 'audit_ok')
