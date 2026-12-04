"""Regression cases for the named cross-section supply transfer.

The fixture keeps two sections fed from one equipment pool: ``a`` and ``r``
on ``east``, ``b`` and ``x`` on ``west``.  ``x`` is retired at t=20 and both
sections keep an 80 A slot on [30, 40).  ``r`` is the shared spare, so the
batch either leaves it on ``east`` or moves it to ``west``.
"""

import io
import json
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from fractions import Fraction
from pathlib import Path

from tram_contact import cli, ledger
from tram_contact.fixtures import (Scenario, combination, contact_open, geo_open,
                                   group_open, transfer_section)


def plan(east, west):
    return [transfer_section('east', 'v1', 'e2', ['a', 'r'], east),
            transfer_section('west', 'v1', 'w2', ['b', 'r'], west)]


class TransferTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'supply.sqlite3'
        self.db = ledger.connect(self.path)
        self.addCleanup(self.db.close)
        ledger.initialize(self.db)
        self.s = Scenario(self.db, 'transfer')

    def open_line(self, a_alone=70, b_alone=70):
        group_open(self.s, a_alone=a_alone, b_alone=b_alone)

    def reset(self):
        self.db.close()
        self.path = self.path.with_name(self.path.stem + '-{:02d}.sqlite3'.format(len(self.s.steps) + 1))
        self.db = ledger.connect(self.path)
        self.addCleanup(self.db.close)
        ledger.initialize(self.db)
        self.s = Scenario(self.db, 'transfer' + self.path.stem[-2:])

    def book(self, seq=100000):
        return ledger.Book(self.db, seq)

    def transfer(self, **extra):
        return self.s.s('transfer', valid=20, retired=['x'], at=20, **extra)

    # -- cases ---------------------------------------------------------------
    def test_rejects_when_each_section_alone_looks_fine(self):
        self.open_line()
        self.transfer(expect='transfer_unsatisfiable',
                      sections=plan([combination(['a'], rated=70),
                                     combination(['a', 'r'], rated=100),
                                     combination(['r'], rated=100)],
                                    [combination(['b'], rated=70),
                                     combination(['r'], rated=100)]))
        self.assertEqual(self.s.steps[-1]['receipt']['status'], 'denied')
        book = self.book()
        self.assertEqual(book.get('supply_sections', 'east')['version'], 'v1')
        self.assertEqual(book.get('supply_sections', 'west')['version'], 'v1')
        for name, section in (('east-slot', 'east'), ('west-slot', 'west')):
            slot = book.get('current_slots', name)
            self.assertEqual(slot['status'], 'planned')
            self.assertEqual(slot['state']['version'], 'v1')
            self.assertEqual(slot['assessment']['reasons'], [])
            self.assertEqual(slot['section'], section)

    def test_transfer_moves_r_west_and_keeps_both_windows(self):
        self.open_line(a_alone=80)
        result = self.transfer(sections=plan([combination(['a'], rated=80),
                                              combination(['a', 'r'], rated=100),
                                              combination(['r'], rated=100)],
                                             [combination(['b'], rated=70),
                                              combination(['r'], rated=100)]))
        self.assertEqual(result['ownership'], {'a': 'east', 'b': 'west', 'r': 'west'})
        self.assertEqual(result['sections']['east']['version'], 'e2')
        self.assertEqual(result['sections']['west']['version'], 'w2')
        self.assertEqual(result['preserved']['east-slot']['combination']['rectifiers'], ['a'])
        self.assertEqual(result['preserved']['west-slot']['combination']['rectifiers'], ['r'])
        self.assertEqual(result['preserved']['east-slot']['status'], 'planned')
        book = self.book()
        self.assertEqual(book.get('current_slots', 'east-slot')['assessment']['reasons'], [])
        self.assertEqual(book.get('current_slots', 'west-slot')['assessment']['reasons'], [])

    def test_transfer_is_idempotent_and_old_commits_keep_old_ownership(self):
        self.open_line(a_alone=80)
        request = self.transfer(sections=plan(
            [combination(['a'], rated=80), combination(['a', 'r'], rated=100), combination(['r'], rated=100)],
            [combination(['b'], rated=70), combination(['r'], rated=100)]))
        latest = ledger.Book(self.db, 100000)
        self.assertEqual(latest.get('supply_sections', 'east')['version'], 'e2')
        commit = self.s.steps[-1]['receipt']['commit_seq']
        payload = dict(valid=20, retired=['x'], sections=plan(
            [combination(['a'], rated=80), combination(['a', 'r'], rated=100), combination(['r'], rated=100)],
            [combination(['b'], rated=70), combination(['r'], rated=100)]))
        duplicate = ledger.submit(self.db, 'supply', 'execute',
                                  dict(kind='transfer', request_id=self.s.steps[-1]['request_id'],
                                       evidence={k: self.s.steps[-1]['receipt']['evidence'][k]
                                                 for k in ('source', 'actual_id', 'time')},
                                       **payload))
        self.assertEqual(duplicate['status'], 'accepted')
        self.assertEqual(duplicate['result'], request)
        self.assertEqual(duplicate['commit_seq'], commit)
        book = self.book(commit - 1)
        self.assertEqual(book.get('supply_sections', 'east')['version'], 'v1')
        self.assertEqual(book.get('supply_sections', 'west')['version'], 'v1')
        self.assertEqual(book.get('current_slots', 'east-slot')['state']['version'], 'v1')
        self.assertEqual(book.get('current_slots', 'west-slot')['state']['version'], 'v1')
        self.assertEqual(ledger.audit(self.db)['reason'], 'audit_ok')

    def test_stale_version_rejects_whole_batch(self):
        self.open_line(a_alone=80)
        self.transfer(sections=plan([combination(['a']), combination(['a', 'r']),
                                     combination(['r'], rated=70)],
                                    [combination(['b'], rated=70), combination(['r'], rated=100)]))
        stale = self.s.s('transfer', valid=30, retired=[], at=30, expect='stale_supply_version',
                          sections=[transfer_section('east', 'v1', 'e3', ['a', 'r'],
                                                     [combination(['a', 'r'])]),
                                    transfer_section('west', 'w1', 'w3', ['b'],
                                                     [combination(['b'])])])
        self.assertEqual(stale['status'], 'denied')
        book = self.book()
        self.assertEqual(book.get('supply_sections', 'east')['version'], 'e2')
        self.assertEqual(book.get('supply_sections', 'west')['version'], 'w2')

    def test_state_outage_after_transfer_uses_new_owner(self):
        self.open_line(a_alone=80)
        result = self.transfer(sections=plan(
            [combination(['a'], rated=80), combination(['a', 'r'], rated=100), combination(['r'], rated=100)],
            [combination(['b'], rated=70), combination(['r'], rated=100)]))
        self.assertEqual(result['ownership']['r'], 'west')
        self.s.s('state', section='west', version='w2', available=['r'], isolated=False, at=25)
        recheck = self.s.s('recheck', slot='west-slot', section='west', interval=[30, 40],
                           version='w2', d=80, b=0, h=0, expect='ok')
        self.assertEqual(recheck['state']['parameters']['rectifiers'], ['r'])
        self.assertEqual(recheck['assessment']['reasons'], [])
        self.s.s('state', section='west', version='w1', available=['b'], isolated=False,
                 at=26, expect='stale_supply_version')
        self.assertEqual(ledger.audit(self.db)['reason'], 'audit_ok')

    def test_contact_plan_uses_new_basis_after_transfer(self):
        self.open_line(a_alone=80)
        receipt = self.transfer(sections=plan(
            [combination(['a'], rated=80, u0=710), combination(['a', 'r'], rated=100, u0=710),
             combination(['r'], rated=100, u0=710)],
            [combination(['b'], rated=70, u0=710), combination(['r'], rated=100, u0=710)]))
        self.assertEqual(receipt['preserved']['east-slot']['combination']['u0'], 710)
        self.assertEqual(receipt['preserved']['east-slot']['combination']['rectifiers'], ['a'])
        commit = self.s.steps[-1]['receipt']['commit_seq']
        geo_open(self.s)
        contact_open(self.s, offline=False, cell='wire', limits=[0, 1000])
        plan_row = self.s.c('plan', plan='after-transfer', journey='after-trip', bow='bow',
                            direction='forward',
                            pieces=[dict(cell='wire', cell_version='v1', start=0, end=500,
                                         interval=[30, 40], speed=10000, slot='east-slot')])
        proof = plan_row['proofs'][0]['context']['slot']
        self.assertEqual(proof['state']['version'], 'e2')
        self.assertEqual(proof['assessment']['voltage'], Fraction(710))
        old = self.book(commit - 1).get('current_slots', 'east-slot')
        self.assertEqual(old['state']['version'], 'v1')
        self.assertEqual(old['assessment']['voltage'], Fraction(700))

    def test_resilience_prefers_saving_the_declared_failure_window(self):
        payload = plan([combination(['a'], rated=80), combination(['a', 'r'], rated=100),
                        combination(['r'], rated=80)],
                       [combination(['b'], rated=80), combination(['r'], rated=80)])
        self.open_line(a_alone=80, b_alone=80)
        resilience = self.transfer(failure=dict(section='west', devices=['b']), sections=payload)
        self.assertEqual(resilience['ownership']['r'], 'west')
        # Right after the transfer both normal windows still hold under either owner.
        book = self.book()
        for name in ('east-slot', 'west-slot'):
            self.assertEqual(book.get('current_slots', name)['assessment']['reasons'], [])
        # The resilient owner keeps the west window alive through the b outage.
        self.s.s('state', section='west', version='w2', available=['r'], isolated=False, at=25)
        west = self.s.s('recheck', slot='west-slot', section='west', interval=[30, 40],
                        version='w2', d=80, b=0, h=0, expect='ok')
        self.assertEqual(west['assessment']['reasons'], [])
        self.assertEqual(west['state']['parameters']['rectifiers'], ['r'])

    def test_stable_owner_loses_west_window_at_outage(self):
        payload = plan([combination(['a'], rated=80), combination(['a', 'r'], rated=100),
                        combination(['r'], rated=80)],
                       [combination(['b'], rated=80), combination(['r'], rated=80)])
        self.open_line(a_alone=80, b_alone=80)
        self.s.s('transfer', valid=20, retired=['x'], at=20, preference='stability',
                 failure=dict(section='west', devices=['b']), sections=payload)
        self.s.s('state', section='west', version='w2', available=[], isolated=True, at=25)
        west = self.s.s('recheck', slot='west-slot', section='west', interval=[30, 40],
                        version='w2', d=80, b=0, h=0, expect='ok')
        self.assertEqual(west['state']['reason'], 'isolated')
        self.assertIn('isolated', west['assessment']['reasons'])
        self.assertIsNone(west['assessment']['voltage'])

    def test_query_separates_transfer_from_outage_and_resend_is_inert(self):
        self.open_line(a_alone=80)
        self.transfer(sections=plan([combination(['a'], rated=80), combination(['a', 'r'], rated=100),
                                     combination(['r'], rated=100)],
                                    [combination(['b'], rated=70), combination(['r'], rated=100)]))
        transfer_seq = self.s.steps[-1]['receipt']['commit_seq']
        state = self.s.s('state', section='west', version='w2', available=['r'],
                         isolated=False, at=25)
        state_seq = self.s.steps[-1]['receipt']['commit_seq']
        before = self.book(transfer_seq - 1)
        after_transfer = self.book(transfer_seq)
        after_outage = self.book(state_seq)
        self.assertEqual(before.get('supply_sections', 'west')['version'], 'v1')
        self.assertEqual(after_transfer.get('supply_sections', 'west')['version'], 'w2')
        self.assertEqual(after_transfer.get('current_slots', 'west-slot')['state']['version'], 'w2')
        self.assertEqual(after_outage.get('current_slots', 'west-slot')['state']['available'], ['r'])
        # Resending the original transfer under its original key returns the first receipt.
        original = self.s.steps[-2]['receipt']
        replay = ledger.submit(self.db, 'supply', 'execute',
                               dict(kind='transfer', request_id=self.s.steps[-2]['request_id'],
                                    evidence={k: original['evidence'][k] for k in ('source', 'actual_id', 'time')},
                                    valid=20, retired=['x'], sections=plan(
                                        [combination(['a'], rated=80), combination(['a', 'r'], rated=100),
                                         combination(['r'], rated=100)],
                                        [combination(['b'], rated=70), combination(['r'], rated=100)])))
        self.assertEqual(replay['result'], original['result'])
        self.assertEqual(self.book().get('supply_sections', 'west')['version'], 'w2')

    def test_settled_window_keeps_its_original_basis(self):
        self.open_line(a_alone=80)
        self.s.s('slot', slot='west-old', section='west', interval=[5, 15], version='v1',
                 d=80, b=0, h=0)
        settled = self.s.s('settle', slot='west-old', version='v1', d=80, b=0, outage=False,
                           at=15)
        self.assertEqual(settled['actual_state']['version'], 'v1')
        settle_seq = self.s.steps[-1]['receipt']['commit_seq']
        self.transfer(sections=plan([combination(['a'], rated=80), combination(['a', 'r'], rated=100),
                                     combination(['r'], rated=100)],
                                    [combination(['b'], rated=70), combination(['r'], rated=100)]))
        book = self.book()
        old = book.get('current_slots', 'west-old')
        self.assertEqual(old['status'], 'settled')
        self.assertEqual(old['actual_state']['version'], 'v1')
        self.assertEqual(old['actual_assessment']['voltage'], Fraction(700))
        historical = self.book(settle_seq)
        self.assertEqual(historical.get('current_slots', 'west-old')['actual_assessment']['voltage'],
                         Fraction(700))
        self.assertEqual(ledger.audit(self.db)['reason'], 'audit_ok')

    def test_future_window_kept_but_straddling_window_is_rechecked(self):
        self.open_line(a_alone=80)
        # A window crossing the switch second is re-checked by the transfer, not preserved.
        self.s.s('slot', slot='west-cross', section='west', interval=[15, 25], version='v1',
                 d=80, b=0, h=0)
        self.s.s('slot', slot='west-future', section='west', interval=[41, 50], version='v1',
                 d=80, b=0, h=0)
        self.transfer(sections=plan([combination(['a'], rated=80), combination(['a', 'r'], rated=100),
                                     combination(['r'], rated=100)],
                                    [combination(['b'], rated=70), combination(['r'], rated=100)]))
        book = self.book()
        future = book.get('current_slots', 'west-future')
        self.assertEqual(future['status'], 'planned')
        self.assertEqual(future['state']['version'], 'w2')
        self.assertEqual(future['state']['available'], ['r'])
        cross = book.get('current_slots', 'west-cross')
        self.assertEqual(cross['status'], 'pending')
        self.assertEqual(ledger.audit(self.db)['reason'], 'audit_ok')

    def test_cli_reopen_query_and_audit(self):
        self.open_line(a_alone=80)
        result = self.transfer(sections=plan(
            [combination(['a'], rated=80), combination(['a', 'r'], rated=100), combination(['r'], rated=100)],
            [combination(['b'], rated=70), combination(['r'], rated=100)]))
        seq = self.s.steps[-1]['receipt']['commit_seq']
        self.assertEqual(ledger.audit(self.db)['reason'], 'audit_ok')
        self.db.close()
        with closing(ledger.connect(self.path, readonly=True)) as db:
            pass
        self.db = ledger.connect(self.path)
        self.addCleanup(self.db.close)
        entities = self.query(['supply', 'query', '--at', str(seq)])['entities']
        self.assertEqual({row['id'] for row in entities['supply_sections']}, {'east', 'west'})
        self.assertEqual({row['version'] for row in entities['supply_sections']}, {'e2', 'w2'})
        self.assertEqual(entities['current_slots'][0]['state']['version'], 'e2')
        old = self.query(['supply', 'query', '--at', str(seq - 1)])['entities']
        self.assertEqual({row['version'] for row in old['supply_sections']}, {'v1'})
        self.assertEqual(old['current_slots'][0]['state']['version'], 'v1')
        self.assertEqual(ledger.audit(self.db)['reason'], 'audit_ok')

    # -- helper -------------------------------------------------------------
    def query(self, args):
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(['--db', str(self.path), *args]), 0)
        return json.loads(output.getvalue())


if __name__ == '__main__':
    unittest.main()
