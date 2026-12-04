"""定位表（逐秒回馈证据）端到端回归。

全部账目都从公开入口核对：
- ledger.submit 是 CLI `supply execute` / `contact execute` 的同一报送入口；
- cli.main 驱动 `supply query`、`contact query`、`audit` 与 --input 文件报送；
- ledger.audit 重放全部新旧实绩并比对实体行。
"""

import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from fractions import Fraction
from pathlib import Path

from tram_contact import cli, ledger, supply
from tram_contact.fixtures import Scenario, geo_open, mount

ROOT = Path(__file__).resolve().parents[1]

# 题目给定的日常电气判据：基准 750 V、电阻 1000 mΩ、电流上限 50 A、电压闭区间 [700,750]。
POWER = dict(u0=750, resistance=1000, rated=50, voltage=[700, 750])


def fnum(value):
    """把回执里经 JSON 打包的分数或进程内 Fraction 统一成 Fraction。"""
    if isinstance(value, Fraction):
        return value
    if isinstance(value, dict) and set(value) == {'n', 'd'}:
        return Fraction(value['n'], value['d'])
    return Fraction(value)


class LocationTestBase(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / 'location.sqlite3'
        self.db = ledger.connect(self.path)
        self.addCleanup(self.db.close)
        ledger.initialize(self.db)
        self.s = Scenario(self.db, 'loc')

    def cli_json(self, *args):
        output = io.StringIO()
        with redirect_stdout(output):
            code = cli.main(['--db', str(self.path), *args])
        return code, json.loads(output.getvalue())

    def supply_kit(self, section='loc-east', cell='loc-wire', anchor='loc-anchor',
                   batch='loc-charge', amount=1000, charge_at=0):
        self.s.s('section', section=section, version='v1', limits=[0, 1000], cells=[cell],
                 rectifiers=['r1'], boundaries=[],
                 combinations=[dict(rectifiers=['r1'], **POWER)],
                 source='training', opening_id='opening')
        self.s.s('charge', batch=batch, sections=[section], valid=[charge_at, 100000],
                 amount=amount, at=charge_at)
        geo_open(self.s, section=anchor)
        self.s.c('material', material='loc-carbon', version='v1', speed=[0, 20000],
                 source='training', opening_id='opening',
                 bands=[dict(speed=[0, 20000], per_m=2, per_arc=20, force=[0, 200])])
        self.s.c('material', material='loc-copper', version='v1', speed=[0, 20000],
                 source='training', opening_id='opening',
                 bands=[dict(speed=[0, 20000], per_m=1, per_arc=10, force=[0, 200])])
        self.s.c('wire', cell=cell, section=section, anchor=anchor, limits=[0, 1000],
                 cursor=0, version='v1', material='loc-copper', material_version='v1',
                 initial=10000, minimum=0, mg_per_um=50, source='training', opening_id='opening')

    def add_bow(self, bow, strip, mounted_at=290, material='loc-carbon', initial=5000, mg=100):
        self.s.c('bow', bow=bow, cursor=0, source='training', opening_id='opening')
        self.s.c('strip', strip=strip, version='v1', material=material, material_version='v1',
                 initial=initial, minimum=0, mg_per_um=mg, source='training', opening_id='opening')
        mount(self.s, 'install', strip, mounted_at, bow=bow)

    def slot(self, slot_id, window, d, b, h=15, batch='loc-charge'):
        return self.s.s('slot', slot=slot_id, section='loc-east', interval=list(window), version='v1',
                        d=d, b=b, h=h, batch=batch)

    def settle(self, slot_id, end, d, b, cut=None, outage=False):
        return self.s.s('settle', slot=slot_id, version='v1', at=cut or end, d=d, b=b,
                        outage=outage, **({'cut': cut} if cut is not None else {}))

    def locate(self, slot_id, seconds, readings, at=303, request_prefix='loc'):
        return self.s.s('locate', slot=slot_id, at=at, seconds=seconds, readings=readings)

    def plan_pass(self, plan_id, journey, bow, piece, at_check=True):
        return self.s.c('plan', plan=plan_id, journey=journey, bow=bow, direction='forward', pieces=[piece])

    def piece(self, cell, start, end, window, speed=10000, slot_id='c-slot'):
        return dict(cell=cell, cell_version='v1', start=start, end=end, interval=list(window),
                    speed=speed, slot=slot_id)

    def pass_payload(self, pass_id, bow, strip, seq_bow, seq_wire, detail, arcs, force=90,
                     kind='pass', request_id=None, plan=None, journey=None, evidence_time=None):
        payload = dict(kind=kind, request_id=request_id or ('req-' + pass_id), pass_id=pass_id,
                       bow=bow, strip=strip, strip_version='v1', bow_sequence=seq_bow,
                       wire_sequence=seq_wire, direction='forward' if detail['end'] > detail['start'] else 'reverse',
                       distance=abs(detail['end'] - detail['start']), arcs=arcs, force=force,
                       evidence=dict(source='training', actual_id='act-' + pass_id,
                                     time=evidence_time or detail['interval'][1]), **detail)
        if plan:
            payload['plan'] = plan
            payload['journey'] = journey
        return payload


class RejectionExampleTests(LocationTestBase):
    """题目第一段：D=50/B=65/H=15 两秒槽，两张积分都对但排法总账只有 15。"""

    def setUp(self):
        super().setUp()
        self.supply_kit()
        self.slot('a-slot', [100, 102], 50, 65, h=15)
        self.settle('a-slot', 102, 50, 65)

    def test_bad_pairings_rejected_and_ledger_untouched(self):
        payload = dict(kind='locate', request_id='loc-a-bad', slot='a-slot',
                       seconds=[{'second': 100, 'd': 20}, {'second': 101, 'd': 80}],
                       readings=[{'id': 'b-20', 'b': 20, 'positions': [100, 101]},
                                 {'id': 'b-110', 'b': 110, 'positions': [100, 101]}],
                       evidence=dict(source='supply-room', actual_id='loc-a-bad-act', time=103))
        receipt = ledger.submit(self.db, 'supply', 'execute', payload)
        self.assertEqual(receipt['status'], 'denied')
        self.assertEqual(receipt['reason'], 'location_redemption_mismatch')
        self.assertEqual(fnum(receipt['details']['required']), Fraction(30))
        self.assertEqual([fnum(x) for x in receipt['details']['totals']], [Fraction(15)])
        self.assertEqual(receipt['details']['arrangement_count'], 2)

        book = ledger.Book(self.db, 10000)
        self.assertEqual(book.rows('location_tables'), [])
        batch = book.get('charge_batches', 'loc-charge')
        self.assertEqual(batch['remaining'], Fraction(970))  # 1000 - 原核销 30
        redemption = book.get('slot_redemptions', 'a-slot')
        self.assertEqual(redemption['amount'], Fraction(30))
        slot = book.get('current_slots', 'a-slot')
        self.assertEqual(slot['status'], 'settled')
        self.assertEqual(slot['actual_assessment']['redeemed'], Fraction(30))

        # 原键重送取回同一张拒绝回执，不产生新表。
        again = ledger.submit(self.db, 'supply', 'execute', payload)
        self.assertEqual(again, receipt)
        self.assertEqual(len(book.rows('location_tables')), 0)

        # 公开查询入口：查不到生效定位表，但拒绝回执出现在 denials。
        code, query = self.cli_json('supply', 'query', '--slot', 'a-slot')
        self.assertEqual(code, 0)
        self.assertEqual(query['entities']['location_tables'], [])
        self.assertTrue(any(d['reason'] == 'location_redemption_mismatch' for d in query['denials']))

        # 审计重放拒绝与原有实绩，结果一致。
        self.assertEqual(ledger.audit(self.db)['reason'], 'audit_ok')

    def test_valid_table_accepted_and_one_table_per_slot(self):
        # 与拒收表同积分，但存在合计 30 的排法：(20,35)+(80,95) 逐秒各核销 15。
        payload = dict(kind='locate', request_id='loc-a-good', slot='a-slot',
                       seconds=[{'second': 100, 'd': 20}, {'second': 101, 'd': 80}],
                       readings=[{'id': 'b-35', 'b': 35, 'positions': [100]},
                                 {'id': 'b-95', 'b': 95, 'positions': [101]}],
                       evidence=dict(source='supply-room', actual_id='loc-a-good-act', time=104))
        receipt = ledger.submit(self.db, 'supply', 'execute', payload)
        self.assertEqual(receipt['status'], 'accepted', receipt)
        self.assertEqual(receipt['result']['verification']['feasible_count'], 1)
        book = ledger.Book(self.db, 10000)
        self.assertEqual(len(book.rows('location_tables')), 1)
        # 收表不重结槽、不再次扣额度。
        self.assertEqual(book.get('charge_batches', 'loc-charge')['remaining'], Fraction(970))
        self.assertEqual(len(book.rows('slot_redemptions')), 1)

        duplicate = ledger.submit(self.db, 'supply', 'execute', dict(payload, request_id='loc-a-dup',
                                                                      evidence=dict(source='supply-room',
                                                                                    actual_id='loc-a-dup-act',
                                                                                    time=105)))
        self.assertEqual(duplicate['status'], 'denied')
        self.assertEqual(duplicate['reason'], 'location_exists')
        self.assertEqual(len(book.rows('location_tables')), 1)
        self.assertEqual(ledger.audit(self.db)['reason'], 'audit_ok')


class JointJudgmentExampleTests(LocationTestBase):
    """题目第二段：D 20/80、B 20/80 均可换位、整槽 D=B=50、核销 0。

    逐秒界限会给第二秒留出 60 A/690 V 的可能（待定位）；联合总账排除该配对，
    确认第二秒经过电流、电压双合格。
    """

    def setUp(self):
        super().setUp()
        self.supply_kit()
        self.add_bow('bow1', 'strip1', mounted_at=190)
        self.slot('b-slot', [200, 202], 50, 50, h=15)
        self.settle('b-slot', 202, 50, 50)
        self.table = dict(seconds=[{'second': 200, 'd': 20}, {'second': 201, 'd': 80}],
                          readings=[{'id': 'fb20', 'b': 20, 'positions': [200, 201]},
                                    {'id': 'fb80', 'b': 80, 'positions': [200, 201]}])
        self.locate('b-slot', self.table['seconds'], self.table['readings'], at=203)
        self.detail = self.piece('loc-wire', 200, 300, [201, 202], slot_id='b-slot')
        self.plan_pass('b-plan', 'b-trip', 'bow1', self.detail)

    def test_joint_method_confirms_second_second_qualified(self):
        payload = self.pass_payload('b-pass', 'bow1', 'strip1', 1, 1, self.detail, arcs=0,
                                    request_id='b-pass-req', plan='b-plan', journey='b-trip')
        receipt = ledger.submit(self.db, 'contact', 'execute', payload)
        self.assertEqual(receipt['status'], 'accepted', receipt)
        piece = receipt['result']['piece']
        self.assertEqual(piece['reasons'], [])  # 联合判定双合格，普通 pass 可入账
        location = piece['context']['location']
        self.assertEqual(location['method'], 'joint_redemption')
        self.assertEqual(location['window'], [201, 202])
        self.assertEqual(location['seconds'], [201])
        self.assertEqual(location['feasible_count'], 1)
        verdicts = location['verdicts']
        self.assertEqual(verdicts['current_limit']['verdict'], 'qualified')
        self.assertEqual(verdicts['voltage_limit']['verdict'], 'qualified')
        # 支持结论的配对证据：唯一与核销总账相容的排法把 fb80 放在第二秒。
        witness = verdicts['voltage_limit']['witness']['seconds'][0]
        self.assertEqual(witness['second'], 201)
        self.assertEqual(witness['reading'], 'fb80')
        self.assertEqual(fnum(witness['current']), Fraction(0))
        self.assertEqual(fnum(witness['voltage']), Fraction(750))
        self.assertEqual(verdicts['current_limit']['witness']['seconds'][0]['reading'], 'fb80')
        # 保守逐秒界限确实跨过门槛：第二秒可能拿到 20 A → 60 A、690 V，故旧判法留待定位。
        conservative = location['conservative']
        self.assertEqual(conservative['verdicts'],
                         {'current_limit': 'pending', 'voltage_limit': 'pending'})
        bounds_201 = conservative['bounds']['201']
        self.assertEqual([fnum(x) for x in bounds_201['current']], [Fraction(0), Fraction(60)])
        self.assertEqual([fnum(x) for x in bounds_201['voltage']], [Fraction(690), Fraction(750)])
        # 被联合核对排除的配对：第二秒拿 fb20（60 A/690 V），第一秒被迫核销 15 A·s。
        excluded = location['excluded_pairings']
        self.assertEqual(len(excluded), 1)
        bad = excluded[0]
        self.assertEqual(bad['limits'], ['current_limit', 'voltage_limit'])
        self.assertEqual(fnum(bad['redemption_total']), Fraction(15))
        self.assertEqual(fnum(bad['required_redemption']), Fraction(0))
        bad_second = next(row for row in bad['seconds'] if row['second'] == 201)
        self.assertEqual(bad_second['reading'], 'fb20')
        self.assertEqual(fnum(bad_second['current']), Fraction(60))
        self.assertEqual(fnum(bad_second['voltage']), Fraction(690))

        # 公开查询入口给出所用定位表、受判窗口与配对/界限证据。
        code, query = self.cli_json('contact', 'query', '--id', 'b-pass')
        self.assertEqual(code, 0)
        passed = query['entities']['contact_passes'][0]
        self.assertEqual(passed['id'], 'b-pass')
        qloc = passed['context']['location']
        self.assertEqual(qloc['table']['slot'], 'b-slot')
        self.assertEqual([r['id'] for r in qloc['table']['readings']], ['fb20', 'fb80'])
        self.assertEqual(qloc['verdicts']['voltage_limit']['verdict'], 'qualified')
        self.assertEqual(qloc['conservative']['verdicts'],
                         {'current_limit': 'pending', 'voltage_limit': 'pending'})
        self.assertEqual(qloc['conservative']['bounds']['201']['current'],
                         [{'n': 0, 'd': 1}, {'n': 60, 'd': 1}])
        self.assertEqual(qloc['conservative']['bounds']['201']['voltage'],
                         [{'n': 690, 'd': 1}, {'n': 750, 'd': 1}])

        code, supply_query = self.cli_json('supply', 'query', '--slot', 'b-slot')
        self.assertEqual(code, 0)
        tables = supply_query['entities']['location_tables']
        self.assertEqual(len(tables), 1)
        self.assertEqual([r['id'] for r in tables[0]['readings']], ['fb20', 'fb80'])
        windows = supply_query['entities']['location_pass_windows']
        self.assertEqual([w['pass_id'] for w in windows], ['b-pass'])
        self.assertEqual(windows[0]['judgment']['verdicts']['current_limit']['verdict'], 'qualified')
        self.assertEqual(windows[0]['judgment']['verdicts']['voltage_limit']['verdict'], 'qualified')
        view = supply_query['entities']['location_views'][0]
        self.assertEqual(view['feasible_count'], 1)
        self.assertEqual(view['feasible_pairings'][0]['assignment'], ['fb20', 'fb80'])
        self.assertEqual(ledger.audit(self.db)['reason'], 'audit_ok')


class PendingJudgmentTests(LocationTestBase):
    """联合排法仍分裂时留待定位，普通经过照常入账且不产生硬越限原因。"""

    def test_pending_window_is_recorded_without_violation_reasons(self):
        self.supply_kit()
        self.add_bow('bow1', 'strip1', mounted_at=190)
        # 整槽均值 D=50、B=57.5；两种换位的逐秒核销合计都是 15，恰等于原槽核销。
        self.slot('p-slot', [300, 302], 50, '57.5', h=15)
        settled = self.settle('p-slot', 302, 50, '57.5')
        self.assertEqual(settled['actual_assessment']['redeemed'], Fraction(15))
        self.locate('p-slot',
                    [{'second': 300, 'd': 20}, {'second': 301, 'd': 80}],
                    [{'id': 'lo20', 'b': 20, 'positions': [300, 301]},
                     {'id': 'hi95', 'b': 95, 'positions': [300, 301]}], at=303)
        detail = self.piece('loc-wire', 0, 100, [301, 302], slot_id='p-slot')
        self.plan_pass('p-plan', 'p-trip', 'bow1', detail)
        payload = self.pass_payload('p-pass', 'bow1', 'strip1', 1, 1, detail, arcs=1,
                                    request_id='p-pass-req', plan='p-plan', journey='p-trip')
        receipt = ledger.submit(self.db, 'contact', 'execute', payload)
        self.assertEqual(receipt['status'], 'accepted', receipt)
        piece = receipt['result']['piece']
        self.assertEqual(piece['reasons'], [])
        loc = piece['context']['location']
        self.assertEqual(loc['feasible_count'], 2)
        self.assertEqual(loc['verdicts']['current_limit']['verdict'], 'pending')
        self.assertEqual(loc['verdicts']['voltage_limit']['verdict'], 'pending')
        self.assertEqual(loc['conservative']['verdicts'],
                         {'current_limit': 'pending', 'voltage_limit': 'pending'})
        # 磨耗仍按实际值登记。
        book = ledger.Book(self.db, 10000)
        entry = book.get('strip_entries', str(piece['evidence']['fact_id']))
        self.assertEqual(entry['loss'], Fraction(220))
        self.assertEqual(ledger.audit(self.db)['reason'], 'audit_ok')


class EndToEndSecondBowTests(LocationTestBase):
    """题目第三段：先报第一秒合格经过，再收逐秒定位表，第二把弓报第二秒双越限。"""

    def setUp(self):
        super().setUp()
        self.supply_kit()
        self.add_bow('bow-a', 'strip-a', mounted_at=290)
        self.add_bow('bow-b', 'strip-b', mounted_at=290)
        self.slot('c-slot', [300, 302], 60, 10, h=15)
        self.settled = self.settle('c-slot', 302, 60, 10)
        # 整槽回执恰好 50 A / 700 V（电压闭区间下界，刚好合格），核销为零。
        assessment = self.settled['actual_assessment']
        self.assertEqual(assessment['current'], Fraction(50))
        self.assertEqual(assessment['voltage'], Fraction(700))
        self.assertEqual(assessment['reasons'], [])
        self.assertEqual(assessment['redeemed'], Fraction(0))
        self.detail_a = self.piece('loc-wire', 0, 100, [300, 301], slot_id='c-slot')
        self.detail_b = self.piece('loc-wire', 100, 400, [301, 302], slot_id='c-slot')
        self.plan_pass('c-plan-a', 'c-trip-a', 'bow-a', self.detail_a)
        self.pass_a_payload = self.pass_payload(
            'c-pass-a', 'bow-a', 'strip-a', 1, 1, self.detail_a, arcs=1,
            request_id='c-pass-a-req', plan='c-plan-a', journey='c-trip-a')

    def test_full_narrative_replay_reopen_and_audit(self):
        # 1) 收表前先报只走第一秒的合格经过：沿用整槽结论。
        receipt_a = ledger.submit(self.db, 'contact', 'execute', self.pass_a_payload)
        self.assertEqual(receipt_a['status'], 'accepted', receipt_a)
        piece_a = receipt_a['result']['piece']
        self.assertEqual(piece_a['reasons'], [])
        self.assertNotIn('location', piece_a['context'])
        self.assertEqual(piece_a['context']['slot']['actual_assessment']['reasons'], [])
        fact_a = piece_a['evidence']['fact_id']
        book = ledger.Book(self.db, 10000)
        self.assertEqual(book.get('strip_entries', str(fact_a))['loss'], Fraction(220))
        self.assertEqual(book.get('wire_entries', str(fact_a))['loss'], Fraction(110))

        # 2) 收一张已能逐秒定位的表：D 20/100，B 依次 20/0（候选集合均为单秒）。
        located = self.locate(
            'c-slot',
            [{'second': 300, 'd': 20}, {'second': 301, 'd': 100}],
            [{'id': 'b-first', 'b': 20, 'positions': [300]},
             {'id': 'b-second', 'b': 0, 'positions': [301]}], at=303)
        self.assertEqual(located['verification']['feasible_count'], 1)

        # 3) 收表后的预核仍使用原来的整槽供电资格：第二秒窗口在定位证据下双越限，
        #    但整槽回执刚好合格，plan 预核必须通过，且 proof 上下文不带定位判定。
        plan_b = self.plan_pass('c-plan-b', 'c-trip-b', 'bow-b', self.detail_b)
        proof_b = plan_b['proofs'][-1]['context']
        self.assertEqual(proof_b['reasons'], [])
        self.assertNotIn('location', proof_b)

        # 4) 另一把弓只走第二秒，资格与序号办齐；双越限以 abnormal 实绩报送。
        pass_b_payload = self.pass_payload(
            'c-pass-b', 'bow-b', 'strip-b', 1, 2, self.detail_b, arcs=2, kind='abnormal',
            request_id='c-pass-b-req', plan='c-plan-b', journey='c-trip-b')
        receipt_b = ledger.submit(self.db, 'contact', 'execute', pass_b_payload)
        self.assertEqual(receipt_b['status'], 'accepted', receipt_b)
        piece_b = receipt_b['result']['piece']
        self.assertEqual(piece_b['reasons'], ['current_limit', 'voltage_limit'])
        location = piece_b['context']['location']
        self.assertEqual(location['verdicts']['current_limit']['verdict'], 'violation')
        self.assertEqual(location['verdicts']['voltage_limit']['verdict'], 'violation')
        # 完全定位时两种判法一致：逐秒界限同样给出双越限。
        self.assertEqual(location['conservative']['verdicts'],
                         {'current_limit': 'violation', 'voltage_limit': 'violation'})
        second = location['verdicts']['current_limit']['witness']['seconds'][0]
        self.assertEqual(second['second'], 301)
        self.assertEqual(fnum(second['d']), Fraction(100))
        self.assertEqual(second['reading'], 'b-second')
        self.assertEqual(fnum(second['b']), Fraction(0))
        self.assertEqual(fnum(second['current']), Fraction(100))
        self.assertEqual(fnum(second['voltage']), Fraction(650))
        self.assertEqual(receipt_b['outcome'], 'exception')
        self.assertEqual(receipt_b['reasons'], ['current_limit', 'voltage_limit'])

        # 磨耗按实际值登记：第二把弓的滑板 300 m*2 + 2 弧*20 = 640 mg；
        # 共用导线第二笔 300 m*1 + 2 弧*10 = 320 mg，导线累计 110+320=430 mg。
        fact_b = piece_b['evidence']['fact_id']
        self.assertEqual(book.get('strip_entries', str(fact_b))['loss'], Fraction(640))
        self.assertEqual(book.get('wire_entries', str(fact_b))['loss'], Fraction(320))
        self.assertEqual(book.get('strips', 'strip-b')['loss'], Fraction(640))
        self.assertEqual(book.get('strips', 'strip-a')['loss'], Fraction(220))
        self.assertEqual(book.get('wire_wear_cells', 'loc-wire')['loss'], Fraction(430))
        self.assertEqual(book.get('pantographs', 'bow-a')['cursor'], 1)
        self.assertEqual(book.get('pantographs', 'bow-b')['cursor'], 1)
        self.assertEqual(book.get('wire_wear_cells', 'loc-wire')['cursor'], 2)

        # 5) 重送第一笔（同 request_id 同文）取回原回执。
        resent = ledger.submit(self.db, 'contact', 'execute', self.pass_a_payload)
        self.assertEqual(resent, receipt_a)

        # 6) 关库重开：原合格结论与双账分录仍可从公开查询查到。
        self.db.close()
        reopened = ledger.connect(self.path)
        ledger.initialize(reopened)
        try:
            code, query = self.cli_json('contact', 'query', '--bow', 'bow-a')
            self.assertEqual(code, 0)
            passes = {p['id']: p for p in query['entities']['contact_passes']}
            self.assertIn('c-pass-a', passes)
            self.assertEqual(passes['c-pass-a']['reasons'], [])
            self.assertNotIn('location', passes['c-pass-a']['context'])
            entries = query['entities']['strip_entries']
            wire_entries = query['entities']['wire_entries']
            # 第一笔经过的滑板与导线双账分录在关库重开后仍查得到，且为实际值。
            self.assertTrue(any(e['asset'] == 'strip-a' and e['loss'] == {'n': 220, 'd': 1}
                                for e in entries))
            self.assertTrue(any(e['asset'] == 'loc-wire' and e['loss'] == {'n': 110, 'd': 1}
                                for e in wire_entries))
            self.assertTrue(all(e['asset'] != 'strip-b' for e in entries))

            # 重开连接上直接核对第二把弓的双账分录与累计磨耗。
            rebook = ledger.Book(reopened, 10000)
            wire_losses = sorted(e['loss'] for e in rebook.rows('wire_entries'))
            self.assertEqual(wire_losses, [Fraction(110), Fraction(320)])
            strip_losses = {e['asset']: e['loss'] for e in rebook.rows('strip_entries')}
            self.assertEqual(strip_losses['strip-a'], Fraction(220))
            self.assertEqual(strip_losses['strip-b'], Fraction(640))
            self.assertEqual(rebook.get('wire_wear_cells', 'loc-wire')['loss'], Fraction(430))

            code, query_b = self.cli_json('contact', 'query', '--id', 'c-pass-b')
            self.assertEqual(code, 0)
            passed_b = query_b['entities']['contact_passes'][0]
            self.assertEqual(passed_b['reasons'], ['current_limit', 'voltage_limit'])
            self.assertEqual(passed_b['context']['location']['verdicts']['voltage_limit']['verdict'],
                             'violation')

            code, sq = self.cli_json('supply', 'query', '--slot', 'c-slot')
            self.assertEqual(code, 0)
            self.assertEqual(len(sq['entities']['location_tables']), 1)
            self.assertEqual([w['pass_id'] for w in sq['entities']['location_pass_windows']],
                             ['c-pass-b'])

            code, audit_result = self.cli_json('audit')
            self.assertEqual(code, 0, audit_result)
            self.assertEqual(audit_result['reason'], 'audit_ok', audit_result)
        finally:
            reopened.close()

        # 重开后的连接上再跑一次审计入口（新旧实绩混合重放）。
        audit_db = ledger.connect(self.path)
        try:
            self.assertEqual(ledger.audit(audit_db)['reason'], 'audit_ok')
        finally:
            audit_db.close()


class EligibilityTests(LocationTestBase):
    def test_unsettled_outage_tail_and_oversize_rejected(self):
        self.supply_kit()
        # 未结槽。
        self.slot('open-slot', [400, 402], 10, 10, h=0)
        r = ledger.submit(self.db, 'supply', 'execute', dict(
            kind='locate', request_id='loc-open', slot='open-slot',
            seconds=[{'second': 400, 'd': 10}, {'second': 401, 'd': 10}],
            readings=[{'id': 'x1', 'b': 10, 'positions': [400]},
                      {'id': 'x2', 'b': 10, 'positions': [401]}],
            evidence=dict(source='t', actual_id='loc-open-act', time=403)))
        self.assertEqual(r['reason'], 'location_slot_not_settled')

        # 断供槽：状态置为 isolated 后结算。
        self.slot('out-slot', [500, 502], 10, 10, h=0)
        self.s.s('state', section='loc-east', version='v1', available=[], isolated=True, at=500)
        self.settle('out-slot', 502, 10, 10, outage=True)
        r = ledger.submit(self.db, 'supply', 'execute', dict(
            kind='locate', request_id='loc-out', slot='out-slot',
            seconds=[{'second': 500, 'd': 10}, {'second': 501, 'd': 10}],
            readings=[{'id': 'y1', 'b': 10, 'positions': [500]},
                      {'id': 'y2', 'b': 10, 'positions': [501]}],
            evidence=dict(source='t', actual_id='loc-out-act', time=503)))
        self.assertEqual(r['reason'], 'location_slot_without_parameters')

        # 恢复正常供电状态，后续槽才有整流器参数。
        self.s.s('state', section='loc-east', version='v1', available=['r1'], isolated=False, at=510)

        # 提前切点结算留下未走完尾段 [542,544)，秒位落到尾段必须拒收。
        self.slot('tail-slot', [540, 544], 10, 10, h=0)
        self.settle('tail-slot', 542, 10, 10, cut=542)
        r = ledger.submit(self.db, 'supply', 'execute', dict(
            kind='locate', request_id='loc-tail', slot='tail-slot',
            seconds=[{'second': 540, 'd': 10}, {'second': 542, 'd': 10}],
            readings=[{'id': 'z1', 'b': 10, 'positions': [540]},
                      {'id': 'z2', 'b': 10, 'positions': [542]}],
            evidence=dict(source='t', actual_id='loc-tail-act', time=543)))
        self.assertEqual(r['reason'], 'location_tail_not_settled')

        # 超过八秒的实结窗口。
        self.slot('long-slot', [600, 609], 1, 1, h=0)
        self.settle('long-slot', 609, 1, 1)
        seconds = [{'second': 600 + i, 'd': 1} for i in range(9)]
        readings = [{'id': f'q{i}', 'b': 1, 'positions': [600 + i]} for i in range(9)]
        r = ledger.submit(self.db, 'supply', 'execute', dict(
            kind='locate', request_id='loc-long', slot='long-slot', seconds=seconds, readings=readings,
            evidence=dict(source='t', actual_id='loc-long-act', time=610)))
        self.assertEqual(r['reason'], 'location_window_unsupported')
        book = ledger.Book(self.db, 10000)
        self.assertEqual(book.rows('location_tables'), [])
        self.assertEqual(ledger.audit(self.db)['reason'], 'audit_ok')

    def test_relative_second_indices_and_alias_kind(self):
        # 0 基相对秒位与绝对秒位等价；kind=location 别名同样受理。
        self.supply_kit()
        self.slot('r-slot', [700, 702], 50, 50, h=15)
        self.settle('r-slot', 702, 50, 50)
        receipt = ledger.submit(self.db, 'supply', 'execute', dict(
            kind='location', request_id='loc-rel', slot_id='r-slot',
            seconds=[{'position': 0, 'd': 20}, {'position': 1, 'd': 80}],
            feedback=[{'name': 'fb20', 'value': 20, 'possible': [0, 1]},
                      {'name': 'fb80', 'value': 80, 'possible': [0, 1]}],
            evidence=dict(source='t', actual_id='loc-rel-act', time=703)))
        self.assertEqual(receipt['status'], 'accepted', receipt)
        book = ledger.Book(self.db, 10000)
        table = book.get('location_tables', 'r-slot')
        self.assertEqual(table['seconds'], [700, 701])
        self.assertEqual([r['positions'] for r in table['readings']], [[700, 701], [700, 701]])
        self.assertEqual(ledger.audit(self.db)['reason'], 'audit_ok')

    def test_compact_rows_and_top_level_db_aliases(self):
        # 紧凑写法：seconds 直接给按序 D 值；顶层 d/b 列表与 kind=position 同样受理。
        self.supply_kit(section='loc-east', cell='loc-wire')
        self.slot('z-slot', [800, 802], 50, 50, h=15)
        self.settle('z-slot', 802, 50, 50)
        receipt = ledger.submit(self.db, 'supply', 'execute', dict(
            kind='position', request_id='loc-compact', slot='z-slot',
            d=[20, 80],
            b=[{'id': 'fb20', 'b': 20, 'possible': [0, 1]},
               {'id': 'fb80', 'b': 80, 'possible': [0, 1]}],
            evidence=dict(source='t', actual_id='loc-compact-act', time=803)))
        self.assertEqual(receipt['status'], 'accepted', receipt)
        book = ledger.Book(self.db, 10000)
        table = book.get('location_tables', 'z-slot')
        self.assertEqual([row['second'] for row in table['d_seconds']], [800, 801])
        self.assertEqual([fnum(row['d']) for row in table['d_seconds']], [Fraction(20), Fraction(80)])
        self.assertEqual([r['id'] for r in table['readings']], ['fb20', 'fb80'])
        self.assertEqual(ledger.audit(self.db)['reason'], 'audit_ok')

    def test_malformed_table_is_structural_invalid(self):
        self.supply_kit()
        self.slot('bad-slot', [900, 902], 50, 50, h=15)
        self.settle('bad-slot', 902, 50, 50)
        # 混合带位/裸值行属于结构错误（退出码 2 路径，submit 抛出 Invalid）。
        from tram_contact.values import Invalid
        with self.assertRaises(Invalid):
            ledger.submit(self.db, 'supply', 'execute', dict(
                kind='locate', request_id='loc-malformed', slot='bad-slot',
                seconds=[{'second': 900, 'd': 20}, 80],
                readings=[{'id': 'r1', 'b': 20, 'positions': [900, 901]},
                          {'id': 'r2', 'b': 80, 'positions': [900, 901]}],
                evidence=dict(source='t', actual_id='loc-malformed-act', time=903)))


class CliFileEntryTests(unittest.TestCase):
    """通过 --input 文件走完整 CLI 报送/查询/审计，并用子进程验证模块入口。"""

    def test_file_flow_and_subprocess_query(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        work_dir = Path(work.name)
        db_path = work_dir / 'cli.sqlite3'
        files = work_dir / 'in'
        files.mkdir()

        def write(name, payload):
            path = files / name
            path.write_text(json.dumps(payload), encoding='utf-8')
            return path

        def run_cli(*args):
            output = io.StringIO()
            with redirect_stdout(output):
                code = cli.main(['--db', str(db_path), *args])
            return code, json.loads(output.getvalue())

        self.assertEqual(run_cli('init')[0], 0)
        write('section.json', dict(request_id='f-section', kind='section', section='f-east',
                                  version='v1', source='training', opening_id='opening',
                                  limits=[0, 1000], rectifiers=['r1'], cells=['f-wire'], boundaries=[],
                                  combinations=[dict(rectifiers=['r1'], **POWER)]))
        write('charge.json', dict(request_id='f-charge', kind='charge', batch='f-charge',
                                  sections=['f-east'], valid=[0, 100000], amount=1000,
                                  evidence=dict(source='t', actual_id='f-charge-act', time=0)))
        write('slot.json', dict(request_id='f-slot', kind='slot', slot='f-slot', section='f-east',
                                interval=[10, 12], version='v1', d=50, b=65, h=15, batch='f-charge'))
        write('settle.json', dict(request_id='f-settle', kind='settle', slot='f-slot', version='v1',
                                  d=50, b=65, outage=False,
                                  evidence=dict(source='t', actual_id='f-settle-act', time=12)))
        write('locate-bad.json', dict(request_id='f-locate-bad', kind='locate', slot='f-slot',
                                      seconds=[{'second': 10, 'd': 20}, {'second': 11, 'd': 80}],
                                      readings=[{'id': 'b20', 'b': 20, 'positions': [10, 11]},
                                                {'id': 'b110', 'b': 110, 'positions': [10, 11]}],
                                      evidence=dict(source='t', actual_id='f-locate-bad-act', time=13)))
        for name in ('section.json', 'charge.json', 'slot.json', 'settle.json'):
            code, result = run_cli('supply', 'register' if name in ('section.json', 'slot.json') else 'execute',
                                   '--input', str(files / name))
            self.assertEqual(code, 0, result)
        code, denied = run_cli('supply', 'execute', '--input', str(files / 'locate-bad.json'))
        self.assertEqual(code, 3)
        self.assertEqual(denied['reason'], 'location_redemption_mismatch')

        code, query = run_cli('supply', 'query', '--slot', 'f-slot')
        self.assertEqual(code, 0)
        self.assertEqual(query['entities']['location_tables'], [])
        self.assertEqual([d['reason'] for d in query['denials'] if d['request_id'] == 'f-locate-bad'],
                         ['location_redemption_mismatch'])
        code, audit = run_cli('audit')
        self.assertEqual(code, 0, audit)
        self.assertEqual(audit['reason'], 'audit_ok')

        # 真实子进程验证 `python -m tram_contact` 公开入口与只读查询。
        proc = subprocess.run([sys.executable, '-B', '-m', 'tram_contact', '--db', str(db_path),
                               'supply', 'query', '--slot', 'f-slot'],
                              cwd=ROOT, capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        body = json.loads(proc.stdout)
        self.assertEqual(body['status'], 'accepted')
        self.assertEqual(body['entities']['current_slots'][0]['id'], 'f-slot')


if __name__ == '__main__':
    unittest.main()
