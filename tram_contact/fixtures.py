from . import geometry, ledger
from .values import require

NAMES = tuple(f'{area}-{mode}' for area in ('geometry', 'supply', 'contact') for mode in ('normal', 'denied', 'recovered'))
OPEN = dict(source='training', opening_id='opening')


class Scenario:
    def __init__(self, db, prefix):
        self.db, self.prefix, self.steps = db, prefix, []

    def apply(self, area, phase, kind, *, at=None, expect='ok', label=None, **data):
        key = f'{self.prefix}-{len(self.steps)+1}'
        if at is not None:
            data['evidence'] = dict(source='training', actual_id=key, time=at)
        result = ledger.submit(self.db, area, phase, dict(data, request_id=key, kind=kind))
        require(result['reason'] == expect, 'fixture_unexpected_result', step=key, expected=expect, result=result)
        self.steps.append(dict(step=label or kind, request_id=key, receipt=result))
        return result.get('result', result)

    def g(self, kind, **data):
        return self.apply('geometry', 'register' if kind == 'anchor' else 'execute', kind, **data)

    def s(self, kind, **data):
        return self.apply('supply', 'register' if kind in ('section', 'slot') else 'execute', kind, **data)

    def c(self, kind, **data):
        return self.apply('contact', 'register' if kind in ('bow', 'material', 'strip', 'wire', 'opening') else 'execute', kind, **data)


def geo_config(tension=(15000, 16500)):
    return dict(rule_version='r1', rules=dict(t0=15000, x0=420, a=3, travel=[350, 500], tolerance=5,
                n_per_kg=10, multiplier=2, tension=list(tension)),
                points=[dict(id=k, height=[5475, 5600], stagger=[-30, -10] if k == 'M' else [10, 30]) for k in 'LMR'],
                spans=[dict(id='span', left='L', middle='M', right='R', sag=[10, 30])])


def weight(s, section='anchor', version='v1', at=1, position=480):
    return s.g('counterweight', section=section, version=version, temperature=35000, position=position, mass=800000000, at=at)


def survey(s, section='anchor', version='v1', at=2, height=5480, stagger=-20):
    return s.g('survey', section=section, version=version, at=at,
               measurements=[dict(id=k, height=height if k == 'M' else 5500, stagger=stagger if k == 'M' else 20) for k in 'LMR'])


def geo_open(s, section='anchor', tension=(15000, 16500)):
    s.g('anchor', section=section, version='v1', **geo_config(tension), **OPEN)
    weight(s, section)
    survey(s, section)


def section(s, key, limits, cells, other, boundary):
    return s.s('section', section=key, version='v1', limits=limits, cells=cells,
               rectifiers=[key+'1', key+'2'], boundaries=[dict(other=other, point=boundary, bridge=True)],
               combinations=[dict(rectifiers=[key+'1', key+'2'], u0=720, resistance=40, rated=110, voltage=['715.6', 730]),
                             dict(rectifiers=[key+'1'], u0=721, resistance=50, rated=110, voltage=['715.5', 730])], **OPEN)


def supply_open(s):
    section(s, 'east', [0, 1000], ['wire'], 'west', 1000)
    section(s, 'west', [1000, 3000], ['west-wire'], 'east', 1000)


def slot(s, key, window, section='east', h=0, d=180, b=70, kind='slot', **extra):
    return s.s(kind, slot=key, section=section, interval=window, version='v1', d=d, b=b, h=h, **extra)


def settle(s, key, end, d=180, b=70, **extra):
    return s.s('settle', slot=key, version='v1', at=end, d=d, b=b, outage=extra.pop('outage', False), **extra)


def charge(s, key, sections, amount, at=3):
    return s.s('charge', batch=key, sections=sections, valid=[at, 10000], amount=amount, at=at)


def combination(rectifiers, u0=700, resistance=0, rated=100, voltage=('690', 710)):
    return dict(rectifiers=list(rectifiers), u0=u0, resistance=resistance, rated=rated, voltage=list(voltage))


def transfer_section(name, previous, version, rectifiers, combinations):
    return dict(section=name, previous=previous, version=version,
                rectifiers=list(rectifiers), combinations=combinations)


def group_open(s, a_alone=80, b_alone=70, b_x=100):
    east = [combination(['a'], rated=a_alone), combination(['a', 'r'], rated=100),
            combination(['r'], rated=100)]
    west = [combination(['b', 'x'], rated=b_x), combination(['b'], rated=b_alone)]
    s.s('section', section='east', version='v1', limits=[0, 1000], cells=['wire'], rectifiers=['a', 'r'],
        boundaries=[dict(other='west', point=1000, bridge=True)], combinations=east, **OPEN)
    s.s('section', section='west', version='v1', limits=[1000, 2000], cells=['west-wire'], rectifiers=['b', 'x'],
        boundaries=[dict(other='east', point=1000, bridge=True)], combinations=west, **OPEN)
    for key, name in (('east', 'east-slot'), ('west', 'west-slot')):
        s.s('slot', slot=name, section=key, interval=[30, 40], version='v1', d=80, b=0, h=0)


def transfer(s, at, sections, retired, **extra):
    return s.s('transfer', valid=at, sections=sections, retired=retired, at=at, **extra)


def contact_open(s, offline=False, missing=False, minimum=4500, cell='wire', limits=None):
    limits = limits or [0, 1000]
    for name, per_m, per_arc in [('carbon', 2, 20), ('copper', 1, 10)]:
        s.c('material', material=name, version='v1', speed=[0, 20000], **OPEN,
            bands=[dict(speed=[0, 10000], per_m=per_m, per_arc=per_arc, force=[60, 100]),
                   dict(speed=[10000, 20000], per_m=per_m, per_arc=per_arc, **({} if missing else dict(force=[70, 110])))])
    s.c('bow', bow='bow', cursor=0, **OPEN)
    s.c('wire', cell=cell, section='east', anchor='anchor', limits=limits, cursor=0, version='v1',
        material='copper', material_version='v1', initial=5000, minimum=minimum, mg_per_um=50, **OPEN)
    new_strip(s, 'old', minimum)
    mount(s, 'install', 'old', 0)
    if offline:
        s.c('opening', condition='offline', version='v1', cell=cell, cell_version='v1', slot='offline-slot', limits=limits,
            interval=[0, 10000], geometry_ok=True, supply_ok=True, **OPEN)


def new_strip(s, key, minimum=4500):
    s.c('strip', strip=key, version='v1', material='carbon', material_version='v1', initial=5000,
        minimum=minimum, mg_per_um=100, **OPEN)


def mount(s, kind, strip, at, bow='bow', **extra):
    return s.c(kind, bow=bow, strip=strip, version='v1', at=at, **extra)


def piece(start, end, window, slot_id='offline-slot', cell='wire', speed=10000, **extra):
    if slot_id == 'offline-slot':
        extra.setdefault('condition', 'offline')
    return dict(cell=cell, cell_version='v1', start=start, end=end, interval=window, speed=speed, slot=slot_id, **extra)


def plan(s, key, trip, detail, kind='plan', **extra):
    return s.c(kind, plan=key, journey=trip, bow='bow', direction='forward', pieces=[detail], **extra)


def passing(s, key, detail, n, arcs, strip='old', kind='pass', force=90, **extra):
    return s.c(kind, pass_id=key, bow='bow', strip=strip, strip_version='v1', bow_sequence=n, wire_sequence=n,
               direction='forward' if detail['end'] > detail['start'] else 'reverse', distance=abs(detail['end']-detail['start']),
               arcs=arcs, force=force, at=detail['interval'][1], **detail, **extra)


def geo_fixture(s, mode):
    geo_open(s)
    if mode == 'normal':
        weight(s, at=3, position=485)
        return
    geo_open(s, 'other-anchor', (16001, 17500))
    weight(s, at=4, position=486)
    weight(s, at=5, position=500)
    survey(s, at=6, height=5474, stagger=20)
    if mode == 'recovered':
        s.g('adjust', section='anchor', previous='v1', version='v2', compensation_changed=True, at=7, **geo_config())
        survey(s, at=8)
        weight(s, version='v2', at=8)
        survey(s, version='v2', at=9)


def supply_fixture(s, mode):
    supply_open(s)
    charge(s, 'start', ['east'], 200)
    slot(s, 'first', [10, 20], h=20, batch='start')
    settle(s, 'first', 20)
    if mode == 'normal':
        slot(s, 'other', [10, 20], section='west')
        settle(s, 'other', 20)
        return
    slot(s, 'overlap', [19, 21], expect='slot_overlap')
    slot(s, 'next', [20, 30], d=20, b=80)
    s.s('state', section='east', version='v1', available=['east1'], isolated=False, at=20)
    settle(s, 'next', 30, d=20, b=80, expect='slot_pending_recheck')
    slot(s, 'next', [20, 30], kind='recheck', h=25, batch='start', expect='charge_insufficient')
    if mode == 'recovered':
        charge(s, 'extra', ['east', 'west'], 150, at=20)
        slot(s, 'next', [20, 30], kind='recheck', d=20, b=80, h=15, batch='extra')
        settle(s, 'next', 30, d=20, b=80)
        slot(s, 'third', [30, 40], h=15, batch='extra', expect='charge_insufficient')


def contact_fixture(s, mode):
    contact_open(s, offline=True, missing=mode != 'normal', minimum=4979 if mode == 'normal' else 4500)
    first = piece(0, 1000, [10, 110], speed=20000)
    if mode == 'normal':
        passing(s, 'one', first, 1, 5)
        plan(s, 'zero-margin', 'trip', piece(1000-1, 1000, [110, 111]))
        passing(s, 'two', piece(999, 1000, [110, 111]), 2, 0, plan='zero-margin', journey='trip')
        plan(s, 'below', 'blocked', piece(999, 1000, [111, 112]), expect='precheck_failed')
        return
    passing(s, 'two', piece(400, 1000, [50, 110]), 2, 3, expect='sequence_gap')
    passing(s, 'one', piece(0, 400, [10, 50], speed=9999), 1, 2, kind='abnormal', force=150)
    if mode == 'recovered':
        mount(s, 'uninstall', 'old', 50)
        new_strip(s, 'new')
        mount(s, 'install', 'new', 50)
        passing(s, 'two', piece(400, 1000, [50, 110]), 2, 3, strip='new')


def run_fixture(db, name):
    area, mode = name.split('-')
    scenario = Scenario(db, name)
    {'geometry': geo_fixture, 'supply': supply_fixture, 'contact': contact_fixture}[area](scenario, mode)
    return dict(status='accepted', reason='ok', fixture=name, steps=scenario.steps)


def run_demo(db):
    s = Scenario(db, 'demo')
    geo_open(s)
    supply_open(s)
    contact_open(s)
    s.c('wire', cell='west-wire', section='west', anchor='anchor', limits=[1000, 3000], cursor=0, version='v1',
        material='copper', material_version='v1', initial=5000, minimum=4500, mg_per_um=50, **OPEN)
    first = piece(1000, 1100, [20, 30], 'after-stop', cell='west-wire')
    slot(s, 'after-stop', [20, 30], section='west')
    weight(s, position=500, at=5)
    plan(s, 'blocked-stop', 'stop-trip', first, expect='precheck_failed')
    before = s.steps[-1]['receipt']['commit_seq']
    old = geometry.current(ledger.Book(db, before), 'anchor')
    s.g('adjust', section='anchor', previous='v1', version='v2', compensation_changed=True, at=6, **geo_config())
    adjusted = geometry.current(ledger.Book(db, before+1), 'anchor')
    require(old['assessment'] and adjusted['assessment'] is None, 'fixture_history_mismatch')
    weight(s, version='v2', at=7)
    survey(s, version='v2', at=8)
    s.s('state', section='west', version='v1', available=['west1'], isolated=False, at=9)
    plan(s, 'blocked-power', 'stop-trip', first, expect='slot_pending_recheck')
    slot(s, 'after-stop', [20, 30], section='west', kind='recheck')
    plan(s, 'stop-plan', 'stop-trip', first)
    settle(s, 'after-stop', 30)
    passing(s, 'stop-pass', first, 1, 0, plan='stop-plan', journey='stop-trip')
    path1 = s.steps[:]

    start = len(s.steps)
    charge(s, 'normal-charge', ['west'], 200, at=30)
    slot(s, 'normal-feed', [30, 40], section='west', h=20, batch='normal-charge')
    settle(s, 'normal-feed', 40)
    charge(s, 'wrong-charge', ['east'], 150, at=40)
    slot(s, 'return-feed', [40, 50], section='west', h=15, d=20, b=80, batch='wrong-charge', expect='charge_inapplicable')
    charge(s, 'right-charge', ['west'], 150, at=40)
    slot(s, 'return-feed', [40, 50], section='west', h=15, d=20, b=80, batch='right-charge')
    second = piece(1100, 2100, [40, 50], 'return-feed', cell='west-wire')
    plan(s, 'return-plan', 'return-trip', second)
    settle(s, 'return-feed', 50, d=20, b=80)
    passing(s, 'return-pass', second, 2, 5, plan='return-plan', journey='return-trip')
    path2 = s.steps[start:]

    start = len(s.steps)
    s.c('bow', bow='main', cursor=0, **OPEN)
    new_strip(s, 'main-old')
    mount(s, 'install', 'main-old', 50, bow='main')
    new_strip(s, 'main-new')
    slot(s, 'main-feed', [100, 200])
    route = piece(0, 1000, [100, 200], 'main-feed')
    s.c('plan', plan='main-plan', journey='main-trip', bow='main', direction='forward', pieces=[route])
    s.s('state', section='east', version='v1', available=[], isolated=True, at=140)
    settle(s, 'main-feed', 140, cut=140)
    main_pass = dict(pass_id='main-pass', bow='main', strip='main-old', strip_version='v1', bow_sequence=1,
                     wire_sequence=1, direction='forward', distance=400, arcs=2, force=90, plan='main-plan', journey='main-trip')
    s.c('interrupt', at=140, **main_pass, **piece(0, 400, [100, 140], 'main-feed'))
    slot(s, 'incident-feed', [140, 150], section='west')
    incident_piece = piece(1000, 1010, [140, 150], 'incident-feed', cell='west-wire', touch='east')
    plan(s, 'bridge-plan', 'bridge-trip', incident_piece, expect='precheck_failed')
    settle(s, 'incident-feed', 150)
    s.c('incident', at=150, pass_id='bridge-pass', bow='bow', strip='old', strip_version='v1', bow_sequence=3,
        wire_sequence=3, direction='forward', distance=10, arcs=1, force=90, **incident_piece)
    mount(s, 'uninstall', 'main-old', 140, bow='main')
    mount(s, 'install', 'old', 150, bow='main', expect='strip_occupied')
    mount(s, 'install', 'main-new', 150, bow='main')
    s.s('state', section='east', version='v1', available=['east1'], isolated=False, at=150)
    weight(s, version='v2', at=150)
    survey(s, version='v2', at=150)
    slot(s, 'resume-feed', [150, 210])
    rest = piece(400, 1000, [150, 210], 'resume-feed')
    s.c('resume', plan='resume-plan', journey='main-trip', bow='main', direction='forward', pieces=[rest])
    settle(s, 'resume-feed', 210)
    s.c('pass', at=210, **dict(main_pass, pass_id='resume-pass', strip='main-new', bow_sequence=2,
        wire_sequence=2, distance=600, arcs=3, plan='resume-plan'), **rest)
    return dict(status='accepted', reason='ok', paths=[path1, path2, s.steps[start:]],
                historical_geometry=old, after_adjustment=adjusted)
