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


def write_state(book, config, available, isolated, time, evidence):
    require(set(available) <= set(config['rectifiers']), 'invalid_rectifier_owner')
    combo = next((r for r in config['combinations'] if r['rectifiers'] == available), None)
    reason = 'isolated' if isolated else 'no_supply' if not available else 'unknown_combination' if combo is None else 'ok'
    return book.add('rectifier_states', str(book.seq), dict(section=config['section'], version=config['version'],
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
}
