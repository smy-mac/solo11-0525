import io
import json
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from fractions import Fraction
from pathlib import Path

from tram_contact import cli, geometry, ledger
from tram_contact.fixtures import OPEN, Scenario
from tram_contact.values import loads

HEIGHT_BOUNDS = [5400, 5600]
STAGGER_BOUNDS = [-50, 50]
POINTS = ('L', 'M', 'X', 'N', 'R')


def five_point_config(sag=(0, 2)):
    return dict(rule_version='r1',
                rules=dict(t0=15000, x0=420, a=3, travel=[350, 500], tolerance=5,
                           n_per_kg=10, multiplier=2, tension=[15000, 16500]),
                points=[dict(id=pid, height=HEIGHT_BOUNDS, stagger=STAGGER_BOUNDS) for pid in POINTS],
                spans=[dict(id='s1', left='L', middle='M', right='X', sag=list(sag)),
                       dict(id='s2', left='X', middle='N', right='R', sag=list(sag))])


class WorkOrderTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'work.sqlite3'
        self.db = ledger.connect(self.path)
        self.addCleanup(self.db.close)
        ledger.initialize(self.db)
        self.s = Scenario(self.db, 'test')

    def open_anchor(self, heights, *, at_survey=2, stagger=0, config=None):
        self.s.g('anchor', section='anchor', version='v1', **(config or five_point_config()), **OPEN)
        weight = self.s.g('counterweight', section='anchor', version='v1', temperature=35000,
                          position=480, mass=800000000, at=1)
        self.assertEqual(weight['qualified'], True)
        receipt = self.s.g('survey', section='anchor', version='v1', at=at_survey,
                           measurements=[dict(id=pid, height=height, stagger=stagger)
                                         for pid, height in zip(POINTS, heights)])
        return receipt

    def submit(self, **payload):
        request_id = payload.pop('request_id', f'test-{len(self.s.steps)+1}')
        return ledger.submit(self.db, 'geometry', 'execute', dict(payload, request_id=request_id))

    def order(self, options, *, max_moves=2, anticipation=(), order='wo', expected='v1', next_version='v2'):
        return self.submit(kind='work_order', request_id=f'req-{order}', section='anchor', order=order,
                           expected=expected, next_version=next_version, max_moves=max_moves,
                           options=[dict(point=pid, changes=list(changes)) for pid, changes in options],
                           anticipation=[dict(point=pid, shift=list(shift)) for pid, shift in anticipation])

    def survey_at(self, heights, at, *, stagger=0, version='v1', tag=None):
        key = tag or f'survey-{len(self.s.steps)+1}'
        return ledger.submit(self.db, 'geometry', 'execute', dict(
            kind='survey', request_id=key, section='anchor', version=version,
            measurements=[dict(id=pid, height=height, stagger=stagger)
                          for pid, height in zip(POINTS, heights)],
            evidence=dict(source='crew', actual_id=key, time=at)))

    def adjust(self, order='wo', version='v2', at=20):
        request_id = f'adjust-{order}-{len(self.s.steps)+1}'
        return self.submit(kind='work_adjust', section='anchor', order=order, version=version,
                           request_id=request_id,
                           evidence=dict(source='crew', actual_id=request_id, time=at))

    def test_shared_point_only_joint_solution_signs(self):
        self.open_anchor([5500, 5495, 5500, 5501, 5500])
        receipt = self.order([('X', [-6]), ('N', [-1, -4])])
        self.assertEqual(receipt['status'], 'accepted')
        record = receipt['result']
        self.assertEqual(record['status'], 'signed')
        self.assertEqual(record['deltas'], {'X': -6, 'N': -4})
        self.assertEqual(record['predicted_sags'], {'s1': Fraction(2), 's2': Fraction(0)})
        self.assertEqual(record['basis_survey']['time'], 2)
        # Every retained candidate is qualified at signing; N -1 alone is rejected by the joint sag.
        candidate_deltas = [tuple(sorted(c['deltas'].items())) for c in record['candidates']]
        self.assertIn((('N', -1),), candidate_deltas)
        n_minus_one = next(c for c in record['candidates'] if c['deltas'] == {'N': -1})
        self.assertEqual(n_minus_one['sags'], {'s1': Fraction(5), 's2': Fraction(0)})
        self.assertFalse(n_minus_one['qualified'])
        self.assertEqual(n_minus_one['reasons'], ['sag_limit'])
        self.assertNotIn((('N', -4),), [(tuple(sorted(c['deltas'].items())))
                                        for c in record['candidates'] if c['qualified']])
        n_minus_four = next(c for c in record['candidates'] if c['deltas'] == {'N': -4})
        self.assertFalse(n_minus_four['qualified'])
        self.assertEqual(n_minus_four['sags'], {'s1': Fraction(5), 's2': Fraction(3)})
        self.assertNotIn((), candidate_deltas)
        # Signing neither publishes a physical version nor grants geometry qualification; the basis
        # survey stays the latest full survey even though it failed the sag limits.
        book = ledger.Book(self.db, 1000)
        self.assertEqual(book.get('anchor_sections', 'anchor')['version'], 'v1')
        self.assertFalse(geometry.current(book, 'anchor')['qualified'])
        self.assertEqual(geometry.latest_assessment(book, 'anchor', 'v1')['reasons'], ['sag_limit', 'sag_limit'])

    def test_removing_needed_option_denies_and_leaves_no_order(self):
        self.open_anchor([5500, 5495, 5500, 5501, 5500])
        denied = self.order([('X', [-6]), ('N', [-1])], order='wo-denied')
        self.assertEqual(denied['status'], 'denied')
        self.assertEqual(denied['reason'], 'work_order_no_solution')
        book = ledger.Book(self.db, 1000)
        self.assertEqual(book.rows('geometry_work_orders'), [])
        # The original survey and physical version are untouched.
        self.assertEqual(book.get('anchor_sections', 'anchor')['version'], 'v1')
        self.assertIsNotNone(geometry.latest_assessment(book, 'anchor', 'v1'))
        query = self.query('anchor')
        self.assertEqual([d['reason'] for d in query['denials']], ['work_order_no_solution'])

    def test_fewest_move_solution_chosen_without_anticipation(self):
        self.open_anchor([5500, 5496, 5500, 5496, 5500])
        receipt = self.order([('X', [-4]), ('M', [3]), ('N', [3])])
        record = receipt['result']
        self.assertEqual(record['deltas'], {'X': -4})
        self.assertEqual(record['policy'], 'fewest_moves')
        self.assertEqual(record['rationale'], 'no_candidate_survives_anticipation_fewest_moves')
        self.assertEqual(record['predicted_sags'], {'s1': Fraction(2), 's2': Fraction(2)})
        # A work order always changes at least one point, so the all-zero scheme is not offered.
        self.assertNotIn((), [tuple(sorted(c['deltas'].items())) for c in record['candidates']])
        two_point = next(c for c in record['candidates'] if c['deltas'] == {'M': 3, 'N': 3})
        self.assertEqual(two_point['sags'], {'s1': Fraction(1), 's2': Fraction(1)})
        self.assertFalse(record['robust'])

    def test_anticipation_selects_margin_solution_and_governs_start_check(self):
        self.open_anchor([5500, 5496, 5500, 5496, 5500])
        few = self.order([('X', [-4])], order='wo-few')
        self.assertEqual(few['result']['deltas'], {'X': -4})
        margin = self.order([('X', [-4]), ('M', [3]), ('N', [3])], order='wo-margin',
                            anticipation=[('X', [0, 2])])
        record = margin['result']
        self.assertEqual(record['deltas'], {'M': 3, 'N': 3})
        self.assertEqual(record['policy'], 'anticipation_robust')
        self.assertEqual(record['rationale'], 'anticipation_robust_first')
        self.assertTrue(record['robust'])
        # The X-only candidate is retained but shows the anticipated-corner failure.
        x_only = next(c for c in record['candidates'] if c['deltas'] == {'X': -4})
        self.assertFalse(x_only['robust'])
        failure = next(item for item in x_only['corner_failures'] if item['shifts'] == {'X': 2})
        self.assertEqual(failure['sags'], {'s1': Fraction(3), 's2': Fraction(3)})
        self.assertEqual(failure['reasons'], ['sag_limit', 'sag_limit'])

        # Crew re-surveys on the old physical version: X reads 2 mm higher than the basis.
        start = self.survey_at([5500, 5496, 5502, 5496, 5500], 10, tag='start-survey')
        self.assertEqual(start['evidence']['time'], 10)
        self.assertGreater(start['evidence']['fact_id'], record['basis_seq'])

        # The few-move order now adjudicates to 3/3 mm and is refused; nothing is published.
        refused = self.adjust('wo-few', at=20)
        self.assertEqual(refused['status'], 'denied')
        self.assertEqual(refused['reason'], 'work_order_start_rejected')
        self.assertEqual(refused['details']['reasons'], ['sag_limit', 'sag_limit'])
        book = ledger.Book(self.db, 1000)
        self.assertEqual(book.get('anchor_sections', 'anchor')['version'], 'v1')
        self.assertEqual(book.get('geometry_work_orders', 'anchor/wo-few')['status'], 'signed')
        self.assertIsNotNone(geometry.latest_assessment(book, 'anchor', 'v1'))

        # The margin order adjudicates to 2/2 mm against the same current limits and publishes.
        published = self.adjust('wo-margin', at=21)
        self.assertEqual(published['status'], 'accepted')
        result = published['result']['order']
        self.assertEqual(result['status'], 'adjusted')
        self.assertEqual(result['sags'], {'s1': Fraction(2), 's2': Fraction(2)})
        book = ledger.Book(self.db, 1000)
        self.assertEqual(book.get('geometry_work_orders', 'anchor/wo-margin')['start_survey']['time'], 10)
        self.assertEqual(book.get('geometry_work_orders', 'anchor/wo-margin')['basis_survey']['time'], 2)
        anchor = book.get('anchor_sections', 'anchor')
        self.assertEqual(anchor['version'], 'v2')
        stored = book.get('geometry_work_orders', 'anchor/wo-margin')
        self.assertEqual(stored['result']['final_heights'],
                         {'L': 5500, 'M': 5499, 'X': 5502, 'N': 5499, 'R': 5500})
        # The published limit intervals are carried over unchanged; only the as-built heights move.
        v2_points = {p['point_id']: p['height'] for p in book.rows('wire_points') if p['version'] == 'v2'}
        self.assertTrue(all(bounds == HEIGHT_BOUNDS for bounds in v2_points.values()))
        # The new version has no survey of its own yet, so it is not geometrically qualified.
        self.assertFalse(geometry.current(book, 'anchor')['qualified'])
        query = self.query('anchor')
        order_rows = {row['id']: row for row in query['entities']['geometry_work_orders']}
        self.assertEqual(order_rows['anchor/wo-margin']['basis_survey']['time'], 2)
        self.assertEqual(order_rows['anchor/wo-margin']['start_survey']['time'], 10)
        self.assertIn('work_order_start_rejected', [d['reason'] for d in query['denials']])

    def test_reading_outside_anticipation_range_is_still_accepted(self):
        self.open_anchor([5500, 5496, 5500, 5496, 5500])
        margin = self.order([('X', [-4]), ('M', [3]), ('N', [3])], order='wo-margin',
                            anticipation=[('X', [0, 2])])
        # A 3 mm rise exceeds the stated range, but the survey itself is still booked honestly.
        start = self.survey_at([5500, 5496, 5503, 5496, 5500], 10)
        self.assertEqual(start['result']['qualified'], False)
        refused = self.adjust('wo-margin', at=20)
        self.assertEqual(refused['reason'], 'work_order_start_rejected')
        self.assertEqual(margin['result']['deltas'], {'M': 3, 'N': 3})

    def test_signed_order_cannot_republish_after_another_adjustment(self):
        self.open_anchor([5500, 5496, 5500, 5496, 5500])
        self.order([('X', [-4]), ('M', [3]), ('N', [3])], order='wo-margin',
                   anticipation=[('X', [0, 2])])
        self.survey_at([5500, 5496, 5502, 5496, 5500], 10)
        # A different maintenance job replaces the physical version through the legacy adjust entry,
        # carrying its own rule version so the rule-version conflict guard does not apply.
        other_cfg = five_point_config()
        other_cfg['rule_version'] = 'r2'
        self.s.g('adjust', section='anchor', previous='v1', version='v-other',
                 compensation_changed=True, at=15, **other_cfg)
        refused = self.adjust('wo-margin', version='v3', at=20)
        self.assertEqual(refused['reason'], 'work_order_version_replaced')
        book = ledger.Book(self.db, 1000)
        self.assertEqual(book.get('anchor_sections', 'anchor')['version'], 'v-other')
        self.assertEqual(book.get('geometry_work_orders', 'anchor/wo-margin')['status'], 'signed')

    def test_adjust_requires_a_new_complete_survey_after_signing(self):
        self.open_anchor([5500, 5496, 5500, 5496, 5500])
        self.order([('X', [-4]), ('M', [3]), ('N', [3])], order='wo-margin',
                   anticipation=[('X', [0, 2])])
        # No newer survey: the start-of-work recheck cannot run.
        refused = self.adjust('wo-margin', at=20)
        self.assertEqual(refused['reason'], 'work_order_start_survey_missing')

    def query(self, key):
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(['--db', str(self.path), 'geometry', 'query', key]), 0)
        return json.loads(output.getvalue())


class ContactRecoveryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'contact.sqlite3'
        self.db = ledger.connect(self.path)
        self.addCleanup(self.db.close)
        ledger.initialize(self.db)
        self.s = Scenario(self.db, 'test')

    def test_plan_blocked_until_new_version_survey_recovers_qualification(self):
        from tram_contact.fixtures import charge, contact_open, piece, plan, slot, supply_open
        s = self.s
        # Supply side: east section feeding the wire cell.
        supply_open(s)
        charge(s, 'start', ['east'], 5000)
        slot(s, 'work-feed', [100, 200], h=10, batch='start')
        contact_open(s, offline=False)
        # Geometry anchor with the five-point layout, qualified on v1.
        s.g('anchor', section='anchor', version='v1', **five_point_config(), **OPEN)
        s.g('counterweight', section='anchor', version='v1', temperature=35000,
            position=480, mass=800000000, at=1)
        s.g('survey', section='anchor', version='v1', at=2,
            measurements=[dict(id=pid, height=5500, stagger=20) for pid in POINTS])
        route = piece(100, 200, [100, 200], 'work-feed')
        first = plan(s, 'run-plan', 'run-trip', route)
        self.assertEqual(first['status'], 'planned')

        # Sign and execute a work order adjustment that publishes v2 without its own survey.
        heights = [5500, 5496, 5500, 5496, 5500]
        s.g('survey', section='anchor', version='v1', at=10,
            measurements=[dict(id=pid, height=height, stagger=20) for pid, height in zip(POINTS, heights)])
        order = ledger.submit(s.db, 'geometry', 'execute', dict(
            kind='work_order', request_id='test-wo', section='anchor', order='wo', expected='v1',
            next_version='v2', max_moves=2,
            options=[dict(point='X', changes=[-4]), dict(point='M', changes=[3]), dict(point='N', changes=[3])],
            anticipation=[dict(point='X', shift=[0, 2])]))
        self.assertEqual(order['result']['deltas'], {'M': 3, 'N': 3})
        s.g('survey', section='anchor', version='v1', at=11,
            measurements=[dict(id=pid, height=height, stagger=20)
                          for pid, height in zip(POINTS, [5500, 5496, 5502, 5496, 5500])])
        adjusted = ledger.submit(s.db, 'geometry', 'execute', dict(
            kind='work_adjust', request_id='test-adjust', section='anchor', order='wo', version='v2',
            evidence=dict(source='crew', actual_id='adjust-wo', time=12)))
        self.assertEqual(adjusted['status'], 'accepted')

        # The fragment starts at second 150 while v2 still lacks a survey: geometry qualification missing.
        blocked = ledger.submit(s.db, 'contact', 'execute', dict(
            kind='plan', request_id='test-blocked', plan='run-plan-2', journey='run-trip-2',
            bow='bow', direction='forward', pieces=[piece(100, 200, [150, 160], 'work-feed')]))
        self.assertEqual(blocked['status'], 'denied')
        self.assertEqual(blocked['reason'], 'precheck_failed')
        self.assertIn('geometry_unqualified', blocked['details']['reasons'])

        # Full-point qualified survey for the new version, before the fragment starts. Compensation
        # evidence carries over, so no new counterweight observation is required.
        s.g('survey', section='anchor', version='v2', at=140,
            measurements=[dict(id=pid, height=5500, stagger=20) for pid in POINTS])
        book = ledger.Book(s.db, 1000)
        self.assertTrue(geometry.current(book, 'anchor', 140)['qualified'])

        recovered = ledger.submit(s.db, 'contact', 'execute', dict(
            kind='plan', request_id='test-recovered', plan='run-plan-3', journey='run-trip-3',
            bow='bow', direction='forward', pieces=[piece(100, 200, [150, 160], 'work-feed')]))
        self.assertEqual(recovered['status'], 'accepted')
        self.assertEqual(recovered['result']['status'], 'planned')

        # Queries separate the signed prediction, the physical adjustment and the qualifying survey.
        query = cli_query(self.path, 'geometry', 'anchor')
        orders = {row['id']: row for row in query['entities']['geometry_work_orders']}
        self.assertEqual(orders['anchor/wo']['basis_survey']['time'], 10)
        self.assertEqual(orders['anchor/wo']['start_survey']['time'], 11)
        assessments = [r for r in query['entities']['geometry_assessments'] if r['version'] == 'v2']
        self.assertEqual([r['evidence']['time'] for r in assessments], [140])
        self.assertEqual(ledger.audit(s.db)['reason'], 'audit_ok')


def cli_query(path, mode, key):
    with redirect_stdout(io.StringIO()) as output:
        assert cli.main(['--db', str(path), mode, 'query', key]) == 0
    return json.loads(output.getvalue())


if __name__ == '__main__':
    unittest.main()
