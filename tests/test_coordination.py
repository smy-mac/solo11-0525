import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path

from tram_contact import cli, ledger

OPEN = dict(source='training', opening_id='opening')


def submit(db, area, phase, kind, request_id, **fields):
    return ledger.submit(db, area, phase, dict(fields, kind=kind, request_id=request_id))


def register_section(db, key, lo, hi, boundaries):
    submit(db, 'supply', 'register', 'section', 'reg-' + key, section=key, version='v1',
           limits=[lo, hi], cells=['cell-' + key], rectifiers=[key + '1', key + '2'],
           boundaries=boundaries,
           combinations=[dict(rectifiers=[key + '1', key + '2'], u0=720, resistance=40,
                              rated=110, voltage=[700, 730])], **OPEN)


def change_state(db, key, at, available, isolated):
    return submit(db, 'supply', 'execute', 'state', f'state-{key}-{at}', section=key, version='v1',
                  available=available, isolated=isolated,
                  evidence=dict(source='scada', actual_id=f'state-{key}-{at}', time=at))


def permit(db, rid, bow, main, other, point, window, policy=None, at=None):
    fields = dict(permit=rid, bow=bow, cell='cell-' + main, main=main, other=other,
                  point=point, interval=window)
    if policy is not None:
        fields['policy'] = policy
    if at is not None:
        fields['at'] = at
    return submit(db, 'coordination', 'register', 'bridge_permit', rid, **fields)


def withdraw(db, rid, at, request_id=None):
    return submit(db, 'coordination', 'register', 'bridge_withdrawal',
                  request_id or 'wd-' + rid, permit=rid, at=at)


def actual(db, rid, bow, main, other, point, window, at):
    return submit(db, 'coordination', 'execute', 'bridge_actual', rid, actual=rid, bow=bow,
                  cell='cell-' + main, main=main, other=other, point=point, interval=window,
                  evidence=dict(source='crew', actual_id=rid, time=at))


def build_abc(db):
    """A 有电、B 无供电未隔离（可传导）、C 已隔离；A-B、B-C 段界均登记可跨接。"""
    submit(db, 'contact', 'register', 'material', 'mat', material='copper', version='v1',
           speed=[0, 20000], bands=[dict(speed=[0, 20000], per_m=1, per_arc=10, force=[60, 100])], **OPEN)
    for key, lo, hi in (('A', 0, 100), ('B', 100, 200), ('C', 200, 300)):
        submit(db, 'contact', 'register', 'wire', 'wire-' + key, cell='cell-' + key, section=key,
               anchor='anchor', limits=[lo, hi], cursor=0, version='v1', material='copper',
               material_version='v1', initial=5000, minimum=4500, mg_per_um=50, **OPEN)
        submit(db, 'contact', 'register', 'bow', 'bow-' + key, bow='bow-' + key, cursor=0, **OPEN)
    register_section(db, 'A', 0, 100, [dict(other='B', point=100, bridge=True)])
    register_section(db, 'B', 100, 200, [dict(other='A', point=100, bridge=True),
                                          dict(other='C', point=200, bridge=True)])
    register_section(db, 'C', 200, 300, [dict(other='B', point=200, bridge=True)])
    change_state(db, 'B', 0, [], False)       # no_supply，未隔离，仍可传导
    change_state(db, 'C', 0, [], True)        # isolated，保护对象


class CoordinationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'bridge.sqlite3'
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(self.db.close)
        ledger.initialize(self.db)
        build_abc(self.db)

    def book(self, seq=1000):
        return ledger.Book(self.db, seq)

    def test_permits_separately_allowed_but_overlap_blocked(self):
        # 空账分别申请：两单都可获准。
        first = permit(self.db, 'jia', 'bow-A', 'A', 'B', 100, [20, 30])
        self.assertEqual(first['status'], 'accepted')
        with closing(ledger.connect(self.path.with_name('other.sqlite3'))) as other_db:
            ledger.initialize(other_db)
            build_abc(other_db)
            alone = permit(other_db, 'yi', 'bow-B', 'B', 'C', 200, [25, 35])
            self.assertEqual(alone['status'], 'accepted')
        # 先发甲单，第 19 秒再申请乙单：默认 delivered 原则只留一张有效，回执给出冲突时段和搭接链。
        denied = permit(self.db, 'yi', 'bow-B', 'B', 'C', 200, [25, 35], at=19)
        self.assertEqual(denied['status'], 'denied')
        self.assertEqual(denied['reason'], 'bridge_conflict')
        detail = denied['details']
        self.assertEqual(detail['conflict_interval'], [25, 30])
        self.assertEqual((detail['source'], detail['isolated']), ('A', 'C'))
        self.assertEqual([step['permit'] for step in detail['chain']], ['jia', 'yi'])
        statuses = {p['permit']: p['status'] for p in self.book().rows('bridge_permits')}
        self.assertEqual(statuses, {'jia': 'granted'})

    def test_non_overlapping_windows_both_valid(self):
        permit(self.db, 'jia', 'bow-A', 'A', 'B', 100, [20, 30])
        second = permit(self.db, 'yi', 'bow-B', 'B', 'C', 200, [30, 35])
        self.assertEqual(second['status'], 'accepted')
        self.assertEqual(len(self.book().rows('bridge_permits')), 2)

    def test_yield_policy_withdraws_unentered_permit(self):
        permit(self.db, 'jia', 'bow-A', 'A', 'B', 100, [20, 30])
        granted = permit(self.db, 'yi', 'bow-B', 'B', 'C', 200, [25, 35], policy='yield', at=19)
        self.assertEqual(granted['status'], 'accepted')
        self.assertEqual([p['permit'] for p in granted['result']['withdrawn']], ['jia'])
        rows = {p['permit']: p for p in self.book().rows('bridge_permits')}
        self.assertEqual(rows['jia']['status'], 'withdrawn')
        self.assertEqual(rows['jia']['superseded_by'], 'yi')
        self.assertEqual(rows['yi']['status'], 'granted')
        # 甲班持原回执（同号同文）回来办理：被告知许可已收回，而不是重新发单。
        back = permit(self.db, 'jia', 'bow-A', 'A', 'B', 100, [20, 30])
        self.assertEqual(back['status'], 'denied')
        self.assertEqual(back['reason'], 'bridge_permit_revoked')
        self.assertEqual(back['details']['superseded_by'], 'yi')
        # 换新申请号送同内容也不能重新发出。
        again = permit(self.db, 'jia2', 'bow-A', 'A', 'B', 100, [20, 30])
        self.assertEqual(again['reason'], 'bridge_permit_revoked')

    def test_entered_window_cannot_be_retroactively_withdrawn(self):
        permit(self.db, 'jia', 'bow-A', 'A', 'B', 100, [20, 30])
        # 第 20 秒甲单已进入自身窗口，yield 也不能追溯收回。
        denied = permit(self.db, 'yi', 'bow-B', 'B', 'C', 200, [25, 35], policy='yield', at=20)
        self.assertEqual(denied['reason'], 'bridge_permit_window_entered')
        self.assertEqual(denied['details']['permit'], 'jia')
        self.assertEqual({p['permit']: p['status'] for p in self.book().rows('bridge_permits')},
                         {'jia': 'granted'})
        # 窗口前的手动收回可以办理。
        manual = withdraw(self.db, 'jia', 19)
        self.assertEqual(manual['result']['status'], 'withdrawn')
        late = withdraw(self.db, 'jia', 19, request_id='wd-again')
        self.assertEqual(late['reason'], 'bridge_permit_not_active')

    def test_unknown_combination_is_not_a_power_off_basis(self):
        # A 只投一台整流器，但期初只登记了双机组合 -> unknown_combination，不能据此发许可。
        change_state(self.db, 'A', 5, ['A1'], False)
        denied = permit(self.db, 'risky', 'bow-A', 'A', 'B', 100, [10, 20])
        self.assertEqual(denied['reason'], 'bridge_supply_unknown')
        self.assertEqual(denied['details']['sections'], ['A'])
        # 恢复为已登记组合后可正常办理（换新申请号，窗口内状态已恢复）。
        change_state(self.db, 'A', 6, ['A1', 'A2'], False)
        self.assertEqual(permit(self.db, 'risky2', 'bow-A', 'A', 'B', 100, [10, 20])['status'],
                         'accepted')

    def test_actuals_late_reporting_and_finding_recompute(self):
        # 供电状态先行：A 在 24 秒失电、28 秒复电；B、C 保持原状。
        change_state(self.db, 'A', 24, [], False)
        change_state(self.db, 'A', 28, ['A1', 'A2'], False)
        # 先收到乙弓实报 [25,35)：可查实绩，但没有已证实的电源到隔离段通路。
        yi = actual(self.db, 'a-yi', 'bow-B', 'B', 'C', 200, [25, 35], 35)
        self.assertEqual(yi['status'], 'accepted')
        self.assertEqual(yi['result']['findings'], [])
        yi_seq = yi['commit_seq']
        self.assertEqual(self.book(yi_seq).rows('bridge_actuals')[0]['actual'], 'a-yi')
        self.assertEqual(self.book(yi_seq).rows('bridge_findings'), [])
        # 后补甲弓实报 [20,30)（后一份先结束），重算受影响的既有实绩。
        jia = actual(self.db, 'a-jia', 'bow-A', 'A', 'B', 100, [20, 30], 30)
        findings = [f for f in self.book().rows('bridge_findings') if not f.get('obsolete')]
        self.assertEqual(len(findings), 1)
        finding = findings[0]
        self.assertEqual(finding['intervals'], [[28, 30]])
        self.assertEqual((finding['source'], finding['isolated']), ('A', 'C'))
        self.assertEqual(finding['actuals'], ['a-jia', 'a-yi'])
        # 从乙报刚入账的提交点回查，仍只看到当时的证据（无串接）。
        self.assertEqual(self.book(yi_seq).rows('bridge_findings'), [])
        # 原键重送甲报：物理事实幂等，不新增串接记录。
        resent = actual(self.db, 'a-jia', 'bow-A', 'A', 'B', 100, [20, 30], 30)
        self.assertEqual(resent['commit_seq'], jia['commit_seq'])
        live = [f for f in self.book().rows('bridge_findings') if not f.get('obsolete')]
        self.assertEqual(live, findings)
        self.assertEqual(ledger.audit(self.db)['reason'], 'audit_ok')

    def test_no_restore_means_no_series_connection(self):
        change_state(self.db, 'A', 24, [], False)   # 去掉 28 秒复电
        actual(self.db, 'b-yi', 'bow-B', 'B', 'C', 200, [25, 35], 35)
        actual(self.db, 'b-jia', 'bow-A', 'A', 'B', 100, [20, 30], 30)
        self.assertEqual([f for f in self.book().rows('bridge_findings') if not f.get('obsolete')], [])

    def test_actual_accepted_without_permit_and_supply_cuts_split_window(self):
        # 无任何许可，实际搭接仍须受理。
        change_state(self.db, 'A', 24, [], False)
        receipt = actual(self.db, 'loose', 'bow-A', 'A', 'B', 100, [20, 30], 30)
        self.assertEqual(receipt['status'], 'accepted')
        self.assertEqual(receipt['result']['actual']['permits'], [])
        # 时刻单调的多次失复电把窗口切成多段，串接区间按切点正确分段再合并。
        change_state(self.db, 'A', 26, ['A1', 'A2'], False)
        change_state(self.db, 'A', 27, [], False)
        change_state(self.db, 'A', 28, ['A1', 'A2'], False)
        actual(self.db, 'loose2', 'bow-B', 'B', 'C', 200, [20, 30], 30)
        intervals = [f['intervals'] for f in self.book().rows('bridge_findings') if not f.get('obsolete')]
        # A 有电区间为 [20,24)、[26,27) 与 [28,30)，两实报重叠窗口 [20,30) 内串接即这三段。
        self.assertEqual(intervals, [[[20, 24], [26, 27], [28, 30]]])

    def test_invalid_boundary_and_early_actual_rejected(self):
        bad = permit(self.db, 'bad', 'bow-A', 'A', 'C', 300, [10, 20])
        self.assertEqual(bad['status'], 'denied')
        self.assertEqual(bad['reason'], 'invalid_bridge_boundary')
        early = actual(self.db, 'early', 'bow-A', 'A', 'B', 100, [20, 30], 29)
        self.assertEqual(early['reason'], 'bridge_actual_early')

    def test_cli_query_and_audit(self):
        def call(*args):
            with redirect_stdout(io.StringIO()) as output:
                code = cli.main(['--db', str(self.path), *args])
            self.assertEqual(code, 0)
            return json.loads(output.getvalue())
        permit(self.db, 'jia', 'bow-A', 'A', 'B', 100, [20, 30])
        permit(self.db, 'yi', 'bow-B', 'B', 'C', 200, [25, 35], at=19)
        change_state(self.db, 'A', 24, [], False)
        change_state(self.db, 'A', 28, ['A1', 'A2'], False)
        actual(self.db, 'a-yi', 'bow-B', 'B', 'C', 200, [25, 35], 35)
        actual(self.db, 'a-jia', 'bow-A', 'A', 'B', 100, [20, 30], 30)
        view = call('coordination', 'query')
        entities = view['entities']
        self.assertEqual({p['permit'] for p in entities['bridge_permits']}, {'jia'})
        self.assertEqual({a['actual'] for a in entities['bridge_actuals']}, {'a-jia', 'a-yi'})
        self.assertEqual(entities['bridge_findings'][0]['intervals'], [[28, 30]])
        filtered = call('coordination', 'query', '--bow', 'bow-B')
        self.assertEqual([p['permit'] for p in filtered['entities']['bridge_permits']], [])
        self.assertEqual([a['actual'] for a in filtered['entities']['bridge_actuals']], ['a-yi'])
        section_view = call('coordination', 'query', '--section', 'A')
        self.assertEqual([p['permit'] for p in section_view['entities']['bridge_permits']], ['jia'])
        denials = call('coordination', 'query')['denials']
        self.assertTrue(any(d['reason'] == 'bridge_conflict' for d in denials))
        self.assertEqual(call('audit')['reason'], 'audit_ok')


if __name__ == '__main__':
    unittest.main()
