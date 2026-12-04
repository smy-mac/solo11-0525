from fractions import Fraction

from .geometry import OPENING, nonnegative, positive
from .values import Denied, Invalid, array, boolean, ident, inside, num, pair, parse_fields, require, seconds

LOCATION_MAX_SECONDS = 8
LIMIT_CODES = ('current_limit', 'voltage_limit')


def _fraction(value):
    return value if isinstance(value, Fraction) else Fraction(value)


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


# ---------------------------------------------------------------------------
# 逐秒定位表（location table）
#
# 定位表只登记证据：每个实结秒位有一条准确定位的 D，每条具名 B 读数带一个
# 非空的可能秒位集合。收表时必须同时满足两份积分相等，并且存在至少一种整槽
# 排法，使逐秒套用原 calculate 公式得到的核销量合计等于原槽实际核销量。
# 实际经过窗口的越限判定在所有“与总账相容”的排法上做全称/存在量化。
# ---------------------------------------------------------------------------

SECOND_KEYS = ('second', 'at', 'position', 'time', 'sec', 'second_position')
D_KEYS = ('d', 'current', 'traction', 'value', 'amps')
READING_ID_KEYS = ('id', 'name', 'reading_id', 'code', 'b_id')
B_KEYS = ('b', 'value', 'reading', 'current', 'amps')
POSITION_KEYS = ('positions', 'possible', 'candidates', 'seconds', 'at', 'slots',
                 'second_positions', 'locates')


def _pick(row, keys):
    for key in keys:
        if key in row:
            return row[key]
    return None


def location_second_input(value):
    if isinstance(value, dict):
        position, current = _pick(value, SECOND_KEYS), _pick(value, D_KEYS)
        if position is None or current is None:
            raise Invalid('invalid_location_second')
        return {'raw_position': seconds(position), 'd': nonnegative(current)}
    if isinstance(value, (list, tuple)) and len(value) == 2:
        return {'raw_position': seconds(value[0]), 'd': nonnegative(value[1])}
    if isinstance(value, (int, str)):
        # 紧凑形式：seconds 按秒位顺序直接给 D 值，秒位由规范化阶段按序对齐。
        return {'raw_position': None, 'd': nonnegative(value)}
    raise Invalid('invalid_location_second')


def location_reading_input(value):
    if type(value) is not dict:
        raise Invalid('invalid_location_reading')
    reading_id, b_value, positions = _pick(value, READING_ID_KEYS), _pick(value, B_KEYS), _pick(value, POSITION_KEYS)
    if reading_id is None or b_value is None or positions is None:
        raise Invalid('invalid_location_reading')
    parsed_positions = array(positions, seconds, 1)
    if len(set(parsed_positions)) != len(parsed_positions):
        raise Invalid('duplicate_position')
    return {'id': ident(reading_id), 'b': nonnegative(b_value), 'raw_positions': parsed_positions}


def locate_input(value):
    if type(value) is not dict:
        raise Invalid('invalid_request')
    normalized = dict(value)
    if 'slot' not in normalized:
        if 'slot_id' not in normalized:
            raise Invalid('invalid_location_table')
        normalized['slot'] = normalized.pop('slot_id')
    else:
        normalized.pop('slot_id', None)
    d_aliases = ('seconds', 'tractions', 'd_readings', 'd_seconds', 'd_rows', 'd')
    if not any(key in normalized for key in d_aliases):
        raise Invalid('invalid_location_table')
    if 'seconds' not in normalized:
        for alias in d_aliases[1:]:
            if alias in normalized:
                normalized['seconds'] = normalized.pop(alias)
                break
    else:
        for alias in d_aliases[1:]:
            normalized.pop(alias, None)
    b_aliases = ('readings', 'feedback', 'b_readings', 'feedbacks', 'b_rows', 'b')
    if not any(key in normalized for key in b_aliases):
        raise Invalid('invalid_location_table')
    if 'readings' not in normalized:
        for alias in b_aliases[1:]:
            if alias in normalized:
                normalized['readings'] = normalized.pop(alias)
                break
    else:
        for alias in b_aliases[1:]:
            normalized.pop(alias, None)
    rows = array(normalized['seconds'], location_second_input, 1)
    compact_flags = [row['raw_position'] is None for row in rows]
    if any(compact_flags) and not all(compact_flags):
        raise Invalid('invalid_location_second')
    return {'slot': ident(normalized['slot']), 'seconds': rows,
            'readings': array(normalized['readings'], location_reading_input, 1)}


def normalize_location_table(slot, data):
    """把报送的原始秒位规范化为实结窗口内的绝对整数秒（半开区间左端点）。

    秒位既可写成绝对时刻，也可写成从实结窗口起点开始的 0 基序号；紧凑 D
    列表按秒位顺序对齐。
    """
    require(slot['status'] == 'settled', 'location_slot_not_settled',
            slot=slot['id'], status=slot['status'])
    assessment = slot.get('actual_assessment') or {}
    state = slot.get('actual_state') or {}
    params = state.get('parameters') if state.get('reason') == 'ok' else None
    require(params is not None and assessment.get('redeemed') is not None,
            'location_slot_without_parameters', slot=slot['id'], state_reason=state.get('reason'))
    start, end = slot['actual']
    duration = end - start
    require(1 <= duration <= LOCATION_MAX_SECONDS, 'location_window_unsupported',
            slot=slot['id'], duration=duration, max_seconds=LOCATION_MAX_SECONDS)
    labels = list(range(start, end))
    label_set = set(labels)

    def normalize_position(raw):
        if raw in label_set:
            return raw
        if 0 <= raw < duration:
            return start + raw
        if slot['interval'][0] <= raw < slot['interval'][1]:
            raise Denied('location_tail_not_settled', slot=slot['id'], position=raw,
                         actual=list(slot['actual']), planned=list(slot['interval']))
        raise Denied('location_position_outside_window', slot=slot['id'], position=raw,
                      window=list(slot['actual']))

    d_by_second = {}
    compact = all(row['raw_position'] is None for row in data['seconds'])
    require(not compact or len(data['seconds']) == duration, 'location_seconds_incomplete',
            slot=slot['id'], seconds=duration, received=len(data['seconds']))
    for index, row in enumerate(data['seconds']):
        second = labels[index] if compact else normalize_position(row['raw_position'])
        require(second not in d_by_second, 'location_second_duplicate', slot=slot['id'], second=second)
        d_by_second[second] = row['d']
    require(set(d_by_second) == label_set, 'location_seconds_incomplete', slot=slot['id'],
            seconds=labels, received=sorted(d_by_second))
    readings = []
    seen = set()
    for row in data['readings']:
        require(row['id'] not in seen, 'location_duplicate_reading', slot=slot['id'], reading=row['id'])
        seen.add(row['id'])
        positions = sorted({normalize_position(p) for p in row['raw_positions']})
        require(positions, 'location_reading_without_positions', slot=slot['id'], reading=row['id'])
        readings.append(dict(id=row['id'], b=row['b'], positions=positions))
    require(len(readings) == duration, 'location_reading_count', slot=slot['id'],
            seconds=duration, readings=len(readings))
    table = dict(slot=slot['id'], window=[start, end], seconds=labels, duration=duration,
                 d_seconds=[dict(second=s, d=d_by_second[s]) for s in labels], readings=readings)
    target_d = _fraction(assessment['d']) * duration
    target_b = _fraction(assessment['b']) * duration
    total_d = sum((row['d'] for row in table['d_seconds']), Fraction(0))
    total_b = sum((row['b'] for row in table['readings']), Fraction(0))
    require(total_d == target_d, 'location_integral_mismatch', slot=slot['id'], measure='d',
            total=total_d, target=target_d)
    require(total_b == target_b, 'location_integral_mismatch', slot=slot['id'], measure='b',
            total=total_b, target=target_b)
    return table


def enumerate_pairings(slot, table):
    """枚举所有满足候选集合与一一对应关系的整槽排法，并逐秒套用原公式。"""
    params = slot['actual_state']['parameters']
    h = slot['h']
    labels = table['seconds']
    d_by_second = {row['second']: row['d'] for row in table['d_seconds']}
    readings = sorted(table['readings'], key=lambda row: row['id'])
    pairings = []

    def visit(index, used, assignment, seconds):
        if index == len(labels):
            total = sum((row['redeemed'] for row in seconds), Fraction(0))
            pairings.append(dict(assignment=list(assignment), total=total, seconds=list(seconds)))
            return
        second = labels[index]
        for reading in readings:
            if reading['id'] in used or second not in reading['positions']:
                continue
            assessment = calculate(d_by_second[second], reading['b'], h, params, 1)
            record = dict(second=second, reading=reading['id'], b=_fraction(reading['b']),
                          d=_fraction(d_by_second[second]), accepted=_fraction(assessment['accepted']),
                          current=_fraction(assessment['current']), voltage=_fraction(assessment['voltage']),
                          reasons=list(assessment['reasons']), redeemed=_fraction(assessment['redeemed']))
            used.add(reading['id'])
            assignment.append(reading['id'])
            seconds.append(record)
            visit(index + 1, used, assignment, seconds)
            seconds.pop()
            assignment.pop()
            used.remove(reading['id'])

    visit(0, set(), [], [])
    pairings.sort(key=lambda item: (item['total'], tuple(item['assignment'])))
    return pairings


def verify_table(slot, table):
    pairings = enumerate_pairings(slot, table)
    required = _fraction(slot['actual_assessment']['redeemed'])
    feasible = [item for item in pairings if item['total'] == required]
    return dict(pairings=pairings, feasible=feasible, required=required,
                totals=sorted({item['total'] for item in pairings}),
                arrangement_count=len(pairings), feasible_count=len(feasible))


def locate(book, data, evidence):
    slot = book.get('current_slots', data['slot'])
    require(book.get('location_tables', slot['id'], True) is None,
            'location_exists', slot=slot['id'])
    table = normalize_location_table(slot, data)
    report = verify_table(slot, table)
    require(report['feasible_count'] > 0, 'location_redemption_mismatch', slot=slot['id'],
            required=report['required'], totals=report['totals'],
            arrangement_count=report['arrangement_count'])
    row = book.add('location_tables', slot['id'], dict(
        table, check=dict(required_redemption=report['required'],
                          arrangement_count=report['arrangement_count'],
                          feasible_count=report['feasible_count'], totals=report['totals'])))
    return dict(table=row, verification=dict(
        required_redemption=report['required'], arrangement_count=report['arrangement_count'],
        feasible_count=report['feasible_count'], totals=report['totals']))


def _pairing_window(pairing, seconds):
    wanted = set(seconds)
    return dict(assignment=pairing['assignment'], total_redemption=pairing['total'],
                seconds=[row for row in pairing['seconds'] if row['second'] in wanted])


def _window_bounds(pairings, seconds):
    bounds = {}
    for second in seconds:
        records = [next(row for row in pairing['seconds'] if row['second'] == second) for pairing in pairings]
        bounds[str(second)] = dict(
            d=records[0]['d'],
            current=[min(row['current'] for row in records), max(row['current'] for row in records)],
            voltage=[min(row['voltage'] for row in records), max(row['voltage'] for row in records)],
            b=sorted({row['b'] for row in records}),
            readings=sorted({row['reading'] for row in records}))
    return bounds


def _verdict_block(code, feasible, seconds, params):
    wanted = set(seconds)

    def triggers(pairing):
        return any(code in row['reasons'] for row in pairing['seconds'] if row['second'] in wanted)

    triggering = [pairing for pairing in feasible if triggers(pairing)]
    clean = [pairing for pairing in feasible if not triggers(pairing)]
    if len(triggering) == len(feasible):
        verdict = 'violation'
    elif not triggering:
        verdict = 'qualified'
    else:
        verdict = 'pending'
    block = dict(verdict=verdict, triggering_pairings=len(triggering), clean_pairings=len(clean),
                 criterion=(dict(field='current', limit=params['rated'], compare='greater_than')
                            if code == 'current_limit'
                            else dict(field='voltage', bounds=list(params['voltage']), compare='outside_closed')))
    if verdict == 'violation':
        block['witness'] = _pairing_window(triggering[0], seconds)
    elif verdict == 'qualified':
        block['witness'] = _pairing_window(clean[0], seconds)
    else:
        block['triggering_witness'] = _pairing_window(triggering[0], seconds)
        block['clean_witness'] = _pairing_window(clean[0], seconds)
        block['witness'] = block['clean_witness']
    return block


def assess_window(slot, table, window):
    """对一笔实际经过的时间窗口做电流/电压判定。

    日常判法选用“整槽核销约束下的联合排法判定”：只有与原核销量等式相容的
    排法才进入证据集合；任一限值在全部相容排法中都触发才确认越限，全部不
    触发才确认合格，否则待定位。另附逐秒界限（保守判法）作为对照证据。
    """
    start, end = window
    seconds = [second for second in table['seconds'] if start <= second < end]
    require(seconds and all(second in set(table['seconds']) for second in seconds),
            'location_window_not_covered', window=list(window), table_window=table['window'])
    report = verify_table(slot, table)
    feasible = report['feasible']
    params = slot['actual_state']['parameters']
    verdicts = {code: _verdict_block(code, feasible, seconds, params) for code in LIMIT_CODES}
    conservative_verdicts = {code: _verdict_block(code, report['pairings'], seconds, params)['verdict']
                             for code in LIMIT_CODES}
    excluded = []
    wanted = set(seconds)
    for pairing in report['pairings']:
        if pairing['total'] == report['required']:
            continue
        hit = [code for code in LIMIT_CODES
               if any(code in row['reasons'] for row in pairing['seconds'] if row['second'] in wanted)]
        if hit:
            excluded.append(dict(limits=hit, redemption_total=pairing['total'],
                                 required_redemption=report['required'],
                                 **_pairing_window(pairing, seconds)))
        if len(excluded) >= 8:
            break
    return dict(method='joint_redemption',
                slot=slot['id'], table_id=table.get('id'), table_seq=table.get('seq'),
                table=dict(slot=table['slot'], window=table['window'], seconds=table['seconds'],
                           d_seconds=table['d_seconds'], readings=table['readings']),
                window=[start, end], seconds=seconds, h=slot['h'], parameters=params,
                required_redemption=report['required'],
                arrangement_count=report['arrangement_count'], feasible_count=report['feasible_count'],
                bounds=_window_bounds(feasible, seconds),
                conservative=dict(method='per_second_bounds', arrangement_count=report['arrangement_count'],
                                  bounds=_window_bounds(report['pairings'], seconds),
                                  verdicts=conservative_verdicts),
                verdicts=verdicts, excluded_pairings=excluded)


def location_view(book, table):
    slot = book.get('current_slots', table['slot'])
    report = verify_table(slot, table)
    return dict(slot=slot['id'], table_seq=table.get('seq'), window=table['window'], seconds=table['seconds'],
                d_seconds=table['d_seconds'], readings=table['readings'],
                required_redemption=report['required'], arrangement_count=report['arrangement_count'],
                feasible_count=report['feasible_count'], totals=report['totals'],
                feasible_pairings=[dict(assignment=item['assignment'], total_redemption=item['total'],
                                        seconds=item['seconds']) for item in report['feasible']])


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
    ('execute', 'locate'): (locate, locate_input, True),
    ('execute', 'location'): (locate, locate_input, True),
    ('execute', 'locator'): (locate, locate_input, True),
    ('execute', 'position'): (locate, locate_input, True),
    ('execute', 'positions'): (locate, locate_input, True),
    ('execute', 'locate-table'): (locate, locate_input, True),
    ('execute', 'location-table'): (locate, locate_input, True),
}
