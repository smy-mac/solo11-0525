import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from tram_contact import cli, fixtures, ledger
from tram_contact.fixtures import Scenario

# Fixed policy implemented by production code: complete routes first, then the
# route reaching the target earliest (candidate-name tuple breaks arrival ties).
# It protects timetable punctuality and section clearance; wear limits remain
# hard gates for every route, so a locally cheap prefix can never win by itself.
PRIORITY = 'earliest_arrival'


class CandidateTripTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'trips.sqlite3'
        self.db = ledger.connect(self.path)
        self.addCleanup(self.db.close)
        ledger.initialize(self.db)
        self.seq = 0

    def scenario(self):
        return Scenario(self.db, 'trip')

    def open_line(self, s, wire_margin):
        """Geometry + one powered section, one wire cell with the given margin."""
        fixtures.geo_open(s)
        fixtures.supply_open(s)  # section east [0,1000], cell 'wire'
        # One speed band each: per_arc chosen so 1 arc == 1 um for both ledgers.
        for name, per_arc in [('carbon', 100), ('copper', 50)]:
            s.c('material', material=name, version='v1', speed=[0, 20000],
                source='training', opening_id='opening',
                bands=[dict(speed=[0, 20000], per_m=0, per_arc=per_arc, force=[60, 100])])
        s.c('bow', bow='bow', cursor=0, source='training', opening_id='opening')
        minimum = 1000
        s.c('wire', cell='wire', section='east', anchor='anchor', limits=[0, 1000], cursor=0,
            version='v1', material='copper', material_version='v1',
            initial=minimum + wire_margin, minimum=minimum, mg_per_um=50,
            source='training', opening_id='opening')
        s.c('strip', strip='s1', version='v1', material='carbon', material_version='v1',
            initial=50000, minimum=100, mg_per_um=100, source='training', opening_id='opening')
        s.c('install', bow='bow', strip='s1', version='v1', at=0)

    def slot(self, s, key, window):
        fixtures.slot(s, key, window)

    def settle(self, s, key, end, cut=None):
        fixtures.settle(s, key, end, **(dict(cut=cut) if cut is not None else {}))

    def candidate(self, name, start, end, window, slot_id, arcs, cell='wire'):
        return dict(name=name, cell=cell, cell_version='v1', start=start, end=end,
                    interval=window, speed=10000, slot=slot_id, arcs=arcs)

    def issue(self, s, journey, candidates, start=0, end=100, deadline=100,
              bow='bow', direction='forward', expect='ok'):
        return s.c('trip', journey=journey, bow=bow, direction=direction, start=start,
                   end=end, deadline=deadline, candidates=candidates, expect=expect)

    def pass_actual(self, candidate, *, pass_id, arcs, seq_n, at=None,
                    bow='bow', strip='s1', trip=None, expect='ok'):
        """Submit a physical passage straight through ledger so evidence ids are fixed."""
        detail = {k: v for k, v in candidate.items() if k not in ('name', 'arcs')}
        payload = dict(pass_id=pass_id, bow=bow, strip=strip, strip_version='v1',
                       bow_sequence=seq_n, wire_sequence=seq_n,
                       direction='forward' if candidate['end'] > candidate['start'] else 'reverse',
                       distance=abs(candidate['end'] - candidate['start']), arcs=arcs, force=90,
                       **detail)
        if trip is not None:
            payload.update(trip=trip, candidate=candidate['name'], journey=trip)
        result = ledger.submit(self.db, 'contact', 'execute', dict(
            payload, request_id=pass_id, kind='pass',
            evidence=dict(source='crew', actual_id=pass_id + '-ev',
                          time=at if at is not None else candidate['interval'][1])))
        self.assertEqual(result['status'], 'accepted' if expect == 'ok' else 'denied', result)
        if expect != 'ok':
            self.assertEqual(result['reason'], expect)
        return result

    def book(self):
        return ledger.Book(self.db, 1000)

    def recheck(self, s, journey, candidates, start=0, end=100, deadline=100, expect='ok'):
        return s.c('trip_recheck', journey=journey, bow='bow', direction='forward',
                   start=start, end=end, deadline=deadline, candidates=candidates, expect=expect)

    # ------------------------------------------------------------------
    # Boundary: 10 um cell margin, early 7 um vs late 3 um, shared tail 4 um.
    # ------------------------------------------------------------------
    def test_boundary_picks_late_prefix_and_keeps_three_micron_margin(self):
        s = self.scenario()
        self.open_line(s, wire_margin=10)
        self.slot(s, 'a', [10, 20]); self.settle(s, 'a', 20)
        self.slot(s, 'b', [20, 30]); self.settle(s, 'b', 30)
        self.slot(s, 'c', [30, 45]); self.settle(s, 'c', 45)
        candidates = [
            self.candidate('early', 0, 50, [10, 20], 'a', 7),
            self.candidate('late', 0, 50, [20, 25], 'b', 3),
            self.candidate('tail', 50, 100, [30, 40], 'c', 4),
        ]
        receipt = self.issue(s, 'j-boundary', candidates, deadline=60)
        self.assertEqual(receipt['priority'], PRIORITY)
        trip = receipt['trip']
        self.assertEqual(trip['selected'], ['late', 'tail'])
        self.assertEqual(trip['remainder'], ['late', 'tail'])
        self.assertEqual(receipt['route_key'], ['late', 'tail'])
        # Per-piece predicted residuals for the shared wire cell.
        wire_predictions = [next(p for p in proof['predictions'] if p['kind'] == 'wire')
                            for proof in trip['proofs']]
        self.assertEqual(wire_predictions[0]['loss'], 150)       # 3 um * 50 mg/um
        self.assertEqual(wire_predictions[0]['margin'], 7)
        self.assertEqual(wire_predictions[1]['total'], 350)      # 7 um cumulative
        self.assertEqual(wire_predictions[1]['margin'], 3)       # 10 - 7 = 3 um headroom
        self.assertEqual(ledger.audit(self.db)['reason'], 'audit_ok')

    def test_removing_late_prefix_denies_fresh_trip_without_side_effects(self):
        s = self.scenario()
        self.open_line(s, wire_margin=10)
        self.slot(s, 'a', [10, 20]); self.settle(s, 'a', 20)
        self.slot(s, 'c', [30, 45]); self.settle(s, 'c', 45)
        candidates = [
            self.candidate('early', 0, 50, [10, 20], 'a', 7),
            self.candidate('tail', 50, 100, [30, 40], 'c', 4),
        ]
        denial = self.issue(s, 'j-denied', candidates, deadline=60, expect='trip_no_feasible_route')
        self.assertNotIn('result', denial)
        book = self.book()
        self.assertEqual(book.rows('candidate_trips'), [])
        self.assertEqual(book.get('wire_wear_cells', 'wire')['loss'], 0)
        self.assertEqual(book.get('strips', 's1')['loss'], 0)
        self.assertEqual(book.get('wire_wear_cells', 'wire')['cursor'], 0)
        self.assertEqual(book.get('pantographs', 'bow')['cursor'], 0)
        # The denial is still visible in the contact query, no new plan exists.
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(['--db', str(self.path), 'contact', 'query', '--journey', 'j-denied']), 0)
        response = json.loads(output.getvalue())
        self.assertEqual(response['entities']['candidate_trips'], [])
        self.assertEqual(response['denials'][0]['reason'], 'trip_no_feasible_route')
        self.assertEqual(ledger.audit(self.db)['reason'], 'audit_ok')

    # ------------------------------------------------------------------
    # Fixed policy: earliest arrival wins among complete routes (11 um margin).
    # ------------------------------------------------------------------
    def test_fixed_priority_issues_earliest_complete_route(self):
        s = self.scenario()
        self.open_line(s, wire_margin=11)
        self.slot(s, 'fast-a', [10, 20]); self.slot(s, 'fast-b', [20, 30])
        self.slot(s, 'slow-a', [30, 40]); self.slot(s, 'slow-b', [40, 60])
        candidates = [
            self.candidate('fast1', 0, 50, [10, 20], 'fast-a', 6),
            self.candidate('fast2', 50, 100, [20, 25], 'fast-b', 5),   # total 11 um, arrives 25
            self.candidate('slow1', 0, 50, [30, 40], 'slow-a', 4),
            self.candidate('slow2', 50, 100, [40, 55], 'slow-b', 3),   # total 7 um, arrives 55
        ]
        receipt = self.issue(s, 'j-priority', candidates, deadline=80)
        self.assertEqual(receipt['priority'], PRIORITY)
        self.assertEqual(receipt['trip']['selected'], ['fast1', 'fast2'])
        self.assertEqual(receipt['arrival'], 25)
        proofs = {proof['piece']['name']: proof for proof in receipt['trip']['proofs']}
        self.assertEqual(next(p for p in proofs['fast2']['predictions'] if p['kind'] == 'wire')['margin'], 0)
        self.assertEqual(ledger.audit(self.db)['reason'], 'audit_ok')

    def test_priority_plays_through_and_blocks_then_allows_follow_up_short_trip(self):
        # Fast route consumes the full 11 um: a later 2 um short trip on the same
        # cell cannot be released under the earliest-arrival policy.
        s = self.scenario()
        self.open_line(s, wire_margin=11)
        self.slot(s, 'fast-a', [10, 20]); self.settle(s, 'fast-a', 20)
        self.slot(s, 'fast-b', [20, 30]); self.settle(s, 'fast-b', 30)
        self.slot(s, 'slow-a', [30, 40]); self.settle(s, 'slow-a', 40)
        self.slot(s, 'slow-b', [40, 60]); self.settle(s, 'slow-b', 60)
        self.slot(s, 'short-slot', [70, 80])
        candidates = [
            self.candidate('fast1', 0, 50, [10, 20], 'fast-a', 6),
            self.candidate('fast2', 50, 100, [20, 25], 'fast-b', 5),
            self.candidate('slow1', 0, 50, [30, 40], 'slow-a', 4),
            self.candidate('slow2', 50, 100, [40, 55], 'slow-b', 3),
        ]
        issued = self.issue(s, 'j-main', candidates, deadline=80)['trip']
        self.assertEqual(issued['selected'], ['fast1', 'fast2'])
        # Actual passages honor the budget exactly.
        self.pass_actual(candidates[0], pass_id='p1', arcs=6, seq_n=1, trip='j-main')
        self.pass_actual(candidates[1], pass_id='p2', arcs=5, seq_n=2, trip='j-main')
        trip = self.book().get('candidate_trips', 'j-main')
        self.assertEqual(trip['status'], 'completed')
        self.assertEqual(self.book().get('wire_wear_cells', 'wire')['residual'], 1000)
        # A second, otherwise qualified bow applies for a 2 um short trip.
        s.c('bow', bow='bow2', cursor=0, source='training', opening_id='opening')
        s.c('strip', strip='s2', version='v1', material='carbon', material_version='v1',
            initial=50000, minimum=100, mg_per_um=100, source='training', opening_id='opening')
        s.c('install', bow='bow2', strip='s2', version='v1', at=65)
        short = [self.candidate('short', 0, 20, [70, 75], 'short-slot', 2)]
        self.issue(s, 'j-short', short, start=0, end=20, deadline=90, bow='bow2',
                   expect='trip_no_feasible_route')
        self.assertEqual(ledger.audit(self.db)['reason'], 'audit_ok')

    def test_slower_route_would_have_preserved_capacity_for_follow_up(self):
        # Same application shape; the slow route (7 um) leaves room for the 2 um
        # short trip. The dispatch policy does not select it here, but the ledger
        # demonstrates the protected capacity trade-off the policy gives up.
        s = self.scenario()
        self.open_line(s, wire_margin=11)
        self.slot(s, 'slow-a', [30, 40]); self.settle(s, 'slow-a', 40)
        self.slot(s, 'slow-b', [40, 60]); self.settle(s, 'slow-b', 60)
        self.slot(s, 'short-slot', [70, 80])
        slow = [
            self.candidate('slow1', 0, 50, [30, 40], 'slow-a', 4),
            self.candidate('slow2', 50, 100, [40, 55], 'slow-b', 3),
        ]
        receipt = self.issue(s, 'j-slow', slow, deadline=80)
        self.assertEqual(receipt['trip']['selected'], ['slow1', 'slow2'])
        self.pass_actual(slow[0], pass_id='q1', arcs=4, seq_n=1, trip='j-slow')
        self.pass_actual(slow[1], pass_id='q2', arcs=3, seq_n=2, trip='j-slow')
        s.c('bow', bow='bow2', cursor=0, source='training', opening_id='opening')
        s.c('strip', strip='s2', version='v1', material='carbon', material_version='v1',
            initial=50000, minimum=100, mg_per_um=100, source='training', opening_id='opening')
        s.c('install', bow='bow2', strip='s2', version='v1', at=65)
        short = [self.candidate('short', 0, 20, [70, 75], 'short-slot', 2)]
        follow = self.issue(s, 'j-short', short, start=0, end=20, deadline=90, bow='bow2')
        self.assertEqual(follow['trip']['selected'], ['short'])
        self.assertEqual(ledger.audit(self.db)['reason'], 'audit_ok')

    # ------------------------------------------------------------------
    # Actual arcs diverge from the budget: remainder recomputed from real wear.
    # ------------------------------------------------------------------
    def test_actual_overrun_recomputes_remainder_and_old_authorization_is_dead(self):
        s = self.scenario()
        self.open_line(s, wire_margin=12)
        self.slot(s, 'a', [10, 20]); self.settle(s, 'a', 20)
        self.slot(s, 'b', [20, 30])
        self.slot(s, 'c', [30, 40])
        self.slot(s, 'd', [40, 50])
        candidates = [
            self.candidate('first', 0, 50, [10, 20], 'a', 4),
            self.candidate('six', 50, 100, [20, 25], 'b', 6),    # earlier, heavier
            self.candidate('three', 50, 100, [30, 35], 'c', 3),  # later, lighter
            self.candidate('end6', 100, 150, [25, 30], 'b', 1),
            self.candidate('end3', 100, 150, [40, 45], 'd', 1),
        ]
        issued = self.issue(s, 'j-diverge', candidates, end=150, deadline=60)['trip']
        self.assertEqual(issued['selected'], ['first', 'six', 'end6'])  # earliest arrival
        # First piece really costs 8 um instead of the budgeted 4 um.
        receipt = self.pass_actual(candidates[0], pass_id='p1', arcs=8, seq_n=1, trip='j-diverge')
        trip = receipt['result']['trip']
        self.assertEqual(trip['status'], 'active')
        self.assertEqual(trip['remainder'], ['three', 'end3'])  # 8+3+1 == 12, exactly at limit
        self.assertEqual(trip['position'], 50)
        self.assertEqual(trip['clock'], 20)
        # The previously authorized six-piece can no longer draw another entry:
        # the ledger cursor expects seq 2, but even with the right sequence the
        # remainder no longer names it. Probe the authorization gate directly.
        self.pass_actual(candidates[1], pass_id='p2-old', arcs=6, seq_n=2,
                         at=25, trip='j-diverge', expect='trip_candidate_mismatch')
        # Re-sending the first physical fact returns the original receipt: no wear,
        # no cursor movement. The cursor already sits at 1, so the replayed seq 1
        # is stopped at the sequence gate before any wear logic runs.
        self.pass_actual(candidates[0], pass_id='p1-repeat-id', arcs=8, seq_n=1,
                         at=20, trip='j-diverge', expect='sequence_gap')
        # Replaying with the next free sequence still hits the fact idempotency
        # layer and returns the original receipt untouched.
        repeat = ledger.submit(self.db, 'contact', 'execute', dict(
            {k: v for k, v in dict(
                pass_id='p1', bow='bow', strip='s1', strip_version='v1', bow_sequence=1,
                wire_sequence=1, direction='forward', distance=50, arcs=8, force=90,
                trip='j-diverge', candidate='first', journey='j-diverge',
                **{k: v for k, v in candidates[0].items() if k not in ('name', 'arcs')}).items()},
            request_id='p1-repeat', kind='pass',
            evidence=dict(source='crew', actual_id='p1-ev', time=20)))
        self.assertEqual(repeat['commit_seq'], receipt['commit_seq'])
        wire = self.book().get('wire_wear_cells', 'wire')
        self.assertEqual(wire['loss'], 400)       # still a single 8 um entry
        self.assertEqual(wire['cursor'], 1)
        self.assertEqual(self.book().get('pantographs', 'bow')['cursor'], 1)
        self.assertEqual(len(self.book().rows('wire_entries')), 1)
        self.assertEqual(ledger.audit(self.db)['reason'], 'audit_ok')

    def test_deleting_remaining_connection_moves_trip_to_review_and_pauses_authorization(self):
        s = self.scenario()
        self.open_line(s, wire_margin=12)
        self.slot(s, 'a', [10, 20]); self.settle(s, 'a', 20)
        self.slot(s, 'b', [20, 30])
        self.slot(s, 'd', [40, 50])
        candidates = [
            self.candidate('first', 0, 50, [10, 20], 'a', 4),
            self.candidate('six', 50, 100, [20, 25], 'b', 6),
            self.candidate('end6', 100, 150, [25, 30], 'b', 1),
        ]
        self.issue(s, 'j-review', candidates, end=150, deadline=60)
        self.pass_actual(candidates[0], pass_id='p1', arcs=8, seq_n=1, trip='j-review')
        trip = self.book().get('candidate_trips', 'j-review')
        self.assertEqual(trip['status'], 'review')
        self.assertEqual(trip['remainder'], [])
        # Any further physical passage is refused while the remainder is paused.
        self.pass_actual(candidates[1], pass_id='p2', arcs=6, seq_n=2,
                         at=25, trip='j-review', expect='trip_remainder_paused')
        # Re-sending the first fact returns the original receipt via fact idempotency;
        # the cursor stays at 1 and no second wear entry is posted.
        again = ledger.submit(self.db, 'contact', 'execute', dict(
            dict(pass_id='p1', bow='bow', strip='s1', strip_version='v1', bow_sequence=1,
                 wire_sequence=1, direction='forward', distance=50, arcs=8, force=90,
                 trip='j-review', candidate='first', journey='j-review',
                 **{k: v for k, v in candidates[0].items() if k not in ('name', 'arcs')}),
            request_id='p1-dup', kind='pass',
            evidence=dict(source='crew', actual_id='p1-ev', time=20)))
        self.assertEqual(again['result']['trip']['status'], 'review')
        self.assertEqual(self.book().get('wire_wear_cells', 'wire')['cursor'], 1)
        self.assertEqual(len(self.book().rows('wire_entries')), 1)
        self.assertEqual(ledger.audit(self.db)['reason'], 'audit_ok')

    # ------------------------------------------------------------------
    # Supply change after a budget-matching first passage: only candidates whose
    # settled slot still covers the full piece window survive the recheck.
    # ------------------------------------------------------------------
    def test_supply_recheck_reconnects_only_fully_covered_candidates(self):
        s = self.scenario()
        self.open_line(s, wire_margin=20)
        self.slot(s, 'a', [10, 20]); self.settle(s, 'a', 20)
        self.slot(s, 'b', [20, 30])          # will be settled early as [20,25)
        self.slot(s, 'd', [30, 35])          # early finish slot for the middle route
        self.slot(s, 'c', [35, 45])          # independent, stays valid
        candidates = [
            self.candidate('first', 0, 50, [10, 20], 'a', 2),
            self.candidate('middle', 50, 100, [24, 28], 'b', 3),   # crosses the cut at 25
            self.candidate('detour', 50, 100, [35, 40], 'c', 3),
            self.candidate('finish-fast', 100, 150, [30, 33], 'd', 2),
            self.candidate('finish-late', 100, 150, [40, 44], 'c', 2),
        ]
        issued = self.issue(s, 'j-supply', candidates, end=150, deadline=60)['trip']
        self.assertEqual(issued['selected'], ['first', 'middle', 'finish-fast'])
        self.assertEqual(issued['remainder'], ['first', 'middle', 'finish-fast'])
        before_recheck_seq = self.db.execute('SELECT max(seq) FROM requests').fetchone()[0]
        # First passage matches its budget exactly.
        self.pass_actual(candidates[0], pass_id='p1', arcs=2, seq_n=1, trip='j-supply')
        self.settle(s, 'b', 25, cut=25)      # actual window [20,25), [24,28) no longer covered
        self.settle(s, 'd', 35)
        recheck = self.recheck(s, 'j-supply', candidates, end=150, deadline=60)
        self.assertTrue(recheck['feasible'])
        trip = recheck['trip']
        self.assertEqual(trip['remainder'], ['detour', 'finish-late'])
        self.assertEqual(trip['status'], 'active')
        # Old piece [24,28) is no longer authorized against the shortened slot.
        self.pass_actual(candidates[1], pass_id='p2-old', arcs=3, seq_n=2,
                         at=28, trip='j-supply', expect='trip_candidate_mismatch')
        # The newly signed candidate continues the trip.
        self.settle(s, 'c', 45)
        self.pass_actual(candidates[2], pass_id='p2', arcs=3, seq_n=2,
                         at=40, trip='j-supply')
        self.pass_actual(candidates[4], pass_id='p3', arcs=2, seq_n=3,
                         at=44, trip='j-supply')
        self.assertEqual(self.book().get('candidate_trips', 'j-supply')['status'], 'completed')
        # Query still shows the original first passage, both ledger entries and
        # the cursor, plus the different remainders before/after recheck.
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(['--db', str(self.path), 'contact', 'query',
                                       '--journey', 'j-supply']), 0)
        entities = json.loads(output.getvalue())['entities']
        row = entities['candidate_trips'][0]
        self.assertEqual(row['history'][0]['remainder'], ['first', 'middle', 'finish-fast'])  # issued route
        self.assertEqual(row['history'][1]['remainder'], ['middle', 'finish-fast'])  # after actual, before supply cut
        self.assertEqual(row['history'][2]['remainder'], ['detour', 'finish-late'])  # post-recheck
        passes = {p['id']: p for p in entities['contact_passes']}
        self.assertEqual(passes['p1']['arcs'], 2)
        self.assertEqual(passes['p1']['candidate'], 'first')
        self.assertEqual(len(entities['wire_entries']), 3)
        self.assertEqual(len(entities['strip_entries']), 3)
        # Asset cursors and both wear ledgers are read straight from the snapshot.
        self.assertEqual(self.book().get('wire_wear_cells', 'wire')['cursor'], 3)
        self.assertEqual(self.book().get('pantographs', 'bow')['cursor'], 3)
        self.assertEqual(len(self.book().rows('wire_entries')), 3)
        self.assertEqual(len(self.book().rows('strip_entries')), 3)
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(['--db', str(self.path), 'contact', 'query',
                                       '--journey', 'j-supply', '--at', str(before_recheck_seq)]), 0)
        old = json.loads(output.getvalue())['entities']['candidate_trips'][0]
        self.assertEqual(old['remainder'], ['first', 'middle', 'finish-fast'])
        self.assertEqual(ledger.audit(self.db)['reason'], 'audit_ok')

    # ------------------------------------------------------------------
    # Structural gates: direction, waiting at joints, unknown material bands.
    # ------------------------------------------------------------------
    def test_reverse_direction_chain_and_waiting_at_joint(self):
        s = self.scenario()
        self.open_line(s, wire_margin=10)
        self.slot(s, 'r1', [40, 50]); self.settle(s, 'r1', 50)
        self.slot(s, 'r2', [60, 70]); self.settle(s, 'r2', 70)
        candidates = [
            self.candidate('back1', 100, 50, [40, 45], 'r1', 2),
            # The tram may wait: next interval starts well after the first ends.
            self.candidate('back2', 50, 0, [60, 65], 'r2', 3),
        ]
        receipt = self.issue(s, 'j-reverse', candidates, start=100, end=0,
                             deadline=80, direction='reverse')
        self.assertEqual(receipt['trip']['selected'], ['back1', 'back2'])
        self.pass_actual(candidates[0], pass_id='r1', arcs=2, seq_n=1, trip='j-reverse')
        self.pass_actual(candidates[1], pass_id='r2', arcs=3, seq_n=2, trip='j-reverse')
        self.assertEqual(self.book().get('candidate_trips', 'j-reverse')['status'], 'completed')
        self.assertEqual(ledger.audit(self.db)['reason'], 'audit_ok')

    def test_unknown_material_band_is_never_treated_as_zero_wear(self):
        s = self.scenario()
        self.open_line(s, wire_margin=10)
        self.slot(s, 'fast', [10, 20]); self.settle(s, 'fast', 20)
        # 25000 mm/s lies outside both material speed domains ([0,20000]).
        fast = dict(self.candidate('fast', 0, 100, [10, 15], 'fast', 0), speed=25000)
        denial = self.issue(s, 'j-unknown', [fast], deadline=60, expect='trip_no_feasible_route')
        self.assertEqual(denial['details'], {})
        self.assertEqual(self.book().get('wire_wear_cells', 'wire')['loss'], 0)
        self.assertEqual(ledger.audit(self.db)['reason'], 'audit_ok')

    def test_duplicate_candidate_names_and_missing_chain_are_rejected(self):
        s = self.scenario()
        self.open_line(s, wire_margin=10)
        self.slot(s, 'a', [10, 20])
        candidates = [
            self.candidate('same', 0, 40, [10, 15], 'a', 1),
            self.candidate('same', 0, 40, [10, 15], 'a', 1),
        ]
        self.issue(s, 'j-dup', candidates, expect='duplicate_id')
        gap = [self.candidate('lonely', 0, 40, [10, 15], 'a', 1)]
        self.issue(s, 'j-gap', gap, expect='trip_no_feasible_route')
        self.assertEqual(ledger.audit(self.db)['reason'], 'audit_ok')

    def test_offline_condition_and_bridge_candidates_are_structurally_rejected(self):
        s = self.scenario()
        self.open_line(s, wire_margin=10)
        s.c('opening', condition='offline', version='v1', cell='wire', cell_version='v1',
            slot='offline-slot', limits=[0, 1000], interval=[0, 10000], geometry_ok=True,
            supply_ok=True, source='training', opening_id='opening')
        offline = dict(self.candidate('off', 0, 50, [10, 20], 'offline-slot', 1), condition='offline')
        with self.assertRaises(Exception):
            self.issue(s, 'j-offline', [offline], expect='invalid_input')
        bridge = dict(self.candidate('bridge', 0, 50, [10, 20], 'a', 1), touch='west')
        with self.assertRaises(Exception):
            self.issue(s, 'j-bridge', [bridge], expect='invalid_input')
        self.assertEqual(ledger.audit(self.db)['reason'], 'audit_ok')


if __name__ == '__main__':
    unittest.main()
