from fractions import Fraction

from . import coordination
from .geometry import OPENING, nonnegative, positive
from .supply import interval
from .values import Denied, Invalid, array, boolean, ident, inside, pair, parse_fields, require, seconds


def band(value):
    return parse_fields(value, dict(speed=lambda x: pair(x, nonnegative, True), per_m=nonnegative, per_arc=nonnegative),
                        dict(force=lambda x: pair(x, nonnegative)))


def material_input(value):
    data = parse_fields(value, dict(material=ident, version=ident, speed=lambda x: pair(x, nonnegative, True),
                                    bands=lambda x: array(x, band, 1), **OPENING))
    bands = data['bands']
    if (bands[0]['speed'][0] != data['speed'][0] or bands[-1]['speed'][1] != data['speed'][1]
            or any(a['speed'][1] != b['speed'][0] for a, b in zip(bands, bands[1:]))):
        raise Invalid('material_speed_coverage')
    return data


def material(book, data, evidence):
    return book.add('materials', f"{data['material']}/{data['version']}", data)


WEAR = dict(version=ident, material=ident, material_version=ident, initial=positive, minimum=nonnegative,
            mg_per_um=positive, **OPENING)


def wear_asset(book, data, table, key, **extra):
    require(data['initial'] >= data['minimum'], 'initial_below_minimum')
    rule = book.get('materials', f"{data['material']}/{data['material_version']}")
    return book.add(table, data[key], dict(data, rule=rule, loss=Fraction(0), residual=data['initial'], pending=[], **extra))


def strip(book, data, evidence):
    return wear_asset(book, data, 'strips', 'strip', mounted=None)


def wire(book, data, evidence):
    return wear_asset(book, data, 'wire_wear_cells', 'cell', last_time=0)


def pantograph(book, data, evidence):
    return book.add('pantographs', data['bow'], dict(data, strip=None, last_time=0))


def opening(book, data, evidence):
    cell = book.get('wire_wear_cells', data['cell'])
    require(data['cell_version'] == cell['version'] and all(inside(v, cell['limits']) for v in data['limits']), 'offline_mapping_mismatch')
    require(not any(r['cell'] == cell['id'] for r in book.rows('opening_conditions')), 'opening_already_used')
    return book.add('opening_conditions', data['condition'], data)


def mount(book, data, evidence, install):
    bow = book.get('pantographs', data['bow'])
    item = book.get('strips', data['strip'])
    at = evidence['time']
    require(data['version'] == item['version'], 'stale_strip_version')
    require(at >= bow['last_time'] and at >= item.get('last_time', 0), 'contact_time_order')
    if install:
        require(bow['strip'] is None, 'bow_occupied')
        require(item['mounted'] is None, 'strip_occupied')
    else:
        require(bow['strip'] == item['id'] and item['mounted'] == bow['id'], 'strip_not_mounted')
    item = book.put('strips', item['id'], dict(item, mounted=bow['id'] if install else None, last_time=at, mounting=evidence))
    bow = book.put('pantographs', bow['id'], dict(bow, strip=item['id'] if install else None, last_time=at, mounting=evidence))
    return dict(bow=bow, strip=item)


def direction(value):
    if type(value) is not str or value not in ('forward', 'reverse'):
        raise Invalid('invalid_direction')
    return value


PIECE = dict(cell=ident, cell_version=ident, start=nonnegative, end=nonnegative, interval=interval,
             speed=positive, slot=ident)
OPTIONS = dict(touch=ident, condition=ident)


def piece_input(value):
    return parse_fields(value, PIECE, OPTIONS)


# Fixed dispatch policy: among every route that can complete the whole trip within
# all gates, issue the one reaching the target earliest. This protects timetable
# punctuality and section clearance; wear limits stay hard gates on every route.
TRIP_PRIORITY = 'earliest_arrival'


def candidate_input(value):
    # Candidates only use line supply slots: offline opening conditions and bridge
    # touches are deliberately absent, so parse_fields rejects those keys.
    return parse_fields(value, dict(name=ident, arcs=seconds, **PIECE))


def speed_band(asset, speed):
    bands = asset['rule']['bands']
    for row in bands:
        lo, hi = row['speed']
        if lo <= speed < hi or (row is bands[-1] and speed == hi):
            return row
    return None


def asset_checks(strip, cell, speed):
    reasons = []
    for name, asset in [('strip', strip), ('wire', cell)]:
        if asset['pending']:
            reasons.append(name + '_pending_wear')
        if asset['residual'] < asset['minimum']:
            reasons.append(name + '_below_minimum')
        if not speed_band(asset, speed):
            reasons.append(name + '_speed_unknown')
    band = speed_band(strip, speed)
    if not band or 'force' not in band:
        reasons.append('force_unknown')
    return reasons


def cell_for(book, data, travel):
    cell = book.get('wire_wear_cells', data['cell'])
    require(cell['version'] == data['cell_version'], 'stale_cell_version')
    start, end = data['start'], data['end']
    require(all(inside(v, cell['limits']) for v in (start, end)), 'contact_outside_cell')
    require(end > start if travel == 'forward' else end < start, 'contact_direction_mismatch')
    return cell


def plan(book, data, evidence, mode='new'):
    bow = book.get('pantographs', data['bow'])
    trip = book.get('journeys', data['journey'], True)
    require(bow['strip'], 'bow_empty')
    item = book.get('strips', bow['strip'])
    pieces = data['pieces']
    old = None
    if mode != 'new':
        status = 'interrupted' if mode == 'resume' else 'planned'
        require(trip and trip['status'] == status and trip['bow'] == bow['id'] and trip['direction'] == data['direction']
                and pieces[0]['start'] == trip['position'] and pieces[-1]['end'] == trip['target'],
                'invalid_resume' if mode == 'resume' else 'invalid_plan_recheck')
        if mode == 'recheck':
            require(data['plan'] == trip['plan'], 'plan_identity_mismatch')
            old = book.get('contact_plans', trip['plan'])
    else:
        require(trip is None, 'journey_already_registered')
    for left, right in zip(pieces, pieces[1:]):
        require(left['end'] == right['start'] and left['interval'][1] <= right['interval'][0], 'plan_discontinuity')
    require(pieces[0]['interval'][0] >= bow['last_time'], 'contact_time_order')
    proofs = []
    for piece in pieces:
        cell = cell_for(book, piece, data['direction'])
        require(piece['interval'][0] >= cell['last_time'], 'contact_time_order')
        context = coordination.power(book, cell, piece, False)
        reasons = asset_checks(item, cell, piece['speed']) + context['reasons']
        require(not reasons, 'precheck_failed', reasons=reasons, cell=cell['id'], context=context)
        proofs.append(dict(piece=piece, context=context, cell=cell, strip=item,
                           strip_margin=item['residual']-item['minimum'], wire_margin=cell['residual']-cell['minimum']))
    next_piece = old['next_piece'] if old else 0
    version = dict(data, proofs=proofs, next_piece=next_piece, status='planned', strip=item['id'])
    if old:
        version.update(pieces=old['pieces'][:next_piece] + pieces, proofs=old['proofs'][:next_piece] + proofs)
        record = book.put('contact_plans', data['plan'], version)
    else:
        record = book.add('contact_plans', data['plan'], version)
    book.put('journeys', data['journey'], dict(trip or {}, bow=bow['id'], direction=data['direction'], plan=record['id'],
             status='planned', position=pieces[0]['start'], target=pieces[-1]['end']))
    return record


def record_wear(book, table, entries, asset, piece, coefficient):
    fact = piece['evidence']['fact_id']
    if coefficient is None:
        return book.put(table, asset['id'], dict(asset, pending=[*asset['pending'], fact]))
    loss = piece['distance'] * coefficient['per_m'] + piece['arcs'] * coefficient['per_arc']
    total = asset['loss'] + loss
    residual = asset['initial'] - total / asset['mg_per_um']
    book.add(entries, str(fact), dict(asset=asset['id'], piece=piece['id'], loss=loss, total=total,
                                    residual=residual, below_minimum=residual < asset['minimum'], coefficient=coefficient,
                                    material_version=asset['material_version'], evidence=piece['evidence']))
    return book.put(table, asset['id'], dict(asset, loss=total, residual=residual, pending=[x for x in asset['pending'] if x != fact]))


def planned_pass(book, data, bow):
    if 'plan' not in data:
        require('condition' in data or data['mode'] in ('incident', 'abnormal', 'interrupt'), 'plan_required')
        require('journey' not in data, 'journey_requires_plan')
        return None, None
    plan_row = book.get('contact_plans', data['plan'])
    trip = book.get('journeys', plan_row['journey'])
    require(plan_row['status'] == 'planned' and trip['plan'] == plan_row['id'], 'plan_closed')
    require(plan_row['bow'] == bow['id'] and data.get('journey') == trip['id'] and plan_row['direction'] == data['direction'], 'plan_identity_mismatch')
    require(plan_row['strip'] == bow['strip'], 'plan_strip_changed')
    expected = plan_row['pieces'][plan_row['next_piece']]
    for field in ('cell', 'cell_version', 'slot', 'start', 'condition', 'touch'):
        require(expected.get(field) == data.get(field), 'plan_piece_mismatch', field=field)
    cut = data['mode'] == 'interrupt'
    require(inside(data['end'], sorted([expected['start'], expected['end']])) if cut else data['end'] == expected['end'], 'plan_distance_mismatch')
    require(expected['interval'][0] == data['interval'][0] and
            (data['interval'][1] <= expected['interval'][1] if cut else data['interval'][1] == expected['interval'][1]), 'plan_time_mismatch')
    return plan_row, trip


def advance(book, plan_row, trip, piece):
    if not plan_row:
        return
    next_piece = plan_row['next_piece'] + 1
    interrupted = piece['mode'] == 'interrupt'
    status = 'interrupted' if interrupted else 'completed' if next_piece == len(plan_row['pieces']) else 'planned'
    book.put('contact_plans', plan_row['id'], dict(plan_row, next_piece=next_piece, status='closed' if interrupted else status,
             closed_remainder=dict(position=piece['end'], target=trip['target']) if interrupted else None))
    book.put('journeys', trip['id'], dict(trip, position=piece['end'], status=status, last_pass=piece['id']))


def budget_loss(asset, candidate):
    """Predicted mg loss from endpoint distance and budget arcs at candidate speed."""
    band = speed_band(asset, candidate['speed'])
    if not band:
        return None, None
    distance = abs(candidate['end'] - candidate['start'])
    return band, distance * band['per_m'] + candidate['arcs'] * band['per_arc']


def evaluate_candidate(book, candidate, travel, strip, balances, time_floor):
    """Run the existing joint precheck plus the budgeted wear gates for one piece.

    balances maps every already-touched wear asset id to its predicted total loss;
    the same wire cell therefore keeps one shared balance across several pieces.
    Returns (reasons, predictions); an entry with reasons can never be issued.
    """
    reasons = []
    if candidate['interval'][0] < time_floor:
        reasons.append('contact_time_order')
    cell = None
    try:
        cell = cell_for(book, candidate, travel)
        if candidate['interval'][0] < cell['last_time']:
            reasons.append('contact_time_order')
        context = coordination.power(book, cell, candidate, False)
        reasons.extend(asset_checks(strip, cell, candidate['speed']) + context['reasons'])
    except Denied as exc:
        reasons.append(exc.reason)
        context = None
    predictions = []
    for kind, asset in (('strip', strip), ('wire', cell)):
        if asset is None:
            continue
        band, loss = budget_loss(asset, candidate)
        if not band:
            reasons.append(kind + '_speed_unknown')
            continue
        if kind == 'strip' and 'force' not in band:
            reasons.append('force_unknown')
        total = balances.get(asset['id'], asset['loss']) + loss
        residual = asset['initial'] - total / asset['mg_per_um']
        # Exactly touching the minimum residual is still signable.
        if residual < asset['minimum']:
            reasons.append(kind + '_below_minimum_budget')
        predictions.append(dict(asset=asset['id'], kind=kind, loss=loss, total=total,
                                residual=residual, margin=residual - asset['minimum']))
    return reasons, predictions, cell, context


def solve_route(book, data, strip, position, time_floor, balances):
    """Depth-first search for every chain that walks the full line by direction.

    Feasibility of the whole journey is settled before the fixed earliest-arrival
    policy picks a route; a locally early or locally cheap piece is never used to
    prune a prefix on its own, since that could discard the only completing chain.
    """
    travel, target, deadline = data['direction'], data['end'], data['deadline']
    candidates = data['candidates']

    def walks_along(left, right):
        return right > left if travel == 'forward' else right < left

    best = None
    limit = len(candidates)

    def extend(point, clock, used, balances, chain):
        if len(chain) > limit:
            return
        for candidate in candidates:
            if candidate['name'] in used or candidate['start'] != point:
                continue
            if not walks_along(candidate['start'], candidate['end']) or candidate['interval'][0] < clock:
                continue
            reasons, predictions, cell, context = evaluate_candidate(book, candidate, travel, strip, balances, clock)
            if reasons:
                continue
            next_balances = dict(balances)
            for prediction in predictions:
                next_balances[prediction['asset']] = prediction['total']
            next_chain = chain + [dict(candidate=candidate, cell=cell['id'] if cell else None,
                                       context=context, predictions=predictions)]
            if candidate['end'] == target:
                if candidate['interval'][1] <= deadline:
                    route = (candidate['interval'][1], tuple(step['candidate']['name'] for step in next_chain), next_chain)
                    nonlocal best
                    if best is None or route[:2] < best[:2]:
                        best = route
                continue
            if walks_along(candidate['end'], target):
                extend(candidate['end'], candidate['interval'][1],
                       used | {candidate['name']}, next_balances, next_chain)

    extend(position, time_floor, frozenset(), balances, [])
    return best


def trip_base(data):
    return dict(journey=data['journey'], bow=data['bow'], direction=data['direction'],
                start=data['start'], end=data['end'], deadline=data['deadline'], candidates=data['candidates'])


def trip_record(book, row_id, data, strip, route, status, position, clock, balances, history, reason):
    return book.put('candidate_trips', row_id, dict(
        id=row_id, journey=data['journey'], bow=data['bow'], strip=strip['id'], direction=data['direction'],
        start=data['start'], target=data['end'], deadline=data['deadline'],
        candidates=data['candidates'], status=status, position=position, clock=clock,
        selected=[step['candidate']['name'] for step in route] if route else [],
        remainder=[step['candidate']['name'] for step in route] if route else [],
        pieces=[step['candidate'] for step in route] if route else [],
        proofs=[dict(piece=step['candidate'], cell=step['cell'], context=step['context'],
                     predictions=step['predictions']) for step in route] if route else [],
        balances=balances, history=history, priority=TRIP_PRIORITY, last_reason=reason))


def trip_issue(book, data, evidence):
    bow = book.get('pantographs', data['bow'])
    require(bow['strip'], 'bow_empty')
    require(book.get('candidate_trips', data['journey'], True) is None, 'journey_already_registered')
    strip = book.get('strips', bow['strip'])
    names = [c['name'] for c in data['candidates']]
    require(len(names) == len(set(names)), 'duplicate_id')
    if data['direction'] == 'forward':
        require(data['start'] < data['end'], 'contact_direction_mismatch')
    else:
        require(data['start'] > data['end'], 'contact_direction_mismatch')
    route = solve_route(book, data, strip, data['start'], bow['last_time'], {})
    require(route is not None, 'trip_no_feasible_route')
    arrival, key, chain = route
    history = [dict(seq=book.seq, event='issued', at=data['start'], clock=bow['last_time'],
                    remainder=[step['candidate']['name'] for step in chain], reason='issued')]
    record = trip_record(book, data['journey'], data, strip, chain, 'active', data['start'],
                         bow['last_time'], {}, history, 'issued')
    return dict(trip=record, priority=TRIP_PRIORITY, arrival=arrival, route_key=list(key))


def trip_recheck(book, data, evidence):
    record = book.get('candidate_trips', data['journey'])
    require(record['bow'] == data['bow'] and record['direction'] == data['direction']
            and record['start'] == data['start'] and record['target'] == data['end']
            and record['deadline'] == data['deadline'], 'invalid_trip_recheck')
    require(record['candidates'] == data['candidates'], 'trip_candidate_mismatch')
    require(record['status'] in ('active', 'review'), 'trip_closed')
    bow = book.get('pantographs', data['bow'])
    require(bow['strip'] == record['strip'], 'plan_strip_changed')
    strip = book.get('strips', record['strip'])
    balances = dict(record['balances'])
    route = solve_route(book, trip_base(data), strip, record['position'], record['clock'], balances)
    history = record['history'] + [dict(seq=book.seq, event='recheck', at=record['position'],
                                        clock=record['clock'],
                                        remainder=[step['candidate']['name'] for step in route[2]] if route else [],
                                        reason='route_available' if route else 'no_feasible_route')]
    status = 'active' if route else 'review'
    refreshed = trip_record(book, record['id'], data, strip, route[2] if route else None, status,
                            record['position'], record['clock'], balances, history,
                            'route_available' if route else 'no_feasible_route')
    return dict(trip=refreshed, priority=TRIP_PRIORITY,
                route_key=list(route[1]) if route else [], feasible=route is not None)


def trip_pass(book, data, bow):
    """Authorize a physical passage against the live remainder of a candidate trip."""
    require('plan' not in data, 'plan_identity_mismatch')
    record = book.get('candidate_trips', data['trip'])
    if record['status'] != 'active':
        require(False, 'trip_remainder_paused' if record['status'] == 'review' else 'trip_closed')
    require(record['bow'] == bow['id'] and record['direction'] == data['direction']
            and record['strip'] == bow['strip'], 'plan_identity_mismatch')
    require(data.get('journey', record['id']) == record['id'], 'plan_identity_mismatch')
    require(bool(record['remainder']), 'trip_closed')
    expected = record['pieces'][0]
    require(data.get('candidate') == expected['name'], 'trip_candidate_mismatch')
    for field in ('cell', 'cell_version', 'slot', 'start', 'end', 'interval', 'speed'):
        require(data.get(field) == expected[field], 'plan_piece_mismatch', field=field)
    return record, expected


def advance_trip(book, record, piece):
    """After a real passage posts: book actual wear, then recompute the remainder."""
    strip = book.get('strips', record['strip'])
    cell = book.get('wire_wear_cells', piece['cell'])
    # Actual ledger totals are the single source of truth after a passage, including
    # the shared balance of one wire cell touched by several consecutive pieces.
    balances = dict(record['balances'])
    balances[strip['id']] = strip['loss']
    balances[cell['id']] = cell['loss']
    position, clock = piece['end'], piece['interval'][1]
    data = dict(journey=record['id'], bow=record['bow'], direction=record['direction'],
                start=record['start'], end=record['target'], deadline=record['deadline'],
                candidates=record['candidates'])
    if position == record['target']:
        history = record['history'] + [dict(seq=book.seq, event='completed', at=position, clock=clock,
                                            remainder=[], reason='completed', pass_id=piece['id'])]
        return trip_record(book, record['id'], data, strip, None, 'completed', position, clock,
                           balances, history, 'completed')
    route = solve_route(book, data, strip, position, clock, balances)
    history = record['history'] + [dict(seq=book.seq, event='actual' if route else 'review', at=position, clock=clock,
                                        remainder=[step['candidate']['name'] for step in route[2]] if route else [],
                                        reason='actual_posted' if route else 'no_feasible_route',
                                        pass_id=piece['id'])]
    return trip_record(book, record['id'], data, strip, route[2] if route else None,
                       'active' if route else 'review', position, clock, balances, history,
                       'actual_posted' if route else 'no_feasible_route')


def passage(book, data, evidence):
    key = data['pass_id']
    bow = book.get('pantographs', data['bow'])
    require(bow['strip'], 'bow_empty')
    item = book.get('strips', bow['strip'])
    require(data['strip'] == item['id'] and data['strip_version'] == item['version'], 'stale_strip_version')
    cell = cell_for(book, data, data['direction'])
    require(data['distance'] == abs(data['end'] - data['start']), 'distance_mismatch')
    require(evidence['time'] == data['interval'][1], 'contact_time_mismatch')
    require(evidence['time'] >= max(bow['last_time'], cell['last_time'])
            and data['interval'][0] >= bow['mounting']['time'], 'contact_time_order')
    require(data['bow_sequence'] == bow['cursor'] + 1 and data['wire_sequence'] == cell['cursor'] + 1,
            'sequence_gap', bow_next=bow['cursor'] + 1, wire_next=cell['cursor'] + 1)
    trip_row = None
    if 'trip' in data:
        require(data['mode'] == 'normal', 'abnormal_evidence_required')
        trip_row, _expected = trip_pass(book, data, bow)
        plan_row, trip = None, None
    else:
        plan_row, trip = planned_pass(book, data, bow)
    context = coordination.power(book, cell, data, True)
    edge = context['boundary']
    require((data['mode'] == 'incident') == bool(edge and edge['blocked']), 'incident_evidence_required')
    reasons = asset_checks(item, cell, data['speed']) + context['reasons']
    strip_band = speed_band(item, data['speed'])
    wire_band = speed_band(cell, data['speed'])
    if strip_band and 'force' in strip_band and not inside(data['force'], strip_band['force']):
        reasons.append('force_limit')
    if data['mode'] == 'interrupt':
        reasons.append('interrupted')
    if data['mode'] == 'normal':
        require(all(r == 'force_unknown' for r in reasons), 'abnormal_evidence_required', reasons=reasons)
    piece = book.add('contact_passes', key, dict(data, evidence=evidence, context=context, reasons=reasons,
                strip_material_version=item['material_version'], wire_material_version=cell['material_version']))
    item = record_wear(book, 'strips', 'strip_entries', item, piece, strip_band)
    cell = record_wear(book, 'wire_wear_cells', 'wire_entries', cell, piece, wire_band)
    book.put('pantographs', bow['id'], dict(bow, cursor=data['bow_sequence'], last_time=evidence['time']))
    cell = book.put('wire_wear_cells', cell['id'], dict(cell, cursor=data['wire_sequence'], last_time=evidence['time']))
    if data['mode'] == 'incident':
        book.add('incidents', key, dict(pass_id=key, bow=bow['id'], boundary=edge, evidence=evidence))
    advance(book, plan_row, trip, piece)
    trip_after = advance_trip(book, trip_row, piece) if trip_row else None
    return dict(piece=piece, strip=item, wire=cell,
                strip_entry=book.get('strip_entries', str(evidence['fact_id']), True),
                wire_entry=book.get('wire_entries', str(evidence['fact_id']), True),
                trip=trip_after)


def supplement(book, data, evidence):
    piece = book.get('contact_passes', data['pass_id'])
    require(evidence['time'] >= piece['evidence']['time'], 'contact_time_order')
    targets = [('strips', 'strip_entries', 'strip'), ('wire_wear_cells', 'wire_entries', 'wire')]
    updates = {}
    for table, entries, field in targets:
        if field not in data:
            continue
        asset = book.get(table, piece['strip' if field == 'strip' else 'cell'])
        require(piece['evidence']['fact_id'] in asset['pending'], 'wear_not_pending', asset=asset['id'])
        coeff = data[field]
        result = record_wear(book, table, entries, asset, piece, dict(coeff, version=data['version'], evidence=evidence))
        updates[field] = result
    require(updates, 'missing_coefficients')
    book.add('coefficient_receipts', str(evidence['fact_id']), dict(data, evidence=evidence))
    return updates


PLAN = lambda x: parse_fields(x, dict(plan=ident, journey=ident, bow=ident, direction=direction,
                                      pieces=lambda y: array(y, piece_input, 1)))
TRIP = lambda x: parse_fields(x, dict(journey=ident, bow=ident, direction=direction, start=nonnegative,
                                      end=nonnegative, deadline=seconds,
                                      candidates=lambda y: array(y, candidate_input, 1)))
MOUNT = lambda x: parse_fields(x, dict(bow=ident, strip=ident, version=ident))
PASS = lambda x: parse_fields(x, dict(**PIECE, pass_id=ident, bow=ident, strip=ident, strip_version=ident,
                                      bow_sequence=seconds, wire_sequence=seconds, direction=direction,
                                      distance=positive, force=nonnegative, arcs=seconds),
                              dict(**OPTIONS, plan=ident, journey=ident, trip=ident, candidate=ident))
COEFFICIENT = lambda x: parse_fields(x, dict(per_m=nonnegative, per_arc=nonnegative))
ACTIONS = {
    ('register', 'material'): (material, material_input, False),
    ('register', 'strip'): (strip, lambda x: parse_fields(x, dict(strip=ident, **WEAR)), False),
    ('register', 'wire'): (wire, lambda x: parse_fields(x, dict(cell=ident, section=ident, anchor=ident,
               limits=lambda y: pair(y, nonnegative, True), cursor=seconds, **WEAR)), False),
    ('register', 'bow'): (pantograph, lambda x: parse_fields(x, dict(bow=ident, cursor=seconds, **OPENING)), False),
    ('register', 'opening'): (opening, lambda x: parse_fields(x, dict(condition=ident, version=ident, cell=ident, cell_version=ident,
                       slot=ident, limits=lambda y: pair(y, nonnegative, True), interval=interval,
                       geometry_ok=boolean, supply_ok=boolean, **OPENING)), False),
    ('execute', 'install'): (lambda b, d, e: mount(b, d, e, True), MOUNT, True),
    ('execute', 'uninstall'): (lambda b, d, e: mount(b, d, e, False), MOUNT, True),
    ('execute', 'plan'): (plan, PLAN, False),
    ('execute', 'resume'): (lambda b, d, e: plan(b, d, e, 'resume'), PLAN, False),
    ('execute', 'recheck'): (lambda b, d, e: plan(b, d, e, 'recheck'), PLAN, False),
    ('execute', 'trip'): (trip_issue, TRIP, False),
    ('execute', 'trip_recheck'): (trip_recheck, TRIP, False),
    ('execute', 'supplement'): (supplement, lambda x: parse_fields(x, dict(pass_id=ident, version=ident),
                                                                  dict(strip=COEFFICIENT, wire=COEFFICIENT)), True),
}


def physical_mode(mode):
    def handler(book, data, evidence):
        return passage(book, dict(data, mode=mode), evidence)
    return handler


for name, mode in [('pass', 'normal'), ('abnormal', 'abnormal'), ('interrupt', 'interrupt'), ('incident', 'incident')]:
    ACTIONS['execute', name] = (physical_mode(mode), PASS, True)
