from itertools import product

from .geometry import OPENING, nonnegative, positive
from .values import Invalid, array, boolean, ident, inside, num, pair, parse_fields, require, seconds


def unique_ids(value):
    ids = array(value, ident)
    if len(ids) != len(set(ids)):
        raise Invalid('duplicate_id')
    return sorted(ids)


def combination(value):
    return parse_fields(value, dict(rectifiers=unique_ids, u0=positive, resistance=nonnegative,
                                    rated=nonnegative, voltage=lambda x: pair(x, nonnegative)))


def boundary(value):
    return parse_fields(value, dict(other=ident, point=nonnegative, bridge=boolean))


CONFIG = dict(version=ident, limits=lambda x: pair(x, nonnegative, True), rectifiers=unique_ids,
              combinations=lambda x: array(x, combination), cells=unique_ids,
              boundaries=lambda x: array(x, boundary))


def section_input(value, revision=False):
    keys = dict(section=ident, **CONFIG, **(dict(previous=ident, available=unique_ids, isolated=boolean) if revision else OPENING))
    data = parse_fields(value, keys)
    sets = [tuple(r['rectifiers']) for r in data['combinations']]
    if len(sets) != len(set(sets)) or any(not s or not set(s) <= set(data['rectifiers']) for s in sets):
        raise Invalid('invalid_combination')
    others = [row['other'] for row in data['boundaries']]
    if len(set(others)) != len(others) or any(r['point'] not in data['limits'] or r['other'] == data['section'] for r in data['boundaries']):
        raise Invalid('invalid_boundary')
    return data


def config_at(book, section, time):
    rows = [r for r in book.rows('supply_versions') if r['section'] == section and r['effective'] <= time]
    require(rows, 'supply_version_unknown', section=section)
    return max(rows, key=lambda r: (r['effective'], r['seq']))


def state_at(book, section, time):
    config = config_at(book, section, time)
    return max((r for r in book.rows('rectifier_states') if r['section'] == section and r['version'] == config['version']
                and r['effective'] <= time), key=lambda r: (r['effective'], r['seq']))


def topology(book, data):
    for other in book.rows('supply_sections'):
        if other['id'] == data['section']:
            continue
        config = book.get('supply_versions', f"{other['id']}/{other['version']}")
        require(not overlaps(config['limits'], data['limits']), 'section_overlap')
        require(not set(config['rectifiers']).intersection(data['rectifiers']), 'rectifier_owner_conflict')
        require(not set(config['cells']).intersection(data['cells']), 'cell_topology_conflict')
        direct = next((b for b in data['boundaries'] if b['other'] == other['id']), None)
        reverse = next((b for b in config['boundaries'] if b['other'] == data['section']), None)
        require((direct is None and reverse is None) or
                (direct and reverse and direct['point'] == reverse['point'] and direct['bridge'] == reverse['bridge']),
                'topology_boundary_conflict')


def register(book, data, evidence):
    key = data['section']
    topology(book, data)
    book.add('supply_sections', key, dict(version=data['version'], source=data['source'], opening_id=data['opening_id']))
    return publish(book, data, evidence)


def publish(book, data, evidence):
    effective = evidence['time'] if evidence else 0
    config = book.add('supply_versions', f"{data['section']}/{data['version']}",
                      dict({k: data[k] for k in CONFIG}, section=data['section'], effective=effective, evidence=evidence))
    state = write_state(book, config, data.get('available', config['rectifiers']), data.get('isolated', False), effective, evidence)
    return dict(config=config, state=state)


def change_guard(book, section, effective):
    require(effective >= max(r['effective'] for r in book.rows('rectifier_states') if r['section'] == section), 'supply_time_order')
    require(all(r['actual'][1] <= effective for r in book.rows('current_slots')
                if r['section'] == section and r['status'] == 'settled'), 'supply_time_order')


def revise(book, data, evidence):
    section = book.get('supply_sections', data['section'])
    require(section['version'] == data['previous'], 'stale_supply_version')
    change_guard(book, section['id'], evidence['time'])
    topology(book, data)
    result = publish(book, data, evidence)
    book.put('supply_sections', section['id'], dict(section, version=data['version']))
    invalidate(book, section['id'], evidence['time'])
    return result


def write_state(book, config, available, isolated, time, evidence, key=None):
    require(set(available) <= set(config['rectifiers']), 'invalid_rectifier_owner')
    combo = next((r for r in config['combinations'] if r['rectifiers'] == available), None)
    reason = 'isolated' if isolated else 'no_supply' if not available else 'unknown_combination' if combo is None else 'ok'
    return book.add('rectifier_states', key or str(book.seq), dict(section=config['section'], version=config['version'],
                    available=available, isolated=isolated, effective=time, evidence=evidence, parameters=combo, reason=reason))


def invalidate(book, section, time):
    for slot in book.rows('current_slots'):
        if slot['section'] == section and slot['status'] in ('planned', 'pending') and slot['interval'][1] > time:
            book.put('current_slots', slot['id'], dict(slot, status='pending'))


def change(book, data, evidence):
    section, time = data['section'], evidence['time']
    book.get('supply_sections', section)
    change_guard(book, section, time)
    config = config_at(book, section, time)
    require(config['version'] == data['version'], 'stale_supply_version')
    result = write_state(book, config, data['available'], data['isolated'], time, evidence)
    invalidate(book, section, time)
    return result


def charge(book, data, evidence):
    require(data['valid'][0] >= evidence['time'], 'charge_time_order')
    for section in data['sections']:
        book.get('supply_sections', section)
    require(data['sections'], 'charge_no_section')
    return book.add('charge_batches', data['batch'], dict(data, remaining=data['amount'], evidence=evidence))


def capacity(book, slot, interval):
    needed = slot['h'] * (interval[1] - interval[0])
    if not needed:
        return None
    require('batch' in slot, 'charge_required')
    batch = book.get('charge_batches', slot['batch'])
    require(slot['section'] in batch['sections'] and batch['valid'][0] <= interval[0] < interval[1] <= batch['valid'][1],
            'charge_inapplicable', batch=batch['id'])
    require(batch['remaining'] >= needed, 'charge_insufficient', batch=batch['id'], needed=needed, remaining=batch['remaining'])
    return batch


def calculate(d, b, h, parameters, duration):
    accepted = min(b, d + h)
    current = max(0, d - accepted)
    voltage = parameters['u0'] - current * parameters['resistance'] / 1000
    reasons = []
    if current > parameters['rated']:
        reasons.append('current_limit')
    if not inside(voltage, parameters['voltage']):
        reasons.append('voltage_limit')
    return dict(d=d, b=b, h=h, accepted=accepted, current=current, voltage=voltage,
                dissipation=b-accepted, redeemed=max(0, accepted-d)*duration, reasons=reasons, qualified=not reasons)


def overlaps(left, right):
    return max(left[0], right[0]) < min(left[1], right[1])


def state_window(book, section, interval):
    state = state_at(book, section, interval[0])
    cuts = [r['effective'] for r in book.rows('rectifier_states') if r['section'] == section
            and interval[0] < r['effective'] < interval[1]]
    require(not cuts, 'slot_requires_split', cut=min(cuts) if cuts else None)
    return state


def slot_plan(book, data, evidence, replacing=False):
    key, section, interval = data['slot'], data['section'], data['interval']
    old = book.get('current_slots', key, True)
    if replacing:
        require(old and old['status'] in ('planned', 'pending') and old['section'] == section, 'slot_not_revisable')
        require(old['interval'][0] <= interval[0] < interval[1] <= old['interval'][1], 'slot_revision_range')
    else:
        require(old is None, 'already_registered', object_id=key)
    for row in book.rows('current_slots'):
        occupied = row.get('actual', row['interval'])
        require(row['id'] == key or row['section'] != section or not overlaps(interval, occupied), 'slot_overlap', slot=row['id'])
    state = state_window(book, section, interval)
    require(data['version'] == state['version'], 'stale_supply_version')
    params = state['parameters'] if state['reason'] == 'ok' else None
    batch = capacity(book, data, interval) if params else None
    duration = interval[1] - interval[0]
    result = calculate(data['d'], data['b'], data['h'], params, duration) if params else dict(d=data['d'], b=data['b'], h=data['h'], qualified=False, reasons=[state['reason']],
                                                                                                  voltage=None, accepted=None, current=None, dissipation=None, redeemed=None)
    return book.put('current_slots', key, dict(data, status='planned', state=state, duration=duration,
                    assessment=result, batch_balance=batch['remaining'] if batch else None))


def settle(book, data, evidence):
    slot = book.get('current_slots', data['slot'])
    require(slot['status'] in ('planned', 'pending'), 'slot_closed')
    start, end = slot['interval']
    cut = data.get('cut', end)
    require(start < cut <= end and evidence['time'] == cut, 'invalid_slot_cut')
    actual = [start, cut]
    state = state_window(book, slot['section'], actual)
    if data['version'] != state['version']:
        require(False, 'stale_supply_version')
    params = state['parameters'] if state['reason'] == 'ok' else None
    require(not params or state['id'] == slot['state']['id'], 'slot_pending_recheck')
    require(bool(params) != data['outage'], 'outage_evidence_mismatch')
    duration = cut - start
    batch = capacity(book, slot, actual) if params else None
    result = calculate(data['d'], data['b'], slot['h'], params, duration) if params else dict(
        d=data['d'], b=data['b'], h=slot['h'], voltage=None, current=None, accepted=None, dissipation=None,
        redeemed=None, qualified=False, reasons=[state['reason']])
    remaining = None
    if batch:
        remaining = batch['remaining'] - result['redeemed']
        book.put('charge_batches', batch['id'], dict(batch, remaining=remaining))
        book.add('slot_redemptions', slot['id'], dict(batch=batch['id'], amount=result['redeemed'], remaining=remaining, evidence=evidence))
    return book.put('current_slots', slot['id'], dict(slot, status='settled', actual=actual, actual_state=state,
                    actual_assessment=result, actual_duration=duration, evidence=evidence,
                    closed_remainder=[cut, end] if cut < end else None, remaining=remaining))


def transfer_section(value):
    data = parse_fields(value, dict(section=ident, previous=ident, version=ident,
                                    rectifiers=unique_ids, combinations=lambda x: array(x, combination, 1)))
    shapes = [tuple(row['rectifiers']) for row in data['combinations']]
    require(all(shapes) and len(shapes) == len(set(shapes)), 'invalid_combination')
    require(data['version'] != data['previous'], 'invalid_transfer_version')
    require(all(not set(row['rectifiers']) - set(data['rectifiers']) for row in data['combinations']),
            'invalid_combination')
    return data


def transfer_input(value):
    data = parse_fields(value, dict(valid=seconds, sections=lambda x: array(x, transfer_section, 1),
                                    retired=unique_ids),
                        dict(failure=lambda x: parse_fields(x, dict(section=ident, devices=unique_ids)),
                             preference=transfer_preference))
    names = [s['section'] for s in data['sections']]
    require(len(names) == len(set(names)), 'duplicate_section')
    require(data.get('failure') is None or data['failure']['section'] in names, 'failure_section_unknown')
    return data


PREFERENCES = ('resilience', 'stability')


def transfer_preference(value):
    if value not in PREFERENCES:
        raise Invalid('invalid_preference')
    return value


def transfer(book, data, evidence):
    time = data['valid']
    require(evidence['time'] == time, 'transfer_time_order')
    requests = {s['section']: s for s in data['sections']}
    names = sorted(requests)
    retired = set(data['retired'])
    for name in names:
        change_guard(book, name, time)
    current = {}
    for name in names:
        owner = book.get('supply_sections', name)
        require(owner['version'] == requests[name]['previous'], 'stale_supply_version', section=name)
        current[name] = config_at(book, name, time)
        require(current[name]['version'] == requests[name]['previous'], 'stale_supply_version', section=name)
    registered = set().union(*(set(row['rectifiers']) for row in current.values()))
    require(retired <= registered, 'transfer_retired_unknown')
    failure = data.get('failure')
    if failure:
        require(set(failure['devices']) <= registered, 'failure_device_unknown')
    for name in names:
        require(not set(requests[name]['rectifiers']) & retired, 'transfer_retired_assigned', section=name)
        require(set(requests[name]['rectifiers']) <= registered, 'transfer_rectifier_unknown', section=name)
    retained = sorted(registered - retired)
    boundary_guard(book, current, names)
    for device in retained:
        require(any(device in requests[name]['rectifiers'] for name in names),
                'transfer_placement_missing', device=device)
    preserved = preserved_slots(book, requests, time)
    assignment = best(data, requests, current, retained, preserved, names,
                      data.get('preference', PREFERENCES[0]))
    require(assignment, 'transfer_unsatisfiable')
    for name in names:
        invalidate(book, name, time)
    states, sections = {}, {}
    for name in names:
        owned, combo = assignment[name]
        combinations = [dict(row) for row in requests[name]['combinations']
                        if set(row['rectifiers']) <= set(owned)]
        config = book.add('supply_versions', f"{name}/{requests[name]['version']}",
                          dict(section=name, version=requests[name]['version'], effective=time, evidence=evidence,
                               limits=current[name]['limits'], rectifiers=list(owned), combinations=combinations,
                               cells=current[name]['cells'], boundaries=current[name]['boundaries']))
        states[name] = write_state(book, config, list(combo['rectifiers']), False, time, evidence,
                                   key=f'{book.seq}/{name}')
        book.put('supply_sections', name, dict(book.get('supply_sections', name), version=requests[name]['version']))
        sections[name] = dict(previous=requests[name]['previous'], version=requests[name]['version'],
                              retired=[r for r in current[name]['rectifiers'] if r in retired],
                              rectifiers=list(owned), combinations=combinations,
                              available=list(combo['rectifiers']))
    rows = []
    for slot in preserved:
        state = states[slot['section']]
        rows.append(book.put('current_slots', slot['id'], dict(
            slot, version=requests[slot['section']]['version'], status='planned', state=state,
            assessment=calculate(slot['d'], slot['b'], slot['h'], state['parameters'], slot['duration']))))
    ownership = {device: name for name in names for device in assignment[name][0]}
    require(sorted(ownership) == retained, 'transfer_ownership_incomplete')
    return dict(time=time, valid=data['valid'], retired=sorted(retired), ownership=ownership,
                sections=sections,
                preserved={row['id']: dict(slot=row['id'], section=row['section'], interval=row['interval'],
                                           version=row['version'], combination=row['state']['parameters'],
                                           assessment=row['assessment'], status=row['status'])
                           for row in rows})


def preserved_slots(book, requests, time):
    kept = []
    for slot in book.rows('current_slots'):
        if slot['section'] not in requests or slot['status'] != 'planned':
            continue
        if slot['interval'][0] < time or slot['h'] != 0 or slot['state']['reason'] != 'ok':
            continue
        require(not slot['assessment']['reasons'], 'transfer_window_unqualified', slot=slot['id'])
        require(slot['state']['version'] == requests[slot['section']]['previous'],
                'stale_supply_version', slot=slot['id'])
        kept.append(slot)
    return kept


def boundary_guard(book, current, names):
    for left in names:
        for right in names:
            if left != right:
                require(not overlaps(current[left]['limits'], current[right]['limits']), 'section_overlap')
        direct = {b['other']: b for b in current[left]['boundaries']}
        for other in names:
            if other == left:
                continue
            reverse = next((b for b in current[other]['boundaries'] if b['other'] == left), None)
            edge = direct.get(other)
            require((edge is None and reverse is None) or
                    (edge and reverse and edge['point'] == reverse['point'] and edge['bridge'] == reverse['bridge']),
                    'topology_boundary_conflict')
        for section in book.rows('supply_sections'):
            if section['id'] in names:
                continue
            config = book.get('supply_versions', f"{section['id']}/{section['version']}")
            require(not overlaps(config['limits'], current[left]['limits']), 'section_overlap')


def best(data, requests, current, retained, preserved, names, preference):
    ownerships = []
    ordered = sorted(retained)
    def walk(index, owned):
        if index == len(ordered):
            ownerships.append({name: list(owned[name]) for name in names})
            return
        for name in names:
            if ordered[index] in requests[name]['rectifiers']:
                owned[name].append(ordered[index])
                walk(index + 1, owned)
                owned[name].pop()
    walk(0, {name: [] for name in names})
    feasible = []
    for owned in ownerships:
        chosen = {}
        for name in names:
            options = [row for row in requests[name]['combinations']
                       if set(row['rectifiers']) <= set(owned[name])
                       and section_ok(name, row, preserved)]
            if not options:
                break
            chosen[name] = min(options, key=lambda row: (len(row['rectifiers']), tuple(row['rectifiers'])))
        else:
            feasible.append((owned, chosen))
    if not feasible:
        return None
    selected = min(feasible, key=lambda item: rank(data, item[0], item[1], current, preserved, names, preference))
    return {name: (selected[0][name], selected[1][name]) for name in names}


def section_ok(name, combo, preserved):
    return all(not calculate(slot['d'], slot['b'], slot['h'], combo, slot['duration'])['reasons']
               for slot in preserved if slot['section'] == name)


def rank(data, owned, chosen, current, preserved, names, preference):
    loss = failure_loss(data, owned, preserved)
    moves = 0
    placed = set().union(*(set(owned[name]) for name in names))
    for device in sorted(set().union(*(set(current[name]['rectifiers']) for name in names)) & placed):
        old = next((name for name in names if device in current[name]['rectifiers']), None)
        new = next((name for name in names if device in owned[name]), None)
        moves += old != new
    changed = sum(1 for name in names if set(chosen[name]['rectifiers']) != set(current[name]['rectifiers']))
    primary = (loss, moves, changed) if preference == 'resilience' else (moves, changed, loss)
    return primary + (tuple((name, tuple(sorted(owned[name])), tuple(chosen[name]['rectifiers']))
                             for name in names),)


def failure_loss(data, owned, preserved):
    failure = data.get('failure')
    if not failure:
        return 0
    section = failure['section']
    remaining = set(owned[section]) - set(failure['devices'])
    rows = [row for row in request(data, section)['combinations'] if set(row['rectifiers']) <= remaining]
    return sum(1 for slot in preserved if slot['section'] == section
               and not any(not calculate(slot['d'], slot['b'], slot['h'], row, slot['duration'])['reasons']
                           for row in rows))


def request(data, section):
    return next(row for row in data['sections'] if row['section'] == section)


def interval(value):
    return pair(value, seconds, True)


SLOT = lambda x: parse_fields(x, dict(slot=ident, section=ident, interval=interval, version=ident,
                                      d=nonnegative, b=nonnegative, h=nonnegative), dict(batch=ident))
ACTIONS = {
    ('register', 'section'): (register, section_input, False),
    ('register', 'slot'): (slot_plan, SLOT, False),
    ('execute', 'recheck'): (lambda b, d, e: slot_plan(b, d, e, True), SLOT, False),
    ('execute', 'revise'): (revise, lambda x: section_input(x, True), True),
    ('execute', 'state'): (change, lambda x: parse_fields(x, dict(section=ident, version=ident, available=unique_ids, isolated=boolean)), True),
    ('execute', 'charge'): (charge, lambda x: parse_fields(x, dict(batch=ident, sections=unique_ids, valid=interval, amount=positive)), True),
    ('execute', 'settle'): (settle, lambda x: parse_fields(x, dict(slot=ident, version=ident, d=nonnegative,
                                     b=nonnegative, outage=boolean), dict(cut=seconds)), True),
    ('execute', 'transfer'): (transfer, transfer_input, True),
}
