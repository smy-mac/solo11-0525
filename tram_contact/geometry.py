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


def publish(book, data, evidence, prior=None):
    key, version = data['section'], data['version']
    config = {k: data[k] for k in CONFIG}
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


def survey(book, data, evidence):
    def calculate(config, item):
        require([x['id'] for x in item['measurements']] == [x['id'] for x in config['points']], 'survey_coverage')
        checks = []
        heights = {}
        for point, reading in zip(config['points'], item['measurements']):
            heights[point['id']] = reading['height']
            for field in ('height', 'stagger'):
                checks.append(dict(point=point['id'], criterion=field, value=reading[field],
                                   bounds=point[field], passed=inside(reading[field], point[field])))
        for span in config['spans']:
            sag = (heights[span['left']] + heights[span['right']]) / 2 - heights[span['middle']]
            checks.append(dict(span=span['id'], criterion='sag', value=sag, bounds=span['sag'], passed=inside(sag, span['sag'])))
        return dict(checks=checks, reasons=[c['criterion'] + '_limit' for c in checks if not c['passed']],
                    qualified=all(c['passed'] for c in checks))
    return observation(book, data, evidence, 'geometry_assessments', calculate)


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


ACTIONS = {
    ('register', 'anchor'): (register, register_input, False),
    ('execute', 'adjust'): (adjust, lambda x: layout(parse_fields(x, dict(section=ident, previous=ident,
                                    version=ident, compensation_changed=boolean, **CONFIG))), True),
    ('execute', 'counterweight'): (counterweight, lambda x: parse_fields(x, dict(section=ident, version=ident,
                                         temperature=num, position=num, mass=positive)), True),
    ('execute', 'survey'): (survey, lambda x: parse_fields(x, dict(section=ident, version=ident,
                           measurements=lambda y: array(y, lambda p: parse_fields(p, dict(id=ident, height=num, stagger=num)), 1))), True),
}
