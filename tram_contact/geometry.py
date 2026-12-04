from itertools import product

from .values import (Invalid, array, boolean, ident, inside, num, pair,
                     parse_fields, require, seconds)


def nonnegative(value):
    return num(value, 0)


def positive(value):
    result = nonnegative(value)
    if result == 0:
        raise Invalid('positive_required')
    return result


def rules(value):
    return parse_fields(value, dict(t0=num, x0=num, a=nonnegative, travel=lambda x: pair(x, num, True),
                                    tolerance=nonnegative, n_per_kg=positive, multiplier=positive,
                                    tension=lambda x: pair(x, nonnegative)))


def points(value):
    return array(value, lambda p: parse_fields(p, dict(id=ident, height=pair, stagger=pair)), 3)


def spans(value):
    def span(item):
        data = parse_fields(item, dict(id=ident, left=ident, middle=ident, right=ident, sag=pair))
        if len({data[k] for k in ('left', 'middle', 'right')}) != 3:
            raise Invalid('span_points')
        return data
    return array(value, span, 1)


def layout(data):
    ordered = list(dict.fromkeys(span[k] for span in data['spans'] for k in ('left', 'middle', 'right')))
    if ordered != [point['id'] for point in data['points']] or len({s['id'] for s in data['spans']}) != len(data['spans']):
        raise Invalid('point_order')
    for left, right in zip(data['spans'], data['spans'][1:]):
        if left['right'] != right['left']:
            raise Invalid('span_continuity')
    if len(ordered) != 2 * len(data['spans']) + 1:
        raise Invalid('point_reuse')
    return data


CONFIG = dict(rule_version=ident, rules=rules, points=points, spans=spans)
OPENING = dict(source=ident, opening_id=ident)


def register_input(value):
    return layout(parse_fields(value, dict(section=ident, version=ident, **OPENING, **CONFIG)))


def publish(book, data, evidence, prior=None, freeze_rules=True):
    key, version = data['section'], data['version']
    config = {k: data[k] for k in CONFIG}
    if freeze_rules:
        old_rules = [v for v in book.rows('geometry_versions')
                     if v['section'] == key and v['rule_version'] == data['rule_version']]
        require(all(all(old[field] == data[field] for field in ('rules', 'points', 'spans'))
                    for old in old_rules), 'rule_version_conflict')
    carry = prior['compensation_version'] if prior and not data['compensation_changed'] and prior['rule_version'] == data['rule_version'] else version
    config = book.add('geometry_versions', f'{key}/{version}', dict(config, section=key, version=version,
                       compensation_version=carry, effective=evidence['time'] if evidence else 0, evidence=evidence))
    for point in data['points']:
        book.add('wire_points', f"{key}/{version}/{point['id']}", dict(point, section=key, version=version, point_id=point['id']))
    return config


def register(book, data, evidence):
    key = data['section']
    book.add('anchor_sections', key, dict(section=key, version=data['version'], source=data['source'], opening_id=data['opening_id']))
    publish(book, data, evidence)
    return current(book, key)


def adjust(book, data, evidence):
    key = data['section']
    anchor = book.get('anchor_sections', key)
    require(data['previous'] == anchor['version'], 'stale_geometry_version')
    prior = book.get('geometry_versions', f"{key}/{anchor['version']}")
    require(evidence['time'] >= prior['effective'], 'geometry_time_order')
    for table in ('counterweight_receipts', 'geometry_assessments'):
        require(all(evidence['time'] >= row['evidence']['time'] for row in book.rows(table)
                    if row['section'] == key and not row['historical']), 'geometry_time_order')
    publish(book, data, evidence, prior)
    book.put('anchor_sections', key, dict(anchor, version=data['version']))
    return current(book, key)


def observation(book, data, evidence, table, calculate):
    key, version = data['section'], data['version']
    anchor = book.get('anchor_sections', key)
    config = book.get('geometry_versions', f'{key}/{version}')
    historical = version != anchor['version']
    require(evidence['time'] >= config['effective'], 'geometry_time_order')
    if not historical:
        require(all(evidence['time'] >= row['evidence']['time'] for row in book.rows(table)
                    if row['section'] == key and row['version'] == version and not row['historical']), 'geometry_time_order')
    result = calculate(config, data)
    return book.add(table, str(evidence['fact_id']), dict(data, **result, historical=historical,
                    rule_version=config['rule_version'], evidence=evidence))


def counterweight(book, data, evidence):
    def calculate(config, item):
        r = config['rules']
        expected = r['x0'] + r['a'] * (item['temperature'] - r['t0']) / 1000
        actual = item['position']
        if actual in r['travel']:
            travel = 'exhausted'
        elif not inside(actual, r['travel']):
            travel = 'out_of_travel'
        elif abs(actual - expected) > r['tolerance']:
            travel = 'travel_tolerance'
        else:
            travel = 'ok'
        tension = item['mass'] * r['n_per_kg'] * r['multiplier'] / 1_000_000
        reasons = [code for code in (travel, 'ok' if inside(tension, r['tension']) else 'tension_limit') if code != 'ok']
        return dict(required_position=expected, tension=tension, travel_status=travel, reasons=reasons, qualified=not reasons)
    return observation(book, data, evidence, 'counterweight_receipts', calculate)


def geometry_checks(config, readings):
    """Apply the exact height, stagger and predicted-span-sag criteria to one reading set."""
    heights = {point['id']: readings[point['id']][0] for point in config['points']}
    checks = []
    for point in config['points']:
        pid = point['id']
        for field, index in (('height', 0), ('stagger', 1)):
            checks.append(dict(point=pid, criterion=field, value=readings[pid][index],
                               bounds=point[field], passed=inside(readings[pid][index], point[field])))
    for span in config['spans']:
        sag = (heights[span['left']] + heights[span['right']]) / 2 - heights[span['middle']]
        checks.append(dict(span=span['id'], criterion='sag', value=sag, bounds=span['sag'], passed=inside(sag, span['sag'])))
    return dict(checks=checks, reasons=[c['criterion'] + '_limit' for c in checks if not c['passed']],
                qualified=all(c['passed'] for c in checks))


def latest_assessment(book, key, version):
    return max((r for r in book.rows('geometry_assessments')
                if r['section'] == key and r['version'] == version and not r['historical']),
               default=None, key=lambda r: (r['evidence']['time'], r['seq']))


def survey(book, data, evidence):
    def calculate(config, item):
        require([x['id'] for x in item['measurements']] == [x['id'] for x in config['points']], 'survey_coverage')
        readings = {x['id']: (x['height'], x['stagger']) for x in item['measurements']}
        return geometry_checks(config, readings)
    return observation(book, data, evidence, 'geometry_assessments', calculate)


def evaluate_candidate(config, base, staggers, deltas, shifts):
    readings = {pid: (base[pid] + deltas.get(pid, 0) + shifts.get(pid, 0), staggers[pid])
                for pid in base}
    verdict = geometry_checks(config, readings)
    sags = {c['span']: c['value'] for c in verdict['checks'] if c['criterion'] == 'sag'}
    return dict(deltas={pid: deltas.get(pid, 0) for pid in base if deltas.get(pid, 0) != 0},
                qualified=verdict['qualified'], reasons=verdict['reasons'],
                checks=verdict['checks'], sags=sags)


def anticipation_corners(anticipation, point_ids):
    """Signed reading-shift intervals per point; the nominal zero corner is always included."""
    ranges = {pid: [0] for pid in point_ids}
    for row in anticipation:
        lo, hi = row['shift']
        ranges[row['point']] = sorted(set(ranges[row['point']]) | {lo, hi})
    keys = list(point_ids)
    seen, corners = set(), []
    for values in product(*(ranges[pid] for pid in keys)):
        shifts = {pid: value for pid, value in zip(keys, values) if value != 0}
        marker = tuple(sorted(shifts.items()))
        if marker not in seen:
            seen.add(marker)
            corners.append(shifts)
    return corners


def work_order(book, data, evidence):
    key = data['section']
    anchor = book.get('anchor_sections', key)
    require(data['expected'] == anchor['version'], 'stale_geometry_version')
    config = book.get('geometry_versions', f"{key}/{anchor['version']}")
    basis = latest_assessment(book, key, anchor['version'])
    require(basis is not None, 'survey_missing')
    point_ids = [point['id'] for point in config['points']]
    allowed = {}
    for option in data['options']:
        require(option['point'] in point_ids, 'work_order_point_unknown')
        require(option['point'] not in allowed, 'duplicate_id')
        values = sorted(set(option['changes']))
        require(0 not in values, 'work_order_zero_change')
        allowed[option['point']] = values
    for row in data['anticipation']:
        require(row['point'] in point_ids, 'work_order_point_unknown')
        require(row['shift'][0] <= 0 <= row['shift'][1], 'work_order_anticipation_range')
    base = {m['id']: m['height'] for m in basis['measurements']}
    staggers = {m['id']: m['stagger'] for m in basis['measurements']}
    movable = list(allowed)
    corners = anticipation_corners(data['anticipation'], point_ids)
    use_anticipation = bool(data['anticipation'])
    candidates = []
    for picked in product(*[[None, *[(pid, change) for change in allowed[pid]]] for pid in movable]):
        moves = [item for item in picked if item is not None]
        if not moves or len(moves) > data['max_moves']:
            continue
        deltas = dict(moves)
        nominal = evaluate_candidate(config, base, staggers, deltas, {})
        robust, failures = True, []
        for shifts in corners:
            corner = evaluate_candidate(config, base, staggers, deltas, shifts)
            if not corner['qualified']:
                robust = False
                failures.append(dict(shifts=shifts, reasons=corner['reasons'], sags=corner['sags']))
        robust = robust and use_anticipation
        candidates.append(dict(nominal=nominal, robust=robust, corner_failures=failures,
                               moves=len(moves), order=tuple(sorted(moves))))
    feasible = [item for item in candidates if item['nominal']['qualified']]
    require(feasible, 'work_order_no_solution', basis=dict(survey=basis['evidence'], seq=basis['seq']))
    ranked = sorted(feasible, key=lambda item: (not item['robust'], item['moves'], item['order']))
    chosen = ranked[0]
    policy = 'anticipation_robust' if chosen['robust'] else 'fewest_moves'
    rationale = ('anticipation_robust_first' if any(item['robust'] for item in feasible)
                 else 'no_candidate_survives_anticipation_fewest_moves')
    record = dict(section=key, order=data['order'], expected=data['expected'], next_version=data['next_version'],
                  status='signed', basis_survey=basis['evidence'], basis_seq=basis['seq'],
                  max_moves=data['max_moves'], options=data['options'], anticipation=data['anticipation'],
                  policy=policy, rationale=rationale,
                  deltas=chosen['nominal']['deltas'], predicted_sags=chosen['nominal']['sags'],
                  robust=chosen['robust'], corner_failures=chosen['corner_failures'],
                  candidates=[dict(deltas=item['nominal']['deltas'], moves=item['moves'],
                                   qualified=item['nominal']['qualified'],
                                   robust=item['robust'], sags=item['nominal']['sags'],
                                   reasons=item['nominal']['reasons'],
                                   corner_failures=item['corner_failures']) for item in candidates],
                  start_survey=None, start_seq=None, result=None)
    return book.add('geometry_work_orders', f'{key}/{data["order"]}', record)


def work_adjust(book, data, evidence):
    key = data['section']
    anchor = book.get('anchor_sections', key)
    order = book.get('geometry_work_orders', f"{key}/{data['order']}")
    require(order['status'] == 'signed', 'work_order_closed')
    require(anchor['version'] == order['expected'], 'work_order_version_replaced')
    prior = book.get('geometry_versions', f"{key}/{anchor['version']}")
    require(evidence['time'] >= prior['effective'], 'geometry_time_order')
    for table in ('counterweight_receipts', 'geometry_assessments'):
        require(all(evidence['time'] >= row['evidence']['time'] for row in book.rows(table)
                    if row['section'] == key and not row['historical']), 'geometry_time_order')
    start = latest_assessment(book, key, anchor['version'])
    require(start is not None and start['seq'] > order['basis_seq'], 'work_order_start_survey_missing')
    base = {m['id']: m['height'] for m in start['measurements']}
    staggers = {m['id']: m['stagger'] for m in start['measurements']}
    verdict = evaluate_candidate(prior, base, staggers, order['deltas'], {})
    require(verdict['qualified'], 'work_order_start_rejected',
            start_survey=start['evidence'], reasons=verdict['reasons'], checks=verdict['checks'])
    final_heights = {pid: base[pid] + order['deltas'].get(pid, 0) for pid in base}
    # The published point table keeps the original height/stagger limit intervals; only the
    # predicted as-built heights change, and they are recorded on the work order result.
    publish_data = dict(section=key, version=data['version'], rule_version=prior['rule_version'],
                        rules=prior['rules'], points=prior['points'], spans=prior['spans'],
                        compensation_changed=False)
    publish(book, publish_data, evidence, prior, freeze_rules=False)
    book.put('anchor_sections', key, dict(anchor, version=data['version']))
    result = dict(order=order['id'], status='adjusted', version=data['version'],
                  deltas=order['deltas'], final_heights=final_heights,
                  sags=verdict['sags'], checks=verdict['checks'])
    book.put('geometry_work_orders', order['id'], dict(order, status='adjusted',
             start_survey=start['evidence'], start_seq=start['seq'], result=result))
    return dict(order=result, current=current(book, key))


def current(book, key, at=None, physical_history=False):
    anchor = book.get('anchor_sections', key)
    config = book.get('geometry_versions', f"{key}/{anchor['version']}")
    if physical_history and at is not None:
        candidates = [v for v in book.rows('geometry_versions') if v['section'] == key and v['effective'] <= at]
        if candidates:
            config = max(candidates, key=lambda v: (v['effective'], v['seq']))
    def latest(table, version):
        return max((r for r in book.rows(table) if r['section'] == key and r['version'] == version
                    and not r['historical'] and (at is None or r['evidence']['time'] <= at)),
                   default=None, key=lambda r: (r['evidence']['time'], r['seq']))
    weight = latest('counterweight_receipts', config['version']) or latest('counterweight_receipts', config['compensation_version'])
    assessment = latest('geometry_assessments', config['version'])
    return dict(anchor=anchor, config=config, counterweight=weight, assessment=assessment,
                qualified=(at is None or config['effective'] <= at) and all(r and r['qualified'] for r in (weight, assessment)))


def work_order_input(value):
    def option(item):
        row = parse_fields(item, dict(point=ident, changes=lambda x: array(x, num, 1)))
        if len(set(row['changes'])) != len(row['changes']):
            raise Invalid('duplicate_id')
        return row

    def anticipated(item):
        return parse_fields(item, dict(point=ident, shift=lambda x: pair(x, num)))

    return parse_fields(value, dict(section=ident, order=ident, expected=ident, next_version=ident,
                                    max_moves=lambda x: seconds(x), options=lambda x: array(x, option, 1),
                                    anticipation=lambda x: array(x, anticipated, 0)))


def work_adjust_input(value):
    return parse_fields(value, dict(section=ident, order=ident, version=ident))


ACTIONS = {
    ('register', 'anchor'): (register, register_input, False),
    ('execute', 'adjust'): (adjust, lambda x: layout(parse_fields(x, dict(section=ident, previous=ident,
                                    version=ident, compensation_changed=boolean, **CONFIG))), True),
    ('execute', 'counterweight'): (counterweight, lambda x: parse_fields(x, dict(section=ident, version=ident,
                                         temperature=num, position=num, mass=positive)), True),
    ('execute', 'survey'): (survey, lambda x: parse_fields(x, dict(section=ident, version=ident,
                           measurements=lambda y: array(y, lambda p: parse_fields(p, dict(id=ident, height=num, stagger=num)), 1))), True),
    ('execute', 'work_order'): (work_order, work_order_input, False),
    ('execute', 'work_adjust'): (work_adjust, work_adjust_input, True),
}
